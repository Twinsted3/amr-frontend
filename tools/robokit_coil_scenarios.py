"""Additional on-map CAS scenarios. Run only through robokit_coil_browser after its local identity checks."""
import json
import time


def record(s, key, value):
    (s.t.folder / (key + '.json')).write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8'
    )


def step(j):
    return j.get('dock_steps', [{}])[j.get('leg', 0)]


def verify_protection(s, key, phase):
    # Intentional invalid client operations supplement (never replace) real browser orders.
    before = s.job(key)
    result = []
    for operation, extra in [
        ('insert_charge', {}),
        ('interpose', {'urgent_id': 'urgent'}),
        ('cancel_at_stop', {}),
        ('replace', {'target': 'BW01'}),
        ('reassign', {'new_robot': 'V3'}),
        ('cancel', {}),
    ]:
        j = s.job(key)
        payload = dict(
            id=key,
            operation=operation,
            map_id=j['map_id'],
            revision=j.get('revision', 0),
            confirm=True,
            robot=j['vehicle'],
            grant=j['grant'],
            **extra,
        )
        try:
            s.t.api('field/fleet/tasks', payload)
        except ValueError as exc:
            assert exc.args[0] == 409, exc
            result.append(
                dict(
                    ns=time.perf_counter_ns(),
                    step=step(j),
                    state=j['state'],
                    request=payload,
                    response=exc.args,
                )
            )
        else:
            raise AssertionError((phase, operation, 'unexpectedly accepted'))
    after = s.job(key)
    record(s, phase, dict(before=before, requests=result, after=after))
    assert (
        before['grant'] == after['grant']
        and before['vehicle'] == after['vehicle']
        and before['spec'] == after['spec']
    )
    assert not after.get('retired') and not after.get('interruption') and not after.get('cancel')


def incident(s):
    # --disturb V1=loaded-lock --disturb V41=wrong-token --disturb V71=empty-lock
    ids = s.import_orders(
        'incident', ['laden,搬运,V1,BP09,BP10,,高,', 'version,搬运,V41,YP05,YP06,,中,', 'lost,到站,V71,,GW01,,低,']
    )
    s.wait('lost', lambda j: j.get('state') == 'unknown' and '控制权' in j.get('detail', ''), 35)
    verify_protection(s, 'lost', 'empty-no-owner')
    finish_incident(s)


def finish_incident(s):
    ids = ['laden', 'version', 'lost']
    from playwright.sync_api import expect

    page = s.page.context.new_page()
    try:
        page.goto(s.t.url + '/vehicles')
        expect(page.locator('#managed-pagination-count')).to_contain_text('100')
        page.locator('#managed-page-size').select_option('50')
        link = page.get_by_role('link', name='调试 V71', exact=True)
        if not link.count():
            page.locator('#managed-next').click()
        link.click()
        expect(page.locator('#debug-vehicle-title')).to_contain_text('V71')
        page.locator('[data-rk="acquire"]:visible').first.click()
        expect(page.locator('#rk-result')).to_contain_text('已核实本服务持有控制权')
        page.screenshot(path=s.t.folder / 'reacquired.png')
    finally:
        page.close()
    s.wait('lost', lambda j: j.get('state') == 'paused', 20)
    s.wait('version', lambda j: j.get('state') == 'paused', 30)
    s.wait('laden', lambda j: j.get('state') == 'executing' and step(j).get('stage') == 'pickup', 260)
    verify_protection(s, 'laden', 'pickup')
    s.wait(
        'laden', lambda j: j.get('state') == 'unknown' and j.get('custody', {}).get('state') == 'aboard', 90
    )
    verify_protection(s, 'laden', 'loaded-no-owner')
    s.page.wait_for_timeout(1500)
    record(s, 'before-stop', {k: s.job(k) for k in ids})
    s.page.screenshot(path=s.t.folder / 'before-stop.png')
    assert not s.ui.errors, s.ui.errors


def restore(s):
    # After normal stop and --resume --reacquire on the same directory.
    previous = json.loads(
        next(s.t.folder.parent.parent.glob('run-*/**/before-stop.json')).read_text(encoding='utf8')
    )
    after = {}
    for key, prior in previous.items():
        j = s.wait(key, lambda x: x.get('state') == 'paused', 45)
        after[key] = j
        for field in ('vehicle', 'grant', 'segments', 'leg', 'map_id', 'custody', 'received_ns'):
            assert j.get(field) == prior.get(field), (key, field, j.get(field), prior.get(field))
    record(s, 'reconciled', after)
    assert after['laden']['custody']['state'] == 'aboard'
    for key in ('lost', 'laden', 'version'):
        s.primary(key, 'resume')
        s.wait(key, lambda j: j.get('state') == 'executing', 25)
    verify_protection(s, 'laden', 'loaded-resumed')
    for stage in ('dropoff', 'exit'):
        s.wait('laden', lambda j: j.get('state') == 'executing' and step(j).get('stage') == stage, 150)
        verify_protection(s, 'laden', stage)
    s.drain(list(previous), 580)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'restored.png')
    record(s, 'results', {k: s.job(k) for k in previous})
    assert not s.ui.errors, s.ui.errors


def deviations(s):
    # V1 navigation 32, alignment -4. V41 navigation 53. V71 navigation -15, alignment 19 mm.
    # Verify the good case first. An unresolved failure blocks admission of all new grants.
    ids = s.import_orders('within-range', ['exact,搬运,V1,BP01,BP02,,高,'])
    s.drain(ids, 320)
    ids += s.import_orders(
        'bias',
        ['nav-stop,搬运,V41,YP05,YP06,,中,', 'fork-stop,搬运,V71,GP01,GP02,,低,'],
    )
    for key in ('nav-stop', 'fork-stop'):
        s.wait(key, lambda j: j.get('state') == 'unknown' and '作业中断' in j.get('detail', ''), 460)
        verify_protection(s, key, 'locked-' + key)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'deviations.png')
    record(s, 'results', {k: s.job(k) for k in ids})
    assert not s.ui.errors, s.ui.errors


def pickup_recovery(s, *, primary=False):
    """Two actual transports plus third-colour work, with no access to server internals."""
    if primary:
        from playwright.sync_api import expect

        s.import_orders(
            'two-specialties',
            [
                'first-pickup,搬运,,BP09,BP10,,高,',
                'charge-pickup,搬运,V71,GP01,GP02,,中,',
                'yellow-resupply,到站,V41,,YW04,,中,',
            ],
        )
    else:
        s.send(
            dict(id='first-pickup', type='transport', pickup='BP09', target='BP10', priority=100),
            dict(id='charge-pickup', type='transport', robot='V71', pickup='GP01', target='GP02'),
            dict(id='yellow-resupply', robot='V41', target='YW04'),
        )
    s.wait('charge-pickup', lambda j: j.get('state') == 'executing' and j.get('leg') == 0, 20)
    if primary:
        row = s.page.locator('#cas-task-table tr[data-order="charge-pickup"]')
        expect(row).to_have_attribute('data-received', 'true', timeout=8000)
        expect(row).to_contain_text('执行中', timeout=8000)
        s.adjust('charge-pickup', 'insert_charge')
    else:
        with s.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as request:
            s.ui.action('charge-pickup', 'insert_charge')
        assert request.value.ok, request.value.text()
    lost = s.wait('first-pickup', lambda j: bool(j.get('retired')), 90)
    previous = lost['retired'][0]
    assert previous['vehicle'] == 'V1' and previous['before_pickup']['tag'] == 1005
    assert previous['parked'] == 'BS001' and set(previous['statuses']) <= {4, 5, 6}
    resumed = s.wait('first-pickup', lambda j: j.get('vehicle') and j['vehicle'] != 'V1', 90)
    assert 1 < int(resumed['vehicle'][1:]) <= 40
    record(s, 'transferred', resumed)
    s.page.screenshot(path=s.t.folder / 'transferred.png')
    off = s.wait('charge-pickup', lambda j: bool(j.get('waiting_for')), 90)
    extra = off['waiting_for']
    charge = s.wait(extra, lambda j: j.get('state') == 'charging', 170)
    assert charge['vehicle'] == 'V71'
    s.page.screenshot(path=s.t.folder / 'charging.png')
    s.drain(['first-pickup', 'charge-pickup', 'yellow-resupply', extra], 640)
    pickup = s.job('first-pickup')
    service = s.job('charge-pickup')
    charge = s.job(extra)
    proof = service['interruptions'][-1]
    assert pickup['cargo_tag'] == 1005 and pickup['custody']['holder'] == 'BP10'
    assert (
        pickup['wire_sends'][0]['output_ns']
        < previous['before_pickup']['verified_ns']
        < pickup['wire_sends'][1]['begin_send_ns']
    )
    assert service['vehicle'] == 'V71' and service['custody']['holder'] == 'GP02'
    assert (
        proof['parked_ns']
        <= charge['power_rise_ns']
        < charge['power_off_ns']
        <= charge['charge_exit_ns']
        < proof['release_ns']
    )
    assert s.t.state()['vehicles']['V1']['station'] == 'BS001'
    record(s, 'after-charge', dict(pickup=pickup, service=service, charge=charge))
    if primary:
        s.page.locator('#cas-task-refresh').click()
        origins = s.page.locator('#cas-task-origin')
        expect(origins.locator('strong')).to_have_text(['3', '1', '4'], timeout=10000)
        expect(s.page.locator('#cas-task-table tr[data-order="first-pickup"]')).to_contain_text(
            pickup['vehicle']
        )
        origins.locator('[data-cas-origin=system]').click()
        panel = s.page.locator('#cas-task-table tr[data-order="' + extra + '"]')
        expect(panel).to_contain_text('V71')
        expect(panel).to_have_attribute('data-received', 'true')
        s.page.screenshot(path=s.t.folder / 'charge-record.png')
        origins.locator('[data-cas-origin=business]').click()
        expect(s.page.locator('#cas-task-table tbody tr')).to_have_count(3)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'final.png')
    assert not s.ui.errors, s.ui.errors


