"""Edge exercises of fleet actions, with controller and database evidence in each disposable trial."""
import argparse
import json
from pathlib import Path
import time

from playwright.sync_api import sync_playwright, expect

from robokit_cargo_trial import warehouse
from robokit_order_trial import Orders
from robokit_trial import roster, wait


class FleetPage:
    def __init__(self, test, page, *, prompt=None):
        self.test = test
        self.page = page
        self.errors = []
        self.evidence = []
        page.on('pageerror', lambda exc: self.errors.append(str(exc)))
        page.on('dialog', lambda d: d.accept(prompt) if prompt is not None and d.type=='prompt' else d.accept())
        page.on('response', self.read)
        page.set_default_timeout(16000)

    def read(self, response):
        request = response.request
        if not response.url.startswith(self.test.url + '/api/'):
            return
        if response.status >= 400:
            self.errors.append(f'{response.status} {response.url}')
        if request.method == 'POST':
            self.evidence.append(
                dict(
                    ns=time.perf_counter_ns(),
                    url=response.url,
                    status=response.status,
                    request=request.post_data_json,
                )
            )

    def item(self, name):
        return self.page.locator('#rk-' + name)

    def open(self):
        self.page.goto(self.test.url + '/tasks/fleet')
        expect(self.item('cars')).to_contain_text('已定位', timeout=22000)
        expect(self.page.get_by_role('heading', name='新建任务')).to_be_visible()

    def select(self, name, value):
        self.item(name).select_option(value)

    def click(self, key):
        self.item(key).click()

    def capture(self, name):
        position = self.page.evaluate('window.scrollY')
        self.page.evaluate('window.scrollTo(0,0)')
        self.page.screenshot(path=self.test.folder / (name + '.png'), full_page=True, animations='disabled')
        self.page.evaluate('n=>window.scrollTo(0,n)', position)

    def enter(self, key, kind, robot, target):
        self.item('id').fill(key)
        self.select('robot', robot)
        self.select('kind', kind)
        self.select('target', target)

    def create(self, key, kind, robot, target):
        self.enter(key, kind, robot, target)
        self.click('submit')
        expect(self.row(key)).to_be_visible()

    def row(self, key):
        return self.page.locator(f'#rk-jobs tr[data-order="{key}"]')

    def action(self, key, op):
        self.row(key).locator(f'button[data-act={op}]').click()

    def settled(self, key, state='succeeded', title='已完成'):
        job = self.test.task(key, state)
        expect(self.row(key)).to_contain_text(title)
        return job

    def trace(self, key):
        self.row(key).locator('[data-trace]').click()
        expect(self.item('detail')).to_be_visible()
        expect(self.item('trace-title')).to_contain_text(key)
        self.item('detail').locator('summary').click()
        expect(self.item('raw')).to_contain_text('intents')
        self.item('detail').locator('summary').click()
        self.item('detail').evaluate('d=>d.scrollTop=0')
        self.capture(key + '-trace')
        self.click('close-detail')

    def charging(self):
        from robokit_scenarios import commission
        from robokit_traffic_trial import dock_plan

        t = self.test
        commission(t, dock_plan())
        self.open()
        self.enter('plug', 'charge', 'V1', 'CP')
        self.select('exit', 'E')
        self.click('submit')
        parked = t.task('plug', 'charging')
        self.create('upstream', 'move', 'V2', 'A1')
        other = self.settled('upstream')
        assert parked['charge_entry']['verified_ns'] <= other['commit_ns']
        self.create('protected', 'move', 'V2', 'K')
        t.task('protected', 'queued', lambda j: 'V1' in j['detail'])
        self.row('plug').locator('[data-trace]').click()
        expect(self.item('trace')).to_contain_text('仍受保护')
        expect(self.item('trace')).to_contain_text('K → CP')
        expect(self.item('trace')).to_contain_text(f"{100*parked['initial_soc']:.2f}%")
        expect(self.item('trace')).to_contain_text(f"{100*parked['rise_soc']:.2f}%")
        self.capture('docked')
        self.click('close-detail')
        self.action('plug', 'stop_charge')
        self.click('apply')
        stopped = self.settled('plug', 'cancelled', '已取消')
        last = self.settled('protected')
        assert stopped['charge_exit_ns'] < last['output_ns'] and 'complete_ns' not in stopped
        self.row('plug').locator('[data-trace]').click()
        expect(self.item('trace')).to_contain_text('保留至驶离确认')
        expect(self.item('trace')).to_contain_text('CP → E')
        expect(self.item('trace')).to_contain_text('首次增量回读')
        expect(self.item('trace')).to_contain_text(f"{100*stopped['interrupted_soc']:.2f}%")
        expect(self.item('trace').get_by_role('cell', name='已确认', exact=True)).to_have_count(2)
        self.capture('stopped')
        self.click('close-detail')
        assert sum(r['event'] == 'rpc-6005' for r in t.motion()) == 2

    def policy(self):
        from robokit_selection_trial import fixture
        from robokit_scenarios import commission

        t = self.test
        commission(t, fixture())
        self.open()
        self.create('first', 'move', '', 'S')
        self.action('first', 'pause')
        paused = self.settled('first', 'paused', '已暂停')
        assert paused['vehicle'] == 'V2'
        self.item('policy-view').locator('summary').click()
        self.select('algorithm', 'distance')
        self.item('age').fill('40')
        self.click('save-policy')
        expect(self.item('effective')).to_contain_text('#2 · 最短距离')
        assert t.task('first', 'paused')['grant'] == paused['grant']
        self.click('load-policy')
        assert self.item('age').input_value() == '40'
        self.action('first', 'resume')
        first = self.settled('first')
        assert first['selection']['mode'] == 'adaptive'
        self.create('second', 'move', '', 'B')
        second = self.settled('second')
        assert second['selection']['mode'] == 'distance' and second['selection']['revision'] == 2
        self.trace('first')
        self.trace('second')

    def queue(self):
        t = self.test
        t.provision('throat')
        self.open()
        self.item('traffic').locator('summary').click()
        self.select('road', 'H1-M0')
        self.click('close-road')
        expect(self.item('road-hint')).to_contain_text('已关闭 H1-M0')
        self.click('open-road')
        expect(self.item('road-hint')).to_contain_text('无禁行路线')
        self.create('park', 'standby', 'V1', 'A1')
        self.settled('park', 'standby', '待命中')
        self.enter('extra', 'move', 'V1', 'B1')
        self.click('basket')
        self.item('batch-list').get_by_role('button', name='移除').click()
        expect(self.item('batch')).to_be_hidden()
        self.click('basket')
        self.click('clear-batch')
        expect(self.item('batch')).to_be_hidden()
        for key, target in (('normal', 'B1'), ('rush', 'B1'), ('cancelMe', 'H1'), ('other', 'H2')):
            self.enter(key, 'move', 'V1', target)
            self.click('basket')
        self.capture('batch')
        self.click('submit-batch')
        expect(self.item('batch')).to_be_hidden()
        self.action('cancelMe', 'cancel')
        self.settled('cancelMe', 'cancelled', '已取消')
        self.action('other', 'reassign')
        self.select('new-robot', 'V2')
        self.click('apply')
        self.settled('other')
        self.action('rush', 'replace')
        self.select('new-target', 'H1')
        self.click('dismiss')
        assert t.task('rush', 'queued')['spec']['target'] == 'B1'
        self.action('rush', 'replace')
        self.select('new-target', 'H1')
        self.click('apply')
        expect(self.row('rush')).to_contain_text('H1')
        self.action('rush', 'expedite')
        expect(self.row('rush')).to_contain_text('插队')
        self.capture('queue')
        self.action('park', 'finish_standby')
        self.click('apply')
        urgent = self.settled('rush')
        normal = self.settled('normal')
        assert urgent['complete_ns'] < normal['output_ns']
        self.create('home', 'return', 'V1', 'A1')
        self.settled('home')
        self.trace('rush')
        self.item('history').locator('summary').click()
        expect(self.item('history-count')).to_contain_text('6 条')
        self.item('history-id').fill('cancelMe')
        self.select('state-filter', 'cancelled')
        self.item('search').get_by_role('button', name='查询').click()
        expect(self.item('history-count')).to_contain_text('1 条')
        expect(self.item('records')).to_contain_text('cancelMe')
        self.page.set_viewport_size({'width': 480, 'height': 825})
        self.capture('mobile')
        assert self.page.evaluate(
            'document.documentElement.scrollWidth<=document.documentElement.clientWidth+1'
        )
        assert not t.api('field/fleet/history?id=cancelMe')['intents']
        t.orders([dict(id=f'waiting{i}', model='unavailable', target='B1') for i in range(26)])
        self.item('history-id').fill('')
        self.select('state-filter', '')
        self.item('search').get_by_role('button', name='查询').click()
        expect(self.item('history-count')).to_contain_text('本页 25 条')
        self.click('older')
        expect(self.item('history-count')).to_contain_text('本页 7 条')
        expect(self.item('records')).to_contain_text('cancelMe')
        self.action('waiting0', 'replace')
        old = t.task('waiting0', 'queued')
        t.action(old, 'priority', priority=100)
        expect(self.row('waiting0')).to_contain_text('紧急')
        self.click('apply')
        expect(self.item('change-status')).to_contain_text('已变更')
        self.click('dismiss')
        assert t.task('waiting0', 'queued')['spec']['target'] == 'B1'
        for i in range(26):
            t.action(t.task(f'waiting{i}', 'queued'), 'cancel')
        assert all(j['state'] in ('cancelled', 'succeeded') for j in t.state()['tasks'])

    def reroute(self):
        t = self.test
        t.provision('throat')
        self.open()
        self.create('drive', 'move', 'V1', 'B1')
        self.action('drive', 'pause')
        paused = self.settled('drive', 'paused', '已暂停')
        self.action('drive', 'reassign')
        self.select('new-robot', 'V2')
        assert self.item('cut').input_value() == paused['segments'][0]['task_id']
        self.capture('paused')
        self.click('apply')
        expect(self.row('drive')).to_contain_text('继续至 H1')
        self.action('drive', 'resume')
        job = self.settled('drive')
        assert job['vehicle'] == 'V2' and job['changes'][0]['parked'] == 'H1'
        assert t.state()['vehicles']['V1']['station'] == 'H1'
        self.trace('drive')

    def transfer(self, multiple, offline=False):
        t = self.test
        for name in ('V1', 'V2'):
            t.command('acquire', name)
        wait(lambda: all(v['owned'] for v in t.state()['vehicles'].values()))
        t.command('scan')
        t.command('finish')
        mid = t.command('result')['id']
        t.mid = t.api(f'maps/{mid}/edit', dict(map=warehouse(), use=True))['id']
        t.api('field/map-application', dict(id=t.mid))
        for name, station in [('V1', 'A1'), ('V2', 'B1' if multiple else 'A2')]:
            t.command('locate', name, map_id=t.mid, station=station)
        wait(lambda: t.api('health')['eligible'] == 2)
        self.open()
        self.enter('pair', 'transport', 'V1', 'X' if multiple else 'D')
        self.select('pick', 'P')
        self.select('exit', 'B2')
        self.select('model', 'SFL-CDD20-Y')
        self.item('mass').fill('250')
        self.item('recfile').fill('shelf/standard.shelf')
        self.select('transfer', 'more' if multiple else 'handover')
        if multiple:
            self.item('extra').fill('Q,D')
        else:
            self.select('handover', 'X')
            self.select('first-exit', 'B1')
            self.select('second', 'V2')
            self.item('tag').fill('1001')
        self.capture('form')
        self.click('submit')
        expect(self.row('pair')).to_contain_text('货物归属')
        expect(self.row('pair').locator('[data-act=cancel]')).to_have_count(0)
        if offline:
            self.action('pair', 'retry_leg')
            self.capture('retry')
            self.click('apply')
        result = self.settled('pair')
        assert result['custody']['holder'] == 'D' and result['custody']['cleared'] == 'B2'
        trace = t.api('field/fleet/history?id=pair')
        assert [x['stage'] for x in trace['cargo']] == (
            ['pickup', 'dropoff'] * 2 + ['exit'] if multiple else ['pickup', 'dropoff', 'exit'] * 2
        )
        loads = [(e['vehicle'], e['cargo']) for e in t.motion() if e['event'] == 'loaded']
        assert loads == [('V1', 1001), ('V1', 1002) if multiple else ('V2', 1001)]
        recognized = [(e['vehicle'], e['recognition_file']) for e in t.motion() if e['event'] == 'recognized']
        assert recognized == [(vehicle, 'shelf/standard.shelf') for vehicle, _ in loads]
        assert all(e['recfile'] == 'shelf/standard.shelf' for e in trace['cargo'] if e['stage'] == 'pickup')
        self.trace('pair')

    def ordinary_docks(self):
        from robokit_workcell_trial import docks
        from robokit_scenarios import commission
        from robokit_workcell_queue import monitor, verify

        t = self.test
        commission(t, docks(competition=True), dict(V1='A1', V2='Z'))
        page = self.page
        page.goto(t.url + '/tasks')
        page.locator('#cas-task-new').click()
        page.locator('[name=taskType]').select_option('transport')
        page.locator('[name=pathName]').fill('ordinary-docks')
        for name, value in [
            ('startStation', 'P'),
            ('endStation', 'D'),
            ('startOperation', 'pickup'),
            ('endOperation', 'dropoff'),
            ('endPoint', 'F'),
        ]:
            page.locator('[name=' + name + ']').select_option(value)
        for name in ('startHeight', 'endHeight', 'runHeight'):
            page.locator('[name=' + name + ']').fill('')
        self.capture('ordinary-form')
        page.locator('#cas-task-save').click()
        row = page.locator('tbody tr').filter(has_text='ordinary-docks')
        row.locator('[data-cas-action=execute]').click()
        order = wait(lambda: next((j for j in t.state()['tasks'] if j['kind'] == 'transport'), None))
        assert (
            abs(order['spec']['work']['lift'] - 0.42) < 1e-6
            and abs(order['spec']['work']['down'] - 0.13) < 1e-6
        )
        self.capture('ordinary-authorized')
        transition = monitor(t, order['id'], False)
        expect(row).to_contain_text('已完成')
        self.capture('ordinary-end')
        audit = dict(**verify(t), transition=transition)
        (t.folder / 'transition.json').write_text(json.dumps(audit, indent=2), encoding='utf8')
        self.open()
        self.trace(order['id'])

    def docks(self):
        from robokit_workcell_trial import docks
        from robokit_scenarios import commission

        t = self.test
        doc = docks()
        next(p for p in doc['advancedPointList'] if p['instanceName'] == 'P')['workcell']['timeout_s'] = 2
        commission(t, doc)
        self.open()
        self.enter('mapped', 'transport', 'V1', 'D')
        self.select('pick', 'P')
        self.select('exit', 'F')
        self.select('pallet', '800x1200')
        self.item('mass').fill('250')
        self.item('recfile').fill('shelf/standard.shelf')
        self.capture('mapped-order')
        self.click('submit')
        for i, station in enumerate(('P', 'A1')):
            held = t.task('mapped', 'unknown', lambda j: j.get('dock_stopped') and j['leg'] == i)
            assert held['custody']['holder'] == 'V1'
            assert t.state()['vehicles']['V1']['station'] == station
            expect(self.row('mapped')).to_contain_text('待人工复核')
            self.action('mapped', 'review_dock')
            self.item('note').fill('复核 ' + station + ' 已停稳，250 kg 在车')
            self.capture('review-' + station)
            self.click('apply')
            expect(self.item('action')).not_to_be_visible()
        done = self.settled('mapped')
        assert done['custody']['holder'] == 'D' and done['custody']['cleared'] == 'F'
        assert done['spec']['pallet'] == '800x1200' and len(done['dock_reviews']) == 2
        trace = t.api('field/fleet/history?id=mapped')
        assert len(trace['cargo']) == 6 and sum(1 for r in trace['cargo'] if r.get('clearance_checked')) == 2
        assert [r['height'] for r in t.motion() if r['event'] in ('loaded', 'unloaded')] == [0.42, 0.13]
        assert [e['recognition_file'] for e in t.motion() if e['event'] == 'recognized'] == [
            'shelf/standard.shelf'
        ]
        assert trace['cargo'][0]['recfile'] == 'shelf/standard.shelf'
        self.trace('mapped')

    def recovery(self, name):
        t = self.test
        t.provision(shared=True)
        self.open()
        self.create('lost', 'move', 'V1', 'B1')
        if name == 'redo':
            original = self.settled('lost', 'failed', '失败')
            self.action('lost', 'redo')
            self.item('new-id').fill('successor')
            self.click('apply')
            new = self.settled('successor')
            assert new['redo_of']['grant'] == original['grant']
        elif name == 'cut':
            self.action('lost', 'pause')
            self.settled('lost', 'paused', '已暂停')
            self.action('lost', 'stop_after')
            self.click('apply')
            expect(self.row('lost')).to_contain_text('继续至 M')
            self.action('lost', 'resume')
            j = self.settled('lost', 'cancelled', '已取消')
            assert j['progress'] == [4, 6, 6]
        else:
            self.action('lost', 'resend')
            self.click('apply')
            j = self.settled('lost')
            assert j['replayed']['ids'] == [s['task_id'] for s in j['segments']]
        self.trace('lost')


