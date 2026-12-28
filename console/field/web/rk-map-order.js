/* Small CAS overview form. Picking a station only edits a draft. */
(() => {
  const canvas=$('map-canvas');
  if(!canvas)return;
  const opener=document.createElement('button');
  opener.id='rk-map-order';
  opener.type='button';
  opener.hidden=true;
  opener.textContent='地图派单';
  $('edit-current-map').before(opener);
  const form=document.createElement('form');
  form.className='rk-map-form';
  form.hidden=true;
  form.innerHTML=`
    <div class="rk-map-fields">
      <label>任务<select id="map-order-kind">
        <option value="transport">搬运</option><option value="move">空载到站</option><option value="charge">回桩充电</option>
      </select></label>
      <label>车辆<select id="map-order-robot"></select></label>
      <label>取货<select id="map-order-pick"></select></label>
      <label><span id="map-order-label">卸货</span><select id="map-order-target"></select></label>
      <button id="map-order-clear" type="button">清空选点</button>
      <button id="map-order-send" class="primary" type="submit" disabled>下发任务</button>
    </div>
    <div class="rk-map-feedback"><span id="map-order-hint" role="status"></span>
      <a id="map-order-track" hidden></a></div>`;
  canvas.closest('.canvas-wrap').before(form);
  const kind=$('map-order-kind'), robot=$('map-order-robot'), pick=$('map-order-pick');
  const target=$('map-order-target'), submit=$('map-order-send'), hint=$('map-order-hint');
  const track=$('map-order-track');
  let data, active=false, mid=null, pressed, pending=false, last=null, unclear=false;
  const labels={B:'蓝',Y:'黄',G:'绿'};
  const color=k=>data.workshop.stations[k]?.[0];
  const role=k=>data.workshop.stations[k]?.[1];
  const occupied=k=>Object.hasOwn(data.workshop.stock,k);
  const same=k=>!robot.value || data.workshop.cars[robot.value]===color(k);
  const canEdit=()=>active && data?.workshop && data.motion && data.writable && !data.error && !data.location_pending?.vehicle && !pending && !unclear;
  const ready=()=>canEdit() && mid===data.active_map_id && Boolean(target.value)
    && (kind.value!=='transport'||pick.value&&occupied(pick.value)&&!occupied(target.value))
    && (kind.value!=='charge'||Boolean(robot.value));
  function options(el,rows,empty){
    const key=JSON.stringify([empty,rows]);
    if(key===el.dataset.version)return;
    const old=el.value;
    el.replaceChildren(new Option(empty,''), ...rows.map(([k,title])=>new Option(title,k)));
    if(old&&rows.some(r=>r[0]===old))el.value=old;
    el.dataset.version=key;
  }
  function update(){
    const shop=data?.workshop;
    if(!shop||form.hidden)return;
    const cargo=kind.value==='transport', charging=kind.value==='charge';
    const current=robot.value;
    const cars=Object.keys(shop.cars).filter(n=>data.roster.entries[n]?.enabled);
    options(robot,cars.map(n=>[n,labels[shop.cars[n]]+' · '+n]),charging?'选择车辆':'自动选车');
    if(current&&robot.value!==current) pick.value=target.value='';
    pick.parentElement.hidden=!cargo;
    $('map-order-label').textContent=cargo?'卸货':charging?'充电桩':'到站';
    const choices=Object.keys(shop.stations).filter(same);
    const station=k=>[k,labels[color(k)]+' · '+k];
    options(pick,choices.filter(k=>role(k)==='work'&&occupied(k)).map(station),'点选有货工位');
    options(target,choices.filter(k=>cargo?role(k)==='work'&&!occupied(k)&&(!pick.value||color(pick.value)===color(k)):
      charging?role(k)==='plug':['wait','store'].includes(role(k))||shop.homes[robot.value]===k).map(station),
      cargo?'点选同色空位':charging?'点选充电桩':'点选待停位');
    for(const el of [kind,robot,pick,target,$('map-order-clear')])el.disabled=!canEdit();
    submit.disabled=!ready();
  }
  function guide(){
    if(form.hidden)return;
    hint.textContent=!canEdit()?'请核对调度权限、车辆及生效图版。':
      kind.value==='charge'?'选择车辆和同色充电桩。补能后自动驶离。':
      kind.value==='move'?'点击同色待停位，指定车辆时也可选择本车车位。':
      '依次点击有货和空闲作业位。卸货后自动选择停靠位。';
  }
  function clear(){
    pick.value=target.value='';
    update();guide();redrawMap();
  }
  opener.onclick=()=>{
    form.hidden=!form.hidden;
    opener.textContent=form.hidden?'地图派单':'收起派单';
    opener.setAttribute('aria-expanded',String(!form.hidden));
    clear();
  };
  kind.onchange=robot.onchange=clear;
  pick.onchange=()=>{target.value='';update();guide();redrawMap();};
  target.onchange=()=>{update();guide();redrawMap();};
  $('map-order-clear').onclick=clear;
  canvas.addEventListener('pointerdown',e=>{
    pressed=e.isPrimary&&e.button===0?[e.clientX,e.clientY,e.pointerId]:null;
  });
  canvas.addEventListener('pointermove',e=>{
    if(pressed&&Math.hypot(e.clientX-pressed[0],e.clientY-pressed[1])>4)pressed=null;
  });
  canvas.addEventListener('pointercancel',()=>{pressed=null;});
  canvas.addEventListener('pointerup',e=>{
    const start=pressed;pressed=null;
    if(form.hidden||!start||e.pointerId!==start[2]||!canEdit()||!geometry||!project)return;
    const box=canvas.getBoundingClientRect();
    const choose=kind.value==='transport'&&!pick.value?pick:target;
    // Do not snap across a closer ineligible or ambiguously overlapping station.
    const points=Object.entries(geometry.stations).map(([name,xy])=>{
      const [x,y]=project(xy);
      return [name,Math.hypot(e.clientX-box.left-x, e.clientY-box.top-y)];
    }).filter(p=>p[1]<12).sort((a,b)=>a[1]-b[1]);
    if(!points.length||!Array.from(choose.options).some(o=>o.value===points[0][0])||
        points.length>1&&points[1][1]-points[0][1]<1.5){
      hint.textContent='未能唯一确定可用站点，请放大地图或通过列表选点。';return;
    }
    choose.value=points[0][0];
    choose.onchange();
  });
  document.addEventListener('field-overview-draw',e=>{
    if(form.hidden||!data?.workshop||!active)return;
    const {context,project}=e.detail;
    context.save();
    for(const [name,label] of [[pick.value,'取'],[target.value,kind.value==='transport'?'卸':'至']]){
      if(!name||!geometry?.stations[name])continue;
      const [x,y]=project(geometry.stations[name]);
      const from=label==='取', info=label+' '+name;
      context.font='bold 13px sans-serif';
      const width=context.measureText(info).width+14;
      const tx=Math.max(3,Math.min(canvas.clientWidth-width-3,from?x-width-18:x+18));
      const ty=Math.max(3,Math.min(canvas.clientHeight-24,from?y-38:y+17));
      context.strokeStyle=from?'#c4f8ff':'#fff6c4';context.lineWidth=2;
      context.beginPath();context.arc(x,y,5,0,Math.PI*2);context.stroke();
      context.beginPath();context.moveTo(x,y);context.lineTo(from?tx+width:tx,ty+10);context.stroke();
      context.fillStyle=context.strokeStyle;context.fillRect(tx,ty,width,21);
      context.fillStyle='#113952';context.fillText(info,tx+7,ty+15);
    }
    context.restore();
  });
  form.onsubmit=async e=>{
    e.preventDefault();
    if(!ready())return;
    const order={type:kind.value,robot:robot.value||null,id:'MAP-'+crypto.randomUUID(),target:target.value,priority:0};
    if(order.type==='transport')order.pickup=pick.value;
    const message=[data.active_map_name,kind.selectedOptions[0].textContent,order.robot||'自动选车',
      [order.pickup,order.target].filter(Boolean).join(' → ')].join(' · ');
    if(!confirm('确认下发任务？\n'+message))return;
    pending=true;last=order.id;track.hidden=false;track.href='/tasks/fleet?job='+encodeURIComponent(last);
    track.textContent='核对原单 '+last;
    update();
    hint.textContent='正在提交，请等待回证。';
    window.dispatchEvent(new CustomEvent('amr-submit',{detail:[order.id]}));
    try{
      const response=await fetch('/api/field/fleet/tasks',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({map_id:mid,operation:'map_submit',orders:[order]})});
      const reply=await response.json();
      if(response.status===409&&reply.error){hint.textContent=reply.error;last=null;track.hidden=true;return;}
      if(!response.ok||reply.received!==1)throw Error();
      hint.textContent='已提交，等待车端确认。';
    }catch{
      unclear=true;hint.textContent='提交结果未确认，禁止重复提交。请按原单号核对。';
    }finally{
      // A lost HTTP reply can still mean the controller received this order.
      // Never re-arm its old choices when the state stream finds the order.
      if(last===order.id)pick.value=target.value='';
      pending=false;update();redrawMap();
    }
  };
  window.renderMapOrders=(s,valid)=>{
    data=s;active=valid;
    opener.hidden=!data?.workshop;opener.disabled=!valid||!s?.motion||pending;
    if(mid!==s?.active_map_id||!valid){
      pick.value=target.value='';
      if(!form.hidden&&!pending)hint.textContent='请核对生效图版并重新选点。';
      if(!valid){submit.disabled=true;for(const el of [pick,target,robot,kind])el.disabled=true;}
      mid=s?.active_map_id;
    }
    if(form.hidden)return;
    update();
    const job=last&&s?.tasks.find(j=>j.id===last);
    if(job&&!pending){
      unclear=false;
      const status={succeeded:'已完成',cancelled:'已取消',failed:'执行失败',rejected:'已拒绝',unknown:'等待核对'};
      const received=job.accepted_by || job.grant&&job.vehicle&&job.wire_sends?.some(x=>
        x.grant===job.grant&&x.vehicle===job.vehicle&&(x.reply_ns||x.feedback_ns&&x.feedback_states?.length&&
          x.feedback_states.every(k=>[1,2,3,4].includes(k))));
      hint.textContent='上一单 · '+(job.vehicle||job.accepted_by||'自动选车')+' · '+
        (status[job.state]||(received?(job.state==='queued'?'车端已确认，等待执行':'车端已确认'):'等待车端确认'));
    }
  };
})();