def burst(s):
    """100 production-side empty positioning requests, five users of each of 20 bays."""
    cars = []
    for column in (10, 1, 9, 2, 8, 3, 7, 4, 6, 5):
        for aisle in range(4):
            for color, base, rows in [('B', 0, 4), ('Y', 40, 3), ('G', 70, 3)]:
                if aisle >= rows:
                    continue
                n = base + 10 * aisle + column
                bay = aisle + 1 + (rows if column <= 5 else 0)
                cars.append((f'V{n}', f'{color}W{bay:02}'))
    assert len(set(n for n, _ in cars)) == 100 and len(set(k for _, k in cars)) == 20
    ids = s.import_orders('hundred', [f'peak-{n},到站,{n},,{k},,中,' for n, k in cars])
    assert len(ids) == 100
    s.page.wait_for_timeout(2100)
    record(s, 'peak-first', s.t.state())
    s.page.screenshot(path=s.t.folder / 'peak.png')
    s.drain(ids, 2700)
    s.page.wait_for_timeout(1800)
    orders = {k: s.job(k) for k in ids}
    assert len({row['received_ns'] for row in orders.values()}) == 1
    for n, k in cars:
        row = orders['peak-' + n]
        assert row['vehicle'] == n and row['spec']['target'] == k
    end = s.t.state()
    assert len(end['vehicles']) == 100 and all(c['online'] and c['stopped'] for c in end['vehicles'].values())
    assert not end['error'] and not end['traffic']['cases']
    record(s, 'peak-end', end)
    s.page.screenshot(path=s.t.folder / 'peak-end.png')
    # Verify the actual CAS split on both sides of its recent-history cursor.
    s.page.locator('#cas-task-refresh').click()
    from playwright.sync_api import expect

    stats = s.page.locator('#cas-task-stats [data-cas-stat]')
    origins = s.page.locator('#cas-task-origin')
    expect(origins.locator('strong')).to_have_text(['100', '80', '180'], timeout=18000)
    expect(stats).to_have_text(['100', '0', '100', '0'])
    expect(s.page.locator('#cas-task-table tbody tr')).to_have_count(100)
    assert {z.get_attribute('data-order') for z in s.page.locator('#cas-task-table tbody tr').all()} == set(
        ids
    )
    origins.locator('[data-cas-origin=system]').click()
    expect(stats).to_have_text(['80', '0', '80', '0'])
    expect(s.page.locator('#cas-task-table tbody tr')).to_have_count(80)
    s.page.screenshot(path=s.t.folder / 'internal.png')
    origins.locator('[data-cas-origin=all]').click()
    expect(stats).to_have_text(['180', '0', '180', '0'])
    s.page.locator('#cas-task-next').click()
    expect(s.page.locator('#cas-task-table tbody tr')).to_have_count(80)
    s.page.screenshot(path=s.t.folder / 'all.png')
    origins.locator('[data-cas-origin=business]').click()
    expect(stats).to_have_text(['100', '0', '100', '0'])
    s.page.screenshot(path=s.t.folder / 'business.png')
    assert not s.ui.errors, s.ui.errors


def timed_energy(s):
    """Same six open arrivals in both 300-second charging comparisons."""
    config = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    assert config['scenario'] == 'coil' and config['speed'] == 1.8
    assert config['charging_strategy'] in ('fixed', 'adaptive')
    assert config['charge_rate'] == 0.02
    expected = {f'V{i}=0.18' for i in (9, 10, 49, 50, 79, 80)}
    assert set(config['soc']) == expected and len(config['soc']) == len(expected)
    assert all(j.get('energy') for j in s.t.state()['tasks'])
    start = time.perf_counter_ns()
    ids = []
    schedule = []
    for i, due in enumerate((0, 35, 90, 125, 180, 215)):
        back = i % 2
        rows = []
        for color, car, slot in [('B', 1, 5), ('Y', 41, 4), ('G', 71, 4)]:
            verb = '返程' if back else '到站'
            target = f'A{car}' if back else f'{color}W{slot:02}'
            rows.append(f'service-{color}-{i//2}-{back},{verb},V{car},,{target},,中,')
        until = start + due * 10**9
        while (remaining := until - time.perf_counter_ns()) > 0:
            s.page.wait_for_timeout(min(1000, max(1, int(remaining / 1e6))))
        ids += s.import_orders('service-' + str(i + 1), rows)
        schedule.append(dict(due_s=due, rows=rows, after_ns=time.perf_counter_ns()))
        record(s, 'schedule', schedule)
        s.page.wait_for_timeout(1300)
        s.dump()
        if i in (0, 5):
            s.page.screenshot(path=s.t.folder / ('service-' + str(i + 1) + '.png'))
    assert len(set(ids)) == 18
    s.drain(ids, 350)
    assert all(s.job(k)['vehicle'] == s.job(k)['spec']['robot'] for k in ids)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'energy.png')
    assert not s.ui.errors, s.ui.errors


def peak_power(s):
    """Six ordinary service waves during a predeclared, above-capacity low-SOC arrival."""
    settings = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    expected = {x.split('=')[0] for x in settings.get('soc', ()) if float(x.split('=')[1]) <= 0.20}
    assert len(expected) > 20
    record(s, 'initial-demand', s.t.state())
    s.energy(seconds=480)
    until = time.monotonic() + 1400
    while time.monotonic() < until:
        orders = s.t.api('field/fleet/history?limit=100')['jobs']
        energy = [j for j in orders if j.get('energy')]
        if len(energy) >= len(expected) and all(j['state'] == 'succeeded' for j in energy):
            break
        s.page.wait_for_timeout(1100)
    assert len(energy) == len(expected) and {j['vehicle'] for j in energy} == expected
    assert all(
        j['charged_soc'] >= 0.9
        and j['power_rise_ns'] < j['power_off_ns'] <= j['charge_exit_ns']
        and j['state'] == 'succeeded'
        for j in energy
    )
    record(s, 'charged', energy)
    s.page.screenshot(path=s.t.folder / 'peak-charged.png')
    assert not s.ui.errors, s.ui.errors


