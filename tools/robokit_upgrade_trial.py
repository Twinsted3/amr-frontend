"""Generate isolated ledgers with our pre-project server, then restart the current server against copies."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from robokit_database import snapshot
from robokit_fault_trial import stop_test_process
from robokit_incident_trial import channel, save
from robokit_order_trial import Orders
from robokit_trial import ROOT, roster, wait

PRIOR = 'ee7cdcc2ccf7e1e0ef14c844d93e0c7eb73dcd39'
SCENARIOS = ['complete', 'moving', 'loaded', 'lost-proof', 'dropoff', 'exit', 'exiting', 'charging']


def previous(directory):
    # A disposable Git index, never switch or reset the current workspace.
    src = directory / 'source'
    env = {**os.environ, 'GIT_INDEX_FILE': str(directory / 'index')}
    subprocess.run(['git', 'merge-base', '--is-ancestor', PRIOR, 'HEAD'], cwd=ROOT, env=env, check=True)
    subprocess.run(['git', 'read-tree', PRIOR], cwd=ROOT, env=env, check=True)
    subprocess.run(
        ['git', 'checkout-index', '--all', '--prefix=' + src.as_posix() + '/'], cwd=ROOT, env=env, check=True
    )
    return src


class Upgrade(Orders):
    def __init__(self, folder, source, base, http, case, browser=False):
        super().__init__(folder, 1, base, http)
        self.browser = browser
        self.origin = source
        self.case = case
        self.loaded = case in ('loaded', 'lost-proof')
        self.transport = self.loaded or case in ('dropoff', 'exit', 'exiting')
        if case == 'lost-proof':
            self.controller_args += ['--fault', 'forget-previous']
        self.speed = 3.0
        self.charge_rate = 0.006
        self.config.write_text(json.dumps(roster(self.n, self.base)), encoding='utf8')
        self.db = self.folder / 'previous.db'

    def spawn(self, *args):
        if self.origin and args[0] == 'console/app.py':
            env = os.environ.copy()
            env.pop('PYTHONPATH', None)
            p = subprocess.Popen(
                [sys.executable, '-X', 'utf8', '-B', '-u', *map(str, args)],
                env=env,
                cwd=self.origin,
                stdin=subprocess.DEVNULL,
                stdout=self.log,
                stderr=subprocess.STDOUT,
            )
            self.children.append(p)
            return p
        return super().spawn(*args)

    def review_ui(self, task, note):
        from robokit_orders_browser import FleetPage, expect, sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge')
            page = browser.new_page(viewport=dict(width=1536, height=930))
            app = FleetPage(self, page)
            try:
                app.open()
                row = app.row('old')
                expect(row).to_contain_text('复核旧单货物')
                expect(row.locator('[data-act=resume]')).to_have_count(0)
                app.action('old', 'review_legacy_load')
                expect(app.item('change-caption')).to_contain_text(task)
                app.item('note').fill(note)
                app.capture('legacy-review')
                app.click('apply')
                expect(app.item('action')).to_be_hidden()
                expect(row).to_contain_text('确认续办旧单' if self.case in ('dropoff', 'exit') else '继续')
                expect(row.locator('[data-act=review_legacy_load]')).to_have_count(0)
                app.trace('old')
                expect(app.item('trace')).to_contain_text(note)
                assert (
                    not app.errors
                    and len(app.evidence) == 1
                    and app.evidence[0]['request']['task_id'] == task
                )
            except Exception:
                app.capture('error')
                raise
            finally:
                save(self.folder, 'browser.json', dict(posts=app.evidence, errors=app.errors))
                browser.close()

    def approve_ui(self, task):
        from robokit_orders_browser import FleetPage, expect, sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge')
            page = browser.new_page(viewport=dict(width=1536, height=930))
            app = FleetPage(self, page)
            try:
                app.open()
                app.action('old', 'approve_legacy_step')
                expect(app.item('change-caption')).to_contain_text('实物归属 D')
                app.capture('legacy-decision')
                app.click('apply')
                expect(app.item('action')).to_be_hidden()
                app.settled('old')
                assert (
                    not app.errors
                    and len(app.evidence) == 1
                    and app.evidence[0]['request']['task_id'] == task
                )
            finally:
                save(self.folder, 'continue.json', dict(posts=app.evidence, errors=app.errors))
                browser.close()

    def run(self):
        self.provision()
        order = dict(id='old', target='B1', robot='V1')
        if self.transport:
            order.update(type='transport', pickup='P', target='D', exit='B1')
        if self.case == 'charging':
            order.update(type='charge', target='CP', exit='B1')
        self.orders([order])
        if self.case == 'moving' or self.transport:
            k = 0 if self.case == 'moving' else (2 if self.case in ('exit', 'exiting') else 1)
            self.task('old', 'executing', lambda j: j['leg'] == k)
            wait(lambda: not self.state()['vehicle']['station'])
            if self.case in ('dropoff', 'exit'):
                current = self.task('old', 'executing', lambda j: j['leg'] == k)
            else:
                self.api('field/fleet/tasks', dict(operation='pause', id='old'))
                current = self.task('old', 'paused')
            if self.loaded:
                assert self.state()['vehicle']['fork']['fork_pressure_actual'] > 0
        else:
            current = self.task('old', 'charging' if self.case == 'charging' else 'succeeded')
        save(self.folder, 'old-state.json', self.state())
        stop_test_process(self.child)
        target = self.folder / 'runtime.db'
        old = snapshot(self.db, target)
        assert old['profile'] == 'loopback'
        self.db = target
        self.origin = None
        self.server()
        self.check_bound(current)
        wait(lambda: self.command('status')['lock'].get('locked') is False)
        if self.case in ('dropoff', 'exit'):
            destination = 'D' if self.case == 'dropoff' else 'B1'
            wait(
                lambda: self.state()['vehicle']['station'] == destination
                and self.state()['vehicle']['navigation'] == 0
                and self.state()['vehicle']['stopped'],
                22,
            )
            assert any(
                r['task_id'] == current['segments'][-1]['task_id'] and r['event'] == 'completed'
                for r in self.motion()
            )
        self.command('acquire')
        wait(lambda: self.state()['vehicle']['owned'])
        if self.case == 'moving' or self.transport:
            ended = self.case in ('dropoff', 'exit')
            state = 'unknown' if ended else 'paused'
            held = self.task('old', state, lambda j: not self.transport or j.get('legacy_pickup'))
            assert held['segments'] == current['segments'] and held['grant'] == current['grant']
            save(self.folder, 'held.json', held)
            if self.transport:
                self.reject(held, 'resume')
                check = 'review_legacy_load'
                task = held['legacy_pickup']
                holder = 'V1' if self.loaded else 'D'
                assert held['legacy_holder'] == holder and task == current['completed_legs'][0][-1]['task_id']
                note = (
                    '复核 P 取货任务、原车 V1、载荷 250 kg 和现场货物一致' if self.loaded else '原车 V1 已空载，核对 P 取货、D 卸货及 D 实物归属一致'
                )
                context = dict(task_id=task, holder=holder, note=note)
                for change in [
                    dict(task_id='wrong'),
                    dict(note=' '),
                    dict(confirm=False),
                    dict(holder='wrong'),
                    dict(revision=held['revision'] + 1),
                ]:
                    self.reject(held, check, **{**context, **change})
                if self.case == 'lost-proof':
                    self.reject(held, check, **context)
                    self.reject(held, 'resume')
                    assert self.task('old', 'paused')['legacy_pickup'] == task
                    assert not self.api('field/fleet/history?id=old')['cargo']
                    assert not any(op in (3002, 3067) for op, _, _ in channel(self.folder))
                    assert any(r['event'] == 'prior-forgotten' for r in self.motion())
                    return dict(prior=PRIOR, initial=old, upgraded=snapshot(self.db), **self.verify())
                if self.browser:
                    self.review_ui(task, note)
                else:
                    self.action(held, check, **context)
                reviewed = self.task('old', state, lambda j: j.get('legacy_review'))
                assert reviewed['custody']['holder'] == holder and 'legacy_pickup' not in reviewed
                assert reviewed['legacy_review']['note'] == note and reviewed['legacy_review']['mass'] == (
                    250 if self.loaded else 0
                )
                self.reject(reviewed, check, **context)
                stop_test_process(self.child)
                self.server()
                self.check_bound(reviewed)
                wait(lambda: self.command('status')['lock'].get('locked') is False)
                self.command('acquire')
                wait(lambda: self.state()['vehicle']['owned'])
                held = self.task('old', state, lambda j: not ended or '须另行确认' in j['detail'])
                assert held['legacy_review'] == reviewed['legacy_review']
                assert not any(op in (3002, 3067) for op, _, _ in channel(self.folder))
                assert sum(op == 3066 for op, _, _ in channel(self.folder)) == current['leg'] + 1
            if ended:
                op = 'approve_legacy_step'
                self.reject(held, op, task_id=task, holder='wrong')
                if self.browser:
                    self.approve_ui(task)
                else:
                    self.action(held, op, task_id=task, holder=holder)
            else:
                self.action(held, 'resume')
        end = self.task('old', 'succeeded')
        assert end['grant'] == current['grant'] and self.mid == end['map_id']
        if self.case == 'complete':
            assert end == current
        if self.case == 'charging':
            assert end['charged_soc'] >= 0.9 and end['initial_soc'] < end['charged_soc']
        if self.transport:
            assert end['custody']['holder'] == 'D' and end['custody']['cleared'] == 'B1'
        self.orders([order])
        self.orders([dict(id='new', target='A1', robot='V1')])
        self.task('new', 'succeeded')
        save(self.folder, 'current-state.json', self.state())
        history = self.api('field/fleet/history?id=old')
        assert history['jobs'][0]['id'] == 'old' and history['intents']
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            tables = [
                s
                for s, in db.execute("select name from sqlite_master where type='table' and name like 'rk_%'")
            ]
            assert {'rk_cargo', 'rk_conflicts', 'rk_jobs', 'rk_intents', 'rk_events', 'rk_road_holds'} <= set(
                tables
            )
        active = snapshot(self.db)
        assert active['map_id'] == old['map_id'] and active['jobs'] == {'succeeded': 2}
        attempts = [packet for op, packet, _ in channel(self.folder) if op == 3066]
        assert len(attempts) == len(history['intents']) + 1
        if self.transport:
            stages = ['legacy_load_review'] + (['dropoff'] if current['leg'] == 1 else []) + ['exit']
            assert [r['stage'] for r in history['cargo']] == stages
            assert history['cargo'][0]['segment'] == task
            assert [r['event'] for r in self.motion() if r['event'] in ('loaded', 'unloaded')] == [
                'loaded',
                'unloaded',
            ]
        if self.case == 'charging':
            assert [r['charging'] for r in self.motion() if r['event'] == 'rpc-6005'] == [True, False]
        return dict(prior=PRIOR, initial=old, upgraded=active, sent_3066=len(attempts), **self.verify())

    def check_bound(self, prior):
        s = self.state()
        assert s['simulated'] and s['active_map_id'] == self.mid and not s['vehicle']['owned']
        if self.case != 'complete':
            held = self.task('old', 'unknown')
            assert held['grant'] == prior['grant'] and held['segments'] == prior['segments']
            self.reject(held, 'resume')
        save(self.folder, 'after-open.json', self.state())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=SCENARIOS, default=SCENARIOS)
    parser.add_argument('--base', type=int, default=44004)
    parser.add_argument('--http', type=int, default=18960)
    parser.add_argument('--browser', action='store_true', help='使用 Windows Edge 复核旧单货物')
    args = parser.parse_args()
    if len(set(args.cases)) != len(args.cases):
        parser.error('重复场景请使用另一独立目录')
    args.folder.mkdir(parents=True)
    report = {}
    with tempfile.TemporaryDirectory(prefix='previous-') as temp:
        source = previous(Path(temp))
        for i, case in enumerate(args.cases):
            try:
                with Upgrade(
                    args.folder / case, source, args.base + i * 100, args.http + i, case, args.browser
                ) as test:
                    report[case] = test.run()
            except Exception as exc:
                import traceback

                traceback.print_exc()
                report[case] = dict(error=repr(exc))
            print(case, report[case], flush=True)
            save(args.folder, 'summary.json', report)
    if any('error' in item for item in report.values()):
        raise SystemExit(1)
