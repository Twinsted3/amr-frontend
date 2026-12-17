"""Paired same-layout selection, stale settings, loaded capacity and starvation tests."""
import argparse
import json
from pathlib import Path
import time
from robokit_order_trial import Orders
from robokit_trial import roster
from robokit_scenarios import Plan, commission


def fixture():
    p = Plan('selection')
    for k, x, y in [('A1', -10, 0), ('A2', 0, 30), ('S', 0, 0), ('B', 14, 0)]:
        p.point(k, x, y)
    p.chain('A1', 'S', 'B')
    p.link('A2', 'S')
    p.station('P', 'S', 0, -7)
    p.station('D', 'B', 14, -7)
    return p.document()


def run(folder, case, index):
    t = Orders(folder / case, 2, 24004 + 200 * index, 18431 + index)
    t.speed = 10
    t.controller_args += ['--initial-soc', 'V1=0.30', '--initial-soc', 'V2=0.85']
    cfg = roster(2, t.base)
    cfg['vehicles'][0].update(capacity_kg=500, performance=dict(empty_speed_mps=0.45))
    cfg['vehicles'][1].update(performance=dict(empty_speed_mps=0.7))
    cfg['dispatch_policy'] = dict(
        mode=case if case in ('classic', 'distance', 'balanced') else 'adaptive', normal_wait_s=30
    )
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    with t:
        commission(t, fixture())
        if case == 'age':
            t.orders([dict(id='park', robot='V1', type='standby', target='A1')])
            park = t.task('park', 'standby')
            t.orders([dict(id='old', robot='V1', target='S', priority=-100)])
            old = t.task('old', 'queued')
            deadline = time.monotonic() + 33
            while time.time() - old['created'] <= 30.1:
                if time.monotonic() > deadline:
                    raise TimeoutError('waiting for real aging')
                time.sleep(0.2)
            t.orders([dict(id='urgent', robot='V1', target='B', priority=100)])
            t.action(park, 'finish_standby')
            done = t.task('old', 'succeeded')
            urgent = t.task('urgent', 'succeeded')
            assert done['complete_ns'] < urgent['output_ns'] and '超过' in done['selection']['rank']
        elif case == 'capacity':
            base = dict(id='haul', target='D', type='transport', pickup='P', exit='B', weight_kg=800)
            t.orders([dict(base, id='over', weight_kg=2300)])
            queued = t.task('over', 'queued', lambda j: j.get('decision'))
            assert queued['decision']['excluded'] == {'载荷超限': 2}
            t.action(queued, 'cancel')
            t.orders([base])
            done = t.task('haul', 'succeeded')
            assert done['vehicle'] == 'V2' and done['selection']['excluded'] == {'载荷超限': 1}
        else:
            t.orders([dict(id='test', target='S')])
            if case == 'policy':
                first = t.task('test', 'executing')
                t.action(first, 'pause')
                paused = t.task('test', 'paused')
                previous = t.state()['policy']
                change = dict(
                    operation='policy',
                    map_id=t.mid,
                    confirm=True,
                    revision=previous['revision'],
                    settings=dict(mode='distance', weights=dict(travel=1, congestion=0, energy=0)),
                )
                for invalid in (
                    dict(mode='faster'),
                    dict(normal_wait_s=0),
                    dict(weights={}),
                    dict(reserve_soc=0),
                ):
                    try:
                        t.api('field/fleet/tasks', dict(change, settings=invalid))
                    except ValueError as exc:
                        assert exc.args[0] == 409
                    else:
                        raise AssertionError('invalid policy accepted')
                saved = t.api('field/fleet/tasks', change)['policy']
                try:
                    t.api('field/fleet/tasks', change)
                except ValueError as exc:
                    assert exc.args[0] == 409
                else:
                    raise AssertionError('stale request changed policy')
                t.restart()
                current = t.state()['policy']
                assert current['revision'] == saved['revision'] and current['settings'] == saved['settings']
                after = t.task('test', 'paused')
                assert after['grant'] == paused['grant'] and after['selection'] == first['selection']
                t.action(after, 'resume')
            done = t.task('test', 'succeeded')
            assert done['vehicle'] == ('V1' if case in ('classic', 'distance') else 'V2')
            assert done['selection']['eligible'] == 2
            if case == 'policy':
                t.orders([dict(id='new', target='B')])
                next_job = t.task('new', 'succeeded')
                assert next_job['selection']['revision'] == 2 and next_job['selection']['mode'] == 'distance'
        audit = t.verify()
        return dict(vehicle=done['vehicle'], selection=done['selection'], audit=audit)


if __name__ == '__main__':
    cases = ['classic', 'distance', 'balanced', 'adaptive', 'policy', 'capacity', 'age']
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', choices=cases, nargs='+', default=cases)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    results = {}
    for index, name in enumerate(args.cases):
        results[name] = run(args.folder, name, index)
        print(name, results[name]['selection']['reason'], flush=True)
        (args.folder / 'summary.json').write_text(
            json.dumps(results, indent=2, ensure_ascii=False), encoding='utf8'
        )
