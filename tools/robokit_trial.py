"""Disposable, full HTTP/TCP trial. No vehicle or server addresses accepted."""
import argparse
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from functools import cached_property, partial
from http.client import HTTPConnection
from urllib.request import HTTPHandler, ProxyHandler, Request, build_opener
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]


class _TrialConnection(HTTPConnection):
    """Retry only a failed Windows loopback connect, before sending HTTP bytes."""

    def __init__(self, *args, evidence, **kwargs):
        super().__init__(*args, **kwargs)
        self.evidence = evidence

    def connect(self):
        for attempt, delay in enumerate((0.05, 0.20, None), 1):
            try:
                return super().connect()
            except OSError as exc:
                if self.host != '127.0.0.1' or self.sock is not None or getattr(exc, 'winerror', None) != 10055:
                    raise
                with self.evidence.open('a', encoding='utf8') as log:
                    entry = dict(ns=time.perf_counter_ns(), winerror=10055, attempt=attempt, delay_s=delay)
                    print(json.dumps(entry), file=log)
                if delay is None:
                    raise
                time.sleep(delay)


class _TrialHTTPHandler(HTTPHandler):
    def __init__(self, evidence):
        super().__init__()
        self.connection = partial(_TrialConnection, evidence=evidence)

    def http_open(self, req):
        return self.do_open(self.connection, req)


def roster(n, base=24004):
    return dict(
        mode='loopback',
        warehouse='DEMO',
        write=True,
        allow_motion=True,
        vehicles=[
            dict(
                id=f'V{i+1}',
                device=f'DEV-{i+1}',
                model='SFL-CDD20-Y',
                host='127.0.0.1',
                base=base + i * 100,
                version=2,
            )
            for i in range(n)
        ],
    )


def holding_stations(n, scenario):
    return [
        f'{label}{i}'
        for i in range(1, n + 1)
        if scenario == 'junction' or (i - 1) % 4 < 2
        for label in ('H', 'J')
    ]


def linked_stops(count):
    """Two ordinary parking locations per four-vehicle cell, checked against the unmodified trial map."""
    points = {p['instanceName']: p for p in layout(count, 'linked')['advancedPointList']}
    stops = []
    for i in range(3, count + 1, 4):
        for name, workcell in ((f'B{i}', f'D{i}'), (f'A{i + 1}', f'P{i}')):
            def distance_to(other):
                return math.hypot(*(points[name]['pos'][k] - points[other]['pos'][k] for k in ('x', 'y')))
            if (
                points[name]['className'] != 'LocationMark' or points[workcell]['className'] != 'ActionPoint'
                or distance_to(workcell) != 7 or min(distance_to(x) for x in points if x != name) <= 4.8
            ):
                raise ValueError('试验停车点未通过站型、间距及工位出口核对')
            stops.append(name)
    return stops


