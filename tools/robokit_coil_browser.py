"""Drive real Edge controls on a verified local deployment. No remote server arguments."""
import argparse
import json
import sqlite3
import time
from pathlib import Path

from playwright.sync_api import sync_playwright
from robokit_trial import Trial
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
       const id=tr.dataset.order, state=(tr.querySelector('[data-state]')?.parentElement||tr.cells[3]).innerText, key=id+'|'+state;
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


class Session:
    def __init__(self, t, page):
        self.t = t
        self.ui = FleetPage(t, page)
        self.page = page
        self.clocks = []
        self.samples = []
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
        for name, value in [('pickup', 'pick'), ('exit', 'exit'), ('priority', 'priority')]:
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
        page = browser.new_page(viewport={'width': 1600, 'height': 1000})
        session = Session(t, page)
        try:
            session.begin(case == 'cas')
            if case == 'cas':
                session.cas(case)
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
    p.add_argument('case', choices=['busy', 'cargo', 'both', 'pause', 'cancel', 'restart', 'idle', 'cas'])
    p.add_argument('--name', default='edge')
    args = p.parse_args()
    run(args.root.resolve(), args.case, args.name)