def traffic(s):
    """Block the sole legal exit, then share one capacity unit across two independent lanes."""
    ui = s.ui
    page = s.page
    path = 'BBR-BRED'
    zone = '互斥通行'
    page.locator('#rk-traffic > summary').click()

    def action(button):
        with page.expect_response(
            lambda r: r.request.method == 'POST' and r.url.endswith('/api/field/fleet/tasks'),
            timeout=90000,
        ) as result:
            button.click()
        assert result.value.ok, result.value.text()
        return result.value.json()

    def change(closed):
        ui.select('road', path)
        value = action(ui.item('close-road' if closed else 'open-road'))
        state = s.t.state()
        assert (path in state['closed_paths']) is closed and 'BRED-BBR' not in state['closed_paths']
        record(s, 'road-closed' if closed else 'road-open', value)

    change(True)
    other = page.context.new_page()
    try:
        other.goto(s.t.url + '/tasks')
        sample = s.t.folder / 'unreachable.csv'
        sample.write_text(
            '单号,任务类型,车辆,取货点,目标点,停靠点,优先级,待命秒数\n' 'blocked,搬运,V1,BP09,BP10,BW05,中,\n',
            encoding='utf-8-sig',
        )
        other.locator('#cas-task-import').click()
        with other.expect_response(lambda r: r.url.endswith('/api/field/preview-csv')) as call:
            other.locator('#cas-task-file').set_input_files(sample)
        assert call.value.ok, call.value.text()
        row = call.value.json()['rows'][0]
        record(s, 'preview-closed', row)
        assert row['status'] == 'invalid' and not s.job('blocked')
        other.locator('#cas-task-preview [data-status=invalid]').wait_for()
        other.screenshot(path=s.t.folder / 'blocked.png')
    finally:
        other.close()

    change(False)
    ui.item('zone-name').fill(zone)
    ui.item('zone-nodes').fill('BRED,G0')
    ui.item('capacity').fill('1')
    record(s, 'restricted', action(ui.item('zone-save')))
    assert s.t.state()['traffic']['zones'][zone]['capacity'] == 1
    s.send(dict(id='branch', type='transport', robot='V1', pickup='BP09', target='BP10', exit='BW05'))
    s.wait('branch', lambda j: j.get('state') == 'executing', 30)
    s.send(dict(id='limited', robot='V71', target='GIN'))
    page.wait_for_timeout(2200)
    green = s.job('limited')
    assert not green.get('vehicle') or all('G0' not in edge for edge in green['legs'][0])
    assert ui.item('zone-save').is_disabled()
    record(s, 'at-limit', dict(branch=s.job('branch'), green=green, limits=s.t.state()['traffic']))
    page.screenshot(path=s.t.folder / 'limited.png')
    s.drain(['branch', 'limited'], 540)
    blue, green = s.job('branch'), s.job('limited')
    edges = [edge for leg in blue['legs'] for edge in leg]
    assert ['BRED', 'BBR'] in edges and ['BBR', 'BRED'] in edges and blue['custody']['holder'] == 'BP10'
    assert any('G0' in edge for leg in green['legs'] for edge in leg)
    page.wait_for_timeout(1200)
    record(s, 'released', action(page.locator('[data-release-zone="' + zone + '"]')))
    assert not s.t.state()['traffic']['zones'] and not s.ui.errors, s.ui.errors
    record(s, 'traffic-result', dict(branch=blue, green=green))
    page.screenshot(path=s.t.folder / 'released.png')


def working_queue(s):
    """Two distinct automatic carries. Submit B only during the real empty egress of A."""
    from playwright.sync_api import expect

    settings = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    before = s.t.state()
    assert settings['scenario'] == 'coil' and settings['speed'] == 1.8 and not before['tasks']
    assert len(before['vehicles']) == 100 and before['simulated']
    s.import_orders('head', ['head,搬运,,BP09,BP10,,中,'])

    def at_exit(job):
        return (
            job.get('state') == 'executing'
            and job['leg'] + 1 == len(job['legs'])
            and job.get('custody', {}).get('cleared_ns')
            and (job.get('progress') or [0])[-1] == 2
        )

    head = s.wait('head', at_exit, 300)
    assert head['vehicle'] == 'V1' and head['goals'][-1] == 'BW05'
    record(s, 'before-child', head)
    s.import_orders('child', ['child,搬运,,BP01,BP02,,中,'])
    child = s.wait('child', lambda j: j.get('state') in ('accepted', 'executing'), 20)
    assert (
        child['state'] == 'accepted'
        and child['vehicle'] == 'V1'
        and child['dependency']['grant'] == head['grant']
    )
    assert not child['spec'].get('robot') and not head['spec'].get('robot')
    # The append revises the parent. Wait for a browser snapshot which
    # contains the committed pair before clicking the parent action.
    # Never retry an old revision or bypass the service's 409 response.
    s.page.locator('#cas-task-refresh').click()
    panel = s.page.locator('#cas-task-table tr[data-order="child"]')
    expect(panel).to_have_attribute('data-received', 'true', timeout=5000)
    expect(panel).to_contain_text('已接单', timeout=5000)
    s.primary('head', 'pause')
    stopped = s.wait('head', lambda j: j['state'] == 'paused', 12)
    assert stopped['next_job'] == 'child'
    s.page.locator('#cas-task-refresh').click()
    head_row = s.page.locator('#cas-task-table tr[data-order="head"]')
    expect(head_row).to_contain_text('已暂停', timeout=5000)
    expect(panel).to_have_attribute('data-received', 'true', timeout=5000)
    expect(panel.locator('[data-cas-action=pause]')).to_be_disabled()
    expect(panel.locator('[data-cas-action=cancel]')).to_be_disabled()
    panel.locator('[data-cas-action=view]').click()
    dialog = s.page.locator('#cas-task-detail-dialog')
    expect(dialog).to_contain_text('已核实受理，等待前单结束')
    s.page.screenshot(path=s.t.folder / 'accepted.png')
    dialog.get_by_role('button', name='关闭', exact=True).last.click()
    verify_protection(s, 'child', 'linked')
    sample = s.t.state()
    r = {row['id']: row for row in sample['tasks']}
    assert r['head']['state'] == 'paused' and r['child']['state'] == 'accepted'
    assert r['child']['progress'] == [1] * len(r['child']['segments'])
    record(s, 'while-paused', sample)
    s.primary('head', 'resume')
    s.import_orders('alongside', ['yellow,搬运,,YP01,YP02,,中,', 'green,搬运,,GP01,GP02,,中,'])
    ids = ['head', 'child', 'yellow', 'green']
    s.drain(ids, 800)
    rows = {k: s.job(k) for k in ids}
    record(s, 'done-jobs', rows)
    for k, tag in [('head', 1005), ('child', 1001), ('yellow', 1006), ('green', 1010)]:
        j = rows[k]
        assert j['custody']['holder'] == j['spec']['target'] and j['custody']['tag'] == tag
        assert j['custody']['cleared_ns'] and j['complete_ns']
    assert rows['child']['dependency']['released_ns'] and rows['head']['successor'] == 'child'
    assert rows['child']['grant'] == child['grant'] and rows['child']['vehicle'] == 'V1'
    s.page.wait_for_timeout(1300)
    s.page.screenshot(path=s.t.folder / 'done.png')
    assert not s.ui.errors, s.ui.errors


def junction(s, variant):
    """A green clearance closes a one-truck area while two real approaches arrive.

    Use fresh deployments for each comparison. V1 always gets to its stop
    first. Only V41's priority or the queue aging threshold changes.
    """
    from robokit_orders_browser import FleetPage

    config = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    before = s.t.state()
    assert config['scenario'] == 'coil' and before['simulated'] and not before['tasks']
    assert len(before['vehicles']) == 100 and not before['traffic']['zones']
    assert variant in ('rush', 'equal', 'aged')
    accelerated = config['speed'] > 1.8
    assert config['speed'] in (1.8, 6.0)
    lag = 40 if accelerated else 70
    threshold = (60 if accelerated else 126) if variant == 'aged' else 300
    priority = '中' if variant == 'equal' else '高'
    expected = 'amber' if variant == 'rush' else 'blue'
    panel = s.page.context.new_page()
    ui = FleetPage(s.t, panel)
    zone = '路口顺序'

    def apply(button):
        with panel.expect_response(
            lambda r: r.request.method == 'POST' and r.url.endswith('/api/field/fleet/tasks'),
            timeout=30000,
        ) as call:
            button.click()
        assert call.value.ok, call.value.text()
        return call.value.json()

    try:
        ui.open()
        if threshold != before['policy']['settings']['normal_wait_s']:
            panel.locator('#rk-policy-view > summary').click()
            ui.item('age').fill(str(threshold))
            record(s, 'changed-threshold', apply(ui.item('save-policy')))
        assert s.t.state()['policy']['settings']['normal_wait_s'] == threshold
        panel.locator('#rk-traffic > summary').click()
        ui.item('zone-name').fill(zone)
        ui.item('zone-nodes').fill('BRED,YBR,G0')
        ui.item('capacity').fill('1')
        record(s, 'restricted', apply(ui.item('zone-save')))
        assert s.t.state()['traffic']['zones'][zone]['capacity'] == 1
        record(s, 'expected', dict(variant=variant, first=expected, age=threshold, lag=lag, later=priority))
        started = time.monotonic()
        s.import_orders('green', ['green,搬运,V71,GP01,GP02,GW05,中,'])
        s.wait('green', lambda x: x.get('state') == 'executing', 20)
        s.import_orders('blue', ['blue,搬运,V1,BP09,BP10,BW05,中,'])
        s.wait('blue', lambda x: x.get('state') == 'awaiting_road', 55)
        s.page.wait_for_timeout(max(0, round((lag - (time.monotonic() - started)) * 1000)))
        s.import_orders('amber', [f'amber,搬运,V41,YP05,YP06,YW04,{priority},'])
        s.wait('amber', lambda x: x.get('state') == 'awaiting_road', 55)
        both = {k: s.job(k) for k in ('green', 'blue', 'amber')}
        record(s, 'contenders', both)
        assert both['green']['state'] == 'executing'
        assert both['blue']['state'] == both['amber']['state'] == 'awaiting_road'
        assert (
            both['blue']['approach_receipt']['stopped_ns'] < both['amber']['approach_receipt']['stopped_ns']
        )
        assert all(len(both[k]['wire_sends']) == 1 for k in ('blue', 'amber'))
        s.page.screenshot(path=s.t.folder / 'waiting.png')
        s.drain(['green', 'blue', 'amber'], 1050)
        final = {k: s.job(k) for k in both}
        receipts = {k: final[k]['approach_receipt'] for k in ('blue', 'amber')}
        first = min(receipts, key=lambda k: receipts[k]['released_ns'])
        stamp = receipts[first]['released_ns']
        ages = {k: (stamp - final[k]['received_ns']) / 1e9 for k in receipts}
        record(s, 'precedence', dict(first=first, ages=ages, receipts=receipts, jobs=final))
        assert first == expected and ages['amber'] < threshold
        assert (ages['blue'] >= threshold) == (variant == 'aged')
        for k, node in [('blue', 'BRED'), ('amber', 'YBR'), ('green', 'G0')]:
            row = final[k]
            assert any(node in edge for leg in row['legs'] for edge in leg)
            assert row['custody']['holder'] == row['spec']['target'] and row['custody']['cleared_ns']
        record(s, 'released', apply(panel.locator('[data-release-zone="' + zone + '"]')))
        assert not s.t.state()['traffic']['zones'] and not ui.errors and not s.ui.errors
        s.page.screenshot(path=s.t.folder / 'cleared.png')
    finally:
        panel.close()