def layout(n, shared=False, bypass=False):
    points, edges = {}, []

    def add(k, x, y, kind='LocationMark'):
        points[k] = dict(instanceName=k, pos=dict(x=x, y=y), dir=0.1, ignoreDir=True, className=kind)

    def link(a, b):
        for s, t in ((a, b), (b, a)):
            gear = int(points[t]['className'] == 'ActionPoint' or points[s]['className'] == 'ChargePoint')
            edges.append(
                dict(
                    instanceName=s + '-' + t,
                    className='DegenerateBezier',
                    property=[
                        dict(key='direction', type='int', int32Value=gear, value=('MA==', 'MQ==')[gear])
                    ],
                    startPos=dict(instanceName=s, pos=points[s]['pos']),
                    endPos=dict(instanceName=t, pos=points[t]['pos']),
                )
            )

    if shared in ('throat', 'cross', 'junction', 'network', 'linked', 'shift', 'side'):
        # No parallel lane. H/J are ordinary marked stop lines, not new edges around the bottleneck.
        for i in range(1, n + 1):
            group, row = divmod(i - 1, 4)
            y = group * 160
            cross = shared in ('cross', 'junction') or shared in ('network', 'linked', 'shift') and group % 2
            if row < 2 or shared == 'junction':
                if cross:
                    angle = row * math.pi / (4 if shared == 'junction' else 2)
                    for label, r in [('A', -20), ('H', -12), ('J', 12), ('B', 20)]:
                        add(f'{label}{i}', round(r * math.cos(angle), 5), y + round(r * math.sin(angle), 5))
                    link(f'H{i}', f'J{i}')
                else:
                    if not row:
                        add(f'M{group}', -4, y)
                        add(f'N{group}', 4, y)
                        link(f'M{group}', f'N{group}')
                    for label, x in [('A', -20), ('H', -12), ('J', 12), ('B', 20)]:
                        add(f'{label}{i}', x, y + (-7 if not row else 7))
                    link(f'H{i}', f'M{group}')
                    link(f'N{group}', f'J{i}')
                link(f'A{i}', f'H{i}')
                link(f'J{i}', f'B{i}')
                if shared in ('shift', 'side') and row == 1:
                    # A second one-way-in-each-direction detour around each busy merge/crossing.
                    # Neither endpoint may touch the first car's through route, including its footprint.
                    x1, y1, x2, y2 = (28, y - 4, 28, y + 4) if cross else (-14, y + 14, 14, y + 14)
                    add(f'X{i}', x1, y1)
                    add(f'Y{i}', x2, y2)
                    link(f'A{i}', f'X{i}')
                    link(f'X{i}', f'Y{i}')
                    link(f'Y{i}', f'B{i}')
            elif shared in ('linked', 'shift', 'side'):
                # The two operators have an alternative to waiting on the same low-SOC
                # vehicle. Both retain a route to each task, including both exits.
                if row == 2:
                    for label, x, dy in [('A', -12, 48), ('B', 12, 68)]:
                        add(f'{label}{i}', x, y + dy)
                        add(f'CP{label}{i}', x + (-8 if x < 0 else 8), y + dy, 'ChargePoint')
                        link(f'{label}{i}', f'CP{label}{i}')
                else:
                    k = i - 1
                    add(f'A{i}', -12, y + 68)
                    add(f'B{i}', 12, y + 48)
                    link(f'A{k}', f'A{i}')
                    link(f'B{k}', f'B{i}')
                    link(f'A{k}', f'B{i}')
                    link(f'A{i}', f'B{k}')
                    add(f'P{k}', -12, y + 75, 'ActionPoint')
                    add(f'D{k}', 12, y + 75, 'ActionPoint')
                    link(f'A{i}', f'P{k}')
                    link(f'B{k}', f'D{k}')
                    add(f'CP{i}', 20, y + 48, 'ChargePoint')
                    link(f'B{i}', f'CP{i}')
                    if shared in ('shift', 'side'):
                        add(f'CPA{i}', -20, y + 68, 'ChargePoint')
                        link(f'A{i}', f'CPA{i}')
            else:
                y += 48 if row == 2 else 68
                add(f'A{i}', -12, y)
                add(f'B{i}', 12, y)
                link(f'A{i}', f'B{i}')
                if row == 2:
                    for label, x, start in [('P', -12, 'A'), ('D', 12, 'B')]:
                        add(f'{label}{i}', x, y + 7, 'ActionPoint')
                        link(f'{start}{i}', f'{label}{i}')
                else:
                    add(f'CP{i}', 20, y, 'ChargePoint')
                    link(f'B{i}', f'CP{i}')
            if shared == 'network' and row != 3 or shared in ('linked', 'shift', 'side') and row < 2:
                for side, sign in [('A', -1), ('B', 1)]:
                    station = f'{side}{i}'
                    coord = points[station]['pos']
                    cp = f'CP{side}{i}'
                    vertical = cross and row == 1
                    add(
                        cp,
                        coord['x'] + (0 if vertical else sign * 8),
                        coord['y'] + (sign * 8 if vertical else 0),
                        'ChargePoint',
                    )
                    link(station, cp)
        return dict(
            header=dict(mapName='traffic', version='1.0.6'),
            advancedPointList=list(points.values()),
            advancedCurveList=edges,
        )

    if shared == 'mixed':
        for i in range(1, n + 1):
            g = (i - 1) // 4
            row = (i - 1) % 4
            y = g * 60 + row * 13
            add(f'A{i}', 0, y)
            add(f'B{i}', 24, y)
            if row == 0:
                add(f'M{g}', 8, y + 6.5)
                add(f'N{g}', 16, y + 6.5)
                link(f'M{g}', f'N{g}')
            if row <= 1:
                link(f'A{i}', f'M{g}')
                link(f'N{g}', f'B{i}')
                if bypass and row == 1:
                    add(f'X{g}', 6, y + 7)
                    add(f'Y{g}', 18, y + 7)
                    link(f'A{i}', f'X{g}')
                    link(f'X{g}', f'Y{g}')
                    link(f'Y{g}', f'B{i}')
            else:
                link(f'A{i}', f'B{i}')
                if row == 2:
                    add(f'P{i}', 0, y + 6, 'ActionPoint')
                    add(f'D{i}', 24, y + 6, 'ActionPoint')
                    link(f'A{i}', f'P{i}')
                    link(f'B{i}', f'D{i}')
                else:
                    add(f'CP{i}', 32, y, 'ChargePoint')
                    link(f'B{i}', f'CP{i}')
        return dict(
            header=dict(mapName='mixed', version='1.0.6'),
            advancedPointList=list(points.values()),
            advancedCurveList=edges,
        )
    if shared:
        add('M', 8, 4)
        add('N', 16, 4)
        link('M', 'N')
    for i in range(1, n + 1):
        y = 8 * (i - 1)
        add(f'A{i}', 0, y)
        add(f'B{i}', 24 if shared else 8, y)
        if shared:
            link(f'A{i}', 'M')
            link('N', f'B{i}')
        else:
            link(f'A{i}', f'B{i}')
    if n == 1 and not shared:
        for k, x, y, kind in [
            ('P', 0, 7, 'ActionPoint'),
            ('D', 8, 7, 'ActionPoint'),
            ('CP', 16, 0, 'ChargePoint'),
        ]:
            add(k, x, y, kind)
        link('A1', 'P')
        link('B1', 'D')
        link('B1', 'CP')
    return dict(
        header=dict(mapName='plant', version='1.0.6'),
        advancedPointList=list(points.values()),
        advancedCurveList=edges,
    )


