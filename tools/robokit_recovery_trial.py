"""Crash the trial console during a held grant. Reopen an online backup against the same peer."""
import argparse
import json

from robokit_database import snapshot
from robokit_trial import Trial, wait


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


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder')
    parser.add_argument('--base', type=int, default=23804)
    parser.add_argument('--http', type=int, default=18673)
    args = parser.parse_args()
    run(Trial(args.folder, base=args.base, http=args.http, drop=True, speed=2.0))
