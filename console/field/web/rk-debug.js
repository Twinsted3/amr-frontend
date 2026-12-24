/* The CAS debug shell and position canvas are shared. This adapter only runs for configured controllers. */
(() => {
  const root = $('debug-workspace');
  const one = selector => root.querySelector(selector);
  const all = selector => [...root.querySelectorAll(selector)];
  function extra(parent,tag,attributes,text='') {
    const el = Object.assign(document.createElement(tag),attributes,{textContent:text});
    parent.append(el);
    return el;
  }
  function button(parent,op,text,style='') {
    const b=extra(parent,'button',{type:'button',disabled:true,className:style},text);
    b.dataset.rk=op;
    return b;
  }
  function select(parent,id,caption) {
    const field=extra(parent,'label',{className:'rk-select'},caption);
    return extra(field,'select',{id});
  }
  function choices(select,items,first) {
    setMarkup(select,(first?'<option value="">'+escape(first)+'</option>':'')+
      items.map(value=>'<option value="'+escape(value)+'">'+escape(value)+'</option>').join(''));
  }
  const session=one('.debug-session');
  const status=$('debug-control-status');
  const tools=extra(session,'div',{className:'rk-actions'});
  const connect=button(tools,'connect','连接');
  const include=button(tools,'include','纳入调度');
  button(tools,'status','查询控制器');
  button(tools,'verify','复核车况');
  const diagnosis=button(tools,'diagnose','运行诊断');
  const clearErrors=button(tools,'clear_errors','复核后清错');
  const checkLocation=button(tools,'check_location','复核定位');
  checkLocation.hidden=true;
  const verifyDevice=button(tools,'verify_device','核对未决调试');
  const verifyObstacles=button(tools,'verify_obstacles','核对动态障碍物');
  verifyObstacles.hidden=true;
  tools.append(debugHalt);
  debugHalt.dataset.rk='stop';
  debugHalt.textContent='停止点动';
  const result=extra(session,'output',{id:'rk-result',hidden:true});
  const lockNote=one('.debug-control-side section .debug-note');
  for(const b of all('[data-rk=acquire]')){
    b.textContent='申请控制权';
    b.title='不抢占其他控制方';
  }
  for(const b of all('[data-debug-action]')){
    const action=b.dataset.debugAction;
    if(['raise','lower'].includes(action))b.dataset.rk=action;
    else if(['forward','reverse','left','right'].includes(action))b.dataset.rk='jog';
  }
  for(const el of all('[name=linear_mps]'))el.max='0.10';
  for(const el of all('[name=angular_rad_s]')){el.max='0.05';el.value='0.05';}
  const mapping=$('mapping-readiness');
  const sync=button(mapping.previousElementSibling,'scan_sync','核对扫图状态');
  const scanMode=select(mapping.parentElement,'rk-scan-type','扫描方式');
  for(const [id,label] of [['','按设备配置'],['1','2D 离线'],['2','2D 实时'],['3','3D 离线'],['4','3D 实时']])
    scanMode.add(new Option(label,id));
  const mapTools=extra(mapping.parentElement,'div',{className:'rk-actions',hidden:true});
  const source=select(mapTools,'rk-source','车端地图');
  button(mapTools,'download','下载至地图库');
  const preview=one('#debug-ros-map');
  $('debug-ros-title').textContent='实时扫图';
  const frame=extra(preview,'img',{id:'rk-image',alt:'当前控制器扫图',hidden:true});
  const imageTime=one('#debug-ros-map p');
  imageTime.id='rk-image-time';
  const cloud=extra(preview,'canvas',{id:'rk-cloud',width:820,height:642,hidden:true});
  cloud.setAttribute('aria-label','激光测距三维点云，俯视投影，颜色代表高度');
  function projectScan(showScan,session){
    cloud.hidden=!showScan;
    if(!showScan){
      if(imageTime.dataset.cloud){delete imageTime.dataset.cloud;imageTime.textContent='当前车辆未提供实时地图反馈';}
      return;
    }
    imageTime.dataset.cloud='yes';
    const xyz=session?.latest?.xyz||[];
    if(!xyz.length){cloud.hidden=true;imageTime.textContent='等待控制器发送三维坐标';return;}
    const ctx=cloud.getContext('2d'),w=cloud.width,h=cloud.height;
    ctx.fillStyle='#102844';ctx.fillRect(0,0,w,h);
    const radius=Math.max(1,...xyz.map(([x,y])=>Math.max(Math.abs(x),Math.abs(y))));
    const scale=Math.min(w-70,h-90)/2/radius;
    const zMin=Math.min(...xyz.map(r=>r[2])),zMax=Math.max(...xyz.map(r=>r[2]));
    ctx.save();ctx.translate(w/2,h/2+6);
    for(let i=-10;i<=10;i++){
      ctx.strokeStyle=i?'#1f3b59':'#527292';
      ctx.beginPath();ctx.moveTo(i*radius*scale/5,-h/2);ctx.lineTo(i*radius*scale/5,h/2);
      ctx.moveTo(-w/2,i*radius*scale/5);ctx.lineTo(w/2,i*radius*scale/5);ctx.stroke();
    }
    for(const [x,y,z] of xyz){
      ctx.fillStyle='hsl('+(193-151*(z-zMin)/Math.max(.001,zMax-zMin))+' 90% 64%)';
      ctx.beginPath();ctx.arc(x*scale,-y*scale,3.6,0,Math.PI*2);ctx.fill();
    }
    ctx.fillStyle='white';ctx.beginPath();ctx.arc(0,0,6,0,Math.PI*2);ctx.fill();ctx.restore();
    ctx.font='21px "Microsoft YaHei",sans-serif';
    ctx.fillText('俯视投影   ·   '+xyz.length+' 个采样点',18,30);
    ctx.font='18px "Microsoft YaHei",sans-serif';
    ctx.fillText('网格 '+(radius/5).toFixed(2)+' m',18,h-14);
    ctx.fillStyle='#59dafa';ctx.fillText('低 '+zMin.toFixed(2)+' m',w-234,h-14);
    ctx.fillStyle='#ffce50';ctx.fillText('高 '+zMax.toFixed(2)+' m',w-114,h-14);
    imageTime.textContent=(data.simulated?'模拟点云':'实时点云')+' · '+session.protocol+' · 第 '+session.received+' 帧';
  }
  const pose=one('.debug-pose');
  pose.disabled=false;
  const station=select(pose,'rk-location','站点');
  pose.prepend(station.parentElement);
  const [x,y,angle]=pose.querySelectorAll('input');
  x.id='rk-x';y.id='rk-y';angle.id='rk-angle';angle.value='0';
  pose.nextElementSibling.textContent='可在车辆位置调整中点击地图选点，核对后再手动重定位。';
  const motion=one('.debug-motion[disabled]');
  motion.disabled=false;
  const nav=motion.querySelector('.debug-note');
  for(const [i,row] of all('.debug-nav-row').entries()){
    row.querySelectorAll('input').forEach((input,k)=>{input.value=[[.1,.2],[10,.1],[2,10,.05]][i][k];});
  }
  one('.debug-fork-target').disabled=false;
  const height=one('.debug-fork-target input');
  height.id='rk-height';height.min='.085';height.max='1.6';height.value='.22';
  button(one('.debug-fork form'),'fork_stop','停止货叉','debug-stop');
  $('debug-fork-feedback').nextElementSibling.textContent='升降步长 0.05 m。仅限已核准的空载车辆。';
  const bar=one('.debug-charge-bar');
  const cp=select(bar,'rk-cp','充电点'), leave=select(bar,'rk-leave','驶离站');
  const power=one('.debug-charge-bar .debug-note');
  power.id='rk-power';
  bar.append(power);
  const details=extra(root,'details',{className:'rk-details'});
  extra(details,'summary',{},'联调日志');
  const log=extra(details,'pre',{});
  details.ontoggle=async()=>{
    if(!details.open||!name)return;
    try{
      const data=await request('/api/field/events');
      log.textContent=data.events.filter(e=>e.vehicle===name).map(e=>[formatTime(e.at),e.event,e.detail].join('  ')).join('\n')||'暂无记录';
    }catch(e){log.textContent=e.message;}
  };
  // Delegate only to the original CAS controls. A stale or relabelled button
  // must never become an arbitrary controller request via its data attributes.
  const bindings=new Map();
  function bind(b,op){
    b.dataset.rk=op;
    bindings.set(b,{op,action:b.dataset.debugAction});
  }
  for(const b of all('button[data-rk]'))bind(b,b.dataset.rk);
  let name,alias,data,pending=false,revision=0,timer,playing=false,mapId,pointStart;
  const car=()=>data?.vehicles?.[name];
  const entry=()=>data?.roster.entries[name];
  const job=()=>data.tasks.find(j=>j.kind==='charge'&&(j.vehicle||j.spec.robot)===name&&
    !['succeeded','cancelled','failed','rejected'].includes(j.state));
  function show(message,error=false) {
    result.textContent=message;
    result.hidden=false;
    result.classList.toggle('is-error',error);
  }
  function camera(on){
    if(on===playing)return;
    playing=on;clearTimeout(timer);frame.hidden=true;frame.removeAttribute('src');
    imageTime.textContent=on?'正在接收扫图画面':'当前车辆未提供实时地图反馈';
    if(!on)return;
    const load=()=>{if(playing)frame.src='/api/field/scan.png?vehicle='+encodeURIComponent(name)+'&t='+Date.now();};
    frame.onload=frame.onerror=e=>{
      if(!playing)return;
      frame.hidden=e.type==='error';
      imageTime.textContent=frame.hidden?'预览暂不可用，可继续核对扫图状态':
        (data.simulated?'模拟扫描':'实时扫描')+' · '+new Date().toLocaleTimeString();
      timer=setTimeout(load,850);
    };
    load();
  }
  function offline(reason='服务连接中断，操作已停用'){
    revision++;data=null;camera(false);
    projectScan(false);
    for(const b of bindings.keys())b.disabled=true;
    status.textContent=reason;
    lockNote.textContent='控制权未确认';
    nav.textContent=power.textContent=mapping.textContent='等待更新';
    $('debug-fork-feedback').textContent='货叉高度未确认';
    for(const key of ['state','battery','voltage','current','temperature','duration'])$('debug-charge-'+key).textContent='未上报';
    $('debug-charge-gauge').style.setProperty('--battery-charge','0%');
  }
  function paint(){
    const v=car(),r=entry();
    if(!v||!r){offline('车辆已移除，请退出调试');return;}
    const scan=data.scan, ownScan=scan.vehicle===name;
    const active=ownScan&&scan.state==='scanning';
    const task=job(),connected=r.connected;
    const own=v.online&&v.owned;
    const obstacles=data.user_obstacles;
    const review=obstacles?.pending;
    const restricted=Boolean(review?.ticket||obstacles?.protected||obstacles?.fault);
    const writable=data.writable&&!data.error;
    const motionAllowed=writable&&data.motion&&own;
    const debugEmpty=motionAllowed&&v.fork?.fork_pressure_actual===0&&(!v.reach_limit_m||
      (v.fork.forward_in_place===true&&v.fork.forward_val===0));
    const map=data.active_map_id;
    if(mapId!==map){mapId=map;x.value=y.value='';}
    const shop=data.workshop;
    const workshop=data.deployment?.scope==='workshop', survey=data.deployment?.scope==='survey';
    $('debug-fork-feedback').nextElementSibling.textContent=workshop?'分色调度时由搬运任务控制货叉，手动升降请使用单车调试。':'升降步长 0.05 m。仅限已核准的空载车辆。';
    if(shop){
      const allowed=(k,roles)=>shop.stations[k]?.[0]===shop.cars[name]&&
        (roles.includes(shop.stations[k][1])||k===shop.homes[name]);
      const parking=data.stations.filter(k=>allowed(k,['wait','store']));
      choices(station,[shop.homes[name],...parking.filter(k=>k!==shop.homes[name])]);
      choices(cp,data.stations.filter(k=>shop.stations[k]?.[0]===shop.cars[name]&&data.point_types[k]==='ChargePoint'));
      choices(leave,parking);
      angle.value=String(shop.headings?.[station.value]?.[0]??0);
      pose.nextElementSibling.textContent='车间图按已标定朝向定位，仅可选择本车初始位或同色空闲待停点。';
    }else{
      choices(station,data.stations,'自动定位');
      choices(cp,data.stations.filter(k=>data.point_types[k]==='ChargePoint'));
      choices(leave,data.stations.filter(k=>data.point_types[k]==='LocationMark'));
    }
    x.disabled=y.disabled=angle.disabled=Boolean(shop);
    bind(connect,connected?'disconnect':'connect');
    connect.textContent=connected?'断开':'连接';
    bind(include,r.enabled?'exclude':'include');
    include.textContent=r.enabled?'退出调度':'纳入调度';
    status.textContent=[name,v.online?'在线':connected?'等待推送':'已断开',r.enabled?'调度已启用':'未纳入调度',
      v.emergency||v.soft?'急停':v.blocked?'阻挡':v.online?(v.stopped?'已停稳':'运动中'):'',
      v.localization_valid===true?'实时反馈已定位':'实时反馈待定位',data.active_map_name||'无生效地图',!data.writable?'只读':''].filter(Boolean).join(' · ');
    lockNote.textContent=own?'已持有控制权':v.owner?'其他控制方 '+v.owner:'未持有控制权';
    mapping.textContent=scan.vehicle?scan.vehicle+' · '+({starting:'等待确认',scanning:'扫图中',building:'等待获取建图结果'})[scan.state]:
      '获取建图结果后，在地图管理中编辑站点和路线。';
    sync.hidden=!ownScan||!['starting','building'].includes(scan.state);
    scanMode.parentElement.hidden=!v.spatial_maps;
    scanMode.disabled=pending||!!scan.vehicle;
    const placing=data.location_pending?.vehicle;
    checkLocation.hidden=placing!==name;
    if(placing)status.textContent+=' · '+placing+' 定位未决，复核只查询原车';
    verifyDevice.hidden=data.device_intent?.vehicle!==name;
    verifyObstacles.hidden=review?.vehicle!==name||!review.ticket;
    if(review?.ticket)status.textContent+=' · 动态障碍物待核对 '+review.vehicle+' / '+review.ticket;
    else if(restricted)status.textContent+=' · 动态障碍物限制单车运动和扫图';
    const stats=v.map_log?.session;
    if(ownScan&&stats?.received)mapping.textContent+=' · '+stats.protocol+' '+stats.received+' 帧，'+
      (scan.mode===4?stats.points3d+' 个三维点':stats.beams+' 束测距')+(stats.invalid?'，异常 '+stats.invalid+' 帧':'');
    camera(Boolean(own&&data.preview&&active&&[1,2].includes(v.scan)));
    projectScan(own&&active&&scan.mode===4,stats);
    const has=key=>Boolean(v.features?.includes(key));
    diagnosis.hidden=!v.operations?.includes('runtime');
    clearErrors.hidden=!v.operations?.includes('clear_errors');
    if(v.fault)status.textContent+=' · '+v.fault;
    nav.textContent=workshop?'单车点动和建图请使用单车调试。':has('manual_motion')?'单次点动 250 ms · 导航'+({0:'空闲',2:'运动中',3:'已暂停',4:'已结束',5:'异常',6:'已取消'})[v.navigation]:
      '点动限时 250 ms。定量调试未开放。';
    $('debug-fork-feedback').textContent=Number.isFinite(v.fork?.fork_height)?
      '货叉高度 '+v.fork.fork_height.toFixed(3)+' m'+(data.fork_request?.vehicle===name?' · 等待稳定':''):'货叉高度未上报';
    $('debug-charge-state').textContent=v.charging?'正在补能':v.charging===false?'未充电':'未上报';
    if(v.reach_limit_m)$('debug-fork-feedback').textContent+=' · 前移 '+
      (Number.isFinite(v.fork?.forward_val)?v.fork.forward_val.toFixed(3)+' m':'未上报')+
      (v.fork?.forward_in_place===true?' 已到位':' 待核实');
    debugMetric('debug-charge-battery',Number.isFinite(v.soc)?100*v.soc:null,'%',1);
    $('debug-charge-gauge').style.setProperty('--battery-charge',Number.isFinite(v.soc)?100*v.soc+'%':'0%');
    power.textContent=[v.attached?'桩位已接触':v.attached===false?'未接触桩位':'接触状态未知',
      v.charging?'正在补能':v.charging===false?'未充电':'充电状态未知',task?task.id:'无活动充电单',
      data.energy_wait?.[name],!has('charge')?'当前未核准自动充电':''].filter(Boolean).join(' · ');
    const reading=snapshot?.vehicles.find(p=>p.vehicle_id===name)?.telemetry?.vehicle;
    for(const [key,attr,unit] of [['voltage','charger_voltage',' V'],['current','charger_current',' A'],
      ['temperature','charger_temperature_c',' °C'],['duration','charge_minutes',' min']])
      debugMetric('debug-charge-'+key,reading?.[attr],unit,1);
    for(const [key,attr] of [['x','x'],['y','y'],['angle','angle'],['speed','vx'],['angular','w']])
      debugMetric('debug-position-'+key,reading?.[attr]);
    $('debug-position-frame').textContent='控制器 '+name+' · '+(v.map||'无已载地图');
    $('debug-position-stream-status').textContent=v.online?'控制器推送在线 · HTTP 刷新':'未收到有效推送';
    for(const [b,binding] of bindings){
      const {op}=binding;
      let ok=writable&&own;
      if(['connect','disconnect','exclude','include'].includes(op)){
        ok=writable&&!scan.vehicle&&({connect:!connected,disconnect:connected&&!r.enabled&&!own,
          exclude:connected&&r.enabled,include:motionAllowed&&map&&!r.enabled})[op];
      }else if(['status','verify','maps','download'].includes(op)){
        ok=connected&&(op==='status'||v.online)&&(op!=='download'||source.value);
      }else if(op==='diagnose')ok=v.online&&!diagnosis.hidden;
      else if(op==='clear_errors')ok=ok&&v.stopped&&v.errors?.length&&!clearErrors.hidden;
      else if(op==='acquire')ok=writable&&v.online&&!own&&!v.owner;
      else if(op==='check_location')ok=ok&&!checkLocation.hidden&&v.stopped&&map===data.location_pending?.map_id;
      else if(op==='verify_obstacles')ok=ok&&!verifyObstacles.hidden&&v.stopped&&map===review.map_id&&has('maintenance');
      else if(op==='scan')ok=ok&&!scan.vehicle;
      else if(op==='scan_sync')ok=ok&&!sync.hidden;
      else if(op==='verify_device')ok=ok&&!verifyDevice.hidden&&v.stopped&&
        v.station===data.device_intent.target&&
        (data.device_intent.action!=='single_test'||[0,4].includes(v.navigation));
      else if(op==='finish')ok=ok&&ownScan&&scan.state!=='building';
      else if(op==='result')ok=ok&&ownScan&&scan.state==='building';
      else if(op==='jog')ok=debugEmpty&&(!scan.vehicle||active&&!scan.mode)&&Object.keys(data.vehicles).length===1;
      else if(['locate','locate_xy','cancel_loc'].includes(op))ok=ok&&map&&!scan.vehicle&&!(shop&&op==='locate_xy');
      else if(op==='charge')ok=motionAllowed&&has('charge')&&map&&r.enabled&&cp.value&&leave.value&&!task;
      else if(op==='stop_charge')ok=motionAllowed&&has('charge')&&task?.power==='starting'&&v.charging;
      else if(['raise','lower','fork'].includes(op))ok=debugEmpty&&has('height')&&!scan.vehicle;
      else if(['translate','rotate','arc','cancel_debug'].includes(op))
        ok=motionAllowed&&(op==='cancel_debug'||debugEmpty)&&has('manual_motion')&&!scan.vehicle&&Object.keys(data.vehicles).length===1;
      else if(op==='soft_reset')ok=ok&&has('reset');
      else if(!['release','stop','soft_stop','fork_stop'].includes(op))ok=false;
      if(placing&&!['check_location','acquire','stop','fork_stop','soft_stop','status','verify','maps','diagnose'].includes(op)
          &&!(placing===name&&op==='cancel_loc'))ok=false;
      if(workshop&&['scan','jog','raise','lower','fork','translate','rotate','arc'].includes(op))ok=false;
      if(survey&&((op==='jog'&&!has('manual_motion'))||['translate','rotate','arc','include'].includes(op)))ok=false;
      if(restricted&&['scan','jog','translate','rotate','arc'].includes(op))ok=false;
      if(review?.ticket&&!['stop','fork_stop','soft_stop','status','verify','verify_obstacles','diagnose','maps','acquire'].includes(op))ok=false;
      binding.enabled=Boolean(!pending&&ok);
      b.disabled=!binding.enabled;
    }
  }

  async function refresh(profile){
    if (!profile || (name && name!==profile.vehicle_id)) {
      offline('车辆记录已变更，请退出调试');return;
    }
    name=profile.vehicle_id;alias=profile.name;
    $('debug-vehicle-title').textContent=alias+' - 调试模式';
    if(pending)return;
    const ticket=++revision;
    try{
      const latest=await request('/api/field/state');
      if(ticket!==revision)return;
      data=latest;paint();
    }catch(e){if(ticket===revision)offline(e.message);}
  }
  function parameters(b,op){
    const args={vehicle:name,op,map_id:data.active_map_id};
    const number=el=>{if(!Number.isFinite(el.valueAsNumber))throw new Error('请填写有效的调试参数');return el.valueAsNumber;};
    if(op==='jog'){
      args.direction=b.dataset.debugAction;
      args.speed=number(b.form.elements.linear_mps);
      if(b.form.elements.angular_rad_s)args.turn=number(b.form.elements.angular_rad_s);
    }
    if(['translate','rotate','arc'].includes(op)){
      const values=[...b.closest('.debug-nav-row').querySelectorAll('input')].map(number);
      if(op==='translate')[args.speed,args.amount]=values;
      if(op==='rotate')[args.amount,args.speed]=values;
      if(op==='arc')[args.radius,args.amount,args.speed]=values;
    }
    if(op==='locate'){args.station=station.value;if(!data.workshop)args.angle=number(angle);}
    if(op==='locate_xy'){args.op='locate';args.pose=[number(x),number(y),number(angle)];}
    if(op==='fork')args.height=number(height);
    if(op==='soft_reset')args.confirm=true;
    if(op==='scan'&&car().spatial_maps&&scanMode.value)args.slam_type=Number(scanMode.value);
    if(op==='verify_device')args.ticket=data.device_intent.ticket;
    if(op==='download')args.name=source.value;
    return args;
  }
  root.addEventListener('click',async event=>{
    const b=event.target.closest('[data-rk]');
    const binding=bindings.get(b);
    if(!binding?.enabled||!data||pending||b.disabled||b.hidden)return;
    const {op,action}=binding;
    if(b.dataset.rk!==op||b.dataset.debugAction!==action)return;
    if(['release','disconnect','include','scan','soft_reset','fork','raise','lower','locate','locate_xy',
      'charge','stop_charge','cancel_loc'].includes(op)&&!confirm('确认对 '+alias+'（'+name+'）执行「'+b.textContent+'」？'))return;
    pending=true;revision++;paint();show('等待控制器反馈…');
    try{
      if(op==='diagnose'){
        const reports={};
        for(const action of ['runtime','areas','ownership_history','brake','power_summary']){
          if(!car().operations?.includes(action))continue;
          const r=await request('/api/field/controller',{vehicle:name,op:'device',action});
          reports[action]=r.result;
        }
        show(JSON.stringify(reports,null,2));
      }else if(op==='verify_obstacles'){
        const record=data.user_obstacles.pending;
        const reason=prompt('核对 '+name+' · 图版 '+record.map_id+' · 原票据 '+record.ticket+
          ' · '+record.names.join('、')+'。填写核对说明，不重发原操作。');
        if(!reason?.trim()||!confirm('确认按当前地图、停稳反馈和控制器清单核对原票据 '+record.ticket+'？'))return;
        const answer=await request('/api/field/controller',{vehicle:name,op,reason:reason.trim(),confirm:true,
          ticket:record.ticket,map_id:record.map_id,revision:data.roster.revision});
        show(answer.confirmed?'已核实目标障碍物清单，未重发':'仍为原障碍物清单，原操作未生效，未重发');
      }else if(op==='clear_errors'){
        const reason=prompt('已人工查明并处理故障后，填写处理记录。操作仅清除 Error 报警。');
        if(!reason?.trim())return;
        if(!confirm('确认对 '+name+' 清除故障并重新核实报警？'))return;
        const answer=await request('/api/field/controller',{vehicle:name,op:'device',action:'clear_errors',
          reason:reason.trim(),confirm:true,map_id:data.active_map_id,revision:data.roster.revision,ticket:crypto.randomUUID()});
        show(answer.confirmed?'已回读确认故障清除':'未核实故障清除，请核对报警记录，禁止恢复作业',!answer.confirmed);
      }else if(['connect','disconnect','include','exclude'].includes(op)){
        await request('/api/field/roster',{op,id:name,revision:data.roster.revision});
        show('车辆清单已更新');
      }else if(['charge','stop_charge'].includes(op)){
        const body=op==='charge'?{map_id:data.active_map_id,orders:[{id:'CP-'+crypto.randomUUID(),
          type:'charge',robot:name,target:cp.value,exit:leave.value}]}:{id:job().id,robot:name,operation:'stop_charge'};
        await request('/api/field/fleet/tasks',body);
        show(op==='charge'?'充电任务已登记':'等待停供确认和驶离');
      }else{
        const r=await request('/api/field/controller',parameters(b,op));
        if(op==='maps'){choices(source,r.maps||[]);mapTools.hidden=!source.value;}
        const notes={acquire:'已核实本服务持有控制权',release:'已确认控制权释放',scan:'控制器正在扫图',
          finish:'等待建图结果',result:'地图已存为草稿 #'+r.id+(r.representation?' · '+r.representation:''),
          verify_device:r.confirmed?'已核对调试终态与空载停靠':'未核实调试结果',
          maps:'控制器地图 '+(r.maps||[]).length+' 张',download:'已保存地图 #'+r.id,
          jog:'限时点动请求已发送',stop:r.confirmed?'已确认停止点动并停稳':'尚未核实点动停止',
          soft_stop:r.confirmed?'已确认软急停和停稳':'软急停或停稳未核实，请立即现场核对',
          soft_reset:r.confirmed?'软急停已复位，车辆停稳':'未核实软急停复位',
          check_location:r.confirmed?'已复核定位状态，未重发指令':r.detail,
          cancel_loc:r.confirmed?'已取消重定位':'取消定位待核对',fork_stop:'等待货叉停稳反馈',
          scan_sync:r.state==='scanning'?'已恢复扫图状态，未重发指令':'已核实控制器空闲',
          cancel_debug:r.task_status===6?'调试已取消':'调试停止待确认'};
        if(['locate','locate_xy'].includes(op)){
          const verified=r.readback===true;
          show(verified?(r.confirmed?'定位查询和实时推送均已确认':'定位查询一致，等待推送'):'本次定位待核对，请检查站点、坐标、朝向与置信度',!verified);
        }
        else if(['raise','lower','fork'].includes(op)) show(r.confirmed?'叉高已核实 '+r.height+' m':'等待货叉高度稳定');
        else show(notes[op]||JSON.stringify(r,null,2));
      }
    }catch(e){show(e.message,true);}
    finally{
      pending=false;
      await poll().catch(()=>offline());
    }
  });
  canvas.addEventListener('pointerdown',e=>{pointStart=[e.clientX,e.clientY];});
  canvas.addEventListener('click',e=>{
    if(!pointStart||Math.hypot(e.clientX-pointStart[0],e.clientY-pointStart[1])>4||!geometry||!project||
       !mapId||debugSceneKey!=='library:'+mapId||!data||pending)return;
    const rect=canvas.getBoundingClientRect(),[ox,oy]=project([0,0]),unit=project([1,0])[0]-ox;
    if(!Number.isFinite(unit)||unit<=0)return;
    x.value=((e.clientX-rect.left-ox)/unit).toFixed(3);
    y.value=((oy-e.clientY+rect.top)/unit).toFixed(3);
    show('已选地图坐标 '+x.value+' / '+y.value+' m，请在车辆控制中核对朝向后手动重定位。');
  });
  window.addEventListener('pagehide',()=>camera(false));
  window.rkDebug={refresh,offline};
})();
