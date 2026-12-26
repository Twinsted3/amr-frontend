(() => {
  const root = document.querySelector('.cas-workspace');
  if (!root) return;

  const el = id => document.getElementById('cas-task-' + id);
  const sim = document.body.dataset.mode === 'sim';
  const api = '/api/task-management/';
  const types = {
    transport: '物料搬运', maintenance: '设备维护', inspection: '安全检查', charging: '充电任务',
    move: sim?'移动后返程':'空载到站', standby: '到站待命', return: '返程',
  };
  const priorities = {low: '低', medium: '中', high: '高'};
  const groups = {
    awaiting_road:['running','入口等候'],holding:['running','等待通行'],awaiting_receipt:['running','待人工确认'],queued:['pending','待分配'], sending:['running','发送中'], checking:['running','核对中'],
    paused:['paused','已暂停'], charging:['running','充电中'],
    standby:['running','待命中'],
    draft: ['pending', '待执行'], QUEUED: ['pending', '待分配'],
    accepting: ['running', '等待接单'], accepted: ['running', '已接单'], executing: ['running', '执行中'],
    EXECUTING: ['running', '执行中'], CHARGING: ['running', '充电中'],
    PAUSED: ['paused', '已暂停'], PAUSED_ACTIVE: ['paused', '已暂停'], PAUSING: ['paused', '正在暂停'],
    succeeded: ['completed', '已完成'], DONE: ['completed', '已完成'],
    cancelled: ['cancelled', '已取消'], CANCELLED: ['cancelled', '已取消'], cancelling: ['running', '正在取消'],
    failed: ['issue', '失败'], FAILED: ['issue', '失败'], rejected: ['issue', '已拒绝'],
    unknown: ['issue', '待确认'], timed_out: ['issue', '超时'],
  };
  const operations = {pickup: '取货', dropoff: '卸货'};
  function cyclePrompt() {
    return live?.workshop
      ? '本次搬运轮数（2–100）。每轮驶离后请另下反向搬运单，原托盘回补后才开始下一轮。'
      : '本次执行几轮搬运？每轮驶离后重新申请路权（2–100）';
  }
  const actions = [
    ['view', '查看'], ['execute', '执行'], ['pause', '暂停'], ['resume', '继续'],
    ['edit', '编辑'], ['cancel', '取消'], ['delete', '删除'],
  ];
  const form = el('form'), filters = el('filters');
  const formField = name => form.elements.namedItem(name);
  const query = new URLSearchParams(location.search);
  let mode = query.get('tab') === 'chain' ? 'chain' : 'path';
  let requested = query.get('task');
  let records = {path: [], chain: []}, live = {}, nativeMap = {};
  let archive = {jobs: []}, archiveError = '', archiveKey = '', origin = 'business';
  const closed = new Set(['succeeded','cancelled','rejected','failed']);
  let recordErrors = {path: '', chain: ''}, liveError = '', readWarning = '';
  const stateUnavailable = '调度状态暂不可用，列表仅供查看。请等待自动更新或点击刷新。';
  const draftUnavailable = '草稿列表未更新，请刷新后再操作。';
  const readTimeout = '读取超时，请点击刷新。';
  let draftKey, batch = null, batchVersion = 0;
  function hasReceipt(row) {
    if(row.archived)return !!row.confirmed;
    if(row.accepted_by)return true;
    return !!(row.grant && row.vehicle && row.wire_sends?.some(x=>
      x.grant===row.grant && x.vehicle===row.vehicle &&
      (x.reply_ns || x.feedback_ns && x.feedback_states?.length && x.feedback_states.every(k=>[1,2,3,4].includes(k)))));
  }
  let submissionVersion = 0;
  const submitted = ids => {
    if (origin==='system') origin='business';
    window.dispatchEvent(new CustomEvent('amr-submit',{detail:ids}));
    // Two bounded, read-only refreshes bridge the regular 1.8 s polling
    // interval. Never synthesize a receipt from the submit response.
    if(sim || live.profile!=='rk')return;
    const version=++submissionVersion, requested=new Set(ids);
    for(const ms of [220, 670])window.setTimeout(()=>{
      if(version!==submissionVersion || busy || document.hidden || refreshPending || el('confirm-dialog').open)return;
      if(live.tasks.some(j=>requested.has(j.id) && !closed.has(j.state) && !hasReceipt(j)))void refresh();
    },ms);
  };
  let page = 1, editing = null, editRequest = 0, mapSelection = null, stations = [];
  let filtersApplied = {}, busy = false, refreshPending = false, refreshStored = false, loaded = false;

  async function get(path, body, signal) {
    const response = await fetch(path, body === undefined ? {signal} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    });
    const value = await response.json();
    if (!response.ok || value.status === 'UNKNOWN' || value.error && body !== undefined) {
      throw new Error(value.error || value.message || '请求未成功');
    }
    return value;
  }

  // Bound each field list read, including its response body. Never retry or abort a submitted action.
  async function readList(path) {
    if (sim) return get(path);
    const signal = AbortSignal.timeout(2200);
    try {
      return await get(path, undefined, signal);
    } catch (error) {
      if (signal.aborted) throw new Error(readTimeout);
      throw error;
    }
  }

  async function readStored(kind) {
    const items = [];
    let count;
    for (let part = 1; count === undefined || items.length < count; part++) {
      const result = await readList(api + kind + '?state=draft&size=50&page=' + part);
      items.push(...result.items);
      count = result.total;
      if (result.items.length < 50) break;
    }
    return Array.from(new Map(items.map(item => [item.id, item])).values());
  }

  async function readLive() {
    const next = await readList(sim ? '/api/fleet/state' : '/api/field/state');
    if (!sim && (!Array.isArray(next.tasks) || (live.profile === 'rk' && next.profile !== 'rk')
      || (next.profile === 'rk' && (!next.vehicles || typeof next.vehicles !== 'object'
        || Array.isArray(next.vehicles) || typeof next.motion !== 'boolean')))) {
      throw new Error('调度状态不完整或运行模式已变化，请核对服务并重开任务页');
    }
    return next;
  }

  // The live endpoint returns all open jobs and at most 30 recent completions.
  // Retrieve compact closed records only when that window might hide a batch row.
  async function refreshArchive(next, force) {
    const recent = next.tasks.filter(j=>closed.has(j.state));
    const key = recent.length < 30 ? '' : JSON.stringify(recent.map(j=>[j.id, j.created, j.state]));
    if (!key || next.profile!=='rk') {
      archive = {jobs: []};
      archiveError = archiveKey = '';
      return;
    }
    if (!force && key===archiveKey) return;
    try {
      const jobs = [];
      let cursor = null, more = false;
      // Auto-vacating a full batch can add nearly one support order per truck.
      // Bound the recent window and follow the stable row cursor, never a page offset.
      for (let i=0; i<2; i++) {
        const result = await readList('/api/field/fleet/history?view=tasks&limit=100'+
          (cursor?'&before='+encodeURIComponent(cursor):''));
        if (!Array.isArray(result.jobs) || result.jobs.some(j=>!j.archived || !closed.has(j.state))) {
          throw new Error('订单归档数据不完整');
        }
        jobs.push(...result.jobs);
        cursor=result.before;
        more=result.more;
        if (!more || !cursor) break;
      }
      archive = {jobs, more};
      archiveError = '';
    } catch (error) {
      archiveError = '部分已结记录未读到，请刷新。' + error.message;
    }
    archiveKey = key;
  }

  async function refresh(includeStored = false) {
    if (refreshPending) {
      if(includeStored) refreshStored=true;
      return;
    }
    refreshPending = true;
    try {
      let checks = [readLive()];
      if (includeStored) checks = checks.concat(readStored('path'), readStored('chain'));
      const results = await Promise.allSettled(checks);
      if (results[0].status === 'fulfilled') {
        const next = results[0].value;
        if (!sim) {
          if (liveError && !includeStored) refreshStored = true;
          if(live.profile==='rk'&&next.profile==='rk'&&!includeStored){
            // If an active job disappeared past the 30 recent results, fetch the durable record.
            const now=new Set(next.tasks.map(row=>row.id));
            const missing=new Set(live.tasks.filter(j=>!now.has(j.id)&&!closed.has(j.state)).map(j=>j.id));
            if(missing.size&&Object.values(records).some(group=>group.some(r=>missing.has(r.id))))refreshStored=true;
          }
          await refreshArchive(next, includeStored || !!liveError);
          live = next;
        } else if (next.fresh) {
          if (nativeMap.session !== next.session || nativeMap.connection !== next.connection) {
            nativeMap = {};
            try {
              const geometry = await get('/api/fleet/map');
              if (next.connection === geometry.connection) nativeMap = {
                ...geometry, session: next.session, connection: next.connection,
              };
            } catch { /* Individual actions will stay unavailable while the map is unconfirmed. */ }
          }
          live = next;
        } else {
          live = next;
          nativeMap = {};
        }
        liveError = '';
      } else {
        const error = results[0].reason;
        liveError = !sim && error instanceof TypeError ? '请检查服务连接。' : error.message || '读取失败';
        // A missed poll does not turn a submitted job back into an editable draft.
        if (sim) live = {};
        nativeMap = {};
      }
      if (includeStored) {
        ['path', 'chain'].forEach((kind, index) => {
          const result = results[index + 1];
          if (result.status === 'fulfilled') records[kind] = result.value;
          recordErrors[kind] = result.status === 'rejected' ? result.reason.message : '';
        });
      }
      if(live.profile==='rk' && !liveError){
        const known=new Map(live.tasks.map(job=>[job.id,job]));
        for(const group of Object.values(records))for(const row of group){
          const job=known.get(row.id);
          if(job)Object.assign(row,{state:job.state,submitted:true,robot:job.vehicle||job.accepted_by||job.spec.robot,accepted_by:job.accepted_by,onboard:job.onboard,
            detail:job.detail,receipt:job.receipt,rounds_done:job.rounds_done});
        }
      }
    } finally {
      refreshPending = false;
      if (includeStored) loaded = true;
      draw();
      if(refreshStored){refreshStored=false;void refresh(true);}
    }
  }

  function slot(station) {
    return station ? {station} : null;
  }

  function supportTask(row) {
    if (row.system_task) return row.system_task;
    return row.energy ? '补能' : row.yield_order || row.relocation ? '腾位' : '';
  }

  function liveRecords() {
    if(live.profile==='rk') {
      // In-flight data always wins, including an order with a protected stop.
      const jobs = new Map(archive.jobs.map(j=>[j.id,j]));
      for (const j of live.tasks) jobs.set(j.id,j);
      return [...jobs.values()].filter(j=>j.kind!=='chain').map(j=>({
        ...j,bucket:'native',token:'native:'+j.id,robot:j.vehicle||j.accepted_by||j.spec.robot,
        taskName:supportTask(j) ? '自动'+supportTask(j)+' · '+(j.vehicle||j.spec.robot||'待定')+' → '+j.spec.target : j.id,
        waypoint:j.spec.work?.via||[],taskType:j.kind==='charge'?'charging':j.kind,
        startPos:slot(j.spec.pickup||j.start),endPos:slot(j.spec.target),endPoint:j.spec.exit,
        pry:j.priority===100?'high':j.priority===-100?'low':'medium',created_at:j.created?new Date(j.created*1000).toISOString():''
      }));
    }
    if (!sim) return (live.tasks || []).map(task => ({
      ...task, taskType: 'standby', taskName: task.name, endPos: slot(task.target),
      map_id: task.map_id, bucket: 'native', token: 'native:' + task.id,
    }));
    return Object.values(live.state?.jobs || {}).map(task => ({
      ...task, bucket: 'native', token: 'native:' + task.id, taskName: task.id,
      taskType: task.kind === 'charge' ? 'charging' : task.kind,
      startPos: slot(task.kind === 'transport' ? task.goals?.[0] : task.origin_station),
      endPos: slot(task.goals?.at(-1)),
      waypoint: task.requirements?.via || [],
      pry: task.priority === 100 ? 'high' : task.priority === -100 ? 'low' : 'medium',
    }));
  }

  function rows() {
    const stored = records[mode].map(row => ({...row, bucket: mode, token: mode + ':' + row.id}));
    if (mode === 'chain') return live.profile==='rk' ? stored.map(row=>{
      const job=live.tasks.find(j=>j.kind==='chain'&&j.id===row.id);
      return job ? {...row,...job,submitted:true} : row;
    }) : stored;
    const storedById = new Map(stored.map(row => [row.id, row]));
    const running = liveRecords().map(row => {
      const origin = storedById.get(row.id);
      if (origin) {
        storedById.delete(row.id);
        return {...origin, ...row, taskName: origin.taskName, bucket: 'linked', token: 'native:' + row.id,
          ...(live.profile==='rk'?{startPos:origin.startPos,endPos:origin.endPos,waypoint:origin.waypoint}:{}),
          isCycle: origin.isCycle, desc: origin.desc, runHeight: origin.runHeight, endPoint: row.endPoint || origin.endPoint};
      }
      return row;
    });
    return running.concat(Array.from(storedById.values())).sort((a, b) =>
      String(b.created_at || '').localeCompare(String(a.created_at || '')) || a.id.localeCompare(b.id));
  }

  function status(row, display = false) {
    if (display && !sim && liveError && (row.submitted || row.spec || row.bucket === 'native')) {
      return ['issue', '状态待核'];
    }
    if (row.onboard?.withdrawing) return ['pending','核对撤回'];
    if (row.state==='queued' && row.onboard) return row.accepted_by
      ? ['running',row.onboard.order.condition==='previous_charge'?'已接单 · 等前单和补能':
        row.onboard.order.condition==='charge'?'已接单 · 等补能':'已接单 · 等放行']
      : ['issue','回证待核'];
    if (row.state==='awaiting_road' && row.bay_stop) return ['running','等待驶离'];
    if (row.material_stage && !row.material_stage.release) {
      if (row.state==='executing') return ['running','空载接近'];
      if (row.state==='awaiting_road') return ['running','等待放行'];
    }
    return groups[row.state] || ['issue', '待确认'];
  }

  function parking(row) {
    if (row.bypassed_parking) return '清场后接续';
    if (row.auto_park && !row.vehicle) return '自动停靠';
    return row.endPoint;
  }

  function formatPoint(point) {
    if (!point) return '—';
    const work = operations[point.operation];
    return point.station + (work ? ' · ' + work : '') +
      (point.forkHeight == null ? '' : ' · ' + Number(point.forkHeight).toFixed(2) + ' m');
  }

  function simSubmitReason(row) {
    if (!sim) return '实车的此类任务等待对应车端作业接口与回执';
    if (recordErrors.path) return '请先重新读取任务记录';
    if (!live.fresh || !live.can_command) return '仿真执行端尚未就绪';
    if (!['transport', 'charging'].includes(row.taskType)) return '等待甲方工序及回执接口确认';
    const actualMap = Number.isInteger(live.map_id) && row.map_id === live.map_id;
    if (row.taskType === 'charging') {
      if (row.startPos || row.waypoint.length || row.endPoint || row.runHeight != null || row.isCycle
          || row.endPos && (row.endPos.operation !== 'none' || !row.endPos.station.startsWith('CP_'))) {
        return '仿真充电仅可指定一个有效充电点';
      }
      if (row.endPos && (!actualMap || !Object.hasOwn(nativeMap.stations || {}, row.endPos.station))) {
        return '充电点与当前运行地图未确认一致';
      }
      return Object.values(live.state?.robots || {}).some(robot => robot.dispatch_state === 'enabled')
        ? '' : '当前无可用于充电的车辆';
    }
    if (!row.startPos || !row.endPos || row.startPos.station === row.endPos.station) return '请选择不同的起始位置和目标位置';
    if (row.isCycle || row.endPoint || row.runHeight != null || row.startPos.forkHeight != null
        || row.endPos.forkHeight != null || !['none', 'pickup'].includes(row.startPos.operation)
        || !['none', 'dropoff'].includes(row.endPos.operation)) return '当前执行端尚不支持这份任务中的选项';
    if (!actualMap || !nativeMap.stations) return '任务地图与当前运行地图未确认一致';
    return [row.startPos.station, row.endPos.station, ...row.waypoint].every(
      station => Object.hasOwn(nativeMap.stations, station)) ? '' : '运行地图不包含全部站点';
  }

  function unavailable(row, operation) {
    if (operation === 'view') return '';
    if (row.archived) return '已归档，请查看授权与执行记录';
    if (!sim && liveError) return stateUnavailable;
    if (!sim && recordErrors[row.bucket] && row.state === 'draft' && !row.submitted) return draftUnavailable;
    if (busy) return '正在提交操作';
    if(live.profile==='rk'){
      if(row.state==='draft'&&!row.submitted){
        if(['edit','delete'].includes(operation))return '';
        if(operation!=='execute')return '待执行';
        if(!live.motion||!live.active_map_id||live.error)return '请核对执行权限及图版';
        if(row.bucket==='chain')return '';
        const required={transport:'transport',charging:'charge',maintenance:'human_work',inspection:'human_work'}[row.taskType];
        if(!required||!Object.values(live.vehicles).some(v=>v.features?.includes(required)))return '车队未核准该工艺';
        return (row.endPoint || live.intake?.automatic_exit) && row.endPos ? '' : '需填写目标位置和停靠点';
      }
      if(!live.motion)return '只读部署';
      if(live.error)return '调度状态异常，请先核实';
      if(row.submitted&&!row.spec)return '执行记录已归档，请查看历史';
      if(row.rotation_id&&!['pause','resume'].includes(operation))return '环内车辆正在按授权顺序腾位';
      if(row.dependency&&!row.dependency.released_ns)return '车端已接续，请在前单核对队列';
      if(operation==='receipt'&&row.state==='awaiting_receipt')return '';
      if(operation==='resume'&&row.legacy_pickup)return '请在到站与车队调度中先复核旧单货物';
      if(operation==='pause'&&row.state==='executing'||operation==='resume'&&row.state==='paused')return '';
      if(operation==='cancel'&&!row.exchange?.released_ns&&!row.cut&&(['queued','holding'].includes(row.state)||
           ['executing','paused'].includes(row.state)&&['move','standby','return','chain'].includes(row.kind)&&
           !['ForkHeight','ForkForward'].includes(row.segments?.at(-1)?.operation))) return '';
      return '当前状态不允许该操作';
    }
    if (row.bucket === 'path' || row.bucket === 'chain') {
      if (operation === 'edit' || operation === 'delete') return '';
      if (operation === 'execute') return row.bucket === 'chain' ? '等待任务链执行及回执接口' : simSubmitReason(row);
      return '当前为待执行任务';
    }
    if (operation === 'delete') return '执行记录保留供追溯';
    if (operation === 'execute') return '任务已提交';
    if (!sim) {
      if (operation !== 'cancel') return '实车仅提供已确认的取消接口';
      return row.allowed_cancel && row.state !== 'cancelling' ? '' : '当前任务不能取消';
    }
    if (!live.can_command) return '仿真执行端尚未就绪';
    if (operation === 'edit') {
      return ['QUEUED', 'PAUSED'].includes(row.state) && !row.robot && !row.execution_id
        && !row.handoff?.phase && ['transport', 'move', 'standby'].includes(row.kind) ? '' : '任务当前不可编辑';
    }
    const statePermissions = {
      pause: ['QUEUED', 'EXECUTING'],
      resume: ['PAUSED', 'PAUSED_ACTIVE'],
      cancel: ['QUEUED', 'EXECUTING', 'PAUSED', 'PAUSED_ACTIVE', 'PAUSING', 'CHARGING', 'WAITING'],
    };
    if (live.source === 'LIVE_LIGHTWEIGHT_SIMULATION' && row.robot && row.state !== 'CHARGING') {
      return '轻量仿真中请等待当前动作到站后再操作';
    }
    return statePermissions[operation]?.includes(row.state) ? '' : '当前状态不能使用此操作';
  }

  function tableRow(row, header) {
    const group = status(row, true);
    const steps = mode === 'chain';
    const values = steps ? [row.id, row.taskName, row.desc, group[1]]
      : [row.id, row.taskName, types[row.taskType], formatPoint(row.startPos), formatPoint(row.endPos),
        row.waypoint?.join('、'), parking(row), row.runHeight == null ? '—' : Number(row.runHeight).toFixed(2),
        row.isCycle ? '是' : '否', group[1], priorities[row.pry]];
    const commands=live.profile==='rk'&&row.state==='awaiting_receipt' ? [...actions,['receipt','记录回执']] : actions;
    const buttons = commands.map(([operation, label]) => {
      const blocked = unavailable(row, operation);
      return '<button type="button" data-task-token="' + escape(row.token) + '" data-cas-action="' + operation +
        '"' + (blocked ? ' disabled title="' + escape(blocked) + '"' : '') + '>' + label + '</button>';
    }).join('');
    const compact = steps ? [3] : [2, 7, 8, 9, 10];
    const confirmed = hasReceipt(row);
    return '<tr data-order="'+escape(row.id)+'" data-received="'+!!confirmed+'">' + values.map((value, index) => {
      const classes = index === 0 ? ' class="cas-task-id" title="' + escape(value) + '"'
        : compact.includes(index) ? ' class="cas-task-nowrap"' : '';
      const text = escape(value || '—');
      let content = text;
      if (index === (steps ? 3 : 9)) {
        content = '<span class="cas-task-state" data-state="' + group[0] + '">' + text + '</span>';
        if(row.robot)content+='<small class="cas-task-car">'+escape(row.robot)+(confirmed?' · 已回证':'')+'</small>';
      } else if (!steps && index === 2 && value) {
        content = '<span class="cas-task-state cas-task-type">' + text + '</span>';
      } else if (!steps && index === 10 && value) {
        content = '<span class="cas-task-state" data-priority="' + escape(row.pry) + '">' + text + '</span>';
      }
      return '<td' + classes + ' data-label="'+escape(header[index])+'">' + content + '</td>';
    }).join('') +
      '<td class="cas-task-actions"><div>' + buttons + '</div></td></tr>';
  }

  function matches(row) {
    const term = (filtersApplied.search || '').trim().toLowerCase();
    const words = [row.id, row.taskName, types[row.taskType], row.startPos?.station, row.endPos?.station, row.robot, parking(row)];
    if (term && !words.some(word => String(word || '').toLowerCase().includes(term))) return false;
    if (filtersApplied.state && status(row)[0] !== filtersApplied.state) return false;
    if (mode === 'chain') return true;
    if (filtersApplied.priority && row.pry !== filtersApplied.priority) return false;
    const created = new Date(row.created_at);
    const date = row.created_at && Number.isFinite(created.getTime())
      ? [created.getFullYear(), created.getMonth() + 1, created.getDate()]
        .map(part => String(part).padStart(2, '0')).join('-') : '';
    return !(filtersApplied.from && (!date || date < filtersApplied.from)
      || filtersApplied.to && (!date || date > filtersApplied.to));
  }

  function notice(message, error = false, id = 'notice') {
    el(id).textContent = message;
    el(id).dataset.error = String(error);
  }

  function draw() {
    const allRows = rows();
    const archiveIssue = mode==='path' ? archiveError : '';
    const incomplete = !sim && Boolean(recordErrors[mode] || liveError || archiveIssue);
    const countsReady = loaded && !incomplete;
    const system = mode==='path' && live.workshop ? allRows.filter(supportTask) : [];
    const split = system.length>0;
    el('origin').hidden=!split;
    if (split) {
      const totals = {system:system.length, business:allRows.length-system.length, all:allRows.length};
      for (const button of el('origin').querySelectorAll('[data-cas-origin]')) {
        const key=button.dataset.casOrigin;
        button.setAttribute('aria-pressed',String(key===origin));
        button.querySelector('strong').textContent=countsReady?totals[key]:'—';
      }
      const active=system.filter(r=>!closed.has(r.state)).length;
      const issues=system.filter(r=>status(r)[0]==='issue').length;
      el('extra').textContent=countsReady ? '系统自动补能与腾位 · '+active+' 笔在办'+(issues?' · '+issues+' 笔异常或待核':'') : '';
    }
    const listed=!split || origin==='all'?allRows:origin==='system'?system:allRows.filter(row=>!supportTask(row));
    el('table').setAttribute('aria-busy', String(!loaded));
    for (const button of root.querySelectorAll('[data-cas-kind]')) {
      button.setAttribute('aria-pressed', String(button.dataset.casKind === mode));
    }
    for (const control of root.querySelectorAll('[data-cas-path-filter]')) control.hidden = mode === 'chain';
    el('stats').hidden = mode === 'chain';
    el('new').textContent = mode === 'chain' ? '新建自定义任务' : '新建任务';
    el('import').hidden = mode!=='path' || !live.intake?.csv;
    el('import').disabled = !live.active_map_id || liveError!=='' || !live.motion || busy;
    const total = listed.length;
    const stats = {total, running: 0, completed: 0, pending: 0};
    for (const item of listed) {
      const group = status(item)[0];
      if (Object.hasOwn(stats, group)) stats[group]++;
    }
    for (const card of el('stats').querySelectorAll('[data-cas-stat]')) {
      card.textContent = countsReady ? String(stats[card.dataset.casStat]) : '—';
      card.closest('button')?.setAttribute('aria-pressed',String((filtersApplied.state||'total')===card.dataset.casStat));
    }
    const found = listed.filter(matches);
    const size = Number(el('size').value), pages = Math.max(1, Math.ceil(found.length / size));
    page = Math.min(page, pages);
    const header = mode === 'chain' ? ['ID', '名称', '备注', '状态']
      : ['任务 ID', '任务名称', '任务类型', '起始位置', '目标位置', '必经点', '停靠点', '运货高度（m）',
        '是否循环', '状态', '优先级'];
    const rowsMarkup = found.slice((page - 1) * size, page * size).map(row=>tableRow(row,header)).join('');
    const empty = rowsMarkup ? '' : '<p class="cas-task-empty">' +
      (!loaded ? '正在读取任务' : incomplete ? '任务列表未完整读取，请刷新。' : '暂无匹配任务') + '</p>';
    const focus = document.activeElement;
    setMarkup(el('table'), '<table data-kind="' + mode + '"><thead><tr>' +
      header.map(label => '<th scope="col">' + label + '</th>').join('') +
      '<th scope="col" class="cas-task-actions">操作</th></tr></thead><tbody>' +
      rowsMarkup + '</tbody></table>' + empty);
    if (focus?.dataset?.taskToken && !focus.isConnected) {
      Array.from(el('table').querySelectorAll('[data-task-token]')).find(button =>
        button.dataset.taskToken === focus.dataset.taskToken && button.dataset.casAction === focus.dataset.casAction)?.focus();
    }
    const more = mode==='path' && archive.more && countsReady;
    el('count').textContent = countsReady ? (more?'当前 ':'共 ') + found.length + ' 条' : incomplete ? '条数待核实' : '';
    el('archive').hidden = !more;
    el('current').textContent = page;
    el('current').setAttribute('aria-label', countsReady ? '第 ' + page + ' / ' + pages + ' 页'
      : '当前第 ' + page + ' 页，总页数待核实');
    const jump = el('jump');
    jump.max = pages;
    if (document.activeElement !== jump) jump.value = page;
    el('previous').disabled = page === 1;
    el('next').disabled = page >= pages;
    const listIssue = recordErrors[mode] === readTimeout ? '草稿列表读取超时，旧草稿仅供查看。请点击刷新。' : recordErrors[mode];
    const stateIssue = !sim && liveError ? (liveError === readTimeout
      ? '调度状态暂不可用，列表仅供查看。' + readTimeout : stateUnavailable + ' ' + liveError)
      : mode === 'path' ? liveError : '';
    const errors = [listIssue, stateIssue, archiveIssue].filter(Boolean);
    if (errors.length) {
      readWarning = errors.join(' · ');
      notice(readWarning, true);
    } else if (readWarning) {
      if (el('notice').textContent === readWarning) notice('');
      readWarning = '';
    }
    if (requested && mode === 'path') {
      const row = allRows.find(item => item.id === requested);
      if (row && !el('form-dialog').open) {
        requested = null;
        view(row);
      }
    }
  }

  // Additional operations live in the original task details. Keep emergency
  // controls and engineering diagnostics on their original pages.
  function changeControls(row){
    const shop=live.workshop, actor=row.vehicle||row.accepted_by||row.spec?.robot;
    if(live.profile!=='rk'||!row.spec||!shop||!live.motion||live.error||liveError||
       ['succeeded','failed','rejected','cancelled'].includes(row.state))return;
    const panel=document.createElement('section');
    panel.className='cas-task-adjust';
    const label=document.createElement('strong');
    label.textContent='调度操作';
    panel.append(label);
    const moving=['move','return','standby'].includes(row.kind);
    const queued=row.state==='queued';
    const type=n=>shop.stations[n]?.[1];
    const zone=shop.stations[row.spec.target]?.[0];
    const pendingReceipt=row.onboard&&!row.onboard.grant;
    const restricted=pendingReceipt&&(!row.accepted_by||row.onboard.withdrawing)||row.energy||row.exchange||row.yield_order||row.rotation_id||row.waiting_for||
      row.next_job||row.cut||row.change||(row.dependency&&!row.dependency.released_ns);
    const criteria=(row.segments||[]).slice(0,-1).filter((s,i)=>row.progress?.[i]===1&&
      ['stop','gate','wait'].includes(type(s.id))&&!s.operation);
    const urgent=live.tasks.filter(j=>j.state==='queued'&&j.priority===100&&j.spec?.robot===actor&&
      j.received_ns>row.received_ns&&!j.waiting_for&&['transport','move','return'].includes(j.kind));
    const targets=Object.keys(shop.stations).filter(n=>n!==row.spec.target&&shop.stations[n][0]===zone&&
       (['wait','store'].includes(type(n))||n===shop.homes[actor]));
    const others=Object.keys(shop.cars).filter(n=>n!==actor&&shop.cars[n]===zone&&
       live.vehicles[n]?.online&&live.vehicles[n]?.owned&&live.vehicles[n]?.map_verified&&
       (!['home'].includes(type(row.spec.target))||shop.homes[n]===row.spec.target)&&
       (row.auto_park||!row.spec.exit||type(row.spec.exit)!=='home'||shop.homes[n]===row.spec.exit));
    const list=[];
    if(!restricted&&queued){
      list.push(['priority','调整优先级','优先级',[['100','高'],['0','中'],['-100','低']]]);
      if(!row.urgent)list.push(['expedite','排队插队']);
    }
    if(!restricted&&(queued||row.state==='holding'||(row.state==='paused'&&!row.gate&&criteria.length))){
      if(moving&&targets.length)list.push(['replace','替换目标','新目标',targets.map(n=>[n,n])]);
      if((moving||queued&&row.kind==='transport')&&others.length)list.push(['reassign','转派','接续车辆',others.map(n=>[n,n])]);
    }
    const inApproach=row.kind==='transport'&&row.phases?.[0]==='approach';
    if(!restricted&&row.leg===0&&!row.gate&&(inApproach||['move','return'].includes(row.kind))&&
       (row.state==='awaiting_road'||row.state==='executing'&&criteria.length)){
      if(urgent.length)list.push(['interpose','先办急单','后到急单',urgent.map(j=>[j.id,j.id])]);
      if(live.vehicles[actor]?.soc<.89)list.push(['insert_charge','途中插充']);
      list.push(['cancel_at_stop','停稳撤销']);
    }
    if(row.state==='standby')list.push(['finish_standby','结束待命']);
    if(!row.finish_cycle&&row.spec.work?.repeats>1&&row.kind==='transport')list.push(['finish_cycle','本轮后结束']);
    const feedback=document.createElement('p');
    feedback.setAttribute('role','status');
    feedback.id='cas-task-adjust-status';
    if(!list.length){
      feedback.textContent=pendingReceipt?'正在核实车端接单或撤回，暂不能变更。':
        row.rotation_id?'正在按核准顺序腾位，已发路径受保护。':
        row.waiting_for?'保留原业务，等待插入任务完成。':
        row.next_job||row.dependency&&!row.dependency.released_ns?'后单已绑定车端队列，请先核实前序。':
        row.kind==='transport'?'取卸、带货和退出期间保护原授权。确认卸货、空载并清场后方可接续。':
        '本段没有可改派的安全停点，请在下一个允许操作的阶段复核。';
      panel.append(feedback);
      el('detail').append(panel);
      return;
    }
    const form=document.createElement('form');
    function option(key,title,items){
      const wrap=document.createElement('label');
      const select=document.createElement('select');
      select.id='cas-task-adjust-'+key;
      wrap.append(title,select);form.append(wrap);
      select.replaceChildren(...items.map(([key,text])=>new Option(text,key)));
      return select;
    }
    const action=option('operation','操作',list);
    const value=option('value','选择',[]);
    const edge=option('cut','截停点',criteria.map(s=>[s.task_id,s.id]));
    const ok=document.createElement('button');
    ok.textContent='确认变更';
    ok.type='submit';ok.className='primary';ok.id='cas-task-adjust-apply';
    function switchOp(){
      const [op,,title,items]=list.find(x=>x[0]===action.value);
      value.parentNode.hidden=!items;
      if(items){
        value.parentNode.firstChild.nodeValue=title;
        value.replaceChildren(...items.map(([key,text])=>new Option(text,key)));
        if(op==='priority')value.value=String(row.priority);
      }
      const cut=row.state==='paused'&&['replace','reassign'].includes(op);
      edge.parentNode.hidden=!cut;
      feedback.textContent=pendingReceipt?'先由原车确认撤回待执行单，再按新条件重新排队，保留最初提交时间。':
        cut?'先核实后段取消，再点继续驶至截停点。原车停稳后变更生效。':
        ['insert_charge','interpose','cancel_at_stop'].includes(op)?'仅在核准空载停点变更。原任务与车端队列将保留核对记录。':
        '按当前图版、任务修订和车端回证核实后执行。';
      ok.disabled=false;
    }
    action.onchange=switchOp;switchOp();
    form.append(ok);
    form.onsubmit=async event=>{
      event.preventDefault();
      if(busy||ok.disabled)return;
      const op=action.value;
      const current=live.tasks.find(j=>j.id===row.id);
      if(liveError||!current||current.revision!==row.revision||row.map_id!==live.active_map_id){
        feedback.textContent='状态或图版已变化，请关闭详情并重新查看。';return;
      }
      const data={operation:op,id:row.id,robot:row.vehicle,grant:row.grant,revision:row.revision,
                  map_id:row.map_id,confirm:true};
      if(op==='priority')data.priority=Number(value.value);
      if(op==='replace')data.target=value.value;
      if(op==='reassign')data.new_robot=value.value;
      if(op==='interpose')data.urgent_id=value.value;
      if(!edge.parentNode.hidden)data.task_id=edge.value;
      if(!window.confirm('确认对 '+row.id+' 执行「'+action.selectedOptions[0].textContent+'」？'))return;
      ok.disabled=busy=true;
      try{
        await get('/api/field/fleet/tasks',data);
        notice(data.task_id?'已申请截停。确认暂停后请点继续，抵达截停点后变更生效。':'请求已登记，请核对车端反馈。');
        el('detail-dialog').close();
      }catch(error){feedback.textContent=error.message;ok.disabled=false;}
      finally{busy=false;await refresh(true);}
    };
    panel.append(form,feedback);
    el('detail').append(panel);
  }

  // Selection exclusions describe individual vehicles. Keep those counts
  // distinct from the order's status and from independent charging jobs.
  function dispatchFeedback(row) {
    const feedback = row.detail || row.reason;
    const standard = [['最新反馈', feedback]];
    if (liveError || live.profile !== 'rk' || row.state !== 'queued' || !row.spec ||
        row.spec.robot || row.vehicle || row.onboard || row.accepted_by || supportTask(row) ||
        row.retired?.length || row.wire_sends?.length || row.prior_onboard?.length) return standard;

    const exclusions = Object.entries(row.decision?.excluded || {}).filter(([,count])=>count > 0);
    const matched = exclusions.some(([reason])=>reason === feedback);
    const info = matched ? [['最新反馈', '自动选车中，等待符合条件的车辆']] : standard;
    if (exclusions.length) info.push(['候选排除原因', exclusions.map(([reason,count])=>reason+' '+count+' 台').join('，')]);

    const shop = live.workshop;
    const zone = shop?.stations?.[row.spec.target]?.[0];
    const color = ({B:'蓝',Y:'黄',G:'绿'})[zone];
    if (!color || !shop.cars || !live.roster?.entries) return info;
    const cars = Object.keys(shop.cars).filter(name=>shop.cars[name]===zone);
    const included = cars.filter(name=>live.roster.entries[name]?.enabled);
    const charging = live.tasks.filter(job=>job.kind==='charge' && !closed.has(job.state) &&
      included.includes(job.vehicle || job.spec?.robot));
    if (cars.length) info.push(['调度范围', color+'区纳入调度 '+included.length+' / '+cars.length+' 台']);
    if (charging.length) {
      const sample = charging.slice(0,3).map(job=>(job.vehicle || job.spec.robot)+' → '+job.spec.target+' · '+status(job,true)[1]);
      if (charging.length > sample.length) sample.push('共 '+charging.length+' 笔');
      info.push(['同区补能单',sample.join('，')+'。补能回证仅对应充电任务。']);
    }
    return info;
  }

  function view(row) {
    const labels = [['编号', row.id], ['名称', row.taskName], ['状态', status(row, true)[1]],
      ['创建时间', row.created_at ? formatTime(row.created_at) : '—'], ['备注', row.desc]];
    if (row.bucket !== 'chain') {
      labels.push(['任务类型', types[row.taskType]], ['优先级', priorities[row.pry]],
        ['起始位置', formatPoint(row.startPos)], ['目标位置', formatPoint(row.endPos)],
        ['必经点', row.waypoint?.join('、')], ['停靠点', parking(row)],
        ['运货高度', row.runHeight == null ? '—' : Number(row.runHeight).toFixed(2) + ' m'],
        ['是否循环', row.isCycle ? '是' : '否'], ['执行车辆', row.vehicle_id || row.robot || row.next_robot],
        ...dispatchFeedback(row));
    }
    if(row.onboard?.receipt)labels.push(
      ['车端接单',row.onboard.order.vehicle+' · '+row.onboard.receipt.task_id],
      ['依赖任务',[row.onboard.order.predecessor,row.onboard.charging_parent].filter(Boolean).join(' → ')||'等待可用充电位'],
      ['运动许可',row.onboard.grant||'尚未发出']);
    for(const old of row.prior_onboard||[])labels.push(['原车已撤回',
      old.order.vehicle+' · '+old.order.target+' · '+old.receipt.task_id+' · '+old.reason]);
    if(row.selection?.reason)labels.push(['选车依据',row.selection.reason]);
    if(row.dependency)labels.push(['接续前单',row.dependency.id+' · '+row.dependency.end],
      ['车端队列',row.dependency.released_ns?(row.dependency.cut?'已从前单截停点接续':'前单已结束，已接续'):
        row.state==='cancelling'?'正在核对撤销和前单停车':
        row.state==='accepted'&&row.dependency.confirmed_ns?'已核实受理，等待前单结束':'正在核实接续段']);
    if(row.next_job)labels.push(['接续后单',row.next_job]);
    if(row.material_stage) {
      const stage=row.material_stage;
      if(stage.forecast)labels.push(['接续估计','预计卸货后与 '+stage.forecast.waiting+' 争用通道，进场前复核']);
      labels.push(['实物前单',stage.job+' · 托盘 '+stage.tag],
        ['取货放行',stage.release?'已核实前车清场和取卸位':'仅授权空驶至 '+row.approach_stop+'，须核实前车清场和取卸位']);
    }
    if(row.custody)labels.push(['实物归属',row.custody.holder||'待核实'],['托盘标签',row.custody.tag]);
    if(row.bypassed_parking)labels.push(['清场后接续',row.successor+' · 未经过 '+row.bypassed_parking]);
    if(row.from_clearance)labels.push(['前单清场点',row.from_clearance.station]);
    if(row.receipt)labels.push([row.receipt.source==='operator-simulation'?'模拟人工回执':'人工回执',row.receipt.note],['确认时间',formatTime(row.receipt.at)]);
    if(row.spec?.work?.repeats>1)labels.push(['已完成轮次',(row.rounds_done||0)+' / '+row.spec.work.repeats]);
    const markup = '<dl class="cas-task-detail-data">' + labels.map(([label, value]) =>
      '<div><dt>' + escape(label) + '</dt><dd>' + escape(value || '—') + '</dd></div>').join('') + '</dl>';
    const chain = row.bucket === 'chain' ? '<h3>任务链 JSON</h3><pre>' +
      escape(JSON.stringify(row.steps, null, 2)) + '</pre>' : '';
    const link = sim && ['native', 'linked'].includes(row.bucket)
      ? '<a class="button" href="/tasks/detail?job=' + encodeURIComponent(row.id) + '">查看执行记录</a>'
      : live.profile==='rk'&&(row.submitted||row.spec)
      ? '<a class="button" href="/tasks/fleet?job='+encodeURIComponent(row.id)+'">查看授权与执行记录</a>' : '';
    el('detail').innerHTML = markup + chain + link;
    changeControls(row);
    el('detail-dialog').showModal();
  }

  function stationOptions(selected = '', values = stations, empty = '暂不指定') {
    if (selected && !values.includes(selected) && !live.intake) values = [selected, ...values];
    return '<option value="">'+empty+'</option>' + values.map(station =>
      '<option value="' + escape(station) + '"' + (selected === station ? ' selected' : '') +
      '>' + escape(station) + '</option>').join('');
  }

  function eligible(role) {
    if (!live.intake || mapSelection !== live.active_map_id) return stations;
    const mode = formField('taskType').value, assigned = formField('assigned').value;
    const picked = formField('startStation').value, goal = formField('endStation').value;
    const z = live.workshop;
    const group = z?.cars[assigned] || (role!=='start' && z?.stations[picked]?.[0])
      || (role==='park' && z?.stations[goal]?.[0]);
    return stations.filter(k=>{
      const type=live.point_types[k], [color,kind]=z?.stations[k]||[];
      if (group && color!==group) return false;
      if (role==='park') return type==='LocationMark' && (!z || ['wait','home','store'].includes(kind) &&
        (kind!=='home'||!assigned||z.homes[assigned]===k));
      if (role==='via') return type==='LocationMark' && (!z || ['gate','stop','road','wait'].includes(kind));
      if (mode==='charging') return role==='end' && type==='ChargePoint';
      if (mode==='transport') return type==='ActionPoint' && (role==='start'||k!==picked) &&
          (!z?.stock || !Object.keys(z.stock).length || (role==='start')===Object.hasOwn(z.stock,k));
      return type==='LocationMark' && (!z||['wait','store'].includes(kind));
    });
  }

  function constrainForm() {
    if (!live.intake || mode!=='path' || mapSelection!==live.active_map_id) return;
    const task = formField('taskType').value;
    for(const prefix of ['start','end']){
      const field = formField(prefix+'Station');
      field.innerHTML = stationOptions(field.value,eligible(prefix));
      field.disabled = task==='charging' && prefix==='start';
      const action = formField(prefix+'Operation');
      action.value = task==='transport' && field.value ? (prefix==='start'?'pickup':'dropoff') : 'none';
      togglePoint(prefix);
      action.disabled = !field.value || task!=='transport';
      for(const opt of action.options)opt.disabled = opt.value!=='none' && opt.value!==(prefix==='start'?'pickup':'dropoff');
    }
    const out = formField('endPoint');
    out.innerHTML=stationOptions(out.value,eligible('park'),live.intake.automatic_exit?'自动停靠':'请选择停靠点');
    for(const select of el('waypoints').querySelectorAll('select')){
      select.innerHTML=stationOptions(select.value,eligible('via'));
    }
    if(task!=='transport'){formField('runHeight').value='';formField('isCycle').checked=false;}
    formField('runHeight').disabled = formField('isCycle').disabled = task!=='transport';
    if(task==='charging')el('waypoints').replaceChildren();
    el('add-waypoint').disabled = task==='charging'||!stations.length||el('waypoints').children.length>=32;
  }
  for(const key of ['assigned','taskType','startStation','endStation']){
    formField(key).addEventListener('change',constrainForm);
  }

  function addWaypoint(station = '') {
    const list = el('waypoints');
    if (list.children.length >= 32) return;
    const item = document.createElement('li');
    item.innerHTML = '<div><select aria-label="必经站点">' + stationOptions(station,eligible('via')) +
      '</select><button type="button" data-cas-waypoint="up" aria-label="上移">↑</button>' +
      '<button type="button" data-cas-waypoint="down" aria-label="下移">↓</button>' +
      '<button type="button" data-cas-waypoint="remove">移除</button></div>';
    list.append(item);
    el('add-waypoint').disabled = list.children.length >= 32 || !stations.length;
  }

  function togglePoint(prefix) {
    const canChoose = Boolean(formField(prefix + 'Station').value);
    const operation = formField(prefix + 'Operation');
    operation.disabled = !canChoose;
    if (!canChoose) operation.value = 'none';
    const usesFork = operation.value !== 'none';
    formField(prefix + 'Height').disabled = !usesFork;
    root.querySelector('[data-cas-height="' + prefix + '"]').hidden = !usesFork;
  }

  async function edit(row) {
    const opened = ++editRequest;
    draftKey = live.intake ? crypto.randomUUID() : null;
    el('save-run').hidden = !live.intake?.save_execute || mode!=='path' || !live.motion;
    el('save-run').disabled = true;
    el('robot-row').hidden = !live.intake;
    editing = row || null;
    form.reset();
    notice('', false, 'form-status');
    el('modal-title').textContent = editing ? (mode === 'chain' ? '编辑任务链' : '编辑任务')
      : (mode === 'chain' ? '新建任务链' : '新建任务');
    el('path-form').hidden = mode !== 'path';
    el('chain-form').hidden = mode !== 'chain';
    for (const name of ['path', 'chain']) {
      for (const control of el(name + '-form').querySelectorAll('input,select,textarea,button')) {
        control.disabled = mode !== name;
      }
    }
    el('save').disabled = true;
    el('save').textContent = editing ? '保存修改' : mode === 'chain' ? '创建' : '创建任务';
    const pathForm = el('path-form');
    pathForm.inert = mode === 'path';
    pathForm.setAttribute('aria-busy', String(mode === 'path'));
    el('form-dialog').dataset.kind = mode;
    el('form-dialog').showModal();

    if (mode === 'chain') {
      formField('chainName').value = row?.taskName || '';
      formField('chainDesc').value = row?.desc || '';
      formField('chainJson').value = row ? JSON.stringify(row.steps, null, 2) : '';
      el('save').disabled = false;
      return;
    }

    notice('正在读取地图和站点…', false, 'form-status');
    let setting;
    try {
      setting = await get('/api/state');
    } catch {
      if (el('form-dialog').open && opened === editRequest) {
        notice('无法读取地图和站点，稍后可重新打开表单。', true, 'form-status');
      }
    }
    if (!el('form-dialog').open || opened !== editRequest) return;
    const mapId = row?.map_id ?? (sim ? live.map_id : live.active_map_id) ?? setting?.preview_map_id ?? null;
    const chosen = typeof mapId === 'number' && (setting?.maps || []).find(item => item.id === mapId);
    mapSelection = chosen?.id ?? null;
    let availableStations = [];
    let selectionError = false;
    if (chosen) {
      try {
        const data = await get('/api/maps/' + chosen.id);
        availableStations = Object.keys(data.stations || {}).sort((a, b) => a.localeCompare(b, 'zh-CN', {numeric: true}));
      } catch {
        selectionError = true;
      }
      if (!el('form-dialog').open || opened !== editRequest) return;
      notice(selectionError ? '关联地图暂不可读，请稍后再编辑。' : '', selectionError, 'form-status');
    } else if (!row?.map_id) {
      notice('当前地图库没有可选站点，仍可保存任务表单。', false, 'form-status');
    } else {
      notice('原任务地图已归档，请在任务详情核对。', true, 'form-status');
      selectionError = true;
    }
    if (!el('form-dialog').open || opened !== editRequest) return;
    stations = availableStations;
    formField('pathName').value = row?.taskName || '';
    formField('pathDesc').value = row?.desc || '';
    formField('taskType').value = row?.taskType || 'transport';
    const assigned = formField('assigned');
    assigned.replaceChildren(new Option('自动选车',''));
    if(live.intake){
      for(const id of Object.keys(live.vehicles)){
        const group=live.workshop?.cars[id];
        const label=({B:'蓝',Y:'黄',G:'绿'})[group] || '';
        const op=new Option(label?label+' · '+id:id,id);
        op.disabled=!live.roster.entries[id]?.enabled;
        assigned.add(op);
      }
      assigned.value=row?.robot || '';
    }
    formField('pry').value = row?.pry || 'medium';
    formField('isCycle').checked = Boolean(row?.isCycle);
    formField('runHeight').value = row?.runHeight ?? '';
    for (const prefix of ['start', 'end']) {
      const point = row?.[prefix + 'Pos'];
      formField(prefix + 'Station').innerHTML = stationOptions(point?.station);
      formField(prefix + 'Operation').value = point?.operation || 'none';
      formField(prefix + 'Height').value = point?.forkHeight ?? '';
      togglePoint(prefix);
    }
    formField('endPoint').innerHTML = stationOptions(row?.endPoint);
    el('waypoints').replaceChildren();
    for (const waypoint of row?.waypoint || []) addWaypoint(waypoint);
    el('add-waypoint').disabled = !stations.length || el('waypoints').children.length >= 32;
    constrainForm();
    pathForm.inert = false;
    pathForm.setAttribute('aria-busy', 'false');
    el('save').disabled = selectionError;
    el('save-run').disabled = selectionError || !mapSelection || mapSelection!==live.active_map_id || !!liveError;
    if(live.intake)el('save').textContent='保存草稿';
  }

  function numericField(name) {
    const field = formField(name);
    return field.value === '' ? null : field.valueAsNumber;
  }

  function point(prefix) {
    const station = formField(prefix + 'Station').value;
    if (!station) return null;
    const operation = formField(prefix + 'Operation').value;
    return {station, operation, forkHeight: operation === 'none' ? null : numericField(prefix + 'Height')};
  }

  function formBody() {
    if (mode === 'chain') {
      let steps;
      try {
        steps = JSON.parse(formField('chainJson').value);
      } catch {
        throw new Error('任务链须为有效 JSON');
      }
      return {taskName: formField('chainName').value.trim(), desc: formField('chainDesc').value, steps};
    }
    return {
      ...(live.intake && formField('assigned').value ? {robot:formField('assigned').value} : {}),
      taskName: formField('pathName').value.trim(), taskType: formField('taskType').value,
      startPos: point('start'), endPos: point('end'), map_id: mapSelection,
      waypoint: Array.from(el('waypoints').querySelectorAll('select'), item => item.value).filter(Boolean),
      endPoint: formField('endPoint').value || null, runHeight: numericField('runHeight'),
      isCycle: formField('isCycle').checked, pry: formField('pry').value, desc: formField('pathDesc').value,
    };
  }

  async function sendSimulation(command) {
    const session = live.session, connection = live.connection;
    if (!live.can_command || typeof session !== 'string' || !session || connection == null) {
      throw new Error('仿真连接和会话未就绪');
    }
    return get('/api/fleet/commands', {session, connection, request: command});
  }

  async function confirmTask(row, operation) {
    const dialog = el('confirm-dialog');
    dialog.returnValue = '';
    el('confirm-title').textContent = operation === 'delete' ? '删除任务' : '取消任务';
    el('confirm-message').textContent = (operation === 'delete' ? '删除' : '取消') + '任务「' + row.taskName + '」？';
    el('confirm-button').classList.toggle('cas-task-danger', operation === 'delete');
    return new Promise(resolve => {
      dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), {once: true});
      dialog.showModal();
    });
  }

  async function run(row, operation) {
    const blocked = unavailable(row, operation);
    if (blocked) {
      notice(blocked, true);
      return;
    }
    if (operation === 'view') {
      view(row);
      return;
    }
    if (operation === 'edit') {
      if (row.bucket === 'native' || row.bucket === 'linked') {
        location.assign('/tasks/edit?job=' + encodeURIComponent(row.id));
      } else {
        await edit(row);
      }
      return;
    }
    if (['delete', 'cancel'].includes(operation)) {
      if (!(await confirmTask(row, operation))) return;
      if (!sim && liveError) return notice(stateUnavailable, true);
      if (!sim && operation === 'delete' && recordErrors[row.bucket]) return notice(draftUnavailable, true);
    }
    if (live.profile==='rk' && operation!=='delete'){
      if(operation==='execute'&&!window.confirm('确认在地图 #'+live.active_map_id+' 执行 '+row.taskName+'？'))return;
      busy=true;
      draw();
      try{
        if(operation==='execute'){
          const repeats=row.isCycle?Number(window.prompt(cyclePrompt(),'2')):1;
          if(row.isCycle&&(!Number.isInteger(repeats)||repeats<2||repeats>100))throw Error('未指定有效循环次数，未提交');
          submitted([row.id]);
          await get('/api/field/execute-record',{kind:mode,id:row.id,revision:row.revision,map_id:live.active_map_id,repeats});
        }
        else if(operation==='receipt'){
          const note=window.prompt((live.simulated?'模拟工序。':'现场工序。')+'请核实 '+row.vehicle+' 在站点 '+
            row.spec.target+' 作业完成且人员和设备已清场。填写结果并确认后，车辆将申请驶离。');
          if(!note?.trim())throw Error('未提交回执，保留工位');
          await get('/api/field/fleet/tasks',{id:row.id,operation,grant:row.grant,note,
            robot:row.vehicle,map_id:row.map_id,revision:row.revision??0,confirm:true});
        }else await get('/api/field/fleet/tasks',{id:row.id,operation,robot:row.vehicle,grant:row.grant,
          revision:row.revision,map_id:row.map_id,...(operation==='cancel'?{confirm:true}:{})});
        notice('请求已登记，执行结果以控制器反馈为准。');
      }catch(error){notice(error.message,true);}
      finally{busy=false;await refresh(true);}
      return;
    }
    if (operation === 'execute' && row.taskType === 'charging') {
      openCharge(row);
      return;
    }
    busy = true;
    draw();
    try {
      if (operation === 'delete') {
        await get(api + mode + '/' + row.id + '/delete', {revision: row.revision});
        records[mode] = records[mode].filter(item => item.id !== row.id);
        notice('任务已删除');
      } else if (operation === 'execute') {
        const command = {
          id: row.id, type: 'transport', pickup: row.startPos.station, dropoff: row.endPos.station,
          priority: {low: -100, medium: 0, high: 100}[row.pry],
        };
        if (row.waypoint.length) command.requirements = {via: row.waypoint};
        await sendSimulation(command);
        notice('仿真调度已受理，执行状态以反馈为准。');
      } else if (sim) {
        await sendSimulation({id: row.id, operation});
        notice('仿真调度已受理，执行状态以反馈为准。');
      } else {
        const result = await get('/api/field/tasks/' + encodeURIComponent(row.id) + '/cancel', {});
        notice(result.detail || '已请求车端取消，等待停车反馈。');
      }
    } catch (error) {
      notice(error.message, true);
    } finally {
      busy = false;
      await refresh();
      draw();
    }
  }

  root.addEventListener('click', event => {
    const scope=event.target.closest('[data-cas-origin]');
    if (scope) {
      origin=scope.dataset.casOrigin;
      page=1;
      filters.reset();
      filtersApplied={};
      draw();
      return;
    }
    const summary=event.target.closest('[data-cas-filter]');
    if(summary){
      const key=summary.dataset.casFilter;
      filters.elements.namedItem('state').value=key==='total'?'':key;
      filters.requestSubmit();
      return;
    }
    const close = event.target.closest('[data-cas-close]');
    if (close) close.closest('dialog').close();
    const tab = event.target.closest('[data-cas-kind]');
    if (tab) {
      mode = tab.dataset.casKind;
      const url = new URL(location.href);
      if (mode === 'chain') url.searchParams.set('tab', mode);
      else url.searchParams.delete('tab');
      history.replaceState(null, '', url);
      form.reset();
      filters.reset();
      filtersApplied = {};
      page = 1;
      notice('');
      draw();
    }
    const action = event.target.closest('[data-cas-action]');
    if (action) {
      const row = rows().find(item => item.token === action.dataset.taskToken);
      if (row) void run(row, action.dataset.casAction);
    }
    const waypoint = event.target.closest('[data-cas-waypoint]');
    if (waypoint) {
      const item = waypoint.closest('li');
      const neighbor = waypoint.dataset.casWaypoint === 'up' ? item.previousElementSibling : item.nextElementSibling;
      if (waypoint.dataset.casWaypoint === 'remove') item.remove();
      else if (neighbor && waypoint.dataset.casWaypoint === 'up') neighbor.before(item);
      else if (neighbor) neighbor.after(item);
      el('add-waypoint').disabled = !stations.length || el('waypoints').children.length >= 32;
    }
  });
  el('new').addEventListener('click', () => void edit());
  el('refresh').addEventListener('click', () => {
    notice('');
    void refresh(true);
  });
  el('previous').addEventListener('click', () => { page = Math.max(1, page - 1); draw(); });
  el('next').addEventListener('click', () => { page++; draw(); });
  el('size').addEventListener('change', () => { page = 1; draw(); });
  el('jump').addEventListener('change', event => {
    const input = event.currentTarget;
    if (Number.isInteger(input.valueAsNumber)) page = Math.min(Number(input.max), Math.max(1, input.valueAsNumber));
    input.value = page;
    draw();
  });
  el('add-waypoint').addEventListener('click', () => addWaypoint());
  for (const prefix of ['start', 'end']) {
    for (const suffix of ['Station', 'Operation']) {
      formField(prefix + suffix).addEventListener('change', () => {
        if(!live.intake)togglePoint(prefix);
      });
    }
  }
  filters.addEventListener('submit', event => {
    event.preventDefault();
    const selected = Object.fromEntries(new FormData(filters));
    if (mode === 'path' && selected.from && selected.to && selected.from > selected.to) {
      notice('结束日期应在开始日期之后', true);
      return;
    }
    filtersApplied = selected;
    page = 1;
    notice('');
    draw();
  });
  filters.addEventListener('reset', () => {
    filtersApplied = {};
    page = 1;
    notice('');
    draw();
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (el('save').disabled) return;
    if (editing && !sim && liveError) return notice(stateUnavailable, true, 'form-status');
    if (editing && !sim && recordErrors[mode]) return notice(draftUnavailable, true, 'form-status');
    const execute = event.submitter===el('save-run');
    if(execute && (el('save-run').disabled || liveError || mapSelection!==live.active_map_id)) {
      return notice('实时状态或图版有变，请重新核对。',true,'form-status');
    }
    el('save').disabled = el('save-run').disabled = true;
    try {
      const data = formBody();
      let repeats=1;
      if(execute){
        if(data.isCycle)repeats=Number(window.prompt(cyclePrompt(),'2'));
        if(data.isCycle&&(!Number.isInteger(repeats)||repeats<2||repeats>100))throw Error('请指定有效循环次数');
        if(!confirm('确认在地图 #'+mapSelection+' 保存并执行 '+data.taskName+'？'))return;
        submitted([editing?.id||draftKey]);
      }
      const editor = editing, kind = mode;
      if (editor) data.revision = editor.revision;
      else if(draftKey && kind==='path') data.client_id=draftKey;
      const result = await get(api + kind + (editor ? '/' + editor.id : ''), data);
      records[kind] = [result, ...records[kind].filter(item => item.id !== result.id)];
      el('form-dialog').close();
      page = 1;
      notice(editor ? '修改已保存' : '任务已创建');
      if(execute){
        try{
          await get('/api/field/execute-record',{kind,id:result.id,revision:result.revision,map_id:mapSelection,repeats});
          notice('已登记 '+result.taskName+'，请在列表核实车辆回证。');
        } catch(error){
          notice('已保存，请按原编号核实执行结果。'+error.message,true);
        }
      }
      draw();
      await refresh(true);
    } catch (error) {
      notice(error.message, true, 'form-status');
    } finally {
      el('save').disabled = false;
      el('save-run').disabled = !mapSelection || !!liveError || mapSelection!==live.active_map_id;
    }
  });

  function renderPreview(rows){
    const body=rows.map(r=>{
      const o=r.order||{};
      return '<tr data-status="'+escape(r.status)+'">'+[r.line,r.id,o.robot||r.fields?.[2]||'自动',o.pickup||r.fields?.[3]||'—',o.target||r.fields?.[4]||'—',r.message]
        .map(v=>'<td>'+escape(v)+'</td>').join('')+'</tr>';
    });
    el('preview').innerHTML='<table><thead><tr><th>行</th><th>单号</th><th>车辆</th><th>取货</th><th>目标</th><th>核验结果</th></tr></thead><tbody>'+body.join('')+'</tbody></table>';
  }
  el('import').onclick=()=>{
    batchVersion++;batch=null;
    el('file').value='';el('file').disabled=false;
    el('submit-batch').disabled=true;el('preview').replaceChildren();
    notice('选择文件后先核验，预览不派单。',false,'preview-status');
    el('batch-dialog').showModal();
  };
  el('template').onclick=()=>{
    const csv='\ufeff单号,任务类型,车辆,取货点,目标点,停靠点,优先级,待命秒数\r\n'+
      (live.workshop?'demo01,搬运,,BP01,BP02,,中,\r\ndemo02,到站,,,YW04,,高,\r\ndemo03,待命,,,GW04,,低,10\r\n':
      'demo01,搬运,,P,X,B1,中,\r\n');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'}));
    link.download='AMR任务模板.csv';link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  };
  el('file').onchange=async()=>{
    const file=el('file').files[0], version=++batchVersion;
    batch=null;el('submit-batch').disabled=true;el('preview').replaceChildren();
    if(!file)return;
    try{
      if(file.size>262144)throw Error('文件超出 256 KiB');
      const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
      const data=await get('/api/field/preview-csv',{map_id:live.active_map_id,text});
      if(version!==batchVersion)return;
      const rows=data.rows, orders=rows.filter(x=>x.status==='ready').map(x=>x.order);
      const bad=rows.filter(x=>x.status==='invalid').length;
      batch={rows,orders,map_id:data.map_id};
      renderPreview(rows);
      notice('可提交 '+orders.length+' 行，错误 '+bad+' 行，已登记 '+(rows.length-orders.length-bad)+' 行。',!!bad,'preview-status');
      el('submit-batch').textContent='提交有效行（'+orders.length+'）';
      el('submit-batch').disabled=!orders.length;
    }catch(error){
      if(version===batchVersion)notice(error.message,true,'preview-status');
    }
  };
  el('submit-batch').onclick=async()=>{
    if(!batch||busy||el('submit-batch').disabled)return;
    if(liveError||live.active_map_id!==batch.map_id)return notice('图版有变或连接异常，请重新核实。',true,'preview-status');
    const {map_id,orders,rows}=batch;
    if(!confirm('确认提交 '+orders.length+' 单？错误行和已登记行将保留在预览中。'))return;
    submitted(orders.map(o=>o.id));
    busy=true;el('submit-batch').disabled=el('file').disabled=true;
    try{
      await get('/api/field/fleet/tasks',{map_id,orders});
      for(const row of rows)if(row.status==='ready'){row.status='submitted';row.message='已登记';}
      renderPreview(rows);batch=null;
      notice('本批已登记 '+orders.length+' 行。执行及车端回证请查任务列表。',false,'preview-status');
      page=1;await refresh(true);
    } catch(error){notice('请按原单号重查后再提交。'+error.message,true,'preview-status');}
    finally{busy=false;el('file').disabled=false;el('file').value='';draw();}
  };

  let chargeTask;
  const chargeForm = el('charge-form');
  function openCharge(row) {
    chargeTask = row;
    const vehicles = Object.entries(live.state?.robots || {}).filter(([, value]) => value.dispatch_state === 'enabled');
    chargeForm.elements.namedItem('robot').innerHTML = '<option value="">选择车辆</option>' + vehicles.map(([id]) =>
      '<option value="' + escape(id) + '">' + escape(id) + '</option>').join('');
    notice('', false, 'charge-status');
    el('charge-dialog').showModal();
  }
  chargeForm.addEventListener('submit', async event => {
    event.preventDefault();
    const row = chargeTask;
    const reason = unavailable(row, 'execute');
    if (reason) {
      notice(reason, true, 'charge-status');
      return;
    }
    const robot = chargeForm.elements.namedItem('robot').value;
    busy = true;
    const submit = chargeForm.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      const command = {operation: 'request_charge', id: row.id, robot};
      if (row.endPos) command.goal = row.endPos.station;
      await sendSimulation(command);
      el('charge-dialog').close();
      notice('仿真充电任务已受理');
      await refresh();
    } catch (error) {
      notice(error.message, true, 'charge-status');
    } finally {
      busy = false;
      submit.disabled = false;
      draw();
    }
  });
  document.getElementById('page-heading-actions')?.append(el('heading-actions'));
  // Leave server-rendered links usable even if this script fails to load.
  for (const section of root.querySelectorAll('[data-cas-init]')) section.inert = false;
  el('new').disabled = el('refresh').disabled = false;
  const loading = el('table').querySelector('.cas-task-empty');
  if (loading) loading.textContent = '正在读取任务。';
  window.setInterval(() => {
    if (!busy && !document.hidden && !el('confirm-dialog').open) void refresh();
  }, 1800);
  void refresh(true);
})();
