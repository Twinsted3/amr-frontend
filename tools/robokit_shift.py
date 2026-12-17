"""Fixed arrivals, independent of queue or charger state. The original rolling workload remains separate."""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
import time

from robokit_endurance import read_state
from robokit_trial import Trial, process_sample, roster, holding_stations, layout
from robokit_trial_audit import audit
from robokit_shift_audit import census


def write(folder, key, data):
    (folder / key).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf8')


class RecordedShift(Trial):
    """Give the controller time to close its gzip streams after the service stops."""

    def spawn(self, *args):
        return super().spawn(*args, '--exit-on-stdin-close')

    def __exit__(self, *exc):
        try:
            for child in reversed(self.children):
                if child.stdin:
                    child.stdin.close()
                if child.poll() is None:
                    child.wait(timeout=25)
        finally:
            super().__exit__(*exc)
        if not exc[0] and any(p.returncode != 0 for p in self.children):
            raise RuntimeError('unconfirmed capture shutdown, check process.log')

    def finish_capture(self, args):
        parts = [
            json.loads((self.folder / f'archive-{n}.json').read_text(encoding='utf8'))
            for n in range(0, self.n, 20)
        ]
        if sum(x['count'] for x in parts) != self.n or any(x['mirror'] != args.mirror_traces for x in parts):
            raise ValueError('incomplete set of position or motion streams')
        summary = dict(
            status='CAPTURED_PENDING_OFFLINE_REVIEW',
            vehicles=self.n,
            mirror=args.mirror_traces,
            order_census=json.loads((self.folder / 'census.json').read_text(encoding='utf8')),
            window=json.loads((self.folder / 'window.json').read_text(encoding='utf8')),
            recorder_pids=[c.pid for c in self.peers],
            controller_exits=[c.returncode for c in self.peers],
            server_pid=self.child.pid,
            server_exit=self.child.returncode,
            logs_raw=sum(v['bytes'] for x in parts for v in x['streams'].values()),
            logs_stored=sum(v['compressed'] for x in parts for v in x['streams'].values()),
        )
        write(self.folder, 'capture.json', summary)
        print('CAPTURED_PENDING_OFFLINE_REVIEW. Run tools/robokit_archive_review.py on a stopped copy.')


def stream(n, period, seconds, seed, burst):
    # The first release is a 100% burst. A periodic schedule with fixed offsets follows.
    # Late batches remain overdue regardless of earlier jobs or buffer occupancy.
    rng = random.Random(seed)
    plan = []
    for first in range(1, n + 1, 4):
        offset = 0 if burst else rng.uniform(0.05, 0.86) * period
        r = 0
        due = 0.0
        while due < seconds:
            orders = []
            for i in range(first, first + 4):
                order = dict(id=f'o{r}-{i}', target=('A' if r % 2 else 'B') + str(i))
                if not r % 2 and i % 4 == 3:
                    order.update(type='transport', pickup=f'P{i}', target=f'D{i}', exit=f'B{i}')
                if not r % 40 and i % 4 == 0:
                    order.update(type='charge', target=f'CP{i}', exit=f'B{i}')
                orders.append(order)
            plan.append(dict(due_s=due, first=first, turn=r, orders=orders))
            r += 1
            due = r * period + offset
    return sorted(plan, key=lambda e: (e['due_s'], e['first']))


def settings(t, args):
    cfg = roster(t.n, t.base)
    cfg.update(
        auto_charge=True,
        holding_stations=holding_stations(t.n, args.traffic),
        reroute=not args.no_detour,
        idle_forecast=args.idle_forecast,
        dispatch_policy=dict(mode=args.policy),
    )
    levels = {}
    for i in range(1, t.n + 1):
        g, k = divmod(i - 1, 4)
        value = 0.21 if k == 2 else 0.85
        if args.warm and g % args.warm == 0:
            value = (0.225, 0.244 if (g % 2 and args.traffic != 'side') else 0.228, 0.21, 0.23)[k]
        levels[f'V{i}'] = value
        if value != 0.85:
            t.controller_args += ['--initial-soc', f'V{i}={value}']
    t.motion_audit = args.motion_audit
    t.compact_tracks = args.compact_tracks
    t.drain = args.drain
    t.charge_rate = args.charge_rate
    write(t.folder, 'config.json', cfg)
    write(
        t.folder,
        'options.json',
        dict(vars(args), forecast=True, auto=True, drop=True, stream=True, levels=levels, timing_revision=2),
    )
    write(t.folder, 'layout.smap', layout(t.n, args.traffic))