def mixed(s):
    # Reciprocal exits on actual transport jobs, not a forced overwrite of
    # live truck positions. The two concurrent cycles have legal vacancies.
    start = s.import_orders(
        'positions',
        [
            'pos-B1,到站,V1,,BW05,,中,',
            'pos-B2,到站,V11,,BW06,,中,',
            'pos-G1,到站,V71,,GW01,,中,',
            'pos-G2,到站,V81,,GW02,,中,',
            'pos-G3,到站,V91,,GW03,,中,',
        ],
    )
    s.drain(start, 450)
    original = [
        'branch-cycle,搬运,V1,BP09,BP10,BW06,高,',
        'blue-cycle,搬运,V11,BP01,BP02,BW05,中,',
        'green-first,搬运,V71,GP01,GP02,GW02,中,',
        'green-second,搬运,V81,GP03,GP04,GW03,中,',
        'green-third,搬运,V91,GP05,GP06,GW01,中,',
    ]
    jobs = s.import_orders('mixed-orders', original)
    s.page.wait_for_timeout(2800)
    cases = s.t.state()['traffic']['cases']
    record(s, 'cycles', dict(cases=cases, tasks={k: s.job(k) for k in jobs}))
    s.page.screenshot(path=s.t.folder / 'cycles.png')
    if any(c['phase'] == 'protected' for c in cases):
        s.page.wait_for_timeout(7000)
        cases = s.t.state()['traffic']['cases']
        record(s, 'rechecked', dict(cases=cases, tasks={k: s.job(k) for k in jobs}))
        assert not any(c['phase'] == 'protected' for c in cases), [(c['members'], c['reason']) for c in cases]
    before = s.wait(jobs[0], lambda j: j.get('custody', {}).get('state') == 'aboard', 650)
    assert before['vehicle'] == 'V1' and before['cargo_tag'] == 1005
    record(s, 'carrying', before)
    jobs += s.import_orders('late-yellow', ['late-yellow,搬运,V41,YP05,YP06,YW04,高,'])
    s.page.wait_for_timeout(1600)
    record(s, 'loaded-contest', {k: s.job(k) for k in jobs})
    s.page.screenshot(path=s.t.folder / 'contested.png')
    s.drain(jobs, 1650)
    s.page.wait_for_timeout(900)
    v = s.t.state()['vehicles']
    result = {k: s.job(k) for k in jobs}
    for j in result.values():
        n = j['spec']['robot']
        assert j['vehicle'] == n and v[n]['stopped'] and v[n]['station'] == j['spec']['exit']
        assert j['custody']['holder'] == j['spec']['target'] and j['cargo_tag'] == j['stock_moves'][0][2]
    record(s, 'restored', result)
    s.page.screenshot(path=s.t.folder / 'restored.png')
    assert not s.ui.errors, s.ui.errors


def store_sharing(s):
    """Respect an active standby, then free an idle doorway for another truck."""
    s.send(dict(id='hold-in', type='standby', robot='V71', target='GIN', wait_s=0))
    s.wait('hold-in', lambda j: j.get('state') == 'standby', 210)
    s.send(dict(id='use-out', robot='V72', target='GOUT'))
    s.page.wait_for_timeout(2700)
    standing = s.t.state()
    lead, waiting = s.job('hold-in'), s.job('use-out')
    assert lead['state'] == 'standby' and standing['vehicles']['V71']['station'] == 'GIN'
    assert not any(j.get('yield_order') for j in standing['tasks'])
    assert waiting['state'] in ('executing', 'holding', 'checking')
    assert waiting['leg'] == 0 and waiting['legs'] == [[['A72', 'GS002']]] and len(waiting['wire_sends']) == 1
    assert waiting['store_approach']['grant'] == lead['grant']
    assert waiting['store_approach']['gate'] == waiting['gate'] == 'GS002'
    assert not waiting.get('completed_legs')
    record(s, 'standby-protected', standing)
    s.page.screenshot(path=s.t.folder / 'in-use.png')
    s.ui.action('hold-in', 'finish_standby')
    with s.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as action:
        s.ui.click('apply')
    assert action.value.ok, action.value.text()
    s.drain(['hold-in', 'use-out'], 360)
    finished = s.job('use-out')
    assert finished['grant'] == waiting['grant'] and finished['wire_sends'][0] == waiting['wire_sends'][0]
    assert finished['wire_sends'][1]['begin_send_ns'] > s.job('hold-in')['complete_ns']
    before = s.t.state()
    assert before['vehicles']['V71']['station'] == 'A71' and before['vehicles']['V72']['station'] == 'GOUT'
    record(s, 'use-out', before)
    s.page.screenshot(path=s.t.folder / 'out.png')
    s.send(dict(id='through', type='transport', robot='V73', pickup='GP01', target='GP02', exit='GW05'))
    s.drain(['through'], 570)
    s.page.wait_for_timeout(1100)
    after = s.t.state()
    moves = [j for j in after['tasks'] if j.get('yield_order')]
    assert {j['vehicle'] for j in moves} == {'V71', 'V72'} and len(moves) == 2
    assert all(j['state'] == 'succeeded' for j in moves)
    assert all(after['vehicles']['V' + n]['station'] == 'A' + n for n in ('71', '72'))
    assert s.job('through')['custody']['holder'] == 'GP02'
    for n, place in [('V71', 'GIN'), ('V72', 'GOUT')]:
        other = next(j for j in moves if j['vehicle'] == n)
        assert other['legs'][0][0] == [place, 'G0']
    record(s, 'after-access', after)
    s.page.screenshot(path=s.t.folder / 'through.png')
    assert not s.ui.errors, s.ui.errors


def stores(s):
    for n, key in enumerate(('GIN', 'GOUT'), 1):
        enter = s.import_orders('entry' + str(n), [f'in-{n},到站,V71,,{key},,中,'])
        s.drain(enter, 210)
        car = s.t.state()['vehicles']['V71']
        assert car['station'] == key and car['stopped']
        record(s, 'parked-' + key, car)
        s.page.screenshot(path=s.t.folder / (key + '.png'))
        leave = s.import_orders('leave' + str(n), [f'out-{n},返程,V71,,A71,,中,'])
        s.drain(leave, 210)
    assert not s.ui.errors, s.ui.errors


