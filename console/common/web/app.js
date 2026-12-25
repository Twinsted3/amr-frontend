const $ = id => document.getElementById(id);
const activePage = document.body.dataset.view;
const isSimulation = document.body.dataset.mode === 'sim';
const recordId = Number(document.body.dataset.record);
const sourceLabels = {sample: '历史样本', replay: '历史回放', sample_tcp:'历史数据模拟 · TCP · 1条/秒', fork_sample_tcp: '货叉升降模拟 · TCP · 1条/秒', tcp: '现场推送', ros2: 'ROS 2', stopped: '已断开'};
const isTcpSimulation = mode => mode === 'sample_tcp' || mode === 'fork_sample_tcp';
const canvas = $('map-canvas');
const context = canvas?.getContext('2d');
const view = {zoom: 1, x: 0, y: 0};
let snapshot, geometry, loadedMap;
let project, drag, noticeTimer;
let busy = false;
const drawn = new WeakMap();

function escape(value) {
  return String(value ?? '—').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[character]);
}

function setMarkup(element, markup) {
  if (drawn.get(element) !== markup) {
    element.innerHTML = markup;
    drawn.set(element, markup);
  }
}

function formatTime(value) {
  const time = new Date(value);
  return value && Number.isFinite(time.getTime()) ? time.toLocaleString('zh-CN', {hour12: false}) : '—';
}

function fields(pairs) {
  return '<dl class="data-grid">' + pairs.map(([key, value]) =>
    `<div><dt>${escape(key)}</dt><dd>${escape(value)}</dd></div>`).join('') + '</dl>';
}

function notify(message, error = false) {
  const notice = $('notice');
  clearTimeout(noticeTimer);
  notice.textContent = message;
  notice.classList.toggle('error', error);
  notice.hidden = false;
  noticeTimer = setTimeout(() => { notice.hidden = true; }, error ? 9000 : 4500);
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error ?? data.reason ?? '本地服务请求失败');
  return data;
}

function showMap() {
  const {stations, edges, name} = geometry;
  const names = Object.keys(stations);
  if ($('map-caption')) $('map-caption').textContent = `${names.length} 个站点 · ${edges.length} 条有向路径`;
  if ($('map-detail-name')) $('map-detail-name').textContent = name;
  if ($('export-map')) $('export-map').href = `/api/maps/${loadedMap}/file`;
  if ($('map-stations')) {
    setMarkup($('map-stations'), `<ul>${names.map(key => `<li><strong>${escape(key)}</strong><small>${stations[key].map(n => n.toFixed(2)).join(', ')} m</small></li>`).join('')}</ul>`);
  }
  Object.assign(view, {zoom: 1, x: 0, y: 0});
}

function table(headers, rows, empty = '暂无记录') {
  if (!rows.length) return `<div class="empty-state"><span aria-hidden="true">—</span><p>${escape(empty)}</p></div>`;
  return `<div class="table-wrap"><table><thead><tr>${headers.map(item => `<th scope="col">${item}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
}

function vehicleStatus(value) {
  return value === null || value === undefined ? '未上报' : value ? '是' : '否';
}

function battery(vehicle) {
  return vehicle?.battery_percent == null ? '未上报' : `${vehicle.battery_percent}%`;
}

function telemetryText(telemetry) {
  if (telemetry.mode === 'ros2') {
    const age = Number.isFinite(telemetry.age_seconds) ? ` · 距最近反馈 ${telemetry.age_seconds.toFixed(1)} 秒` : '';
    return `${telemetry.status || feedStatus(telemetry)}${age}`;
  }
  const status = telemetry.mode === 'tcp' ? feedStatus(telemetry) : telemetry.status;
  return `${status} · 已接收 ${telemetry.frame_count ?? 0} 帧${telemetry.age_seconds == null ? '' : ` · 距最近接收 ${telemetry.age_seconds} 秒`}`;
}

function feedStatus(feed) {
  if (feed?.mode === 'ros2') {
    if (feed.online) return '在线';
    if (!feed.connected) return '已登记';
    return Number.isFinite(feed.age_seconds) ? '反馈过期' : '等待反馈';
  }
  if (isTcpSimulation(feed?.mode)) {
    const label = feed.mode === 'fork_sample_tcp' ? '货叉升降模拟' : '历史模拟';
    return `${label} · ${feed.stream_active ? '接收中' : '等待车况'}`;
  }
  if (feed?.online) return '接收中';
  if (feed?.mode === 'tcp') return feed.frame_count ? '车况待更新' : '等待车况';
  return '已登记';
}

function displayMeasure(value, digits = 3) {
  return Number.isFinite(value) ? value.toFixed(digits) : '未上报';
}

