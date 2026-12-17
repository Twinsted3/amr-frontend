"""Reconcile one completed robokit_trial.py run from its raw HTTP, SQLite and controller records."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3


def require(condition, label):
    if not condition:
        raise ValueError(label)


def distribution(values, limit=None):
    ns = sorted(values)
    if not ns:
        return {'n': 0}
    result = dict(n=len(ns), min=round(ns[0] / 1e6, 3), max=round(ns[-1] / 1e6, 3))
    for pct in (50, 95, 99):
        result['p' + str(pct)] = round(ns[math.ceil(len(ns) * pct / 100) - 1] / 1e6, 3)
    if limit is not None:
        result['over'] = sum(v > limit * 1_000_000 for v in ns)
    return result


def audit(folder):
    def read(filename):
        return json.loads((folder / filename).read_text(encoding='utf8'))

    options = read('options.json')
    batches = read('arrivals.json')
    requested = [job for batch in batches for job in batch['orders']]
    if options.get('seconds'):
        window = read('window.json')
        require(
            window['closed_ns'] - window['begin_ns'] >= options['seconds'] * 1e9
            and window['drained_ns'] >= window['closed_ns'],
            'incomplete elapsed time',
        )
        rounds = window['rounds_by_vehicle']
        require(
            set(rounds) == {str(i) for i in range(1, options['count'] + 1)} and min(rounds.values()) >= 1,
            'fleet incomplete',
        )
        expected = {f'o{r}-{i}' for i, count in rounds.items() for r in range(count)}
        require(
            [json.loads(s) for s in (folder / 'batches.jsonl').read_text(encoding='utf8').splitlines()]
            == batches,
            'request evidence inconsistent',
        )
    else:
        expected = {f'o{r}-{i}' for r in range(options['rounds']) for i in range(1, options['count'] + 1)}
    require(expected and len(requested) == len(expected) and set(requested) == expected, 'HTTP order list')
    # Do not trust result.json or timings.json to certify themselves.
    with closing(sqlite3.connect((folder / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        jobs = {key: json.loads(body) for key, body in db.execute('SELECT id,body FROM rk_jobs')}
        automatic = {
            k
            for k, j in jobs.items()
            if options.get('seconds')
            and k.startswith('energy-')
            and j['kind'] == 'charge'
            and j.get('energy')
        }
        require(set(jobs) == expected | automatic, 'database order list')
        if options.get('start_low'):
            require(len(automatic) >= options['count'] // 4, 'missing initial energy jobs')
        intents = {}
        ids = set()
        for job, grant, leg, vehicle, mid, body in db.execute(
            'SELECT job,grant_id,leg,vehicle,map_id,segments FROM rk_intents'
        ):
            row = jobs[job]
            segments = json.loads(body)
            keys = [s['task_id'] for s in segments]
            require(keys and len(keys) == len(set(keys)) and ids.isdisjoint(keys), 'duplicate intent')
            require((vehicle, grant, mid) == (row['vehicle'], row['grant'], row['map_id']), 'wrong grant')
            require(
                [(s['source_id'], s['id']) for s in segments] == [tuple(e) for e in row['legs'][leg]],
                'intent route mismatch',
            )
            ids.update(keys)
            intents[job, leg] = (vehicle, keys)
    received = {}
    for path in folder.glob('accepted-*.jsonl'):
        for line in path.read_text(encoding='utf8').splitlines():
            event = json.loads(line)
            key = event['ids'][0]
            require(key not in received, 'duplicate controller record')
            received[key] = event
    require(
        len(received) == len(intents) == sum(len(j['legs']) for j in jobs.values()), 'missing or extra leg'
    )
    metrics = defaultdict(list)
    conflicts = defaultdict(list)
    incidents = set()
    crossings = defaultdict(list)
    gate_wait = []
    energy = defaultdict(list)
    business = defaultdict(list)
    for key, j in jobs.items():
        require(j['id'] == key and j['state'] == 'succeeded', key + ' incomplete')
        start = j['received_ns']
        finished = j['complete_ns']
        require(
            start <= j['planned_ns'] <= j['commit_ns'] <= j['output_ns'] <= finished, key + ' event order'
        )
        last = j['commit_ns']
        for leg in range(len(j['legs'])):
            name, keys = intents[key, leg]
            event = received[keys[0]]
            require(
                event['vehicle'] == name and event['ids'] == keys, key + ' wrong recipient or segment order'
            )
            require(last <= event['accepted_ns'] <= finished, key + ' controller event order')
            last = event['accepted_ns']
            if options.get('traffic') and any(
                (a.startswith('H') and b.startswith('J'))
                or (a.startswith('J') and b.startswith('H'))
                or (a.startswith('M') and b.startswith('N'))
                or (a.startswith('N') and b.startswith('M'))
                for a, b in j['legs'][leg]
            ):
                crossings[(int(name[1:]) - 1) // 4].append((last, finished, key))
        if j.get('gate'):
            require(
                len(j['legs']) == 2
                and j['goals'] == [j['gate'], j['spec']['target']]
                and j['legs'][0][-1][1] == j['legs'][1][0][0] == j['gate']
                and j['output_ns'] <= j['stopped_ns'] <= j['crossing_ns'] <= last,
                key + ' unverified stop line',
            )
            gate_wait.append(j['crossing_ns'] - j['stopped_ns'])
        if options.get('traffic'):
            require(j['goals'][-1] == j['spec'].get('exit', j['spec']['target']), key + ' wrong destination')
        require(intents[key, 0][1][0] == j['command'], key + ' wrong first command')
        peer = received[j['command']]['accepted_ns']
        for k in ('planned_ns', 'commit_ns', 'output_ns', 'complete_ns'):
            metrics[k[:-3]].append(j[k] - start)
        metrics['accepted'].append(peer - start)
        # sendall() may return to Python after the peer process has already enqueued.
        metrics['peer_minus_output'].append(peer - j['output_ns'])
        group = energy if key in automatic else business
        group['output'].append(j['output_ns'] - start)
        group['completion'].append(finished - start)
        incident = j.get('conflict')
        if incident:
            require(
                incident['id'] not in incidents
                and start <= incident['detected_ns'] <= incident['decided_ns'] <= j['commit_ns'],
                key + ' conflict sequence',
            )
            incidents.add(incident['id'])
            if incident['action'] == 'detour':
                require(j['legs'][0] != incident['via'], key + ' unchanged detour')
            conflicts[incident['action']].append(j['output_ns'] - incident['detected_ns'])
    for rows in crossings.values():
        rows.sort()
        for first, second in zip(rows, rows[1:]):
            require(first[1] <= second[0], f'overlap {first[2]} and {second[2]}')
    return dict(
        verified_crossings=sum(len(r) for r in crossings.values()),
        gate_wait_ms=distribution(gate_wait),
        automatic=len(automatic),
        business_ms={k: distribution(v, 1000 if k == 'output' else None) for k, v in business.items()},
        automatic_ms={k: distribution(v, 1000 if k == 'output' else None) for k, v in energy.items()},
        orders=len(jobs),
        batches=len(batches),
        overlapping_batches=sum(b['prior_open'] > 0 for b in batches),
        legs=len(received),
        segments=len(ids),
        kinds=dict(Counter(j['kind'] for j in jobs.values())),
        ms={k: distribution(v, 1000 if k in ('output', 'accepted') else None) for k, v in metrics.items()},
        negative_peer_deltas=sum(t < 0 for t in metrics['peer_minus_output']),
        # Only detour is an actual avoidance order. Reselection/wait are delays, not successful controls.
        conflict_to_output_ms={k: distribution(v, 100) for k, v in conflicts.items()},
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.folder), indent=2))
