"""Disposable, full HTTP/TCP trial. No vehicle or server addresses accepted."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]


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


def layout(n, shared=False):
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
        self.n, self.base, self.http, self.drop, self.speed = n, base, http, drop, speed
        self.url = f'http://127.0.0.1:{http}'
        self.config = self.folder / 'config.json'
        self.config.write_text(json.dumps(roster(n, base)), encoding='utf8')
        self.db = self.folder / 'runtime.db'
        self.charge_rate = 0.12
        self.children = []
        self.log = (self.folder / 'process.log').open('wb')

    def spawn(self, *args):
        p = subprocess.Popen(
            [sys.executable, '-X', 'utf8', '-B', '-u', *map(str, args)],
            stdout=self.log,
            stderr=subprocess.STDOUT,
            cwd=ROOT,
        )
        self.children.append(p)
        return p

    def api(self, path, body=None):
        try:
            with urlopen(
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

    def server(self):
        self.child = self.spawn(
            'console/app.py',
            '--mode',
            'field',
            '--robokit-config',
            self.config,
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
                return status['pid'] == self.child.pid and status['online'] == self.n
            except OSError:
                return False

        wait(ready, 30)

    def __enter__(self):
        try:
            self.peers = [
                self.spawn(
                    'console/sim/robokit_controller.py',
                    '--base',
                    self.base + i * 100,
                    '--count',
                    min(20, self.n - i),
                    '--first',
                    i + 1,
                    '--charge-rate',
                    self.charge_rate,
                    '--speed',
                    self.speed,
                    *(['--drop-reply'] if self.drop else []),
                )
                for i in range(0, self.n, 20)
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
        data.update(layout(self.n, shared))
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
        timings = {
            j['id']: dict(
                received_ns=j['received_ns'],
                commit_ns=j.get('commit_ns'),
                output_ns=j.get('output_ns'),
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

            def idle():
                sample = process_sample(t.child)
                if sample:
                    samples.append(sample)
                state = t.state()
                return not any(
                    j['state'] not in ('succeeded', 'cancelled', 'failed', 'rejected') for j in state['tasks']
                )

            for r in range(rounds):
                orders = []
                for i in range(1, t.n + 1):
                    order = dict(id=f'o{r}-{i}', target=('A' if r % 2 else 'B') + str(i), robot=f'V{i}')
                    if shared == 'mixed' and not r % 2:
                        if i % 4 == 3:
                            order.update(type='transport', pickup=f'P{i}', target=f'D{i}', exit=f'B{i}')
                        elif i % 4 == 0:
                            order.update(type='charge', target=f'CP{i}', exit=f'B{i}')
                    if auto:
                        order.pop('robot')
                    orders.append(order)
                t.orders(orders)
                wait(idle, max(60, 30 * t.n if shared is True else 90))
                (t.folder / 'resources.json').write_text(json.dumps(samples), encoding='utf8')
            assert t.report()['completed'] == rounds * t.n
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
    p.add_argument('--auto', action='store_true')
    p.add_argument('--speed', type=float, default=8.0)
    args = p.parse_args()
    run(
        Trial(args.folder, args.count, args.base, args.http, args.drop, args.speed),
        'mixed' if args.mixed else args.shared,
        args.rounds,
        args.auto,
    )