function forkHeightSource(vehicle) {
  if (reportedBoolean(vehicle.height_calibration_confirmed) === true) return '本车已标定';
  if (vehicle.height_scale_source === 'vendor_reference_unmeasured') return '原厂参考换算，尚未实测标定';
  if (reportedBoolean(vehicle.height_calibration_confirmed) === false) return '尚未实测标定';
  return '未上报';
}

function renderRosVehicleStatus(telemetry, vehicle) {
  const diagnostics = vehicle.diagnostics ?? {};
  const groups = [
    ['连接', [
      ['车辆编号', vehicle.vehicle_id], ['数据来源', telemetry.simulated ? 'Gazebo 仿真 · ROS 2' : 'ROS 2'],
      ['ROS 命名空间', vehicle.ros_namespace], ['连接状态', feedStatus(telemetry)],
      ['距最近反馈（秒）', displayMeasure(telemetry.age_seconds, 1)],
      ...(!telemetry.online && telemetry.status ? [['反馈说明', telemetry.status]] : []),
    ]],
    ['里程计', [
      ['坐标系', vehicle.odom_frame ?? vehicle.odom?.frame_id],
      ['X（米）', displayMeasure(vehicle.x)], ['Y（米）', displayMeasure(vehicle.y)],
      ['朝向（弧度）', displayMeasure(vehicle.angle)], ['线速度（米/秒）', displayMeasure(vehicle.vx)],
      ['角速度（弧度/秒）', displayMeasure(vehicle.w)],
    ]],
    ['驱动诊断', [
      ['驱动已启动', vehicleStatus(reportedBoolean(diagnostics.driver_started))],
      ['电机就绪', vehicleStatus(reportedBoolean(diagnostics.motor_ready))],
      ['车端终停已锁定', vehicleStatus(reportedBoolean(diagnostics.terminal_stop))],
      ['ZAPI 错误码', diagnostics.zapi_error_code_decimal], ['BUKE 错误码', diagnostics.buke_error_code_decimal],
    ]],
    ['货叉', [
      ['相对高度（米）', displayMeasure(vehicle.fork_height_relative_m)], ['参考坐标', vehicle.fork_height_frame],
      ['高度标定', telemetry.simulated ? '仿真关节反馈' : forkHeightSource(vehicle)],
      ['自动定高状态（只读）', vehicle.fork_auto_state ?? '未上报'],
    ]],
  ];
  setMarkup($('vehicle-status-body'), `<div class="record-groups">${groups.map(([title, pairs]) =>
    `<div class="record-group"><h3>${title}</h3>${fields(pairs)}</div>`).join('')}</div>
    <details class="subnote"><summary>ROS 2 原始诊断</summary><pre class="raw-data">${escape(JSON.stringify(diagnostics, null, 2))}</pre></details>`);
}

