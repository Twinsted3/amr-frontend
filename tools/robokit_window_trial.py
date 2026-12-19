"""An empty detour, a new crossing occupant, an upstream reuse and a service restart."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from robokit_geometry import review
from robokit_order_trial import Orders
from robokit_scenarios import Plan, commission
from robokit_trial_audit import verify_windows


def graph():
    plan = Plan('passing')
    for name, x, y in [('A1', 0, 0), ('A2', 24, 0), ('B1', 48, 0),
                       ('H1', 0, 14), ('J1', 24, 14), ('A3', 12, 24), ('B3', 12, 14)]:
        plan.point(name, x, y)
    plan.chain('A1', 'A2', 'B1')
    plan.chain('A1', 'H1', 'J1', 'B1')
    # This is an independent crossing, not a topological connection to H1-J1.
    plan.chain('A3', 'B3')
    return plan.document()


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def save(path, data):
    with path.open('x', encoding='utf8') as out:
        json.dump(data, out, ensure_ascii=False, indent=2)


def exercise(t):
    commission(t, graph())
    t.orders([dict(id='through', robot='V1', target='B1')])
    first = t.task('through', 'executing')
    assert len(first['legs']) == 1 and first['goals'] == ['H1'] and len(first['windows']) == 3
    assert first['conflict']['blockers'] == ['V2']
    # V3 can enter the middle of the uncommitted second section while V1 is en route.
    t.orders([dict(id='cross', robot='V3', target='B3')])
    cross = t.task('cross', 'succeeded')
    parked = t.task('through', 'holding')
    assert cross['output_ns'] < parked['stopped_ns']
    # The first segment is already clear. V2 can reuse the vacated origin while V1 waits.
    t.orders([dict(id='reuse', robot='V2', target='A1')])
    reuse = t.task('reuse', 'succeeded')
    assert reuse['commit_ns'] >= parked['cleared_windows'][0]['stopped_ns']
    assert t.task('through', 'holding')['segments'] == first['segments']
    save(t.folder / 'before.json', t.state())
    original = t.child.pid
    t.restart()
    assert t.child.pid != original
    recovered = t.task('through', 'holding')
    assert recovered['grant'] == first['grant'] and recovered['segments'] == first['segments']
    assert len(recovered['wire_sends']) == 1
    with closing(sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute("SELECT leg FROM rk_intents WHERE job='through'").fetchall() == [(0,)]
    save(t.folder / 'waiting.json', t.state())
    # A fresh release must precede the next intent, also when the original service is gone.
    t.orders([dict(id='exit', robot='V3', target='A3')])
    clear = t.task('exit', 'succeeded')
    done = t.task('through', 'succeeded')
    assert done['wire_sends'][1]['commit_ns'] >= clear['complete_ns']
    assert done['legs'] == first['windows'] and len(done['cleared_windows']) == 2
    assert len(done['wire_sends']) == 3 and done['grant'] == first['grant']
    final = t.state()
    assert not final['hold'] and not final['error'] and len(final['tasks']) == 4
    assert [final['vehicles']['V' + str(i)]['station'] for i in (1, 2, 3)] == ['B1', 'A1', 'A3']
    save(t.folder / 'finished.json', final)
    save(t.folder / 'servers.json', [original, t.child.pid])


def audit(folder):
    with closing(sqlite3.connect((folder / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        jobs = {k: json.loads(v) for k, v in db.execute('SELECT id,body FROM rk_jobs')}
        intents = {}
        for job, leg, name, grant, blob in db.execute('SELECT job,leg,vehicle,grant_id,segments FROM rk_intents'):
            assert jobs[job]['grant'] == grant
            intents[job, leg] = name, [s['task_id'] for s in json.loads(blob)]
    assert len(jobs) == 4 and len(intents) == 6 and all(j['state'] == 'succeeded' for j in jobs.values())
    packets = [json.loads(l) for l in (folder / 'accepted-0.jsonl').read_text(encoding='utf8').splitlines()]
    received = {r['ids'][0]: r for r in packets}
    assert len(received) == len(packets) == len(intents)
    for vehicle, keys in intents.values():
        assert received[keys[0]]['ids'] == keys and received[keys[0]]['vehicle'] == vehicle
    data = verify_windows(folder, dict(motion_audit=True), jobs, intents, received)
    through = jobs['through']
    old = next(r for r in read(folder/'before.json')['tasks'] if r['id'] == 'through')
    recovered = next(r for r in read(folder/'waiting.json')['tasks'] if r['id'] == 'through')
    assert old['state'] == recovered['state'] == 'holding' and len(recovered['legs']) == 1
    assert old['grant'] == recovered['grant'] == through['grant']
    assert old['cleared_windows'][0]['run'] != recovered['cleared_windows'][0]['run']
    assert jobs['cross']['output_ns'] < old['stopped_ns'] <= jobs['reuse']['commit_ns']
    assert jobs['exit']['complete_ns'] <= through['wire_sends'][1]['commit_ns']
    geometry = review(folder)
    assert not geometry['violations']
    return dict(servers=read(folder / 'servers.json'), orders=len(jobs), accepted=len(received),
                grant=through['grant'], geometry=geometry, **data)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('folder', type=Path)
    cli.add_argument('--base', type=int, default=45604)
    cli.add_argument('--http', type=int, default=18886)
    cli.add_argument('--review', action='store_true')
    args = cli.parse_args()
    if not __debug__:
        cli.error('assertions required')
    root = args.folder.resolve()
    if not args.review:
        trial = Orders(root, 3, args.base, args.http)
        cfg = read(trial.config)
        cfg.update(holding_stations=['H1', 'J1'], clearance_stations=['H1', 'J1'])
        trial.config.write_text(json.dumps(cfg), encoding='utf8')
        trial.controller_args[1] = root / 'motion-0.jsonl'
        with trial:
            try:
                exercise(trial)
            except Exception:
                if trial.child.poll() is None:
                    save(root / 'failure.json', trial.state())
                raise
    result = audit(root)
    if args.review:
        assert result == read(root / 'summary.json')
    else:
        save(root / 'summary.json', result)
    print(result)
