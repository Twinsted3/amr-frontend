/* Order form and evidence views of the configured CAS fleet. */
function createOrderPanel(getState,send,options,labels,result,newId) {
  const names={move:'空载到站',return:'返程',standby:'待命',charge:'充电并驶离',transport:'物料搬运',
    inspection:'安全检查',maintenance:'维护保养',chain:'自定义任务'};
  const titles={insert_charge:'途中插充',interpose:'先办急单',cancel_at_stop:'停稳撤销',finish_cycle:'本轮后结束',normal:'普通',urgent:'加急',expedite:'插队',cancel:'取消',
    pause:'暂停',resume:'继续',replace:'替换目标',reassign:'转派',finish_standby:'结束待命',stop_after:'按段截停',
    receipt:'人工确认',resend:'同号重发',retry_leg:'核实未发段',redo:'新单重做',stop_charge:'中止补能',
    reset_paused:'暂停中复位',confirm_clear:'复核道路清场',review_dock:'复核工位超时',review_legacy_load:'复核旧单货物',
    approve_legacy_step:'确认续办旧单'};
  const empty=['move','return','standby'];
  const tr=(items,action='')=>'<tr>'+items.map(v=>'<td>'+escape(v)+'</td>').join('')+action+'</tr>';
  const byType=(s,kind)=>s.stations.filter(n=>s.point_types[n]===kind);
  const traceButton=j=>'<button data-trace="'+escape(j.id)+'">追溯</button>';
  const acts=j=>{
    const op=[], moving=empty.includes(j.kind), assigned=j.vehicle||j.accepted_by||j.spec.robot;
    const cars=Object.values(getState().vehicles).filter(c=>!assigned||c.id===assigned);
    const allows=f=>cars.some(c=>c.features?.includes(f));
    if(j.rotation_id)return j.state==='executing'?['pause']:j.state==='paused'?['resume']:[];
    if(j.onboard && !j.onboard.grant && (!j.accepted_by || j.onboard.withdrawing))return [];
    if(j.waiting_for)return ['cancel'];
    if(j.dependency&&!j.dependency.released_ns)return [];
    const canChange=!j.cut&&!j.gate&&!j.clearance&&!j.energy&&!j.exchange&&!j.yield_order;
    if(j.state==='holding')op.push('cancel');
    if(getState().workshop && ['executing','awaiting_road'].includes(j.state) && j.leg===0 &&
        canChange && !j.next_job && !j.dependency && (['move','return'].includes(j.kind) ||
        j.kind==='transport'&&j.phases?.[0]==='approach')){
      op.push('insert_charge','cancel_at_stop');
      if(getState().tasks.some(t=>t.state==='queued'&&t.spec.robot===j.vehicle&&t.priority===100&&
          t.received_ns>j.received_ns))op.push('interpose');
    }
    if(j.state==='queued'){
      if(!j.energy&&!j.yield_order&&allows('priority_change')){
        op.push(j.priority===100?'normal':'urgent');
        if(!j.urgent&&!j.exchange)op.push('expedite');
      }
      if(!j.exchange?.released_ns)op.push('cancel');
    }
    const stoppable=canChange&&moving&&j.state==='paused'&&allows('truncation')&&
      cars.some(c=>c.interfaces?.includes('routes'))&&j.progress.slice(0,-1).some(v=>v===1||v===3);
    if(['executing','paused'].includes(j.state)){
      if(j.legacy_pickup){
        if(allows('redispatch')&&allows('transport'))op.push('review_legacy_load');
      }else op.push(j.state==='paused'?'resume':'pause');
      if((moving||j.kind==='chain')&&!j.cut&&!['ForkHeight','ForkForward'].includes(j.segments?.at(-1)?.operation))op.push('cancel');
    }
    if(j.state==='paused'&&cars[0]?.soft&&allows('reset')&&allows('redispatch'))op.push('reset_paused');
    const held=getState().road_holds?.[j.vehicle]?.job===j.id;
    if(held&&allows('redispatch'))op.push('confirm_clear');
    if(stoppable)op.push('stop_after');
    if(allows('transfer')&&(stoppable||j.state==='holding'||(j.state==='queued'&&canChange))){
      if(moving)op.push('replace');
      if((moving||j.kind==='transport')&&Object.keys(getState().vehicles).length>1)op.push('reassign');
    }
    if(j.state==='standby')op.push('finish_standby');
    if(j.state==='awaiting_receipt')op.push('receipt');
    if(j.state==='unknown'&&j.dock_stopped&&allows('transport'))op.push('review_dock');
    if(j.state==='unknown'&&j.legacy_stopped&&allows('transport')&&allows('redispatch')){
      if(j.legacy_pickup)op.push('review_legacy_load');
      else if(j.legacy_hold&&j.legacy_review)op.push('approve_legacy_step');
    }
    if(j.state==='charging'&&j.power==='starting')op.push('stop_charge');
    if(j.state==='unknown'&&allows('redispatch')){
      if(j.missing&&j.kind==='move'&&!j.replayed&&!j.rejected_api&&canChange&&!j.cancel)op.push('resend');
      if(j.blocked_send&&allows(j.kind)&&(j.kind==='transport'||
         (j.kind==='charge'&&j.leg===1&&!j.power&&j.power_off_ns)))op.push('retry_leg');
    }
    if(!held&&['failed','cancelled'].includes(j.state)&&j.grant&&j.kind==='move'&&canChange&&allows('redispatch'))op.push('redo');
    if(j.spec.work?.repeats>1&&!j.finish_cycle&&['paused','executing','checking'].includes(j.state))op.push('finish_cycle');
    return op;
  };
  function cargoDetail(j){
    const c=j.custody, loc=c.station||'待核对';
    const round=j.spec.work?.repeats>1&&Number.isInteger(c.round)?'第 '+c.round+' 轮 · ':'';
    if(c.state==='pickup_pending')return round+'取货点 '+loc+' · 取货未确认，货物归属待核对';
    if(c.state==='mismatch'){
      const read=Array.isArray(c.observed)?(c.observed.join(',')||'空'):'无有效读数';
      return round+'RFID 不符 · 货物归属待核对 · 指定标签 '+(c.tag??'—')+' · 实读 '+read;
    }
    if(c.state==='dropoff_pending')return round+'卸货点 '+loc+' · 卸货未确认 · '+
      (c.holder?'上次确认在 '+c.holder:'货物归属待核对');
    if(!['aboard','at_station'].includes(c.state)||!c.holder)return round+'货物归属待核对';
    // A legacy review stores two sample timestamps in observed, not tag IDs.
    return round+'货物归属 '+c.holder+(c.tag!=null?' · RFID '+c.tag:'');
  }
  function detail(j,summary=false){
    const list=[j.road_hold&&getState()?.road_holds?.[j.vehicle]?.job!==j.id?'原车已核实清场':j.detail];
    if(getState()?.vehicles?.[j.vehicle]?.soft&&['executing','paused'].includes(j.state))
      list.push(j.state==='paused'?'软急停生效，请核实后复位':'软急停生效，须先暂停队列');
    if(j.custody)list.push(cargoDetail(j));
    if(j.exchange)list.push('交接 '+j.exchange.source+' → '+j.exchange.station+' → '+j.exchange.receiver);
    if(j.gate&&j.leg===0)list.push('等待线 '+j.gate);
    if(j.cut&&j.state==='paused') list.push('继续至 '+j.cut.target+' 停稳后核对');
    if(['executing','paused'].includes(j.state)&&!empty.includes(j.kind)&&j.kind!=='chain')
      list.push('须核实作业与退出，不能直接撤销或改派');
    if(!summary&&j.selection?.reason)list.push(j.selection.reason);
    if(j.material_stage)list.push('托盘 '+j.material_stage.tag+' · '+j.material_stage.job+
      (j.material_stage.release?' 已核实清场及取卸位':' · 仅空驶至 '+j.approach_stop+'，未放行取货'));
    if(j.decision?.rank)list.push(j.decision.rank);
    if(!summary&&j.prior_onboard?.length)list.push('原车 '+j.prior_onboard.at(-1).order.vehicle+' 已核实撤回旧单');
    if(!summary&&j.dependency)list.push('前单 '+j.dependency.id+(j.dependency.released_ns?
      j.dependency.cut?' 已截停':' 已结束':'，连续路权保留中'));
    if(!summary&&!j.selection?.reason&&j.selection?.chosen?.finish_s!=null)list.push('预计 '+j.selection.chosen.finish_s+' s');
    return list.filter(Boolean).join(' · ')||'—';
  }
  const stateName=j=>j.state==='queued'&&j.accepted_by?'已接单，等待执行':j.state==='awaiting_road'&&j.bay_stop?'等待驶离':labels[j.state]||j.state;
  function jobTable(rows,active) {
    return table(['订单 / 类型','车辆','途经站点','状态','详情','操作'],rows.map(j=>{
      const buttons=active?acts(j).map(op=>'<button data-job="'+escape(j.id)+'" data-act="'+op+'">'+titles[op]+'</button>').join(''):'';
      const route=j.gate&&j.leg===0?[j.gate,j.spec.target]:[...j.goals];
      if (j.auto_park && !j.vehicle && route.at(-1)===j.spec.exit) route[route.length-1]='自动停靠';
      const received=!!(j.accepted_by || j.grant && j.vehicle && j.wire_sends?.some(x=>
        x.grant===j.grant && x.vehicle===j.vehicle &&
        (x.reply_ns || x.feedback_ns && x.feedback_states?.length && x.feedback_states.every(k=>[1,2,3,4].includes(k)))));
      return '<tr data-order="'+escape(j.id)+'" data-received="'+received+'"><td>'+escape(j.id)+'<small>'+escape(names[j.kind]||j.kind)+
        ' · '+(j.urgent?'插队':j.priority===100?'紧急':j.priority===-100?'低':'普通')+'</small></td>'+
        [j.vehicle||j.accepted_by||j.spec.robot||'自动',route.join(' → '),stateName(j)+(received?' · 已回证':'')+
          (j.spec.work?.repeats>1?' · '+(j.rounds_done||0)+'/'+j.spec.work.repeats:''),detail(j)]
        .map(v=>'<td>'+escape(v)+'</td>').join('')+'<td>'+buttons+traceButton(j)+'</td></tr>';
    }));
  }
  let lastMap, draft=[], dialogJob, selectedAction, cursor, historyQuery='', searchVersion=0;
  let linkedJob=new URLSearchParams(location.search).get('job');
  function inputState() {
    const s=getState();
    if(!s)return;
    const mode=$('rk-kind').value, cargo=mode==='transport', wait=mode==='standby';
    const transfer=$('rk-transfer').value, more=cargo&&transfer==='more', handover=cargo&&transfer==='handover';
    const zone=s.workshop, color=zone?.cars[$('rk-robot').value];
    const same=k=>!zone||!color||zone.stations[k]?.[0]===color;
    const first=$('rk-robot').value;
    const lm=byType(s,'LocationMark').filter(k=>same(k)&&(!zone||
           ['wait','store'].includes(zone.stations[k][1])||
           zone.stations[k][1]==='home'&&!handover&&(!first||zone.homes[first]===k))),
          ap=byType(s,'ActionPoint').filter(same),cp=byType(s,'ChargePoint').filter(same);
    const targetKind=cargo?ap:mode==='charge'?cp:lm;
    options('rk-target',targetKind);
    options('rk-pick',ap);
    options('rk-handover',ap);
    options('rk-second',Object.keys(s.vehicles).filter(n=>n!==first&&(!color||zone.cars[n]===color)),'请选择');
    // A relay has two separate drivers. Keep a valid explicit exit when
    // switching the form, and never silently substitute the other car's home.
    const parking=(id,values,placeholder)=>{
      const selected=$(id).value;
      options(id,values,placeholder);
      if(selected&&values.includes(selected))$(id).value=selected;
    };
    const homeFor=n=>zone&&handover&&zone.homes[n]?[...lm,zone.homes[n]]:lm;
    parking('rk-first-exit',homeFor(first));
    parking('rk-exit',homeFor($('rk-second').value),zone?'自动停靠':undefined);
    options('rk-model',[...new Set(s.roster.catalog.map(r=>r.model))],'不限车型');
    $('rk-wait-label').hidden=!wait;
    $('rk-wait').disabled=!wait;
    $('rk-cargo').hidden=$('rk-pick-label').hidden=!cargo;
    $('rk-mass').disabled=!cargo;
    const modelFile=cargo&&Object.values(s.vehicles).some(v=>v.features?.includes('pallet_recognition')&&
      v.interfaces?.includes('resources'));
    $('rk-recfile').disabled=$('rk-recfile-label').hidden=!modelFile;
    $('rk-pairs').hidden=!more;
    $('rk-transfer-point').hidden=!handover;
    $('rk-tag').disabled=!handover;
    $('rk-exit-label').hidden=empty.includes(mode);
    let hint=wait?'0 秒表示等待人工结束。到站停稳后进入待命，车辆不会接收新任务。':
      handover?'请指定首车、交接点、首车清场站和接续车。两车须核实库位及 RFID'+
        (zone?'，各自停靠不同车位。可为接续车选择自动停靠。':'。'):
      more?'附加取卸在第一组完成后执行，最后统一驶离。每对用逗号隔开，多组用 / 分隔。':
      cargo?'先到取货 AP，再到目标 AP 卸货，驶离至 LM 后才结束。':'';
    if(!s.active_map_id)hint='请先应用地图并确认车辆定位。';
    else if(!targetKind.length)hint='本图缺少该任务需要的目标站类型。';
    $('rk-hint').textContent=hint;
    $('rk-hint').hidden=!hint;
  }
  $('rk-kind').onchange=$('rk-transfer').onchange=$('rk-robot').onchange=$('rk-second').onchange=inputState;
  function buildOrder(){
    const type=$('rk-kind').value, s=getState();
    const order={type,id:$('rk-id').value.trim(),robot:$('rk-robot').value||null,
                 target:$('rk-target').value,priority:Number($('rk-priority').value)};
    if(!s?.active_map_id||!order.id||!order.target)throw Error('请核实图版、单号及目标站');
    if($('rk-model').value)order.model=$('rk-model').value;
    if(type==='standby')order.wait_s=$('rk-wait').valueAsNumber;
    if(!empty.includes(type)&&$('rk-exit').value)order.exit=$('rk-exit').value;
    if(type==='transport'){
      order.pickup=$('rk-pick').value;
      if($('rk-mass').value)order.weight_kg=$('rk-mass').valueAsNumber;
      if($('rk-pallet').value)order.pallet=$('rk-pallet').value;
      if(!$('rk-recfile').disabled&&$('rk-recfile').value.trim())order.recfile=$('rk-recfile').value.trim();
      if($('rk-transfer').value==='more'){
        order.additional=$('rk-extra').value.trim().split('/').map(value=>{
          const pair=value.split(/[,，]/).map(s=>s.trim());
          if(pair.length!==2||!pair.every(Boolean))throw Error('请逐组指定取货和卸货点');
          return {pickup:pair[0],target:pair[1]};
        });
      }
      if($('rk-transfer').value==='handover'){
        order.handover={station:$('rk-handover').value,exit:$('rk-first-exit').value,
                        robot:$('rk-second').value,rfid:$('rk-tag').valueAsNumber};
        if(!order.robot||!order.handover.robot||!Number.isInteger(order.handover.rfid))
          throw Error('须明确两台车和货物标签');
        if(s.workshop&&order.exit===order.handover.exit)throw Error('首车和接续车须选择不同的停靠位');
      }
    }
    return order;
  }
  function basket(){
    $('rk-batch').hidden=!draft.length;
    setMarkup($('rk-batch-list'),table(['单号','任务','车辆','目标','卸货后驶离','操作'],
      draft.map(({order},i)=>tr([order.id,names[order.type],order.robot||'自动',order.target,order.exit||'—'],
        '<td><button data-remove="'+i+'">移除</button></td>'))));
  }
  $('rk-order').onsubmit=e=>{
    e.preventDefault();
    try{send('fleet/tasks',{map_id:getState().active_map_id,orders:[buildOrder()]});}
    catch(e){result(e.message);}
  };
  $('rk-basket').onclick=()=>{
    if(!$('rk-order').reportValidity())return;
    try{
      const order=buildOrder();
      if(draft.length>=100||draft.some(e=>e.order.id===order.id))throw Error('单号重复或已达每批 100 单上限');
      draft.push({order,map:getState().active_map_id});
      $('rk-id').value=newId();
      basket();
    }catch(e){result(e.message);}
  };
  $('rk-batch-list').onclick=e=>{
    const button=e.target.closest('[data-remove]');
    if(button){draft.splice(Number(button.dataset.remove),1);basket();}
  };
  $('rk-clear-batch').onclick=()=>{draft=[];basket();};
  $('rk-submit-batch').onclick=async()=>{
    const mid=getState()?.active_map_id;
    if(!draft.length||!mid||draft.some(item=>item.map!==mid))return result('图版已变化，请检查暂存单据后重建批次');
    if(!confirm('确认一次提交 '+draft.length+' 单？'))return;
    if(await send('fleet/tasks',{map_id:mid,orders:draft.map(e=>e.order)})){draft=[];basket();}
  };
  function context(j,op) {
    return {id:j.id,robot:j.vehicle,grant:j.grant,revision:j.revision??0,
            map_id:j.map_id,operation:op,confirm:true};
  }
  function change(j,op){
    dialogJob=j;
    selectedAction=op;
    const state=getState();
    $('rk-action-title').textContent=titles[op]+' · '+j.id;
    const cut=j.state==='paused'&&['stop_after','replace','reassign'].includes(op);
    const descriptions={
      receipt:(state.simulated?'模拟工序。':'现场工序。')+'请核实作业完成、人员和设备已清场。提交记录后车辆将申请驶离。',
      resend:'核实 1110 返回的连续缺失后段，保留原授权和段号。只可重发一次。',
      retry_leg:j.kind==='charge'?'仅核实原桩已断电且从未发出的离桩段。核实原车与桩位后，确认将驶离。':
        '仅核实从未发出的搬运段。服务器将复查原车、货物、工位及路权。',
      review_dock:'核对超时工位、实际停车位置、货叉与实物归属，填写复核说明。服务器仍会复查原段终态。',
      review_legacy_load:'请核对旧单取货点 '+(j.spec.pickup||'')+'、原段 '+(j.legacy_pickup||'')+
        ' 和实物当前归属 '+(j.legacy_holder||'')+'。填写核对依据。复核仅记录归属，暂不发车。',
      approve_legacy_step:'实物归属 '+(j.legacy_review?.holder||'')+'。确认后系统将复查当前段，随后执行剩余行程或结单。',
      redo:'以新单号重新选车，原单和失败记录保留。',
      stop_charge:'确认中止本次补能，核实停止供电后才驶离。',
      reset_paused:'须先核实停车、周边和货物。仅解除该车软急停，确认仍处于暂停后才能另行继续。',
      confirm_clear:'仅在原车已经移回原授权普通站、空载且停稳后复核。此操作不移动或重定位车辆。',
      finish_standby:'结束待命后车辆可承接其他任务。'
    };
    $('rk-change-caption').textContent=(j.vehicle||j.spec.robot||'自动选车')+' · 图版 #'+j.map_id+' · '+
      (cut?'选择要停靠的中间站。后段取消经确认后，须在任务列表点继续，核实停车后才能变更。':
       descriptions[op]||'变更会保留原始请求、原授权和历史时间记录。');
    if(op==='retry_leg'&&j.segments?.length){
      $('rk-change-caption').textContent+=' 本批 '+j.segments[0].source_id+' → '+j.segments.at(-1).id+
        '，原首段号 '+j.blocked_send.task_id+'。';
    }
    $('rk-change-cut').hidden=!cut&&op!=='confirm_clear';
    $('rk-change-cut').firstChild.textContent=op==='confirm_clear'?'实停站 ':'截停点 ';
    $('rk-change-target').hidden=op!=='replace';
    $('rk-change-robot').hidden=op!=='reassign';
    $('rk-change-id').hidden=op!=='redo';
    $('rk-change-note').hidden=!['receipt','reset_paused','confirm_clear','review_dock','review_legacy_load'].includes(op);
    $('rk-change-status').textContent='';
    if(cut){
      const choices=j.segments.slice(0,-1).filter((s,i)=>[1,3].includes(j.progress[i]));
      $('rk-cut').replaceChildren(...choices.map(s=>new Option(s.id,s.task_id)));
    }
    if(op==='confirm_clear')$('rk-cut').replaceChildren(...j.road_hold.anchors
      .filter(n=>state.point_types[n]==='LocationMark').map(n=>new Option(n,n)));
    const zone=state.workshop, actor=j.vehicle||j.accepted_by||j.spec.robot, group=zone?.stations[j.spec.target]?.[0];
    options('rk-new-target',byType(state,'LocationMark').filter(n=>n!==j.spec.target&&(!group||
        zone.stations[n]?.[0]===group&&(['wait','store'].includes(zone.stations[n]?.[1])||
        zone.stations[n]?.[1]==='home'&&(!actor||zone.homes[actor]===n)))));
    options('rk-new-robot',Object.keys(state.vehicles).filter(n=>state.roster.entries[n].enabled&&n!==actor&&
        (!group||zone.cars[n]===group&&[j.spec.target,j.auto_park?null:j.spec.exit].every(k=>zone.stations[k]?.[1]!=='home'||zone.homes[n]===k))));
    $('rk-new-id').value=newId();
    $('rk-note').value='';
    $('rk-action').showModal();
  }
  $('rk-dismiss').onclick=()=>$('rk-action').close();
  $('rk-change').onsubmit=async e=>{
    e.preventDefault();
    const j=dialogJob, op=selectedAction;
    const now=getState()?.tasks.find(other=>other.id===j.id);
    if(!now||j.revision!==now.revision||j.grant!==now.grant||j.map_id!==getState().active_map_id){
      $('rk-change-status').textContent='单据或图版已变更，请返回后重新核实。';return;
    }
    const data=context(j,op);
    if(op==='confirm_clear')data.station=$('rk-cut').value;
    else if(!$('rk-change-cut').hidden)data.task_id=$('rk-cut').value;
    if(['reset_paused','confirm_clear'].includes(op))data.reason=$('rk-note').value.trim();
    if(op==='replace')data.target=$('rk-new-target').value;
    if(op==='reassign')data.new_robot=$('rk-new-robot').value;
    if(op==='receipt')data.note=$('rk-note').value.trim();
    if(op==='redo')data.new_id=$('rk-new-id').value.trim();
    if(op==='resend')data.task_id=j.missing.task_id;
    if(op==='retry_leg')data.task_id=j.blocked_send.task_id;
    if(op==='review_dock'){data.task_id=j.segments.at(-1).task_id;data.note=$('rk-note').value.trim();}
    if(op==='review_legacy_load'){data.task_id=j.legacy_pickup;data.holder=j.legacy_holder;data.note=$('rk-note').value.trim();}
    if(op==='approve_legacy_step'){data.task_id=j.legacy_review.segment;data.holder=j.legacy_review.holder;}
    $('rk-apply').disabled=true;
    if(await send('fleet/tasks',data))$('rk-action').close();
    else $('rk-change-status').textContent=$('rk-result').textContent;
    $('rk-apply').disabled=false;
  };
  function act(e){
    const trace=e.target.closest('button[data-trace]');
    if(trace)return showTrace(trace.dataset.trace);
    const button=e.target.closest('button[data-job]');
    if(!button)return;
    const {job:id,act:op}=button.dataset;
    const j=getState()?.tasks.find(j=>j.id===id);
    if(!j||!acts(j).includes(op))return result('单据已变化，请刷新状态');
    if(['insert_charge','interpose','cancel_at_stop'].includes(op)){
      const data=context(j,op);
      if(op==='interpose'){
        const next=getState().tasks.filter(t=>t.state==='queued'&&t.spec.robot===j.vehicle&&
          t.priority===100&&t.received_ns>j.received_ns);
        data.urgent_id=next.length===1?next[0].id:prompt('请输入待插入急单的单号',next[0]?.id||'');
        if(!data.urgent_id)return;
      }
      if(!confirm('确认在核准空载停点'+titles[op]+(data.urgent_id?' '+data.urgent_id:'')+'？车辆将核实已发路段及停车状态。'))return;
      return send('fleet/tasks',data);
    }
    if(['normal','urgent'].includes(op))return send('fleet/tasks',{...context(j,'priority'),priority:op==='urgent'?100:0});
    if(['cancel','pause','resume','expedite','finish_cycle'].includes(op)){
      if(op==='cancel'&&!confirm('确认撤销 '+id+'？'))return;
      return send('fleet/tasks',context(j,op));
    }
    change(j,op);
  }
  $('rk-jobs').onclick=$('rk-records').onclick=act;
  $('rk-close-detail').onclick=()=>$('rk-detail').close();
  function receiptTrace(j) {
    const batches = j.wire_sends || [];
    if (!batches.length && !j.dependency && !j.material_stage && !j.onboard) return '';
    let html='<h3>车辆受理与接续</h3>';
    if(j.onboard) {
      const ticket=j.onboard;
      html+='<p>'+escape(ticket.order.vehicle)+' · 前单 '+escape([ticket.order.predecessor,ticket.charging_parent].filter(Boolean).join(' → ')||'等待可用充电位')+
        ' · 车端接单号 '+escape(ticket.receipt?.task_id||'待核实')+
        ' · '+(ticket.grant?'已生成运动许可':'尚未授权行驶')+'</p>';
    }
    if (j.dependency) {
      const dep = j.dependency;
      const state = dep.released_ns ? dep.cut?'已从前单截停点接续':'已从前单接续' :
        j.state==='cancelling'?'正在核对撤销和前单停车':
        j.state==='accepted'&&dep.confirmed_ns?'已回读后单，等待前序终态':'正在核实车端队列';
      html+='<p>前单 '+escape(dep.id)+' · 接续点 '+escape(dep.end)+' · '+state+'</p>';
    }
    if (j.material_stage) {
      const stage=j.material_stage;
      html+='<p>实物前单 '+escape(stage.job)+' · 托盘 '+escape(stage.tag)+' · '+
        (stage.release ? '已核实卸货、驶离与库存' : '仅可空驶至 '+escape(j.approach_stop)+'，等待实物清场')+'</p>';
      if (stage.forecast) {
        html+='<p>选车时预计卸货后将与 '+escape(stage.forecast.waiting)+' 争用通道，进场前重新核对优先级。</p>';
      }
    }
    if (batches.length) {
      const status = {1:'排队',2:'执行',3:'暂停',4:'完成',5:'失败',6:'取消'};
      const rows=batches.map(batch=>{
        const current = batch.vehicle===j.vehicle && batch.grant && batch.grant===j.grant;
        const states = batch.feedback_states || [];
        const feedback = batch.feedback_ns && states.length && states.every(k=>[1,2,3,4].includes(k));
        const evidence = batch.reply_ns ? '13066 成功应答' : feedback ? '按原段回读' : '待核实';
        const readback = [...new Set(states.map(k=>status[k]||'未知'))].join('、');
        return tr([batch.vehicle, current?'当前':'历史', batch.sequence??'—', batch.task_id, evidence, readback||'—']);
      });
      html+=table(['车辆','授权','请求序号','该批首段号','受理依据','首次回读'],rows);
    }
    return html;
  }
  async function showTrace(id){
    try{
      const info=await request('/api/field/fleet/history?id='+encodeURIComponent(id));
      const j=info.jobs[0];
      if(!j)throw Error('未找到历史记录');
      $('rk-trace-title').textContent=id+' · '+stateName(j);
      let html='<p>图版 #'+escape(j.map_id)+' · 修订 '+escape(j.revision??0)+' · '+escape(detail(j,true))+'</p>';
      if(j.selection){
        const pick=j.selection;
        html+='<h3>选车依据 · 策略 #'+escape(pick.revision)+'</h3><p>'+escape([pick.rank, ...pick.basis].filter(Boolean).join(' · '))+'</p>';
        const seconds=value=>Number.isFinite(value)?value.toFixed(2):'—';
        html+=table(['候选','预计完工（秒）','前单剩余（秒）','行驶（m）','空驶（m）','预计剩余电量','专属排队单','代价'],
          [pick.chosen,...pick.alternatives].map((v,i)=>tr([(i?'':'已选 ')+v.robot,seconds(v.finish_s),
            v.after?seconds(v.remaining_s):'—',v.distance_m,v.empty_m,
            (v.predicted_soc*100).toFixed(1)+'%',v.queue,v.score])));
        if (Number.isFinite(pick.chosen.finish_s)) html+='<p>预计完工时间从选车时起算，包含预计等待。</p>';
        const excluded=Object.entries(pick.excluded).map(([why,n])=>why+' '+n+' 台').join('，');
        if(excluded)html+='<p>已排除 '+escape(excluded)+'</p>';
      }
      html+=receiptTrace(j);
      if(j.changes?.length)html+='<h3>任务变更</h3>'+table(['时间','操作','原车 / 目标','新车 / 目标','停车点'],
        j.changes.map(c=>tr([formatTime(c.at),titles[c.operation],(c.vehicle||c.before.robot||'自动')+' / '+c.before.target,
          (c.after.robot||'自动')+' / '+c.after.target,c.parked])));
      html+='<h3>授权与段号</h3>'+table(['车辆','授权','路线','段号'],
        info.intents.flatMap(g=>g.segments.map(s=>tr([g.vehicle,g.grant,s.source_id+' → '+s.id,s.task_id]))));
      if(j.kind==='charge'){
        const level=v=>Number.isFinite(v)?(v*100).toFixed(2)+'%':'—';
        const record=j.charge_entry;
        html+='<h3>补能与驶离</h3>'+table(['桩位','接桩电量','首次增量回读','请求停供时','停供','驶离'],
          [tr([j.spec.target,level(j.initial_soc),level(j.rise_soc),level(j.charged_soc??j.interrupted_soc),
            j.power_off_ns?'已确认':'未记录',j.charge_exit_ns?'已确认':'未记录'])]);
        if(record)html+='<p>已核实上游清场。进桩段 '+escape(record.last_edge.join(' → '))+
          ' 与离桩路线 '+escape(record.exit_route.map(e=>e.join(' → ')).join('、'))+
          (j.charge_exit_ns?' 保留至驶离确认。':' 仍受保护。')+'</p>';
      }
      if(j.dock_steps?.length){
        const phases={approach:'前置站',maneuver:'调姿',ingress:'倒入作业',egress:'正向清场'};
        html+='<h3>工位执行要求</h3>'+table(['工位','目标','工序','限速（m/s）','目标叉高（m）','限载（kg）','取货识别'],
          j.dock_steps.filter(v=>v.dock).map(v=>tr([v.dock,v.goal,phases[v.motion],v.max_speed,
            v.expected==null?'—':v.expected.toFixed(3),v.payload,v.recognize?'已要求':'—'])));
      }
      if(j.dock_reviews?.length)html+='<h3>工位超时复核</h3>'+table(['车辆','段号','复核记录'],
        j.dock_reviews.map(v=>tr([v.vehicle,v.task_id,v.note])));
      if(j.legacy_review)html+='<h3>旧单货物复核</h3>'+table(['车辆','取货段号','复核依据'],
        [tr([j.legacy_review.vehicle,j.legacy_review.segment,j.legacy_review.note])]);
      if(info.cargo.length)html+='<h3>取卸和驶离凭证</h3>'+table(['轮次','车辆','阶段','站点','货叉高度（m）','载荷（kg）','标签'],
        info.cargo.map(c=>tr([c.round??'—',c.vehicle,({pickup:'取货',legacy_load_review:'旧单复核',dropoff:'卸货',travel:'带货行驶',approach:'前置站',exit:'空载驶离'})[c.stage]||c.stage,c.station,c.height,c.mass,c.tag])));
      html+='<h3>最新事件</h3>'+table(['时间','车辆','状态','记录'],
        info.events.map(r=>tr([formatTime(r.at),r.vehicle,labels[r.event]||r.event,r.detail])));
      setMarkup($('rk-trace'),html);
      for(const grid of $('rk-trace').querySelectorAll('table')) {
        const heads=Array.from(grid.querySelectorAll('thead th'),th=>th.textContent);
        for(const row of grid.querySelectorAll('tbody tr')) {
          Array.from(row.cells).forEach((cell,i)=>{cell.dataset.rkLabel=heads[i]||'';});
        }
      }
      $('rk-raw').textContent=JSON.stringify(info,null,2);
      $('rk-detail').querySelector('details').open=false;
      $('rk-detail').showModal();
      $('rk-detail').scrollTop=0;
    }catch(error){result(error.message);}
  }
  $('rk-state-filter').replaceChildren(new Option('全部状态',''),
    ...Object.entries(labels).map(([k,label])=>new Option(label,k)));
  async function history(older){
    if(older&&!cursor)return;
    const version=++searchVersion;
    if(!older){
      const q=new URLSearchParams({limit:25});
      if($('rk-history-id').value.trim())q.set('id',$('rk-history-id').value.trim());
      if($('rk-state-filter').value)q.set('state',$('rk-state-filter').value);
      historyQuery=q.toString();
    }
    $('rk-older').disabled=true;
    try{
      const data=await request('/api/field/fleet/history?'+historyQuery+(older?'&before='+cursor:''));
      if(version!==searchVersion)return;
      cursor=data.before;
      $('rk-older').disabled=!cursor;
      setMarkup($('rk-records'),jobTable(data.jobs,false));
      $('rk-history-count').textContent='本页 '+data.jobs.length+' 条，'+(cursor?'可继续查阅更早记录':'已到末页');
    }catch(e){$('rk-history-count').textContent=e.message;}
  }
  $('rk-history').ontoggle=()=>{if($('rk-history').open)history(false);};
  if (location.hash==='#rk-history') $('rk-history').open=true;
  $('rk-search').onsubmit=e=>{e.preventDefault();history(false);};
  $('rk-older').onclick=()=>history(true);
  function roads(s,blocked){
    options('rk-road',s.path_names);
    const path=$('rk-road').value, restricted=s.closed_paths.includes(path);
    const unresolved=s.path_pending?.path;
    const ready=Object.values(s.vehicles).every(v=>v.interfaces?.includes('routes')&&v.features?.includes('closures'));
    const active=s.tasks.filter(j=>j.vehicle&&!['succeeded','cancelled','failed','rejected'].includes(j.state));
    const queued=s.deferred_path?.path;
    const locked=blocked||!path||!ready||!!queued||!!Object.keys(s.road_holds||{}).length||
      active.some(j=>j.gate||j.approach_stop||j.bay_pair)||s.traffic?.cases.some(c=>c.phase==='rotating');
    $('rk-close-road').textContent=active.length?'清场后关闭路线':'关闭路线';
    $('rk-open-road').textContent=active.length?'清场后恢复通行':'恢复通行';
    $('rk-withdraw').hidden=!queued;
    $('rk-withdraw').disabled=blocked||!!unresolved;
    $('rk-close-road').disabled=locked||restricted||!!unresolved&&(!s.path_pending.disabled||unresolved!==path);
    $('rk-open-road').disabled=locked||!restricted||!!unresolved&&(s.path_pending.disabled||unresolved!==path);
    $('rk-road-hint').textContent=unresolved?'存在未决路线 '+unresolved+'，仅限核对原操作':
      queued?'等待清场后切换 '+queued+'，尚未向车端写入':
      !ready?'需全车队启用 routes 接口和线路切换权限':locked?'请先确认地图、写权限及在途车辆清场':
      s.closed_paths.length?'已关闭 '+s.closed_paths.join('、'):'无禁行路线';
    controls(s,blocked,active);
  }
  for(const [button,operation] of [['rk-close-road','close_path'],['rk-open-road','open_path']]){
    $(button).onclick=()=>{
      const path=$('rk-road').value,map_id=getState()?.active_map_id;
      if(map_id&&path&&confirm('确认对图版 #'+map_id+' 的 '+path+' 执行「'+$(button).textContent+'」？'))
        send('fleet/tasks',{operation,path,map_id,confirm:true,defer:true});
    };
  }
  $('rk-road').onchange=()=>{if(getState())roads(getState(),!getState().motion);};
  $('rk-withdraw').onclick=()=>{
    const s=getState();
    if(s?.deferred_path?.path)send('fleet/tasks',{operation:'cancel_path_request',path:s.deferred_path.path,map_id:s.active_map_id,confirm:true});
  };
  function caseTable(cases){
    const phases={rotating:'让行中',protected:'保护停车',interrupted:'中断',resolved:'已解除'};
    return table(['车辆','阶段','让行站','说明'],cases.map(c=>tr([c.members.join('、'),phases[c.phase],
      c.plan?.[0].target,c.reason])),'暂无互等');
  }
  function controls(s,blocked,active){
    const policy=s.traffic;
    if(!policy)return;
    const frozen=blocked||!policy.editable||!!active.length||!!s.deferred_path?.path;
    $('rk-capacity').max=Object.keys(s.vehicles).length;
    $('rk-zone-save').disabled=frozen;
    const zones=Object.entries(policy.zones);
    $('rk-zones').hidden=!zones.length;
    setMarkup($('rk-zones'),table(['区域','覆盖站点','容量','操作'],zones.map(([n,z])=>
      tr([n,z.stations.join('、'),z.capacity],'<td><button data-release-zone="'+escape(n)+'">解除</button></td>'))));
    $('rk-zones').querySelectorAll('button').forEach(b=>b.disabled=frozen);
    options('rk-charger',byType(s,'ChargePoint'));
    const cp=$('rk-charger').value;
    $('rk-service').disabled=!cp||blocked||!policy.editable||active.some(j=>j.goals.includes(cp));
    $('rk-service').textContent=policy.chargers[cp]?'恢复可用':'隔离检修';
    $('rk-charger-hint').textContent=Object.entries(policy.chargers).map(([n,v])=>n+' · '+v.reason).join('，')||
      (cp?'未隔离充电桩':'当前无充电点');
    setMarkup($('rk-active-cases'),caseTable(policy.cases));
  }
  function control(operation,data){
    const s=getState();
    if(!s||!s.traffic?.editable)return;
    return send('fleet/tasks',{operation,...data,map_id:s.active_map_id,revision:s.traffic.revision,confirm:true});
  }
  $('rk-zone-form').onsubmit=e=>{
    e.preventDefault();
    const zone=$('rk-zone-name').value.trim();
    const stations=$('rk-zone-nodes').value.split(/[,，]/).map(x=>x.trim());
    if(confirm('确认更新区域 '+zone+' 的通行容量？'))control('set_traffic_zone',{zone,stations,capacity:$('rk-capacity').valueAsNumber});
  };
  $('rk-zones').onclick=e=>{
    const zone=e.target.closest('[data-release-zone]')?.dataset.releaseZone;
    if(zone&&confirm('确认解除 '+zone+' 的限流？'))control('set_traffic_zone',{zone,stations:[]});
  };
  $('rk-charger').onchange=()=>{if(getState())roads(getState(),!getState().motion);};
  $('rk-charger-form').onsubmit=e=>{
    e.preventDefault();
    const charger=$('rk-charger').value,available=!!getState()?.traffic?.chargers[charger];
    if(confirm('确认变更 '+charger+' 的检修状态？'))
      control('set_charger',{charger,available,reason:$('rk-service-note').value.trim()});
  };
  $('rk-case-log').onclick=async()=>{
    try{
      const data=await request('/api/field/fleet/traffic');
      setMarkup($('rk-cases'),caseTable(data.cases));
      $('rk-cases').hidden=false;
    }catch(e){result(e.message);}
  };
  let policyVersion=null;
  const coefficients=['travel','congestion','energy'];
  function loadPolicy(){
    const p=getState()?.policy;
    if(!p)return;
    policyVersion=p.revision;
    $('rk-algorithm').value=p.settings.mode;
    $('rk-age').value=p.settings.normal_wait_s;
    for(const name of coefficients)$('rk-'+name).value=p.settings.weights[name];
  }
  $('rk-load-policy').onclick=loadPolicy;
  $('rk-policy').onsubmit=async e=>{
    e.preventDefault();
    const s=getState();
    if(!s||!policyVersion||s.policy.revision!==policyVersion)return result('策略已变化，请重新读取后再调整。');
    const weights=Object.fromEntries(coefficients.map(name=>[name,$('rk-'+name).valueAsNumber]));
    if(!Object.values(weights).some(x=>x>0))return result('权重不能全为 0');
    if(!confirm('确认对后续派单应用新策略？'))return;
    const data=await send('fleet/tasks',{operation:'policy',revision:policyVersion,confirm:true,
      map_id:s.active_map_id,settings:{mode:$('rk-algorithm').value,weights,normal_wait_s:$('rk-age').valueAsNumber}});
    if(data)loadPolicy();
  };
  function policy(s,blocked){
    if(!policyVersion)loadPolicy();
    const p=s.policy;
    $('rk-policy-view').hidden=!p;
    if(!p)return;
    const stale=p.revision!==policyVersion;
    const mode=$('rk-algorithm').querySelector('[value="'+p.settings.mode+'"]').textContent;
    const summary=['distance','classic'].includes(p.settings.mode)?'按固定公式排序':
      '当前行驶、拥堵、电量权重 '+coefficients.map(k=>Number(p.effective[k]).toFixed(2)).join(' / ');
    $('rk-effective').textContent='生效策略 #'+p.revision+' · '+mode+' · '+summary+' · '+p.basis.join('，')+
      (stale?' · 策略已变化，请重新读取':'')+(!p.editable?' · 未开放策略修改':'');
    $('rk-save-policy').disabled=blocked||!p.editable||stale;
  }
  return function render(s,pending) {
    if(linkedJob){const id=linkedJob;linkedJob=null;void showTrace(id);}
    inputState();
    const cars=Object.values(s.vehicles);
    for(const option of $('rk-kind').options){
      const feature=['standby','return'].includes(option.value)?'parking':option.value;
      option.disabled=option.value!=='move'&&!cars.some(c=>c.features?.includes(feature)&&
        (!$('rk-robot').value||c.id===$('rk-robot').value));
    }
    setMarkup($('rk-jobs'),jobTable(s.tasks,true));
    if(lastMap&&lastMap!==s.active_map_id)result('图版已切换。请重新核实工位与暂存单据。');
    lastMap=s.active_map_id;
    const blocked=pending||!s.motion||!s.active_map_id||!!s.error;
    $('rk-submit').disabled=$('rk-basket').disabled=blocked||!$('rk-target').value||
      $('rk-kind').selectedOptions[0]?.disabled;
    $('rk-submit-batch').disabled=blocked;
    for(const b of document.querySelectorAll('#rk-batch button:not(#rk-submit-batch)'))b.disabled=pending;
    for(const b of document.querySelectorAll('#rk-jobs button[data-act]'))b.disabled=blocked;
    roads(s,blocked);
    policy(s,blocked);
  };
}