function renderVehicleStatus(telemetry) {
  const vehicle = telemetry.vehicle;
  if (telemetry.mode === 'ros2' && vehicle) {
    renderRosVehicleStatus(telemetry, vehicle);
    return;
  }
  if (!vehicle) {
    setMarkup($('vehicle-status-body'), `<p>${escape(telemetryText(telemetry))}</p>`);
    return;
  }
  const blockReasons = ['超声', '激光', '防跌落', '碰撞传感器', '红外', '锁车开关', '动态障碍物',
    '虚拟激光点', '3D 相机', '距离传感器', 'DI 超声'];
  const alarmNames = {fatals: '严重故障', errors: '错误', warnings: '警告', notices: '通知'};
  const alarms = Object.entries(vehicle.alarms).map(([key, entries]) =>
    `<div class="alarm-group"><h4>${alarmNames[key]} <span class="badge">${Array.isArray(entries) ? entries.length : '未上报'}</span></h4>
      ${Array.isArray(entries) && entries.length ? `<pre class="raw-data">${escape(JSON.stringify(entries, null, 2))}</pre>` : ''}</div>`);
  const identity = fields([
    ['车辆编号', vehicle.vehicle_id], ['数据来源', sourceLabels[telemetry.mode]], ['连接状态', feedStatus(telemetry)],
    ['已接收帧数',telemetry.frame_count], ['距最近接收（秒）',telemetry.age_seconds],
    ['接收时间', formatTime(vehicle.received_at)], ['报文时间', vehicle.source_time],
    ...(!isSimulation ? [['接收与车端报文时间差（秒）', vehicle.source_receive_delta_s]] : []),
  ]);
  const movement = fields([
    ['地图', vehicle.map_name], ['当前站点', vehicle.station],
    ['X（米）', vehicle.x], ['Y（米）', vehicle.y], ['朝向（弧度）', vehicle.angle], ['定位置信度', vehicle.confidence],
    ['定位状态码', vehicle.loc_state], ['重定位状态码', vehicle.reloc_status], ['载图状态码', vehicle.loadmap_status],
    ['建图状态码', vehicle.slam_status], ['纵向速度（米/秒）', vehicle.vx], ['横向速度（米/秒）', vehicle.vy],
    ['角速度（弧度/秒）', vehicle.w], ['里程（米）', vehicle.odo], ['今日里程（米）', vehicle.today_odo],
  ]);
  const protection = fields([
    ['阻挡', vehicleStatus(vehicle.blocked)], ['急停', vehicleStatus(vehicle.emergency)],
    ['软急停', vehicleStatus(vehicle.soft_emc)], ['停止', vehicleStatus(vehicle.is_stop)], ['抱闸', vehicleStatus(vehicle.brake)],
    ['阻挡原因', vehicle.blocked ? blockReasons[vehicle.block_reason] ?? vehicle.block_reason : null],
    ['阻挡坐标（米）', vehicle.blocked && vehicle.block_x != null && vehicle.block_y != null ? `${vehicle.block_x}, ${vehicle.block_y}` : null],
    ['减速', vehicleStatus(vehicle.slowed)], ['减速原因', vehicle.slowed ? blockReasons[vehicle.slow_reason] ?? vehicle.slow_reason : null],
  ]);
  const power = fields([
    ['电量', battery(vehicle)], ['充电', vehicleStatus(vehicle.charging)],
    ['电压', vehicle.voltage], ['电流', vehicle.current],
    ['电池温度', vehicle.battery_temp], ['控制器温度（原值）', vehicle.controller_temp],
    ['运行时间（毫秒）', vehicle.time], ['累计运行（毫秒）', vehicle.total_time],
  ]);
  const fork = fields([
    ['货叉高度（原值）', Number.isFinite(vehicle.fork_height) ? vehicle.fork_height.toFixed(4) : '未上报'],
    ['货叉信息（原值）', vehicle.fork == null ? null : JSON.stringify(vehicle.fork)],
  ]);
  const groups = [['接入信息', identity], ['货叉', fork], ['定位与行驶', movement], ['运行保护', protection], ['电源', power]];
  setMarkup($('vehicle-status-body'), `${!isSimulation && !telemetry.online ? '<p>以下为最后一次接收的车况。</p>' : ''}
    <div class="record-groups">${groups.map(([title, content]) =>
    `<div class="record-group"><h3>${title}</h3>${content}</div>`).join('')}</div>
    <h3 class="recent">车端告警</h3><div class="alarm-list">${alarms.join('')}</div>
    <details class="subnote"><summary>任务状态、控制权和 I/O</summary><pre class="raw-data">${escape(JSON.stringify(
    {task: vehicle.task_status, chain: vehicle.tasklist_status, move: vehicle.move_status, control: vehicle.control_lock, io: vehicle.io}, null, 2))}</pre></details>`);
}

function render() {
  if (!snapshot) return;
  if ($('overview-running-map')) {
    const running = snapshot.maps.find(map => map.id === snapshot.running_map_id);
    $('overview-running-map').textContent = running?.name ?? '未启用';
  }
  if (activePage === 'vehicles') window.renderManagedVehicles?.();
  if (activePage === 'vehicle-debug') renderVehicleDebug(snapshot.vehicles.find(item => item.id === recordId));
  if (activePage === 'telemetry') {
    $('telemetry-health').textContent = telemetryText(snapshot.telemetry);
    $('vehicle-detail-source').textContent = sourceLabels[snapshot.telemetry.mode];
    renderVehicleStatus(snapshot.telemetry);
  }
  if (activePage === 'maps') renderMaps();
  if (activePage === 'overview' && geometry) drawMap();
  if (activePage === 'map-detail' && geometry) {
    const running = isSimulation ? snapshot.running_map_id : null;
    const enabled = recordId === (running ?? snapshot.preview_map_id);
    const applied = !isSimulation && recordId === snapshot.active_map_id;
    $('map-detail-status').textContent = isSimulation ? (enabled ? (running ? '运行中' : '使用中') : '已导入') :
      [applied ? '调度生效' : '', enabled ? '浏览器预览' : ''].filter(Boolean).join(' · ') || '已导入';
    $('map-enable').textContent = isSimulation ? (snapshot.map_application ? '应用到仿真' : '使用') : '设为浏览器预览';
    $('map-detail-status').classList.toggle('teal', applied || (isSimulation && enabled));
    $('map-enable').disabled = enabled && (!snapshot.map_application || Boolean(running));
    setMarkup($('map-detail-stats'), fields([['地图版本', `#${recordId}`],
      ['站点', Object.keys(geometry.stations).length], ['路径', geometry.edges.length], ['底图点', geometry.background.length]]));
    drawMap();
  }

}