def run(folder, name, index, browser):
    team = name in ('transfer', 'retry', 'multiple', 'reroute', 'queue', 'policy', 'ordinary', 'charging')
    t = Orders(folder / name, 2 if team else 1, 30004 + index * 200, 18610 + index)
    t.speed = 3 if name in ('cut', 'reroute') else 12
    if name == 'docks':
        cfg = roster(1, t.base)
        cfg['vehicles'][0]['interfaces'] = ['routes', 'resources']
        t.config.write_text(json.dumps(cfg), encoding='utf8')
    if name == 'policy':
        t.controller_args += ['--initial-soc', 'V1=0.30', '--initial-soc', 'V2=0.85']
    if name == 'charging':
        t.controller_args += ['--initial-soc', 'V1=0.33']
        t.charge_rate = 0.015
    if name in ('transfer', 'retry', 'multiple'):
        cfg = roster(2, t.base)
        for v in cfg['vehicles']:
            v['interfaces'] = ['bin', 'io', 'routes', 'resources']
        t.config.write_text(json.dumps(cfg), encoding='utf8')
        inventory = t.folder / 'fixture.json'
        inventory.write_text(
            json.dumps({'P': 1001, **({'Q': 1002} if name == 'multiple' else {})}), encoding='utf8'
        )
        t.controller_args += ['--inventory', inventory]
        if name == 'retry':
            t.controller_args += ['--fault', 'bin-offline']
    if name in ('resend', 'redo'):
        t.controller_args += ['--fault', 'fail-first' if name == 'redo' else 'drop-before']
    with t:
        page = browser.new_page(viewport={'width': 1440, 'height': 940})
        app = FleetPage(t, page)
        try:
            if name == 'queue':
                app.queue()
            elif name == 'docks':
                app.docks()
            elif name == 'ordinary':
                app.ordinary_docks()
            elif name == 'policy':
                app.policy()
            elif name == 'charging':
                app.charging()
            elif name == 'reroute':
                app.reroute()
            elif name in ('transfer', 'retry', 'multiple'):
                app.transfer(name == 'multiple', name == 'retry')
            else:
                app.recovery(name)
            assert not app.errors, app.errors
            report = t.verify()
            report['actions'] = len(app.evidence)
            return report
        except Exception:
            app.capture('failure')
            print(app.errors, app.item('result').text_content(timeout=2000), flush=True)
            raise
        finally:
            (t.folder / 'browser.json').write_text(
                json.dumps(dict(errors=app.errors, posts=app.evidence), ensure_ascii=False, indent=2),
                encoding='utf8',
            )
            page.close()


if __name__ == '__main__':
    scenarios = [
        'queue',
        'retry',
        'reroute',
        'transfer',
        'multiple',
        'resend',
        'redo',
        'cut',
        'policy',
        'docks',
        'ordinary',
        'charging',
    ]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=scenarios, default=scenarios)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    summary = {}
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel='msedge')
        for i, scenario in enumerate(args.cases):
            try:
                summary[scenario] = run(args.folder, scenario, i, browser)
                print(scenario, summary[scenario]['jobs'], flush=True)
            except Exception as exc:
                import traceback

                traceback.print_exc()
                summary[scenario] = dict(error=str(exc))
            (args.folder / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
        browser.close()
    if any('error' in row for row in summary.values()):
        raise SystemExit(1)
