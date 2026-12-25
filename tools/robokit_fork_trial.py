"""CAS record API and wire checks for in-motion and arrival heights and a guarded reach return."""
import argparse
import json
from pathlib import Path
import time

from robokit_order_trial import Orders
from robokit_incident_trial import channel, save, snapshot
from robokit_trial import wait

CASES = [
    'reach',
    'paused',
    'stuck',
    'fixed',
    'unfitted',
    'height',
    'invalid',
    'file',
    'missing',
    'misnamed',
    'no-file-interface',
    'bad-sensor',
    'dual',
    'retract',
    'reboot',
]
EXTEND = dict(source_id='A1', id='B1', operation='ForkForward', fork_dist=0.16)
RETRACT = dict(source_id='SELF_POSITION', id='SELF_POSITION', operation='ForkForward', fork_dist=0.0)
RETURN = dict(source_id='B1', id='A1', operation='Wait')


def fixture(t, case):
    if case in ('file', 'missing', 'misnamed', 'no-file-interface', 'bad-sensor'):
        if case != 'no-file-interface':
            cfg = json.loads(t.config.read_text(encoding='utf8'))
            cfg['vehicles'][0]['interfaces'].append('resources')
            save(t.folder, 'config.json', cfg)
        if case == 'bad-sensor':
            t.controller_args += ['--without-recognition']
        return
    if case not in ('fixed', 'height'):
        cfg = json.loads(t.config.read_text(encoding='utf8'))
        cfg['vehicles'][0]['reach_limit_m'] = 0.18
        save(t.folder, 'config.json', cfg)
    if case not in ('fixed', 'height', 'unfitted'):
        t.controller_args += ['--reach-limit', '.18']
    if case == 'stuck':
        t.controller_args += ['--fault', 'reach-stuck']
    t.speed = 4.0
    t.drop = case in ('reach', 'height')
    if case == 'reboot':
        t.controller_args += ['--state-dir', t.folder / 'controller']


def issue(t, steps):
    r = t.api('task-management/chain', dict(taskName='actuator', steps=steps))
    t.api('field/execute-record', dict(id=r['id'], revision=r['revision'], kind='chain', map_id=t.mid))
    return r['id']


def invalid(t, steps):
    try:
        issue(t, steps)
    except ValueError as exc:
        assert exc.args[0] in (400, 409, 422), exc
    else:
        raise AssertionError('accepted invalid fork chain')
    assert not t.state()['tasks']
    assert not any(op == 3066 for op, _, _ in channel(t.folder))


def dual(t):
    from robokit_scenarios import commission, Plan
    from robokit_geometry import review

    p = Plan('overhang')
    p.point('A1', -10.0, 0.0)
    p.point('B1', 0.0, 0.0)
    p.point('A2', 1.5, 5.0)
    p.point('B2', 12.0, 8.0)
    p.link('A1', 'B1')
    p.link('A2', 'B2')
    commission(t, p.document())
    key = issue(t, [EXTEND, RETRACT, RETURN])
    j = t.task(key, 'queued', lambda j: 'V2' in j.get('detail', ''))
    assert not j.get('grant') and not (t.folder / 'accepted-0.jsonl').read_text().strip()
    snapshot(t, 'oversize-claim')
    t.orders([dict(id='free', robot='V2', target='B2')])
    free = t.task('free', 'succeeded')
    done = t.task(key, 'succeeded')
    assert done['output_ns'] > free['complete_ns']
    geometry = review(t.folder)
    assert not geometry['violations']
    save(t.folder, 'geometry.json', geometry)
    snapshot(t, 'released')
    return dict(key=key, minimum=geometry['minimum_m'], **t.verify())


def reboot(t):
    from robokit_fault_trial import stop_test_process

    stop_test_process(t.child)
    stop_test_process(t.peers[0])
    t.peers = [
        t.spawn(
            'console/sim/robokit_controller.py',
            '--base',
            t.base,
            '--speed',
            t.speed,
            '--reach-limit',
            0.18,
            '--state-dir',
            t.folder / 'controller',
            '--motion-log',
            t.folder / 'resumed.jsonl',
            '--wire-log',
            t.folder / 'after-wire.jsonl',
            '--accept-log',
            t.folder / 'accepted-1.jsonl',
        )
    ]
    t.server()
    t.command('acquire')
    wait(lambda: t.state()['vehicle']['owned'])