def run(t, args):
    archive = bool(getattr(args, 'archive_traces', False))
    if archive:
        if not isinstance(t, RecordedShift) or not args.compact_tracks:
            raise ValueError('compressed recording requires a supervised compact shift')
        t.controller_args.append('--archive-traces')
        if args.mirror_traces:
            t.controller_args.append('--mirror-traces')
    settings(t, args)
    plan = stream(t.n, args.period, args.seconds, args.seed, args.burst)
    write(t.folder, 'schedule.json', plan)
    arrivals = []
    window = {}
    i = 0
    last = 0
    state = None
    with t:
        t.provision(args.traffic)
        with (t.folder / 'samples.jsonl').open('x', encoding='utf8') as measurements, (
            t.folder / 'batches.jsonl'
        ).open('x', encoding='utf8') as log:
            begin = time.perf_counter_ns()
            cutoff = begin + int(1e9 * args.seconds)
            window.update(begin_ns=begin, cutoff_ns=cutoff)
            write(t.folder, 'window.json', window)
            try:
                while True:
                    state = read_state(t)
                    stamp = time.perf_counter_ns()
                    if state['error'] or any(c.poll() is not None for c in t.children):
                        raise RuntimeError(state.get('error') or 'trial process stopped')
                    active = [
                        j
                        for j in state['tasks']
                        if j['state'] not in ('succeeded', 'failed', 'cancelled', 'rejected')
                    ]
                    oldest = max(((stamp - j['received_ns']) / 1e9 for j in active), default=0)
                    if stamp - last >= 2e9 or not active and stamp >= cutoff:
                        sample = process_sample(t.child) or {}
                        sample.update(
                            elapsed=(stamp - begin) / 1e9,
                            online=sum(bool(v['online']) for v in state['vehicles'].values()),
                            jobs=i * 4,
                            batches=len(arrivals),
                            open=len(active),
                            oldest=oldest,
                            states=Counter(j['state'] for j in active),
                            hold=state['hold'],
                            cycles=state['cycles'],
                            energy_wait=state['energy_wait'],
                            energy=sum(bool(j.get('energy')) for j in active),
                        )
                        print(json.dumps(sample, ensure_ascii=False), file=measurements, flush=True)
                        last = stamp
                    if oldest > 180 or stamp > cutoff + 240e9:
                        raise TimeoutError('stalled or undrained order')
                    if i < len(plan) and begin + int(plan[i]['due_s'] * 1e9) <= stamp:
                        orders = []
                        due = plan[i]['due_s']
                        while i < len(plan) and plan[i]['due_s'] == due:
                            orders.extend(plan[i]['orders'])
                            i += 1
                        at = time.perf_counter_ns()
                        entry = dict(
                            ns=at,
                            prior_open=len(active),
                            orders=[o['id'] for o in orders],
                            due_ns=begin + int(1e9 * due),
                            delay_ns=at - begin - int(1e9 * due),
                        )
                        arrivals.append(entry)
                        print(json.dumps(entry), file=log, flush=True)
                        t.orders(orders)
                        continue
                    if stamp >= cutoff:
                        if 'closed_ns' not in window:
                            window['closed_ns'] = stamp
                            write(t.folder, 'window.json', window)
                        if not active:
                            break
                    next_due = begin + int(plan[i]['due_s'] * 1e9) if i < len(plan) else stamp + 300_000_000
                    time.sleep(max(0, min(0.25, (next_due - time.perf_counter_ns()) / 1e9)))
                rounds = Counter(int(o['id'].split('-')[1]) for release in plan for o in release['orders'])
                window.update(drained_ns=time.perf_counter_ns(), rounds_by_vehicle=dict(rounds))
                write(t.folder, 'window.json', window)
            except BaseException as exc:
                write(
                    t.folder,
                    'failure.json',
                    dict(
                        error=repr(exc),
                        last_good_state=state,
                        index=i,
                        processes=[(c.pid, c.poll()) for c in t.children],
                    ),
                )
                raise
            finally:
                write(t.folder, 'arrivals.json', arrivals)
                write(t.folder, 'census.json', census(t.folder))
                if not archive:
                    t.report()
    if archive:
        # The closed database is authoritative. Do not duplicate the entire
        # multi-day ledger in memory and JSON on the measurement host.
        t.finish_capture(args)
        return
    result = audit(t.folder)
    write(t.folder, 'independent.json', result)
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder')
    p.add_argument('--count', type=int, default=100)
    p.add_argument('--seconds', type=int, default=180)
    p.add_argument('--speed', type=float, default=1.5)
    p.add_argument('--period', type=float, default=72.0)
    p.add_argument('--charge-rate', type=float, default=0.12)
    p.add_argument('--drain', type=float, default=0.003)
    p.add_argument('--warm', type=int, default=5, help='每几组以较低的初始电量启动，0 为仅第三辆 21%%')
    p.add_argument('--traffic', choices=('linked', 'shift', 'side', 'network'), default='shift')
    p.add_argument('--policy', choices=('classic', 'distance', 'balanced', 'adaptive'), default='adaptive')
    p.add_argument('--motion-audit', action='store_true')
    p.add_argument('--compact-tracks', action='store_true', help='长稳按车记录二进制位置与 JSON 作业事件')
    p.add_argument('--archive-traces', action='store_true', help='无损压缩分车轨迹，停机后另行离线审计')
    p.add_argument('--mirror-traces', action='store_true', help='同时写入普通轨迹，供短窗口逐字节核对')
    p.add_argument('--burst', action='store_true')
    p.add_argument('--idle-forecast', action='store_true')
    p.add_argument('--no-detour', action='store_true')
    p.add_argument('--seed', type=int, default=1217)
    p.add_argument('--base', type=int, default=20004)
    p.add_argument('--http', type=int, default=18671)
    a = p.parse_args()
    if not (
        4 <= a.count <= 100
        and not a.count % 4
        and 0 < a.speed <= 20
        and 1 <= a.period <= 600
        and a.seconds >= 1
        and 0 < a.charge_rate <= 1
        and 0 < a.drain <= 0.004
        and 0 <= a.warm <= 25
    ):
        p.error('invalid shift parameters')
    if a.mirror_traces and not a.archive_traces:
        p.error('--mirror-traces requires --archive-traces')
    if a.archive_traces:
        a.compact_tracks = True
    trial = RecordedShift if a.archive_traces else Trial
    run(trial(a.folder, a.count, a.base, a.http, True, a.speed), a)
