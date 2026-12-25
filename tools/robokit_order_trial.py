"""Independent HTTP/TCP checks for queued changes, occupied jobs and confirmed retirement."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import time
from robokit_trial import Trial, roster, wait
from robokit_fault_trial import stop_test_process


class Orders(Trial):
    def __init__(self, folder, n, base, http):
        super().__init__(folder, n, base, http, speed=6)
        cfg = roster(n, base)
        for row in cfg['vehicles']:
            row['interfaces'] = ['routes']
        self.config.write_text(json.dumps(cfg), encoding='utf8')
        self.controller_args = [
            '--motion-log',
            self.folder / 'motion.jsonl',
            '--wire-log',
            self.folder / 'wire.jsonl',
        ]

    def api(self, path, body=None):
        try:
            result = super().api(path, body)
        except ValueError as exc:
            self.record(path, body, dict(error=exc.args))
            raise
        if body or path.startswith('field/fleet/history'):
            self.record(path, body, result)
        return result

    def record(self, path, request, result):
        with (self.folder / 'http.jsonl').open('a', encoding='utf8') as log:
            print(
                json.dumps(
                    dict(at_ns=time.perf_counter_ns(), path=path, request=request, result=result),
                    ensure_ascii=False,
                ),
                file=log,
            )

    def task(self, key, state, check=lambda j: True):
        return wait(
            lambda: next(
                (j for j in self.state()['tasks'] if j['id'] == key and j['state'] == state and check(j)),
                None,
            ),
            35,
        )

    def action(self, j, op, **args):
        body = dict(
            id=j['id'],
            operation=op,
            robot=j.get('vehicle'),
            grant=j.get('grant'),
            map_id=self.mid,
            revision=j['revision'],
            confirm=True,
        )
        return self.api('field/fleet/tasks', {**body, **args})

    def reject(self, j, op, **args):
        try:
            self.action(j, op, **args)
        except ValueError as exc:
            assert exc.args[0] == 409
            return
        raise AssertionError(f'{op} should have been rejected')

    def restart(self):
        stop_test_process(self.child)
        self.server()
        for name in self.state()['vehicles']:
            self.command('acquire', name)
        wait(lambda: all(s['owned'] for s in self.state()['vehicles'].values()))

    def queued(self):
        self.provision('throat')
        self.orders([dict(id='local', robot='V1', target='A1', type='standby')])
        local = self.task('local', 'standby')
        assert not local.get('output_ns') and local['segments'] == []
        self.restart()
        local = self.task('local', 'standby')
        self.orders(
            [
                dict(id='normal', robot='V1', target='B1'),
                dict(id='rush', robot='V1', target='B1', priority=-100),
                dict(id='none', robot='V1', target='H1'),
                dict(id='assign', robot='V1', target='H2', type='standby', wait_s=1),
            ]
        )
        self.action(self.task('none', 'queued'), 'cancel')
        self.action(self.task('assign', 'queued'), 'reassign', new_robot='V2')
        at = self.task('assign', 'standby')
        assert at['vehicle'] == 'V2'
        self.task('assign', 'succeeded')
        old = self.task('rush', 'queued')
        self.reject(old, 'replace', target='B1')
        self.action(old, 'replace', target='H1')
        self.reject(old, 'expedite')
        self.action(self.task('rush', 'queued'), 'expedite')
        self.action(local, 'finish_standby')
        first = self.task('rush', 'succeeded')
        normal = self.task('normal', 'succeeded')
        assert first['complete_ns'] < normal['output_ns'] and first['goals'] == ['H1']
        assert first['original_spec'] == old['spec'] and first['received_ns'] == old['received_ns']
        self.orders([old['spec']])
        self.orders([dict(id='home', robot='V1', type='return', target='A1')])
        self.task('home', 'succeeded')
        trace = self.api('field/fleet/history?id=none')
        assert trace['jobs'][0]['state'] == 'cancelled' and not trace['intents']
        seen = []
        cursor = ''
        while True:
            page = self.api('field/fleet/history?limit=2' + cursor)
            seen.extend(j['id'] for j in page['jobs'])
            if page['before'] is None:
                break
            cursor = '&before=' + str(page['before'])
        assert seen == ['home', 'assign', 'none', 'rush', 'normal', 'local']
        assert self.state()['vehicles']['V1']['station'] == 'A1'

    def change(self, op, after, *, restart=False):
        self.provision('throat')
        original = dict(id='travel', robot='V1', target='B1')
        self.orders([original])
        current = self.task('travel', 'executing')
        self.reject(current, op, **after)
        self.action(current, 'pause')
        paused = self.task('travel', 'paused')
        task_id = paused['segments'][0]['task_id']
        self.reject(paused, op, task_id=task_id, grant='stale', **after)
        self.action(paused, op, task_id=task_id, **after)
        cut = self.task('travel', 'paused', lambda j: j.get('change'))
        self.reject(cut, 'cancel')
        assert cut['progress'][0] == 3 and all(s == 6 for s in cut['progress'][1:])
        if restart:
            self.restart()
            cut = self.task('travel', 'paused')
        self.action(cut, 'resume')
        done = self.task('travel', 'succeeded')
        assert done['received_ns'] == current['received_ns'] and done['grant'] != current['grant']
        assert done['changes'][0]['statuses'] == [4] + [6] * (len(cut['segments']) - 1)
        assert done['changes'][0]['parked'] == 'H1' and done['original_spec'] == original
        assert done['vehicle'] == after.get('new_robot', 'V1') and done['goals'] == [
            after.get('target', 'B1')
        ]
        trace = self.api('field/fleet/history?id=travel')
        assert [e['grant'] for e in trace['intents']] == [current['grant'], done['grant']]
        self.orders([original])
        assert self.api('field/fleet/history?id=travel')['intents'] == trace['intents']
        samples = self.motion()
        first = next(r for r in samples if r['event'] == 'completed' and r['task_id'] == task_id)
        assert first['station'] == 'H1' and first['ns'] <= done['wire_sends'][-1]['output_ns']
        assert not {r['task_id'] for r in samples if r['event'] == 'completed'}.intersection(
            s['task_id'] for s in cut['segments'][1:]
        )

    def loaded(self):
        self.provision()
        self.orders([dict(id='haul', robot='V1', type='transport', pickup='P', target='D', exit='B1')])
        self.action(self.task('haul', 'executing', lambda j: j['leg'] == 1), 'pause')
        paused = self.task('haul', 'paused')
        assert paused['custody']['holder'] == 'V1'
        self.reject(paused, 'replace', target='A1')
        self.reject(paused, 'reassign', new_robot='V2')
        self.reject(paused, 'cancel')
        self.reject(paused, 'stop_after', task_id=paused['segments'][0]['task_id'])
        self.action(paused, 'resume')
        done = self.task('haul', 'succeeded')
        assert done['custody']['holder'] == 'D' and done['custody']['cleared'] == 'B1'
        trace = self.api('field/fleet/history?id=haul')
        assert [e['stage'] for e in trace['cargo']] == ['pickup', 'dropoff', 'exit']

    def motion(self):
        return list(map(json.loads, (self.folder / 'motion.jsonl').read_text(encoding='utf8').splitlines()))

    def verify(self):
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            jobs = [json.loads(r[0]) for r in db.execute('SELECT body FROM rk_jobs ORDER BY seq')]
            intended = {
                s['task_id']: v
                for v, segments in db.execute('SELECT vehicle,segments FROM rk_intents')
                for s in json.loads(segments)
            }
        accepted = [
            (r['vehicle'], task)
            for source in sorted(self.folder.glob('accepted-*.jsonl'))
            for line in source.read_text(encoding='utf8').splitlines()
            for r in [json.loads(line)]
            for task in r['ids']
        ]
        assert len(accepted) == len(intended) and all(intended[t] == v for v, t in accepted)
        assert len(set(accepted)) == len(accepted)
        movements = [(e['vehicle'], e['task_id']) for e in self.motion() if e['event'] == 'completed']
        assert len(set(movements)) == len(movements) and set(movements) <= set(accepted)
        summary = dict(
            jobs={j['id']: j['state'] for j in jobs},
            accepted=len(accepted),
            completed=len(movements),
            events=Counter(e['event'] for e in self.motion()),
        )
        (self.folder / 'audit.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
        return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument(
        '--cases',
        nargs='+',
        choices=['queued', 'replace', 'reassign', 'loaded'],
        default=['queued', 'replace', 'reassign', 'loaded'],
    )
    parser.add_argument('--base', type=int, default=28204)
    parser.add_argument('--http', type=int, default=18487)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    summary = {}
    for k, name in enumerate(args.cases):
        with Orders(
            args.folder / name, 1 if name == 'loaded' else 2, args.base + k * 200, args.http + k
        ) as test:
            if name == 'queued':
                test.queued()
            elif name == 'loaded':
                test.loaded()
            else:
                test.change(
                    name,
                    dict(new_robot='V2') if name == 'reassign' else dict(target='B2'),
                    restart=name == 'replace',
                )
            summary[name] = test.verify()
            print(name, summary[name]['jobs'], flush=True)
    (args.folder / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
