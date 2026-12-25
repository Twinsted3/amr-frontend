"""Commission an explicit two-dock SMAP through HTTP, then audit TCP, storage and physical traces."""
import argparse
import json
from pathlib import Path
import sqlite3
import time

from robokit_scenarios import Plan, commission
from robokit_trial import Trial, wait, roster


def docks(*, detailed=False, payload=600.0, timeout=60.0, service=0.6, competition=False):
    p = Plan('high-bays')
    p.point('A1', 0, 0)
    p.point('C', 0, 10)
    p.point('B', 5, 10)
    p.point('A2', 10, 10)
    p.point('F', 18, 10)
    p.chain('A1', 'C', 'B', 'A2', 'F')
    p.station('P', 'A1', -3.8, 0)
    p.station('D', 'A2', 6.2, 10)
    for name, entry, lift, down, kind in [
        ('P', 'A1', 0.41, 0.09, 'pickup'),
        ('D', 'A2', 0.31, 0.12, 'dropoff'),
    ]:
        p.points[name]['workcell'] = dict(
            kind=kind,
            map_version='1.0.6',
            ingress=[entry, name],
            egress=[name, entry],
            payload_kg=payload,
            pallet='800x1200',
            pickup_height_m=lift,
            dropoff_height_m=down,
            fork_zero_m=0.01,
            timeout_s=timeout,
            service_s=service,
            position_m=0.04,
            heading_rad=0.05,
            recognition=True,
        )
        p.points[name]['ignoreDir'] = p.points[entry]['ignoreDir'] = False
    if detailed:
        p.points['B']['ignoreDir'] = False
        p.points['D']['workcell']['maneuver'] = ['B', 'A2']
        p.link('C', 'A2', one_way=True)
    if competition:
        p.point('Z', -10, -10)
        p.point('G', 30, 10)
        p.link('Z', 'A1', one_way=True)
        p.link('F', 'G', one_way=True)
    for c in p.edges:
        a, b = c['startPos']['pos'], c['endPos']['pos']
        for i in (1, 2):
            c['controlPos' + str(i)] = {k: a[k] + i * (b[k] - a[k]) / 3 for k in ('x', 'y')}
        c['drive_reverse'] = bool(c['property'][0]['int32Value'])
        if c['instanceName'] == 'Z-A1':
            c.update(
                className='BezierPath', controlPos1=dict(x=-10.0, y=-4.0), controlPos2=dict(x=-4.0, y=0.0)
            )
    return p.document()


def rows(path):
    return [json.loads(x) for x in path.read_text(encoding='utf8').splitlines()]


