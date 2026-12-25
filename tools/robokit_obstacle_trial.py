"""World/body obstacles, controller rejection, alternate path and uncertain writes on isolated TCP."""
import argparse
import base64
from collections import Counter
import json
import math
from pathlib import Path
import socket
import sqlite3
import struct
import time

from robokit_fault_trial import stop_test_process
from robokit_protocol_trial import read_exact
from robokit_trial import Trial, roster, wait


def box(name, x, y):
    return dict(
        name=name,
        x1=x - 0.3,
        y1=y - 0.8,
        x2=x + 0.3,
        y2=y - 0.8,
        x3=x + 0.3,
        y3=y + 0.8,
        x4=x - 0.3,
        y4=y + 0.8,
    )


def rejected(action):
    try:
        action()
    except ValueError as exc:
        assert exc.args[0] in (400, 409, 502, 503), exc.args
        return exc.args
    raise AssertionError('expected refusal')


def exchange(conn, seq, op, body):
    raw = json.dumps(body).encode('utf8')
    conn.sendall(struct.pack('>BBHIH6x', 90, 2, seq, len(raw), op) + raw)
    start, version, reply_seq, size, rpc, request = struct.unpack('>BBHIHH4x', read_exact(conn, 16))
    assert (start, version, reply_seq, rpc, request) == (90, 2, seq, op + 10000, op)
    assert size < 100000
    return json.loads(read_exact(conn, size) or b'{}')