async function refresh() {
  if (['fleet','fleet-task','tasks','task-new','task-edit','field-tasks','field-ros-debug','not-found'].includes(activePage)) {
    await request('/api/health');
  } else if (activePage === 'sim-vehicle') {
    await refreshSimulation();
  } else {
    const load = request('/api/state');
    if (isSimulation && activePage === 'vehicles') await Promise.all([load, refreshSimulation()]);
    const current = await load;
    const mapId = activePage === 'map-detail' ? recordId : current.preview_map_id;
    if (activePage === 'overview' && mapId === null) {
      $('map-caption').textContent = '请在地图管理导入现场地图。';
    }
    if ($('export-map')) $('export-map').href = `/api/maps/${mapId}/file`;
    const edit = $('edit-current-map');
    if (edit && mapId !== null) {
      edit.href = `/map-editor?id=${mapId}`;
      edit.hidden = false;
    }
    const editor = $('editor-frame');
    if (editor && !editor.hasAttribute('src')) {
      const id = new URLSearchParams(location.search).get('id') ?? String(mapId);
      if (!current.maps.some(map => String(map.id) === id)) {
        $('editor-status').textContent = '地图不存在，请从地图库重新选择。';
        return;
      }
      try {
        await request(`/api/maps/${id}/edit`);
      } catch {
        $('editor-status').textContent = '编辑器接口不可用。请重启本地控制台后刷新；如果仍失败，请从地图库重新打开地图。';
        return;
      }
      editor.src = `/smap-editor/index.html?id=${id}`;
      editor.hidden = false;
      $('editor-status').textContent = `正在编辑地图 #${id}，保存将创建新版本。`;
    }
    if (canvas && activePage !== 'vehicle-debug' && mapId !== null && loadedMap !== mapId) {
      geometry = await request(`/api/maps/${mapId}`);
      loadedMap = mapId;
      snapshot = current;
      showMap();
    }
    snapshot = current;
    render();
  }
  $('connection').textContent = '服务在线';
  $('connection').classList.add('teal');
  document.body.classList.remove('service-offline');
}

let refreshChain = Promise.resolve();
function poll() {
  const refreshResult = refreshChain.then(refresh);
  refreshChain = refreshResult.catch(error => {
    if ($('connection').textContent !== '服务连接中断') console.error('控制台刷新失败', error);
    $('connection').textContent = '服务连接中断';
    $('connection').classList.remove('teal');
    document.body.classList.add('service-offline');
    if (activePage === 'vehicle-debug') handleDebugServiceOffline();
  });
  return refreshResult;
}

async function perform(work, message) {
  if (busy) return;
  busy = true;
  try {
    await work();
    await poll();
    if (message) notify(message);
  } catch (error) {
    notify(error.message, true);
    await poll().catch(() => {});
  } finally {
    busy = false;
  }
}

