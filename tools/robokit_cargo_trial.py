"""Independent warehouse fixture demonstrating RFID continuity across two real TCP sessions."""
import argparse
import json
from pathlib import Path
import sqlite3
import time

from robokit_fault_trial import stop_test_process
from robokit_trial import Trial, wait, roster


def warehouse():
    stations = {}
    edges = []

    def add(name, x, y=0, pre=None):
        station = dict(
            instanceName=name,
            pos=dict(x=x, y=y),
            dir=0,
            ignoreDir=True,
            className='ActionPoint' if pre else 'LocationMark',
        )
        if pre:
            station['property'] = [dict(key='prepoint', type='string', stringValue=pre)]
        stations[name] = station

    def pair(a, b):
        for start, end in ((a, b), (b, a)):
            reverse = stations[end]['className'] == 'ActionPoint'
            edges.append(
                dict(
                    instanceName=start + '-' + end,
                    className='DegenerateBezier',
                    startPos=dict(instanceName=start, pos=stations[start]['pos']),
                    endPos=dict(instanceName=end, pos=stations[end]['pos']),
                    property=[
                        dict(
                            key='direction',
                            int32Value=int(reverse),
                            value='MQ==' if reverse else 'MA==',
                            type='int',
                        )
                    ],
                )
            )

    for key, x in [('B1', -28), ('A1', -18), ('M', 0), ('A2', 18), ('B2', 28)]:
        add(key, x)
    for a, b in [('B1', 'A1'), ('A1', 'M'), ('M', 'A2'), ('A2', 'B2')]:
        pair(a, b)
    for key, start in [('P', 'A1'), ('X', 'M'), ('D', 'A2')]:
        add(key, stations[start]['pos']['x'], 7, start)
        pair(start, key)
    add('Q', -18, -7, 'A1')
    pair('A1', 'Q')
    return dict(
        header=dict(mapName='transfer', version='1.0.6'),
        advancedPointList=list(stations.values()),
        advancedCurveList=edges,
    )


