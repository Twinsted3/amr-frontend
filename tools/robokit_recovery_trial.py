"""Crash the trial console during a held grant. Reopen an online backup against the same peer."""
import argparse
import json

from robokit_database import snapshot
from robokit_trial import Trial, wait, roster, holding_stations


def run(trial):
    with trial as t:
        t.provision()
        spec = dict(id='hold', target='B1')
        t.orders([spec])

        def status(value):
            return wait(lambda: next((j for j in t.state()['tasks'] if j['state'] == value), None))

        job = status('executing')
        t.api('field/fleet/tasks', {'id': 'hold', 'operation': 'pause'})
        paused = status('paused')
        assert job['grant'] == paused['grant']
        backup = t.folder / 'restore.db'
        info = snapshot(t.db, backup)
        assert info['jobs'] == {'paused': 1}
        t.child.kill()
        t.child.wait(timeout=8)
        t.db = backup
        t.server()
        wait(lambda: t.command('status')['lock']['locked'] is False)
        assert t.state()['tasks'][0]['state'] == 'unknown'
        t.command('acquire')
        restored = status('paused')
        assert restored['segments'] == paused['segments'] and restored['grant'] == paused['grant']
        t.api('field/fleet/tasks', {'id': 'hold', 'operation': 'resume'})
        done = status('succeeded')
        t.orders([spec])
        assert done['segments'] == job['segments'] and done['grant'] == job['grant']
        events = t.api('field/events')['events']
        assert sum(r['event'] == 'sending' for r in events) == 1
        (t.folder / 'recovery.json').write_text(
            json.dumps(
                dict(backup=info, paused=paused, restored=restored, done=done, events=events), indent=2
            ),
            encoding='utf8',
        )
        assert t.report()['completed'] == 1
        print('lost ACK, pause, online backup, process kill, restored grant, resume, dedup OK')


def run_gate(t):
    cfg = roster(2, t.base)
    cfg['holding_stations'] = holding_stations(2, 'throat')
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    with t:
        t.provision('throat')
        orders = [dict(id=f'run{i}', robot=f'V{i}', target=f'B{i}') for i in (1, 2)]

        def task(key, state):
            return wait(
                lambda: next((j for j in t.state()['tasks'] if j['id'] == key and j['state'] == state), None),
                30,
            )

        def control(op):
            t.api('field/fleet/tasks', dict(id='run1', operation=op))

        t.orders(orders)
        task('run1', 'executing')
        control('pause')
        front = task('run1', 'paused')
        back = task('run2', 'holding')
        backup = t.folder / 'restore.db'
        info = snapshot(t.db, backup)
        assert info['jobs'] == {'paused': 1, 'holding': 1}
        t.child.kill()
        t.child.wait(timeout=8)
        t.db = backup
        t.server()
        for name in ('V1', 'V2'):
            wait(lambda: t.command('status', name)['lock']['locked'] is False)
        assert [j['state'] for j in t.state()['tasks']] == ['unknown', 'unknown']
        for name in ('V1', 'V2'):
            t.command('acquire', name)
        for key, state, original in [('run1', 'paused', front), ('run2', 'holding', back)]:
            recovered = task(key, state)
            for field in ('grant', 'legs', 'segments'):
                assert recovered[field] == original[field]
        control('resume')
        first = task('run1', 'succeeded')
        second = task('run2', 'succeeded')
        t.orders(orders)
        report = t.report()
        assert (
            second['crossing_ns'] >= first['complete_ns'] and second['completed_legs'][0] == back['segments']
        )
        assert (
            report['completed'] == 2
            and report['legs'] == 3
            and not report['duplicate_ids']
            and not report['leg_mismatch']
        )
        (t.folder / 'recovery.json').write_text(
            json.dumps(
                dict(
                    backup=info,
                    front=front,
                    back=back,
                    first=first,
                    second=second,
                    events=t.api('field/events')['events'],
                ),
                indent=2,
            ),
            encoding='utf8',
        )
        print(
            'Two controllers, paused leader, stopped follower, online backup, kill, original grants, no replay OK'
        )


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder')
    parser.add_argument('--base', type=int, default=23804)
    parser.add_argument('--http', type=int, default=18673)
    parser.add_argument('--holding', action='store_true', help='双车等待线断点恢复')
    args = parser.parse_args()
    if args.holding:
        run_gate(Trial(args.folder, n=2, base=args.base, http=args.http, drop=True, speed=5))
    else:
        run(Trial(args.folder, base=args.base, http=args.http, drop=True, speed=2.0))
