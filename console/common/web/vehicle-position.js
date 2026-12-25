/* Read-only position view. The common canvas owns geometry, projection and navigation. */
let debugSceneKey, debugMapPose;
let debugObstacles = [], debugObstacleStatus = '';
let debugPositionPending = false;
let debugPositionEpoch = 0;
let debugPositionReadAt = -Infinity;

function debugPositionText(id, message) {
  const element = $(id);
  if (element.textContent !== message) element.textContent = message;
}

async function readDebugPosition(path) {
  try {
    const response = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(2200)});
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}

function debugPoseFrom(values, name) {
  if (!Array.isArray(values) || values.length !== 3 || !values.every(Number.isFinite)) return null;
  const [x, y, yaw] = values;
  return {x, y, yaw, name};
}

function debugFieldPosition(status, profile, data) {
  const id = data.active_map_id ?? data.preview_map_id;
  const name = data.maps.find(map => map.id === id)?.name;
  const map = id == null ? null : {key: 'library:' + id, path: '/api/maps/' + id, name,
    label: data.active_map_id != null ? '调度生效地图' : '浏览器预览地图'};
  const selected = profile?.gateway_id || profile?.vehicle_id;
  const vehicle = data.rk ? status?.vehicles?.[selected] : status?.vehicle;
  const matches = Boolean(selected && selected === vehicle?.id);
  const online = profile?.telemetry?.online === true || (matches && vehicle.online === true);
  const mapUncertain = [status?.map_status?.state, data.field_map_application?.state]
    .some(state => state === 'applying' || state === 'uncertain');
  const versionMatches = !mapUncertain && data.active_map_id != null && status?.active_map_id === data.active_map_id &&
    (!data.rk || (vehicle?.map === status?.active_map_name && vehicle?.map_verified === true));
  const pose = matches && versionMatches && vehicle.online === true && vehicle.localization_valid === true
    ? debugPoseFrom(vehicle.pose, profile.name) : null;
  return {map, online, pose, poseText: online && !versionMatches
    ? '位姿未显示 · 调度地图版本待确认' : '位姿未收到 · 等待有效地图定位'};
}

function debugFleetPosition(fleet, profile, data) {
  const scene = fleet?.connected === true && fleet.fresh === true && fleet.session && fleet.connection != null;
  const name = previewRobot || profile?.gateway_id || profile?.vehicle_id;
  const robot = name && fleet?.state?.robots?.[name];
  const sample = name && fleet?.state?.telemetry?.[name];
  const lightweight = fleet?.source === 'LIVE_LIGHTWEIGHT_SIMULATION';
  const available = lightweight
    ? Array.isArray(fleet.state?.traffic?.feedback_unavailable) && !fleet.state.traffic.feedback_unavailable.includes(name)
    : robot?.feedback_fresh === true;
  const online = Boolean(scene && robot && robot.dispatch_state !== 'removed' && robot.feedback_fresh !== false && available);
  if (scene) {
    const key = JSON.stringify([fleet.connection, fleet.session, fleet.map_id, fleet.map_version, fleet.map_name]);
    const located = online && (lightweight || sample?.localization?.ok === true);
    return {map: {key, path: '/api/fleet/map', name: fleet.map_name, label: '仿真运行地图', fleet},
      online: online || profile?.telemetry?.online === true, pose: located ? debugPoseFrom(sample?.pose, name) : null,
      poseText: '位姿未收到 · 等待所选车辆的有效仿真反馈'};
  }
  const id = data.running_map_id ?? data.preview_map_id;
  const map = id == null ? null : {key: 'library:' + id, path: '/api/maps/' + id,
    name: data.maps.find(item => item.id === id)?.name, label: '地图库地图'};
  return {map, online: profile?.telemetry?.online === true, pose: null, poseText: '位姿未收到 · 仿真运行反馈不可用'};
}

function debugFleetGeometry(value, fleet) {
  if (value.connection !== fleet.connection) return null;
  if (value.session != null && value.session !== fleet.session) return null;
  if (fleet.map_id != null && (value.map_id !== fleet.map_id || value.session !== fleet.session)) return null;
  if (fleet.map_version != null && value.map_version !== fleet.map_version) return null;
  const versionConfirmed = fleet.map_id != null || fleet.map_version != null ||
    (value.map_name != null ? value.map_name === fleet.map_name : fleet.map_name === 'warehouse');
  const finitePoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);
  const stations = Object.fromEntries(Object.entries(value.stations ?? {}).flatMap(([name, station]) => {
    const point = [station?.pos?.x, station?.pos?.y];
    return finitePoint(point) ? [[name, point]] : [];
  }));
  const edges = (value.paths ?? []).filter(edge =>
    Array.isArray(edge.points) && edge.points.length >= 2 && edge.points.every(finitePoint));
  const obstacles = (value.obstacles ?? []).filter(rect =>
    Array.isArray(rect) && rect.length === 4 && rect.every(Number.isFinite) && rect[2] > 0 && rect[3] > 0);
  return {stations, edges, obstacles, background: [], versionConfirmed};
}

