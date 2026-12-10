(() => {
  const form = $('field-task-form');
  if (!form) return;

  const endpoint = '/api/field/task-records';
  const types = {transport: '物料搬运', maintenance: '设备维护', inspection: '安全检查', charging: '充电任务'};
  const priorities = {high: '高', medium: '中', low: '低'};
  const pageSize = 15;
  const maxWaypoints = 32;
  const name = $('field-task-name');
  const type = $('field-task-type');
  const map = $('field-draft-map');
  const control = key => form.elements.namedItem(key);
  const filters = $('field-draft-filters');
  const list = $('field-draft-list');
  const waypoints = $('field-draft-waypoints');
  const save = $('field-business-save');
  const archive = $('field-draft-archive');
  const station = key => $('field-draft-' + key + '-station');
  const operation = key => $('field-draft-' + key + '-operation');
  const height = key => $('field-draft-' + key + '-height');
  const endPoint = $('field-draft-end-point');
  const isBusiness = () => Object.hasOwn(types, type.value);
  let record = null;
  let busy = false;
  let page = 1;
  let listToken = 0;
  let selectsToken = 0;
  let maps = [];
  let mapLookup = null;
  let stationNames = [];
  let stationsLoading = false;
  let stationsError = '';
  let showingBusiness = false;
  let standbyName = '';
  let draftName = '';
  let baseline = '';

  function syncEditor() {
    const readonly = record?.state === 'archived';
    const business = isBusiness();
    form.dataset.businessBusy = String(busy);
    form.dataset.businessReadOnly = String(readonly);
    form.dispatchEvent(new Event('field-draft-state'));
    $('field-create-title').textContent = business
      ? readonly ? '查看已归档草稿' : record ? '编辑业务草稿' : '新建业务草稿'
      : '新建任务';
    $('field-draft-actions').hidden = !business;
    save.hidden = readonly;
    save.disabled = busy || stationsLoading || Boolean(stationsError);
    save.textContent = record ? '更新草稿' : '保存草稿';
    archive.hidden = !record || readonly;
    archive.disabled = busy;
    $('field-draft-clear').disabled = busy;
    const meta = $('field-draft-meta');
    meta.hidden = !record;
    meta.textContent = record ? (readonly ? '已归档' : '草稿') + ' · 最近保存 ' + formatTime(record.updated_at) : '';
  }

  function switchTab(forDrafts) {
    const draftPanel = $('field-draft-records');
    const wasVisible = !draftPanel.hidden;
    draftPanel.hidden = !forDrafts;
    $('field-live-records').hidden = forDrafts;
    $('field-draft-tab').setAttribute('aria-pressed', String(forDrafts));
    $('field-live-tab').setAttribute('aria-pressed', String(!forDrafts));
    if (forDrafts && !wasVisible) {
      loadMaps();
      refreshList(page);
    }
  }

  function refreshMapOptions(selected = map.value) {
    map.replaceChildren(new Option('稍后选择', ''));
    for (const item of maps) map.add(new Option(item.name + ' · #' + item.id, String(item.id)));
    if (selected && !maps.some(item => String(item.id) === String(selected))) {
      map.add(new Option('地图 #' + selected + '（地图库未列出）', String(selected)));
    }
    map.value = String(selected || '');
  }

  function loadMaps() {
    if (mapLookup) return mapLookup;
    mapLookup = request('/api/state').then(snapshot => {
      maps = snapshot.maps ?? [];
      refreshMapOptions();
      map.disabled = false;
    }).catch(error => {
      notify('地图库读取失败。仍可保存未关联地图的草稿。' + error.message, true);
    }).finally(() => { mapLookup = null; });
    return mapLookup;
  }

  function mapName(id) {
    return id == null ? '—' : maps.find(item => item.id === id)?.name ?? '#' + id;
  }

  function inputNumber(element) {
    return element.value === '' ? null : Number(element.value);
  }

  function point(key) {
    return station(key).value ? {
      station: station(key).value,
      operation: operation(key).value,
      forkHeight: operation(key).value === 'none' ? null : inputNumber(height(key)),
    } : null;
  }

  function draft() {
    return {
      taskName: name.value.trim(),
      taskType: type.value,
      pry: control('pry').value,
      desc: control('desc').value.trim(),
      startPos: point('start'),
      endPos: point('end'),
      waypoint: [...waypoints.querySelectorAll('[data-field-waypoint]')].map(item => item.value).filter(Boolean),
      endPoint: endPoint.value || null,
      isCycle: control('isCycle').checked,
      runHeight: inputNumber(control('runHeight')),
      map_id: map.value ? Number(map.value) : null,
    };
  }

  function confirmChange() {
    return !isBusiness() || record?.state === 'archived' || JSON.stringify(draft()) === baseline ||
      window.confirm('当前草稿有未保存内容。要切换吗？');
  }

  function setStationOptions(element, selected = '', placeholder = '暂不指定') {
    element.replaceChildren(new Option(placeholder, ''));
    for (const item of stationNames) element.add(new Option(item, item));
    if (selected && !stationNames.includes(selected)) element.add(new Option(selected + '（站点不可用）', selected));
    element.value = selected;
    element.disabled = !stationNames.length;
  }

  function syncEndpoint(key) {
    const hasStation = Boolean(station(key).value);
    const selectedOperation = operation(key);
    selectedOperation.disabled = !hasStation || !stationNames.length;
    const hasOperation = hasStation && selectedOperation.value !== 'none';
    $('field-draft-' + key + '-height-label').hidden = !hasOperation;
    height(key).disabled = !hasOperation || !stationNames.length;
  }

  function setEndpoint(key, value) {
    setStationOptions(station(key), value?.station ?? '');
    operation(key).value = value?.operation ?? 'none';
    height(key).value = value?.forkHeight ?? '';
    syncEndpoint(key);
  }

  function updateWaypointLabels() {
    const rows = [...waypoints.children];
    for (const [index, row] of rows.entries()) {
      row.querySelector('select').setAttribute('aria-label', '必经点 ' + (index + 1));
      row.querySelector('[data-waypoint-up]').disabled = index === 0;
      row.querySelector('[data-waypoint-down]').disabled = index === rows.length - 1;
    }
    $('field-draft-add-waypoint').disabled = !stationNames.length || rows.length >= maxWaypoints;
  }

  function addWaypoint(value = '') {
    const row = document.createElement('li');
    row.innerHTML = '<select data-field-waypoint></select><div class="actions">' +
      '<button type="button" data-waypoint-up>上移</button><button type="button" data-waypoint-down>下移</button>' +
      '<button type="button" data-waypoint-remove>移除</button></div>';
    const select = row.querySelector('select');
    setStationOptions(select, value, '选择必经点');
    waypoints.append(row);
    updateWaypointLabels();
    return select;
  }

  async function loadStations(selected, values = {}) {
    const token = ++selectsToken;
    stationNames = [];
    stationsError = '';
    stationsLoading = Boolean(selected);
    for (const key of ['start', 'end']) {
      station(key).disabled = true;
      syncEndpoint(key);
    }
    endPoint.disabled = true;
    $('field-draft-add-waypoint').disabled = true;
    for (const input of waypoints.querySelectorAll('select, button')) input.disabled = true;
    syncEditor();
    const message = $('field-draft-map-message');
    message.textContent = selected ? '正在读取地图站点…' : '选择地图后填写站点。';
    try {
      const geometry = selected ? await request('/api/maps/' + encodeURIComponent(selected)) : null;
      if (token !== selectsToken) return false;
      stationNames = Object.keys(geometry?.stations ?? {}).sort((a, b) => a.localeCompare(b, 'zh-CN', {numeric: true}));
      if (selected) message.textContent = stationNames.length ? '可选站点来自当前关联的地图版本。' : '这张地图没有可选站点。';
    } catch {
      if (token !== selectsToken) return false;
      stationsError = '无法读取关联地图，请重新选择可用地图或清空关联。';
      message.textContent = stationsError;
    }
    if (token !== selectsToken) return false;
    stationsLoading = false;
    setEndpoint('start', values.startPos);
    setEndpoint('end', values.endPos);
    setStationOptions(endPoint, values.endPoint ?? '');
    waypoints.replaceChildren();
    for (const item of values.waypoint ?? []) addWaypoint(item);
    updateWaypointLabels();
    syncEditor();
    return true;
  }

  async function showRecord(value) {
    record = value;
    if (!showingBusiness) standbyName = name.value;
    type.value = value?.taskType ?? 'transport';
    name.value = value?.taskName ?? '';
    showingBusiness = true;
    control('pry').value = value?.pry ?? 'medium';
    control('desc').value = value?.desc ?? '';
    control('isCycle').checked = Boolean(value?.isCycle);
    control('runHeight').value = value?.runHeight ?? '';
    refreshMapOptions(value?.map_id ?? '');
    switchTab(true);
    await loadMaps();
    if (await loadStations(value?.map_id, value ?? {})) baseline = JSON.stringify(draft());
  }

  function rowsFor(items) {
    return items.map(item => '<tr><td><button type="button" class="linklike" data-field-draft-open="' +
      escape(item.id) + '">' + escape(item.taskName) + '</button><br><small>' + escape(types[item.taskType] ?? item.taskType) +
      '</small></td><td>' + (item.state === 'archived' ? '已归档' : '草稿') + '</td><td>' + escape(priorities[item.pry]) +
      '</td><td>' + escape(mapName(item.map_id)) + '</td><td>' + escape(formatTime(item.updated_at)) + '</td></tr>');
  }

  async function refreshList(wantedPage = 1) {
    const data = new FormData(filters);
    if (data.get('from') && data.get('to') && data.get('from') > data.get('to')) {
      notify('截止日期必须晚于或等于起始日期。', true);
      return;
    }
    const token = ++listToken;
    const params = new URLSearchParams({page: wantedPage, size: pageSize});
    for (const [key, value] of data) {
      if (value.trim()) params.set(key, value.trim());
    }
    list.setAttribute('aria-busy', 'true');
    $('field-draft-previous').disabled = $('field-draft-next').disabled = true;
    try {
      const [result] = await Promise.all([request(endpoint + '?' + params.toString()), loadMaps()]);
      if (token !== listToken) return;
      const last = Math.max(1, Math.ceil(result.total / result.size));
      if (result.page > last) return refreshList(last);
      page = result.page;
      setMarkup(list, table(['名称 / 类型', '状态', '优先级', '地图', '更新时间'],
        rowsFor(result.items), '没有符合条件的业务草稿。'));
      $('field-draft-count').textContent = '共 ' + result.total + ' 条 · 第 ' + page + ' / ' + last + ' 页';
      $('field-draft-previous').disabled = page <= 1;
      $('field-draft-next').disabled = page >= last;
    } catch (error) {
      if (token !== listToken) return;
      setMarkup(list, '<p class="panel-body">' + escape(error.message) + '</p>');
      $('field-draft-count').textContent = '';
    } finally {
      if (token === listToken) list.setAttribute('aria-busy', 'false');
    }
  }

  async function withEditor(work) {
    if (busy) return;
    busy = true;
    syncEditor();
    try {
      await work();
    } catch (error) {
      notify(error.message, true);
    } finally {
      busy = false;
      syncEditor();
    }
  }

  function newDraft() {
    if (busy || !confirmChange()) return;
    return withEditor(async () => {
      await showRecord(null);
      requestAnimationFrame(() => name.focus());
    });
  }

  type.addEventListener('change', () => {
    const business = isBusiness();
    if (business !== showingBusiness) {
      if (business) {
        standbyName = name.value;
        name.value = draftName;
      } else {
        draftName = name.value;
        name.value = standbyName;
      }
      showingBusiness = business;
    }
    if (business) {
      if (record?.state === 'archived') type.value = record.taskType;
      switchTab(true);
      if (!baseline) {
        baseline = JSON.stringify(draft());
        loadMaps();
      }
    } else {
      switchTab(false);
    }
    syncEditor();
  });
  $('field-live-tab').addEventListener('click', () => switchTab(false));
  $('field-draft-tab').addEventListener('click', () => switchTab(true));
  $('field-draft-new').addEventListener('click', newDraft);
  $('field-draft-clear').addEventListener('click', newDraft);
  $('field-draft-previous').addEventListener('click', () => refreshList(page - 1));
  $('field-draft-next').addEventListener('click', () => refreshList(page + 1));
  filters.addEventListener('submit', event => { event.preventDefault(); refreshList(); });
  filters.addEventListener('reset', () => setTimeout(() => refreshList(), 0));
  list.addEventListener('click', event => {
    const id = event.target.closest('[data-field-draft-open]')?.dataset.fieldDraftOpen;
    if (!id || busy || !confirmChange()) return;
    withEditor(async () => {
      await showRecord(await request(endpoint + '/' + encodeURIComponent(id)));
      $('field-task-create').focus();
    });
  });
  map.addEventListener('change', () => loadStations(map.value));
  for (const key of ['start', 'end']) {
    station(key).addEventListener('change', () => {
      operation(key).value = 'none';
      height(key).value = '';
      syncEndpoint(key);
    });
    operation(key).addEventListener('change', () => syncEndpoint(key));
  }
  $('field-draft-add-waypoint').addEventListener('click', () => addWaypoint().focus());
  waypoints.addEventListener('click', event => {
    const row = event.target.closest('li');
    if (!row) return;
    if (event.target.matches('[data-waypoint-up]') && row.previousElementSibling) waypoints.insertBefore(row, row.previousElementSibling);
    if (event.target.matches('[data-waypoint-down]') && row.nextElementSibling) waypoints.insertBefore(row.nextElementSibling, row);
    if (event.target.matches('[data-waypoint-remove]')) row.remove();
    updateWaypointLabels();
    if (row.isConnected) row.querySelector('select').focus();
  });
  form.addEventListener('submit', event => {
    if (!isBusiness()) return;
    event.preventDefault();
    if (save.disabled || save.hidden || busy) return;
    withEditor(async () => {
      const body = draft();
      const path = record ? endpoint + '/' + encodeURIComponent(record.id) : endpoint;
      if (record) body.revision = record.revision;
      record = await request(path, body);
      baseline = JSON.stringify(draft());
      notify('业务草稿已保存。');
      await refreshList(1);
    });
  });
  archive.addEventListener('click', () => {
    if (busy || record?.state !== 'draft' || !confirmChange()) return;
    if (!window.confirm('归档「' + record.taskName + '」？归档后仍可查看。')) return;
    withEditor(async () => {
      const path = endpoint + '/' + encodeURIComponent(record.id);
      await request(path + '/archive', {revision: record.revision});
      await showRecord(await request(path));
      notify('业务草稿已归档。');
      await refreshList(page);
    });
  });
})();
