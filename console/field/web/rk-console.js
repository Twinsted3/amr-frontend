(() => {
  const tasks = location.pathname.startsWith('/tasks');
  $('rk-tabs').onclick=e=>{
    const tab=e.target.dataset.tab;
    if(!tab)return;
    for(const button of document.querySelectorAll('[data-tab]'))button.setAttribute('aria-pressed',String(button.dataset.tab===tab));
    for(const panel of document.querySelectorAll('[data-pane]'))panel.hidden=panel.dataset.pane!==tab;
    if(tab==='position')fit();
  };
  $('rk-tasks').hidden = !tasks;
  $('rk-controls').hidden = tasks;
  $('rk-roster').hidden=tasks;
  if (tasks) {
    document.querySelector('a[href="/tasks/fleet"]').hidden=true;
    $('rk-link').href = '/vehicles';
    $('rk-link').textContent = '车辆管理';
  }
  const labels = {holding:'等待通行',awaiting_receipt:'待人工确认',queued:'排队中',sending:'发送中',checking:'核对中',executing:'执行中',charging:'补能中',
    unknown:'待核对',paused:'已暂停',cancelling:'取消中',cancelled:'已取消',failed:'失败',succeeded:'已完成',rejected:'拒绝'};
  const newId = () => 'RK-' + crypto.randomUUID().slice(0,12);
  $('rk-id').value = newId();
  let state, pending=false, revision=0;
  const options = (id, values, first) => {
    const html=(first ? '<option value="">'+first+'</option>' : '')+
      values.map(v=>'<option>'+escape(v)+'</option>').join('');
    setMarkup($(id),html);
  };
  const result = text => $('rk-result').textContent=text;
  function kind(){
    $('rk-pick-label').hidden=$('rk-kind').value!=='transport';
    $('rk-exit-label').hidden=$('rk-kind').value==='move';
  }
  kind();
  $('rk-kind').onchange=kind;
  function buttons(job){
    const ops=[];
    if(job.state==='holding')ops.push('cancel');
    if(job.state==='queued') ops.push(job.priority===100?'normal':'urgent','cancel');
    if(job.state==='executing'||job.state==='paused'){
      ops.push(job.state==='paused'?'resume':'pause');
      if(['move','chain'].includes(job.kind)&&job.segments?.at(-1)?.operation!=='ForkHeight') ops.push('cancel');
    }
    if(job.spec.work?.repeats>1&&!job.finish_cycle&&['paused','executing','checking'].includes(job.state))ops.push('finish_cycle');
    return ops.map(k=>'<button data-job="'+escape(job.id)+'" data-act="'+k+'">'+
      ({finish_cycle:'本轮后结束',normal:'普通',urgent:'加急',cancel:'取消',pause:'暂停',resume:'继续'})[k]+'</button>').join('');
  }
  const selected=()=>$('rk-vehicle').value;
  const registry=()=>state.roster.entries[selected()];
  const rosterOps=['include','exclude','connect','disconnect','add','edit','remove'];
  const profile=name=>state.roster.catalog.find(row=>row.id===name);
  const address=row=>row ? row.model+' · '+row.device+' · '+row.host+':'+row.base+' · v'+row.version : '';
  let editing=null;
  function rosterView(car){
    const entry=registry(), blocked=pending||!state.writable||!!state.scan.vehicle||!!state.error;
    $('rk-profile').textContent=entry.alias+' · '+address(profile(selected()))+' · '+
      (entry.enabled?'调度已启用':'未纳入调度')+(entry.connected?'':' · 已断开');
    const ready={edit:true, remove:!entry.connected&&!state.active_map_id&&Object.keys(state.vehicles).length>1,
      add:!state.active_map_id&&state.roster.catalog.some(r=>!Object.hasOwn(state.vehicles,r.id)),
      connect:!entry.connected,disconnect:entry.connected&&!entry.enabled&&!car.owned,
      include:!entry.enabled&&state.motion&&car.owned&&!!state.active_map_id,exclude:entry.enabled};
    for(const op of rosterOps)$('rk-'+op).disabled=blocked||!ready[op];
    $('rk-refresh').disabled=pending;
    $('rk-vehicle').disabled=pending;
  }
  function host(){
    const name=$('rk-device').value;
    $('rk-host').textContent=address(profile(name));
    $('rk-alias').value=state.roster.entries[name]?.alias||name;
  }
  $('rk-device').onchange=host;
  $('rk-back').onclick=()=>$('rk-dialog').close();
  $('rk-refresh').onclick=()=>{if(!pending)refresh();};
  for(const op of rosterOps)$('rk-'+op).onclick=()=>{
    if(!state||pending)return;
    const revision=state.roster.revision;
    if(['add','edit'].includes(op)){
      editing={op,revision};
      $('rk-form-title').textContent=op==='add'?'新增车辆':'编辑车辆名称';
      options('rk-device',op==='add'? state.roster.catalog.map(r=>r.id).filter(id=>!Object.hasOwn(state.vehicles,id)):[selected()]);
      host();
      $('rk-dialog').showModal();
      return;
    }
    if(['remove','include','disconnect'].includes(op)&&!confirm('确认'+$('rk-'+op).textContent+' '+selected()+'？'))return;
    send('roster',{id:selected(),op,revision});
  };
  $('rk-entry').onsubmit=e=>{
    e.preventDefault();
    $('rk-dialog').close();
    send('roster',{...editing,id:$('rk-device').value,alias:$('rk-alias').value});
  };
  const powerJob=()=>state.tasks.find(j=>j.vehicle===selected()&&j.kind==='charge'&&
      !['succeeded','cancelled','failed','rejected'].includes(j.state));
  function powerView(car){
    const job=powerJob();
    const points=state.stations.filter(s=>state.point_types[s]==='ChargePoint');
    options('rk-cp',points);
    options('rk-leave',state.stations.filter(s=>state.point_types[s]==='LocationMark'));
    const blocked=!state.motion||!car.features?.includes('charge')||pending||!car.owned;
    $('rk-charge').disabled=blocked||!!job||!registry().enabled||!points.length||!state.active_map_id;
    $('rk-unplug').disabled=blocked||!job||job.power!=='starting'||!car.charging;
    $('rk-power').textContent=(car.attached?'桩位已接触':car.attached===false?'未接触桩位':'接触状态未知')+
      ' · '+(car.charging?'正在补能':car.charging===false?'未充电':'充电状态未知')+' · '+(car.voltage??'—')+
      ' V · '+(car.current??'—')+' A · '+(job ? job.id+' '+labels[job.state] : '无活动充电单')+
      (!state.simulated?' · 实桩接触和锁止反馈尚未核定':'');
  }
  $('rk-charge').onclick=()=>{
    if(!state||pending||!confirm('为 '+selected()+' 下发充电并驶离任务？'))return;
    send('fleet/tasks',{map_id:state.active_map_id,orders:[{id:newId(),type:'charge',robot:selected(),
      target:$('rk-cp').value,exit:$('rk-leave').value}]});
  };
  $('rk-unplug').onclick=()=>{
    const j=state&&powerJob();
    if(j&&confirm('停止 '+selected()+' 补能？停供核实后按原授权驶离，任务记为取消。'))
      send('fleet/tasks',{id:j.id,robot:selected(),operation:'stop_charge'});
  };
  let frameTimer, frameKey='';
  function preview(){
    const key=state&&state.preview&&state.scan.vehicle===selected()&&state.scan.state==='scanning'&&[1,2].includes(state.vehicles[selected()]?.scan)?selected():'';
    $('rk-preview').hidden=!key;
    $('rk-scan-jog').hidden=!(state?.scan?.vehicle===selected()&&state?.scan?.state==='scanning');
    if(frameKey===key)return;
    frameKey=key;
    clearTimeout(frameTimer);
    const img=$('rk-image');
    img.removeAttribute('src');
    if(!key)return;
    const next=()=>{if(frameKey===key)img.src='/api/field/scan.png?vehicle='+encodeURIComponent(key)+'&t='+Date.now();};
    img.onload=img.onerror=e=>{
      if(frameKey!==key)return;
      img.hidden=e.type==='error';
      $('rk-image-time').textContent=img.hidden?'控制器预览暂不可用，仍可结束扫图并获取结果':
        key+' · '+(state.simulated?'模拟扫描':'控制器实时扫描')+' · '+new Date().toLocaleTimeString();
      frameTimer=setTimeout(next,850);
    };
    next();
  }
  let geometry=null, mapId, zoom=1, center, scale, mark;
  const canvas=$('rk-canvas');
  function fit(){
    if(!geometry)return;
    let xmin=Infinity,xmax=-Infinity,ymin=Infinity,ymax=-Infinity;
    for(const [x,y] of [...geometry.background,...Object.values(geometry.stations)]){
      xmin=Math.min(xmin,x);xmax=Math.max(xmax,x);ymin=Math.min(ymin,y);ymax=Math.max(ymax,y);
    }
    center=[(xmin+xmax)/2,(ymin+ymax)/2];
    scale=Math.min(940/Math.max(1,xmax-xmin),248/Math.max(1,ymax-ymin));
    zoom=1;
    draw();
  }
  function draw(){
    if(!geometry||!state||!center)return;
    const ctx=canvas.getContext('2d'), k=scale*zoom;
    const project=([x,y])=>[512+(x-center[0])*k,150-(y-center[1])*k];
    ctx.clearRect(0,0,1024,300);
    ctx.fillStyle='#8094ac';
    for(const pos of geometry.background)ctx.fillRect(...project(pos),1.5,1.5);
    ctx.strokeStyle='#6ba2c8';ctx.lineWidth=2;
    for(const edge of geometry.edges){
      ctx.beginPath();edge.points.forEach((p,i)=>i?ctx.lineTo(...project(p)):ctx.moveTo(...project(p)));ctx.stroke();
    }
    ctx.font='14px sans-serif';
    for(const [n,p] of Object.entries(geometry.stations)){
      const [x,y]=project(p);ctx.fillStyle='#9bd4ff';ctx.fillRect(x-3,y-3,6,6);ctx.fillText(n,x+6,y-7);
    }
    const car=state.vehicles[selected()];
    if(car?.localization_valid){
      const [x,y]=project(car.pose);
      ctx.save();ctx.translate(x,y);ctx.rotate(-car.pose[2]);ctx.fillStyle='#28e9bb';ctx.beginPath();
      ctx.moveTo(14,0);ctx.lineTo(-9,-7);ctx.lineTo(-9,7);ctx.fill();ctx.restore();
    }
    if(mark){
      ctx.strokeStyle='#ffb446';ctx.beginPath();ctx.arc(...project(mark),9,0,Math.PI*2);ctx.stroke();
    }
  }
  const clearMark=()=>{mark=null;$('rk-x').value=$('rk-y').value='';};
  async function locationView(car){
    const id=state.active_map_id;
    if(id!==mapId){
      mapId=id;clearMark();geometry=null;canvas.hidden=true;
      if(id){
        try{
          const data=await request('/api/maps/'+id);
          if(id!==mapId)return;
          geometry=data;canvas.hidden=false;fit();
        }catch(e){mapId=null;result(e.message);}
      }
    }
    $('rk-pose').textContent=geometry?(car.localization_valid?'当前位姿 '+car.pose.map(v=>v.toFixed(3)).join(' / '):'定位待核对')+
      ' · 拖动平移，点击选点，朝向沿用上方输入，需另行确认才发送。':'请先应用地图';
    draw();
  }
  let drag=null, moved=false;
  canvas.style.touchAction='none';
  canvas.onpointerdown=e=>{
    if(!geometry||pending||e.button!==0||!center||drag)return;
    moved=false;drag={id:e.pointerId,x:e.clientX,y:e.clientY,origin:center,map:mapId};
    canvas.setPointerCapture(e.pointerId);
  };
  canvas.onpointermove=e=>{
    if(!drag||drag.id!==e.pointerId||drag.map!==mapId)return;
    const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
    if(!moved&&Math.hypot(dx,dy)<4)return;
    moved=true;
    const bounds=canvas.getBoundingClientRect(),k=scale*zoom;
    center=[drag.origin[0]-dx*1024/bounds.width/k,drag.origin[1]+dy*300/bounds.height/k];
    draw();
  };
  canvas.onlostpointercapture=e=>{if(drag?.id===e.pointerId)drag=null;};
  canvas.onclick=e=>{
    if(moved){moved=false;return;}
    if(!geometry||pending)return;
    const b=canvas.getBoundingClientRect(),k=scale*zoom;
    mark=[center[0]+((e.clientX-b.left)*1024/b.width-512)/k,center[1]-((e.clientY-b.top)*300/b.height-150)/k];
    $('rk-x').value=mark[0].toFixed(3);$('rk-y').value=mark[1].toFixed(3);draw();
  };
  $('rk-in').onclick=()=>{zoom=Math.min(16,zoom*1.5);if(mark)center=mark;draw();};
  $('rk-out').onclick=()=>{zoom=Math.max(.25,zoom/1.5);draw();};
  $('rk-fit').onclick=fit;
  function render(){
    const cars=Object.values(state.vehicles);
    options('rk-vehicle',Object.keys(state.vehicles));
    options('rk-robot',Object.keys(state.vehicles),'自动选车');
    options('rk-location',state.stations,'自动定位');
    for(const id of ['rk-pick','rk-target','rk-exit']) options(id,state.stations);
    const car=state.vehicles[$('rk-vehicle').value];
    if(!tasks){rosterView(car);powerView(car);preview();locationView(car);}
    $('rk-debug-motion').hidden=!car.features?.includes('manual_motion');
    $('rk-nav').textContent=({0:'空闲',2:'运动中',4:'已结束',5:'异常',6:'已取消'})[car.navigation]||'待核对';
    $('rk-lock').textContent=car.owned?'已持有控制权':car.owner?'其他控制方 '+car.owner:'未持有控制权';
    $('rk-map').textContent=state.active_map_name||'未确认生效地图';
    $('rk-hold').textContent=state.error||(state.fork_request?.vehicle?'等待 '+state.fork_request.vehicle+' 货叉稳定反馈':'')||(!state.writable?'只读部署':state.hold||state.energy_wait?.[car.id]||
      (state.cycles.length?'互等，保留占用 '+JSON.stringify(state.cycles):''));
    document.querySelector('[data-op=scan_sync]').hidden=state.scan.vehicle!==car.id||!['starting','building'].includes(state.scan.state);
    $('rk-scan').textContent=state.scan.vehicle ?
      state.scan.vehicle+' · '+({starting:'等待确认',scanning:'扫图中',building:'等待获取建图结果'})[state.scan.state]:
      '结束扫图后获取建图结果，再到地图库布站、连线并应用。';
    setMarkup($('rk-cars'),table(['车辆','通信','站点 / 坐标','地图','定位','电量','叉高','异常'],cars.map(c=>
      '<tr>'+[c.id,c.online?'在线':'离线',c.station||c.pose?.slice(0,2).map(v=>Number(v).toFixed(2)).join(', '),
      c.map||'无',c.reloc===1?'已定位':'待定位',c.soc==null?'—':Math.round(100*c.soc)+'%'+(c.charging?' 充电':''),
      c.fork?.fork_height,c.fault||(c.emergency||c.soft?'急停':c.blocked?'阻挡':c.errors?.length?'报警':'—')]
      .map(v=>'<td>'+escape(v)+'</td>').join('')+'</tr>')));
    setMarkup($('rk-jobs'),table(['订单','车辆','途经站点','状态','详情','操作'],state.tasks.map(j=>
      '<tr data-order="'+escape(j.id)+'">'+[j.id,j.vehicle||j.spec.robot||'自动',(j.gate&&j.leg===0?[j.gate,j.spec.target]:j.goals).join(' → '),
       labels[j.state]+(j.spec.work?.repeats>1?' · '+(j.rounds_done||0)+'/'+j.spec.work.repeats:''),j.detail||'—'].map(v=>'<td>'+escape(v)+'</td>').join('')+'<td>'+buttons(j)+'</td></tr>')));
    for(const option of $('rk-kind').options)option.disabled=option.value!=='move'&&
      !cars.some(c=>c.features?.includes(option.value)&&(!$('rk-robot').value||c.id===$('rk-robot').value));
    $('rk-submit').disabled=pending||!state.motion||!state.active_map_id||!!state.error;
    for(const b of document.querySelectorAll('.rk button[data-op],.rk button[data-dir],.rk button[data-act]')){
      const op=b.dataset.op;
      b.disabled=pending||(!b.dataset.act&&!registry().connected)||(!b.dataset.act&&!car.online&&op!=='status')
        ||(op==='download'&&!$('rk-source').value)||(op==='scan'&&!!state.scan.vehicle)
        ||(op==='finish'&&(!state.scan.vehicle||state.scan.vehicle!==car.id||state.scan.state==='building'))
        ||(op==='result'&&(state.scan.vehicle!==car.id||state.scan.state!=='building'))
        ||(['locate','locate_xy','cancel_loc'].includes(op)&&!state.active_map_id)
        ||((b.dataset.dir||['fork','raise','lower','translate','rotate','arc'].includes(op))&&!state.motion)||(!state.writable&&!['maps','status','download','verify'].includes(op))
        ||(op==='acquire'?car.owned:(!b.dataset.act&&!['status','maps','download','verify'].includes(op)&&!car.owned))
        ||(['fork','raise','lower'].includes(op)&&!car.features?.includes('height'))
        ||(op==='soft_reset'&&!car.features?.includes('reset'));
    }
  }
  $('rk-vehicle').onchange=()=>{clearMark();options('rk-source',[]);render();};
  async function refresh(){
    const ticket=++revision;
    try{
      const next=await request('/api/field/state');
      if(ticket===revision){state=next;render();}
    }catch(e){
      if(ticket===revision){
        state=null;preview();canvas.hidden=true;mapId=null;
        $('rk-hold').textContent='状态不可用 · '+e.message;
        document.querySelectorAll('.rk button').forEach(b=>b.disabled=true);
      }
    }
  }
  async function send(path,body){
    if(!state||pending)return;
    pending=true;revision++;render();
    result('等待控制器或服务器反馈…');
    try{
      const data=await request('/api/field/'+path,body);
      if(body.op==='maps')options('rk-source',data.maps||[]);
      if(body.orders)$('rk-id').value=newId();
      const message={acquire:'已核实本服务持有控制权',release:'已确认控制权释放',scan:'控制器正在扫图',
        finish:'已结束扫图，等待生成地图',result:'地图已存为草稿 #'+data.id,download:'已保存地图 #'+data.id,
        scan_sync:data.state==='scanning'?'已恢复扫图状态，未重发指令':'已核实控制器空闲，无建图结果',
        maps:'控制器共 '+(data.maps||[]).length+' 张地图',soft_stop:data.confirmed?'已确认软急停和停稳':'软急停或停稳未核实，请立即现场核对',
        soft_reset:data.confirmed?'软急停已复位，车辆停稳':'复位待核对',jog:'限时点动请求已发送',stop:data.confirmed?'已确认停止点动并停稳':'尚未核实点动停止',fork_stop:'等待货叉停稳反馈',
        locate:data.readback?'定位查询一致，等待推送':'定位待核对',cancel_loc:data.confirmed?'已取消重定位':'待控制器核实取消状态'};
      result(path==='roster'?'车辆清单已更新，请核对连接和调度状态。':body.orders?'已登记，请核对执行记录。':message[body.op]||(['fork','raise','lower'].includes(body.op)?(data.confirmed?'叉高已核实 '+data.height+' m':'等待货叉高度稳定'):null)||
        '请求结果（执行状态以回读为准） '+JSON.stringify(data,null,2));
    }catch(e){result(e.message);}
    finally{pending=false;await refresh();}
  }
  $('rk-controls').onclick=e=>{
    const b=e.target.closest('button[data-op],button[data-dir]');
    if(!b||!state)return;
    const op=b.dataset.op||'jog', vehicle=$('rk-vehicle').value;
    if(['locate','locate_xy'].includes(op)&&!Number.isFinite($('rk-angle').valueAsNumber)){
      result('请填写有效朝向');return;
    }
    const xy=op==='locate_xy';
    if(xy&&(!geometry||!Number.isFinite($('rk-x').valueAsNumber)||!Number.isFinite($('rk-y').valueAsNumber))){
      result('请先选择地图坐标');return;
    }
    if(['soft_reset','release','locate','locate_xy','scan','fork','raise','lower'].includes(op)&&!confirm('确认对 '+vehicle+' 执行「'+b.textContent+'」？'))return;
    send('controller',{op:xy?'locate':op,vehicle,pose:xy?[Number($('rk-x').value),Number($('rk-y').value),Number($('rk-angle').value)]:undefined,direction:b.dataset.dir,name:$('rk-source').value,
      amount:Number($(op==='translate'?'rk-distance':'rk-degrees').value),radius:Number($('rk-radius').value),
      station:xy?'':$('rk-location').value,angle:Number($('rk-angle').value),height:Number($('rk-height').value),
      confirm:op==='soft_reset',map_id:state.active_map_id});
  };
  $('rk-order').onsubmit=e=>{
    e.preventDefault();
    if(!state)return;
    const type=$('rk-kind').value;
    const order={type,id:$('rk-id').value,robot:$('rk-robot').value||null,target:$('rk-target').value,
      priority:Number($('rk-priority').value)};
    if(type==='transport')order.pickup=$('rk-pick').value;
    if(type!=='move')order.exit=$('rk-exit').value;
    send('fleet/tasks',{map_id:state.active_map_id,orders:[order]});
  };
  $('rk-jobs').onclick=e=>{
    const b=e.target.closest('button[data-job]');
    if(!b)return;
    const {job:id,act}=b.dataset;
    if(act==='cancel'&&!confirm('确认撤销 '+id+'？'))return;
    send('fleet/tasks',['urgent','normal'].includes(act)?{id,operation:'priority',priority:act==='urgent'?100:0}:{id,operation:act});
  };
  $('rk-audit').ontoggle=async()=>{
    if(!$('rk-audit').open)return;
    try{
      const rows=(await request('/api/field/events')).events;
      setMarkup($('rk-events'),table(['序号','时间','车辆','任务','事件','详情'],rows.map(r=>
        '<tr>'+[r.seq,formatTime(r.at),r.vehicle,r.job,labels[r.event]||r.event,r.detail]
          .map(v=>'<td>'+escape(v)+'</td>').join('')+'</tr>')));
    }catch(e){result(e.message);}
  };
  async function pollFleet(){if(!pending)await refresh();setTimeout(pollFleet,500);}
  pollFleet();
})();
