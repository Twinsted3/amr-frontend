"""Verify cutover, a partial controller refusal and rollback in the same four/five-vehicle session."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from robokit_database import snapshot
from robokit_fault_trial import stop_test_process
from robokit_geometry import review
from robokit_incident_trial import channel, save
from robokit_order_trial import Orders
from robokit_trial import layout, wait


def reject(f):
    try:
        f()
    except ValueError as exc:
        assert exc.args[0] in (400, 409), exc
        return json.loads(exc.args[1])['error']
    raise AssertionError('missing rejection')


def views(t, start):
    events = [e for e in t.motion() if e['ns'] >= start]
    maps = {r['map'] for r in events if r['event'] in ('accepted', 'drive', 'completed')}
    assert len(maps) == 1 and all(r['map'] in maps for r in events if r['event'] == 'rpc-2002')
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / 'config.json').write_bytes(t.config.read_bytes())
        (folder / 'motion.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf8')
        report = review(folder)
    assert report['vehicles'] == t.n and not report['violations']
    report.update(token=maps.pop(), first_event_ns=start, last_event_ns=events[-1]['ns'])
    return report


def ready_at(t, expected):
    vehicles = t.state()['vehicles']
    assert set(vehicles) == set(expected)
    for v, station in expected.items():
        t.command('locate', v, map_id=t.mid, station=station, angle=0.1)
    wait(lambda: t.api('health')['eligible'] == t.n, 15)
    current = t.state()
    assert all(
        c['station'] == expected[v] and c['map_verified'] and c['owned']
        for v, c in current['vehicles'].items()
    )
    return current


def installed(t, mid):
    t.api('field/map-application', dict(id=mid))
    wait(lambda: t.state()['active_map_id'] == mid)
    t.mid = mid


def counts(t):
    return Counter(op for op, _, _ in channel(t.folder) if op in (4010, 2022, 2002, 3066, 3002, 3067))


def run(t):
    reject_notes = {}
    home = {f'V{i}': f'A{i}' for i in range(1, t.n + 1)}
    original = t.provision('mixed')
    before = t.api(f'maps/{original}/edit')
    save(t.folder, 'before.json', t.state())

    def version(name):
        doc = {**before['map'], **layout(t.n, 'mixed', True)}
        doc['header']['mapName'] = name
        if name == 'unsafe':
            route = next(e for e in doc['advancedCurveList'] if e['endPos']['instanceName'] == 'P3')
            route['property'][0].update(int32Value=0, value='MA==')
        return t.api(f'maps/{original}/edit', dict(map=doc, use=False))['id']

    split = version('collision')
    winner = version('bypass')
    unsafe = version('unsafe')
    assert len({split, original, winner, unsafe}) == 4
    assert t.api(f'maps/{original}/edit')['map'] == before['map']
    sent = counts(t)
    reject_notes['direction'] = reject(lambda: installed(t, unsafe))
    assert '倒入正出' in reject_notes['direction']
    assert counts(t) == sent and t.state()['active_map_id'] == original and not snapshot(t.db)['pending_map']
    # V3 drives on the original version. Changing maps during a live grant is disallowed.
    t.orders([dict(id='original', robot='V3', target='B3')])
    active = t.task('original', 'executing')
    sent = counts(t)
    reject_notes['moving'] = reject(lambda: installed(t, winner))
    assert counts(t) == sent and t.state()['active_map_id'] == original
    finished = t.task('original', 'succeeded')
    assert active['grant'] == finished['grant'] and finished['map_id'] == original
    home['V3'] = 'B3'
    results = [views(t, 0)]
    # Only the last truck already has an incompatible file. An incomplete rollout is not an active map.
    sent = counts(t)
    reject_notes['partial'] = reject(lambda: installed(t, split))
    assert f'V{t.n}' in reject_notes['partial'] and '同名' in reject_notes['partial']
    assert counts(t) - sent == Counter({4010: t.n - 1, 2022: t.n - 1})
    frozen = t.state()
    save(t.folder, 'partial.json', frozen)
    assert not frozen['active_map_id'] and frozen['map_status']['state'] == 'uncertain'
    assert [frozen['vehicles'][f'V{i}']['map'] for i in range(1, t.n + 1)] == ['collision'] * (t.n - 1) + [
        'mixed'
    ]
    assert snapshot(t.db)['pending_map'] == split
    probe = dict(id='forbidden', robot='V1', target='B1')
    reject_notes['partial-order'] = reject(lambda: t.orders([probe]))
    stop_test_process(t.child)
    t.server()
    assert snapshot(t.db)['pending_map'] == split and not t.state()['active_map_id']
    for v in home:
        wait(lambda: t.command('status', v)['lock'].get('locked') is False)
        t.command('acquire', v)
    wait(lambda: all(c['owned'] for c in t.state()['vehicles'].values()))
    reject_notes['restart-order'] = reject(lambda: t.orders([probe]))
    assert counts(t)[3066] == 1
    save(t.folder, 'after-restart.json', t.state())
    # Reapply the last fully confirmed version, re-localize where each truck actually stopped.
    installed(t, original)
    assert not snapshot(t.db)['pending_map']
    start = time.perf_counter_ns()
    save(t.folder, 'rollback.json', ready_at(t, home))
    t.orders([dict(id='reverted', robot='V3', target='A3')])
    job = t.task('reverted', 'succeeded')
    assert job['map_id'] == original and t.state()['vehicles']['V3']['station'] == 'A3'
    results.append(views(t, start))
    home['V3'] = 'A3'
    installed(t, winner)
    sent = counts(t)
    reject_notes['old-location'] = reject(lambda: t.command('locate', 'V1', map_id=original, station='A1'))
    assert counts(t) == sent
    start = time.perf_counter_ns()
    save(t.folder, 'after.json', ready_at(t, home))
    reject_notes['old-order'] = reject(
        lambda: t.api('field/fleet/tasks', dict(map_id=original, orders=[probe]))
    )
    assert counts(t)[3066] == 2
    t.orders([dict(id=f'parallel-{i}', robot=f'V{i}', target=f'B{i}') for i in range(1, t.n + 1)])
    jobs = [t.task(f'parallel-{i}', 'succeeded') for i in range(1, t.n + 1)]
    assert all(j['map_id'] == winner for j in jobs)
    assert [s['id'] for s in jobs[1]['segments']] == ['X0', 'Y0', 'B2'] and jobs[1]['conflict'][
        'action'
    ] == 'detour'
    assert jobs[1]['output_ns'] < jobs[0]['complete_ns']
    results.append(views(t, start))
    assert results[0]['token'] == results[1]['token'] != results[2]['token']
    final = t.state()
    save(t.folder, 'final.json', final)
    assert all(c['station'] == 'B' + v[1:] and c['map'] == 'bypass' for v, c in final['vehicles'].items())
    with sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True) as db:
        claims = dict(db.execute('SELECT job,map_id FROM rk_intents'))
        assert len(claims) == 2 + t.n and 'forbidden' not in claims
        assert all(
            mid == (winner if job.startswith('parallel-') else original) for job, mid in claims.items()
        )
        saved = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
        assert saved['map_id'] == winner and set(saved['rk_tokens'].values()) == {results[2]['token']}
    verified = t.verify()
    assert verified['accepted'] == verified['completed'] and counts(t)[3066] == len(claims)
    return dict(
        maps=dict(original=original, partial=split, applied=winner, unsafe=unsafe),
        rejected=reject_notes,
        counts=counts(t),
        snapshots=results,
        paths=[j['legs'] for j in jobs],
        **verified,
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--base', type=int, default=33104)
    parser.add_argument('--http', type=int, default=18973)
    parser.add_argument('--count', type=int, choices=(4, 5), nargs='+', default=[4, 5])
    args = parser.parse_args()
    if len(set(args.count)) != len(args.count):
        parser.error('duplicate vehicle count')
    args.folder.mkdir(parents=True)
    report = {}
    for i, n in enumerate(args.count):
        case = f'fleet-{n}'
        trial = Orders(args.folder / case, n, args.base + i * 600, args.http + i)
        conflict = trial.folder / 'collision.smap'
        doc = layout(n, 'mixed')
        doc['header']['mapName'] = 'collision'
        conflict.write_text(json.dumps(doc), encoding='utf8')
        trial.controller_args += ['--stored-map', f'V{n}={conflict}']
        trial.speed = 7
        with trial as t:
            report[case] = run(t)
        print(case, report[case]['jobs'], report[case]['rejected'], flush=True)
        save(args.folder, 'summary.json', report)
