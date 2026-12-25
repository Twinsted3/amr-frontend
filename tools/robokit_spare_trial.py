"""Compare pinned and unbound transport during automatic charging, using two vehicles per cell."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import time

from robokit_energy_matrix import setup, write
from robokit_geometry import review
from robokit_scenarios import Plan
from robokit_trial import Trial, roster
from robokit_trial_audit import distribution

CASES = ('pinned', 'available', 'under-rated')


def cell_plan(n):
    plan = Plan('spares')
    for first in range(1, n + 1, 2):
        y = 40 * (first // 2)
        a = plan.point(f'A{first}', 0, y)
        other = plan.point(f'A{first + 1}', 0, y + 16)
        plan.station(f'CP{first}', a, -8, y, 'ChargePoint')
        h = plan.point(f'H{first}', 12, y)
        j = plan.point(f'J{first}', 24, y)
        b = plan.point(f'B{first}', 32, y)
        plan.station(f'P{first}', h, 12, y - 6)
        plan.station(f'D{first}', j, 24, y - 6)
        plan.chain(a, h, j, b)
        plan.link(other, h)
    return plan.document()


def audit(folder):
    cfg = json.loads((folder / 'window.json').read_text(encoding='utf8'))
    result = json.loads((folder / 'result.json').read_text(encoding='utf8'))
    summary = result['summary']
    n = cfg['count']
    expected = n // 2
    assert summary['jobs'] == summary['completed'] == summary['accepted'] == n
    assert not any(summary[x] for x in ('duplicate_ids', 'leg_mismatch', 'no_output'))
    jobs = [j for j in result['records'] if j['kind'] == 'transport']
    charging = {j['vehicle']: j for j in result['records'] if j.get('energy')}
    assert len(jobs) == len(charging) == expected
    tracks = defaultdict(list)
    for f in sorted(folder.glob('motion*.jsonl')):
        with f.open(encoding='utf8') as lines:
            for line in lines:
                event = json.loads(line)
                tracks[event['vehicle']].append(event)
    assert len(tracks) == n
    concurrent = 0
    for work in jobs:
        first = int(work['id'].split('-')[1])
        owner = f'V{first}'
        used = f'V{first+1}' if cfg['case'] == 'available' else owner
        assert used == work['vehicle'] == work['accepted_by']
        assert work['spec']['weight_kg'] == 250
        energy = charging[owner]
        assert energy['spec']['target'] == f'CP{first}' and energy['spec']['exit'] == f'A{first}'
        assert energy['charged_soc'] >= 0.9 and energy['charged_soc'] > energy['initial_soc']
        assert energy['received_ns'] < work['received_ns'] < energy['complete_ns']
        on, off = [e for e in tracks[owner] if e['event'] == 'rpc-6005']
        assert on['contact'] and on['charging'] and off['soc'] > on['soc'] and not off['charging']
        assert any(
            e['event'] == 'undocked' and off['ns'] <= e['ns'] <= energy['complete_ns'] for e in tracks[owner]
        )
        load, drop = [e for e in tracks[used] if e['event'] in ('loaded', 'unloaded')]
        assert load['event'] == 'loaded' and load['station'] == f'P{first}' and load['kg'] == 250
        assert drop['event'] == 'unloaded' and drop['station'] == f'D{first}' and drop['kg'] == 0
        assert work['accepted_ns'] <= load['ns'] < drop['ns'] <= work['complete_ns']
        assert tracks[used][-1]['station'] == f'B{first}' and not tracks[used][-1]['kg']
        if used == owner:
            assert energy['complete_ns'] <= work['planned_ns']
            assert not any(e['event'] == 'accepted' for e in tracks[f'V{first+1}'])
        else:
            concurrent += int(work['accepted_ns'] < energy['complete_ns'])
    geometry = review(folder)
    write(folder, 'geometry.json', geometry)
    assert not geometry['violations']
    timings = {
        key: distribution(
            [j[key + '_ns'] - j['received_ns'] for j in jobs], 1000 if key == 'output' else None
        )
        for key in ('planned', 'commit', 'output', 'accepted', 'complete')
    }
    return dict(
        case=cfg['case'],
        jobs=len(jobs),
        charges=len(charging),
        parallel_work=concurrent,
        request_to_ms=timings,
        minimum_m=geometry['minimum_m'],
        segments=summary['segment_ids'],
        negative_receiver_deltas=sum(j['accepted_ns'] < j['output_ns'] for j in jobs),
    )


def run(folder, args, case):
    t = Trial(folder, args.count, args.base, args.http, drop=True, speed=args.speed)
    conf = roster(t.n, t.base)
    conf.update(auto_charge=True, dispatch_policy=dict(mode='adaptive'))
    orders = []
    levels = {}
    for first in range(1, t.n + 1, 2):
        levels[f'V{first}'] = 0.18
        levels[f'V{first+1}'] = 0.85
        if case == 'under-rated':
            conf['vehicles'][first]['capacity_kg'] = 200
        job = dict(
            id=f'work-{first}',
            type='transport',
            pickup=f'P{first}',
            target=f'D{first}',
            exit=f'B{first}',
            weight_kg=250,
        )
        if case == 'pinned':
            job['robot'] = f'V{first}'
        orders.append(job)
    for car, soc in levels.items():
        t.controller_args += ['--initial-soc', f'{car}={soc}']
    t.motion_audit = True
    t.charge_rate = 0.12
    doc = cell_plan(t.n)
    write(folder, 'config.json', conf)
    write(folder, 'layout.smap', doc)
    with t:
        begin = setup(t, doc)
        time.sleep(max(0, 2 - (time.perf_counter_ns() - begin) / 1e9))
        released = time.perf_counter_ns()
        write(
            folder,
            'window.json',
            dict(
                case=case,
                count=t.n,
                levels=levels,
                orders=orders,
                begin_ns=begin,
                released_ns=released,
                speed=args.speed,
                charge_rate=t.charge_rate,
            ),
        )
        t.orders(orders)
        try:
            with (folder / 'samples.jsonl').open('x', encoding='utf8') as samples:
                while True:
                    state = t.state()
                    stamp = time.perf_counter_ns()
                    jobs = state['tasks']
                    print(
                        json.dumps(
                            dict(
                                ns=stamp,
                                hold=state['hold'],
                                waiting=state['energy_wait'],
                                jobs={j['id']: j['state'] for j in jobs},
                            )
                        ),
                        file=samples,
                        flush=True,
                    )
                    assert not state['error'] and all(v['online'] for v in state['vehicles'].values())
                    # The live snapshot contains every open order but at most 30 recent
                    # terminal ones. Read the dedicated history before declaring the run done.
                    if jobs and all(j['state'] == 'succeeded' for j in jobs):
                        history = t.api('field/fleet/history?limit=100')
                        if len(history['jobs']) == t.n and not history['before']:
                            write(folder, 'history.json', history)
                            assert all(j['state'] == 'succeeded' for j in history['jobs'])
                            break
                    if stamp - released > 160e9 or any(
                        j['state'] in ('failed', 'cancelled', 'rejected') for j in jobs
                    ):
                        raise RuntimeError('unfinished service. See last-state.json and per-leg records')
                    time.sleep(0.3)
        finally:
            write(folder, 'last-state.json', t.state())
            t.report()
    return audit(folder)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--count', type=int, default=4)
    parser.add_argument('--speed', type=float, default=1.5)
    parser.add_argument('--base', type=int, default=30004)
    parser.add_argument('--http', type=int, default=18924)
    parser.add_argument('--cases', nargs='+', choices=CASES, default=CASES)
    args = parser.parse_args()
    if (
        not 2 <= args.count <= 100
        or args.count % 2
        or not 1 <= args.speed <= 12
        or len(set(args.cases)) != len(args.cases)
    ):
        parser.error('expected an even 2..100 vehicles, speed 1..12 and unique cases')
    args.folder.mkdir(parents=True)
    outcomes = {}
    for case in args.cases:
        result = run(args.folder / case, args, case)
        print(case, result, flush=True)
        outcomes[case] = result
        write(args.folder, 'summary.json', outcomes)
