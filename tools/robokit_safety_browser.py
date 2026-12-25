"""Original CAS road restrictions and stop confirmations, only against owned loopback children."""
import argparse
import json
from pathlib import Path
import time

from playwright.sync_api import sync_playwright, expect
from robokit_trial import wait
from robokit_order_trial import Orders
from robokit_orders_browser import FleetPage
from robokit_fault_trial import stop_test_process
from robokit_scenarios import Plan, commission


class Safety(FleetPage):
    def controls(self):
        t = self.test
        t.provision()
        self.open()
        self.item('traffic').locator('summary').click()
        self.item('zone-name').fill('入库缓冲线')
        self.item('zone-nodes').fill('B1，P')
        self.click('zone-save')
        expect(self.item('zones')).to_contain_text('入库缓冲线')
        self.select('charger', 'CP')
        self.item('service-note').fill('模拟桩离线')
        self.click('service')
        expect(self.item('charger-hint')).to_contain_text('模拟桩离线')
        self.click('case-log')
        expect(self.item('cases')).to_contain_text('暂无互等')
        self.capture('service')
        assert t.state()['traffic']['chargers']['CP']['reason'] == '模拟桩离线'
        self.item('service-note').fill('已复核供电与通信')
        self.click('service')
        expect(self.item('service')).to_have_text('隔离检修')
        self.item('zones').get_by_role('button', name='解除').click()
        expect(self.item('zones')).to_be_hidden()
        assert not t.state()['traffic']['zones'] and not t.state()['traffic']['chargers']
        self.create('job', 'move', 'V1', 'B1')
        self.settled('job')
        return t.verify()

    def close(self):
        t = self.test
        doc = Plan('deferred')
        for n, x, y in [('A1', 0, 0), ('B', 20, 0), ('C', 0, 12), ('D', 20, 12)]:
            doc.point(n, x, y)
        doc.chain('A1', 'B', 'D', 'C', 'A1')
        commission(t, doc.document())
        self.open()
        self.create('lead', 'move', 'V1', 'B')
        self.action('lead', 'pause')
        self.settled('lead', 'paused', '已暂停')
        self.item('traffic').locator('summary').click()
        self.select('road', 'B-A1')
        self.click('close-road')
        expect(self.item('withdraw')).to_be_visible()
        self.click('withdraw')
        expect(self.item('withdraw')).to_be_hidden()
        self.click('close-road')
        expect(self.item('withdraw')).to_be_visible()
        self.create('after', 'return', 'V1', 'A1')
        assert not t.state()['closed_paths']
        self.capture('pending')
        self.action('lead', 'resume')
        self.settled('lead')
        done = self.settled('after')
        assert [s['id'] for s in done['segments']] == ['D', 'C', 'A1']
        self.click('open-road')
        expect(self.item('road-hint')).to_contain_text('无禁行路线')
        return t.verify()

    def stop(self):
        t = self.test
        t.provision()
        debug = self.page.context.new_page()
        debug.on('dialog', lambda d: d.accept())
        debug.on('response', self.read)
        debug.on('pageerror', lambda exc: self.errors.append(str(exc)))
        debug.goto(t.url + '/vehicles/1/debug')
        stop = debug.locator('[data-rk=soft_stop]')
        expect(stop).to_be_enabled()
        self.open()
        self.create('travel', 'move', 'V1', 'B1')
        wait(lambda: not t.state()['vehicle']['station'])
        stop.click()
        expect(debug.locator('#rk-result')).to_contain_text('已确认软急停和停稳')
        self.action('travel', 'pause')
        self.settled('travel', 'paused', '已暂停')
        self.action('travel', 'reset_paused')
        self.item('note').fill('已核实停车、货叉及道路状态')
        self.capture('stopped')
        self.click('apply')
        expect(self.item('action')).to_be_hidden()
        wait(lambda: not t.state()['vehicle']['soft'])
        assert not any(e['event'] == 'rpc-3002' for e in t.motion())
        self.action('travel', 'resume')
        self.settled('travel')
        return t.verify()

    def clear(self):
        t = self.test
        t.provision()
        self.open()
        self.create('travel', 'move', 'V1', 'B1')
        wait(lambda: not t.state()['vehicle']['station'])
        self.action('travel', 'cancel')
        self.settled('travel', 'cancelled', '已取消')
        expect(self.row('travel')).to_contain_text('复核道路清场')
        self.capture('protected')
        self.page.goto('about:blank')
        stop_test_process(t.child)
        stop_test_process(t.peers[0])
        t.peers = [
            t.spawn(
                'console/sim/robokit_controller.py',
                '--base',
                t.base,
                '--state-dir',
                t.folder / 'controller',
                '--speed',
                t.speed,
                '--motion-log',
                t.folder / 'motion-2.jsonl',
                '--wire-log',
                t.folder / 'wire-2.jsonl',
                '--accept-log',
                t.folder / 'accepted-2.jsonl',
                '--manual-parking',
                'A1',
            )
        ]
        t.server()
        t.command('acquire')
        wait(lambda: t.state()['vehicle']['owned'])
        self.open()
        self.action('travel', 'confirm_clear')
        self.select('cut', 'A1')
        self.item('note').fill('独立检修模拟器已将原车移至 A1，核实现场清场')
        self.click('apply')
        expect(self.row('travel')).to_contain_text('已核实清场')
        trace = t.api('field/fleet/history?id=travel')
        assert trace['clearance']['active'] is False and trace['jobs'][0]['state'] == 'cancelled'
        self.trace('travel')
        return trace['clearance']


if __name__ == '__main__':
    cases = ['controls', 'close', 'stop', 'clear']
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=cases, default=cases)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    summary = {}
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel='msedge')
        for i, name in enumerate(args.cases):
            t = Orders(args.folder / name, 1, 37704 + 200 * i, 18461 + i)
            t.speed = 1.5 if name in ('stop', 'clear') else 6
            t.controller_args += ['--state-dir', t.folder / 'controller']
            with t:
                page = browser.new_context(viewport=dict(width=1440, height=960)).new_page()
                app = Safety(t, page)
                try:
                    summary[name] = getattr(app, name)()
                    assert not app.errors, app.errors
                    print(name, 'OK', flush=True)
                except Exception as exc:
                    import traceback

                    traceback.print_exc()
                    app.capture('failure')
                    summary[name] = dict(error=str(exc))
                finally:
                    (t.folder / 'browser.json').write_text(
                        json.dumps(dict(errors=app.errors, posts=app.evidence), indent=2, ensure_ascii=False),
                        encoding='utf8',
                    )
                    page.context.close()
            (args.folder / 'summary.json').write_text(
                json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf8'
            )
        browser.close()
    if any('error' in row for row in summary.values()):
        raise SystemExit(1)