function drawMap(paintOverlay) {
  const palette = paintOverlay
    ? {grid: '#f0f2f5', background: '#a0acb8', path: '#7c98ae', arrow: '#5e7f98', station: '#409eff', label: '#445669'}
    : {grid: '#1d2a35', background: '#536d7b', path: '#53718b', arrow: '#8aa9c5', station: '#64aaf5', label: '#c4d8e9'};
  if (!geometry || !context || canvas.clientWidth <= 60 || canvas.clientHeight <= 60) return;
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.clearRect(0, 0, width, height);
  const stations = Object.entries(geometry.stations);
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  function include(points) {
    for (const [x, y] of points) {
      minX = Math.min(minX, x);
      maxX = Math.max(maxX, x);
      minY = Math.min(minY, y);
      maxY = Math.max(maxY, y);
    }
  }
  include(Object.values(geometry.stations));
  include(geometry.background);
  for (const edge of geometry.edges) include(edge.points);
  for (const [x, y, w, h] of geometry.obstacles ?? []) {
    include([[x - w / 2, y - h / 2], [x + w / 2, y + h / 2]]);
  }
  if (!Number.isFinite(minX)) return;
  const scale = view.zoom * Math.min((width - 60) / Math.max(1, maxX-minX), (height - 60) / Math.max(1, maxY-minY));
  project = ([x, y]) => [width/2 + view.x + (x - (minX+maxX)/2)*scale,
    height/2 + view.y - (y - (minY+maxY)/2)*scale];
  const gridSize = scale * Math.pow(10, Math.ceil(Math.log10(28/scale)));
  context.strokeStyle = palette.grid;
  context.lineWidth = 1;
  context.beginPath();
  const [ox, oy] = project([0, 0]);
  for (let x = ox % gridSize; x < width; x += gridSize) {
    context.moveTo(x, 0);
    context.lineTo(x, height);
  }
  for (let y = oy % gridSize; y < height; y += gridSize) {
    context.moveTo(0, y);
    context.lineTo(width, y);
  }
  context.stroke();
  context.fillStyle = palette.background;
  for (const point of geometry.background) context.fillRect(...project(point), 1.5, 1.5);
  context.fillStyle = '#dce3e9';
  for (const [x, y, w, h] of geometry.obstacles ?? []) {
    const [left, top] = project([x - w / 2, y + h / 2]);
    context.fillRect(left, top, w * scale, h * scale);
  }
  function line(points, color, thickness) {
    context.beginPath();
    context.moveTo(...project(points[0]));
    for (const point of points.slice(1)) context.lineTo(...project(point));
    context.strokeStyle = color;
    context.lineWidth = thickness;
    context.stroke();
  }
  const workshop=geometry.workshop;
  const ink=paintOverlay ? {B:'#1672ad',Y:'#9e6801',G:'#027454'} : {B:'#40a6ff',Y:'#ffd049',G:'#39d99b'};
  for (const edge of geometry.edges) {
    const [zone,role]=workshop?.[edge.from]||[];
    const shared=role==='shared'&&workshop?.[edge.to]?.[1]==='shared';
    const pathInk=shared?'#fb6968':ink[zone]||palette.path;
    line(edge.points, pathInk, workshop?(shared?3.4:1.65):1.7);
    if(workshop && (view.zoom<2.5 || edge.length*scale<27))continue;
    const middle = Math.floor((edge.points.length - 1) / 2);
    const [x, y] = project(edge.points[middle]);
    const [nextX, nextY] = project(edge.points[middle + 1]);
    const direction = Math.atan2(nextY-y, nextX-x);
    context.save();
    context.translate(x + (nextX-x)*.57, y + (nextY-y)*.57);
    context.rotate(direction);
    context.fillStyle = workshop?pathInk:palette.arrow;
    context.beginPath();
    context.moveTo(4, 0);
    context.lineTo(-4, -3);
    context.lineTo(-4, 3);
    context.fill();
    context.restore();
  }
  context.font = '12px Segoe UI, sans-serif';
  const labelsDrawn = [];
  for (const [name, position] of stations) {
    const [x, y] = project(position);
    const [group,role]=workshop?.[name]||[];
    context.fillStyle = ink[group] || palette.station;
    context.beginPath();
    if(role==='work'){
      context.fillRect(x-3.4,y-3.4,6.8,6.8);
      context.strokeStyle=paintOverlay?'#303133':'#e4edf7';
      context.lineWidth=1;context.strokeRect(x-3.4,y-3.4,6.8,6.8);
    }else if(role==='plug'||role==='wait'||role==='store'){
      context.arc(x,y,4,0,Math.PI*2);context.fill();
      context.fillStyle='#0c243f';context.fillRect(x-2,y-2,4,4);
      if(role==='plug'){context.fillStyle='#fff';context.fillRect(x-1,y-2,2,4);}
    }else{
      context.arc(x,y,workshop?(role==='turn'?2.7:role==='home'?2:1.2):4,0,Math.PI*2);
      context.fill();
    }
    if (stations.length <= 18 || (workshop?view.zoom>=4||
        (view.zoom>=1.4&&['work','plug','wait','store'].includes(role)):view.zoom>=2)) {
      const w = context.measureText(name).width + 4;
      for (const [left, bottom] of [[x+7, y-6], [x+7, y+14], [x-w-5, y-6]]) {
        if (left < 4 || left+w > width-4 || bottom < 14 || bottom > height-4) continue;
        if (labelsDrawn.some(([l, b, size]) => left < l+size && l < left+w && Math.abs(b-bottom) < 13)) continue;
        context.fillStyle = palette.label;
        context.fillText(name, left, bottom);
        labelsDrawn.push([left, bottom, w]);
        break;
      }
    }
  }
  if(workshop && width>350){
    context.save();
    const keys=[['蓝区',ink.B],['黄区',ink.Y],['绿区',ink.G],['限行共用段','#fb6968']];
    context.fillStyle=paintOverlay?'#f8fafcee':'#0c2238ec';
    context.fillRect(12,10,320,49);
    context.font='12px "Microsoft YaHei",sans-serif';
    keys.forEach(([label,tone],i)=>{
      context.fillStyle=tone;context.fillRect(24+i*69,23,14,3);
      context.fillStyle=palette.label;context.fillText(label,43+i*69,29);
    });
    context.fillStyle=palette.label;
    context.fillText('方块  作业位     实心点  转向     空心点  暂停     竖线  充电',23,49);
    context.restore();
  }
  const scaleText = Math.round(view.zoom * 100) + '%';
  $('map-scale').textContent = paintOverlay ? scaleText : scaleText + ' · 悬停查看站点';
  if (paintOverlay) {
    paintOverlay({canvas, context, project});
    return;
  }
  if (activePage === 'map-detail') return;
  const feeds = snapshot.rk ? [] : [snapshot.telemetry, ...(snapshot.vehicles ?? []).map(item => item.telemetry)];
  const positions = new Map();
  for (const feed of feeds) {
    const reported = feed?.vehicle;
    if (feed?.online && reported?.map_name === geometry.name && reported.confidence > 0
        && Number.isFinite(reported.x) && Number.isFinite(reported.y)) {
      positions.set(reported.vehicle_id, reported);
    }
  }
  for (const reported of positions.values()) {
    const [x, y] = project([reported.x, reported.y]);
    context.fillStyle = '#dbb1ff';
    context.beginPath();
    context.arc(x, y, 6, 0, Math.PI*2);
    context.fill();
    context.fillText(reported.vehicle_id, x + 9, y - 9);
  }
  if (!isSimulation && activePage === 'overview') {
    document.dispatchEvent(new CustomEvent('field-overview-draw', {
      detail: {canvas, context, project, scale, zoom:view.zoom},
    }));
  }
}

