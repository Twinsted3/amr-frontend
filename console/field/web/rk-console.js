(() => {
  const tasks = location.pathname.startsWith('/tasks');
  $('rk-tasks').hidden = !tasks;
  $('rk-controls').hidden = tasks;
  if (tasks) {
    document.querySelector('a[href="/tasks/fleet"]').hidden=true;
    $('rk-link').href = '/vehicles';
    $('rk-link').textContent = '车辆管理';
  }
  const labels = {queued:'排队中',sending:'发送中',checking:'核对中',executing:'执行中',charging:'补能中',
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
    if(job.state==='queued') ops.push(job.priority===100?'normal':'urgent','cancel');
    if(job.state==='executing'||job.state==='paused'){
      ops.push(job.state==='paused'?'resume':'pause');
      if(job.kind==='move') ops.push('cancel');
    }
    return ops.map(k=>'<button data-job="'+escape(job.id)+'" data-act="'+k+'">'+
      ({normal:'普通',urgent:'加急',cancel:'取消',pause:'暂停',resume:'继续'})[k]+'</button>').join('');
  }
  function render(){
    const cars=Object.values(state.vehicles);
    options('rk-vehicle',Object.keys(state.vehicles));
    options('rk-robot',Object.keys(state.vehicles),'自动选车');
    options('rk-location',state.stations,'自动定位');
    for(const id of ['rk-pick','rk-target','rk-exit']) options(id,state.stations);
    const car=state.vehicles[$('rk-vehicle').value];
    $('rk-debug-motion').hidden=!state.simulated;
    $('rk-nav').textContent=({0:'空闲',2:'运动中',4:'已结束',5:'异常',6:'已取消'})[car.navigation]||'待核对';
    $('rk-lock').textContent=car.owned?'已持有控制权':car.owner?'其他控制方 '+car.owner:'未持有控制权';
    $('rk-map').textContent=state.active_map_name||'未确认生效地图';
    $('rk-hold').textContent=state.error||(!state.writable?'只读部署':state.hold||
      (state.cycles.length?'互等，保留占用 '+JSON.stringify(state.cycles):''));
    $('rk-scan').textContent=state.scan.vehicle ?
      state.scan.vehicle+' · '+({starting:'等待确认',scanning:'扫图中',building:'等待获取建图结果'})[state.scan.state]:
      '结束扫图后获取建图结果，再到地图库布站、连线并应用。';
    setMarkup($('rk-cars'),table(['车辆','通信','站点 / 坐标','地图','定位','电量','叉高','异常'],cars.map(c=>
      '<tr>'+[c.id,c.online?'在线':'离线',c.station||c.pose?.slice(0,2).map(v=>Number(v).toFixed(2)).join(', '),
      c.map||'无',c.reloc===1?'已定位':'待定位',c.soc==null?'—':Math.round(100*c.soc)+'%'+(c.charging?' 充电':''),
      c.fork?.fork_height,c.fault||(c.emergency||c.soft?'急停':c.blocked?'阻挡':c.errors?.length?'报警':'—')]
      .map(v=>'<td>'+escape(v)+'</td>').join('')+'</tr>')));
    setMarkup($('rk-jobs'),table(['订单','车辆','途经站点','状态','详情','操作'],state.tasks.map(j=>
      '<tr data-order="'+escape(j.id)+'">'+[j.id,j.vehicle||j.spec.robot||'自动',j.goals.join(' → '),
       labels[j.state],j.detail||'—'].map(v=>'<td>'+escape(v)+'</td>').join('')+'<td>'+buttons(j)+'</td></tr>')));
    for(const option of $('rk-kind').options)option.disabled=!state.simulated&&option.value!=='move';
    $('rk-submit').disabled=pending||!state.motion||!state.active_map_id||!!state.error;
    for(const b of document.querySelectorAll('.rk button[data-op],.rk button[data-dir],.rk button[data-act]')){
      const op=b.dataset.op;
      b.disabled=pending||(!car.online&&op!=='status')||(!state.writable&&!['maps','status','download'].includes(op))
        ||(op==='acquire'?car.owned:(!b.dataset.act&&!['status','maps','download'].includes(op)&&!car.owned))
        ||(['fork','soft_reset'].includes(op)&&!state.simulated);
    }
  }
  $('rk-vehicle').onchange=()=>{options('rk-source',[]);render();};
  async function refresh(){
    const ticket=++revision;
    try{
      const next=await request('/api/field/state');
      if(ticket===revision){state=next;render();}
    }catch(e){
      if(ticket===revision){
        state=null;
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
      result(body.orders?'已登记，请核对执行记录。':body.op==='result'?'地图已存为草稿 #'+data.id:
        '请求结果（执行状态以回读为准） '+JSON.stringify(data,null,2));
    }catch(e){result(e.message);}
    finally{pending=false;await refresh();}
  }
  $('rk-controls').onclick=e=>{
    const b=e.target.closest('button');
    if(!b||!state)return;
    const op=b.dataset.op||'jog', vehicle=$('rk-vehicle').value;
    if(['soft_reset','release','locate','scan','fork'].includes(op)&&!confirm('确认对 '+vehicle+' 执行「'+b.textContent+'」？'))return;
    send('controller',{op,vehicle,direction:b.dataset.dir,name:$('rk-source').value,
      amount:Number($(op==='translate'?'rk-distance':'rk-degrees').value),radius:Number($('rk-radius').value),
      station:$('rk-location').value,angle:Number($('rk-angle').value),height:Number($('rk-height').value),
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
