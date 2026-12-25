/* Shared vehicle list, editable profiles, and mode-specific live status. */
(() => {
  const view = $('vehicle-management');
  if (!view) return;
  const dialog = $('managed-vehicle-dialog');
  const form = $('managed-vehicle-form');
  const removeDialog = $('managed-remove-dialog');
  const fieldsByName = form.elements;
  let activeId = recordId || null;
  let activeRobot = isSimulation ? new URLSearchParams(location.search).get('robot') : null;
  let editId = null;
  let page = 1;
  let locateSelected = !!activeId;
  let lastRows = [];

  function runtimeRows() {
    if (!isSimulation || typeof simulation === 'undefined') return [];
    return Object.entries(simulation?.state?.robots ?? {})
      .filter(([, robot]) => robot.dispatch_state !== 'removed')
      .map(([name, robot]) => ({
        key: `s:${name}`, href: `/vehicles/sim?robot=${encodeURIComponent(name)}`,
        name, runtime: robot, online: simulation.fresh === true && robot.feedback_fresh === true,
        battery: Number.isFinite(robot.soc) ? robot.soc * 100 : null,
        debugUrl: `/vehicles/sim/debug?robot=${encodeURIComponent(name)}`,
      }));
  }

  const value = input => input === null || input === undefined || input === '' ? '未上报' : input;
  const measure = (input, unit, places = 2) => Number.isFinite(input) ? `${input.toFixed(places)} ${unit}` : '未上报';
  const position = (x, y) => Number.isFinite(x) && Number.isFinite(y) ? `X: ${x.toFixed(2)} · Y: ${y.toFixed(2)} m` : '未上报';
  function elapsed(time) {
    if (!Number.isFinite(time) || time < 0) return '未上报';
    const seconds = Math.floor(time / 1000);
    return `${Math.floor(seconds / 3600)} 时 ${Math.floor(seconds / 60) % 60} 分 ${seconds % 60} 秒`;
  }

  function stateBadge(online) {
    const style = online ? ' is-online' : '';
    const status = online ? '在线' : '离线';
    return `<span class="managed-state${style}">${status}</span>`;
  }

  function batteryIndicator(battery, unknown) {
    if (!Number.isFinite(battery)) {
      return '<span class="managed-battery is-unknown" aria-hidden="true"></span><small>' + escape(unknown) + '</small>';
    }
    const percentage = Math.min(100, Math.max(0, battery));
    return '<progress class="managed-battery" aria-label="车辆电量" value="' + percentage + '" max="100"></progress><small>' +
      battery.toFixed(0) + '%</small>';
  }

  function render() {
    if (!snapshot) return;
    if (snapshot.rk) window.rkProfiles.controls(snapshot);
    const registered = snapshot.vehicles.map(profile => ({
      key: `r:${profile.id}`, href: `/vehicles/${profile.id}`, name: profile.name, profile,
      online: profile.telemetry?.online === true || (isSimulation && profile.telemetry?.stream_active === true),
      battery: profile.telemetry?.online || (isSimulation && profile.telemetry?.stream_active)
        ? profile.telemetry?.vehicle?.battery_percent : null,
      debugUrl: !isSimulation || profile.debug_available ? `/vehicles/${profile.id}/debug` : null,
    }));
    lastRows = [...registered, ...runtimeRows()];
    const selected = lastRows.find(row => row.key === (activeRobot ? `s:${activeRobot}` : `r:${activeId}`)) ?? lastRows[0];
    const size = Number($('managed-page-size').value);
    const pages = Math.max(1, Math.ceil(lastRows.length / size));
    if (snapshot.rk && locateSelected && selected) {
      page = 1 + Math.floor(lastRows.indexOf(selected)/size);
      locateSelected = false;
    }
    page = Math.min(page, pages);
    $('managed-vehicle-count').textContent = `（共 ${lastRows.length} 辆）`;
    $('managed-pagination-count').textContent = `共 ${lastRows.length} 条`;
    $('managed-page').textContent = page;
    $('managed-page').setAttribute('aria-label', `第 ${page} / ${pages} 页`);
    const jump = $('managed-page-jump');
    jump.max = pages;
    if (document.activeElement !== jump) jump.value = page;
    $('managed-prev').disabled = page === 1;
    $('managed-next').disabled = page === pages;
    const list = lastRows.slice((page - 1) * size, page * size).map(row => {
      return `<article class="managed-vehicle-entry">
        <a href="${row.href}" data-managed-vehicle="${escape(row.key)}"${row === selected ? ' aria-current="true"' : ''}>
          <strong>${escape(row.name)}</strong><span class="managed-vehicle-signals">${stateBadge(row.online)}${batteryIndicator(row.battery, '电量未上报')}</span>
        </a>
        ${row.debugUrl ? `<a class="button managed-debug" href="${row.debugUrl}" aria-label="调试 ${escape(row.name)}">调试</a>` :
          '<button type="button" class="managed-debug" disabled title="等待车况和调试连接">调试</button>'}
      </article>`;
    }).join('');
    setMarkup($('managed-vehicle-list'), list || '<div class="managed-empty">' +
      '<img src="/cas-empty-box.svg" alt="" width="160" height="174"><p>暂无车辆数据</p></div>');
    renderDetail(selected);
  }

  function renderDetail(row) {
    const profile = row?.profile;
    const robot = row?.runtime;
    $('managed-vehicle-name').textContent = row?.name ?? '车辆详情';
    $('managed-detail-actions').hidden = !profile;
    $('managed-vehicle-empty').hidden = Boolean(row);
    $('managed-vehicle-body').hidden = !row;
    $('managed-simulation-actions').hidden = !robot || !activeRobot;
    $('managed-sample-actions').hidden = !isSimulation || profile?.vehicle_id !== 'SIM-DEMO-FORKLIFT';
    if (!row) return;
    const sample = row.online ? profile?.telemetry?.vehicle : null;
    setMarkup($('managed-basic-info'), fields([
      ['车辆名称', row.name], ['车辆类型', value(profile?.vehicle_type)], ['品牌', value(profile?.brand)],
      ['电机品牌', value(profile?.motor_brand)], ['雷达品牌', value(profile?.radar_brand)],
      ['IP 地址', value(profile?.host)], ['端口号', value(profile?.port || null)],
    ]));
    const pose = row.online ? robot?.pose : null;
    const x = sample?.x ?? pose?.x;
    const y = sample?.y ?? pose?.y;
    const statusFields = [
      ['车辆位置', position(x, y)], ['车体角度', measure(sample?.angle ?? pose?.yaw, 'rad', 4)],
      ['车辆速度', measure(sample?.vx, 'm/s')], ['角速度', measure(sample?.w, 'rad/s')],
      ['本次运行时间', elapsed(sample?.time)], ['累计运行时间', elapsed(sample?.total_time)],
      ['今日里程', measure(sample?.today_odo, 'm', 0)], ['总里程', measure(sample?.odo, 'm', 0)],
    ];
    const readings = statusFields.map(([key, reading]) => `<div><dt>${escape(key)}</dt><dd>${escape(reading)}</dd></div>`);
    setMarkup($('managed-status-info'), `<dl class="data-grid">
      <div><dt>当前状态</dt><dd>${stateBadge(row.online)}</dd></div>
      <div><dt>电量</dt><dd><span class="managed-battery-readout">${batteryIndicator(row.battery, '未上报')}</span></dd></div>
      ${readings.join('')}
    </dl>`);
    $('managed-vehicle-edit').dataset.record = profile?.id ?? '';
    $('managed-vehicle-remove').dataset.record = profile?.id ?? '';
    if (snapshot.rk) window.rkProfiles.selection(snapshot,profile);
    if (robot && activeRobot && typeof renderSimulationRecord === 'function') renderSimulationRecord();
  }

  function openProfile(profile) {
    form.reset();
    editId = profile?.id ?? null;
    dialog.classList.toggle('managed-dialog-edit', editId !== null);
    $('managed-id-field').hidden = editId == null;
    $('managed-vehicle-dialog-title').textContent = editId == null ? '新增车辆' : '更新车辆信息';
    $('managed-form-error').hidden = true;
    for (const item of fieldsByName.brand.querySelectorAll('[data-legacy-brand]')) item.remove();
    if (profile?.brand && !Array.from(fieldsByName.brand.options).some(option => option.value === profile.brand)) {
      const option = new Option(profile.brand, profile.brand);
      option.dataset.legacyBrand = 'true';
      fieldsByName.brand.add(option);
    }
    if (profile) {
      for (const field of ['name', 'vehicle_type', 'brand', 'motor_brand', 'radar_brand', 'host', 'port']) {
        fieldsByName[field].value = (field === 'port' ? profile.port || '' : profile[field]) ?? '';
      }
      fieldsByName.record_id.value = profile.id;
    }
    const legacyEndpoint = profile && (!profile.host || !profile.port);
    fieldsByName.host.required = !legacyEndpoint;
    fieldsByName.port.required = !legacyEndpoint;
    if (snapshot.rk) window.rkProfiles.prepare(snapshot,profile);
    dialog.showModal();
  }

  view.addEventListener('click', event => {
    const selected = event.target.closest('[data-managed-vehicle]');
    if (selected && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button === 0) {
      const row = lastRows.find(item => item.key === selected.dataset.managedVehicle);
      if (!row?.profile || activeRobot) return;
      event.preventDefault();
      activeId = row.profile.id;
      history.replaceState(null, '', row.href);
      render();
      view.querySelector('[aria-current="true"]')?.focus();
    }
    if (event.target.closest('[data-close-vehicle-dialog]')) dialog.close();
    if (event.target.closest('[data-close-managed-remove]')) removeDialog.close();
    if (event.target.closest('[data-close-simulation-dialog]')) $('simulation-picker-dialog').close();
    const sample = event.target.closest('[data-managed-sample]');
    const profile = snapshot?.vehicles.find(item => item.id === Number($('managed-vehicle-edit').dataset.record));
    if (sample && isSimulation && profile?.vehicle_id === 'SIM-DEMO-FORKLIFT') {
      const mode = sample.dataset.managedSample;
      const action = mode === 'disconnect' ? 'disconnect' : 'connect';
      perform(() => request(`/api/vehicles/${profile.id}/${action}`, {mode}));
    }
  });
  $('managed-prev').addEventListener('click', () => { if (page > 1) page -= 1; render(); });
  $('managed-next').addEventListener('click', () => { page += 1; render(); });
  $('managed-page-size').addEventListener('change', () => { page = 1; render(); });
  $('managed-page-jump').addEventListener('change', event => {
    const input = event.currentTarget;
    if (Number.isInteger(input.valueAsNumber)) page = Math.min(Number(input.max), Math.max(1, input.valueAsNumber));
    input.value = page;
    render();
  });
  $('managed-vehicle-refresh').addEventListener('click', () => perform(async () => {}));
  $('managed-vehicle-add').addEventListener('click', () => openProfile(null));
  $('managed-vehicle-edit').addEventListener('click', () => {
    const profile = snapshot?.vehicles.find(item => item.id === Number($('managed-vehicle-edit').dataset.record));
    if (profile) openProfile(profile);
  });
  $('managed-simulation-picker').addEventListener('click', () => $('simulation-picker-dialog').showModal());
  $('managed-vehicle-remove').addEventListener('click', () => {
    const profile = snapshot?.vehicles.find(item => item.id === Number($('managed-vehicle-remove').dataset.record));
    if (!profile) return;
    const revision = snapshot.rk_roster?.revision;
    removeDialog.returnValue = '';
    $('managed-remove-message').textContent = `确认删除车辆「${profile.name}」？`;
    removeDialog.addEventListener('close', () => {
      if (removeDialog.returnValue !== 'confirm') return;
      perform(async () => {
        if (snapshot.rk) await window.rkProfiles.remove(profile,revision);
        else await request(`/api/vehicles/${profile.id}/remove`, {});
        activeId = null;
        history.replaceState(null, '', '/vehicles');
      }, '已删除车辆');
    }, {once: true});
    removeDialog.showModal();
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const submitted = new FormData(form);
    const error = $('managed-form-error');
    const submit = form.querySelector('button[type=submit]');
    const profile = snapshot?.vehicles.find(item => item.id === editId);
    const body = {};
    for (const key of ['name', 'vehicle_type', 'brand', 'motor_brand', 'radar_brand']) body[key] = submitted.get(key);
    const host = String(submitted.get('host')).trim();
    const port = submitted.get('port');
    body.host = host || null;
    body.port = port ? Number(port) : profile?.port === 0 && host === profile.host ? 0 : null;
    error.hidden = true;
    submit.disabled = true;
    try {
      const profile = snapshot.rk ? await window.rkProfiles.save(body)
        : await request(editId == null ? '/api/vehicles' : `/api/vehicles/${editId}/edit`, body);
      if (activeRobot) {
        location.assign(`/vehicles/${profile.id}`);
        return;
      }
      activeId = profile.id;
      locateSelected = true;
      history.replaceState(null, '', `/vehicles/${profile.id}`);
      dialog.close();
      await poll();
    } catch (cause) {
      error.textContent = cause.message;
      error.hidden = false;
    } finally {
      submit.disabled = false;
    }
  });

  document.getElementById('page-heading-actions')?.append($('managed-heading-actions'));
  window.renderManagedVehicles = render;
  render();
})();