class CheckFork(Orders):
    def motion(self):
        rows = super().motion()
        extra = self.folder / 'resumed.jsonl'
        if extra.exists():
            rows.extend(map(json.loads, extra.read_text(encoding='utf8').splitlines()))
        return rows


def execute(t, case):
    if case == 'dual':
        return dual(t)
    t.provision()
    snapshot(t, 'initial')
    if case in ('file', 'missing', 'misnamed', 'no-file-interface', 'bad-sensor'):
        file = 'shelf/standard.shelf'
        if case == 'missing':
            file = 'shelf/absent.shelf'
        spec = dict(id='shelf', type='transport', pickup='P', target='D', exit='B1', recfile=file)
        if case in ('misnamed', 'no-file-interface'):
            attempts = (
                [file]
                if case == 'no-file-interface'
                else [
                    '../standard.shelf',
                    'shelf/X.zip',
                    '/shelf/x.shelf',
                    'shelf/../x.shelf',
                    True,
                    None,
                    'shelf/b c.shelf',
                ]
            )
            for value in attempts:
                try:
                    t.orders([dict(spec, recfile=value)])
                except ValueError as exc:
                    assert exc.args[0] in (400, 409, 422)
                else:
                    raise AssertionError('accepted unapproved recognition name or capability')
            assert not t.state()['tasks'] and not any(op == 3066 for op, _, _ in channel(t.folder))
            return dict(rejected=len(attempts))
        t.orders([spec])
        if case == 'missing':
            j = t.task('shelf', 'rejected')
            assert '识别文件' in j['detail'] and not any(op == 3066 for op, _, _ in channel(t.folder))
            snapshot(t, 'missing-file')
            return dict(missing=True)
        if case == 'bad-sensor':
            j = t.task('shelf', 'unknown', lambda x: x.get('rejected_api'))
            assert not (t.folder / 'accepted-0.jsonl').read_text().strip()
            assert sum(op == 3066 for op, _, _ in channel(t.folder)) == 1
            return dict(ret_code=j['rejected_api'])
        j = t.task('shelf', 'succeeded')
        assert j['custody']['cleared'] == 'B1'
        assert any(
            op == 1798 and json.loads(raw) == dict(type='users', path='shelf')
            for op, raw, _ in channel(t.folder)
        )
        assert [m['recognition_file'] for m in t.motion() if m['event'] == 'recognized'] == [file]
        assert t.api('field/fleet/history?id=shelf')['cargo'][0]['recfile'] == file
        return dict(recognition=file, **t.verify())
    if case == 'invalid':
        for steps in (
            [EXTEND],
            [RETRACT],
            [EXTEND, RETURN],
            [EXTEND, dict(RETRACT, id='B1')],
            [dict(EXTEND, fork_dist=0.21), RETRACT],
            [dict(EXTEND, fork_dist=True), RETRACT],
            [dict(EXTEND, fork_dist=-0.1), RETRACT],
            [dict(EXTEND, operation='Wait'), RETRACT],
            [dict(EXTEND, end_height=0.15), RETRACT],
            [EXTEND, dict(RETRACT, maxSpeed=0.1)],
            [dict(RETURN, operation='ForkHeight', end_height=False)],
            [dict(RETURN, operation='ForkHeight', end_height=1.8)],
            [dict(RETURN, operation='Wait', end_height=0.15)],
        ):
            invalid(t, steps)
        return dict(rejected=13)
    if case == 'fixed':
        invalid(t, [EXTEND, RETRACT])
        return dict(rejected=1)
    if case == 'height':
        key = issue(
            t,
            [
                dict(
                    source_id='A1',
                    id='B1',
                    operation='ForkHeight',
                    start_height=0.15,
                    fork_mid_height=0.36,
                    end_height=0.18,
                    maxSpeed=1.4,
                ),
                dict(RETURN, operation='ForkHeight', end_height=0.29),
            ],
        )
        t.task(key, 'succeeded')
        height = t.state()['vehicle']['fork']['fork_height']
        assert abs(height - 0.29) < 0.005
        logs = t.motion()
        first = [e for e in logs if e['source'] == 'A1']
        assert any(e['event'] == 'forward' and abs(e['height'] - 0.15) < 0.001 for e in first)
        assert any(e['phase'] == 'drive' and 0 < e['vx'] <= 1.4 and 0.15 < e['height'] < 0.36 for e in first)
        assert any(e['phase'] == 'drive' and e['vx'] > 0 and e['height'] == 0.36 for e in first)
        assert [e['height'] for e in logs if e['event'] == 'height-stable'] == [0.18, 0.29]
        assert all(
            e['station'] == e['target'] and e['vx'] == 0 for e in logs if e['event'] == 'height-stable'
        )
        return dict(key=key, height=height, **t.verify())
    key = issue(t, [EXTEND, RETRACT, RETURN])
    if case == 'unfitted':
        row = t.task(key, 'unknown', lambda j: j.get('rejected_api'))
        assert not (t.folder / 'accepted-0.jsonl').read_text().strip()
        t.reject(row, 'resend', task_id=row['segments'][0]['task_id'])
        assert sum(op == 3066 for op, _, _ in channel(t.folder)) == 1
        snapshot(t, 'no-actuator')
        return dict(key=key, ret_code=row['rejected_api'])
    if case == 'stuck':
        row = t.task(key, 'unknown', lambda j: '前移轴' in j.get('detail', ''))
        assert row['leg'] == 0
        t.orders([dict(id='after', robot='V1', target='A1')])
        t.restart()
        t.task(key, 'unknown', lambda j: '前移轴' in j.get('detail', ''))
        t.task('after', 'queued')
        t.reject(row, 'cancel')
        assert sum(op == 3066 for op, _, _ in channel(t.folder)) == 1
        assert len([m for m in t.motion() if m['event'] == 'accepted']) == 1
        snapshot(t, 'not-in-place')
        return dict(key=key, held=True, grant=row['grant'])
    if case in ('paused', 'retract', 'reboot'):
        if case != 'paused':
            t.task(key, 'executing', lambda j: j['leg'] == 1)
        wait(lambda: 0.01 < t.state()['vehicle']['fork'].get('forward_val', 0) < 0.13)
        t.action(t.task(key, 'executing'), 'pause')
        j = t.task(key, 'paused')
        t.reject(j, 'cancel')
        if case == 'reboot':
            reboot(t)
        else:
            t.restart()
        held = t.task(key, 'paused')
        assert held['grant'] == j['grant']
        t.action(held, 'resume')
    j = t.task(key, 'succeeded')
    snapshot(t, 'after-return')
    assert [v['target'] for v in j['extension_records']] == [0.16, 0.0]
    sent = [
        json.loads(raw)['move_task_list'][0]
        for name in ['wire.jsonl', 'after-wire.jsonl']
        if (t.folder / name).exists()
        for op, raw, _ in channel(t.folder, name)
        if op == 3066
    ]
    assert [{k: v for k, v in s.items() if k != 'task_id'} for s in sent] == [EXTEND, RETRACT, RETURN]
    assert len({s['task_id'] for s in sent}) == 3
    rows = t.motion()
    stops = [m for m in rows if m['event'] == 'reach-feedback']
    assert [m['reach'] for m in stops] == [0.16, 0.0]
    assert all(m['station'] == 'B1' and m['vx'] == 0 and m['reach_done'] for m in stops)
    assert not any(m['vx'] and m['reach'] for m in rows)
    assert len([m for m in rows if m['event'] == 'forward']) == 2
    assert any(m['phase'] == 'retracting' and 0 < m['reach'] < 0.16 for m in rows)
    assert t.state()['vehicle']['station'] == 'A1'
    return dict(key=key, proof=j['extension_records'], **t.verify())


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--cases', nargs='+', choices=CASES, default=CASES)
    p.add_argument('--base', type=int, default=44604)
    p.add_argument('--http', type=int, default=18942)
    a = p.parse_args()
    a.folder.mkdir(parents=True)
    summary = {}
    for i, case in enumerate(a.cases):
        t = CheckFork(a.folder / case, 2 if case == 'dual' else 1, a.base + i * 200, a.http + i)
        fixture(t, case)
        try:
            with t:
                summary[case] = execute(t, case)
        except Exception as exc:
            import traceback

            traceback.print_exc()
            summary[case] = dict(error=repr(exc))
        print(case, summary[case], flush=True)
        save(a.folder, 'summary.json', summary)
    if any('error' in x for x in summary.values()):
        raise SystemExit(1)