function drawMapVehicle({canvas, context, project, scale}, pose, label, color = '#43ebd9', textColor = '#9df8ef', compact=false) {
  const [x, y] = project([pose.x, pose.y]);
  if (x < 0 || x > canvas.clientWidth || y < 0 || y > canvas.clientHeight) return false;
  context.save();
  context.translate(x, y);
  context.rotate(-pose.yaw);
  if(compact){ const s=Math.max(.42,Math.min(1,(scale||5)/10));context.scale(s,s); }
  context.beginPath();
  context.moveTo(13, 0);
  context.lineTo(-8, -8);
  context.lineTo(-4, 0);
  context.lineTo(-8, 8);
  context.closePath();
  context.fillStyle = color;
  context.strokeStyle = '#102937';
  context.lineWidth = 2;
  context.fill();
  context.stroke();
  context.restore();
  if(!label)return true;
  context.save();
  context.fillStyle = textColor;
  context.font = '600 13px Segoe UI, sans-serif';
  const labelOffset = x > canvas.clientWidth / 2 ? -14 : 14;
  context.textAlign = labelOffset < 0 ? 'right' : 'left';
  context.fillText(label, x + labelOffset, snapshot?.rk ? y+20 : y - 7);
  context.restore();
  return true;
}

function redrawMap() {
  if (activePage === 'vehicle-debug' && geometry) drawMap(drawDebugPositionOverlay);
  if (activePage === 'overview' && snapshot) drawMap();
  if (activePage === 'map-detail') drawMap();
}

document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  const {map} = button.dataset;
  if (button.dataset.renameMap && snapshot?.rk) {
    const item = snapshot.maps.find(m => String(m.id) === button.dataset.renameMap);
    if (!item) return;
    const name = window.prompt('为地图「' + item.name + '」另存新名称。原版本、预览和调度生效图保持不变。', item.name + '-copy');
    if (name == null) return;
    if (!/^[A-Za-z0-9_-]{1,120}$/.test(name.trim())) return notify('图名限 1 至 120 位英文字母、数字、下划线与短横线',true);
    perform(() => request('/api/maps/'+item.id+'/rename', {name:name.trim()}), '已另存新版本，原图与调度生效版不变');
    return;
  }
  if (button.dataset.deleteMap) {
    if (snapshot?.map_capabilities?.archive !== true) return;
    const target = snapshot.maps.find(item => String(item.id) === button.dataset.deleteMap);
    if (target && window.confirm(`删除地图「${target.name}」？它将从地图库移除。`)) {
      perform(() => request(`/api/maps/${target.id}/archive`, {}), '已从地图库移除地图');
    }
  }
  if (map) selectMap(Number(map));
});

function formatMapCreatedAt(value) {
  if (!value) return '—';
  const time = new Date(value);
  if (!Number.isFinite(time.getTime())) return '—';
  const twoDigits = part => String(part).padStart(2, '0');
  const date = [time.getFullYear(), twoDigits(time.getMonth() + 1), twoDigits(time.getDate())];
  const clock = [time.getHours(), time.getMinutes(), time.getSeconds()].map(twoDigits);
  return date.join('-') + ' ' + clock.join(':');
}