class Obstacles(Trial):
    def __init__(self, folder, base, http, case, edge=False):
        super().__init__(folder, 2 if case == 'bypass' else 1, base, http, speed=8)
        data = roster(self.n, self.base)
        data['vehicles'][0]['interfaces'] = ['obstacles']
        self.config.write_text(json.dumps(data), encoding='utf8')
        self.controller_args = ['--state-dir', self.folder / 'peer', '--wire-log', self.folder / 'wire.jsonl']
        if case in ('lost-obstacle', 'miss-obstacle', 'shift-obstacle'):
            self.controller_args.extend(['--fault', case])
        self.motion_audit = True
        self.evidence = dict(case=case, requests=[])
        self.case = case
        self.edge = edge

    def changes(self, action, params, ticket):
        request = dict(
            action=action,
            parameters=params,
            map_id=self.mid,
            revision=1,
            confirm=True,
            reason='isolated obstacle trial',
            ticket=ticket,
        )
        row = dict(request=request)
        self.evidence['requests'].append(row)
        try:
            row['reply'] = self.command('device', **request)
            return row['reply']
        except ValueError as exc:
            row['error'] = exc.args
            raise

    def fresh(self, n):
        def check():
            view = self.state()['user_obstacles']
            if (
                view['verified']
                and view['map_id'] == self.mid
                and len(view['regions']) == view['protected'] == n
            ):
                return view

        return wait(check)

    def restart(self, both, fault=None):
        stop_test_process(self.child)
        if both:
            stop_test_process(self.peers[0])
            self.peers = [
                self.spawn(
                    'console/sim/robokit_controller.py',
                    '--base',
                    self.base,
                    '--speed',
                    self.speed,
                    '--state-dir',
                    self.folder / 'peer',
                    '--wire-log',
                    self.folder / 'wire2.jsonl',
                    '--motion-log',
                    self.folder / 'motion-1.jsonl',
                    '--accept-log',
                    self.folder / 'accepted-1.jsonl',
                    *(['--fault', fault] if fault else []),
                )
            ]
        self.server()
        wait(lambda: self.command('status')['lock']['locked'] is False)
        self.command('acquire')
        wait(lambda: self.state()['vehicle']['owned'])

    def check_wait(self, key):
        self.orders([dict(id=key, robot='V1', target='B1')])

        def blocked():
            s = self.state()
            assert not s['error'], s['error']
            return next(
                (
                    j
                    for j in s['tasks']
                    if j['id'] == key
                    and j['state'] == 'queued'
                    and '动态障碍物' in (j.get('detail', '') + s['hold'])
                ),
                None,
            )

        wait(blocked)
        time.sleep(0.6)
        j = blocked()
        assert j and not j.get('output_ns') and self.state()['vehicle']['station'] == 'A1'
        assert not any(p.stat().st_size for p in self.folder.glob('accepted-*.jsonl'))
        self.evidence[key] = j
        self.api(
            'field/fleet/tasks', dict(id=key, operation='cancel', map_id=self.mid, revision=j['revision'])
        )
        assert any(j['id'] == key and j['state'] == 'cancelled' for j in self.state()['tasks'])

    def direct(self, outside=False):
        # Release the service lock first. A separate loopback client checks the controller in isolation.
        self.command('release')
        wait(lambda: not self.state()['vehicle']['owned'])
        with socket.create_connection(('127.0.0.1', self.base + 3), timeout=3) as owner:
            assert exchange(owner, 1, 4005, dict(nick_name='isolated-test')).get('ret_code', 0) == 0
            if outside:
                assert exchange(owner, 2, 4351, box('external', 4, 0)).get('ret_code', 0) == 0
            else:
                with socket.create_connection(('127.0.0.1', self.base + 2), timeout=3) as movement:
                    reply = exchange(
                        movement,
                        2,
                        3066,
                        dict(move_task_list=[dict(task_id='must-refuse', source_id='A1', id='B1')]),
                    )
                    assert reply['ret_code'] == 40001, reply
                    self.evidence['independent_rejection'] = reply
            assert exchange(owner, 3, 4006, {}).get('ret_code', 0) == 0
        self.command('acquire')
        wait(lambda: self.state()['vehicle']['owned'])

    def position_page(self, pending=False):
        if not self.edge:
            return
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as runner:
            browser = runner.chromium.launch(channel='msedge')
            page = browser.new_page(viewport=dict(width=1440, height=960))
            page.set_default_timeout(9000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(self.url + '/vehicles/1/debug')
            page.locator('#tab-position').click()
            canvas = page.locator('#map-canvas')
            label = page.locator('#debug-position-obstacles')
            expect(canvas).to_have_attribute('data-vehicle-visible', 'true')
            expect(label).to_have_text('动态障碍物待核对' if pending else '已核实动态障碍物 1 处')
            expect(canvas).to_have_attribute('data-user-obstacles', '0' if pending else '1')
            result = {'label': label.inner_text(), 'count': canvas.get_attribute('data-user-obstacles')}
            page.screenshot(path=self.folder / 'position.png', full_page=True)
            expect(page.locator('#debug-position-panel [data-debug-action=forward]')).to_be_disabled()
            if pending:
                review = page.locator('[data-rk=verify_obstacles]')
                expect(review).to_be_enabled()
                posts = []
                page.on(
                    'request', lambda req: posts.append(req.post_data_json) if req.method == 'POST' else None
                )
                page.once('dialog', lambda prompt: prompt.dismiss())
                review.click()
                assert not posts and self.state()['user_obstacles']['pending']['ticket'] == 'recover-01'

                def confirm(dialog):
                    assert 'recover-01' in dialog.message
                    if dialog.type == 'prompt':
                        dialog.accept('已核对车辆和地图，按原票据复核')
                    else:
                        dialog.accept()

                page.on('dialog', confirm)
                with page.expect_response(
                    lambda r: r.url == self.url + '/api/field/controller' and r.request.method == 'POST'
                ) as response:
                    review.click()
                result['review'] = response.value.json()
                assert len(posts) == 1 and posts[0]['op'] == 'verify_obstacles'
                result['post'] = posts[0]
                expect(page.locator('#rk-result')).to_contain_text('已核实目标障碍物清单，未重发')
                expect(review).to_be_hidden()
                expect(canvas).to_have_attribute('data-user-obstacles', '1')
                page.screenshot(path=self.folder / 'reviewed.png', full_page=True)
            else:
                # Check that actual polygon pixels survive zoom and disappear with stale feedback.
                script = """canvas => {
                  const d = canvas.getContext('2d').getImageData(0,0,canvas.width,canvas.height).data;
                  let n = 0;
                  for (let i=0;i<d.length;i+=4)
                    if(d[i]===180 && d[i+1]===71 && d[i+2]===19 && d[i+3]===255) n++;
                  return n;
                }"""
                result['pixels'] = canvas.evaluate(script)
                page.locator('#zoom-in').click()
                expect(page.locator('#map-scale')).to_contain_text('125%')
                result['zoom_pixels'] = canvas.evaluate(script)
                assert result['pixels'] > 0 and result['zoom_pixels'] > 0, result
                expect(page.locator('#debug-control-status')).to_contain_text('动态障碍物限制')
                page.context.set_offline(True)
                expect(canvas).to_have_attribute('data-user-obstacles', '0')
                expect(canvas).to_have_attribute('data-vehicle-visible', 'false')
                assert canvas.evaluate(script) == 0
                result['offline'] = label.inner_text()
                page.screenshot(path=self.folder / 'offline.png', full_page=True)
                page.context.set_offline(False)
                expect(canvas).to_have_attribute('data-user-obstacles', '1', timeout=10000)
                result['reconnected'] = label.inner_text()
            assert not errors, errors
            browser.close()
        self.evidence['browser'] = result

    def close_lane(self):
        assert self.changes('world_obstacles', box('closed', 4, 0), 'close-01')['confirmed']
        self.evidence['registered'] = self.fresh(1)
        self.position_page()
        self.evidence['invalid'] = [
            rejected(lambda: self.changes('world_obstacles', box('closed', 6, 0), 'overwrite')),
            rejected(lambda: self.changes('remove_obstacles', {}, 'clear-all')),
            rejected(lambda: self.command('translate', amount=0.1)),
            rejected(lambda: self.command('scan')),
            rejected(lambda: self.api('field/map-application', dict(id=self.mid))),
        ]
        self.direct()
        self.check_wait('blocked')
        self.restart(True)
        self.evidence['restored'] = self.fresh(1)
        assert self.evidence['registered'] == self.evidence['restored']
        self.check_wait('after-restart')
        assert self.changes('remove_obstacles', dict(name='closed'), 'open-01')['confirmed']
        self.direct(outside=True)
        self.check_wait('unexpected')
        assert self.changes('remove_obstacles', dict(name='external'), 'open-02')['confirmed']

    def detour(self):
        assert self.changes('world_obstacles', box('throat', 0, 0), 'middle')['confirmed']
        self.evidence['registered'] = self.fresh(1)
        self.orders([dict(id='detour', robot='V2', target='B2')])

        def finished():
            j = self.state()['tasks'][0]
            return j if j['state'] == 'succeeded' else None

        job = wait(finished, 35)
        assert job['vehicle'] == 'V2' and [s['id'] for s in job['segments']] == ['X2', 'Y2', 'B2'], job
        self.evidence['detour'] = job

    def uncertain(self):
        ticket = 'recover-01'
        if self.case == 'shift-obstacle':
            assert self.changes('body_obstacles', box('body', 4, 0), ticket)['confirmed'] is False
        else:
            rejected(lambda: self.changes('body_obstacles', box('body', 4, 0), ticket))
        view = self.state()['user_obstacles']
        assert view['pending']['ticket'] == ticket and not view['verified'] and not view['regions']
        self.evidence['uncertain'] = view
        args = dict(
            ticket=ticket, confirm=True, revision=1, map_id=self.mid, reason='compare two fresh stops'
        )
        self.evidence['frozen'] = [
            rejected(lambda: self.orders([dict(id='no-pass', target='B1')])),
            rejected(lambda: self.command('verify_obstacles', **dict(args, ticket='wrong'))),
            rejected(lambda: self.command('verify_obstacles', **dict(args, revision=2))),
            rejected(lambda: self.command('verify_obstacles', **dict(args, confirm=False))),
            rejected(lambda: self.changes('remove_obstacles', dict(name='body'), 'early-remove')),
        ]
        self.restart(False)
        assert self.state()['user_obstacles']['pending'] == view['pending']
        if self.edge and self.case == 'shift-obstacle':
            self.position_page(True)
            outcome = self.evidence['browser']['review']
        else:
            if self.case == 'lost-obstacle':
                assert self.command('soft_stop')['confirmed']
            outcome = self.command('verify_obstacles', **args)
            if self.case == 'lost-obstacle':
                assert self.state()['vehicle']['soft']
                assert self.command('soft_reset', confirm=True)['confirmed']
        self.evidence['review'] = outcome
        applied = self.case != 'miss-obstacle'
        assert (
            outcome['state'] == ('verified' if applied else 'not_applied') and outcome['confirmed'] is applied
        )
        rejected(lambda: self.command('verify_obstacles', **args))
        if applied:
            record = self.fresh(1)['regions'][0]
            self.evidence['transformed'] = record
            a, b = record['points'][0]
            assert (
                math.dist(
                    (a, b),
                    (3.7 * math.cos(0.1) + 0.8 * math.sin(0.1), 3.7 * math.sin(0.1) - 0.8 * math.cos(0.1)),
                )
                < 1e-5
            )
            self.check_wait('body-cross')
            assert self.changes('remove_obstacles', dict(name='body'), 'open-03')['confirmed']

    def removal(self):
        applied = self.case == 'lost-removal'
        assert self.changes('world_obstacles', box('original', 4, 0), 'initial-01')['confirmed']
        self.evidence['registered'] = self.fresh(1)
        self.restart(True, 'lost-obstacle' if applied else 'miss-obstacle')
        self.fresh(1)
        rejected(lambda: self.changes('remove_obstacles', dict(name='original'), 'remove-01'))
        self.restart(False)
        view = self.state()['user_obstacles']
        assert view['protected'] == 1 and not view['verified'] and view['pending']['op'] == 4352
        self.evidence['uncertain'] = view
        rejected(lambda: self.orders([dict(id='no-early-grant', target='B1')]))
        result = self.command(
            'verify_obstacles',
            ticket='remove-01',
            confirm=True,
            map_id=self.mid,
            revision=1,
            reason='reconcile named removal',
        )
        assert result['state'] == ('verified' if applied else 'not_applied')
        self.evidence['review'] = result
        if not applied:
            assert self.fresh(1) == self.evidence['registered']
            self.check_wait('retained')
            assert self.changes('remove_obstacles', dict(name='original'), 'remove-02')['confirmed']

    def run(self):
        self.provision('side' if self.n == 2 else False)
        if self.n == 2:
            self.detour()
        else:
            if self.case == 'barrier':
                self.close_lane()
            elif self.case.endswith('-removal'):
                self.removal()
            else:
                self.uncertain()
            view = self.state()['user_obstacles']
            assert not view['pending'] and not view['protected']
            self.orders([dict(id='clear', robot='V1', target='B1')])
            wait(
                lambda: any(j['id'] == 'clear' and j['state'] == 'succeeded' for j in self.state()['tasks']),
                30,
            )
        self.evidence['final'] = self.state()
        stats = self.report()
        assert (
            stats['accepted'] == stats['completed'] == 1
            and not stats['duplicate_ids']
            and not stats['leg_mismatch']
        )
        self.evidence['stats'] = stats

    def audit(self):
        traffic = Counter()
        for path in self.folder.glob('wire*.jsonl'):
            for row in map(json.loads, path.read_text(encoding='utf8').splitlines()):
                data = base64.b64decode(row['frame'], validate=True)
                if row['direction'] == 'rx':
                    traffic[int.from_bytes(data[8:10], 'big')] += 1
        assert traffic[1019] and traffic[3066] == (2 if self.case == 'barrier' else 1)
        assert not any(traffic[k] for k in (2010, 3051, 3055, 3056, 3058, 3106))
        assert traffic[4351] + traffic[4350] == (2 if self.case == 'barrier' else 1)
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            ops = db.execute('SELECT ticket,vehicle,api,state FROM rk_device_ops ORDER BY rowid').fetchall()
            assert all(state in ('verified', 'not_applied') for _, _, _, state in ops)
            assert len(ops) == (
                3
                if self.case in ('barrier', 'miss-removal')
                else 1
                if self.case in ('bypass', 'miss-obstacle')
                else 2
            )
            assert traffic[4352] == sum(api == 4352 for _, _, api, _ in ops)
        self.evidence.update(wire_counts=traffic, persisted=ops)
        (self.folder / 'evidence.json').write_text(
            json.dumps(self.evidence, indent=2, ensure_ascii=False), encoding='utf8'
        )


def run(folder, base, http, edge=False):
    folder.mkdir(parents=True, exist_ok=False)
    cases = [
        'barrier',
        'bypass',
        'lost-obstacle',
        'miss-obstacle',
        'shift-obstacle',
        'lost-removal',
        'miss-removal',
    ]
    for i, case in enumerate(cases):
        with Obstacles(folder / case, base + 200 * i, http + i, case, edge) as trial:
            trial.run()
        trial.audit()
        print(case, trial.evidence['persisted'], flush=True)
    (folder / 'summary.json').write_text(json.dumps(cases, indent=2), encoding='utf8')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--base', type=int, default=47604)
    p.add_argument('--http', type=int, default=18685)
    p.add_argument('--edge', action='store_true', help='also verify position overlays in local Edge')
    args = p.parse_args()
    if not __debug__:
        p.error('audit assertions require Python without -O')
    run(args.folder, args.base, args.http, args.edge)