def run(folder, key, index):
    trial = Trial(folder / key, n=2, base=25204 + index * 200, http=18521 + index, speed=12)
    cfg = roster(2, trial.base)
    for row in cfg['vehicles']:
        row.update(interfaces=['bin', 'io'])
    trial.config.write_text(json.dumps(cfg), encoding='utf8')
    inventory = trial.folder / 'fixture.json'
    inventory.write_text(
        json.dumps(
            {'P': 1001, **({'X': 1002} if key == 'occupied' else {'Q': 1002} if key == 'multiple' else {})}
        ),
        encoding='utf8',
    )
    trial.controller_args = [
        '--inventory',
        inventory,
        '--state-dir',
        trial.folder / 'controller',
        '--motion-log',
        trial.folder / 'motion.jsonl',
        '--wire-log',
        trial.folder / 'wire.jsonl',
    ]
    if key == 'bin-offline':
        trial.controller_args += ['--fault', 'bin-offline']
    with trial as t:
        for vehicle in ('V1', 'V2'):
            t.command('acquire', vehicle)
        wait(lambda: all(s['owned'] for s in t.state()['vehicles'].values()))
        t.command('scan')
        t.command('finish')
        mid = t.command('result')['id']
        t.mid = t.api(f'maps/{mid}/edit', dict(map=warehouse(), use=True))['id']
        t.api('field/map-application', dict(id=t.mid))
        for name, station in [('V1', 'A1'), ('V2', 'B1' if key == 'multiple' else 'A2')]:
            t.command('locate', name, map_id=t.mid, station=station)
        wait(lambda: t.api('health')['eligible'] == 2)
        order = dict(
            id='delivery',
            robot='V1',
            type='transport',
            pickup='P',
            target='D',
            exit='B2',
            handover=dict(station='X', exit='B1', robot='V2', rfid=999 if key == 'wrong-tag' else 1001),
        )
        if key == 'multiple':
            del order['handover']
            order.update(target='X', additional=[dict(pickup='Q', target='D')])
        if key == 'success':
            for second in (
                dict(order, id='duplicate'),
                dict(id='interference', type='transport', pickup='X', target='P', exit='B1'),
            ):
                try:
                    t.orders([order, second])
                except ValueError as exc:
                    assert exc.args[0] == 409 and not t.state()['tasks']
                else:
                    raise AssertionError('simultaneous transfer accepted')
        t.orders([order])
        t.orders([order])
        if key in ('bin-offline', 'restart'):

            def expect():
                j = t.state()['tasks'][0]
                return (
                    j
                    if (
                        j.get('blocked_send')
                        if key == 'bin-offline'
                        else j['state'] == 'executing' and j.get('leg') == 1 and j.get('vehicle') == 'V1'
                    )
                    else None
                )

            prior = wait(expect, 25)
            if key == 'restart':
                t.api('field/fleet/tasks', dict(id=order['id'], operation='pause'))
                wait(lambda: t.state()['tasks'][0]['state'] == 'paused')
                stop_test_process(t.child)
                stop_test_process(t.peers[0])
                t.peers = [
                    t.spawn(
                        'console/sim/robokit_controller.py',
                        '--base',
                        t.base,
                        '--count',
                        2,
                        '--speed',
                        t.speed,
                        '--state-dir',
                        t.folder / 'controller',
                        '--inventory',
                        inventory,
                        '--accept-log',
                        t.folder / 'accepted-2.jsonl',
                        '--motion-log',
                        t.folder / 'motion-2.jsonl',
                        '--wire-log',
                        t.folder / 'wire-2.jsonl',
                        '--fault',
                        'paused-bin-busy',
                    )
                ]
                t.server()
                for vehicle in ('V1', 'V2'):
                    t.command('acquire', vehicle)
                wait(lambda: all(v['owned'] for v in t.state()['vehicles'].values()))
                wait(lambda: t.state()['tasks'][0]['state'] == 'paused')
                # A controller that cannot refresh its bin must keep the same paused queue.
                try:
                    t.api('field/fleet/tasks', dict(id=order['id'], operation='resume'))
                except ValueError as exc:
                    assert exc.args[0] == 409 and '6901' in str(exc) and '40102' in str(exc)
                    (t.folder / 'busy.json').write_text(json.dumps(exc.args), encoding='utf8')
                else:
                    raise AssertionError('a rejected bin detection must stop the resume')
                frozen = t.state()['tasks'][0]
                assert frozen['state'] == 'paused' and frozen['custody']['holder'] == 'V1'
                assert frozen['segments'] == prior['segments'] and frozen['grant'] == prior['grant']
                t.api('field/fleet/tasks', dict(id=order['id'], operation='resume'))
            else:
                assert '占用不符' in prior['detail'] and prior['leg'] == 1 and prior['custody']['holder'] == 'V1'
                action = dict(
                    operation='retry_leg',
                    id=order['id'],
                    grant=prior['grant'],
                    confirm=True,
                    map_id=t.mid,
                    robot='V1',
                    task_id=prior['segments'][0]['task_id'],
                )
                t.api('field/fleet/tasks', action)
                try:
                    t.api('field/fleet/tasks', action)
                except ValueError as exc:
                    assert exc.args[0] == 409
                else:
                    raise AssertionError('duplicate retry')

        def check():
            job = t.state()['tasks'][0]
            if (
                key == 'wrong-tag'
                and job['state'] == 'unknown'
                and '标签' in job['detail']
                or key == 'occupied'
                and job['state'] == 'rejected'
                and '占用不符' in job['detail']
            ):
                return job
            return job if job['state'] == 'succeeded' else None

        result = wait(check, 30)
        if key == 'occupied':
            assert result['state'] == 'rejected' and result['blocked_send'] and not result.get('wire_sends')
        elif key == 'multiple':
            assert result['state'] == 'succeeded' and result['custody']['holder'] == 'D'
            assert t.state()['vehicles']['V1']['station'] == 'B2'
        elif key == 'wrong-tag':
            time.sleep(0.5)
            assert result['custody']['observed'] == [1001] and result['custody']['state'] == 'mismatch'
            assert result['custody']['holder'] is None
            assert (
                result['state'] == 'unknown'
                and result['vehicle'] == 'V1'
                and t.state()['vehicles']['V1']['fork']['fork_pressure_actual'] > 0
            )
            assert not any(
                r['vehicle'] == 'V2' and r['event'] == 'sending' for r in t.api('field/events')['events']
            )
        else:
            assert result['state'] == 'succeeded' and result['exchange']['phase'] == 'delivered'
            assert result['custody']['holder'] == 'D' and result['custody']['cleared'] == 'B2'
            assert (
                t.state()['vehicles']['V1']['station'] == 'B1'
                and t.state()['vehicles']['V2']['station'] == 'B2'
            )
        (t.folder / 'job.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
        with sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True) as db:
            receipts = [json.loads(r[0]) for r in db.execute('SELECT evidence FROM rk_cargo ORDER BY rowid')]
            grants = {
                s['task_id']: v
                for v, ss in db.execute('SELECT vehicle,segments FROM rk_intents')
                for s in json.loads(ss)
            }
        samples = list(map(json.loads, (t.folder / 'motion.jsonl').read_text(encoding='utf8').splitlines()))
        if key == 'restart':
            samples += list(
                map(json.loads, (t.folder / 'motion-2.jsonl').read_text(encoding='utf8').splitlines())
            )
            assert sum(s['event'] == 'rpc-3002' for s in samples) == 1
        movement = [s for s in samples if s['event'] == 'completed']
        assert len(set(r['task_id'] for r in movement)) == len(movement)
        assert all(grants[r['task_id']] == r['vehicle'] for r in movement)
        loaded = [s for s in samples if s['event'] == 'loaded']
        if key == 'occupied':
            assert (
                not movement
                and not loaded
                and not receipts
                and not any(s['event'] == 'accepted' for s in samples)
            )
        elif key == 'multiple':
            assert [(x['vehicle'], x['cargo']) for x in loaded] == [('V1', 1001), ('V1', 1002)]
            assert [r['stage'] for r in receipts] == ['pickup', 'dropoff'] * 2 + ['exit']
            assert [r['station'] for r in receipts] == ['P', 'X', 'Q', 'D', 'B2']
            assert len(movement) == len(grants)
        elif key != 'wrong-tag':
            assert [(x['vehicle'], x['cargo']) for x in loaded] == [('V1', 1001), ('V2', 1001)]
            assert [r['stage'] for r in receipts] == ['pickup', 'dropoff', 'exit'] * 2
            cleared = next(r['ns'] for r in movement if r['vehicle'] == 'V1' and r['station'] == 'B1')
            second = next(r['ns'] for r in samples if r['vehicle'] == 'V2' and r['event'] == 'accepted')
            assert cleared <= result['exchange']['released_ns'] < second
            assert len(movement) == len(grants)
        else:
            assert [(x['vehicle'], x['cargo']) for x in loaded] == [('V1', 1001)]
            assert not any(r['vehicle'] == 'V2' and r['event'] == 'accepted' for r in samples)
        evidence = dict(
            case=key,
            result=result['state'],
            completed=len(movement),
            proofs=receipts,
            held_by=result['custody'],
            detail=result['detail'],
        )
        (t.folder / 'audit.json').write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf8'
        )
        print(key, result['state'], len(movement), len(receipts), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    cases = ['multiple', 'success', 'wrong-tag', 'occupied', 'bin-offline', 'restart']
    parser.add_argument(
        '--cases',
        nargs='+',
        default=cases,
        choices=cases,
    )
    args = parser.parse_args()
    if len(set(args.cases)) != len(args.cases):
        parser.error('重复场景请使用另一独立目录')
    args.folder.mkdir(parents=True)
    for n, key in enumerate(args.cases):
        run(args.folder, key, n)