# Coverage weights reflect the 10/8/6 production stations. Every job is
# independently submitted. Each return depends on actual inventory.
JOBS = [
    ('B', 9, '高'),
    ('Y', 5, '中'),
    ('G', 1, '中'),
    ('B', 1, '低'),
    ('Y', 1, '高'),
    ('G', 5, '低'),
    ('B', 7, '中'),
    ('B', 5, '低'),
    ('G', 3, '中'),
    ('Y', 7, '中'),
    ('Y', 3, '低'),
    ('B', 3, '高'),
]


def staged(s):
    """Parking commitments keep the first trucks from turning directly back for their own pallet."""
    out = s.import_orders(
        'first',
        [
            'blue,搬运,V1,BP09,BP10,BW05,高,',
            'yellow,搬运,V41,YP01,YP02,YW04,中,',
            'green,搬运,V71,GP01,GP02,GW04,中,',
        ],
    )
    for k in out:
        s.wait(k, lambda j: j.get('state') in ('executing', 'awaiting_road') and j.get('wire_sends'), 40)
    back = s.import_orders(
        'back',
        [
            'blue-back,搬运,,BP10,BP09,,高,',
            'yellow-back,搬运,,YP02,YP01,,中,',
            'green-back,搬运,,GP02,GP01,,中,',
        ],
    )
    s.page.wait_for_timeout(3000)
    early = {k: s.job(k) for k in out + back}
    record(s, 'early', early)
    s.page.screenshot(path=s.t.folder / 'early.png')
    s.drain(out + back, 1250)
    results = {k: s.job(k) for k in out + back}
    record(s, 'result', results)
    for k in out:
        a, b = results[k], results[k + '-back']
        assert a['vehicle'] == a['spec']['robot'] and not a.get('bypassed_parking')
        assert a['cargo_tag'] == b['cargo_tag'] and b['custody']['holder'] == a['spec']['pickup']
        if b.get('material_stage'):
            stage = b['material_stage']
            assert a['vehicle'] != b['vehicle'] and stage['job'] == a['id']
            assert b['wire_sends'][0]['reply_ns'] < stage['release']['verified_ns']
            assert (
                stage['release']['verified_ns'] <= stage['rechecked_ns'] < b['wire_sends'][1]['begin_send_ns']
            )
    assert any(results[k].get('material_stage') for k in back)
    s.page.wait_for_timeout(800)
    s.page.screenshot(path=s.t.folder / 'done.png')
    assert not s.ui.errors, s.ui.errors


def production(s):
    # Deterministic open arrivals. A smaller delay is diagnostic only, with an accelerated controller.
    settings = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    scale = 1.0 if settings['speed'] <= 1.8 else 1.8 / settings['speed']
    pattern = [(0, 0, 3), (38, 3, 4), (80, 4, 6), (120, 6, 12)]
    epoch = time.perf_counter_ns()
    ids = []
    schedule = []
    for direction in (0, 1):
        for due, start, end in pattern if not direction else [(210, 0, 12)]:
            when = epoch + round(due * scale * 1e9)
            while (delay := (when - time.perf_counter_ns()) / 1e9) > 0:
                s.page.wait_for_timeout(min(1000, max(1, int(delay * 1000))))
            group = 'back' if direction else 'out' + str(start)
            rows = []
            for letter, n, level in JOBS[start:end]:
                a, b = (n + 1, n) if direction else (n, n + 1)
                rows.append(f'p-{letter}-{a:02},搬运,,{letter}P{a:02},{letter}P{b:02},,{level},')
            ids += s.import_orders(group, rows)
            schedule.append(dict(due_ns=when, after_ns=time.perf_counter_ns(), orders=rows))
            record(s, 'schedule', schedule)
            s.page.wait_for_timeout(1500)
            s.dump()
            s.page.screenshot(path=s.t.folder / (group + '.png'))
    # Low-speed docking is unchanged in the faster diagnostic runs.
    # Retain the same arrival trace and allow its outstanding jobs to drain.
    s.drain(ids, 3600 * scale + 1800)
    s.page.wait_for_timeout(1500)
    s.page.screenshot(path=s.t.folder / 'final.png')
    initial = json.loads((s.t.folder.parent.parent / 'inventory.json').read_text(encoding='utf8'))
    for letter, n, _ in JOBS:
        for a in (n, n + 1):
            j = s.job(f'p-{letter}-{a:02}')
            assert j['cargo_tag'] == initial[f'{letter}P{n:02}'] and not j['spec'].get('robot')
    assert not s.ui.errors, s.ui.errors


def cycle(s):
    page = s.page
    page.locator('#cas-task-new').click()
    page.locator('#cas-task-path-form[aria-busy=false]').wait_for()
    form = page.locator('#cas-task-form')
    form.locator('[name=pathName]').fill('同一托盘两次周转')
    form.locator('[name=startStation]').select_option('BP01')
    form.locator('[name=endStation]').select_option('BP02')
    form.locator('.cas-task-switch').click()
    # The isolated FleetPage accepts the default two rounds. Validate it below.
    with page.expect_response(lambda r: r.url.endswith('/api/field/execute-record')) as call:
        page.locator('#cas-task-save-run').click()
    assert call.value.ok, call.value.text()
    key = call.value.json()['id']
    s.dump()
    j = s.wait(key, lambda j: j.get('state') == 'executing', 35)
    assert j['spec']['work']['repeats'] == 2
    first = s.wait(key, lambda j: j.get('state') == 'queued' and j.get('rounds_done') == 1, 370)
    page.wait_for_timeout(1200)
    page.screenshot(path=s.t.folder / 'waiting-refill.png')
    assert not first.get('grant') and first['custody']['holder'] == 'BP02'
    s.import_orders('return', ['bring-back,搬运,,BP02,BP01,,高,'])
    s.drain([key, 'bring-back'], 780)
    after, fill = s.job(key), s.job('bring-back')
    assert fill['refill_for'] == key and fill['refill_round'] == 1
    assert after['rounds_done'] == 2 and after['custody']['holder'] == 'BP02'
    assert after['cycle_pallet'] == fill['cargo_tag'] == after['cargo_tag']
    assert len({send['grant'] for send in after['wire_sends']}) == 2
    record(s, 'results', dict(cycle=after, refill=fill))
    page.wait_for_timeout(950)
    page.screenshot(path=s.t.folder / 'cycle.png')
    assert not s.ui.errors, s.ui.errors


def relay_draft(s):
    ui = s.ui

    def choices(field):
        return ui.item(field).evaluate('s=>Array.from(s.options,o=>o.value)')

    s.fill(dict(id='relay', type='transport', robot='V1', pickup='BP01', target='BP04', exit='BW01'))
    ui.select('transfer', 'handover')
    ui.select('handover', 'BP02')
    ui.select('first-exit', 'BW05')
    ui.select('second', 'V10')
    ui.item('tag').fill('1001')
    assert 'V10' in choices('second') and 'V41' not in choices('second')
    assert ui.item('exit').input_value() == 'BW01'
    assert 'A10' in choices('exit') and 'A1' not in choices('exit')
    assert 'A1' in choices('first-exit') and 'A10' not in choices('first-exit')
    ui.select('exit', 'BW05')
    ui.click('basket')
    assert '不同的停靠位' in ui.item('result').inner_text()
    assert not s.job('relay')
    ui.select('exit', '')


def variety(s):
    # Use the original fleet editor for the options not present in the path template.
    ui = s.ui
    for n, kind in enumerate(('handover', 'more', 'standby')):
        if n == 0:
            relay_draft(s)
        elif n == 1:
            ui.select('transfer', 'more')
            s.fill(
                dict(id='multiple', type='transport', robot='V71', pickup='GP01', target='GP02', exit='GW04')
            )
            ui.item('extra').fill('GP03,GP04')
        else:
            s.fill(dict(id='park', type='standby', robot='V41', target='YW04', wait_s=0))
        ui.click('basket')
    with s.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as call:
        ui.click('submit-batch')
    s.dump()
    assert call.value.ok, call.value.text()
    relay = s.wait('relay', lambda j: bool(j.get('spec')), 15)
    assert relay['auto_park'] and relay['spec']['exit'] != relay['spec']['handover']['exit']
    assert s.job('multiple')['spec']['exit'] == 'GW04'
    s.wait('park', lambda j: j.get('state') == 'standby', 120)
    s.page.wait_for_timeout(1200)
    s.page.screenshot(path=s.t.folder / 'standby.png')
    finish_variety(s)