function renderMapStorage(map) {
  if (!Number.isSafeInteger(map.id) || map.id <= 0) return '—';
  const downloadPath = `/api/maps/${map.id}/file`;
  if (map.storage_url !== downloadPath) return '—';
  const label = `调度库 / 地图 #${map.id}`;
  const title = escape(`下载 SMAP · ${location.origin}${downloadPath}`);
  return `<a class="record-link" href="${downloadPath}" download title="${title}" aria-label="下载 SMAP · ${label}">${label}</a>`;
}

function renderMaps() {
  const canDeleteMap = snapshot.map_capabilities?.archive === true;
  const running = isSimulation ? snapshot.running_map_id : snapshot.active_map_id;
  const preview = snapshot.preview_map_id;
  const selected = isSimulation ? running ?? preview : preview;
  const mapName = id => snapshot.maps.find(map => map.id === id)?.name ?? '—';
  $('map-count').textContent = `共 ${snapshot.maps.length} 张地图`;
  $('map-preview-current').textContent = mapName(preview);
  if (isSimulation) $('map-running-current').textContent = mapName(running);
  $('map-service-version').hidden = canDeleteMap;

  const rows = snapshot.maps.map(map => {
    const applied = map.id === running;
    const selectedForPreview = map.id === preview;
    const status = [
      applied ? `<span class="map-tag map-tag-active">${isSimulation ? '运行中' : '调度生效'}</span>` : '',
      selectedForPreview ? '<span class="map-tag map-tag-preview">浏览器预览</span>' : '',
      map.scan_draft ? '<span class="map-tag map-tag-draft">待布站或连线</span>' : '',
      map.spatial ? '<span class="map-tag">3D 地图</span>' : '',
    ].filter(Boolean).join('');
    const action = isSimulation ? (snapshot.map_application ? '应用' : '使用') : '设为预览';
    const apply = isSimulation || map.scan_draft ? '' :
      `<button type="button" class="map-button-success" data-field-map-apply="${map.id}" disabled>应用到导航</button>`;
    const preserve = !canDeleteMap || map.id === selected || applied || selectedForPreview;
    return `<tr><td><a class="record-link" href="/maps/${map.id}">${escape(map.name)}</a>
      <div class="map-tags">${status || '<span class="map-tag">已导入</span>'}</div></td>
      <td>${escape(map.version)}</td><td>${formatMapCreatedAt(map.created_at)}</td>
      <td class="map-storage-address">${renderMapStorage(map)}</td>
      <td><div class="row-actions">
        <a class="button map-button-primary" href="/maps/${map.id}">预览</a>
        <button type="button" class="map-button-success" data-map="${map.id}" ${map.id === selected && (!snapshot.map_application || running) ? 'disabled' : ''}>${action}</button>${apply}
        <a class="button" href="/api/maps/${map.id}/file" download>下载</a>
        <a class="button map-button-warning" href="/map-editor?id=${map.id}">编辑</a>
        ${snapshot.rk ? `<button type="button" data-rename-map="${map.id}" title="按新名称另存版本，保留原图">重命名</button>` : ''}
        <button type="button" class="map-button-danger" data-delete-map="${map.id}" ${preserve ? 'disabled' : ''}>删除</button>
      </div></td></tr>`;
  });

  const empty = '<tr><td colspan="5" class="map-list-empty">暂无地图</td></tr>';
  setMarkup($('map-list'), `<div class="table-wrap">
    <table aria-label="地图列表">
      <colgroup><col class="map-col-name"><col class="map-col-version"><col class="map-col-time"><col><col class="map-col-actions"></colgroup>
      <thead><tr><th scope="col">地图名称</th><th scope="col">版本</th><th scope="col">创建时间</th><th scope="col">存储地址</th><th scope="col">操作</th></tr></thead>
      <tbody>${rows.join('') || empty}</tbody>
    </table>
  </div>`);
  if (!isSimulation) document.dispatchEvent(new Event('field-map-list-rendered'));
}

function selectMap(id) {
  const applyToFleet = isSimulation && snapshot.map_application === true;
  perform(() => request(applyToFleet ? '/api/fleet/map-application' : '/api/map-selection', {id}),
    applyToFleet ? '已应用仿真地图' : isSimulation ? '已使用地图' : '已设置浏览器预览地图');
}

$('map-enable')?.addEventListener('click', () => selectMap(recordId));