def wait(check, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.12)
    raise TimeoutError(str(result))


class Trial:
    def __init__(self, folder, n=1, base=24004, http=18461, drop=False, speed=8):
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=False)
        self.bypass = False
        self.stream = False
        self.n, self.base, self.http, self.drop, self.speed = n, base, http, drop, speed
        self.url = f'http://127.0.0.1:{http}'
        self.config = self.folder / 'config.json'
        self.config.write_text(json.dumps(roster(n, base)), encoding='utf8')
        self.db = self.folder / 'runtime.db'
        self.charge_rate = 0.12
        self.start_low = False
        self.drain = 0.001
        self.children = []
        self.controller_args = []
        self.motion_audit = False
        self.controller_groups = None
        self.compact_tracks = False
        self.log = (self.folder / 'process.log').open('wb')

    def spawn(self, *args):
        marker = None
        supervised = '--exit-on-stdin-close' in args
        if args[0] == 'console/sim/robokit_controller.py':
            marker = self.folder / f'controller-{len(self.children)}.ready'
            args = (*args, '--ready-file', marker)
        p = subprocess.Popen(
            [sys.executable, '-X', 'utf8', '-X', 'faulthandler', '-B', '-u', *map(str, args)],
            stdin=subprocess.PIPE if supervised else None,
            # Ctrl+C must reach the launcher first. It takes a last snapshot and then
            # closes the service pipe, followed by the controller's checkpoint pipe.
            start_new_session=supervised and os.name == 'posix',
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if supervised and os.name == 'nt' else 0,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            cwd=ROOT,
        )
        self.children.append(p)
        if marker is not None:

            def bound():
                if p.poll() is not None:
                    raise RuntimeError(f'controller {p.pid} did not bind, see process.log')
                return marker.exists() and marker.read_text(encoding='ascii').strip() == str(p.pid)

            wait(bound, 30)
        return p

    def with_witness(self):
        """Capture full packets and activity for a single short browser deployment."""
        if self.n > 20 or self.motion_audit or '--motion-log' in self.controller_args:
            raise ValueError('完整抓包仅用于单进程回环浏览器复核')
        self.controller_args.extend(
            ('--wire-log', self.folder / 'wire.jsonl', '--motion-log', self.folder / 'motion.jsonl')
        )
        return self

    @cached_property
    def _http(self):
        # Inventory and browser clients share this API without launching a trial.
        return build_opener(ProxyHandler({}), _TrialHTTPHandler(self.folder / 'connect-errors.jsonl'))

    def api(self, path, body=None):
        try:
            with self._http.open(
                Request(
                    self.url + '/api/' + path,
                    None if body is None else json.dumps(body).encode(),
                    {'Content-Type': 'application/json'},
                ),
                timeout=90,
            ) as r:
                return json.load(r)
        except HTTPError as exc:
            raise ValueError(exc.code, exc.read().decode()) from exc

    def command(self, op, vehicle='V1', **kw):
        return self.api('field/controller', dict(vehicle=vehicle, op=op, **kw))

    def state(self):
        return self.api('field/state')

    def deployment_ready(self, status):
        return status['online'] == self.n

    def server(self):
        self.child = self.spawn(
            'console/app.py',
            '--mode',
            'field',
            '--robokit-config',
            self.config,
            *(['--robokit-acceptance', self.acceptance] if getattr(self, 'acceptance', None) else []),
            '--enable-robokit',
            '--port',
            self.http,
            '--db',
            self.db,
        )

        def ready():
            if self.child.poll() is not None or any(peer.poll() is not None for peer in self.peers):
                raise RuntimeError('check process.log')
            try:
                status = self.api('health')
                return status['pid'] == self.child.pid and self.deployment_ready(status)
            except OSError:
                return False

        wait(ready, 30)

    def __enter__(self):
        try:
            if self.compact_tracks:
                (self.folder / 'tracks').mkdir()
                self.motion_audit = True
            groups = self.controller_groups or [(i, min(20, self.n - i), []) for i in range(0, self.n, 20)]
            self.peers = [
                self.spawn(
                    'console/sim/robokit_controller.py',
                    '--base',
                    self.base + i * 100,
                    '--count',
                    size,
                    '--first',
                    i + 1,
                    '--charge-rate',
                    self.charge_rate,
                    '--speed',
                    self.speed,
                    '--drain',
                    self.drain,
                    *(['--start-low'] if self.start_low else []),
                    '--accept-log',
                    self.folder / f'accepted-{i}.jsonl',
                    *(['--motion-log', self.folder / f'motion-{i}.jsonl'] if self.motion_audit else []),
                    *(['--track-dir', self.folder / 'tracks'] if self.compact_tracks else []),
                    *(['--drop-reply'] if self.drop else []),
                    *self.controller_args,
                    *options,
                )
                for i, size, options in groups
            ]
            self.server()
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *args):
        for p in reversed(self.children):
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=12)
        self.log.close()

    def provision(self, shared=False):
        for i in range(1, self.n + 1):
            self.command('acquire', f'V{i}')
        wait(lambda: all(u['owned'] for u in self.state()['vehicles'].values()))
        self.command('scan')
        self.command('finish')
        raw = self.command('result')
        data = self.api('maps/%s/edit' % raw['id'])['map']
        data.update(layout(self.n, shared, self.bypass))
        self.mid = self.api('maps/%s/edit' % raw['id'], dict(map=data, use=True))['id']
        self.api('field/map-application', dict(id=self.mid))
        for i in range(1, self.n + 1):
            self.command('locate', f'V{i}', station=f'A{i}', angle=0.1, map_id=self.mid)
        wait(lambda: self.api('health')['dispatch_ready'])
        return self.mid

    def orders(self, orders):
        return self.api('field/fleet/tasks', dict(map_id=self.mid, orders=orders))

    def report(self):
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            jobs = [json.loads(r[0]) for r in db.execute('SELECT body FROM rk_jobs ORDER BY seq')]
            expected = {}
            for name, body in db.execute('SELECT vehicle,segments FROM rk_intents'):
                ids = [s['task_id'] for s in json.loads(body)]
                if ids[0] in expected:
                    raise ValueError('duplicate intent ID')
                expected[ids[0]] = (name, ids)
        elapsed = sorted((j['output_ns'] - j['received_ns']) / 1e6 for j in jobs if j.get('output_ns'))
        out = dict(
            n=self.n,
            jobs=len(jobs),
            within=sum(t <= 1000 for t in elapsed),
            no_output=len(jobs) - len(elapsed),
            completed=sum(j['state'] == 'succeeded' for j in jobs),
            p95_ms=round(elapsed[(95 * len(elapsed) - 1) // 100], 2) if elapsed else None,
            max_ms=round(max(elapsed), 2) if elapsed else None,
        )
        # All child processes share the same host monotonic clock. No wire extension.
        accepted = {}
        duplicates = []
        for path in self.folder.glob('accepted-*.jsonl'):
            for line in path.read_text(encoding='utf8').splitlines():
                event = json.loads(line)
                for key in event['ids']:
                    if key in accepted:
                        duplicates.append(key)
                    accepted[key] = event
        for job in jobs:
            event = accepted.get(job.get('command'))
            if event:
                job['accepted_ns'] = event['accepted_ns']
                job['accepted_by'] = event['vehicle']
        # Compare every accepted leg and its vehicle, not just the first command per job.
        actual = {
            k: (event['vehicle'], event['ids']) for k, event in accepted.items() if event['ids'][0] == k
        }
        out.update(
            legs=len(actual),
            segment_ids=len(accepted),
            leg_mismatch=sum(expected.get(k) != actual.get(k) for k in expected.keys() | actual.keys()),
        )
        arrivals = sorted((j['accepted_ns'] - j['received_ns']) / 1e6 for j in jobs if 'accepted_ns' in j)
        out.update(
            accepted=len(arrivals),
            duplicate_ids=len(duplicates),
            peer_within=sum(t <= 1000 for t in arrivals),
            peer_p95_ms=round(arrivals[(95 * len(arrivals) - 1) // 100], 2) if arrivals else None,
        )
        timings = {
            j['id']: dict(
                received_ns=j['received_ns'],
                planned_ns=j.get('planned_ns'),
                commit_ns=j.get('commit_ns'),
                output_ns=j.get('output_ns'),
                accepted_ns=j.get('accepted_ns'),
                command=j.get('command'),
                complete_ns=j.get('complete_ns'),
                op='segment' if j.get('output_ns') else None,
            )
            for j in jobs
        }
        (self.folder / 'timings.json').write_text(json.dumps(timings, indent=2), encoding='utf8')
        (self.folder / 'result.json').write_text(
            json.dumps(dict(summary=out, records=jobs), indent=2), encoding='utf8'
        )
        print(out, flush=True)
        return out


def process_sample(child):
    proc = Path(f'/proc/{child.pid}')
    if not (proc / 'stat').is_file():
        return None
    fields = (proc / 'stat').read_text().split(') ', 1)[1].split()
    return dict(
        ns=time.monotonic_ns(),
        cpu_s=(int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK'),
        rss_bytes=int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
        threads=int(fields[17]),
        fd=len(list((proc / 'fd').iterdir())),
        logical_cpu=os.cpu_count(),
    )


def run(t, shared, rounds, auto=False):
    with t:
        try:
            t.provision(shared)
            samples = []

            def order_at(r, i):
                order = dict(id=f'o{r}-{i}', target=('A' if r % 2 else 'B') + str(i), robot=f'V{i}')
                if shared in ('mixed', 'throat', 'cross', 'network', 'linked') and not r % 2:
                    if i % 4 == 3:
                        order.update(type='transport', pickup=f'P{i}', target=f'D{i}', exit=f'B{i}')
                    elif i % 4 == 0:
                        order.update(type='charge', target=f'CP{i}', exit=f'B{i}')
                if auto:
                    order.pop('robot')
                return order

            # Vehicles 1/2 in each group share an aisle. The transport and charging
            # lanes have independent cycles. Never select a vehicle in the driver for --auto.
            groups = [tuple(range(1, t.n + 1))]
            if t.stream:
                groups = [g for i in range(1, t.n + 1, 4) for g in [(i, i + 1), (i + 2,), (i + 3,)]]
            sent = {g: 0 for g in groups}
            active = {g: set() for g in groups}
            batches = []

            def feed():
                sample = process_sample(t.child)
                if sample:
                    samples.append(sample)
                pending = {
                    j['id']
                    for j in t.state()['tasks']
                    if j['state'] not in ('succeeded', 'cancelled', 'failed', 'rejected')
                }
                batch = []
                for group, r in sent.items():
                    if r >= rounds or active[group] & pending:
                        continue
                    items = [order_at(r, i) for i in group]
                    batch.extend(items)
                    active[group] = {j['id'] for j in items}
                    sent[group] += 1
                if batch:
                    batches.append(
                        dict(
                            ns=time.perf_counter_ns(),
                            prior_open=len(pending),
                            orders=[x['id'] for x in batch],
                        )
                    )
                    t.orders(batch)
                return not pending and not batch

            try:
                wait(feed, rounds * max(60, 30 * t.n if shared is True else 90))
            finally:
                (t.folder / 'arrivals.json').write_text(json.dumps(batches), encoding='utf8')
                (t.folder / 'resources.json').write_text(json.dumps(samples), encoding='utf8')
            report = t.report()
            with sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True) as db:
                saved = {k: json.loads(v) for k, v in db.execute('SELECT id,body FROM rk_jobs')}
            received = {key for key, j in saved.items() if not j.get('energy')}
            assert received == {f'o{r}-{i}' for r in range(rounds) for i in range(1, t.n + 1)}
            assert (
                report['completed'] == report['accepted'] == len(saved)
                and not report['leg_mismatch']
                and not report['duplicate_ids']
                and not report['no_output']
            ), report
        except BaseException:
            t.report()
            (t.folder / 'failure.json').write_text(json.dumps(t.state(), indent=2), encoding='utf8')
            raise


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('folder')
    p.add_argument('--count', type=int, default=1)
    p.add_argument('--base', type=int, default=24004)
    p.add_argument('--http', type=int, default=18461)
    p.add_argument('--shared', action='store_true')
    p.add_argument('--mixed', action='store_true')
    p.add_argument('--rounds', type=int, default=1)
    p.add_argument('--drop', action='store_true')
    p.add_argument('--motion-audit', action='store_true', help='另存每个控制器进程的独立位置、作业与充电轨迹')
    p.add_argument('--auto', action='store_true')
    p.add_argument('--speed', type=float, default=8.0)
    p.add_argument('--traffic', choices=('throat', 'cross', 'junction', 'network', 'linked'))
    p.add_argument('--strategy', choices=('classic', 'distance', 'balanced', 'adaptive'), default='adaptive')
    p.add_argument('--forecast', action='store_true', help='每四车第三辆初始电量 21%%，按来单行程预测补能')
    p.add_argument('--start-low', action='store_true', help='每四车第三辆初始电量 18%%，立即触发低电策略')
    p.add_argument('--whole-route', action='store_true', help='同图全程互斥对照')
    p.add_argument('--clearance', action='store_true', help='在车道远端 H/J 停稳核实后分段清场，须保留运动记录')
    p.add_argument('--linked-stops', action='store_true', help='在互通图启用已经核实的普通工位外停车点')
    p.add_argument('--handoff', action='store_true', help='原始无旁路混合图在 M/N 停稳交接')
    p.add_argument('--bypass', action='store_true', help='混合场景为每组增加可选绕行路线')
    p.add_argument('--stream', action='store_true', help='混合场景分区滚动到单，不等待全场清空')
    p.add_argument('--shortest-only', action='store_true', help='同图仅等待主路的对照')
    args = p.parse_args()
    if args.linked_stops and (args.traffic != 'linked' or not args.clearance):
        p.error('--linked-stops 需配合 --traffic linked 和 --clearance')
    if args.traffic == 'linked' and (not args.auto or args.count % 4):
        p.error('互通对照采用自动选车，数量须为 4 的倍数')
    if (args.forecast or args.start_low) and (
        args.traffic not in ('network', 'linked')
        or not args.auto
        or args.count % 4
        or args.forecast
        and args.start_low
    ):
        p.error('补能试验在四车分组 network 或 linked 进行，启用自动选车并选择一种初始电量')
    if args.clearance and (not args.traffic or args.whole_route or not args.motion_audit):
        p.error('--clearance 需同时启用 --traffic 和 --motion-audit，不能使用 --whole-route')
    if args.handoff and (not args.mixed or args.bypass or args.whole_route):
        p.error('交接仅用于原始 --mixed 无旁路布局')
    if args.traffic and (args.mixed or args.shared or args.bypass):
        p.error('交通样例不能与其他布局混用')
    if args.traffic == 'junction' and args.stream:
        p.error('四向交叉采用整组到单')
    if args.stream and (not (args.mixed or args.traffic) or args.count % 4):
        p.error('--stream 需要 --mixed 且车辆数是 4 的倍数')
    if args.rounds < 1:
        p.error('轮数须为正')
    if args.bypass and not args.mixed:
        p.error('绕行对照使用 --mixed')
    trial = Trial(args.folder, args.count, args.base, args.http, args.drop, args.speed)
    trial.bypass = args.bypass
    trial.stream = args.stream
    trial.motion_audit = args.motion_audit
    settings = roster(args.count, args.base)
    settings['dispatch_policy'] = dict(mode=args.strategy)
    trial.start_low = args.start_low
    if args.forecast:
        for i in range(3, args.count + 1, 4):
            trial.controller_args += ['--initial-soc', f'V{i}=0.21']
    if args.forecast or args.start_low:
        settings['auto_charge'] = True
    settings['reroute'] = not args.shortest_only
    if args.handoff:
        lines = [f'{label}{i}' for i in range((args.count + 3) // 4) for label in ('M', 'N')]
        settings.update(holding_stations=lines, clearance_stations=lines)
    if args.traffic and not args.whole_route:
        settings['holding_stations'] = holding_stations(args.count, args.traffic)
        if args.linked_stops:
            settings['holding_stations'].extend(linked_stops(args.count))
        if args.clearance:
            settings['clearance_stations'] = list(settings['holding_stations'])
    trial.config.write_text(json.dumps(settings), encoding='utf8')
    (trial.folder / 'options.json').write_text(json.dumps(vars(args)), encoding='utf8')
    run(
        trial,
        args.traffic or ('mixed' if args.mixed else args.shared),
        args.rounds,
        args.auto,
    )