function renderDebugPositionMap(status) {
  const hasMap = Boolean(geometry);
  const empty = $('debug-position-map-empty');
  empty.hidden = hasMap;
  if (!hasMap) empty.textContent = status;
  canvas.dataset.mapLoaded = String(hasMap);
  canvas.dataset.sceneObstacles = String(geometry?.obstacles?.length ?? 0);
  const obstacles = geometry?.obstacles?.length;
  canvas.dataset.userObstacles = String(hasMap ? debugObstacles.length : 0);
  debugPositionText('debug-position-obstacles', debugObstacleStatus ||
    (obstacles ? '场景静态障碍物 ' + obstacles + ' 处' : '实时障碍物数据未接入'));
  debugPositionText('debug-position-map-status', status);
  for (const id of ['zoom-in', 'zoom-out', 'fit']) $(id).disabled = !hasMap;
  if (hasMap) {
    $('map-scale').textContent = Math.round(view.zoom * 100) + '%';
    redrawMap();
  } else {
    $('map-scale').textContent = '—';
    canvas.dataset.vehicleVisible = 'false';
    context.clearRect(0, 0, canvas.width, canvas.height);
    project = null;
  }
}

function setDebugPositionFeedback(online, pose, message) {
  const status = $('debug-position-pose-status');
  debugMapPose = pose;
  debugObstacles = [];
  debugObstacleStatus = '';
  status.dataset.state = pose ? 'visible' : 'unavailable';
  debugPositionText('debug-position-vehicle-status', online == null ? '车辆状态待确认' : online ? '车辆在线' : '车辆离线');
  debugPositionText('debug-position-pose-status', pose
    ? '位姿已接收 · X ' + pose.x.toFixed(2) + ' m · Y ' + pose.y.toFixed(2) + ' m · 朝向 ' + pose.yaw.toFixed(2) + ' rad'
    : message);
}

function drawDebugPositionOverlay(drawing) {
  if (debugMapPose && debugObstacles.length) {
    const ctx = drawing.context;
    ctx.save();
    ctx.fillStyle = 'rgba(245, 135, 32, 0.42)';
    ctx.strokeStyle = '#b44713';
    ctx.lineWidth = 2;
    for (const region of debugObstacles) {
      ctx.beginPath();
      region.points.forEach((point, i) => {
        const [x, y] = drawing.project(point);
        if (i) ctx.lineTo(x, y);
        else ctx.moveTo(x, y);
      });
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
    }
    ctx.restore();
  }
  canvas.dataset.vehicleVisible = String(Boolean(debugMapPose &&
    drawMapVehicle(drawing, debugMapPose, debugMapPose.name, '#409eff', '#174c73')));
}

function showDebugPositionOffline() {
  debugPositionEpoch++;
  setDebugPositionFeedback(null, null, '位姿不可用 · 服务连接中断');
  renderDebugPositionMap(geometry ? '上次读取的地图 · 服务连接中断' : '地图数据不可用 · 服务连接中断');
}

async function refreshDebugPosition() {
  const panel = $('debug-position-panel');
  if (!snapshot || panel.hidden || debugPositionPending || performance.now() < debugPositionReadAt) return;
  const epoch = debugPositionEpoch;
  debugPositionPending = true;
  try {
    const runtime = await readDebugPosition(isSimulation ? '/api/fleet/state' : '/api/field/state');
    if (epoch !== debugPositionEpoch || panel.hidden) return;
    const data = snapshot;
    const profile = data.vehicles.find(vehicle => vehicle.id === recordId);
    const {map, online, pose, poseText} = isSimulation
      ? debugFleetPosition(runtime, profile, data) : debugFieldPosition(runtime, profile, data);
    if (map?.key !== debugSceneKey) {
      geometry = null;
      debugSceneKey = undefined;
      setDebugPositionFeedback(online, null, poseText);
      renderDebugPositionMap(map ? '正在读取地图' : '地图数据不可用');
      if (map) {
        const value = await readDebugPosition(map.path);
        if (epoch !== debugPositionEpoch || panel.hidden) return;
        const latestMapId = isSimulation ? snapshot.running_map_id ?? snapshot.preview_map_id
          : snapshot.active_map_id ?? snapshot.preview_map_id;
        if (snapshot !== data && !map.fleet && map.key !== 'library:' + latestMapId) return;
        const scene = value && (map.fleet ? debugFleetGeometry(value, map.fleet) : value);
        if (scene && (Object.keys(scene.stations).length || scene.background.length ||
            scene.edges.length || scene.obstacles?.length)) {
          geometry = scene;
          debugSceneKey = map.key;
          Object.assign(view, {zoom: 1, x: 0, y: 0});
        }
      }
    }
    const versionUnconfirmed = geometry?.versionConfirmed === false;
    setDebugPositionFeedback(online, geometry && !versionUnconfirmed ? pose : null,
      versionUnconfirmed ? '位姿未显示 · 运行地图版本待确认' : poseText);
    const barriers = !isSimulation && data.rk && runtime?.user_obstacles;
    if (barriers && (barriers.protected || barriers.pending?.ticket || barriers.fault)) {
      const {verified, regions, map_id: mapId} = barriers;
      if (verified === true && debugMapPose && debugSceneKey === 'library:' + mapId &&
          snapshot.active_map_id === mapId && Array.isArray(regions) && regions.length === barriers.protected &&
          regions.every(r => Array.isArray(r?.points) && r.points.length === 4 &&
            r.points.every(p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)))) {
        debugObstacles = regions;
      }
      debugObstacleStatus = debugObstacles.length ? '已核实动态障碍物 ' + debugObstacles.length + ' 处' : '动态障碍物待核对';
    }
    const mapLabel = versionUnconfirmed ? '参考地图 · 运行版本待确认'
      : geometry && map.label + ' · ' + (map.name ?? geometry.name ?? '已加载');
    renderDebugPositionMap(mapLabel || '地图数据不可用');
  } finally {
    debugPositionPending = false;
    debugPositionReadAt = performance.now() + 600;
  }
}
