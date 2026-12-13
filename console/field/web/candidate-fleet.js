'use strict';
const form = document.querySelector('#order');
const output = document.querySelector('#result');
const api = '/api/field/fleet';
let initialized = false;
let latest;
const resolveForm = document.querySelector('#resolve');
const controls = resolveForm.elements;
controls.operation.onchange = () => {
  const op = controls.operation.value;
  const visibility = {vehicle:!op.startsWith('map_'), job:['transfer','handoff','recheck'].includes(op),
    bay:op==='handoff', map:op==='map_save'};
  for (const label of resolveForm.querySelectorAll('[data-for]')) {
    label.style.display = visibility[label.dataset.for] ? '' : 'none';
  }
};
controls.operation.onchange();
resolveForm.onsubmit = async event => {
  event.preventDefault();
  if (!latest) return;
  const {operation, operator, evidence, reason, vehicle, task, bay, clearance, file} =
    Object.fromEntries(new FormData(resolveForm));
  const body = {operation, operator, evidence, reason};
  if (operation.startsWith('map_')) {
    body.expected = latest.map_version;
    if (operation==='map_save') {
      try {
        const spec = JSON.parse(await file.text());
        body.version = spec.version;
        body.document = spec.document;
        body.chargers = spec.chargers;
      } catch {
        output.textContent = '请选择包含版本号和 SMAP 文档的 JSON 文件';
        return;
      }
    } else {
      body.version = operation==='map_apply' ? latest.map_change.saved : latest.map_change.previous;
    }
  } else {
    body.robot = vehicle;
    if (['transfer','handoff','recheck'].includes(operation)) body.id = task;
    if (operation==='recheck') body.grant_id = latest.vehicles[vehicle]?.grant?.grant_id;
    if (operation==='handoff') Object.assign(body,{bay,clearance});
  }
  await submit(body);
};

async function submit(body) {
  try {
    const response = await fetch(api + '/tasks', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || response.statusText);
    output.textContent = value.tasks ? '已接收 ' + value.tasks.length + ' 项任务' : value.id + ' · ' + value.state;
    return true;
  } catch (error) {
    output.textContent = error.message;
  }
}

function line(parent, text) {
  const row = document.createElement('p');
  row.textContent = text;
  parent.append(row);
  return row;
}

function button(row, label, action) {
  const control = document.createElement('button');
  control.type = 'button';
  control.textContent = label;
  control.onclick = action;
  row.append(' ', control);
}

