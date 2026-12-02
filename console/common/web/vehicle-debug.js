const debugPanel = $('debug-panel');
const debugTabs = [...document.querySelectorAll('.debug-tabs [role="tab"]')];
const previewRobot = isSimulation && new URLSearchParams(location.search).get('robot');
const debugButtons = [...debugPanel.querySelectorAll('[data-debug-action]')];
const debugKinds = {forward: 'drive', reverse: 'drive', left: 'turn', right: 'turn', raise: 'fork', lower: 'fork'};
const debugUrl = `/api/vehicles/${recordId}/debug-control`;
let debugHold, debugHealth, debugHealthPending;

// 复用 app.js 的车况轮询，只更新目标车状态，避免刷新时覆写正在输入的运动参数。
function renderVehicleDebug(profile) {
  if ((recordId && !profile) || (!isSimulation && !profile?.telemetry?.online)) {
    releaseDebugHold();
    $('debug-workspace').hidden = true;
    window.location.replace(profile ? `/vehicles/${recordId}` : '/vehicles');
    return;
  }
  const vehicle = profile?.telemetry?.vehicle;
  const name = profile?.vehicle_id || previewRobot || '仿真车辆';
  $('title').textContent = `${name} · ${isSimulation ? '调试预览' : '调试模式'}`;
  if (!recordId && previewRobot) $('debug-exit').href = `/vehicles/sim?robot=${encodeURIComponent(previewRobot)}`;
  $('debug-map-name').textContent = vehicle?.map_name || '未上报';
  $('debug-charge-state').textContent = vehicle?.charging == null ? '未上报' : vehicle.charging ? '充电中' : '未充电';
  $('debug-status').hidden = true;
  $('debug-workspace').hidden = false;
  if (!isSimulation) refreshDebugControl();
}

function selectDebugTab(tab) {
  if (tab.dataset.view !== 'control') releaseDebugHold();
  for (const item of debugTabs) {
    item.setAttribute('aria-selected', String(item === tab));
    item.tabIndex = item === tab ? 0 : -1;
  }
  debugPanel.dataset.view = tab.dataset.view;
  debugPanel.setAttribute('aria-labelledby', tab.id);
  for (const section of debugPanel.querySelectorAll('[data-views]')) {
    section.hidden = !section.dataset.views.split(' ').includes(tab.dataset.view);
  }
}

for (const [index, tab] of debugTabs.entries()) {
  tab.addEventListener('click', () => selectDebugTab(tab));
  tab.addEventListener('keydown', event => {
    const count = debugTabs.length;
    const next = {ArrowRight: (index + 1) % count, ArrowLeft: (index + count - 1) % count, Home: 0, End: count - 1};
    if (!(event.key in next)) return;
    event.preventDefault();
    debugTabs[next[event.key]].focus();
    selectDebugTab(debugTabs[next[event.key]]);
  });
}

function updateDebugControls() {
  const status = $('debug-control-status');
  const error = debugHealth?.error || debugHealth?.drive_error;
  const unavailable = [debugHealth?.turn_error, debugHealth?.fork_error].filter(Boolean);
  const message = debugHold ? `正在发送「${debugHold.button.textContent.trim()}」指令，松手即请求停止。`
    : !debugHealth ? '正在核对车端调试网关…'
    : error || (debugHealth.busy ? '车端正在执行另一项调试操作。'
      : ['按住按钮操作。', ...unavailable.map(reason => `${reason}。`)].join(''));
  if (status.textContent !== message) status.textContent = message;
  for (const button of debugButtons) {
    const reason = error || debugHealth?.[`${debugKinds[button.dataset.debugAction]}_error`];
    button.disabled = debugHold ? debugHold.button !== button : !debugHealth || Boolean(reason || debugHealth.busy);
    button.title = reason || '按住操作，松开停止';
  }
}