const mapImportDialog = $('map-import-dialog');
if (mapImportDialog) {
  const open = $('map-import-open');
  const headingActions = $('page-heading-actions');
  const form = $('map-import');
  const feedback = $('map-import-error');
  const fileInput = $('map-file');
  const submit = form.querySelector('[type="submit"]');
  headingActions?.append(open);
  open.addEventListener('click', () => mapImportDialog.showModal());
  for (const close of form.querySelectorAll('.map-dialog-close')) {
    close.addEventListener('click', () => mapImportDialog.close());
  }
  mapImportDialog.addEventListener('cancel', event => {
    if (submit.disabled) event.preventDefault();
  });
  mapImportDialog.addEventListener('close', () => {
    form.reset();
    feedback.hidden = true;
  });
  fileInput.addEventListener('change', () => { feedback.hidden = true; });
  form.addEventListener('submit', event => {
    event.preventDefault();
    perform(async () => {
      const file = fileInput.files[0];
      const formButtons = [...form.querySelectorAll('button')];
      formButtons.forEach(button => { button.disabled = true; });
      feedback.hidden = true;
      try {
        const signature=file ? new Uint8Array(await file.slice(0,4).arrayBuffer()) : [];
        const spatial=signature.join(',')==='80,75,3,4';
        if (!file || !file.name.toLowerCase().endsWith('.smap') || file.size > (spatial?16_000_000:11_000_000)) {
          throw new Error('请选择 .smap 文件。JSON 最大 11 MB，3D 压缩地图最大 16 MB');
        }
        if(spatial){
          if(!snapshot?.rk)throw new Error('3D 地图需要已配置的 RoboKit 车队');
          const response=await fetch('/api/field/maps/spatial',{method:'POST',body:file,headers:{'Content-Type':'application/octet-stream'}});
          const reply=await response.json();
          if(!response.ok)throw new Error(reply.error||'3D 地图导入失败');
          mapImportDialog.close();
          return;
        }
        let document;
        try {
          document = JSON.parse(await file.text());
        } catch {
          throw new Error('文件无法解析，请选择有效的 SMAP JSON 文件');
        }
        await request('/api/maps', {document});
        mapImportDialog.close();
      } catch (error) {
        feedback.textContent = error.message;
        feedback.hidden = false;
        throw error;
      } finally {
        formButtons.forEach(button => { button.disabled = false; });
      }
    }, isSimulation ? '已导入地图，可在列表中启用' : '已导入地图，可在地图库查看版本');
  });
}

for (const [id, mode] of [['load-sample', 'sample'], ['replay', 'replay'], ['disconnect', 'stopped']]) {
  $(id)?.addEventListener('click', () => perform(() => request('/api/telemetry/source', {mode})));
}
function zoom(factor) {
  view.zoom = Math.min(8, Math.max(.25, view.zoom * factor));
  redrawMap();
}
$('zoom-out')?.addEventListener('click', () => zoom(.8));
$('zoom-in')?.addEventListener('click', () => zoom(1.25));
$('fit')?.addEventListener('click', () => {
  Object.assign(view, {zoom: 1, x: 0, y: 0});
  redrawMap();
});
canvas?.addEventListener('wheel', event => {
  if (activePage === 'vehicle-debug' && !geometry) return;
  event.preventDefault();
  zoom(event.deltaY > 0 ? .8 : 1.25);
}, {passive: false});
canvas?.addEventListener('pointerdown', event => {
  if (activePage === 'vehicle-debug' && !geometry) return;
  drag = [event.clientX, event.clientY];
  canvas.setPointerCapture(event.pointerId);
});
canvas?.addEventListener('pointermove', event => {
  const tip = $('map-tip');
  tip.hidden = true;
  if (drag) {
    view.x += event.clientX - drag[0];
    view.y += event.clientY - drag[1];
    drag = [event.clientX, event.clientY];
    redrawMap();
    return;
  }
  if (!geometry || !project) return;
  const rect = canvas.getBoundingClientRect();
  let closest = 11;
  for (const [name, position] of Object.entries(geometry.stations)) {
    const [x, y] = project(position);
    const distance = Math.hypot(x - event.clientX + rect.left, y - event.clientY + rect.top);
    if (distance < closest) {
      closest = distance;
      tip.textContent = name;
      tip.hidden = false;
    }
  }
});
canvas?.addEventListener('pointerleave', () => { $('map-tip').hidden = true; });
canvas?.addEventListener('lostpointercapture', () => { drag = null; });
if (canvas) new ResizeObserver(redrawMap).observe(canvas);

async function monitor() {
  await poll().catch(() => {});
  setTimeout(monitor, ['overview', 'vehicle-detail', 'vehicle-debug', 'telemetry'].includes(activePage) ? 500 : 1500);
}
if (isSimulation && activePage === 'overview' && window.location.hash === '#fleet') window.location.replace('/fleet');
else document.addEventListener('DOMContentLoaded', monitor, {once: true});