def finish_variety(s):
    ui = s.ui
    assert s.job('park')['state'] == 'standby'
    ui.action('park', 'finish_standby')
    with s.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as call:
        ui.click('apply')
    assert call.value.ok, call.value.text()
    s.drain(['relay', 'multiple', 'park'], 950)
    final = {k: s.job(k) for k in ('relay', 'multiple', 'park')}
    assert final['relay']['exchange']['tag'] == 1001 and final['relay']['vehicle'] == 'V10'
    assert final['relay']['custody']['holder'] == 'BP04' and final['multiple']['custody']['holder'] == 'GP04'
    record(s, 'results', final)
    s.page.wait_for_timeout(900)
    ui.trace('relay')
    assert not ui.errors, ui.errors


def first_orders(s):
    source = s.t.folder.parent.parent / 'demo-orders.csv'
    rows = source.read_text(encoding='utf-8-sig').splitlines()[1:]
    ids = s.import_orders('sample', rows, source=source)
    assert ids == ['first-blue', 'first-yellow', 'first-green']
    s.page.wait_for_timeout(1600)
    s.page.screenshot(path=s.t.folder / 'sample.png')
    s.drain(ids, 720)
    final = {k: s.job(k) for k in ids}
    for j in final.values():
        assert (
            j['auto_park']
            and j['custody']['holder'] == j['spec']['target']
            and j['custody']['cleared'] == j['spec']['exit']
        )
        assert not j['spec'].get('robot')
    record(s, 'results', final)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'complete.png')
    assert not s.ui.errors, s.ui.errors


def unavailable(s):
    # --disturb V10=empty-failure --disturb V80=empty-failure --disturb V41=loaded-failure
    # Keep all controllers connected. Only two green vehicles can accept a job.
    initial = s.t.state()
    assert not initial['tasks'] and len(initial['vehicles']) == 100 and initial['simulated']
    roster = initial['roster']
    for i in range(71, 101):
        if i not in (79, 80):
            roster = s.t.api('field/roster', dict(op='exclude', id=f'V{i}', revision=roster['revision']))
    state = s.t.state()
    assert all(v['online'] for v in state['vehicles'].values())
    assert {n for n in state['vehicles'] if int(n[1:]) > 70 and state['roster']['entries'][n]['enabled']} == {
        'V79',
        'V80',
    }
    record(s, 'pool', state)
    s.import_orders('first', ['pinned,到站,V10,,BW01,,中,', 'spare,待命,V79,,GW04,,中,0'])
    dead = s.wait('pinned', lambda j: j.get('state') == 'failed', 55)
    assert dead['vehicle'] == 'V10' and not dead.get('retired') and 5 in dead['progress']
    s.wait('spare', lambda j: j.get('state') == 'standby', 145)
    s.import_orders('transfer', ['no-spare,到站,,,GW01,,高,'])
    waiting = s.wait('no-spare', lambda j: j.get('state') == 'queued' and len(j.get('retired', [])) == 1, 55)
    assert waiting['retired'][0]['vehicle'] == 'V80'
    s.page.wait_for_timeout(3400)
    blocked = s.job('no-spare')
    assert blocked['state'] == 'queued' and not blocked.get('vehicle') and len(blocked['wire_sends']) == 1
    record(s, 'no-alternative', dict(order=blocked, state=s.t.state()))
    s.page.screenshot(path=s.t.folder / 'no-alternative.png')
    s.adjust('spare', 'finish_standby')
    s.drain(['spare', 'no-spare'], 260)
    success = s.job('no-spare')
    assert success['vehicle'] == 'V79' and success['received_ns'] == waiting['received_ns']
    assert len(success['retired']) == 1 and {e['vehicle'] for e in success['wire_sends']} == {'V79', 'V80'}
    s.import_orders('onboard', ['cargo-hold,搬运,V41,YP01,YP04,,中,'])
    hold = s.wait('cargo-hold', lambda j: j.get('state') == 'unknown' and '作业中断' in j.get('detail', ''), 290)
    assert hold['vehicle'] == 'V41' and hold['custody']['state'] == 'aboard' and hold.get('cargo_tag') == 1006
    verify_protection(s, 'cargo-hold', 'laden-failure')
    s.page.wait_for_timeout(1200)
    s.page.screenshot(path=s.t.folder / 'laden-failure.png')
    record(s, 'results', dict(pinned=dead, completed=success, protected=hold))
    assert not s.ui.errors, s.ui.errors


def parallel(s, hold=False):
    ids = s.import_orders(
        'two-exits',
        ['low-blue,搬运,,BP01,BP02,,高,', 'upper-yellow,搬运,,YP05,YP06,,中,', 'green,搬运,,GP01,GP02,,中,'],
    )
    s.wait(ids[0], lambda j: j.get('bay_pair') is not None, 135)
    a, b = map(s.job, ids[:2])
    assert a['bay_pair']['id'] == b['bay_pair']['id'] and a['bay_pair']['other'] == b['id']
    record(s, 'paired', dict(first=a, second=b))
    request = dict(operation='close_path', map_id=a['map_id'], path='BBR-BRED', confirm=True, defer=True)
    try:
        s.t.api('field/fleet/tasks', request)
    except ValueError as exc:
        assert exc.args[0] == 409 and '清场' in str(exc), exc
        assert not s.t.state()['deferred_path']
        record(s, 'closure-protected', dict(request=request, response=exc.args))
    else:
        raise AssertionError('已批准的并行出口不能被待封路申请冻结')
    s.page.wait_for_timeout(1200)
    s.page.screenshot(path=s.t.folder / 'paired.png')
    if hold:
        s.wait(ids[1], lambda j: j.get('state') == 'executing' and j.get('leg') == 1, 20)
        s.primary(ids[1], 'pause')
        s.wait(ids[1], lambda j: j.get('state') == 'paused', 20)
        a = s.wait(ids[0], lambda j: j.get('bay_stop') and j['state'] == 'awaiting_road', 230)
        assert not a['bay_pair'].get('released_ns') and a['custody']['holder'] == 'BP02'
        verify_protection(s, ids[0], 'unreleased')
        s.page.wait_for_timeout(2000)
        assert (
            s.job(ids[0])['state'] == 'awaiting_road'
            and len(s.job(ids[0])['wire_sends']) == len(a['legs']) - 2
        )
        record(s, 'waiting-exit', {key: s.job(key) for key in ids})
        s.page.screenshot(path=s.t.folder / 'blocked-return.png')
        return
    verify_pairs(s)


def resume_pair(s):
    prior = json.loads(
        next(s.t.folder.parent.parent.glob('run-*/**/waiting-exit.json')).read_text(encoding='utf8')
    )
    wait = s.wait('low-blue', lambda j: j.get('state') == 'awaiting_road', 30)
    assert wait['bay_stop'] == prior['low-blue']['bay_stop'] and not wait['bay_pair'].get('released_ns')
    for k in ('upper-yellow', 'green'):
        before = prior[k]
        now = s.wait(k, lambda j: j.get('state') in ('succeeded', 'paused', 'executing'), 40)
        assert now['grant'] == before['grant'] and now['received_ns'] == before['received_ns']
        if k == 'upper-yellow':
            assert now['segments'] == before['segments'] and now['state'] == 'paused'
            assert s.job('low-blue')['state'] == 'awaiting_road'
        if now['state'] == 'paused':
            s.primary(k, 'resume')
    verify_pairs(s)


def verify_pairs(s):
    ids = ['low-blue', 'upper-yellow', 'green']
    s.drain(ids, 620)
    final = {k: s.job(k) for k in ids}
    for k in ids[:2]:
        j = final[k]
        assert j['bay_stop']['ns'] <= j['bay_pair']['released_ns'] <= j['wire_sends'][-2]['begin_send_ns']
        assert len(j['wire_sends']) == len(j['legs']) and j['custody']['holder'] == j['spec']['target']
    record(s, 'results', final)
    s.page.wait_for_timeout(900)
    s.page.screenshot(path=s.t.folder / 'final.png')
    assert not s.ui.errors, s.ui.errors


def waiting_order(s, key, name, condition):
    from playwright.sync_api import expect

    queued = s.wait(key, lambda j: bool(j.get('onboard', {}).get('receipt')), 10)
    ticket = queued['onboard']
    assert queued['state'] == 'queued' and not any(queued.get(k) for k in ('grant', 'wire_sends', 'vehicle'))
    assert ticket['order']['vehicle'] == name and ticket['order']['condition'] == condition
    assert ticket['receipt']['state'] == 'waiting' and not ticket.get('grant')
    assert ticket['receipt']['order'] == ticket['order']
    row = s.page.locator(f'tr[data-order="{key}"]')
    expect(row).to_have_attribute('data-received', 'true', timeout=4500)
    expect(row).to_contain_text('已接单', timeout=4500)
    expect(row).to_contain_text(name, timeout=4500)
    record(s, key + '-waiting', queued)
    s.dump()
    return ticket


