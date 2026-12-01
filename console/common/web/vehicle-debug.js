const debugPanel = $('debug-panel');
const debugTabs = [...document.querySelectorAll('.debug-tabs [role="tab"]')];
const previewRobot = isSimulation && new URLSearchParams(location.search).get('robot');

// 复用 app.js 的车况轮询，只更新目标车状态，避免刷新时覆写正在输入的运动参数。
function renderVehicleDebug(profile) {
  if ((recordId && !profile) || (!isSimulation && !profile?.telemetry?.online)) {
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
}

function selectDebugTab(tab) {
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

function runDebugAction(title, vehicle, parameters) {
  // TODO(实车接口)：在此按功能标题分发调用。vehicle.id 是登记记录主键，
  // vehicle.vehicle_id 是车端编号；parameters 来自当前表单，数值字段名含单位。
  // 例如“手动重定位”使用 x_m、y_m、theta_rad；“停止平动”等停止操作传空对象。
  console.log(title);
}

debugPanel.addEventListener('submit', event => {
  event.preventDefault();
  const button = event.submitter;
  const vehicle = snapshot?.vehicles.find(item => item.id === recordId);
  if (!button || $('debug-workspace').hidden) return;
  // 仿真预览始终只打印，不进入后续的实车指令接入点。
  if (isSimulation) {
    console.log(button.textContent.trim());
    return;
  }
  if (!vehicle?.telemetry?.online) return;
  const parameters = {};
  if (!button.formNoValidate) {
    for (const [name, value] of new FormData(event.target)) parameters[name] = Number(value);
  }
  runDebugAction(button.textContent.trim(), vehicle, parameters);
});
