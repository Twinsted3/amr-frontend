"""Check the mixed-ring holdout by reconstructing submissions, physical receipts and clearance times.
Reads only completed evidence. Makes no calls to the running server or simulation.
"""
import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from robokit_track_audit import review


def read(p):
    return json.loads(p.read_text(encoding='utf8'))


def journal(path):
    with path.open(encoding='utf8') as stream:
        for line in stream:
            yield json.loads(line)


def dist(ns, limit=None):
    v = sorted(ns)
    if not v:
        return dict(n=0)
    out = dict(n=len(v), minimum=v[0] / 1e6, maximum=v[-1] / 1e6, mean=sum(v) / len(v) / 1e6)
    for p in (50, 95, 99):
        out['p' + str(p)] = v[math.ceil(len(v) * p / 100) - 1] / 1e6
    if limit is not None:
        out['over'] = sum(x > limit * 1e6 for x in v)
    return out


def inspect(p):
    plan, window, config, options = [
        read(p / n) for n in ('schedule.json', 'window.json', 'config.json', 'options.json')
    ]
    t0, t1, limit, drained = (window[k] for k in ('begin_ns', 'cutoff_ns', 'closed_ns', 'drained_ns'))
    assert t0 < t1 <= limit <= drained
    rows = list(journal(p / 'samples.jsonl'))
    assert rows and not rows[-1]['open']
    groups = list(journal(p / 'batches.jsonl'))
    observed = list(journal(p / 'observations.jsonl'))
    assert len(groups) == len(plan) == len(observed)
    expected = {}
    for i, (e, issued, reply) in enumerate(zip(plan, groups, observed)):
        assert i == reply['index'] and issued['orders'] == [o['id'] for o in e['orders']]
        assert reply['reply']['received'] == len(issued['orders'])
        assert t0 + int(e['due_s'] * 1e9) == issued['due_ns'] <= issued['ns'] <= reply['ns']
        for order in e['orders']:
            assert order['id'] not in expected
            expected[order['id']] = (order, issued['ns'], reply['ns'])
    with closing(sqlite3.connect((p / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)) as c:
        assert c.execute('pragma quick_check').fetchone() == ('ok',)
        jobs = {k: json.loads(body) for k, body in c.execute('select id,body from rk_jobs')}
        cases = {k: json.loads(body) for k, body in c.execute('select id,body from rk_wait_cases')}
        intervention = c.execute(
            "select count(*) from rk_events where event in "
            "('cancelled','retired','released','stop_after','failed','rejected') and job<>''"
        ).fetchone()[0]
        assert intervention == 0
        assert all(cases[k]['phase'] == phase for k, phase in c.execute('select id,phase from rk_wait_cases'))

        conflicts = {k: json.loads(body) for k, body in c.execute('select id,body from rk_conflicts')}
        intended = {
            (k, leg): (v, g, [s['task_id'] for s in json.loads(segments)])
            for k, leg, v, g, segments in c.execute(
                'select job,leg,vehicle,grant_id,segments from rk_intents'
            )
        }
        assert not c.execute('select count(*) from rk_road_holds where active=1').fetchone()[0]
        transient = list(
            c.execute(
                "select detail,count(*),count(distinct job) from rk_events where event='unknown' group by detail"
            )
        )
    auto = {k for k, j in jobs.items() if j.get('energy')}
    yields = {q['yield_job'] for q in cases.values() if q.get('yield_job')}
    original = set(expected)
    assert len(jobs) == len(original) + len(auto) + len(yields) and set(jobs) == original | auto | yields
    rotations = {k for k in original if k.startswith('ring')}
    regular = original - rotations
    devices = {s['id'] for s in config['vehicles']}
    assert {j['vehicle'] for j in jobs.values()} == devices
    assert all(
        jobs[k]['spec'] == spec and start <= jobs[k]['received_ns'] <= end
        for k, (spec, start, end) in expected.items()
    )
    accepted = {}
    for path in p.glob('accepted-*.jsonl'):
        for e in journal(path):
            assert e['ids'][0] not in accepted
            accepted[e['ids'][0]] = e
    accepted_counts = Counter()
    missing = Counter()
    segment_ids = set()
    feedback = []
    negatives = []
    conflicts_by_type = defaultdict(list)
    episode_bounds = defaultdict(list)
    for k, j in jobs.items():
        assert j['state'] == 'succeeded', k
        assert (
            t0
            <= j['received_ns']
            <= j['planned_ns']
            <= j['commit_ns']
            <= j['output_ns']
            <= j['complete_ns']
            <= drained
        )
        assert len(j['wire_sends']) == len(j['legs']) and j['wire_sends'][0]['output_ns'] == j['output_ns']
        for i, send in enumerate(j['wire_sends']):
            car, g, items = intended.pop((k, i))
            request = accepted.pop(items[0])
            assert (
                car == j['vehicle'] == send['vehicle'] == request['vehicle']
                and send['grant'] == g == j['grant']
            )
            assert items == request['ids'] and send['task_id'] == items[0]
            assert send['commit_ns'] <= request['accepted_ns'] <= j['complete_ns']
            assert send['output_ns'] <= send['feedback_ns'] <= j['complete_ns']
            assert not (set(items) & segment_ids) and len(items) == len(set(items))
            segment_ids.update(items)
            accepted_counts[car] += 1
            missing[car] += int(send['reply_ns'] is None)
            feedback.append(send['feedback_ns'] - send['output_ns'])
            delta = request['accepted_ns'] - send['output_ns']
            if delta < 0:
                negatives.append(delta)
            if not i:
                j['observed_ns'] = request['accepted_ns']
        event = j.get('conflict')
        if event:
            assert event == conflicts.pop(event['id'])
            assert (
                j['received_ns']
                <= event['detected_ns']
                <= event['confirmed_ns']
                <= event['decided_ns']
                <= j['commit_ns']
            )
            kind = ('injected_' if k in rotations | yields else 'ordinary_') + event['action']
            conflicts_by_type[kind].append(j['output_ns'] - event['detected_ns'])
            if event['action'] == 'detour':
                assert j['legs'][0] != event['via']
            if k in regular and event['action'] in ('approach', 'detour', 'wait_clear'):
                for a, b in event['via']:
                    if (a.startswith('M') and b.startswith('N')) or (b.startswith('M') and a.startswith('N')):
                        region = int(a[1:])
                    elif (a.startswith('H') and b.startswith('J')) or (
                        b.startswith('H') and a.startswith('J')
                    ):
                        region = (int(a[1:]) - 1) // 4
                    else:
                        continue
                    episode_bounds[event['map_id'], region].append((event['detected_ns'], j['complete_ns']))
                    break
    assert not conflicts and not intended and not accepted
    assert set(accepted_counts) == devices
    merged = 0
    for spans in episode_bounds.values():
        previous = -1
        for start, end in sorted(spans):
            merged += int(start > previous)
            previous = max(previous, end)
    assert len(cases) == 2 * math.ceil(options['seconds'] / options['yield_period'])
    membership = set()
    windows = []
    for key, q in cases.items():
        assert q['phase'] == 'resolved' and q['id'] == key
        seq = q['sequence']
        assert seq[0] in yields and seq[0] == q['yield_job'] and len(seq) == 1 + len(q['members'])
        seen = set()
        first = who = min(q['members'])
        while who not in seen:
            seen.add(who)
            [who] = q['blockers'][who]
        assert first == who and seen == set(q['members']) and len(seen) in (3, 5)
        assert not membership.intersection(seq[1:]) and set(seq[1:]) == set(q['jobs'].values())
        membership.update(seq[1:])
        for a, b in zip(seq, seq[1:]):
            assert jobs[a]['complete_ns'] <= jobs[b]['commit_ns'], (key, a, b)
        issued = jobs[seq[0]]
        assert issued['spec']['target'] in config['yield_stations']
        assert q['first_ns'] <= q['detected_ns'] <= issued['commit_ns'] <= issued['output_ns']
        assert q['last_ns'] >= jobs[seq[-1]]['complete_ns']
        a, b = q['first_ns'], jobs[seq[-1]]['complete_ns']
        windows.append(
            dict(
                id=key,
                members=q['members'],
                sequence=seq,
                first=a,
                detected=q['detected_ns'],
                output=issued['output_ns'],
                receiver=issued['observed_ns'],
                feedback=issued['wire_sends'][0]['feedback_ns'],
                clear=b,
                unrelated_output=sum(a <= jobs[k]['output_ns'] <= b for k in regular),
                unrelated_finish=sum(a <= jobs[k]['complete_ns'] <= b for k in regular),
            )
        )
    assert membership == rotations

    def timing(keys):
        by_stage = {}
        for k in ('planned', 'commit', 'output', 'observed', 'complete'):
            by_stage[k] = dist(
                (jobs[i][k + '_ns'] - jobs[i]['received_ns'] for i in keys), 1000 if k == 'output' else None
            )
        by_stage['receiver_minus_output'] = dist(jobs[i]['observed_ns'] - jobs[i]['output_ns'] for i in keys)
        return by_stage

    geom = review(p)
    assert not geom['violations'] and geom['completed_segments'] == len(segment_ids)
    status = dict(
        scheduled=len(expected),
        terminal=Counter(j['state'] for j in jobs.values()),
        business=len(original),
        ordinary=len(regular),
        ring=len(rotations),
        automatic_power=len(auto),
        automatic_yield=len(yields),
        legs=len(feedback),
        segments=len(segment_ids),
        missing_reply=sum(missing.values()),
        receiver_earlier=len(negatives),
        minimum_delta_ms=min(negatives, default=0) / 1e6,
        min_online=min(q['online'] for q in rows),
        max_pending_s=max(q['oldest'] for q in rows),
    )
    return dict(
        outcomes=status,
        window_s=(limit - t0) / 1e9,
        drain_s=(drained - limit) / 1e9,
        units='ms unless suffixed; no exclusions',
        transient=transient,
        geometry=geom,
        release_delay=dist(q['delay_ns'] for q in groups),
        business=timing(original),
        ordinary=timing(regular),
        injected_original=timing(rotations),
        energy=timing(auto),
        automatic_yield=timing(yields),
        feedback=dist(feedback),
        conflicts={k: dist(v, 100) for k, v in conflicts_by_type.items()},
        natural=dict(shared_episodes=merged, operator=intervention, unresolved=0),
        cycles=dict(
            injected=len(cases),
            resolved=len(yields),
            manual=0,
            unresolved=0,
            from_first=dist((x['output'] - x['first'] for x in windows), 100),
            from_cycle=dist((x['output'] - x['detected'] for x in windows), 100),
            to_clear=dist(x['clear'] - x['first'] for x in windows),
        ),
        details=windows,
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error('audit assertions require Python without -O')
    result = inspect(args.folder)
    print(result['outcomes'], result['cycles'])
    with args.out.open('x', encoding='utf8') as f:
        json.dump(result, f, indent=2)