def automatic_energy(s):
    """Exactly the same automatic arrival with the closest truck fit or below the route reserve."""
    cfg = json.loads((s.t.folder.parent.parent / 'demo.json').read_text(encoding='utf8'))
    assert cfg.get('soc', []) in ([], ['V10=0.205']) and cfg['speed'] == 1.8
    assert not s.t.state()['tasks']
    s.import_orders('automatic', ['automatic,到站,,,BW01,,中,'])
    selected = s.wait('automatic', lambda j: bool(j.get('wire_sends')), 120)
    assert not selected['spec'].get('robot') and not selected.get('onboard')
    assert selected['start_soc'] >= selected['reserve_soc'] >= .20
    if cfg.get('soc'):
        assert selected['vehicle'] != 'V10'
        support = None
        until = time.monotonic() + 120
        while time.monotonic() < until:
            support = next((v for v in s.t.state()['tasks'] if v.get('energy') and v['spec']['robot'] == 'V10'), None)
            if support:
                break
            s.page.wait_for_timeout(400)
        assert support and support['kind'] == 'charge' and support['energy']['reason'] == 'forecast'
        assert support['energy']['deferred_for'] == 'automatic'
        assert support['energy']['soc'] <= .205
        s.wait(support['id'], lambda j: j['state'] == 'succeeded', 210)
    else:
        assert selected['vehicle'] == 'V10'
    s.drain(['automatic'], 180)
    record(s, 'automatic-actual', s.job('automatic'))
    s.page.screenshot(path=s.t.folder / 'selection.png')
    assert not s.ui.errors, s.ui.errors


def designated_queue(s, hold=False):
    assert not s.t.state()['tasks']
    s.import_orders('pinned', ['current,到站,V71,,GW05,,中,', 'other,到站,V41,,YW04,,中,'])
    for key in ('current', 'other'):
        s.wait(key, lambda j: j.get('state') == 'executing', 20)
    s.import_orders('later', ['later,返程,V71,,A71,,中,', 'withdraw,返程,V41,,A41,,中,'])
    ticket = waiting_order(s, 'later', 'V71', 'previous')
    waiting_order(s, 'withdraw', 'V41', 'previous')
    s.page.screenshot(path=s.t.folder / 'waiting.png')
    locked = s.job('later')
    rejected = []
    for delta in (dict(confirm=False), dict(revision=locked['revision']-1), dict(map_id=locked['map_id']+1),
                  dict(operation='reassign',new_robot='V1')):
        request = dict(id='later',operation='cancel',revision=locked['revision'],map_id=locked['map_id'],confirm=True)
        request.update(delta)
        try:
            s.t.api('field/fleet/tasks', request)
        except ValueError as exc:
            assert exc.args[0] == 409, exc
            rejected.append(dict(request=request, error=str(exc)))
        else:
            raise AssertionError('缺少确认、旧修订、错图或越色变更不应生效')
        after = s.job('later')
        assert after['revision'] == locked['revision'] and after['onboard'] == ticket
        assert not after.get('wire_sends') and not after.get('prior_onboard')
    record(s,'protected-edits',rejected)
    s.primary('withdraw', 'cancel')
    child = s.wait('withdraw', lambda j: j.get('state') == 'cancelled', 10)
    assert child['prior_onboard'][0]['withdrawn_ns'] and not child.get('wire_sends')
    assert s.job('current')['state'] == 'executing' and not s.job('later').get('grant')
    s.page.screenshot(path=s.t.folder / 'withdrawn.png')
    if hold:
        s.primary('current', 'pause')
        s.wait('current', lambda j: j.get('state') == 'paused', 15)
        assert not s.job('later').get('grant')
        return
    verify_waiting_release(s, ticket)


def verify_waiting_release(s, prior):
    s.drain(['current', 'other', 'later'], 290)
    a, b = s.job('current'), s.job('later')
    assert a['complete_ns'] <= b['onboard']['bound_ns'] <= b['wire_sends'][0]['begin_send_ns']
    assert prior['receipt'] == b['onboard']['receipt']
    assert prior['receipt']['task_id'] == b['wire_sends'][0]['task_id']
    assert not s.job('withdraw').get('wire_sends')
    record(s, 'later-finished', b)
    s.page.screenshot(path=s.t.folder / 'released.png')
    assert not s.ui.errors, s.ui.errors


def resume_waiting(s):
    ticket = waiting_order(s, 'later', 'V71', 'previous')
    old = json.loads((s.t.folder.parent.parent / 'run-0001/edge/later-waiting.json').read_text(encoding='utf8'))
    assert ticket['receipt'] == old['onboard']['receipt'] and ticket['session'] != old['onboard']['session']
    assert s.job('withdraw')['state'] == 'cancelled'
    s.wait('current', lambda j: j.get('state') == 'paused', 15)
    s.primary('current', 'resume')
    other = s.wait('other', lambda j: j.get('state') in ('paused', 'succeeded'), 15)
    if other['state'] == 'paused':
        s.primary('other', 'resume')
    verify_waiting_release(s, ticket)


def charge_waiting(s):
    initial = s.t.state()
    charge = next(j for j in initial['tasks'] if j.get('energy') and j['spec']['robot'] == 'V49')
    head = s.wait(charge['id'], lambda j: j.get('state') == 'charging' and j.get('power_rise_ns'), 120)
    s.import_orders('while-charging', ['while-charging,到站,V49,,YW04,,中,'])
    ticket = waiting_order(s, 'while-charging', 'V49', 'charge')
    assert head['power_rise_ns'] < ticket['received_ns'] and ticket['order']['predecessor'] == head['id']
    s.page.screenshot(path=s.t.folder / 'while-charging.png')
    s.drain(['while-charging'], 300)
    before, after = s.job(head['id']), s.job('while-charging')
    assert ticket['received_ns'] < before['power_off_ns'] < before['charge_exit_ns'] <= before['complete_ns']
    assert before['complete_ns'] <= after['onboard']['bound_ns'] <= after['wire_sends'][0]['begin_send_ns']
    assert ticket['receipt']['task_id'] == after['wire_sends'][0]['task_id']
    assert not s.ui.errors, s.ui.errors


def plugged_out(s):
    """The original designated job is submitted while every same-color charger is unavailable."""
    def set_plug(name, enabled):
        snap = s.t.state()
        assert snap['simulated'] and len(snap['vehicles']) == 100
        return s.t.api('field/fleet/tasks', dict(operation='set_charger', map_id=snap['active_map_id'],
                       revision=snap['traffic']['revision'], confirm=True, charger=name, available=enabled,
                       reason='核实恢复供电' if enabled else '本地隔离试验检修'))

    assert not s.t.state()['tasks']
    for n in range(1, 7):
        set_plug('YC%02d'%n, False)
    s.import_orders('outage', ['outage,到站,V49,,YW04,,中,'])
    ticket = waiting_order(s, 'outage', 'V49', 'charge')
    assert ticket['order']['anchor'] is None and not ticket['order']['predecessor']
    s.page.wait_for_timeout(2000)
    stalled = s.t.state()
    assert 'V49' in stalled['energy_wait'] and len(stalled['tasks']) == 1
    assert len(stalled['traffic']['chargers']) == 6 and not s.job('outage').get('wire_sends')
    s.page.screenshot(path=s.t.folder / 'waiting-for-plug.png')
    record(s, 'offline', dict(chargers=stalled['traffic']['chargers'], waiting=stalled['energy_wait']))
    set_plug('YC01', True)
    active = s.wait('outage', lambda j: j.get('onboard', {}).get('charging_parent'), 20)
    assert active['onboard']['receipt'] == ticket['receipt']
    assert not active.get('grant') and not active.get('wire_sends')
    s.drain(['outage'], 300)
    head = s.job(active['onboard']['charging_parent'])
    actual = s.job('outage')
    assert head['state'] == 'succeeded' and head['vehicle'] == 'V49'
    assert head['spec']['target'] == 'YC01' and ticket['received_ns'] < head['received_ns']
    assert head['complete_ns'] <= actual['wire_sends'][0]['begin_send_ns']
    assert ticket['receipt']['task_id'] == actual['wire_sends'][0]['task_id']
    for n in range(2, 7):
        set_plug('YC%02d'%n, True)
    record(s, 'outage-cleared', actual)
    assert not s.t.state()['traffic']['chargers'] and not s.ui.errors