async function refresh() {
  try {
    const response = await fetch(api);
    if (!response.ok) throw new Error('无法读取车队账本');
    const state = await response.json();
    latest = state;
    if (!initialized) {
      for (const name of Object.keys(state.vehicles)) controls.vehicle.add(new Option(name,name));
      for (const name of state.stops) {
        controls.bay.add(new Option(name,name));
        controls.clearance.add(new Option(name,name));
      }
      form.elements.robot.add(new Option('统一分配', ''));
      for (const robot of Object.keys(state.vehicles)) form.elements.robot.add(new Option(robot, robot));
      for (const name of state.stops) {
        form.elements.pickup.add(new Option(name, name));
        form.elements.destination.add(new Option(name, name));
      }
      initialized = true;
    }
    const monitor = document.querySelector('#diagnostics');
    monitor.replaceChildren();
    const m = state.map_change, h = state.health;
    if (m && h) {
      line(monitor, ['地图 ' + m.phase, '候选 ' + (m.saved ?? '无'), '上一版 ' + (m.previous ?? '无'),
        m.target && '目标 ' + m.target, m.confirmed.join('、'), m.reason].filter(Boolean).join(' · '));
      line(monitor, [state.storage_fault ? '存储故障，已停止派发' : '账本修订 ' + state.revision,
        '剩余 ' + (h.storage_free == null ? '未知' : (h.storage_free / 1073741824).toFixed(2)+' GiB'),
        '排队 ' + h.queue,'未结许可 ' + h.grants,'待对账 ' + (h.outbox?.UNCERTAIN ?? 0)].join(' · '));
      if (Object.keys(h.backlog_s).length) line(monitor,'异常或积压（秒） ' + JSON.stringify(h.backlog_s));
      for (const e of state.audit.filter(e => ['operator_action','source_confirmed','map_rejected',
        'map_committed','map_reverted','map_rollback'].includes(e.event)).slice(-4)) {
        line(monitor,[e.event,e.robot,e.operator,e.result,e.owner,e.version,e.reason_detail].filter(Boolean).join(' · '));
      }
    }
    const sessions = document.querySelector('#sessions');
    sessions.replaceChildren();
    line(sessions, state.map_name + ' · V' + state.map_version + (state.fenced ? ' · 重启对账中' : ''));
    for (const [name, v] of Object.entries(state.vehicles)) {
      line(sessions, [name, v.owner || 'auto', '反馈年龄 ' + (h?.age_s[name] ?? '未知') + 's', '代次 ' + v.boot, v.online ? '在线' : '离线', '上次停靠 ' + v.station,
        v.grant ? '保护 ' + v.grant.nodes.join(' → ') : '', v.waiting_for ? '等待 ' + v.waiting_for : '',
        v.pause_job ? (v.paused_at_stop ? '已确认停稳暂停' : '等待当前段清场后暂停') : '',
        Number.isFinite(v.soc) ? 'SOC ' + (100*v.soc).toFixed(1) + '%' : '',
        v.charge ? v.charge.bay + ' · ' + v.charge.step + ' · 目标 ' + (100*v.charge.target).toFixed(0) + '%' : '',
        state.charge_waiting?.[name], v.reason].filter(Boolean).join(' · '));
      const queue = Object.values(state.jobs).filter(j => j.state === 'QUEUED' && j.next_robot === name)
        .sort((a,b) => a.plan.position - b.plan.position);
      if (queue.length) line(sessions, queue.map(j => j.id + '（' + stageName(j) + '）').join(' → '));
    }
    for (const [station, claim] of Object.entries(state.workstations || {})) {
      line(sessions, station + ' · ' + claim.robot + ' · ' + claim.phase);
    }
    for (const group of state.recoveries || []) {
      line(sessions, '联合恢复 ' + group.id + ' · 剩余 ' + group.steps.length + ' 段');
    }
    for (const event of state.audit.filter(e => ['grant_wait','traffic_reroute','grant_committed',
      'traffic_recovery_plan','traffic_recovery_clear'].includes(e.event)).slice(-8)) {
      const detail = {
        grant_wait: '等待 ' + (event.blockers || []).join('、'),
        traffic_reroute: '绕行 ' + (event.route || []).join(' → '),
        grant_committed: '获准 ' + (event.nodes || []).join(' → '),
        traffic_recovery_plan: '恢复计划 ' + event.status,
        traffic_recovery_clear: '恢复段已清场，剩余 ' + event.remaining + ' 段'
      };
      line(sessions, [event.robot, detail[event.event], event.incident].filter(Boolean).join(' · '));
    }
    const orders = document.querySelector('#orders');
    orders.replaceChildren();
    if (!Object.keys(state.jobs).length) line(orders, '尚无业务任务');
    for (const [id, j] of Object.entries(state.jobs)) {
      const row = line(orders, [id, j.state, stageName(j), j.robot || j.next_robot, j.priority===100 ? '紧急' : '', state.cargo[id]].filter(Boolean).join(' · '));
      if (j.state === 'QUEUED' && state.cargo[id] === null) {
        button(row, '确认虚拟货物在取货点', () => submit({operation:'confirm_stock', id, station:j.goals[0]}));
      }
      if (j.state==='QUEUED' && !j.commitment) {
        button(row, '提为紧急', () => submit({operation:'priority',id,priority:100}));
        button(row, '暂停', () => submit({operation:'pause',id}));
      }
      if (j.state==='PAUSED') button(row, '继续', () => submit({operation:'resume',id}));
      const v = state.vehicles[j.robot];
      if (v && ['EXECUTING','NEXT_LEG','HANDLING'].includes(j.state)) {
        if (!v.pause_job) button(row,'下一停靠点暂停', () => submit({operation:'pause',id}));
        if (v.paused_at_stop) button(row,'继续', () => submit({operation:'resume',id}));
      }
      if (!['DONE','FAILED','CANCELLED','CANCELING','RECONCILING'].includes(j.state)) {
        button(row, '请求取消', () => submit({operation:'cancel', id}));
      }
    }
  } catch (error) {
    output.textContent = error.message;
  } finally {
    setTimeout(refresh, 800);
  }
}

form.elements.type.onchange = () => {
  document.querySelector('#source-label').hidden = form.elements.type.value !== 'transport';
};
function stageName(j) {
  if (j.state !== 'QUEUED') return '';
  return ({committed:'已提交承诺，等待受理',accepted:'车端已受理',withdrawing:'等待车端撤回'})[j.commitment] ||
    (j.next_robot ? '可调整计划' : '等待分配');
}

function taskInput() {
  const {id, type, robot, pickup, destination, priority} = Object.fromEntries(new FormData(form));
  const task = type !== 'transport' ? {id, type, goal:destination} : {id, type, pickup, dropoff:destination};
  if (robot) task.robot = robot;
  task.priority = Number(priority);
  return task;
}
form.onsubmit = event => {
  event.preventDefault();
  submit(taskInput());
};
const batch = [];
const sendBatch = document.querySelector('#send-batch');
function showBatch() {
  const parent = document.querySelector('#batch-items');
  parent.replaceChildren();
  batch.forEach((t,i) => button(line(parent,t.id + ' · ' + (t.goal || t.dropoff)), '移出', () => {
    batch.splice(i,1);
    showBatch();
  }));
  sendBatch.disabled = !batch.length;
}
document.querySelector('#stage-task').onclick = () => {
  if (!form.reportValidity()) return;
  const task = taskInput();
  if (batch.some(t => t.id===task.id)) {
    output.textContent = '本批已有该任务编号';
    return;
  }
  batch.push(task);
  form.elements.id.value = '';
  showBatch();
};
sendBatch.onclick = async () => {
  const items = batch.slice();
  sendBatch.disabled = true;
  if (await submit({operation:'submit_batch', tasks:items})) {
    for (const task of items) {
      const i = batch.indexOf(task);
      if (i>=0) batch.splice(i,1);
    }
  }
  showBatch();
};
refresh();
