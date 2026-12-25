"""Paired workshop charging comparison on a fixed horizon after first site demand."""
import argparse
import json
import sqlite3
import statistics
from pathlib import Path
from contextlib import closing
from collections import defaultdict
from robokit_coil_audit import records, read, stats


def measure(root, seconds):
    root = root.resolve()
    with closing(sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        jobs = [json.loads(x) for x, in db.execute('SELECT body FROM rk_jobs ORDER BY seq')]
    settings = read(root / 'demo.json')
    lows = {row.split('=')[0] for row in settings['soc'] if float(row.split('=')[1]) <= 0.2}
    charges = [j for j in jobs if j.get('energy')]
    assert len(lows) == len(charges) and lows == {j['vehicle'] for j in charges}, '低电样本缺失或重复'
    first = min(j['energy']['demand_ns'] for j in charges)
    end = first + round(seconds * 1e9)
    events = defaultdict(list)
    for row in records(root.glob('run-*/motion-*.jsonl')):
        if row['vehicle'] in lows and row['ns'] <= end:
            events[row['vehicle']].append(row)
    observations = list(records(root.glob('run-*/measure/host.jsonl')))
    assert observations and observations[-1]['ns'] >= end, '固定观测时长不足'
    within = [s for s in observations if first <= s['ns'] <= end]
    assert within and all(s.get('online') == 100 for s in within), '在线时段有缺失'
    gaps = [(b['ns'] - a['ns']) / 1e9 for a, b in zip(within, within[1:])]
    rows = {}
    for j in charges:
        v = j['vehicle']
        e = events[v]
        soc0 = j['initial_soc']
        start = j['energy']['demand_ns']
        plug = j['spec']['target']

        def earliest(check):
            return next(x['ns'] for x in e if check(x))

        contact = earliest(lambda x: x['station'] == plug and x['contact'])
        on = earliest(lambda x: x['event'] == 'rpc-6005' and x['charging'])
        rising = earliest(lambda x: x['charging'] and x['soc'] > soc0 + 1e-6)
        stopped = earliest(lambda x: x['event'] == 'rpc-6005' and not x['charging'])
        off = earliest(lambda x: x['event'] == 'undocked')
        receipt = j['power_rise_ns']
        assert (
            j['state'] == 'succeeded'
            and start < contact <= on <= rising <= stopped < off <= j['complete_ns'] <= end
            and on <= receipt <= stopped
            and j['charged_soc'] >= 0.9
            and j['end_soc'] > 0.2
        )
        rows[v] = dict(
            soc=j['energy']['soc'],
            plug=plug,
            demand_ns=start,
            contact_ns=contact,
            on_ns=on,
            rising_ns=rising,
            receipt_ns=receipt,
            stopped_ns=stopped,
            undocked_ns=off,
            complete_ns=j['complete_ns'],
            soc_end=e[-1]['soc'],
            distance_m=j['energy']['distance'],
            unavailable_s=(j['complete_ns'] - start) / 1e9,
            wait_s=(receipt - start) / 1e9,
            controller_wait_s=(rising - start) / 1e9,
        )
    service = [j for j in jobs if not j.get('energy')]
    assert all(
        first <= j['received_ns'] <= j.get('complete_ns', 0) <= end and j['state'] == 'succeeded'
        for j in service
    )
    n = len(rows)
    return dict(
        seconds=seconds,
        samples=len(within),
        first_sample_s=(within[0]['ns'] - first) / 1e9,
        last_sample_s=(end - within[-1]['ns']) / 1e9,
        longest_gap_s=max(gaps, default=None),
        demand_spread_s=(max(j['energy']['demand_ns'] for j in charges) - first) / 1e9,
        first=first,
        end=end,
        vehicles=rows,
        wait_s=stats(v['wait_s'] for v in rows.values()),
        vehicle_first_increase_s=stats(v['controller_wait_s'] for v in rows.values()),
        available_vehicle_s=n * seconds - sum(v['unavailable_s'] for v in rows.values()),
        final_soc=stats(v['soc_end'] for v in rows.values()),
        service_count=len(service),
        service_per_hour=len(service) * 3600 / seconds,
        unresolved=0,
        completion_s=stats((j['complete_ns'] - j['received_ns']) / 1e9 for j in service),
        workload=[j['spec'] for j in service],
        arrivals_s=[(j['received_ns'] - first) / 1e9 for j in service],
        strategy=settings['charging_strategy'],
    )


def compare(base, candidate, seconds):
    fields = {'http', 'base', 'charging_strategy'}

    def inputs(root):
        return {k: v for k, v in read(root / 'demo.json').items() if k not in fields}

    assert inputs(base) == inputs(candidate)
    for filename in ('demo.smap', 'zoning.json', 'inventory.json'):
        assert read(base / filename) == read(candidate / filename), filename
    a, b = measure(base, seconds), measure(candidate, seconds)
    assert a['strategy'] == 'fixed' and b['strategy'] == 'adaptive' and a['workload'] == b['workload']
    assert set(a['vehicles']) == set(b['vehicles'])
    paired = {v: round(a['vehicles'][v]['wait_s'] - b['vehicles'][v]['wait_s'], 4) for v in a['vehicles']}
    for v in paired:
        assert a['vehicles'][v]['soc'] == b['vehicles'][v]['soc']

    def change(field):
        before, after = [statistics.mean(r[field] for r in x['vehicles'].values()) for x in (a, b)]
        return None if not before else round(100 * (before - after) / before, 4)

    return dict(
        inputs=inputs(base),
        fixed=a,
        adaptive=b,
        max_arrival_difference_s=max(
            (abs(x - y) for x, y in zip(a['arrivals_s'], b['arrivals_s'])), default=None
        ),
        wait_reduction_pct=change('wait_s'),
        controller_reduction_pct=change('controller_wait_s'),
        paired_reduction_s=paired,
        improved=sum(t > 0 for t in paired.values()),
        limitations='同一测试环境内两组，按车辆配对。每组内部存在道路及桩位竞争，不能视作相互独立的重复试验。',
    )


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('baseline', type=Path)
    cli.add_argument('candidate', type=Path)
    cli.add_argument('output', type=Path)
    cli.add_argument('--seconds', type=int, default=240)
    args = cli.parse_args()
    out = compare(args.baseline, args.candidate, args.seconds)
    with args.output.open('x', encoding='utf8') as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(out['fixed']['wait_s'], out['adaptive']['wait_s'], out['wait_reduction_pct'])
