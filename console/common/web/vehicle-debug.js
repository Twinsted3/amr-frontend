const debugWorkspace = $('debug-workspace');
const debugTabs = [...document.querySelectorAll('.debug-tabs [role="tab"]')];
const previewRobot = isSimulation && new URLSearchParams(location.search).get('robot');
const debugButtons = [...debugWorkspace.querySelectorAll('[data-debug-action]')];
const debugHalt = $('debug-halt');
const debugKinds = {forward: 'drive', reverse: 'drive', left: 'turn', right: 'turn', raise: 'fork', lower: 'fork'};
const debugUrl = recordId && '/api/vehicles/' + recordId + '/debug-control';
let debugHold, debugHealth, debugHealthPending;
let debugConnected = false;
let debugSawGateway = false;
let debugOfflineReason = '正在核对车辆连接…';

function debugMetric(id, value, suffix = '', precision = 3) {
  $(id).textContent = Number.isFinite(value) ? value.toFixed(precision) + suffix : '未上报';
}

function renderVehicleDebug(profile) {
  const feed = profile?.telemetry;
  const vehicle = feed?.vehicle;
  if (window.rkDebug) {
    debugWorkspace.hidden = false;
    $('debug-status').hidden = true;
    window.rkDebug.refresh(profile);
    refreshDebugPosition();
    return;
  }
  debugConnected = Boolean(recordId && feed?.online && (
    isSimulation ? feed.mode === 'ros2' && feed.simulated === true : !feed.simulated
  ));
  if (!debugConnected) {
    const noVehicle = previewRobot ? '仿真调试预览 · 未连接手动调试网关。'
      : isSimulation ? '请选择已配置调试连接的仿真车辆。' : '当前车辆未登记。';
    debugOfflineReason = !recordId || !profile ? noVehicle
      : isSimulation && feed?.mode !== 'ros2' ? '请为这辆仿真车配置 Gazebo 调试连接。'
      : '当前车况不可用，等待车辆重新连接。';
    debugHealth = null;
    releaseDebugHold();
  }

  const name = profile?.name || profile?.vehicle_id || previewRobot || (isSimulation ? '仿真车辆' : '未登记车辆');
  $('debug-vehicle-title').textContent = name + (isSimulation && !recordId ? ' - 调试预览' : ' - 调试模式');
  $('debug-mapping-vehicle').textContent = name;
  if (!recordId && previewRobot) $('debug-exit').href = '/vehicles/sim?robot=' + encodeURIComponent(previewRobot);

  const relativeHeight = vehicle?.fork_height_relative_m;
  const auto = vehicle?.fork_auto_state;
  const autoText = auto ? ' · 自动定高状态 ' + auto : '';
  if (Number.isFinite(relativeHeight)) {
    let source = '';
    if (feed.simulated) source = ' · 仿真关节反馈';
    else if (vehicle.height_calibration_confirmed === true) source = ' · 标定已确认';
    else if (vehicle.height_scale_source === 'vendor_reference_unmeasured') source = ' · 设备参考换算';
    else source = ' · 标定待确认';
    $('debug-fork-feedback').textContent = '货叉相对高度 ' + relativeHeight.toFixed(3) + ' m' + source + autoText;
  } else {
    const height = Number.isFinite(vehicle?.fork_height) ?
      '货叉反馈 ' + vehicle.fork_height.toFixed(3) + ' m' : '货叉高度未上报';
    $('debug-fork-feedback').textContent = height + autoText;
  }
  $('debug-charge-state').textContent = vehicle?.charging == null ? '未上报' : vehicle.charging ? '充电中' : '未充电';
  const battery = vehicle?.battery_percent;
  debugMetric('debug-charge-battery', battery, '%', 1);
  const percent = Number.isFinite(battery) ? Math.max(0, Math.min(100, battery)) : 0;
  $('debug-charge-gauge').style.setProperty('--battery-charge', percent + '%');
  debugMetric('debug-charge-voltage', vehicle?.charger_voltage, ' V', 1);
  debugMetric('debug-charge-current', vehicle?.charger_current, ' A', 1);
  debugMetric('debug-charge-temperature', vehicle?.charger_temperature_c, ' °C', 1);
  debugMetric('debug-charge-duration', vehicle?.charge_minutes, ' min', 1);
  $('debug-position-frame').textContent = feed?.online && vehicle?.odom_frame ? '坐标来源 ' + vehicle.odom_frame : '坐标来源未上报';
  debugMetric('debug-position-x', feed?.online ? vehicle?.x : null);
  debugMetric('debug-position-y', feed?.online ? vehicle?.y : null);
  debugMetric('debug-position-angle', feed?.online ? vehicle?.angle : null);
  debugMetric('debug-position-speed', feed?.online ? vehicle?.vx : null);
  debugMetric('debug-position-angular', feed?.online ? vehicle?.w : null);

  $('debug-status').hidden = true;
  debugWorkspace.hidden = false;
  updateDebugControls();
  if (debugConnected) refreshDebugControl();
  refreshDebugPosition();
}

function handleDebugServiceOffline() {
  if (window.rkDebug) {
    window.rkDebug.offline();
    showDebugPositionOffline();
    return;
  }
  debugConnected = false;
  debugHealth = null;
  debugOfflineReason = '服务连接中断，无法确认当前车辆状态。';
  releaseDebugHold();
  updateDebugControls();
  $('debug-status').textContent = debugOfflineReason;
  $('debug-status').hidden = false;
  showDebugPositionOffline();
}

