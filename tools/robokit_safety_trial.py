"""Roadway cancellation and soft-stop recovery with no server-side pose overrides."""
import argparse
import json
from pathlib import Path
import time

from robokit_fault_trial import stop_test_process
from robokit_order_trial import Orders
from robokit_trial import wait
from robokit_scenarios import Plan, commission


def pause_test(t, loaded=False):
    t.provision()
    job = dict(id='original', robot='V1', target='B1')
    if loaded:
        job.update(type='transport', pickup='P', target='D', exit='B1')
    t.orders([job])
    t.task('original', 'executing', lambda j: j['leg'] == int(loaded))
    wait(lambda: not t.state()['vehicle']['station'])
    ack = t.command('soft_stop')
    assert ack['confirmed'] and t.state()['vehicle']['soft']
    try:
        t.command('soft_reset', confirm=True)
    except ValueError as exc:
        assert exc.args[0] == 409
    else:
        raise AssertionError('unguarded reset of an active task')
    active = t.task('original', 'executing')
    t.action(active, 'pause')
    paused = t.task('original', 'paused')
    t.reject(paused, 'resume')
    t.reject(paused, 'reset_paused', confirm=False)
    t.reject(paused, 'reset_paused', grant='stale')
    t.reject(paused, 'reset_paused', reason='')
    t.action(paused, 'reset_paused', reason='已核对停车、控制权、周边及载荷')
    after = t.task('original', 'paused')
    pos = t.state()['vehicle']['pose']
    time.sleep(0.35)
    actual = t.state()['vehicle']
    assert not actual['soft'] and actual['stopped'] and actual['pose'] == pos
    assert not any(row['event'] == 'rpc-3002' for row in t.motion())
    t.action(after, 'resume')
    done = t.task('original', 'succeeded')
    assert done['grant'] == paused['grant']
    if loaded:
        assert (
            done['custody']['holder'] == 'D' and len([r for r in t.motion() if r['event'] == 'loaded']) == 1
        )
    return t.verify()


def close_later(t):
    doc = Plan('deferred')
    for n, x, y in [('A1', 0, 0), ('B', 20, 0), ('C', 0, 12), ('D', 20, 12)]:
        doc.point(n, x, y)
    doc.chain('A1', 'B', 'D', 'C', 'A1')
    commission(t, doc.document())
    t.orders([dict(id='lead', target='B'), dict(id='back', target='A1')])
    t.action(t.task('lead', 'executing'), 'pause')
    t.task('lead', 'paused')
    data = dict(map_id=t.mid, path='B-A1', confirm=True, operation='close_path', defer=True)
    t.api('field/fleet/tasks', data)
    assert t.state()['deferred_path']['disabled']
    t.api('field/fleet/tasks', dict(data, operation='cancel_path_request'))
    assert not t.state()['deferred_path']
    t.api('field/fleet/tasks', data)
    t.restart()
    assert not t.state()['closed_paths'] and t.state()['deferred_path']['disabled']
    t.action(t.task('lead', 'paused'), 'resume')
    front = t.task('lead', 'succeeded')
    rear = t.task('back', 'succeeded')
    assert front['complete_ns'] < rear['output_ns']
    assert t.state()['closed_paths'] == ['B-A1']
    assert [s['id'] for s in rear['segments']] == ['D', 'C', 'A1']
    t.api('field/fleet/tasks', dict(data, operation='open_path'))
    assert not t.state()['closed_paths']
    return t.verify()


def hold(t):
    t.provision()
    t.orders([dict(id='cancel', target='B1')])
    t.task('cancel', 'executing')
    wait(lambda: not t.state()['vehicle']['station'])
    t.action(t.task('cancel', 'executing'), 'cancel')
    old = t.task('cancel', 'cancelled')
    assert old['road_hold']['active']
    t.orders([dict(id='next', target='B1')])
    t.restart()
    assert t.state()['road_holds']['V1']['grant'] == old['grant']
    rejected = dict(
        operation='confirm_clear',
        id='cancel',
        robot='V1',
        grant=old['grant'],
        map_id=t.mid,
        confirm=True,
        station='A1',
        reason='原授权路线已核对',
    )
    for payload in [rejected, dict(rejected, grant='stale')]:
        try:
            t.api('field/fleet/tasks', payload)
        except ValueError as exc:
            assert exc.args[0] == 409
        else:
            raise AssertionError('released without external parking')
    assert t.task('next', 'queued')
    stop_test_process(t.child)
    stop_test_process(t.peers[0])
    peer = t.spawn(
        'console/sim/robokit_controller.py',
        '--base',
        t.base,
        '--state-dir',
        t.folder / 'controller',
        '--speed',
        t.speed,
        '--motion-log',
        t.folder / 'motion-2.jsonl',
        '--wire-log',
        t.folder / 'wire-2.jsonl',
        '--accept-log',
        t.folder / 'accepted-2.jsonl',
        '--manual-parking',
        'A1',
    )
    t.peers = [peer]
    t.server()
    t.command('acquire')
    wait(lambda: t.state()['vehicle']['owned'])
    assert t.task('next', 'queued')
    assert t.api('field/fleet/tasks', rejected)['confirmed']
    done = t.task('next', 'succeeded')
    assert not t.state()['road_holds'] and done['grant'] != old['grant']
    trace = t.api('field/fleet/history?id=cancel')
    assert trace['jobs'][0]['state'] == 'cancelled' and trace['clearance']['station'] == 'A1'
    events = t.motion() + list(
        map(json.loads, (t.folder / 'motion-2.jsonl').read_text(encoding='utf8').splitlines())
    )
    assert len([e for e in events if e['event'] == 'accepted']) == 2
    assert len([e for e in events if e['event'] == 'completed']) == 1
    return dict(held=old['road_hold'], retired=trace['clearance'], next_job=done['id'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', default=['defer', 'empty', 'loaded', 'hold'])
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    result = {}
    for i, name in enumerate(args.cases):
        test = Orders(args.folder / name, 1, 31304 + i * 100, 18381 + i)
        test.speed = 5 if name == 'defer' else 2
        test.controller_args += ['--state-dir', test.folder / 'controller']
        try:
            with test as t:
                result[name] = (
                    hold(t)
                    if name == 'hold'
                    else close_later(t)
                    if name == 'defer'
                    else pause_test(t, name == 'loaded')
                )
            print(name, 'passed', flush=True)
        except Exception as exc:
            import traceback

            traceback.print_exc()
            result[name] = dict(error=repr(exc))
        (args.folder / 'summary.json').write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8'
        )
    if any('error' in row for row in result.values()):
        raise SystemExit(1)
