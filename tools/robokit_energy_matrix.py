"""Paired charging trials with identical arrivals, a fixed observation window and controller-side evidence."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import statistics
import time

from robokit_geometry import review
from robokit_scenarios import Plan
from robokit_trial import Trial, roster, wait
from robokit_trial_audit import distribution

SCHEMES = ('nearest', 'classic', 'adaptive')
MAPS = ('symmetric', 'scarce', 'single', 'offset')
EXTRA_MAPS = ('unequal', 'mirrored', 'remote')
# Explicit opt-in layouts. Keep the original four-map benchmark unchanged.
ROW_MAPS = {'row4': (4, 8), 'skew4': (4, 6), 'row10': (10, 8), 'skew10': (10, 6)}


def write(folder, name, value):
    (folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8')


def charger_rows(n, shape):
    """One spare at the start of each row. A shared plug connects each pair of neighbours."""
    width, gap = ROW_MAPS[shape]
    if n < width or n % width:
        raise ValueError(f'{shape} requires complete rows of {width} vehicles')
    plan = Plan('plugDistance')
    stations = []
    for group in range(n // width):
        y = group * 28
        starts = []
        for column in range(width):
            car = group * width + column + 1
            x = 16 * column
            start = plan.point(f'A{car}', x, y)
            starts.append(start)
            plan.link(start, plan.point(f'B{car}', x, y + 8))
        for column in range(width - 1):
            cp = plan.point(f'C{group:02}p{column}', 16 * column + gap, y, 'ChargePoint')
            plan.link(starts[column], cp)
            plan.link(starts[column + 1], cp)
            stations.append(cp)
        spare = plan.point(f'F{group:02}', -10, y, 'ChargePoint')
        plan.link(starts[0], spare)
        stations.append(spare)
    return plan.document(), stations


def row_request(i, width):
    group, column = divmod(i - 1, width)
    soc = round(0.19 - 0.01 * (width - 1 - column), 2)
    # The fixed nearest baseline takes the forward plug on an exact distance tie.
    nearest = f'C{group:02}p{min(column, width - 2)}'
    return soc, nearest


def plant(n, shape):
    if shape in ROW_MAPS:
        return charger_rows(n, shape)
    p = Plan('plugs')
    stations = []
    for i in range(1, n + 1, 2):
        row = i // 2
        y = 28 * row
        centre = p.point(f'C{row}', 0, y, 'ChargePoint')
        stations.append(centre)
        for side, k in ((-1, i), (1, i + 1)):
            gap = 8 if shape != 'offset' else 6 + (row + int(side == 1)) % 4
            x = side * gap
            a = p.point(f'A{k}', x, y)
            b = p.point(f'B{k}', x, y + 8)
            p.link(a, b)
            p.link(a, centre)
            backup_side = 1 if shape == 'mirrored' else -1
            if shape in ('symmetric', 'offset') or shape in ('scarce', *EXTRA_MAPS) and side == backup_side:
                length = 10 if shape != 'offset' else gap + 1 + (3 * k) % 5
                if shape == 'mirrored':
                    length = gap + 1 + row % 4
                if shape == 'remote':
                    length = gap + 8
                plug = p.point(f'CP{k}', x + side * length, y, 'ChargePoint')
                stations.append(plug)
                p.link(a, plug)
    return p.document(), stations


def setup(t, doc):
    for i in range(1, t.n + 1):
        t.command('acquire', f'V{i}')
    wait(lambda: all(v.get('owned') for v in t.state()['vehicles'].values()))
    t.mid = t.api('maps', dict(document=doc))['id']
    t.api('field/map-application', dict(id=t.mid))
    for i in range(1, t.n + 1):
        if i == t.n:
            begin = time.perf_counter_ns()
        t.command('locate', f'V{i}', map_id=t.mid, station=f'A{i}')
    return begin


def audit(t, cfg, stations):
    jobs = json.loads((t.folder / 'result.json').read_text(encoding='utf8'))
    summary = jobs['summary']
    rows = defaultdict(list)
    for log in sorted(t.folder.glob('motion*.jsonl')):
        for line in log.read_text(encoding='utf8').splitlines():
            row = json.loads(line)
            rows[row['vehicle']].append(row)
    assert len(rows) == t.n
    begin = cfg['begin_ns']
    origin = max(e['ns'] for samples in rows.values() for e in samples if e['event'] == 'rpc-2002')
    assert origin >= begin
    until = begin + round(cfg['seconds'] * 1e9)
    report = dict(
        origin_ns=origin,
        until_ns=until,
        admission_to_all_localized_ms=(origin - begin) / 1e6,
        measurement_window_s=cfg['seconds'],
        vehicles=t.n,
        scheme=cfg['scheme'],
        shape=cfg['shape'],
        ordinary_arrival_s=(cfg['released_ns'] - begin) / 1e9,
        server=summary,
    )
    done = [
        j for j in jobs['records'] if j['state'] == 'succeeded' and j.get('complete_ns', until + 1) <= until
    ]
    report.update(
        ordinary_completed=sum(j['kind'] == 'move' for j in done),
        charge_completed=sum(j['kind'] == 'charge' for j in done),
        unfinished=2 * t.n - len(done),
        cancelled=sum(j['state'] == 'cancelled' for j in jobs['records']),
        failures=sum(j['state'] in ('failed', 'rejected') for j in jobs['records']),
    )
    details = {}
    intervals = defaultdict(list)
    for name, series in sorted(rows.items()):
        samples = [e for e in series if e['ns'] <= until]
        init = next(e for e in samples if e['event'] == 'rpc-2002')
        assert abs(init['soc'] - cfg['levels'][name]) < 1e-6
        # A 6005 acknowledgement or a contact alone is not a successful charge.
        contact = next((e for e in samples if e['event'] == 'completed' and e['contact']), None)
        on = next((e for e in samples if e['event'] == 'rpc-6005' and e['charging']), None)
        growing = next(
            (e for e in samples if e['charging'] and e['contact'] and on and e['soc'] > on['soc']), None
        )
        off = next((e for e in samples if e['event'] == 'rpc-6005' and not e['charging']), None)
        exit_event = next((e for e in samples if e['event'] == 'undocked'), None)
        clear = next(
            (
                e
                for e in samples
                if e['event'] == 'completed' and off and e['ns'] > off['ns'] and not e['contact']
            ),
            None,
        )
        assert sum(e['event'] == 'rpc-6005' for e in samples) <= 2
        if clear:
            assert all([on, off, contact, growing, exit_event])
            assert (
                origin
                <= contact['ns']
                <= on['ns']
                < growing['ns']
                <= off['ns']
                <= exit_event['ns']
                <= clear['ns']
            )
            assert off['soc'] >= 0.9 and not clear['charging'] and clear['station'] == 'A' + name[1:]
        if contact:
            intervals[contact['station']].append((contact['ns'], exit_event['ns'] if exit_event else until))
        details[name] = dict(
            low_ns=init['ns'],
            initial_soc=init['soc'],
            end_soc=samples[-1]['soc'],
            plug=contact['station'] if contact else None,
            contact_ns=contact and contact['ns'],
            power_on_ns=on and on['ns'],
            increase_ns=growing and growing['ns'],
            power_off_ns=off and off['ns'],
            departure_ns=exit_event and exit_event['ns'],
            exit_clear_ns=clear and clear['ns'],
            occupation_s=((exit_event['ns'] if exit_event else until) - contact['ns']) / 1e9
            if contact
            else 0,
            charging_s=((off['ns'] if off else until) - on['ns']) / 1e9 if on else 0,
            gain_soc=(off or samples[-1])['soc'] - on['soc'] if on else 0,
            wait_ns=(growing['ns'] if growing else until) - begin,
            unavailable_ns=(clear['ns'] if clear else until) - begin,
            delivered=samples[-1]['station'] == 'B' + name[1:],
        )
    for plug, sessions in intervals.items():
        slots = sorted(sessions)
        assert plug in stations and all(b <= c for (_, b), (c, _) in zip(slots, slots[1:]))
    span = cfg['seconds']
    cars = list(details.values())
    waits = [c['wait_ns'] for c in cars]
    total_soc = sum(c['gain_soc'] for c in cars)
    report.update(
        wait_ms=distribution(waits),
        mean_wait_s=statistics.mean(waits) / 1e9,
        mean_after_localization_s=statistics.mean(waits) / 1e9 - (origin - begin) / 1e9,
        mean_unavailable_s=statistics.mean(c['unavailable_ns'] for c in cars) / 1e9,
        chargers=len(stations),
        occupied_fraction=sum(c['occupation_s'] for c in cars) / span / len(stations),
        active_fraction=sum(c['charging_s'] for c in cars) / span / len(stations),
        total_gain_soc=total_soc,
        gain_soc_per_minute=total_soc * 60 / span,
        throughput_per_hour=report['ordinary_completed'] * 3600 / span,
        mean_end_soc=statistics.mean(c['end_soc'] for c in cars),
        minimum_end_soc=min(c['end_soc'] for c in cars),
        no_observed_increase=sum(not c['increase_ns'] for c in cars),
        no_departure=sum(not c['exit_clear_ns'] for c in cars),
        plug_sessions=Counter(c['plug'] for c in cars),
    )
    write(t.folder, 'per-car.json', details)
    write(t.folder, 'audit.json', report)
    geometry = review(t.folder)
    write(t.folder, 'geometry.json', geometry)
    assert not geometry['violations'] and not summary['duplicate_ids'] and not summary['leg_mismatch']
    assert not report['unfinished'] and not report['no_observed_increase'] and not report['no_departure']
    assert report['charge_completed'] == t.n == report['ordinary_completed'] and summary['jobs'] == 2 * t.n
    assert all(c['delivered'] for c in cars) and report['minimum_end_soc'] >= 0.89
    return report


def run(folder, shape, scheme, n, speed, rate, seconds, base, http):
    doc, stations = plant(n, shape)
    t = Trial(folder, n, base, http, speed=speed)
    conf = roster(n, base)
    conf.update(
        auto_charge=scheme != 'nearest',
        dispatch_policy={'mode': 'classic' if scheme == 'classic' else 'adaptive'},
    )
    write(t.folder, 'config.json', conf)
    write(t.folder, 'layout.smap', doc)
    t.motion_audit = True
    t.charge_rate = rate
    levels = {
        f'V{i}': (0.18 if shape != 'offset' else round(0.16 + 0.01 * ((3 * i) % 5), 2))
        for i in range(1, n + 1)
    }
    if shape in EXTRA_MAPS:
        # The more depleted car can use either plug. Its partner only has the central one.
        levels = {f'V{i}': 0.16 if i % 2 == int(shape != 'mirrored') else 0.19 for i in range(1, n + 1)}
    targets = {i: f'C{(i-1)//2}' for i in range(1, n + 1)}
    if shape in ROW_MAPS:
        width, _ = ROW_MAPS[shape]
        for i in range(1, n + 1):
            levels[f'V{i}'], targets[i] = row_request(i, width)
    for car, level in levels.items():
        t.controller_args += ['--initial-soc', f'{car}={level}']
    low = [
        dict(id=f'fixed-{i}', type='charge', robot=f'V{i}', target=targets[i], exit=f'A{i}', priority=100)
        for i in range(1, n + 1)
    ]
    work = [dict(id=f'work-{i}', target=f'B{i}', robot=f'V{i}') for i in range(1, n + 1)]
    setup_log = dict(
        shape=shape,
        scheme=scheme,
        n=n,
        speed=speed,
        rate=rate,
        seconds=seconds,
        levels=levels,
        stream=work,
        nearest=low if scheme == 'nearest' else [],
        release_delay=2.0,
    )
    with t:
        begin = setup(t, doc)
        setup_log['begin_ns'] = begin
        if scheme == 'nearest':
            t.orders(low)
        time.sleep(max(0, 2 - (time.perf_counter_ns() - begin) / 1e9))
        setup_log['released_ns'] = time.perf_counter_ns()
        write(t.folder, 'window.json', setup_log)
        t.orders(work)
        deadline = begin + round(1e9 * seconds)
        with (t.folder / 'samples.jsonl').open('x', encoding='utf8') as series:
            while True:
                s = t.state()
                stamp = time.perf_counter_ns()
                item = dict(
                    ns=stamp,
                    online=sum(v['online'] for v in s['vehicles'].values()),
                    hold=s['hold'],
                    energy_wait=s['energy_wait'],
                    states=Counter(j['state'] for j in s['tasks']),
                )
                print(json.dumps(item, ensure_ascii=False), file=series, flush=True)
                assert not s['error'] and all(c.poll() is None for c in t.children)
                if stamp >= deadline:
                    write(t.folder, 'last-state.json', s)
                    break
                time.sleep(min(0.45, (deadline - stamp) / 1e9))
        t.report()
    return audit(t, setup_log, stations)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--count', type=int, default=20)
    p.add_argument('--shapes', choices=MAPS + EXTRA_MAPS + tuple(ROW_MAPS), nargs='+', default=list(MAPS))
    p.add_argument('--schemes', choices=SCHEMES, nargs='+', default=list(SCHEMES))
    p.add_argument('--trials', type=int, default=1)
    p.add_argument('--speed', type=float, default=1.5)
    p.add_argument('--rate', type=float, default=0.12)
    p.add_argument('--seconds', type=float, default=52)
    p.add_argument('--base', type=int, default=42204)
    p.add_argument('--http', type=int, default=18901)
    args = p.parse_args()
    if (
        not 2 <= args.count <= 100
        or args.count % 2
        or any(args.count % ROW_MAPS[s][0] for s in args.shapes if s in ROW_MAPS)
        or not 0 < args.speed <= 20
        or not 0 < args.rate <= 1
        or not 0 < args.seconds <= 300
        or not 1 <= args.trials <= 20
    ):
        p.error('invalid comparison configuration')
    args.folder.mkdir(parents=True)
    comparisons = {}
    for rep in range(args.trials):
        for shape in args.shapes:
            key = f'{rep+1}-{shape}'
            reports = comparisons[key] = {}
            for scheme in args.schemes if rep % 2 == 0 else args.schemes[::-1]:
                result = run(
                    args.folder / key / scheme,
                    shape,
                    scheme,
                    args.count,
                    args.speed,
                    args.rate,
                    args.seconds,
                    args.base,
                    args.http,
                )
                reports[scheme] = result
                print(
                    key, scheme, round(result['mean_wait_s'], 3), round(result['mean_end_soc'], 4), flush=True
                )
                write(args.folder, 'summary.json', comparisons)
            if 'nearest' in reports:
                base = reports['nearest']['mean_wait_s']
                reports['gain_fraction'] = {
                    s: (base - reports[s]['mean_wait_s']) / base if base else None
                    for s in args.schemes
                    if s != 'nearest'
                }
                write(args.folder, 'summary.json', comparisons)


if __name__ == '__main__':
    main()
