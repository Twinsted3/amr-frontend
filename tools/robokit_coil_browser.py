"""Drive real Edge controls on a verified local deployment. No remote server arguments."""
import argparse
import json
import sqlite3
import time
from pathlib import Path

from playwright.sync_api import sync_playwright
from robokit_trial import Trial
from robokit_coil_scenarios import (
    SCENARIOS,
    waiting_order,
    finish_variety,
    pickup_recovery,
    peak_power,
    store_sharing,
    traffic,
    variety,
)
from robokit_orders_browser import FleetPage
from robokit_local import read, latest, check_settings

OBSERVE = """
() => {
 const events = window.amrTiming = [], seen = new Set();
 addEventListener('amr-submit',ev=>events.push({event:'submitted',ids:ev.detail,ms:performance.now()}));
 addEventListener('submit',ev=>{
    if(ev.target.id==='rk-order')events.push({event:'form',ids:[document.querySelector('#rk-id').value.trim()],ms:performance.now()});
 },true);
 const table = document.querySelector('#rk-jobs') || document.querySelector('#cas-task-table');
 new MutationObserver(()=>{
    for(const tr of table.querySelectorAll('tr[data-order]')){
       const id=tr.dataset.order, state=(tr.querySelector('[data-state]')?.parentElement||tr.cells[3]).innerText, key=id+'|'+state+'|'+tr.dataset.received;
       if(seen.has(key))continue;
       seen.add(key);
       const row={event:'shown',id,state,vehicle:tr.querySelector('.cas-task-car')?.textContent.split(' ')[0] || tr.cells[1].textContent,received:tr.dataset.received==='true',ms:performance.now()};
       events.push(row);
       requestAnimationFrame(()=>requestAnimationFrame(()=>row.afterPaint=performance.now()));
    }
 }).observe(table,{childList:true,subtree:true});
}
"""


def calibrate(page, count=16):
    # Same host, no inferred relationship between browser and Python origins.
    samples = []
    for _ in range(count):
        a = time.perf_counter_ns()
        stamp = page.evaluate('performance.now()')
        b = time.perf_counter_ns()
        samples.append([a, stamp, b])
    left, right = max(a - ms * 1e6 for a, ms, b in samples), min(b - ms * 1e6 for a, ms, b in samples)
    return dict(
        samples=samples,
        offset_ns=round((left + right) / 2),
        uncertainty_ns=round(abs(right - left) / 2) + 200000,
        wall_ns=time.time_ns(),
    )


def local(root, folder):
    run = latest(root)
    c = read(run / 'ready.json')
    settings = check_settings(read(root / 'demo.json'))
    assert c['port'] == settings['http'] and not (run / 'stopped.json').exists()
    t = Trial.__new__(Trial)
    t.folder = folder
    t.url = f"http://127.0.0.1:{c['port']}"
    h = t.api('health')
    if h['pid'] != c['server'] or not t.state().get('simulated'):
        raise ValueError('本地服务身份不符')
    t.db = root / 'runtime.db'
    return t


def verify_returns(jobs):
    """Reconcile original labels through either a direct return or a verified second truck."""
    modes = {}
    for k in ('blue', 'yellow', 'green'):
        a, b = jobs[k], jobs[k + '-back']
        source, target, tag = a['stock_moves'][0]
        assert a['state'] == b['state'] == 'succeeded' and a['map_id'] == b['map_id']
        assert tag and a['cargo_tag'] == b['cargo_tag'] == tag
        assert b['stock_after'] == [a['id']] and b['stock_moves'] == [[target, source, tag]]
        assert a['custody']['holder'] == target and b['custody']['holder'] == source
        if a['vehicle'] == b['vehicle']:
            proof = b['from_clearance']
            assert a['successor'] == b['id'] and a['custody']['cleared'] == b['start']
            assert proof['grant'] == a['grant'] and proof['job'] == a['id']
            assert proof['verified_ns'] <= b['wire_sends'][0]['begin_send_ns']
            modes[k] = 'direct'
        else:
            stage, gate = b['material_stage'], b['approach_receipt']
            release = stage['release']
            for proof in (stage, release):
                assert proof['job'] == a['id'] and proof['grant'] == a['grant']
                assert proof['map_id'] == a['map_id'] and proof['tag'] == tag and proof['vehicle'] == a['vehicle']
            assert stage['assigned'] == gate['vehicle'] == b['vehicle']
            assert stage['authority'] == gate['grant'] == b['grant']
            assert release['station'] == target and stage['source'] == target
            assert release['verified_ns'] <= stage['rechecked_ns'] <= gate['released_ns']
            onward = next(w for w in b['wire_sends'] if w['grant'] == gate['grant'] and w['leg'] == 1)
            assert gate['stopped_ns'] <= gate['released_ns'] <= onward['begin_send_ns']
            if b.get('garage_pass'):
                prior = b['garage_pass']
                assert prior['receipt']['grant'] == b['wire_sends'][0]['grant'] != gate['grant']
                assert prior['receipt']['stopped_ns'] <= prior['checked_ns'] <= b['wire_sends'][1]['begin_send_ns']
                assert prior['delivery']['verified_ns'] >= a['complete_ns']
                assert b['wire_sends'][1]['leg'] == 0 and b['wire_sends'][1]['grant'] == gate['grant']
            first = b['dock_steps'][0]
            assert b['legs'][0][-1][1] == gate['station'] == first['goal']
            assert first['stage'] == 'approach' and first['motion'] == 'staging'
            modes[k] = 'staged'
    assert 'direct' in modes.values()
    return modes