def busy_then_charge(s, hold=False):
    """A pinned vehicle can finish its current move but must refuel before the next one."""
    assert not s.t.state()['tasks']
    s.import_orders('first', ['working,到站,V10,,BW01,,中,'])
    head = s.wait('working', lambda j: j['state'] == 'executing', 15)
    assert .20 < head['reserve_soc'] <= head['start_soc'] < .22
    s.import_orders('second', ['second,到站,V10,,BW02,,中,'])
    queued = s.wait('second', lambda j: j.get('onboard', {}).get('receipt') or j.get('wire_sends'), 150)
    record(s, 'first-receipt', queued)
    if queued.get('onboard', {}).get('order', {}).get('condition') == 'previous_charge':
        from playwright.sync_api import expect

        row = s.page.locator('tr[data-order="second"]')
        expect(row).to_have_attribute('data-received', 'true', timeout=4500)
        expect(row).to_contain_text('已接单 · 等前单和补能', timeout=4500)
        expect(row).to_contain_text('V10', timeout=4500)
    s.page.screenshot(path=s.t.folder / 'busy-low.png')
    if hold:
        linked = s.wait('second', lambda j: j.get('onboard', {}).get('charging_parent'), 100)
        energy_id = linked['onboard']['charging_parent']
        s.wait(energy_id, lambda j: j['state'] == 'charging' and j.get('power_rise_ns'), 120)
        linked = s.job('second')
        assert linked['onboard']['receipt'] == queued['onboard']['receipt'] and not linked.get('grant')
        record(s, 'at-plug', linked)
        s.page.screenshot(path=s.t.folder / 'at-plug.png')
        return
    finish_busy_low(s, queued)


def resume_busy_low(s):
    queued = json.loads((s.t.folder.parent.parent / 'run-0001/edge/at-plug.json').read_text(encoding='utf8'))
    old = queued['onboard']
    linked = waiting_order(s, 'second', 'V10', 'previous_charge')
    assert old['session'] != linked['session']
    assert all(linked[k] == old[k] for k in ('receipt', 'charging_parent', 'charge_grant', 'predecessor_grant'))
    finish_busy_low(s, queued)


def finish_busy_low(s, queued):
    s.drain(['working', 'second'], 340)
    before, after = s.job('working'), s.job('second')
    ticket = after['onboard']
    charge = s.job(ticket.get('charging_parent') or ticket['order']['predecessor'])
    record(s, 'complete', [before, charge, after])
    assert not s.ui.errors, s.ui.errors
    assert charge['kind'] == 'charge' and charge['state'] == 'succeeded'
    assert before['vehicle'] == charge['vehicle'] == after['vehicle'] == 'V10'
    assert ticket['received_ns'] < before['complete_ns'] <= charge['received_ns']
    assert ticket['order']['predecessor'] == before['id'] and ticket['order']['condition'] == 'previous_charge'
    assert ticket['order']['pinned'] and ticket['order']['origin'] == after['start'] == 'A10'
    assert charge['start'] == 'BW01' and charge['charged_soc'] >= .9
    assert charge['power_rise_ns'] < charge['power_off_ns'] <= charge['charge_exit_ns'] <= charge['complete_ns']
    assert charge['complete_ns'] <= ticket['bound_ns'] <= after['wire_sends'][0]['begin_send_ns']
    assert ticket['receipt']['task_id'] == after['wire_sends'][0]['task_id']
    assert queued['state'] == 'queued' and not queued.get('wire_sends') and not queued.get('grant')
    assert not after.get('prior_onboard')


def triple_queue(s):
    """Three delayed orders for the same working vehicle, all distinct and independently authorized."""
    assert not s.t.state()['tasks']
    s.import_orders('initial', ['start,到站,V10,,BW01,,中,'])
    head = s.wait('start', lambda j: j.get('state') == 'executing', 15)
    submitted = s.import_orders('queue', ['back2,返程,V10,,A10,,低,', 'out2,到站,V10,,BW01,,中,',
                                         'back1,返程,V10,,A10,,高,'])
    ids = ['back1', 'out2', 'back2']
    assert submitted == list(reversed(ids))
    tickets = [waiting_order(s, key, 'V10', 'previous') for key in ids]
    assert len({t['receipt']['task_id'] for t in tickets}) == 3
    assert s.job('start')['state'] == 'executing' and tickets[0]['order']['predecessor'] == head['id']
    for a,b in zip(tickets,tickets[1:]):
        assert b['order']['anchor'] == a['receipt']['task_id'] and b['queued_after'] == a['order']['request']
        assert b['order']['predecessor'] == a['order']['job']
        assert b['order']['origin'] == a['order']['target'] and b['required'] > a['required']
        assert b['prior_observed_ns'] == a['received_ns'] <= b['intent_ns']
    s.page.screenshot(path=s.t.folder/'three-waiting.png')
    s.drain(['start', *ids],220)
    jobs=[s.job(k) for k in ('start',*ids)]
    assert len({j['grant'] for j in jobs}) == 4
    for a,b,t in zip(jobs,jobs[1:],tickets):
        assert b['onboard']['receipt']==t['receipt'] and not b.get('prior_onboard')
        assert a['complete_ns']<=b['onboard']['bound_ns']<=b['wire_sends'][0]['begin_send_ns']
        assert b['wire_sends'][0]['task_id']==t['receipt']['task_id']
        assert a['vehicle']==b['vehicle']=='V10' and b['start']==a['spec']['target']
    record(s,'executed',jobs)
    s.page.screenshot(path=s.t.folder/'four-finished.png')
    assert not s.ui.errors, s.ui.errors


def cancel_waiting_parent(s):
    """Cancel on the first safe stop after the waiting order has been received."""
    assert not s.t.state()['tasks']
    s.import_orders('start', ['going,到站,V71,,GW04,,中,'])
    head = s.wait('going', lambda j: j.get('state')=='executing',20)
    s.import_orders('back', ['home,返程,V71,,A71,,中,'])
    old = waiting_order(s, 'home', 'V71', 'previous')
    assert old['order']['predecessor'] == head['id']
    s.page.screenshot(path=s.t.folder/'before-cut.png')
    s.adjust('going','cancel_at_stop')
    prior = s.wait('going', lambda j: j.get('state')=='cancelled',90)
    stopped = prior['interruptions'][0]
    assert stopped['operation']=='cancel_at_stop' and stopped['station']!='GW04'
    assert 6 in stopped['states'] and all(v in (4,6) for v in stopped['states'])
    done = s.wait('home', lambda j: j.get('state')=='succeeded',220)
    withdrawn = done['prior_onboard'][0]
    assert withdrawn['receipt']==old['receipt'] and not withdrawn.get('grant')
    assert stopped['parked_ns'] <= withdrawn['withdrawn_ns'] <= done['wire_sends'][0]['begin_send_ns']
    assert done['vehicle']=='V71' and done['start']==stopped['station']
    assert all(w['task_id']!=old['receipt']['task_id'] for w in done['wire_sends'])
    assert done['received_ns'] < stopped['issued_ns']
    record(s,'retired-waiting',dict(head=prior,child=done))
    s.page.screenshot(path=s.t.folder/'returned.png')
    assert not s.ui.errors, s.ui.errors


SCENARIOS = {
    'cancel-waiting-parent': cancel_waiting_parent,
    'busy-low': busy_then_charge,
    'busy-low-hold': lambda s: busy_then_charge(s, hold=True),
    'busy-low-resume': resume_busy_low,
    'triple-queue': triple_queue,
    'plug-outage': plugged_out,
    'auto-power': automatic_energy,
    'designated-queue': designated_queue,
    'hold-queue': lambda s: designated_queue(s, hold=True),
    'resume-queue': resume_waiting,
    'charge-waiting': charge_waiting,
    'timed-energy': timed_energy,
    'working-queue': working_queue,
    'pickup-cas': lambda s: pickup_recovery(s, primary=True),
    'junction-rush': lambda s: junction(s, 'rush'),
    'junction-equal': lambda s: junction(s, 'equal'),
    'junction-aged': lambda s: junction(s, 'aged'),
    'parallel': parallel,
    'hold-pair': lambda s: parallel(s, hold=True),
    'resume-pair': resume_pair,
    'verify-pairs': verify_pairs,
    'unavailable': unavailable,
    'sample': first_orders,
    'burst': burst,
    'cycle': cycle,
    'mixed': mixed,
    'incident': incident,
    'finish-incident': finish_incident,
    'restore': restore,
    'deviations': deviations,
    'stores': stores,
    'production': production,
    'staged': staged,
}
