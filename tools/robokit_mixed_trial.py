"""Additional isolated mixed workload: unrelated fixed-arrival groups plus concurrent 3- and 5-vehicle rotations.
Run inside a clean, complete project checkout or exported tree. Local-only destinations, one new directory.
Uses HTTP to submit orders. Recheck the retained evidence with robokit_mixed_audit.py.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
import os
import sys
import time
from pathlib import Path

from robokit_trial import Trial, layout, roster, holding_stations
from robokit_shift import stream
from robokit_scenarios import Plan, commission
from robokit_endurance import read_state


def save(folder, name, value):
    (folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8')


def generate(args):
    """Two disjoint directed rings, one conditional vacancy on each. All rig geometry is fixed before admission."""
    ordinary = args.count - 8
    doc = layout(ordinary, args.traffic)
    doc['header']['mapName'] = 'mixed_rotations'
    bays = []
    waves = defaultdict(list)
    for e in stream(ordinary, args.period, args.seconds, args.seed, args.burst):
        waves[e['due_s']].extend(e['orders'])
    cursor = ordinary + 1
    for group, n in enumerate((3, 5)):
        zone = Plan('holdout')
        r = 10.7 + group * 3.5
        origin = (107.0 + group * 105, 10.0 + group * 22)

        def xy(phi, radius):
            return round(origin[0] + radius * math.cos(phi), 5), round(origin[1] + radius * math.sin(phi), 5)

        stations = [zone.point('A' + str(cursor + k), *xy(k * math.tau / n, r)) for k in range(n)]
        for j, key in enumerate(stations):
            zone.link(key, stations[(j + 1) % n], one_way=True)
        bay = zone.point('Refuge' + str(group), *xy(math.pi / n, r + 12.5))
        bays.append(bay)
        zone.chain(stations[0], bay, stations[1], one_way=True)
        for k in range(math.ceil(args.seconds / args.yield_period)):
            when = k * args.yield_period
            if when >= args.seconds:
                break
            for j in range(n):
                waves[when].append(
                    dict(id=f'ring{k}-{cursor+j}', robot=f'V{cursor+j}', target=stations[(k + j + 1) % n])
                )
        ext = zone.document()
        for key in ('advancedPointList', 'advancedCurveList'):
            doc[key].extend(ext[key])
        cursor += n
    assert len({s['instanceName'] for s in doc['advancedPointList']}) == len(doc['advancedPointList'])
    plan = [dict(due_s=offset, orders=batch) for offset, batch in sorted(waves.items())]
    assert len(plan[0]['orders']) == args.count
    cfg = roster(args.count, args.base)
    cfg.update(
        auto_charge=True,
        holding_stations=holding_stations(ordinary, args.traffic),
        reroute=True,
        idle_forecast=True,
        dispatch_policy=dict(mode=args.policy),
        yield_stations=bays,
    )
    levels = {}
    for k in range(1, ordinary + 1):
        group, slot = divmod(k - 1, 4)
        soc = 0.21 if slot == 2 else 0.85
        if group % 5 == 0:
            soc = (0.225, 0.244 if args.traffic == 'shift' and group % 2 else 0.228, 0.21, 0.23)[slot]
        levels['V' + str(k)] = soc
    for k in range(ordinary + 1, args.count + 1):
        levels['V' + str(k)] = 0.85
    return cfg, doc, plan, levels


def run(args):
    folder = args.folder.resolve()
    t = Trial(folder, args.count, args.base, args.http, drop=True, speed=args.speed)
    t.compact_tracks = True
    t.charge_rate = args.rate
    t.drain = 0.003
    cfg, doc, plan, levels = generate(args)
    for name, level in levels.items():
        if level != 0.85:
            t.controller_args.extend(['--initial-soc', f'{name}={level}'])
    save(folder, 'config.json', cfg)
    save(folder, 'layout.smap', doc)
    save(folder, 'schedule.json', plan)
    save(
        folder, 'options.json', dict(vars(args), folder=str(folder), levels=levels, drop=True, drain=t.drain)
    )
    with t:
        commission(t, doc)
        save(folder, 'initial.json', t.state())
        with (folder / 'samples.jsonl').open('x', encoding='utf8') as samples, (
            folder / 'batches.jsonl'
        ).open('x', encoding='utf8') as issued, (folder / 'observations.jsonl').open(
            'x', encoding='utf8'
        ) as observations:
            resources = None
            if sys.platform == 'linux':
                from robokit_resources import sample

                resources = (folder.parent / (folder.name + '-host.jsonl')).open('x', encoding='utf8')
            seen = 0
            begin = time.perf_counter_ns()
            cutoff = begin + round(args.seconds * 1e9)
            window = dict(begin_ns=begin, cutoff_ns=cutoff)
            save(folder, 'window.json', window)
            last = start_sample = begin - 3_000_000_000
            state = {}
            released = 0
            try:
                while True:
                    state = read_state(t)
                    tick = time.perf_counter_ns()
                    if state['error'] or any(child.poll() is not None for child in t.children):
                        raise RuntimeError('lost a process or a service error occurred')
                    active = [
                        j
                        for j in state['tasks']
                        if j['state'] not in ('succeeded', 'cancelled', 'rejected', 'failed')
                    ]
                    oldest = max(((tick - j['received_ns']) / 1e9 for j in active), default=0)
                    if tick - last >= 2e9 or (not active and tick >= cutoff):
                        row = dict(
                            elapsed=(tick - begin) / 1e9,
                            ns=tick,
                            online=sum(bool(v['online']) for v in state['vehicles'].values()),
                            jobs=released,
                            batches=seen,
                            open=len(active),
                            oldest=oldest,
                            states=Counter(j['state'] for j in active),
                            hold=state['hold'],
                            cycles=state['cycles'],
                            energy_wait=state['energy_wait'],
                            energy=sum(bool(j.get('energy')) for j in active),
                        )
                        print(json.dumps(row, ensure_ascii=False), file=samples, flush=True)
                        if resources:
                            snap = sample(
                                os.getpid(),
                                folder,
                                connections=(start_sample < begin or tick - start_sample >= 10e9),
                            )
                            if snap['loopback_sockets']:
                                start_sample = tick
                            print(json.dumps(snap), file=resources, flush=True)
                        last = tick
                    if oldest > 180 or tick > cutoff + 240e9:
                        raise TimeoutError('retained overdue physical or queued work')
                    if seen < len(plan) and tick >= begin + int(plan[seen]['due_s'] * 1e9):
                        group = plan[seen]
                        ids = [o['id'] for o in group['orders']]
                        now = time.perf_counter_ns()
                        due = begin + int(group['due_s'] * 1e9)
                        event = dict(
                            ns=now, prior_open=len(active), orders=ids, due_ns=due, delay_ns=now - due
                        )
                        print(json.dumps(event), file=issued, flush=True)
                        reply = t.orders(group['orders'])
                        print(
                            json.dumps(
                                dict(index=seen, ns=time.perf_counter_ns(), reply=reply), ensure_ascii=False
                            ),
                            file=observations,
                            flush=True,
                        )
                        seen += 1
                        released += len(ids)
                        continue
                    if tick >= cutoff:
                        if 'closed_ns' not in window:
                            window['closed_ns'] = tick
                            save(folder, 'window.json', window)
                        if not active:
                            break
                    wait_s = 0.22
                    if seen < len(plan):
                        wait_s = max(
                            0, min(wait_s, plan[seen]['due_s'] - (time.perf_counter_ns() - begin) / 1e9)
                        )
                    time.sleep(wait_s)
                window['drained_ns'] = time.perf_counter_ns()
                save(folder, 'window.json', window)
                assert seen == len(plan)
            except BaseException as exc:
                save(folder, 'failure.json', dict(error=repr(exc), last=state, seen=seen, released=released))
                raise
            finally:
                if resources:
                    resources.close()
                save(folder, 'final.json', state)
                t.report()
    from robokit_mixed_audit import inspect

    stats = inspect(folder)
    save(folder, 'independent.json', stats)
    print('verified', stats['outcomes'], stats['cycles'], stats['business']['output'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--count', type=int, default=100)
    parser.add_argument('--base', type=int, default=20004)
    parser.add_argument('--http', type=int, default=18671)
    parser.add_argument('--seconds', type=int, default=450)
    parser.add_argument('--speed', type=float, default=1.5)
    parser.add_argument('--rate', type=float, default=0.12)
    parser.add_argument('--period', type=float, default=77)
    parser.add_argument('--yield-period', type=float, default=185)
    parser.add_argument('--traffic', choices=('side', 'shift'), default='side')
    parser.add_argument('--seed', type=int, default=4769)
    parser.add_argument('--burst', action='store_true')
    parser.add_argument(
        '--policy', choices=('classic', 'adaptive', 'distance', 'balanced'), default='adaptive'
    )
    a = parser.parse_args()
    if not __debug__:
        parser.error('audit assertions require Python without -O')
    if not (12 <= a.count <= 100 and a.count % 4 == 0):
        parser.error('allow eight ring participants and at least one further group of four')
    if not (
        a.seconds > 0
        and 1 <= a.period < math.inf
        and 1 <= a.yield_period < math.inf
        and 0 < a.speed <= 20
        and 0 < a.rate <= 1
    ):
        parser.error('invalid window, release period, speed or charge rate')
    if not (20000 <= a.base and a.base + (a.count - 1) * 100 + 97 <= 65535 and 1024 <= a.http <= 65535):
        parser.error('ports must be valid for all controllers and the HTTP service')
    run(a)