class Session:
    def __init__(self, t, page, *, prompt=None):
        self.t = t
        self.ui = FleetPage(t, page, prompt=prompt)
        self.page = page
        self.clocks = []
        self.samples = []
        self.network_errors = []
        page.on(
            'requestfailed',
            lambda r: self.network_errors.append(
                dict(ns=time.perf_counter_ns(), method=r.method, url=r.url, reason=r.failure)
            ),
        )
        self.db = sqlite3.connect(t.db.resolve().as_uri() + '?mode=ro', uri=True)

    def begin(self, cas=False):
        if cas:
            self.page.goto(self.t.url + '/tasks')
            self.page.locator('#cas-task-import').wait_for()
        else:
            self.ui.open()
        self.page.evaluate(OBSERVE)
        self.clocks.append(calibrate(self.page))
        self.dump()

    def dump(self):
        data = dict(
            events=self.page.evaluate('window.amrTiming'),
            network_errors=self.network_errors,
            calibrations=self.clocks,
            requests=self.ui.evidence,
            errors=self.ui.errors,
            states=self.samples,
        )
        path = self.t.folder / 'browser.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf8')
        tmp.replace(path)

    def fill(self, order):
        ui = self.ui
        ui.enter(order['id'], order.get('type', 'move'), order.get('robot', ''), order['target'])
        # The real form retains the last priority between additions to the basket.
        ui.select('priority', str(order.get('priority', 0)))
        for name, value in [('pickup', 'pick'), ('exit', 'exit')]:
            if name in order:
                ui.select(value, str(order[name]))
        if 'wait_s' in order:
            ui.item('wait').fill(str(order['wait_s']))

    def send(self, *orders):
        self.clocks.append(calibrate(self.page))
        for o in orders:
            self.fill(o)
            if len(orders) > 1:
                self.ui.click('basket')
        with self.page.expect_response(
            lambda r: r.request.method == 'POST' and r.url.endswith('/api/field/fleet/tasks')
        ) as response:
            self.ui.click('submit' if len(orders) == 1 else 'submit-batch')
        self.dump()
        assert response.value.ok, response.value.text()
        print('已提交', [o['id'] for o in orders], flush=True)

    def job(self, key):
        row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def wait(self, key, check, seconds=150):
        end = time.monotonic() + seconds
        prev = None
        while time.monotonic() < end:
            j = self.job(key)
            brief = [key, j.get('state'), j.get('vehicle'), j.get('leg'), j.get('detail')]
            if brief != prev:
                prev = brief
                print(brief, flush=True)
                self.samples.append(dict(ns=time.perf_counter_ns(), values=brief))
                self.dump()
            if check(j):
                return j
            self.page.wait_for_timeout(80)
        raise TimeoutError(str(prev))

    def cs1(self):
        p = self.page
        prior = {j['id'] for j in self.t.state()['tasks']}
        assert all(j['state'] == 'succeeded' and j['kind'] == 'move' for j in self.t.state()['tasks'])
        p.locator('#cas-task-new').click()
        p.locator('#cas-task-path-form[aria-busy=false]').wait_for()

        def field(k):
            return p.locator('#cas-task-form [name="' + k + '"]')

        field('pathName').fill('CS1-隔离复核')
        assert not field('startStation').locator('[value=B1]').count()
        assert not field('endStation').locator('[value=B2]').count()
        assert not field('endPoint').locator('[value=X]').count()
        field('startStation').select_option('P')
        field('endStation').select_option('X')
        assert field('assigned').input_value() == '' and field('endPoint').input_value() == ''
        p.screenshot(path=self.t.folder / 'corrected.png')
        p.locator('#cas-task-save').click()
        row = p.locator('#cas-task-table tbody tr').filter(has_text='CS1-隔离复核')
        row.wait_for()
        assert {j['id'] for j in self.t.state()['tasks']} == prior
        p.screenshot(path=self.t.folder / 'draft.png')
        self.clocks.append(calibrate(p))
        with p.expect_response(lambda r: r.url.endswith('/api/field/execute-record')) as res:
            row.locator('[data-cas-action=execute]').click()
        assert res.value.ok, res.value.text()
        key = res.value.json()['id']
        self.wait(key, lambda j: j.get('state') == 'succeeded', 150)
        j = self.job(key)
        assert (
            j['auto_park'] and j['custody']['holder'] == 'X' and j['custody']['cleared'] == j['spec']['exit']
        )
        p.wait_for_timeout(1000)
        row.locator('[data-cas-action=view]').click()
        p.screenshot(path=self.t.folder / 'complete.png')
        assert not self.ui.errors, self.ui.errors

    def cas(self, case):
        page = self.page

        def field(name):
            return page.locator('#cas-task-form [name="' + name + '"]')

        def control(name):
            return page.locator('#cas-task-' + name)

        control('new').click()
        page.locator('#cas-task-path-form[aria-busy=false]').wait_for()
        field('pathName').fill('铁芯机座配送')
        field('startStation').select_option('BP09')
        field('endStation').select_option('BP10')
        assert field('startOperation').input_value() == 'pickup'
        assert field('endOperation').input_value() == 'dropoff'
        assert field('endPoint').input_value() == '' and field('assigned').input_value() == ''
        assert field('endStation').locator('[value="YP02"]').count() == 0
        assert field('startStation').locator('[value="BLOW"]').count() == 0
        assert field('endPoint').locator('[value="BP02"]').count() == 0
        page.screenshot(path=self.t.folder / 'form.png')
        with page.expect_response(lambda r: r.url.endswith('/api/field/execute-record')) as call:
            control('save-run').click()
        assert call.value.ok, call.value.text()
        key = call.value.json()['id']
        self.dump()
        self.wait(key, lambda j: j.get('state') == 'executing', 30)
        control('import').click()
        with page.expect_download() as result:
            control('template').click()
        template = self.t.folder / 'template.csv'
        result.value.save_as(template)
        csv = self.t.folder / 'trial.csv'
        header = template.read_text(encoding='utf-8-sig').splitlines()[0]
        csv.write_text(
            header
            + '\n'
            + '\n'.join(
                [
                    'yellow-1,搬运,,YP01,YP02,,中,',
                    'green-1,搬运,,GP01,GP02,,高,',
                    'yellow-w,待命,,,YW02,,低,10',
                    'repeat,到站,,,YW03,,中,',
                    'repeat,返程,,,GW02,,中,',
                    'wrong,到站,V3,,GW04,,中,',
                    'wrong-point,搬运,,BLOW,BP02,,中,',
                    'invalid,到站,,,K404,,中,',
                ]
            )
            + '\n',
            encoding='utf-8-sig',
        )

        def preview():
            page.locator('#cas-task-file:enabled').wait_for()
            with page.expect_response(lambda r: r.url.endswith('/api/field/preview-csv')) as response:
                control('file').set_input_files(csv)
            assert response.value.ok, response.value.text()
            page.locator('#cas-task-preview tbody tr').first.wait_for()
            return response.value.json()

        before = preview()
        assert [x['status'] for x in before['rows']] == ['ready'] * 3 + ['invalid'] * 5, before
        assert not self.job('yellow-1')
        page.screenshot(path=self.t.folder / 'preview.png')
        self.clocks.append(calibrate(page))
        with page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as response:
            control('submit-batch').click()
        assert response.value.ok, response.value.text()
        self.dump()
        page.locator('#cas-task-preview [data-status=submitted]').first.wait_for()
        after = preview()
        assert [x['status'] for x in after['rows']] == ['existing'] * 3 + ['invalid'] * 5, after
        (self.t.folder / 'preview.json').write_text(
            json.dumps([before, after], ensure_ascii=False, indent=2), encoding='utf8'
        )
        page.screenshot(path=self.t.folder / 'retry.png')
        control('batch-dialog').locator('button[data-cas-close]').last.click()
        page.wait_for_timeout(2600)
        page.screenshot(path=self.t.folder / 'fleet.png')
        self.dump()
        for job in [key, 'green-1', 'yellow-1', 'yellow-w']:
            self.wait(job, lambda j: j.get('state') in ('succeeded', 'failed', 'cancelled', 'rejected'), 440)
        page.wait_for_timeout(2000)
        page.screenshot(path=self.t.folder / 'finished.png')
        assert not self.ui.errors, self.ui.errors

    def import_orders(self, name, rows, *, invalid=(), source=None):
        page = self.page

        def ctl(key):
            return page.locator('#cas-task-' + key)

        if len(rows) > int(ctl('size').input_value()):
            ctl('size').select_option(str(next(k for k in (20, 50, 100) if k >= len(rows))))
        csv = source or self.t.folder / (name + '.csv')
        if not source:
            csv.write_text('单号,任务类型,车辆,取货点,目标点,停靠点,优先级,待命秒数\n' + '\n'.join(rows) + '\n', encoding='utf-8-sig')
        ctl('import').click()
        with page.expect_response(lambda r: r.url.endswith('/api/field/preview-csv')) as response:
            ctl('file').set_input_files(csv)
        assert response.value.ok, response.value.text()
        preview = response.value.json()['rows']
        (self.t.folder / (name + '-preview.json')).write_text(
            json.dumps(preview, ensure_ascii=False), encoding='utf8'
        )
        assert len(preview) == len(rows) and all(
            x['status'] == ('invalid' if x['id'] in invalid else 'ready') for x in preview
        ), preview
        self.clocks.append(calibrate(page))
        with page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as response:
            ctl('submit-batch').click()
        assert response.value.ok, response.value.text()
        page.locator('#cas-task-preview [data-status=submitted]').first.wait_for()
        ctl('batch-dialog').locator('button[data-cas-close]').last.click()
        print(name, '已提交', len(rows) - len(invalid), '预览行', len(rows), flush=True)
        self.dump()
        return [r['order']['id'] for r in preview if r['status'] == 'ready']

    def primary(self, key, op):
        page = self.page
        row = page.locator('#cas-task-table tr[data-order="' + key + '"]')
        with page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as res:
            row.locator('[data-cas-action="' + op + '"]').click()
            if op == 'cancel':
                page.locator('#cas-task-confirm-button').click()
        assert res.value.ok, res.value.text()
        self.dump()

    def adjust(self, key, method, value=None):
        page = self.page
        row = page.locator('#cas-task-table tr[data-order="' + key + '"]')
        row.locator('[data-cas-action=view]').click()
        page.locator('#cas-task-adjust-operation').select_option(method)
        if value:
            page.locator('#cas-task-adjust-value').select_option(value)
        page.screenshot(path=self.t.folder / (key + '-' + method + '.png'))
        with page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as res:
            page.locator('#cas-task-adjust-apply').click()
        assert res.value.ok, res.value.text()
        self.dump()
        page.locator('#cas-task-detail-dialog').wait_for(state='hidden')

    def changes(self):
        self.import_orders('run', ['early,到站,V1,,BW01,,中,', 'withdraw,到站,V71,,GW01,,中,'])
        self.wait('early', lambda j: j.get('state') == 'executing', 15)
        self.primary('early', 'pause')
        self.wait('early', lambda j: j['state'] == 'paused', 10)
        self.page.wait_for_timeout(700)
        self.adjust('withdraw', 'cancel_at_stop')
        self.import_orders(
            'waiting', ['hold,到站,V1,,BW02,,低,', 'amend,到站,V1,,BW03,,中,', 'cancel,到站,V1,,BW04,,中,']
        )
        self.page.wait_for_timeout(1100)
        self.adjust('hold', 'priority', '100')
        self.page.wait_for_timeout(700)
        self.adjust('hold', 'expedite')
        self.page.wait_for_timeout(700)
        self.adjust('amend', 'replace', 'BW04')
        self.page.wait_for_timeout(700)
        self.adjust('amend', 'reassign', 'V40')
        self.primary('cancel', 'cancel')
        self.adjust('early', 'replace', 'BW05')
        self.wait('early', lambda j: j.get('state') == 'paused' and j.get('cut'), 15)
        self.page.wait_for_timeout(800)
        self.primary('early', 'resume')
        self.wait('withdraw', lambda j: j.get('state') == 'cancelled', 45)
        self.drain(['hold', 'early', 'amend'], 390)
        assert self.job('cancel')['state'] == 'cancelled' and not self.job('cancel').get('wire_sends')
        assert self.job('amend')['vehicle'] == 'V40' and len(self.job('amend')['changes']) == 2
        assert self.job('early')['changes'][0]['parked'] and self.job('early')['spec']['target'] == 'BW05'
        assert self.job('hold')['priority'] == 100
        self.page.wait_for_timeout(1000)
        self.page.screenshot(path=self.t.folder / 'changes.png')
        assert not self.ui.errors, self.ui.errors

    def full(self):
        # The initial order numbers and membership are fixed before dispatch.
        positions = {
            'B': [10, 20, 30, 40, 1, 3, 5, 7],
            'Y': [50, 60, 70, 41, 43, 45],
            'G': [80, 90, 100, 71, 72, 73],
        }
        mapping = {
            f'V{n}': f'{color}W{i:02}' for color, nums in positions.items() for i, n in enumerate(nums, 1)
        }
        rows = [f'fill-{n},到站,{n},,{target},,中,' for n, target in mapping.items()]
        ids = self.import_orders('occupy', rows)
        self.drain(ids, 420)
        v = self.t.state()['vehicles']
        assert all(v[n]['station'] == dst and v[n]['stopped'] for n, dst in mapping.items())
        (self.t.folder / 'twenty.json').write_text(json.dumps(v, ensure_ascii=False), encoding='utf8')
        swap = []
        for members in [[10, 20], [50, 70, 60], [80, 100, 90]]:
            for car, next_car in zip(members, members[1:] + members[:1]):
                swap.append(f'swap-{car},到站,V{car},,{mapping["V"+str(next_car)]},,中,')
        ids = self.import_orders('rotate', swap)
        self.page.wait_for_timeout(1600)
        self.page.screenshot(path=self.t.folder / 'cycles.png')
        self.drain(ids, 520)
        ids = self.import_orders('overflow', ['full-load,搬运,,BP01,BP02,,中,'])
        self.drain(ids, 410)
        order = self.job('full-load')
        assert order['auto_park'] and order['spec']['exit'] == 'A' + order['vehicle'][1:]
        occupant = next(k for k, v in self.t.state()['vehicles'].items() if v['station'] == 'YW01')
        ids = self.import_orders('vacate', ['need-slot,到站,V51,,YW01,,高,'])
        self.drain(ids, 180)
        v = self.t.state()['vehicles']
        assert v[occupant]['station'] == 'A' + occupant[1:] and v['V51']['station'] == 'YW01'
        self.page.wait_for_timeout(700)
        self.page.screenshot(path=self.t.folder / 'drained.png')
        assert not self.ui.errors, self.ui.errors

    def follow(self):
        self.page.locator('#rk-traffic > summary').click()

        def change(closed):
            self.ui.select('road', 'BL0-BL1')
            with self.page.expect_response(
                lambda r: r.url.endswith('/api/field/fleet/tasks'), timeout=90000
            ) as res:
                self.ui.click('close-road' if closed else 'open-road')
            assert res.value.ok, res.value.text()
            assert ('BL0-BL1' in self.t.state()['closed_paths']) is closed

        change(True)
        self.send(dict(id='lead', robot='V1', target='BW01'))
        self.wait('lead', lambda j: j.get('progress', []).count(4) >= 5, 80)
        self.send(dict(id='following', robot='V3', target='BW02'))
        self.page.wait_for_timeout(1100)
        self.page.screenshot(path=self.t.folder / 'follow.png')
        self.drain(['lead', 'following'])
        self.page.wait_for_timeout(1200)
        change(False)
        a, b = self.job('lead'), self.job('following')
        assert a['road_releases'] and b['wire_sends'][0]['output_ns'] < a['complete_ns']
        assert b['gate'] and b.get('crossing_ns')
        assert not self.ui.errors, self.ui.errors

    def passing(self):
        ids = self.import_orders('prepare', ['east-start,到站,V71,,GW05,,中,', 'west-start,到站,V72,,GW04,,中,'])
        self.drain(ids)
        self.import_orders('to-west', ['west,到站,V72,,GW06,,中,'])
        self.wait('west', lambda j: j.get('state') == 'executing', 15)
        # Feeders differ by two 6.6 m links. Launch the shorter side later.
        self.page.wait_for_timeout(5900)
        self.import_orders('to-east', ['east,返程,V71,,A71,,中,'])
        self.page.wait_for_timeout(1200)
        self.page.screenshot(path=self.t.folder / 'parallel.png')
        self.drain(['west', 'east'])
        for target, part in [('west', ['GWD', 'GWC', 'GWB', 'GWA']), ('east', ['GEA', 'GEB', 'GEC', 'GED'])]:
            job = self.job(target)
            assert [b for leg in job['legs'] for a, b in leg if b in part] == part
        assert not self.ui.errors, self.ui.errors

    def flow(self):
        ids = self.import_orders(
            'first',
            [
                'blue,搬运,,BP09,BP10,,高,',
                'yellow,搬运,,YP01,YP02,,中,',
                'green,搬运,,GP01,GP02,,中,',
                'same-load,搬运,,BP09,BP04,,低,',
            ],
            invalid=('same-load',),
        )
        assert not self.job('same-load')
        self.wait('blue', lambda j: j.get('state') == 'executing', 25)
        ids += self.import_orders(
            'reverse',
            ['blue-back,搬运,,BP10,BP09,,高,', 'yellow-back,搬运,,YP02,YP01,,中,', 'green-back,搬运,,GP02,GP01,,中,'],
        )
        self.page.wait_for_timeout(1500)
        self.page.screenshot(path=self.t.folder / 'dependent.png')
        waiting_order(self, 'green-back', 'V71', 'delivery')
        self.drain(ids, 840)
        result = {k: self.job(k) for k in ids}
        modes = verify_returns(result)
        (self.t.folder / 'returns.json').write_text(
            json.dumps(dict(modes=modes, jobs=result), ensure_ascii=False, indent=2), encoding='utf8'
        )
        self.page.wait_for_timeout(1000)
        self.page.screenshot(path=self.t.folder / 'done.png')
        assert not self.ui.errors, self.ui.errors

    def drain(self, ids, seconds=240):
        deadline = time.monotonic() + seconds
        prev = None
        while time.monotonic() < deadline:
            states = [self.job(k).get('state') for k in ids]
            finished = states.count('succeeded')
            if prev != finished:
                self.samples.append(dict(ns=time.perf_counter_ns(), ids=ids, states=states))
                prev = finished
            if finished == len(ids):
                self.dump()
                return
            if set(states) & {'cancelled', 'failed', 'rejected'}:
                break
            self.page.wait_for_timeout(300)
        raise TimeoutError([(k, self.job(k).get('state'), self.job(k).get('detail')) for k in ids])

    def waves(self):
        # Coverage trial. Bind each vehicle twice so a silent or stuck car cannot be hidden by load balancing.
        for col in range(10, 0, -1):
            for returning in (False, True):
                rows = []
                name = f'group-{col:02}-{int(returning)}'
                for row in range(10):
                    color = 'BBBBYYYGGG'[row]
                    slot = row - {'B': 0, 'Y': 4, 'G': 7}[color] + 1
                    n = 10 * row + col
                    kind = '返程' if returning else '到站'
                    target = f'A{n}' if returning else f'{color}W{slot:02}'
                    rows.append(f'{name}-{n},{kind},V{n},,{target},,中,')
                ids = self.import_orders(name, rows)
                self.page.wait_for_timeout(1600)
                self.dump()
                if col in (10, 5, 1) and not returning:
                    self.page.screenshot(path=self.t.folder / (name + '.png'))
                self.drain(ids)
        assert not self.ui.errors, self.ui.errors
        self.page.wait_for_timeout(1500)
        self.page.screenshot(path=self.t.folder / 'finished.png')

    def energy(self, seconds=160):
        for i in range(3):
            for returning in (False, True):
                orders = []
                for color, n, slot in [('B', 1, 5), ('Y', 41, 4), ('G', 71, 4)]:
                    orders.append(
                        dict(
                            id=f'service-{color}-{i}-{int(returning)}',
                            robot=f'V{n}',
                            type='return' if returning else 'move',
                            target=f'A{n}' if returning else f'{color}W{slot:02}',
                        )
                    )
                self.send(*orders)
                for order in orders:
                    self.wait(order['id'], lambda j: j.get('state') == 'succeeded', seconds)
        self.page.wait_for_timeout(1200)
        self.page.screenshot(path=self.t.folder / 'energy.png')
        assert not self.ui.errors, self.ui.errors

    def forecast(self):
        self.send(
            dict(id='before-work', robot='V49', target='YW04'),
            dict(id='learn-consumption', robot='V79', target='GW01'),
            dict(id='blue-service', robot='V10', target='BW01'),
        )
        waiting_order(self, 'before-work', 'V49', 'charge')
        self.page.screenshot(path=self.t.folder / 'order-before-charge.png')
        self.wait('learn-consumption', lambda j: j.get('state') == 'succeeded', 130)
        self.page.wait_for_timeout(2000)
        self.page.screenshot(path=self.t.folder / 'charge-prior.png')
        self.drain(['blue-service', 'before-work'], 250)
        extra = {x['spec']['robot']: x for x in self.t.state()['tasks'] if x.get('energy')}
        assert extra['V49']['energy']['reason'] == 'forecast'
        assert extra['V79']['energy']['reason'] == 'idle_forecast'
        for k, entry in extra.items():
            self.wait(entry['id'], lambda j: j.get('state') == 'succeeded', 180)
        assert (
            self.job(extra['V49']['id'])['charge_exit_ns']
            < self.job('before-work')['wire_sends'][0]['output_ns']
        )
        self.page.screenshot(path=self.t.folder / 'charge-complete.png')
        assert not self.ui.errors, self.ui.errors

    def operations(self):
        self.send(
            dict(id='failover', target='BW01'),
            dict(id='opportunity', robot='V49', target='YW04'),
            dict(id='interrupted', robot='V80', target='GW04'),
        )
        self.wait('opportunity', lambda j: j.get('state') == 'executing', 15)
        with self.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as res:
            self.ui.action('opportunity', 'insert_charge')
        assert res.value.ok, res.value.text()
        self.send(dict(id='urgent', robot='V80', target='GW01', priority=100))
        with self.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as res:
            self.ui.action('interrupted', 'interpose')
        assert res.value.ok, res.value.text()
        self.page.wait_for_timeout(1200)
        self.page.screenshot(path=self.t.folder / 'operations.png')
        for key in ['failover', 'urgent', 'interrupted', 'opportunity']:
            self.wait(key, lambda j: j.get('state') == 'succeeded', 240)
        assert len(self.job('failover').get('retired', [])) == 1
        for k in ['opportunity', 'interrupted']:
            proof = self.job(k)['interruptions'][0]
            assert (proof.get('parked_ns') or proof['prefix_verified_ns']) < proof['release_ns']
            assert self.job(proof['ticket'])['state'] == 'succeeded'
        self.page.wait_for_timeout(780)
        self.page.screenshot(path=self.t.folder / 'resumed.png')
        assert not self.ui.errors, self.ui.errors

    def bid_trial(self, case):
        closed = {'detour-cargo': ['B-X'], 'isolated-cargo': ['B-X', 'B-ALT'], 'blocked-cargo': ['X-C']}.get(
            case, []
        )

        def switch(road, close):
            self.ui.select('road', road)
            with self.page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as r:
                self.ui.click('close-road' if close else 'open-road')
            assert r.value.ok, r.value.text()
            assert (road in self.t.state()['closed_paths']) is close

        if case == 'recover-blocked':
            assert self.t.state()['closed_paths'] == ['X-C']
            self.wait('running', lambda j: j['state'] == 'succeeded', 40)
            assert self.job('late')['state'] == 'queued' and not self.job('late').get('wire_sends')
            self.page.locator('#rk-traffic > summary').click()
            self.ui.capture('blocked')
            switch('X-C', False)
            self.drain(['running', 'late'], 180)
            self.page.wait_for_timeout(1000)
            self.ui.capture('after')
            assert self.job('late')['custody']['holder'] == 'D'
            assert not self.ui.errors, self.ui.errors
            return
        if case.startswith('position-'):
            settings = read(self.t.folder.parent.parent / 'demo.json')
            state = self.t.state()
            if (
                settings.get('scenario') != 'pair'
                or settings.get('pair_distance') != 6.6
                or state.get('active_map_name') != 'continuation'
                or not state['simulated']
                or set(state['vehicles']) != {'V1', 'V2'}
                or state['tasks']
                or any(
                    not v['online'] or not v['owned'] or not v['stopped'] for v in state['vehicles'].values()
                )
            ):
                raise ValueError('位置对照仅用于空白 6.6 米双车隔离场景')
            station = 'SIDE' if case == 'position-near-cargo' else 'A2'
            result = self.t.command('locate', 'V2', station=station, angle=0, map_id=state['active_map_id'])
            from robokit_trial import wait

            wait(lambda: self.t.state()['vehicles']['V2']['station'] == station)
            (self.t.folder / 'placement.json').write_text(
                json.dumps(dict(result=result, vehicles=self.t.state()['vehicles']), ensure_ascii=False),
                encoding='utf8',
            )
        if closed:
            self.page.locator('#rk-traffic > summary').click()
            for road in closed:
                switch(road, True)
        self.send(dict(id='running', robot='V1', target='B'))
        self.wait('running', lambda j: j.get('state') == 'executing', 20)
        remaining = 12 if case.startswith('position-') else 40 if case.startswith('long') else 5
        while True:
            state = self.t.state()
            x = state['vehicles']['V1']['pose'][0]
            seconds = (12.0 - x) / 1.8
            if seconds < remaining + 0.20:
                break
            self.page.wait_for_timeout(min(300, max(30, round((seconds - remaining - 0.12) * 800))))
        assert abs(seconds - remaining) < 0.5
        (self.t.folder / 'before-second.json').write_text(
            json.dumps(dict(state=state, remaining=seconds), ensure_ascii=False), encoding='utf8'
        )
        late = dict(id='late', target='X')
        if case.endswith('-cargo'):
            late.update(type='transport', pickup='C', target='D', exit='E')
        self.send(late)
        if case == 'blocked-cargo':
            self.wait('running', lambda j: j.get('state') == 'succeeded', 30)
            self.page.wait_for_timeout(1200)
            row = self.job('late')
            assert row['state'] == 'queued' and not row.get('wire_sends') and not row.get('vehicle')
            (self.t.folder / 'unreachable.json').write_text(
                json.dumps(self.t.state(), ensure_ascii=False), encoding='utf8'
            )
            self.ui.capture('blocked')
            switch('X-C', False)
        self.wait('late', lambda j: j.get('state') in ('accepted', 'executing'), 15)
        self.page.wait_for_timeout(700)
        self.ui.capture('choice')
        self.drain(['running', 'late'], 160)
        if case.startswith('position-'):
            done = self.job('late')
            assert done['vehicle'] == ('V2' if station == 'SIDE' else 'V1')
            assert done['custody']['holder'] == 'D' and self.job('running')['state'] == 'succeeded'
            assert len(done['selection']['alternatives']) >= 1
        if case in ('detour-cargo', 'isolated-cargo'):
            assert self.job('late')['vehicle'] == 'V2'
            for road in reversed(closed):
                switch(road, False)
        if closed:
            assert not self.t.state()['closed_paths']
            assert self.job('late')['custody']['holder'] == 'D'
        assert not self.ui.errors, self.ui.errors

    def pair(self, case):
        key = case + '-first'
        follow = case + '-second'
        transport = case in ('cargo', 'both')
        cancel = case == 'cancel'
        first = dict(id=key, robot='V1', target='B')
        if case == 'both':
            first.update(type='transport', pickup='P', target='Q', exit='B')
        self.send(first)
        self.wait(key, lambda j: j.get('state') == 'executing' and j['leg'] == len(j['legs']) - 1)
        self.page.wait_for_timeout(600)
        second = dict(id=follow, target='E' if case == 'idle' else 'X')
        if transport:
            second.update(type='transport', pickup='C', target='D', exit='E')
        self.send(second)
        j = self.wait(follow, lambda j: j.get('state') in ('accepted', 'executing', 'failed', 'rejected'), 35)
        self.page.wait_for_timeout(690)
        self.ui.capture('queued')
        if cancel:
            assert j['state'] == 'accepted' and j.get('dependency')
            self.ui.action(key, 'cancel')
        if case == 'pause':
            self.ui.action(key, 'pause')
            self.wait(key, lambda j: j['state'] == 'paused', 10)
            self.page.wait_for_timeout(950)
            self.ui.action(key, 'resume')
        if case == 'restart':
            return
        self.wait(follow, lambda j: j.get('state') == 'succeeded')
        self.page.wait_for_timeout(800)
        self.ui.capture('done')

    def close(self):
        self.clocks.append(calibrate(self.page))
        self.dump()
        self.db.close()


