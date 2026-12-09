'use strict';
const form = document.querySelector('#order');
const output = document.querySelector('#result');
const api = '/api/field/fleet';
let initialized = false;

async function submit(body) {
  try {
    const response = await fetch(api + '/tasks', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || response.statusText);
    output.textContent = value.id + ' · ' + value.state;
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
    if (!initialized) {
      form.elements.robot.add(new Option('统一分配', ''));
      for (const robot of Object.keys(state.vehicles)) form.elements.robot.add(new Option(robot, robot));
      for (const name of state.stops) {
        form.elements.pickup.add(new Option(name, name));
        form.elements.destination.add(new Option(name, name));
      }
      initialized = true;
    }
    const sessions = document.querySelector('#sessions');
    sessions.replaceChildren();
    line(sessions, state.map_name + ' · V' + state.map_version + (state.fenced ? ' · 重启对账中' : ''));
    for (const [name, v] of Object.entries(state.vehicles)) {
      line(sessions, [name, '代次 ' + v.boot, v.online ? '在线' : '离线', '上次停靠 ' + v.station,
        v.grant ? '保护 ' + v.grant.nodes.join(' → ') : '', v.waiting_for ? '等待 ' + v.waiting_for : '',
        v.reason].filter(Boolean).join(' · '));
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
      const row = line(orders, [id, j.state, j.robot || j.next_robot, state.cargo[id]].filter(Boolean).join(' · '));
      if (j.state === 'QUEUED' && state.cargo[id] === null) {
        button(row, '确认虚拟货物在取货点', () => submit({operation:'confirm_stock', id, station:j.goals[0]}));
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
form.onsubmit = event => {
  event.preventDefault();
  const {id, type, robot, pickup, destination} = Object.fromEntries(new FormData(form));
  const task = type === 'move' ? {id, type, goal:destination} : {id, type, pickup, dropoff:destination};
  if (robot) task.robot = robot;
  submit(task);
};
refresh();
