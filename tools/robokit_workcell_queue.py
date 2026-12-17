"""Two TCP forklifts, one explicit dock and its full exit. Stop/restart never creates another grant."""
import argparse
import json
from pathlib import Path
import time
from robokit_order_trial import Orders
from robokit_geometry import review
from robokit_scenarios import commission
from robokit_workcell_trial import docks, rows
from robokit_trial import wait


def blocked(t):
    commission(t, docks(competition=True), dict(V1='A1', V2='F'))
    t.orders([dict(id='haul', robot='V1', type='transport', pickup='P', target='D', exit='F')])
    t.task('haul', 'queued', lambda j: 'V2' in j['detail'])
    time.sleep(0.25)
    assert not rows(t.folder / 'accepted-0.jsonl')
    t.restart()
    t.task('haul', 'queued', lambda j: 'V2' in j['detail'])
    assert not rows(t.folder / 'accepted-0.jsonl')
    t.orders([dict(id='clear', robot='V2', target='G')])
    left = t.task('clear', 'succeeded')
    order = wait(
        lambda: next(
            (j for j in t.state()['tasks'] if j['id'] == 'haul' and j['state'] == 'succeeded'), None
        ),
        85,
    )
    assert order['output_ns'] > left['complete_ns']
    assert order['custody']['holder'] == 'D'
    return 'haul'


def monitor(t, business, restart):
    order = t.task(business, 'executing', lambda j: j['leg'] == 0)
    assert order['vehicle'] == 'V1'
    t.orders([dict(id='contender', robot='V2', target='A1')])
    waiter = t.task('contender', 'queued', lambda j: 'V1' in j['detail'])
    assert not waiter.get('grant')
    at = t.task(business, 'executing', lambda j: j['leg'] == 1)
    if restart:
        t.action(at, 'pause')
        parked = t.task(business, 'paused')
        assert parked['custody']['holder'] == 'V1' and parked['custody']['mass'] == 250
        t.restart()
        again = t.task(business, 'paused')
        assert again['grant'] == order['grant'] and again['segments'] == parked['segments']
        t.task('contender', 'queued')
        assert not any(r['vehicle'] == 'V2' for r in rows(t.folder / 'accepted-0.jsonl'))
        t.action(again, 'resume')
    second = t.task('contender', 'succeeded')
    end = t.task(business, 'succeeded')
    assert end['grant'] == order['grant'] and end['custody']['holder'] == 'D'
    proof = t.api('field/fleet/history?id=' + business)['cargo']
    assert len(proof) == 6
    clear = next(r for r in proof if r.get('dock') == 'P' and r.get('clearance_checked'))
    assert clear['station'] == 'A1' and clear['mass'] == 250 and clear['at_ns'] < second['output_ns']
    physical = t.motion()
    leaving = next(
        r['ns'] for r in physical if r['event'] == 'completed' and r['task_id'] == clear['segment']
    )
    accepted = next(r['accepted_ns'] for r in rows(t.folder / 'accepted-0.jsonl') if r['vehicle'] == 'V2')
    assert leaving < accepted
    return dict(
        restart=restart,
        cleared_ns=leaving,
        verified_ns=clear['at_ns'],
        second_sent_ns=second['output_ns'],
        second_received_ns=accepted,
        grant=order['grant'],
    )


def verify(t):
    result = t.verify()
    assert all(v == 'succeeded' for v in result['jobs'].values())
    assert result['completed'] == result['accepted']
    state = t.state()
    assert state['vehicles']['V1']['station'] == 'F'
    actual = [r for r in t.motion() if r['event'] in ('loaded', 'unloaded')]
    assert [(r['vehicle'], r['station'], r['height']) for r in actual] == [
        ('V1', 'P', 0.42),
        ('V1', 'D', 0.13),
    ]
    result['geometry'] = review(t.folder)
    assert not result['geometry']['violations'] and result['geometry']['vehicles'] == 2
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--base', type=int, default=31904)
    p.add_argument('--http', type=int, default=18705)
    names = ['restart', 'blocked']
    p.add_argument('--cases', nargs='+', choices=names, default=names)
    args = p.parse_args()
    args.folder.mkdir(parents=True, exist_ok=False)
    results = {}
    for i, name in enumerate(args.cases):
        with Orders(args.folder / name, 2, args.base + i * 200, args.http + i) as t:
            if name == 'restart':
                commission(t, docks(competition=True), dict(V1='A1', V2='Z'))
                t.orders([dict(id='service', type='transport', pickup='P', target='D', exit='F', robot='V1')])
                transition = monitor(t, 'service', True)
            else:
                blocked(t)
                transition = {}
            results[name] = dict(**verify(t), transition=transition)
            print(name, results[name]['jobs'], flush=True)
        (args.folder / 'summary.json').write_text(json.dumps(results, indent=2), encoding='utf8')