def run(root, case, name):
    folder = latest(root) / name
    folder.mkdir(exist_ok=False)
    t = local(root, folder)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='msedge', headless=True)
        page = browser.new_context(viewport={'width': 1600, 'height': 1000}).new_page()
        session = Session(t, page, prompt='2' if case == 'cycle' else None)
        try:
            session.begin(
                case in ('cas', 'cs1', 'flow', 'passing', 'waves', 'full', 'changes') or case in SCENARIOS
            )
            if case in SCENARIOS:
                SCENARIOS[case](session)
            elif case == 'peak-power':
                peak_power(session)
            elif case == 'store-sharing':
                store_sharing(session)
            elif case == 'pickup-recovery':
                pickup_recovery(session)
            elif case == 'traffic':
                traffic(session)
            elif case == 'finish-variety':
                finish_variety(session)
            elif case == 'variety':
                variety(session)
            elif case == 'cas':
                session.cas(case)
            elif case == 'cs1':
                session.cs1()
            elif case == 'changes':
                session.changes()
            elif case == 'full':
                session.full()
            elif case == 'follow':
                session.follow()
            elif case == 'passing':
                session.passing()
            elif case == 'flow':
                session.flow()
            elif case == 'waves':
                session.waves()
            elif case == 'energy':
                session.energy()
            elif case in (
                'short',
                'long',
                'short-cargo',
                'long-cargo',
                'position-far-cargo',
                'position-near-cargo',
                'isolated-cargo',
                'blocked-cargo',
                'detour-cargo',
                'recover-blocked',
            ):
                session.bid_trial(case)
            elif case == 'forecast':
                session.forecast()
            elif case == 'ops':
                session.operations()
            else:
                session.pair(case)
        except Exception:
            page.screenshot(path=folder / 'failure.png', full_page=True)
            raise
        finally:
            session.close()
            browser.close()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('root', type=Path)
    p.add_argument(
        'case',
        choices=[
            *SCENARIOS,
            'traffic',
            'peak-power',
            'store-sharing',
            'pickup-recovery',
            'variety',
            'finish-variety',
            'short',
            'long',
            'short-cargo',
            'long-cargo',
            'position-far-cargo',
            'position-near-cargo',
            'isolated-cargo',
            'blocked-cargo',
            'detour-cargo',
            'recover-blocked',
            'busy',
            'cargo',
            'both',
            'pause',
            'cancel',
            'restart',
            'idle',
            'cas',
            'ops',
            'forecast',
            'energy',
            'waves',
            'flow',
            'passing',
            'follow',
            'full',
            'cs1',
            'changes',
        ],
    )
    p.add_argument('--name', default='edge')
    args = p.parse_args()
    run(args.root.resolve(), args.case, args.name)
