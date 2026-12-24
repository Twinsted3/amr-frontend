/* Bind the shared CAS profile dialog to an approved controller, never a browser-provided endpoint. */
(() => {
  const form = $('managed-vehicle-form'), fields = form.elements;
  const device = document.createElement('select');
  device.id = 'managed-rk-device';
  const label = document.createElement('label');
  label.append('控制器编号', device);
  form.querySelector('.managed-form-grid').prepend(label);
  let editing, pending = false, view;
  const deployment = document.createElement('button');
  deployment.id = 'rk-deployment';
  deployment.type = 'button';
  deployment.hidden = true;
  $('managed-heading-actions').prepend(deployment);
  const dialog = document.createElement('dialog');
  dialog.className = 'managed-dialog managed-dialog-edit rk-startup';
  dialog.setAttribute('aria-labelledby','rk-startup-title');
  dialog.innerHTML = `<header class="managed-dialog-header">
    <h2 id="rk-startup-title">车队核对</h2><button type="button" aria-label="关闭">×</button>
    </header><p id="rk-scope"></p><p id="rk-guidance"></p>
    <div class="actions"><button id="rk-inspect" type="button">核对全部车辆</button>
      <button id="rk-claim" type="button" class="primary">申请整队控制权</button>
      <button id="rk-release-all" type="button">释放整队控制权</button></div>
    <p id="rk-startup-state" role="status"></p>
    <div class="rk-check-list" hidden><table><thead><tr>
      <th>车辆</th><th>固件</th><th>当前站点</th><th>控制权与核对结果</th>
    </tr></thead><tbody></tbody></table></div>`;
  document.body.append(dialog);
  const table = dialog.querySelector('tbody');
  const info = $('rk-startup-state');
  const heading = dialog.querySelector('header button');
  const buttons = [$('rk-inspect'),$('rk-claim'),$('rk-release-all')];
  function syncStartup(s) {
    const current=s.rk_deployment;
    deployment.hidden = !current;
    if(!current)return;
    const survey=current.scope==='survey';
    const prefix=current.purpose==='rehearsal'?'回环演练':'现场';
    deployment.textContent=prefix+' · '+(current.scope==='observe'?'首次接入':survey?'单车建图':'分色车队')+'核对';
    if(!dialog.open)return;
    const fresh=JSON.stringify(view)===JSON.stringify(current);
    if(!fresh && !pending)info.textContent='清单或图版已变化，请关闭后重新核对。';
    buttons.forEach((b,i)=>{
      b.hidden=Boolean(i&&current.scope!=='workshop');
      b.disabled=pending||!fresh||Boolean(i&&!s.rk_writable);
    });
    heading.disabled=pending;
  }
  deployment.addEventListener('click',()=>{
    if(!snapshot?.rk_deployment||pending)return;
    view=snapshot.rk_deployment;
    const survey=view.scope==='survey';
    $('rk-startup-title').textContent=deployment.textContent;
    const observe=view.scope==='observe';
    $('rk-scope').textContent=[view.warehouse,observe?'设备清单':'核准单 '+view.reference,
      snapshot.vehicles.length+' 台', !snapshot.rk_writable?'只读':view.motion?'已授权运动':'未授权运动',
      observe?'仅查询':survey?'二维扫描':view.orders?'车端等待队列':'仅空闲车辆即时接单'].join(' · ');
    $('rk-guidance').textContent=observe?'仅读取设备、固件、控制权和停车状态，不发送控制指令。请按铭牌核对车辆，在调试页查看每台设备的回读。':survey?'请在单车隔离区进入调试，取权后可空载点动、升降叉和扫图。扫描完成后到地图管理下载草稿。':
      '先核对全队并申请控制权，再到地图管理应用核准图，逐车确认实际位置。核对不会开车或更改定位。核准图名有 '+view.maps.join('、')+'。';
    if(view.energy){
      const pct=v=>Number((100*v).toFixed(3))+'%';
      $('rk-scope').textContent+=' · 业务余量 '+pct(view.energy.work_reserve)+' · 去桩余量 '+
        pct(view.energy.charge_reserve)+' · 充电目标 '+pct(view.energy.target);
    }
    info.textContent='核对时请确保车辆停稳、空载，无在途任务。';
    table.parentElement.parentElement.hidden=true;
    table.replaceChildren();
    dialog.showModal();
    syncStartup(snapshot);
  });
  heading.onclick=()=>dialog.close();
  dialog.addEventListener('cancel',event=>{if(pending)event.preventDefault();});
  async function inspect(op){
    if(pending||!dialog.open||JSON.stringify(view)!==JSON.stringify(snapshot?.rk_deployment))return;
    const write=op!=='inspect';
    if(write&&!window.confirm('确认对 '+view.warehouse+' 的 '+snapshot.vehicles.length+' 台已登记车辆'+
      (op==='acquire'?'申请':'释放')+'控制权？请核实现场无人作业，所有车辆均已停稳。'))return;
    pending=true;
    syncStartup(snapshot);
    table.replaceChildren();
    info.textContent='正在逐车核对身份、控制权、停车、货叉和安全信号…';
    try{
      const result=await request('/api/field/startup',write?{op,confirm:true,deployment:view}:{op});
      for(const row of [...result.rows].sort((a,b)=>Number(a.ready)-Number(b.ready))){
        const line=table.insertRow();
        line.className=row.ready?'':'rk-mismatch';
        for(const text of [row.id,row.version,row.station,row.detail])line.insertCell().textContent=text||'—';
      }
      table.parentElement.parentElement.hidden=false;
      const total=result.rows.length;
      const good=result.rows.filter(r=>r.ready).length;
      const owned=result.rows.filter(r=>r.ready&&r.owned).length;
      info.textContent='核对通过 '+good+' / '+total+' 台，本服务持有 '+owned+' 台。'+
        (result.complete?'':result.changed.length?'部分已执行，请按车复核，禁止盲目重试。':'存在未通过项，请按表核实。');
    }catch(error){ info.textContent=error.message+'。请重新核对控制权后再操作。'; }
    finally{pending=false;syncStartup(snapshot);}
  }
  buttons.forEach((b,i)=>b.onclick=()=>inspect(['inspect','acquire','release'][i]));
  const candidates = s => s.rk_roster.catalog.filter(row => !Object.hasOwn(s.rk_roster.entries,row.id));
  function endpoint() {
    const row = editing.catalog.find(r => r.id === device.value);
    fields.host.value = row?.host || '';
    fields.port.value = row ? row.base + 97 : '';
    fields.host.readOnly = fields.port.readOnly = true;
    fields.port.title = 'RoboKit 状态推送端口';
    fields.vehicle_type.value = '叉车式';
    fields.vehicle_type.disabled = true;
    if (!editing.update) fields.name.value = row?.id || '';
  }
  device.addEventListener('change',endpoint);
  window.rkProfiles = {
    controls(s) {
      syncStartup(s);
      const add = $('managed-vehicle-add');
      add.hidden = Boolean(s.rk_deployment);
      add.disabled = !s.rk_add || !candidates(s).length;
      add.title = !s.rk_writable ? '当前只读' : !s.rk_add ? '仅在首次载图前增补车辆'
        : !candidates(s).length ? '受信配置中没有备用控制器' : '';
    },
    selection(s,profile) {
      const entry = s.rk_roster.entries[profile?.vehicle_id];
      $('managed-vehicle-edit').disabled = !s.rk_writable || !entry;
      const remove = $('managed-vehicle-remove');
      remove.disabled = Boolean(s.rk_deployment) || !s.rk_writable || !entry || entry.connected || entry.enabled ||
        s.vehicles.length <= 1 || s.field_map_application?.state !== 'unapplied';
      remove.title = remove.disabled ? '仅可在首次载图前移除已退出调度且断开的非最后一辆车' : '';
    },
    prepare(s,profile) {
      editing = {catalog:s.rk_roster.catalog,revision:s.rk_roster.revision,update:!!profile};
      const available = profile ? editing.catalog.filter(r => r.id === profile.vehicle_id) : candidates(s);
      device.replaceChildren(...available.map(r => new Option(r.id+' · '+r.model,r.id)));
      device.disabled = !!profile;
      fields.name.maxLength = 48;
      if (![...fields.brand.options].some(o=>o.value==='未提供')) fields.brand.add(new Option('未提供','未提供'));
      if (!profile?.brand) fields.brand.value='未提供';
      endpoint();
    },
    async save(body) {
      const id=device.value, index=editing.catalog.findIndex(row=>row.id===id);
      if(index<0)throw new Error('请选择受信设备');
      const result=await request('/api/field/roster',{op:editing.update?'edit':'add',id,
        revision:editing.revision,alias:body.name,profile:{brand:body.brand,motor_brand:body.motor_brand,radar_brand:body.radar_brand}});
      if(!Object.hasOwn(result.entries,id))throw new Error('未确认档案更新');
      return {id:index+1};
    },
    remove(profile,revision) {
      return request('/api/field/roster',{op:'remove',id:profile.vehicle_id,revision});
    }
  };
})();
