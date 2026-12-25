"""Exercise controller/service failures through real child-process sockets and durable isolated stores."""
import argparse
import json
from pathlib import Path
import sqlite3
import time
from collections import Counter

from robokit_trial import Trial, wait


def stop_test_process(child):
    if child.poll() is not None:
        raise RuntimeError(f'unexpected process exit {child.pid}: {child.returncode}')
    child.kill()
    child.wait(timeout=8)


class RecoveryCase(Trial):
    def __init__(self, folder, base, http, mode, kinematic=False):
        super().__init__(folder, base=base, http=http, speed=1.5 if kinematic else 6)
        self.mode = mode
        self.controller_args = [
            '--state-dir',
            self.folder / 'controller',
            '--motion-log',
            self.folder / 'motion-1.jsonl',
            '--wire-log',
            self.folder / 'wire-1.jsonl',
        ]
        if kinematic:
            self.controller_args.append('--kinematic')
        if mode in ('drop-before', 'fail-first', 'no-pallet', 'no-pressure', 'lose-suffix', 'reject-once'):
            self.controller_args += ['--fault', mode]
        self.evidence = []

    def task(self, state, key='job', *, condition=None):
        def read():
            for j in self.state()['tasks']:
                if j['id'] == key and j['state'] == state and (not condition or condition(j)):
                    return j

        job = wait(read, 70)
        self.evidence.append(job)
        return job

    def control(self, operation, **options):
        return self.api('field/fleet/tasks', dict(id='job', operation=operation, **options))

    def restart(self, both=False, forget=False):
        if both:
            stop_test_process(self.child)
        stop_test_process(self.peers[0])
        if not both:
            wait(lambda: not self.state()['vehicle']['online'])
            self.task('unknown')
        peer = self.spawn(
            'console/sim/robokit_controller.py',
            '--base',
            self.base,
            '--speed',
            self.speed,
            '--state-dir',
            self.folder / 'controller',
            '--motion-log',
            self.folder / 'motion-2.jsonl',
            '--wire-log',
            self.folder / 'wire-2.jsonl',
            '--accept-log',
            self.folder / 'accepted-1.jsonl',
            *(['--forget-history'] if forget else []),
        )
        self.peers = [peer]
        if both:
            self.server()
        wait(lambda: self.state()['vehicle']['online'])
        self.task('unknown')

        # All status channels from before a controller crash must retire. Reopen
        # read-only observations, then issue a single operator acquisition.
        def observe():
            try:
                return self.command('status')['lock']['locked'] is False
            except ValueError:
                return False

        wait(observe)
        self.command('acquire')
        wait(lambda: self.state()['vehicle']['owned'])

    def recover(self, j, action, **attrs):
        return self.control(
            action,
            map_id=self.mid,
            grant=j['grant'],
            robot='V1',
            confirm=True,
            task_id=(j.get('missing') or {}).get('task_id'),
            **attrs,
        )

    def reject(self, j, action):
        try:
            self.recover(j, action)
        except ValueError as exc:
            assert exc.args[0] == 409
            self.evidence.append(dict(rejected=exc.args[1]))
            return
        raise AssertionError('unsafe recovery accepted')

    def scenario(self):
        mode = self.mode
        self.provision(shared=mode == 'lose-suffix')
        load = mode in ('loaded', 'lost-cargo-history', 'no-pallet', 'no-pressure', 'kinematic')
        order = dict(id='job', robot='V1', target='B1')
        if load:
            order.update(type='transport', pickup='P', target='D', exit='B1')
        self.orders([order])
        if mode in ('drop-before', 'lose-suffix', 'reject-once'):
            job = self.task('unknown', condition=lambda j: j.get('missing'))
            if mode == 'reject-once':
                self.reject(job, 'resend')
                assert job['rejected_api'] == 40003
                return
            self.recover(job, 'resend')
            done = self.task('succeeded')
            assert done['grant'] == job['grant'] and done['segments'] == job['segments']
            assert done['replayed']['index'] == int(mode == 'lose-suffix')
            assert done['output_ns'] == job['output_ns']
        elif mode == 'fail-first':
            failed = self.task('failed')
            self.reject(failed, 'resend')
            self.recover(failed, 'redo', new_id='retry')
            new = self.task('succeeded', 'retry')
            assert new['redo_of']['id'] == 'job' and failed['grant'] != new['grant']
            assert failed == self.task('failed')
        elif mode in ('no-pressure', 'no-pallet'):
            failed = self.task('unknown', condition=lambda j: '载荷' in j['detail'] or '中断' in j['detail'])
            self.reject(failed, 'resend')
            self.orders([dict(id='later', target='B1')])
            time.sleep(0.5)
            self.task('queued', 'later')
            assert self.task('unknown')['grant'] == failed['grant']
        elif mode == 'kinematic':
            self.task('succeeded')
        else:
            job = self.task('executing', condition=lambda j: j['leg'] == int(load))
            if mode in ('forgot', 'lost-cargo-history'):
                wait(lambda: not self.state()['vehicle']['station'])
            self.control('pause')
            paused = self.task('paused')
            if load:
                assert self.state()['vehicle']['fork']['fork_pressure_actual'] > 0
            self.restart(
                both=mode in ('both', 'lost-cargo-history'), forget=mode in ('forgot', 'lost-cargo-history')
            )
            if mode in ('forgot', 'lost-cargo-history'):
                missing = self.task('unknown', condition=lambda j: j.get('missing'))
                self.reject(missing, 'resend')
                self.orders([dict(id='later', target='A1')])
                time.sleep(0.6)
                self.task('queued', 'later')
                assert self.task('unknown')['grant'] == paused['grant']
                if load:
                    assert self.state()['vehicle']['fork']['fork_pressure_actual'] > 0
            else:
                recovered = self.task('paused')
                assert recovered['segments'] == paused['segments'] and job['grant'] == recovered['grant']
                self.control('resume')
                done = self.task('succeeded')
                assert done['grant'] == job['grant']
                assert self.state()['vehicle']['fork']['fork_pressure_actual'] == 0
        self.orders([order])

    def inspect(self):
        motions = [
            json.loads(row)
            for path in sorted(self.folder.glob('motion-*.jsonl'))
            for row in path.read_text(encoding='utf8').splitlines()
        ]
        counter = Counter(r['event'] for r in motions)
        completed = [r['task_id'] for r in motions if r['event'] == 'completed']
        assert len(set(completed)) == len(completed), 'a physical segment executed twice'
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            jobs = [json.loads(r[0]) for r in db.execute('SELECT body FROM rk_jobs ORDER BY seq')]
            intent_ids = [
                s['task_id']
                for (text,) in db.execute('SELECT segments FROM rk_intents')
                for s in json.loads(text)
            ]
            assert set(completed) <= set(intent_ids)
        if self.mode in ('loaded', 'kinematic'):
            assert counter['loaded'] == counter['unloaded'] == 1
            assert set(completed) == set(intent_ids)
            stages = [
                r['event']
                for r in motions
                if r['event'] in ('reverse', 'lifting', 'loaded', 'lowering', 'unloaded')
            ]
            assert stages == ['reverse', 'lifting', 'loaded', 'reverse', 'lowering', 'unloaded'], stages
        if self.mode in ('no-pressure', 'lost-cargo-history'):
            assert counter['loaded'] == 1 and not counter['unloaded']
        if self.mode in ('drop-before', 'lose-suffix'):
            assert set(completed) == set(intent_ids)
        if self.mode in ('forgot', 'lost-cargo-history', 'no-pressure', 'no-pallet', 'reject-once'):
            assert jobs[0]['state'] == 'unknown' and counter['accepted'] <= (
                2 if self.mode == 'lost-cargo-history' else 1
            )
        return dict(
            mode=self.mode, events=counter, executed=len(completed), states=[j['state'] for j in jobs]
        )


def run(folder, cases):
    folder.mkdir(parents=True)
    summary = []
    for i, mode in enumerate(cases):
        trial = RecoveryCase(folder / mode, 26804 + 100 * i, 18560 + i, mode, mode == 'kinematic')
        try:
            with trial:
                trial.scenario()
            result = trial.inspect()
        except Exception as exc:
            import traceback

            result = dict(mode=mode, error=str(exc), trace=traceback.format_exc())
        (trial.folder / 'evidence.json').write_text(
            json.dumps(trial.evidence, ensure_ascii=False, indent=2), encoding='utf8'
        )
        print(mode, result.get('error') or result['states'], flush=True)
        summary.append(result)
        (folder / 'summary.json').write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8'
        )
    if any('error' in row for row in summary):
        raise SystemExit(1)


if __name__ == '__main__':
    scenarios = [
        'drop-before',
        'lose-suffix',
        'fail-first',
        'reject-once',
        'controller',
        'both',
        'forgot',
        'loaded',
        'lost-cargo-history',
        'no-pallet',
        'no-pressure',
        'kinematic',
    ]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=scenarios, default=scenarios)
    args = parser.parse_args()
    run(args.folder.resolve(), args.cases)
