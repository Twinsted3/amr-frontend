(() => {
  const lab = document.body.dataset.runtime === 'RoboKit 隔离模拟';
  const segmentLabels = ['未知', '等待', '运行', '挂起', '完成', '失败', '取消', '超时'];
  if (lab) {
    const drafts = $('field-draft-tab');
    if (drafts) drafts.hidden = true;
    const group = $('field-task-type')?.querySelector('optgroup');
    if (group) group.disabled = group.hidden = true;
    const back = document.querySelector('.vehicle-console-head a');
    if (back) {
      back.href = '/tasks/navigation';
      back.textContent = '返回单车任务';
    }
    const note = document.querySelector('.vehicle-safety-note');
    if (note) note.hidden = true;
  }
  const profiles = {
    offline: 'ROS 未连接',
    fixture: 'ROS2 接口联调模拟',
    gazebo: 'ROS2 / Gazebo 仿真',
    shadow: 'ROS2 只读联调',
    site: '配置车端联调',
    robokit: 'RoboKit TCP 模拟车',
    'robokit-pair': 'RoboKit TCP 双车',
  };
  const types = {
    standby: '到站待命',
    transport: '物料搬运',
    maintenance: '设备维护',
    inspection: '安全检查',
    charging: '充电任务',
  };
  const states = {
    queued: ['排队中', 'accepted'],
    accepting: ['等待车端受理', 'accepted'],
    accepted: ['车端已接受', 'accepted'],
    executing: ['执行中', 'running'],
    paused: ['已暂停', 'paused'],
    cancelling: ['取消中', 'paused'],
    cancelled: ['已取消', ''],
    succeeded: ['已完成', 'done'],
    rejected: ['已拒绝', 'failed'],
    failed: ['执行失败', 'failed'],
    timed_out: ['已超时', 'failed'],
    unknown: ['状态待确认', 'paused'],
  };
  const mapStates = {
    offline: ['ROS 未连接', ''],
    unapplied: ['尚未应用', ''],
    applying: ['应用中', 'accepted'],
    active: ['版本已确认', 'teal'],
    applied: ['版本已确认', 'teal'],
    failed: ['应用失败', 'failed'],
    rejected: ['应用被拒绝', 'failed'],
    rolled_back: ['已恢复旧版', 'paused'],
    uncertain: ['版本待确认', 'paused'],
  };

  const inProgress = new Set(['queued', 'accepting', 'accepted', 'executing', 'paused', 'cancelling', 'unknown', 'timed_out']);

  let state = null;
  let stateRequest = 0;
  let selectedTask = new URLSearchParams(window.location.search).get('task');
  let pendingTask = null;
  let taskBusy = false;
  let mapBusy = false;
  let targetMapId;

  function write(id, value) {
    const element = $(id);
    if (element && element.textContent !== String(value)) element.textContent = value;
  }

  function renderBadge(id, [label, tone]) {
    const element = $(id);
    if (!element) return;
    element.textContent = label;
    element.className = tone ? 'badge ' + tone : 'badge';
  }

  function taskState(task) {
    return states[task.state] ?? ['状态待确认', 'paused'];
  }

  function namedMap(id, name) {
    return id == null ? '尚未确认' : [name, '#' + id].filter(Boolean).join(' · ');
  }

  function renderContext() {
    const vehicle = state?.vehicle;
    const source = state?.profile==='rk' ? (state.simulated?'RoboKit TCP 模拟车':'RoboKit TCP') : state ? profiles[state.profile] ?? 'ROS 适配器' : '联调状态暂不可用';
    write('field-source', source);
    write('field-vehicle-id', state?.profile==='rk' && Object.keys(state.vehicles).length>1 ?
      Object.keys(state.vehicles).length+' 台' : state?.profile === 'robokit-pair' ? 'LAB-TCP-A / B' :
      vehicle?.id ?? ($('vehicle-position-state') || $('field-vehicle-pose') ? '尚未配置' : '—'));
    write('field-active-map', state ? namedMap(state.active_map_id, state.active_map_name) : '暂不可读');
    write('field-vehicle-online', !state ? '状态待确认' : vehicle?.online ? '在线' :
      vehicle ? (Number.isFinite(vehicle.odom_age_s ?? vehicle.age_s) ? '反馈过期或不可用' : '等待车况') : '未接入');
    $('field-vehicle-online')?.classList.toggle('teal', vehicle?.online === true);
    write('field-nav-map', state?.nav_map_name ?? '尚未配置');
    const site = $('site-warehouse-label');
    if (site) site.hidden = state?.profile !== 'site';
    write('field-site-warehouse', vehicle?.site_warehouse ?? '待确认');
  }

  function flag(value, on, off) {
    return typeof value === 'boolean' ? (value ? on : off) : '未上报';
  }

  function feedbackAge(value) {
    return Number.isFinite(value) && value >= 0 ? `${value.toFixed(1)} s` : '未上报';
  }

  function reportedPose(vehicle) {
    const pose = vehicle?.online && vehicle.localization_valid ? vehicle.pose : null;
    if (!Array.isArray(pose) || pose.length !== 3 || !pose.every(Number.isFinite)) return null;
    return {frame_id: 'map', x: pose[0], y: pose[1], yaw: pose[2]};
  }

  function operationMode(vehicle) {
    if (!state) return '待确认';
    if (lab) return vehicle?.accepts_commands ? '模拟执行' : '只读或暂不可控';
    if (state.profile === 'shadow' || vehicle?.accepts_commands === false) return '只读联调';
    if (!vehicle) return '未接入';
    if (['fixture', 'gazebo'].includes(state.profile)) return '隔离仿真执行';
    return vehicle.accepts_commands ? '已配置执行' : '待确认';
  }

  function driverStop(vehicle) {
    return flag(vehicle?.driver_state?.terminal_stop, '车端终停已锁定', '车端报告未锁定');
  }

  function activeVehicleTask(vehicle) {
    if (!vehicle) return null;
    return state?.tasks?.find(task => (task.vehicle_id ?? task.vehicle) === vehicle.id &&
      (task.id === vehicle.goal_task_id || inProgress.has(task.state))) || null;
  }

  function currentTaskText(vehicle, assigned = activeVehicleTask(vehicle)) {
    if (!vehicle) return '待确认';
    if (assigned) return `${assigned.name || assigned.id} · ${taskState(assigned)[0]}`;
    if (vehicle.goal_task_id) return '车端任务待对账';
    if (!vehicle.online || state?.profile === 'shadow' || vehicle.accepts_commands === false) return '未获取车端任务';
    return '无活动任务';
  }

  function linkWhen(id, href) {
    const link = $(id);
    if (!link) return;
    link.hidden = !href;
    if (href) link.href = href;
  }

  function renderCommissioning(vehicle, pose, assigned, task, navigation) {
    const canNavigate = vehicle?.online === true && state?.capabilities?.navigate === true;
    const mapId = state?.active_map_id;
    const mapReady = Number.isSafeInteger(mapId) && mapId > 0;
    const warehouse = vehicle?.site_warehouse;
    const still = vehicle?.online && vehicle.stopped === true;
    write('vehicle-position-state', pose ? (still ? '定位有效 · 停稳' : '定位有效 · 未确认停稳') : '等待有效定位');
    write('vehicle-position-detail', pose ? `X ${pose.x.toFixed(2)} · Y ${pose.y.toFixed(2)} m` : '当前位置暂不可确认');
    write('vehicle-map-title', warehouse ?? (mapReady ? '版本已确认' : '尚未确认'));
    write('vehicle-map-detail', mapReady ? namedMap(mapId, state.active_map_name) : '等待车端确认生效地图');
    write('vehicle-current-warehouse', warehouse ?? '');
    write('vehicle-task-title', task);
    write('vehicle-dispatch-state', canNavigate ? '可以下发' : state ? '暂不可下发' : '待确认');
    write('vehicle-dispatch-reason', canNavigate ? '' : navigation);
    const action = $('vehicle-dispatch-state')?.closest('.vehicle-action-tile');
    if (action) action.dataset.readiness = canNavigate ? 'ready' : state ? 'blocked' : '';
    linkWhen('vehicle-map-link', mapReady ? `/maps/${mapId}` : null);
    linkWhen('vehicle-task-link', assigned?.id ? `/tasks?task=${encodeURIComponent(assigned.id)}` : null);
    linkWhen('vehicle-dispatch-link', canNavigate ? '/tasks' : null);
  }

  function renderVehicle() {
    const vehicle = state?.vehicle;
    const pose = reportedPose(vehicle);
    const fixed = value => Number.isFinite(value) ? value.toFixed(3) : null;
    const speed = vehicle?.online ? vehicle.velocity : null;
    const driver = vehicle?.driver_state;
    const positionState = vehicle?.online ? flag(vehicle.localization_valid, '有效', '无效或过期') : '待确认';
    const mode = operationMode(vehicle);
    const odomAge = feedbackAge(vehicle?.odom_age_s ?? vehicle?.age_s);
    const assigned = activeVehicleTask(vehicle);
    const task = currentTaskText(vehicle, assigned);
    const navigation = state?.capabilities?.navigate ? '可以下发' : state?.capabilities?.navigate_reason ?? '等待连接';
    renderCommissioning(vehicle, pose, assigned, task, navigation);
    const summary = $('field-vehicle-summary');
    if (summary) setMarkup(summary, fields([
      ['车辆编号', vehicle?.id], ['ROS 命名空间', vehicle?.namespace], ['控制模式', mode],
      ['到站待命', navigation], ['地图定位', positionState], ['车端终停', driverStop(vehicle)],
      ['里程计反馈年龄', odomAge], ['当前任务', task],
      ...(state?.profile === 'site' ? [
        ['所在仓库', vehicle?.site_warehouse],
        ['车端控制权', flag(vehicle?.control_owned, '已持有', '待确认')],
        ['独立安全许可', flag(vehicle?.safety_ready, '就绪', '未就绪')],
      ] : []),
    ]));

    const container = $('field-vehicle-pose');
    if (!container) return;
    if (lab) {
      write('field-vehicle-localization', positionState);
      write('field-vehicle-motion', vehicle?.online ? flag(vehicle.stopped, '停稳', '运动中') : '待确认');
      write('field-vehicle-navigation', navigation);
      setMarkup(container, fields([['站点', vehicle?.station], ['X（m）', fixed(pose?.x)],
        ['Y（m）', fixed(pose?.y)], ['朝向（rad）', fixed(pose?.yaw)], ['推送年龄', odomAge]]));
      setMarkup($('field-ros-capabilities'), fields([['模式', mode], ['当前任务', task],
        ['控制权', flag(vehicle?.control_owned, '已核实', '未持有')], ['到站待命', navigation]]));
      setMarkup($('field-driver-state'), fields([['电量（%）', vehicle?.battery_percent],
        ['已收推送', vehicle?.push_count], ['异常', vehicle?.fault || '无']]));
      setMarkup($('field-vehicle-binding'), fields([['协议版本', vehicle?.protocol],
        ['地址', '127.0.0.1'], ['站场', vehicle?.site_warehouse], ['图版', state?.active_map_name]]));
      return;
    }
    write('field-vehicle-localization', positionState);
    write('field-vehicle-motion', vehicle?.online ? flag(vehicle.stopped, '停稳', '未确认停稳') : '待确认');
    write('field-vehicle-navigation', flag(vehicle?.navigation_ready, '服务可发现', '等待连接'));
    setMarkup(container, fields([
      ['坐标系', pose?.frame_id], ['X（m）', fixed(pose?.x)], ['Y（m）', fixed(pose?.y)],
      ['朝向（rad）', fixed(pose?.yaw)], ['线速度（m/s）', fixed(speed?.linear)], ['角速度（rad/s）', fixed(speed?.angular)],
      ['里程计反馈年龄', odomAge], ['地图位姿反馈年龄', feedbackAge(vehicle?.localization_age_s)],
      ['导航地图服务', flag(vehicle?.map_service_ready, '服务可发现', '等待连接')], ['接口异常', vehicle?.fault],
    ]));
    setMarkup($('field-ros-capabilities'), fields([
      ['控制模式', mode], ['到站待命', navigation],
      ['应用地图', state?.capabilities?.apply_map ? '可以申请应用' : state?.capabilities?.apply_map_reason ?? '等待连接'],
      ['当前任务', task],
      ...(state?.profile === 'site' ? [['控制权', flag(vehicle?.control_owned, '已持有', '未确认')],
        ['安全许可', flag(vehicle?.safety_ready, '已就绪', '未就绪')]] : []),
    ]));
    setMarkup($('field-driver-state'), fields([
      ['驱动进程', flag(driver?.driver_started, '已启动', '未启动')],
      ['电机就绪', flag(driver?.motor_ready, '车端报告就绪', '车端报告未就绪')],
      ['车端终停', driverStop(vehicle)], ['货叉活动', flag(driver?.fork_active, '执行中', '车端报告未动作')],
      ['诊断反馈年龄', feedbackAge(vehicle?.diagnostics_age_s)],
    ]));
    setMarkup($('field-vehicle-binding'), fields([
      ['配置车辆编号', vehicle?.id], ['命名空间', vehicle?.namespace],
      ['里程计话题', vehicle?.endpoints?.odom], ['定位话题', vehicle?.endpoints?.amcl_pose],
      ['诊断话题', vehicle?.endpoints?.diagnostics], ['导航动作', vehicle?.endpoints?.navigate_to_pose],
    ]));
  }

  function activeOverviewMap() {
    const id = state?.active_map_id;
    return id != null && id === snapshot?.active_map_id && id === snapshot.preview_map_id && id === loadedMap;
  }

  function renderOverview() {
    if (!$('field-map-overlay-state')) return;
    window.renderMapOrders?.(state, activeOverviewMap());
    const vehicle = state?.vehicle;
    const activeMap = state?.active_map_id;
    const previewMap = snapshot?.preview_map_id;
    let title = lab ? '模拟车当前不可见' : 'ROS 车辆当前不可见';
    let detail;
    if (!state || !snapshot) detail = '暂时无法读取联调状态。';
    else if (previewMap == null) detail = '先导入并预览地图。';
    else if (activeMap == null) detail = '调度地图版本尚未确认，当前地图仅供浏览。';
    else if (activeMap !== previewMap) {
      detail = `当前预览版本 #${previewMap}，调度生效版本 #${activeMap}。切换到生效版本后可查看车辆。`;
    } else if (!activeOverviewMap()) detail = '正在等待两处地图状态更新。';
    else if (!reportedPose(vehicle)) detail = vehicle?.online ? '等待有效的地图定位。' : '等待在线车况。';
    else {
      title = lab ? `TCP 模拟车 ${vehicle.id}` : `ROS 车辆 ${vehicle.id}`;
      detail = `${flag(vehicle.stopped, '停稳', '未确认停稳')} · ${currentTaskText(vehicle)}`;
    }
    if(state?.profile==='rk'){
      const fleet=Object.values(state.vehicles);
      const offline=fleet.filter(v=>!v.online);
      const unlocated=fleet.filter(v=>v.online&&(!v.map_verified||!reportedPose(v)));
      const names=rows=>rows.slice(0,4).map(v=>v.id).join('、')+(rows.length>4?' 等 '+rows.length+' 台':'');
      title = activeOverviewMap() ? 'RoboKit 车队' : '等待车队图版确认';
      if(offline.length)detail='离线 '+names(offline)+'，暂不显示车队位置';
      else if(activeOverviewMap())detail=unlocated.length?'尚未确认定位或图版 '+names(unlocated):
        '已定位 '+fleet.length+' 台';
      else if(state.map_status?.state==='uncertain')detail='车队图版尚未全部核实，暂不显示车辆位置';
      detail=[detail,state.error||state.hold].filter(Boolean).join(' · ');
      if(state.workshop&&activeOverviewMap()){
        const rows=Object.entries(state.workshop.cars);
        detail+=' · '+Object.entries({B:'蓝',Y:'黄',G:'绿'}).map(([z,label])=>
          label+' '+rows.filter(([n,c])=>c===z&&state.vehicles[n]?.online).length).join(' / ');
      }
      const legend=document.querySelector('.field-map-symbol.ros')?.parentNode;
      if(legend) legend.lastChild.textContent='RoboKit 车辆及朝向';
      const tcp=document.querySelector('.field-map-symbol.tcp')?.parentNode;
      if(tcp)tcp.hidden=true;
    }
    if (state?.profile === 'robokit-pair') {
      title = activeOverviewMap() ? '双车共享路网' : '等待两车图版确认';
      detail = state.hold || state.tasks.find(t => t.grant && inProgress.has(t.state))?.id || '无活动授权';
    }
    write('field-map-overlay-state', title);
    write('field-map-overlay-detail', detail);
  }

  document.addEventListener('field-overview-draw', event => {
    renderOverview();
    if (['robokit-pair','rk'].includes(state?.profile) && activeOverviewMap()) {
      Object.values(state.vehicles).forEach((car, i) => {
        if(state.profile==='rk' && (!car.map_verified || car.map!==state.active_map_name))return;
        const pose = reportedPose(car);
        if(pose&&state.workshop){
          const z=state.workshop.cars[car.id],color={B:'#40a6ff',Y:'#ffd049',G:'#39d99b'}[z];
          const moving=state.tasks.some(j=>j.vehicle===car.id&&
            ['executing','paused','charging','awaiting_road','holding','standby'].includes(j.state));
          drawMapVehicle(event.detail,pose,moving||event.detail.zoom>=2?car.id:'',color,'#eff7ff',true);
        }else if (pose) drawMapVehicle(event.detail, pose, car.id, i ? '#e6a847' : '#43ebd9');
      });
      return;
    }
    const vehicle = state?.vehicle;
    const pose = reportedPose(vehicle);
    if (pose && activeOverviewMap()) drawMapVehicle(event.detail, pose, vehicle.id);
  });

  function taskRows(tasks) {
    return tasks.map(task => {
      const [label, tone] = taskState(task);
      const name = task.name || task.id;
      const pressed = task.id === selectedTask;
      return '<tr' + (pressed ? ' class="field-selected-task"' : '') + '><td>' +
        '<button type="button" class="linklike" data-field-task="' + escape(task.id) +
        '" aria-pressed="' + pressed + '">' + escape(name) + '</button><br><small>' +
        escape(types[task.type] ?? task.type) + '</small></td><td>' + escape(task.target) +
        '</td><td>' + escape(task.vehicle_id ?? task.vehicle) + '</td><td><span class="badge ' + tone + '">' +
        label + '</span></td><td>' + escape(formatTime(task.updated_at)) + '</td></tr>';
    });
  }

  function renderTaskDetail(task) {
    const detail = $('field-task-detail');
    detail.hidden = !task;
    if (!task) return;
    const [status] = taskState(task);
    const feedback = task.feedback;
    const distance = feedback?.distance_remaining ?? feedback?.distance_remaining_m ?? feedback?.distance;
    const finalPose = Array.isArray(task.final_pose) ? task.final_pose.map(value => value.toFixed(3)).join(', ') : null;
    const cancel = task.allowed_cancel && state && !taskBusy;
    const toggle = task.state === 'paused' ? 'resume' : task.state === 'executing' ? 'pause' : null;
    const enabled = !lab || (state?.vehicle?.accepts_commands && !task.cancel_requested);
    setMarkup(detail, '<div class="card-heading"><h3>任务详情</h3>' +
      (lab && task.allowed_cancel && toggle ? '<button type="button" data-lab-action="' + toggle + '"' +
        (cancel && enabled ? '' : ' disabled') + '>' + (toggle === 'pause' ? '暂停' : '继续') + '</button>' : '') +
      (task.allowed_cancel ? '<button type="button" data-field-task-cancel' +
        (cancel && enabled ? '' : ' disabled') + '>取消任务</button>' : '') + '</div>' +
      fields([
        ...(lab ? [['已授权路线', task.segments?.map(s => s.source_id).concat(task.authorized_to).join(' → ')],
          ['逐段状态（1110）', task.segment_states?.map(code => segmentLabels[code] + ' (' + code + ')').join(' → ') ?? '待查询'],
          ['3066 应答', {prepared: '尚未发送', not_sent: '未发送', sending: '发送状态待核对',
            unconfirmed: '应答未确认，按段查询', acknowledged: '已收到 13066'}[task.send_phase]]] : []),
        ['任务编号', task.id], ['任务名称', task.name], ['任务类型', types[task.type] ?? task.type],
        ['当前状态', status], ['车辆编号', task.vehicle_id ?? task.vehicle], ['目标站点', task.target],
        ['下发地图版本', task.map_id == null ? null : '#' + task.map_id],
        ['创建时间', formatTime(task.created_at)], ['更新时间', formatTime(task.updated_at)],
        ...(lab ? task.segments.map((s, i) => ['第 ' + (i + 1) + ' 段 ID', s.task_id]) :
          [['距目标（m）', Number.isFinite(distance) ? distance.toFixed(2) : null]]),
        ['终态位姿（x, y, rad）', finalPose],
      ]) + (task.detail ? '<p><strong>处理回执</strong> ' + escape(task.detail) + '</p>' : '') +
      (feedback && Object.keys(feedback).length ? '<details class="subnote"><summary>ROS 导航反馈</summary>' +
        '<pre class="raw-data">' + escape(JSON.stringify(feedback, null, 2)) + '</pre></details>' : ''));
  }

  function renderTasks() {
    const container = $('field-task-list');
    if (!container) return;
    const tasks = [...(state?.tasks ?? [])].sort((left, right) =>
      (Date.parse(right.updated_at) || 0) - (Date.parse(left.updated_at) || 0));
    const text = $('field-task-search').value.trim().toLowerCase();
    const filter = $('field-task-filter').value;
    const open = ['queued', 'accepting', 'accepted', 'executing', 'paused', 'cancelling'];
    const problems = ['rejected', 'failed', 'timed_out', 'unknown'];
    const visible = tasks.filter(task => {
      const matchesText = [task.id, task.name, task.target, task.vehicle_id, types[task.type]]
        .some(value => text === '' || String(value ?? '').toLowerCase().includes(text));
      const matchesStatus = filter === '' || filter === task.state ||
        (filter === 'open' && open.includes(task.state)) || (filter === 'problem' && problems.includes(task.state));
      return matchesText && matchesStatus;
    });
    write('field-task-count', state ? '显示 ' + visible.length + ' / ' + tasks.length : '暂不可读');
    const focused = document.activeElement?.dataset.fieldTask;
    setMarkup(container, table(['任务名称 / 类型', '目标站点', '车辆', '状态', '更新时间'], taskRows(visible),
      !state ? '暂时无法读取任务，请确认服务连接。' : tasks.length ? '没有符合条件的任务。' : '暂无到站任务。'));
    if (focused && !container.contains(document.activeElement)) {
      [...container.querySelectorAll('[data-field-task]')].find(button => button.dataset.fieldTask === focused)?.focus();
    }
    renderTaskDetail(tasks.find(task => task.id === selectedTask));
  }

  function renderTaskForm() {
    const form = $('field-task-form');
    if (!form) return;
    const isStandby = $('field-task-type').value === 'standby';
    const business = $('field-cas-fields');
    const navigation = $('field-navigation-fields');
    const locked = taskBusy || form.dataset.businessBusy === 'true';
    const archived = !isStandby && form.dataset.businessReadOnly === 'true';
    business.hidden = isStandby;
    business.disabled = isStandby || locked || archived;
    navigation.hidden = navigation.disabled = !isStandby;
    const target = $('field-task-target');
    const activeMap = state?.active_map_id;
    const stations = Array.isArray(state?.stations) ? state.stations : [];
    const savedTarget = activeMap === targetMapId ? target.value : '';
    targetMapId = activeMap;
    const placeholder = activeMap == null ? '等待生效地图' : '选择生效地图中的站点';
    setMarkup(target, '<option value="">' + placeholder + '</option>' + stations
      .map(station => '<option value="' + escape(station) + '">' + escape(station) + '</option>').join(''));
    target.value = stations.includes(savedTarget) ? savedTarget : '';
    target.disabled = stations.length === 0 || locked;
    $('field-task-type').disabled = locked;
    $('field-task-name').disabled = locked || archived;
    const allowed = isStandby && !locked && Boolean(state?.capabilities?.navigate) && stations.length > 0;
    const submit = $('field-task-submit');
    submit.hidden = !isStandby;
    submit.disabled = !allowed;
    submit.textContent = taskBusy ? '正在提交…' : '下发任务';
    const explanation = state?.capabilities?.navigate_reason || (
      activeMap == null ? '先在地图管理应用地图。' : '等待读取可用的目标站点与导航状态。');
    const draftHelp = archived ? '归档记录可查看。' : '可保存草稿。业务任务待车端工序与回执接通后启用执行。';
    write('field-task-readiness', !isStandby ? draftHelp : taskBusy ?
      '服务器正在处理本次请求。' : allowed ? '目标站点来自当前生效的地图。' : explanation);
  }

  let reviewBusy=false;
  async function reloadMaps() {
    if(reviewBusy||mapBusy||!state?.deployment||!state.writable)return;
    const deployment=state.deployment;
    if(!window.confirm('从本机核准单读取新增图版？保留现有地图，核对通过后仍需单独申请应用。'))return;
    reviewBusy=true;
    renderMap();
    try{
      const changed=await request('/api/field/reviewed-maps',{confirm:true,deployment});
      notify('新增图版已核准，当前运行图未切换。核准单 '+changed.reference);
      await refreshField();
    }catch(error){ notify(error.message,true); }
    finally{reviewBusy=false;renderMap();}
  }

  function renderMap() {
    if (!$('field-map-status')) return;
    const current = state?.map_status;
    const canApply = Boolean(state?.capabilities?.apply_map);
    renderBadge('field-map-status', mapBusy ? ['等待应用回执', 'accepted'] :
      mapStates[current?.state] ?? (state?.active_map_id != null ? mapStates.active : ['尚未确认', 'paused']));
    const readiness = mapBusy ? '正在等待调度端和车端确认版本。' : canApply ?
      '车辆满足申请条件。请核对版本后选择应用到导航。' :
      state?.capabilities?.apply_map_reason || '等待 ROS 车辆与地图服务。';
    const approved=state?.deployment?.scope==='workshop'?state.deployment.maps:null;
    write('field-map-readiness', approved&&canApply?
      '可申请应用核准图 '+approved.join('、')+'。新版本须先独立核对。全队回读一致后生效。':readiness);
    write('field-map-detail', current?.detail === readiness ? '' : current?.detail ?? '');
    if(approved&&!$('rk-refresh-maps')){
      const refresh=document.createElement('button');
      refresh.type='button';refresh.id='rk-refresh-maps';
      refresh.textContent='读取新增核准图版';
      refresh.addEventListener('click',reloadMaps);
      $('field-map-readiness').after(refresh);
    }
    if($('rk-refresh-maps'))$('rk-refresh-maps').disabled=!approved||!canApply||mapBusy||reviewBusy;
    if($('reference-choice'))$('reference-choice').hidden=!(state?.profile==='rk'&&state.simulated&&!state.deployment);
    for (const button of document.querySelectorAll('[data-field-map-apply]')) {
      const name=button.closest('tr')?.querySelector('.record-link')?.textContent;
      const draft=approved&&!approved.includes(name);
      button.textContent=draft?'待核准':'应用到导航';
      button.title=draft?'下载新版本并按当前分色权限审核后才能应用':'';
      button.disabled = Boolean(draft || mapBusy || reviewBusy || !canApply || Number(button.dataset.fieldMapApply) === state?.active_map_id);
    }
  }

  function renderDispatchDiagnosticsLink() {
    if (!$('vehicle-dispatch-diagnostics')) return;
    const vehicle = state?.vehicle;
    const profile = snapshot?.vehicles.find(item => item.id === recordId);
    const matches = vehicle?.online === true && profile?.telemetry?.online === true &&
      profile.vehicle_id === vehicle.id;
    linkWhen('vehicle-dispatch-diagnostics', matches ? '/vehicles/ros-debug' : null);
  }

  function renderField() {
    renderDispatchDiagnosticsLink();
    renderContext();
    renderVehicle();
    renderOverview();
    if ($('field-map-overlay-state')) redrawMap();
    renderTasks();
    renderTaskForm();
    renderMap();
  }

  async function refreshField() {
    const requestId = ++stateRequest;
    let next = null;
    try {
      const response = await fetch('/api/field/state', {cache: 'no-store', signal: AbortSignal.timeout(4500)});
      if (response.ok) next = await response.json();
    } catch {
      // Disable commands if the capability status cannot be read.
    }
    if (requestId !== stateRequest) return;
    state = next;
    renderField();
  }

  async function followField() {
    await refreshField();
    setTimeout(followField, lab ? 450 : 1200);
  }

  function newRequestId() {
    if (window.crypto.randomUUID) return window.crypto.randomUUID();
    // getRandomValues also works when reaching the Ubuntu console by private-network HTTP.
    const values = window.crypto.getRandomValues(new Uint8Array(16));
    values[6] = (values[6] & 15) | 64;
    values[8] = (values[8] & 63) | 128;
    const hex = Array.from(values, byte => byte.toString(16).padStart(2, '0')).join('');
    return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5');
  }

  $('field-task-type')?.addEventListener('change', renderTaskForm);
  $('field-task-form')?.addEventListener('field-draft-state', renderTaskForm);
  $('field-task-search')?.addEventListener('input', renderTasks);
  $('field-task-filter')?.addEventListener('change', renderTasks);
  $('field-task-list')?.addEventListener('click', event => {
    const task = event.target.closest('[data-field-task]')?.dataset.fieldTask;
    if (!task) return;
    selectedTask = task === selectedTask ? null : task;
    renderTasks();
  });

  $('field-task-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const target = $('field-task-target').value;
    const name = $('field-task-name').value.trim();
    const mapId = state?.active_map_id;
    if (taskBusy || !state?.capabilities?.navigate || $('field-task-type').value !== 'standby' ||
      mapId == null || !state.stations?.includes(target)) return;
    if (!name) {
      notify('请输入任务名称。', true);
      return;
    }
    const payload = {name, type: 'standby', target, map_id: mapId};
    const signature = JSON.stringify(payload);
    if (pendingTask?.signature !== signature) pendingTask = {id: newRequestId(), signature};
    const id = pendingTask.id;
    taskBusy = true;
    renderTaskForm();
    try {
      const result = await request('/api/field/tasks', {...payload, id});
      const task = result.task ?? result;
      selectedTask = task.id ?? id;
      pendingTask = null;
      $('field-task-name').value = '';
      notify('任务 ' + selectedTask + ' · ' + taskState(task)[0]);
    } catch (error) {
      selectedTask = id;
      notify(error.message, true);
    } finally {
      taskBusy = false;
      await refreshField();
    }
  });

  $('field-task-detail')?.addEventListener('click', async event => {
    const action = event.target.closest('[data-lab-action]')?.dataset.labAction ?? 'cancel';
    if (action === 'cancel' && !event.target.closest('[data-field-task-cancel]')) return;
    const task = state?.tasks?.find(item => item.id === selectedTask);
    if (taskBusy || !task?.allowed_cancel || (action === 'cancel' && !window.confirm('取消任务「' + task.name + '」？'))) return;
    taskBusy = true;
    renderTasks();
    renderTaskForm();
    try {
      const result = await request('/api/field/tasks/' + encodeURIComponent(task.id) + '/' + action, {});
      notify('操作回执 · ' + taskState(result.task ?? result)[0]);
    } catch (error) {
      notify(error.message, true);
    } finally {
      taskBusy = false;
      await refreshField();
    }
  });

  document.addEventListener('field-map-list-rendered', renderMap);
  $('map-list')?.addEventListener('click', async event => {
    const button = event.target.closest('[data-field-map-apply]');
    if (!button || button.disabled || mapBusy || !state?.capabilities?.apply_map) return;
    const id = Number(button.dataset.fieldMapApply);
    const name = button.closest('tr')?.querySelector('.record-link')?.textContent;
    const reference=!!(state?.profile==='rk'&&state.simulated&&!state.deployment&&$('map-reference')?.checked);
    if (!window.confirm('应用地图「' + namedMap(id, name) + '」到车端导航？'+(reference?'仅限普通站点空载通行。':''))) return;
    mapBusy = true;
    renderMap();
    try {
      await request('/api/field/map-application', reference?{id,reference}:{id});
      if($('map-reference'))$('map-reference').checked=false;
      await refreshField();
      if (state?.active_map_id === id) notify('调度端和车端已确认地图 #' + id);
      else notify('已提交地图应用请求，请核对版本确认回执。');
    } catch (error) {
      notify(error.message, true);
    } finally {
      mapBusy = false;
      await Promise.allSettled([refreshField(), poll()]);
    }
  });

  followField();
})();
