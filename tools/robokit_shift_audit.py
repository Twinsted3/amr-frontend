"""Independent timing and conflict accounting for an isolated, fixed-arrival fleet trial."""
from collections import Counter, defaultdict
from contextlib import closing
import argparse
import json
import re
from pathlib import Path
import sqlite3

from robokit_trial_audit import distribution, require


def read(folder, name):
    return json.loads((folder / name).read_text(encoding='utf8'))


def source(folder):
    return sqlite3.connect((folder / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)


def census(folder):
    """Also useful before draining or on a failed run. Do not drop jobs with missing sends."""
    result = {}
    expected = {s['id'] for group in read(folder, 'schedule.json') for s in group['orders']}
    admissions = folder / 'batches.jsonl'
    posted = set()
    if admissions.is_file():
        with admissions.open(encoding='utf8') as f:
            for text in f:
                posted.update(json.loads(text)['orders'])
    seen = set()
    with closing(source(folder)) as db:
        for (raw,) in db.execute('SELECT body FROM rk_jobs'):
            j = json.loads(raw)
            category = 'yield' if j.get('yield_order') else 'automatic' if j.get('energy') else 'business'
            if category == 'business':
                seen.add(j['id'])
            row = result.setdefault(
                category,
                dict(
                    total=0,
                    states=Counter(),
                    kinds=Counter(),
                    missing_output=0,
                    over_1s=0,
                    unsettled=0,
                    exclusions=0,
                ),
            )
            row['total'] += 1
            row['states'][j['state']] += 1
            row['kinds'][j['kind']] += 1
            row['missing_output'] += not j.get('output_ns')
            row['over_1s'] += bool(j.get('output_ns') and j['output_ns'] - j['received_ns'] > 10**9)
            row['unsettled'] += j['state'] not in ('succeeded', 'failed', 'cancelled', 'rejected')
    return dict(
        groups=result,
        scheduled=len(expected),
        submitted=len(posted),
        scheduled_not_submitted=len(expected - posted),
        posted_not_in_db=sorted(posted - seen),
        extra_orders=sorted(seen - posted),
    )


def zone_id(path):
    # These fixtures have four lanes per group. Only an identifiable conflict at the
    # shared corridor/crossing contributes to the narrow traffic denominator.
    for a, b in path:
        if re.fullmatch(r'[MN]\d+', a) and re.fullmatch(r'[NM]\d+', b):
            return int(a[1:])
        if re.fullmatch(r'[HJ]\d+', a) and re.fullmatch(r'[JH]\d+', b):
            return (int(a[1:]) - 1) // 4
    return None


def distinct(intervals):
    count = 0
    for spans in intervals.values():
        last = -1
        for begin, end in sorted(spans):
            if begin > last:
                count += 1
            last = max(last, end)
    return count


def rollup(metrics):
    return {
        key: distribution(
            values,
            100
            if key == 'detection_to_output'
            else 1000
            if key in ('order_to_output', 'order_to_receiver')
            else None,
        )
        for key, values in metrics.items()
    }


def audit_shift(folder, jobs, received, batches, automatic):
    expected = {s['id']: s for group in read(folder, 'schedule.json') for s in group['orders']}
    require(set(expected) == jobs.keys() - automatic, 'fixed stream changed')
    start = read(folder, 'window.json')['begin_ns']
    require(
        len(expected) == sum(len(g['orders']) for g in read(folder, 'schedule.json')),
        'duplicate scheduled order',
    )
    due = {
        s['id']: start + int(1e9 * group['due_s'])
        for group in read(folder, 'schedule.json')
        for s in group['orders']
    }
    for b in batches:
        require(
            all(b['due_ns'] == due[k] and b['ns'] <= jobs[k]['received_ns'] for k in b['orders']),
            'release time',
        )
    metrics = defaultdict(lambda: defaultdict(list))
    traffic = defaultdict(lambda: defaultdict(list))
    intervals = defaultdict(list)
    counts = Counter()
    cases = Counter()
    by_car = Counter()
    power = {}
    controls = Counter()
    reasons = Counter()
    with closing(source(folder)) as db:
        for uid, job, first, body in db.execute('SELECT id,job,first_seen,body FROM rk_conflicts'):
            rec = json.loads(body)
            require(
                jobs[job].get('conflict') == rec and rec['id'] == uid and first == rec['detected_ns'],
                'lost conflict record',
            )
            counts['registered'] += 1
        for uid, phase, body in db.execute('SELECT id,phase,body FROM rk_wait_cases'):
            row = json.loads(body)
            require(row['id'] == uid and row['phase'] == phase, 'invalid cycle record')
            cases[phase] += 1
        interventions = db.execute(
            "SELECT count(*) FROM rk_events WHERE event IN ('cancelled','retired','released','stop_after','failed','rejected') AND job<>''"
        ).fetchone()[0]
    for key, j in jobs.items():
        if key in expected:
            require(j['spec'] == expected[key], key + ' submitted order changed')
        car = j['vehicle']
        by_car[car] += 1
        if j.get('end_soc') is not None:
            prior = power.get(car, (-1, 0))
            if prior[0] < j['complete_ns']:
                power[car] = (j['complete_ns'], j['end_soc'])
        if j.get('energy'):
            reasons[j['energy']['reason']] += 1
        times = metrics['automatic' if key in automatic else 'business']
        begin = j['received_ns']
        pub = j['output_ns']
        receive = received[j['command']]['accepted_ns']
        sent = j['wire_sends']
        require(len(sent) == len(j['legs']) and pub == sent[0]['output_ns'], key + ' partial sends')
        for i, leg in enumerate(sent):
            actual = received[leg['task_id']]
            require(
                leg['leg'] == i and leg['grant'] == j['grant'] and leg['vehicle'] == car == actual['vehicle'],
                key + ' wrong command',
            )
            require(
                leg['commit_ns'] <= leg['output_ns'] <= leg['feedback_ns'] <= j['complete_ns']
                and actual['accepted_ns'] <= leg['feedback_ns']
                and leg['feedback_states']
                and len(leg['feedback_states']) == len(actual['ids']),
                key + ' missing end-to-end feedback',
            )
            if leg['reply_ns'] is None:
                controls['no_direct_reply'] += 1
            else:
                require(leg['output_ns'] <= leg['reply_ns'] <= leg['feedback_ns'], key + ' reply order')
                controls['direct_replies'] += 1
            controls['feedback'] += 1
        times['order_to_plan'].append(j['planned_ns'] - begin)
        times['order_to_commit'].append(j['commit_ns'] - begin)
        times['order_to_output'].append(pub - begin)
        times['order_to_receiver'].append(receive - begin)
        times['receiver_minus_output'].append(receive - pub)
        times['plan_to_commit'].append(j['commit_ns'] - j['planned_ns'])
        times['commit_to_sender'].append(j['sender_ns'] - j['commit_ns'])
        times['sender_to_checked'].append(j['checked_ns'] - j['sender_ns'])
        times['checked_to_output'].append(pub - j['checked_ns'])
        times['order_to_finish'].append(j['complete_ns'] - begin)
        if key in due:
            times['scheduled_to_entry'].append(begin - due[key])
            times['scheduled_to_output'].append(pub - due[key])
        event = j.get('conflict')
        if not event:
            continue
        counts['resolved_records'] += 1
        reason = event['action']
        detected = event['detected_ns']
        confirm = event['confirmed_ns']
        require(
            begin <= detected <= confirm <= event['decided_ns'] <= j['commit_ns'], 'invalid conflict times'
        )
        require(
            event['job'] == key and event['blockers'] and event['map_id'] == j['map_id'], 'unbound conflict'
        )
        if reason == 'reselect':
            require(car != event['candidate'], 'unchanged allocation')
        if reason == 'detour' and car != event['candidate']:
            reason = 'reselect_detour'
        if reason == 'detour':
            require(
                event['via'][0][0] == j['legs'][0][0][0]
                and event['via'][-1][-1] == j['legs'][0][-1][-1]
                and j['legs'][0] != event['via'],
                'false detour',
            )
        counts[reason] += 1
        m = traffic[reason]
        m['entry_to_detection'].append(detected - begin)
        m['detection_to_confirmation'].append(confirm - detected)
        m['detection_to_decision'].append(event['decided_ns'] - detected)
        m['decision_to_commit'].append(j['commit_ns'] - event['decided_ns'])
        m['commit_to_output'].append(pub - j['commit_ns'])
        m['detection_to_output'].append(pub - detected)
        m['entry_to_output'].append(pub - begin)
        m['receiver_minus_output'].append(receive - pub)
        if sent[0]['reply_ns'] is not None:
            m['output_to_reply'].append(sent[0]['reply_ns'] - pub)
        m['output_to_feedback'].append(sent[0]['feedback_ns'] - pub)
        m['detection_to_clear'].append(j['complete_ns'] - detected)
        zone = zone_id(event['via'])
        if reason in ('approach', 'wait_clear', 'detour') and zone is not None:
            intervals[event['map_id'], zone].append((detected, j['complete_ns']))
        if reason == 'approach':
            require(j.get('gate') and len(sent) == 2, 'missing stop line passage')
            m['detection_to_crossing_output'].append(sent[1]['output_ns'] - detected)
            m['crossing_output_to_feedback'].append(sent[1]['feedback_ns'] - sent[1]['output_ns'])
    require(counts['registered'] == counts['resolved_records'], 'conflict ledger count')
    expect_cars = {row['id'] for row in read(folder, 'config.json')['vehicles']}
    require(set(by_car) == expect_cars and set(power) == expect_cars, 'idle vehicle or missing end SOC')
    charge_levels = [soc for _, soc in power.values()]
    scenarios = distinct(intervals)
    unknown = sum(v for k, v in cases.items() if k != 'resolved')
    return dict(
        event_counts=counts,
        transmissions=controls,
        source='fixed arrivals, natural conflicts, one run',
        timing_notes='Times in ms. Entry is the earliest order-side bound, not an observed physical hazard. Output is socket sendall return. Feedback is the first matched push and active 1110 read. Clearance includes the complete trip.',
        release_delay_ms=distribution([b['delay_ns'] for b in batches]),
        power_reasons=reasons,
        end_soc=dict(
            measured=len(charge_levels),
            minimum=min(charge_levels),
            maximum=max(charge_levels),
            mean=sum(charge_levels) / len(charge_levels),
        )
        if charge_levels
        else None,
        tasks_by_car=by_car,
        orders={k: rollup(v) for k, v in metrics.items()},
        activity={k: rollup(v) for k, v in traffic.items()},
        natural=dict(
            shared_episodes=scenarios,
            cycle_cases=cases,
            unclassified_or_pending=unknown,
            interventions=interventions,
            manual_fraction=0.0 if scenarios and not interventions and not unknown else None,
            rule='Merge overlapping detection-to-clear intervals per shared throat or crossing. Exclude speculative reassignments. No injected cycles.',
        ),
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    print(json.dumps(census(args.folder), ensure_ascii=False, indent=2))
