(() => {
  const api = '/api/field/fleet';
  const form = $('pair-form');
  const label = {queued: '排队中', accepting: '核对中', accepted: '已受理', executing: '执行中',
    paused: '已暂停', unknown: '待核对', cancelling: '取消中', cancelled: '已取消',
    failed: '失败', rejected: '拒绝', succeeded: '已完成'};
  const end = new Set(['cancelled', 'failed', 'succeeded', 'rejected']);
  let state, busy = false, revision = 0;
  const nextId = () => 'TCP-' + crypto.randomUUID().slice(0, 12);
  form.elements.id.value = nextId();
  function buttons(row) {
    if (end.has(row.state) || !state.writable) return '';
    const action = (code, text) => '<button type="button" data-op="' + code + '" data-job="' +
      escape(row.id) + '"' + (busy ? ' disabled' : '') + '>' + text + '</button>';
    const change = row.state === 'queued' ? (row.priority === 100 ? action('normal', '普通') : action('urgent', '加急')) :
      row.state === 'paused' ? action('resume', '继续') : row.state === 'executing' ? action('pause', '暂停') : '';
    return change + (row.cancel_requested || row.state === 'unknown' ? '' : action('cancel', '取消'));
  }
  function render() {
    const cars = Object.values(state.vehicles);
    const owner = state.tasks.find(row => row.grant && !end.has(row.state));
    const canSend = state.writable && !busy && state.active_map_id && !state.hold;
    $('pair-submit').disabled = !canSend;
    $('pair-demo').disabled = !canSend || state.tasks.some(row => !end.has(row.state)) ||
      cars.some(car => !car.station) || !['AB','BA','CD','DC'].includes(cars.map(c => c.station).join(''));
    $('pair-map').textContent = state.active_map_name || '未确认';
    $('pair-owner').textContent = owner?.vehicle_id || (state.hold ? '冻结' : '空闲');
    $('pair-state').textContent = state.hold || (state.cycles.length ? '检测到互等，需撤回或改派' :
      !state.writable ? '只读' : owner ? '持有至终点清场' : '等待派单');
    $('bridge').setAttribute('stroke', state.hold ? '#a54837' : owner ? '#df9431' : '#238877');
    setMarkup($('pair-icons'), cars.map((car, i) => {
      if (!car.online || !car.pose || !Number.isFinite(car.pose[0]) || !Number.isFinite(car.pose[1])) return '';
      const [x, y] = car.pose;
      const px = x < 12 ? 74 + (x-3)*18 : x > 24 ? 404 + (x-24)*18 : 236 + (x-12)*14;
      return '<g transform="translate(' + px + ' ' + (101-(y-11)*71/8) + ')"><circle r="16" fill="' +
        (i ? '#9c5812' : '#1268a5') + '"/><text y="5" text-anchor="middle" fill="white">' + (i ? 'B' : 'A') + '</text></g>';
    }).join(''));
    setMarkup($('pair-cars'), table(['车辆', '位置', '控制权', '车况'], cars.map(car =>
      '<tr><td>' + escape(car.id) + '</td><td>' + escape(car.station || car.pose?.slice(0,2).map(x => x.toFixed(1)).join(', ')) +
      '</td><td>' + (car.control_owned ? '已持有' : '未确认') + '</td><td>' +
      escape(car.fault || (car.stopped ? '停稳' : '运动中')) + '</td></tr>')));
    setMarkup($('pair-orders'), table(['任务', '车辆与路线', '状态与原因', '操作'], state.tasks.map(row =>
      '<tr><td>' + escape(row.id) + '<br><small>' + (row.priority > 0 ? '紧急' : row.priority < 0 ? '低' : '普通') +
      '</small></td><td>' + escape(row.vehicle_id || row.robot || '自动分配') + '<br>' +
      escape(row.grant?.nodes.join(' → ') || '去 ' + row.target) + '</td><td>' + escape(label[row.state]) +
      '<br><small>' + escape(row.detail) + '</small></td><td>' + buttons(row) + '</td></tr>'), '暂无订单'));
  }
  async function submit(body) {
    if (busy || !state) return;
    busy = true;
    revision++;
    render();
    try {
      state = await request(api + '/tasks', {...body, map_id: state.active_map_id});
      $('pair-result').textContent = '已登记，执行结果见任务列表。';
      if (body.orders) form.elements.id.value = nextId();
    } catch (error) {
      $('pair-result').textContent = error.message;
    } finally {
      busy = false;
      render();
    }
  }
  form.onsubmit = event => {
    event.preventDefault();
    const item = Object.fromEntries(new FormData(form));
    submit({orders: [{...item, robot: item.robot || null, priority: Number(item.priority)}]});
  };
  $('pair-demo').onclick = () => {
    const destinations = {A:'C', B:'D', C:'A', D:'B'};
    const id = form.elements.id.value;
    submit({orders: Object.values(state.vehicles).map((car, i) =>
      ({id: id + '-' + (i+1), target: destinations[car.station], robot: car.id, priority: i ? 0 : 100}))});
  };
  $('pair-orders').onclick = event => {
    const button = event.target.closest('[data-op]');
    if (!button) return;
    const {job:id, op} = button.dataset;
    if (op === 'cancel' && !window.confirm('取消 ' + id + '？路中停下会冻结后续授权。')) return;
    if (['urgent', 'normal'].includes(op)) submit({id, operation:'priority', priority: op === 'urgent' ? 100 : 0});
    else submit({id, operation: op});
  };
  async function refresh() {
    const ticket = revision;
    try {
      if (!busy) {
        const result = await request(api);
        if (revision === ticket) {
          state = result;
          render();
        }
      }
    } catch (error) {
      if (revision === ticket) {
        state = null;
        $('pair-submit').disabled = $('pair-demo').disabled = true;
        $('pair-state').textContent = '状态不可用';
        $('pair-result').textContent = error.message;
      }
    }
    setTimeout(refresh, 400);
  }
  refresh();
})();