async function debugRequest(body, keepalive = false) {
  const response = await fetch(debugUrl, {
    signal: AbortSignal.timeout(700),
    ...(body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body), keepalive} : {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '调试请求失败');
  return data;
}

async function refreshDebugControl() {
  if (debugHealthPending) return;
  debugHealthPending = true;
  try {
    debugHealth = await debugRequest();
  } catch (error) {
    debugHealth = {error: error.message};
  } finally {
    debugHealthPending = false;
  }
  const kind = debugHold && debugKinds[debugHold.button.dataset.debugAction];
  if (kind && (debugHealth.error || debugHealth[`${kind}_error`])) releaseDebugHold();
  updateDebugControls();
}

function releaseDebugHold() {
  if (!debugHold) return;
  const hold = debugHold;
  debugHold = null;
  clearTimeout(hold.timer);
  delete hold.button.dataset.holding;
  debugRequest({operation: 'release', token: hold.token}, true).then(() => {
    if (!document.hidden && !$('debug-workspace').hidden) refreshDebugControl();
  }).catch(() => {});
  updateDebugControls();
}

async function sendDebugHold(hold, body) {
  try {
    await debugRequest({...body, token: hold.token});
    if (debugHold !== hold) return;
    const renew = () => sendDebugHold(hold, {operation: 'renew'});
    if (body.operation === 'start') renew();
    else hold.timer = setTimeout(renew, 100);
  } catch (error) {
    if (debugHold !== hold) return;
    releaseDebugHold();
    notify(error.message, true);
  }
}

function startDebugHold(button, input) {
  if (debugHold || button.disabled || $('debug-workspace').hidden || !button.form.reportValidity()) return;
  button.focus();
  if (typeof input === 'number') button.setPointerCapture(input);
  const hold = debugHold = {button, input, token: crypto.randomUUID()};
  button.dataset.holding = 'true';
  updateDebugControls();
  const parameters = Object.fromEntries([...new FormData(button.form)].map(([key, value]) => [key, Number(value)]));
  sendDebugHold(hold, {...parameters, operation: 'start', action: button.dataset.debugAction});
}

if (!isSimulation) {
  $('debug-control-status').hidden = $('debug-halt').hidden = false;
  for (const button of debugPanel.querySelectorAll('form button:not([data-debug-action])')) {
    button.disabled = true;
    button.title = '尚未接入实车接口';
  }
  updateDebugControls();
  debugPanel.addEventListener('pointerdown', event => {
    const button = event.target.closest('[data-debug-action]');
    if (!button || !event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    startDebugHold(button, event.pointerId);
  });
  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    debugPanel.addEventListener(name, event => {
      if (debugHold?.input === event.pointerId) releaseDebugHold();
    });
  }
  debugPanel.addEventListener('pointermove', event => {
    if (debugHold?.input !== event.pointerId) return;
    const {left, top, right, bottom} = debugHold.button.getBoundingClientRect();
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
      releaseDebugHold();
    }
  });
  debugPanel.addEventListener('keydown', event => {
    const button = event.target.closest('[data-debug-action]');
    if (!button || ![' ', 'Enter'].includes(event.key)) return;
    event.preventDefault();
    if (!event.repeat) startDebugHold(button, event.key);
  });
  window.addEventListener('keyup', event => {
    if (debugHold?.input === event.key) {
      event.preventDefault();
      releaseDebugHold();
    }
  });
  debugPanel.addEventListener('focusout', event => {
    if (event.target === debugHold?.button) releaseDebugHold();
  });
  window.addEventListener('blur', releaseDebugHold);
  window.addEventListener('pagehide', releaseDebugHold);
  document.addEventListener('visibilitychange', () => { if (document.hidden) releaseDebugHold(); });
  $('debug-exit').addEventListener('click', releaseDebugHold);
  $('debug-halt').addEventListener('click', async () => {
    releaseDebugHold();
    try {
      await debugRequest({operation: 'halt'});
      notify('车端已收到停止调试输出请求。');
    } catch (error) {
      notify(error.message, true);
    }
  });
}

debugPanel.addEventListener('submit', event => {
  event.preventDefault();
  if (isSimulation && event.submitter && !$('debug-workspace').hidden) {
    console.log(event.submitter.textContent.trim());
  }
});