function selectDebugTab(tab) {
  if (tab.getAttribute('aria-selected') !== 'true') releaseDebugHold();
  for (const item of debugTabs) {
    item.setAttribute('aria-selected', String(item === tab));
    item.tabIndex = item === tab ? 0 : -1;
    $(item.getAttribute('aria-controls')).hidden = item !== tab;
  }
  if (tab.id === 'tab-position') refreshDebugPosition();
}

for (const [index, tab] of debugTabs.entries()) {
  tab.addEventListener('click', () => selectDebugTab(tab));
  tab.addEventListener('keydown', event => {
    const count = debugTabs.length;
    const next = {ArrowRight: (index + 1) % count, ArrowLeft: (index + count - 1) % count, Home: 0, End: count - 1};
    if (!Object.hasOwn(next, event.key)) return;
    event.preventDefault();
    debugTabs[next[event.key]].focus();
    selectDebugTab(debugTabs[next[event.key]]);
  });
}

function updateDebugControls() {
  const status = $('debug-control-status');
  const error = debugHealth?.error || debugHealth?.drive_error;
  const unavailable = [debugHealth?.turn_error, debugHealth?.fork_error].filter(Boolean);
  let message;
  if (!debugConnected) message = debugOfflineReason;
  else if (debugHold) message = '正在操作「' + debugHold.button.textContent.trim() + '」，松手即请求停止。';
  else if (!debugHealth) message = '正在核对车端调试网关…';
  else message = error || (debugHealth.busy ? '车端正在执行另一项调试操作。'
    : ['手动操作需按住按钮。', ...unavailable.map(reason => reason + '。')].join(''));
  if (status.textContent !== message) status.textContent = message;

  for (const button of debugButtons) {
    const reason = error || debugHealth?.[debugKinds[button.dataset.debugAction] + '_error'];
    button.disabled = !debugConnected || (debugHold ? debugHold.button !== button
      : !debugHealth || Boolean(reason || debugHealth.busy));
    button.title = !debugConnected ? debugOfflineReason : reason || '按住操作，松开停止';
  }
  debugHalt.disabled = !debugSawGateway;
  debugHalt.title = debugSawGateway ? '请求结束此车辆的手动调试输出' : '等待调试网关就绪';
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
  if (!debugConnected || debugHealthPending) return;
  debugHealthPending = true;
  let health;
  try {
    health = await debugRequest();
    debugSawGateway = true;
  } catch (error) {
    health = {error: error.message};
  } finally {
    debugHealthPending = false;
  }
  if (!debugConnected) return;
  debugHealth = health;
  const kind = debugHold && debugKinds[debugHold.button.dataset.debugAction];
  if (kind && (debugHealth.error || debugHealth[kind + '_error'])) releaseDebugHold();
  updateDebugControls();
}

function releaseDebugHold() {
  if (!debugHold) return;
  const hold = debugHold;
  debugHold = null;
  clearTimeout(hold.timer);
  delete hold.button.dataset.holding;
  debugRequest({operation: 'release', token: hold.token}, true).then(() => {
    if (!document.hidden && !debugWorkspace.hidden) refreshDebugControl();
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
  if (!debugConnected || debugHold || button.disabled || debugWorkspace.hidden || !button.form.reportValidity()) return;
  button.focus();
  if (typeof input === 'number') button.setPointerCapture(input);
  const hold = debugHold = {button, input, token: crypto.randomUUID()};
  button.dataset.holding = 'true';
  updateDebugControls();
  const parameters = Object.fromEntries([...new FormData(button.form)].map(([key, value]) => [key, Number(value)]));
  sendDebugHold(hold, {...parameters, operation: 'start', action: button.dataset.debugAction});
}

debugWorkspace.addEventListener('submit', event => event.preventDefault());
debugWorkspace.addEventListener('pointerdown', event => {
  const button = event.target.closest('[data-debug-action]');
  if (window.rkDebug || !button || !event.isPrimary || event.button !== 0) return;
  event.preventDefault();
  startDebugHold(button, event.pointerId);
});
for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
  debugWorkspace.addEventListener(name, event => {
    if (debugHold?.input === event.pointerId) releaseDebugHold();
  });
}
debugWorkspace.addEventListener('pointermove', event => {
  if (debugHold?.input !== event.pointerId) return;
  const {left, top, right, bottom} = debugHold.button.getBoundingClientRect();
  if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
    releaseDebugHold();
  }
});
debugWorkspace.addEventListener('keydown', event => {
  const button = event.target.closest('[data-debug-action]');
  if (window.rkDebug || !button || ![' ', 'Enter'].includes(event.key)) return;
  event.preventDefault();
  if (!event.repeat) startDebugHold(button, event.key);
});
window.addEventListener('keyup', event => {
  if (debugHold?.input === event.key) {
    event.preventDefault();
    releaseDebugHold();
  }
});
debugWorkspace.addEventListener('focusout', event => {
  if (event.target === debugHold?.button) releaseDebugHold();
});
window.addEventListener('blur', releaseDebugHold);
window.addEventListener('pagehide', releaseDebugHold);
document.addEventListener('visibilitychange', () => { if (document.hidden) releaseDebugHold(); });
$('debug-exit').addEventListener('click', releaseDebugHold);
debugHalt.addEventListener('click', async () => {
  if (window.rkDebug || !debugSawGateway) return;
  releaseDebugHold();
  try {
    await debugRequest({operation: 'halt'});
    notify('车端网关已接收停止手动调试的请求。');
  } catch (error) {
    notify(error.message, true);
  }
});