def run(parent, key, base, http):
    t = Trial(parent / key, n=1, base=base, http=http, speed=8)
    cfg = roster(1, base)
    if key == 'limited':
        cfg['vehicles'][0]['max_height'] = 0.38
    if key == 'no-module':
        cfg['vehicles'][0]['features'] = ['transport']
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    t.controller_args = [
        '--motion-log',
        t.folder / 'motion.jsonl',
        '--wire-log',
        t.folder / 'wire.jsonl',
    ]
    if key == 'no-recognition':
        t.controller_args += ['--fault', 'no-recognition']
    if key in ('no-module', 'peer-no-module'):
        t.controller_args += ['--without-recognition']
    spec = dict(
        id='dock',
        robot='V1',
        type='transport',
        pickup='P',
        target='D',
        exit='F',
        weight_kg=650 if key == 'too-heavy' else 200,
    )
    document = docks(detailed=key == 'detailed')
    if key == 'timeout':
        next(p for p in document['advancedPointList'] if p['instanceName'] == 'P')['workcell'][
            'timeout_s'
        ] = 2
    if key == 'measured':
        next(p for p in document['advancedPointList'] if p['instanceName'] == 'D')['workcell'][
            'payload_kg'
        ] = 210
    if key == 'pallet':
        spec['pallet'] = '1000x1200'
    (t.folder / 'input.json').write_text(json.dumps([document, spec], indent=2), encoding='utf8')
    with t:
        commission(t, document)
        if key in ('limited', 'too-heavy', 'pallet', 'no-module'):
            try:
                t.orders([spec])
            except ValueError as e:
                assert e.args[0] == 409 and ('工位' in str(e) or '叉高' in str(e)), e
                assert not t.state()['tasks'] and not rows(t.folder / 'accepted-0.jsonl')
                return dict(status='denied', cause=str(e), sends=0)
            raise AssertionError('unqualified order accepted')
        t.orders([spec])
        t.orders([spec])
        if key == 'peer-no-module':

            def rejected():
                r = t.state()['tasks'][0]
                return r if r.get('rejected_api') else None

            job = wait(rejected)
            assert not rows(t.folder / 'accepted-0.jsonl') and job['state'] in ('rejected', 'unknown')
            return dict(status='controller rejection', response=job['rejected_api'], grant=job['grant'])
        if key == 'timeout':

            def stopped():
                j = t.state()['tasks'][0]
                if j.get('dock_stopped') and j['state'] == 'unknown':
                    return j

            held = wait(stopped, 35)
            assert held['leg'] == 0 and held['custody']['holder'] == 'V1'
            args = dict(
                operation='review_dock',
                id=spec['id'],
                robot='V1',
                grant=held['grant'],
                task_id=held['segments'][-1]['task_id'],
                map_id=t.mid,
                revision=held['revision'],
                note='isolated fixture, 250 kg, stopped at pickup',
                confirm=True,
            )
            for changed in (dict(task_id='stale'), dict(note=''), dict(confirm=False), dict(revision=0)):
                try:
                    t.api('field/fleet/tasks', dict(args, **changed))
                except ValueError as e:
                    assert e.args[0] == 409
                else:
                    raise AssertionError(changed)
            assert len(rows(t.folder / 'accepted-0.jsonl')) == 1
            t.api('field/fleet/tasks', args)
            exit_held = wait(lambda: (j if (j := stopped()) and j['leg'] == 1 else None), 35)
            assert exit_held['custody']['holder'] == 'V1'
            try:
                t.api('field/fleet/tasks', args)
            except ValueError as e:
                assert e.args[0] == 409
            else:
                raise AssertionError('stale dock approval')
            t.api(
                'field/fleet/tasks',
                dict(
                    args,
                    revision=exit_held['revision'],
                    note='exit checked at A1 with pallet',
                    task_id=exit_held['segments'][-1]['task_id'],
                ),
            )

        def check():
            job = t.state()['tasks'][0]
            if job['state'] in ('succeeded', 'failed', 'rejected') or (
                job['state'] == 'unknown'
                and ('作业中断' in job['detail'] or key == 'measured' and '工位限制' in job['detail'])
            ):
                return job

        result = wait(check, 110)
        (t.folder / 'job.json').write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding='utf8')
        events = rows(t.folder / 'motion.jsonl')
        seen = [v for line in rows(t.folder / 'accepted-0.jsonl') for v in line['ids']]
        assert len(seen) == len(set(seen))
        if key == 'measured':
            assert len(seen) == 1 and result['leg'] == 0 and result['grant'] and result['state'] == 'unknown'
            assert t.state()['vehicles']['V1']['station'] == 'P' and any(
                r['event'] == 'loaded' for r in events
            )
            assert not any(r['event'] == 'unloaded' for r in events)
            return dict(status='held', grant=result['grant'], segments=seen, detail=result['detail'])
        if key == 'no-recognition':
            assert result['state'] == 'unknown' and result['grant'] and len(seen) == 1
            assert any(r['event'] == 'recognition-failed' for r in events)
            assert not any(r['event'] in ('loaded', 'lifting', 'unloaded', 'reverse') for r in events)
            assert t.state()['vehicles']['V1']['station'] == 'A1'
            return dict(status='held', grant=result['grant'], segments=seen)
        assert result['state'] == 'succeeded' and result['custody']['holder'] == 'D'
        assert t.state()['vehicles']['V1']['station'] == 'F'
        loaded, unloaded = [r for r in events if r['event'] in ('loaded', 'unloaded')]
        assert loaded['height'] == 0.42 and unloaded['height'] == 0.13, (loaded, unloaded)
        assert loaded['station'] == 'P' and unloaded['station'] == 'D'
        assert loaded['kg'] == 250 and unloaded['kg'] == 0
        assert any(r['event'] == 'recognized' and r['station'] == 'A1' for r in events)
        legs = [*result['completed_legs'], result['segments']]
        assert seen == [s['task_id'] for leg in legs for s in leg]
        assert legs[0][-1].get('recognize') is True
        for leg in legs:
            for seg in leg:
                if {'P', 'D'} & {seg['source_id'], seg['id']}:
                    assert seg['max_speed'] <= 0.28
                    assert seg['method'] == ('backward' if seg['id'] in ('P', 'D') else 'forward')
                    samples = [abs(r['vx']) for r in events if r['task_id'] == seg['task_id']]
                    assert 0 < max(samples) <= 0.28
        with sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True) as db:
            assert db.execute('select count(*) from rk_cargo').fetchone()[0] == len(legs)
        if key == 'detailed':
            assert any(leg[0]['source_id'] == 'B' and leg[-1]['id'] == 'A2' for leg in legs)
        if key == 'timeout':
            assert len(result['dock_reviews']) == 2 and result['dock_reviews'][0]['task_id'] == seen[0]
        return dict(
            status='delivered',
            grant=result['grant'],
            segments=seen,
            phases=result['phases'],
            loaded=loaded,
            unloaded=unloaded,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    names = [
        'docks',
        'detailed',
        'too-heavy',
        'limited',
        'no-recognition',
        'pallet',
        'measured',
        'timeout',
        'no-module',
        'peer-no-module',
    ]
    parser.add_argument('--cases', nargs='+', choices=names, default=names)
    parser.add_argument('--base', type=int, default=36404)
    parser.add_argument('--http', type=int, default=18741)
    args = parser.parse_args()
    args.folder.mkdir(parents=True, exist_ok=False)
    results = {}
    for k, key in enumerate(args.cases):
        results[key] = run(args.folder, key, args.base + k * 100, args.http + k)
        print(key, results[key]['status'], flush=True)
        (args.folder / 'summary.json').write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding='utf8'
        )


if __name__ == '__main__':
    main()
