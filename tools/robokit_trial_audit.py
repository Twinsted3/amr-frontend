"""Reconcile one completed robokit_trial.py run from its raw HTTP, SQLite and controller records."""
import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping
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


def elapsed_report(folder, window, options, jobs, batches):
    samples = [
        json.loads(line) for line in (folder / 'samples.jsonl').read_text(encoding='utf8').splitlines()
    ]
    begin = window['begin_ns']
    end = window['closed_ns']
    require(
        samples and all(a['elapsed'] < b['elapsed'] for a, b in zip(samples, samples[1:])), 'sample ordering'
    )
    require(all(a['ns'] < b['ns'] for a, b in zip(batches, batches[1:])), 'batch ordering')
    require(begin <= batches[0]['ns'] <= batches[-1]['ns'] <= end, 'batch window')
    require(max(j['complete_ns'] for j in jobs.values()) <= window['drained_ns'], 'premature drain')
    arrivals = [begin] + [b['ns'] for b in batches] + [end]
    sample_times = [0] + [s['elapsed'] for s in samples] + [(window['drained_ns'] - begin) / 1e9]
    # Overlap with an energy order is an observation, not a causal exclusion.
    energy = defaultdict(list)
    for j in jobs.values():
        if j.get('energy'):
            energy[j['vehicle']].append((j['received_ns'], j['complete_ns']))
    overlap = 0
    windows = defaultdict(list)
    for j in jobs.values():
        if j.get('energy'):
            continue
        latency = j['output_ns'] - j['received_ns']
        if latency > 1e9 and any(
            a < j['output_ns'] and b > j['received_ns'] for a, b in energy[j['vehicle']]
        ):
            overlap += 1
        windows[(j['received_ns'] - begin) // 600_000_000_000].append(latency)
    report = dict(
        admission_s=(end - begin) / 1e9,
        drain_s=(window['drained_ns'] - end) / 1e9,
        samples=len(samples),
        min_online=min(s['online'] for s in samples),
        samples_with_offline=sum(s['online'] != options['count'] for s in samples),
        samples_with_cycle=sum(bool(s['cycles']) for s in samples),
        holds=Counter(s['hold'] for s in samples if s['hold']),
        max_sample_gap_s=round(max(b - a for a, b in zip(sample_times, sample_times[1:])), 3),
        max_batch_gap_s=round(max(b - a for a, b in zip(arrivals, arrivals[1:])) / 1e9, 3),
        peak_open=max(s['open'] for s in samples),
        longest_open_s=max(s['oldest'] for s in samples),
        late_business_with_same_vehicle_energy_overlap=overlap,
        energy_reasons=Counter(j['energy']['reason'] for j in jobs.values() if j.get('energy')),
        business_output_per_10min_ms={str(k): distribution(v, 1000) for k, v in sorted(windows.items())},
    )
    interruptions = folder / 'read_errors.jsonl'
    if interruptions.exists():
        report['read_interruptions'] = [
            json.loads(line) for line in interruptions.read_text(encoding='utf8').splitlines()
        ]
    if all('rss_bytes' in s for s in samples):
        report.update(
            rss_peak_mib=round(max(s['rss_bytes'] for s in samples) / 2**20, 2),
            rss_last_mib=round(samples[-1]['rss_bytes'] / 2**20, 2),
            threads_peak=max(s['threads'] for s in samples),
            fd_peak=max(s['fd'] for s in samples),
            server_mean_cpu_cores=round(
                (samples[-1]['cpu_s'] - samples[0]['cpu_s'])
                / (samples[-1]['elapsed'] - samples[0]['elapsed']),
                3,
            )
            if len(samples) > 1
            else None,
        )
    return report


class Ledger(Mapping):
    """Read one full job at a time. Keep the original job IDs and ordering."""

    def __init__(self, db):
        self.db = db

    def __len__(self):
        return self.db.execute('SELECT count(*) FROM rk_jobs').fetchone()[0]

    def __iter__(self):
        return (k for k, in self.db.execute('SELECT id FROM rk_jobs ORDER BY seq'))

    def __getitem__(self, key):
        row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return json.loads(row[0])

    def items(self):
        for key, raw in self.db.execute('SELECT id,body FROM rk_jobs ORDER BY seq'):
            yield key, json.loads(raw)

    def values(self):
        for _, row in self.items():
            yield row


def audit(folder, *, expand=False):
    options = json.loads((folder / 'options.json').read_text(encoding='utf8'))
    if options.get('archive_traces'):
        from robokit_archive_review import validate

        validate(folder, expand)
    else:
        require(not expand, 'expansion requires a compressed recording')
    # Do not trust result.json or timings.json to certify themselves.
    with closing(sqlite3.connect((folder / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return _audit(folder, db, options)


def _crossing_commit(job, leg, keys, accepted):
    """Match the server's grant to the independent receiver. sendall can return after acceptance."""
    key = job['id']
    sends = job.get('wire_sends') or []
    require(len(sends) == len(job['legs']), key + ' missing crossing send')
    send = sends[leg]
    require(
        (send['grant'], send['leg'], send['vehicle'], send['task_id'])
        == (job['grant'], leg, job['vehicle'], keys[0])
        and job['commit_ns'] <= send['commit_ns'] <= accepted <= job['complete_ns']
        and send['commit_ns'] <= send['output_ns'] <= job['complete_ns'],
        key + ' invalid crossing send',
    )
    if leg == 0:
        require(
            (send['commit_ns'], send['output_ns']) == (job['commit_ns'], job['output_ns']),
            key + ' inconsistent first send',
        )
    if job.get('gate') and leg == 1:
        require(
            job['stopped_ns'] <= job['crossing_ns'] <= send['commit_ns'],
            key + ' unconfirmed approach',
        )
    return send['commit_ns']


def _prove_stops(folder, stops):
    """Only terminal controller records for the requested segments can prove an exit."""
    pending = set(stops)
    for path in sorted(folder.glob('motion-*.jsonl')):
        with path.open(encoding='utf8') as source:
            for line in source:
                event = json.loads(line)
                segment = event.get('task_id')
                if segment not in stops or event.get('event') != 'completed':
                    continue
                key, vehicle, start, end, accepted, cleared = stops[segment]
                require(
                    segment in pending
                    and event.get('vehicle') == vehicle
                    and event.get('source') == start
                    and event.get('target') == end == event.get('station')
                    and type(event.get('status')) is int and event['status'] == 4
                    and type(event.get('queue')) is int and event['queue'] == 0
                    and all(type(event.get(k)) in (int, float) and event[k] == 0 for k in ('vx', 'kg'))
                    and event.get('contact') is False
                    and 'cargo' in event and event['cargo'] is None
                    and type(event.get('ns')) is int
                    and accepted <= event['ns'] <= cleared,
                    key + ' invalid clearance stop',
                )
                pending.remove(segment)
    require(not pending, 'missing controller evidence for clearance')


def verify_windows(folder, options, jobs, intents, received):
    """Verify each partial detour against the actual route, DB intents and independent vehicle stops."""
    stops = {}
    windows = []
    permitted = None
    for key, job in jobs.items():
        if 'windows' not in job:
            continue
        if permitted is None:
            require(options.get('motion_audit') is True, 'short authorizations need raw controller motion')
            cfg = json.loads((folder / 'config.json').read_text(encoding='utf8'))
            permitted = set(cfg.get('holding_stations', ())) & set(cfg.get('clearance_stations', ()))
        plan = job['windows']
        proofs = job.get('cleared_windows', [])
        require(
            job['kind'] in ('move', 'return') and job['legs'] == plan and len(plan) >= 2
            and len(proofs) + 1 == len(plan) == len(job['goals'])
            and job['gate'] == job['goals'][-2] and job['goals'][-1] == job['spec']['target']
            and len(job['completed_legs']) == len(proofs)
            and job.get('conflict', {}).get('action') == 'detour'
            and [edge for section in plan for edge in section] != job['conflict']['via'],
            key + ' invalid detour',
        )
        previous = job['start']
        for leg, section in enumerate(plan):
            require(section, key + ' empty section')
            for source, target in section:
                require(source == previous, key + ' discontinuous section')
                previous = target
            require(previous == job['goals'][leg], key + ' gate differs from destination')
            vehicle, keys = intents[key, leg]
            accepted = received[keys[0]]['accepted_ns']
            _crossing_commit(job, leg, keys, accepted)
            if leg == len(proofs):
                continue
            proof = proofs[leg]
            following = intents[key, leg + 1][1]
            next_accepted = received[following[0]]['accepted_ns']
            next_commit = _crossing_commit(job, leg + 1, following, next_accepted)
            stop = proof['stopped_ns']
            decision = proof.get('next_decision_ns', proof.get('accepted_next_ns'))
            require(
                proof['map_id'] == job['map_id'] and proof['vehicle'] == vehicle
                and proof['grant'] == job['grant'] and proof['leg'] == leg
                and proof['station'] == previous and previous in permitted
                and proof['segments'] == keys == [s['task_id'] for s in job['completed_legs'][leg]]
                and bool(proof.get('observed')) and keys[-1] not in stops
                and accepted <= stop <= decision <= next_commit <= next_accepted
                and (leg != 0 or decision == job['crossing_ns']),
                key + ' exit unconfirmed or next segment granted too early',
            )
            stops[keys[-1]] = (key, vehicle, section[-1][0], previous, accepted, stop)
            windows.append(next_accepted - stop)
    if stops:
        _prove_stops(folder, stops)
    return dict(confirmed_stops=len(stops), stop_to_next_accept_ms=distribution(windows))


def verify_crossings(folder, options, crossings, jobs, intents, received):
    # A whole-order interval is conservative except when the route has an explicit
    # downstream stop. Never shorten the interval at a merge node (M/N) itself.
    split = options.get('traffic') in ('throat', 'cross', 'junction', 'network', 'linked') and (
        options.get('clearance')
        or any(jobs[key].get('clearance') for rows in crossings.values() for _, _, key, _ in rows)
    )
    stops = {}
    if split:
        require(options.get('motion_audit') is True, 'split crossings require independent motion records')
        cfg = json.loads((folder / 'config.json').read_text(encoding='utf8'))
        allowed = set(cfg.get('holding_stations', [])) & set(cfg.get('clearance_stations', []))
        require(allowed, 'missing configured clearance stations')
    for rows in crossings.values():
        spans = []
        for accepted, end, key, leg in rows:
            start = accepted
            if split:
                job = jobs[key]
                vehicle, keys = intents[key, leg]
                start = _crossing_commit(job, leg, keys, accepted)
                point = job.get('clearance')
                if leg == 0 and point:
                    source, target = job['legs'][0][-1]
                    require(
                        job['kind'] == 'move' and len(job['legs']) == 2
                        and point == target == job['legs'][1][0][0]
                        and point in allowed and point.startswith(('H', 'J'))
                        and vehicle == job['vehicle'] and keys[-1] not in stops,
                        key + ' invalid clearance station',
                    )
                    _, following = intents[key, 1]
                    following_commit = _crossing_commit(
                        job, 1, following, received[following[0]]['accepted_ns']
                    )
                    end = job['cleared_ns']
                    require(accepted <= end <= following_commit, key + ' invalid release time')
                    stops[keys[-1]] = (key, vehicle, source, target, accepted, end)
            spans.append((start, end, key))
        spans.sort()
        for first, second in zip(spans, spans[1:]):
            require(first[1] <= second[0], f'overlap {first[2]} and {second[2]}')
    if stops:
        _prove_stops(folder, stops)


def _audit(folder, db, options):
    def read(filename):
        return json.loads((folder / filename).read_text(encoding='utf8'))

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
    jobs = Ledger(db) if options.get('archive_traces') else {
        key: json.loads(body) for key, body in db.execute('SELECT id,body FROM rk_jobs')
    }
    automatic = {
        k
        for k, j in jobs.items()
        if (options.get('seconds') or options.get('forecast') or options.get('start_low'))
        and k.startswith('energy-')
        and j['kind'] == 'charge'
        and j.get('energy')
    }
    require(set(jobs) == expected | automatic, 'database order list')
    if options.get('start_low') and options.get('traffic') != 'linked':
        require(len(automatic) >= options['count'] // 4, 'missing initial energy jobs')
    if options.get('start_low') or options.get('forecast'):
        # One scan also works for a disk-backed ledger.
        by_car = {}
        for row in jobs.values():
            vehicle = row.get('vehicle')
            if vehicle not in by_car or row.get('commit_ns', math.inf) < by_car[vehicle].get('commit_ns', math.inf):
                by_car[vehicle] = row
        for i in range(3, options['count'] + 1, 4):
            first = by_car.get(f'V{i}')
            require(
                first
                and first['kind'] == 'charge'
                and first.get('charged_soc', 0) >= 0.9
                and first.get('initial_soc', 1) < first['charged_soc'],
                f'V{i} first charge or energy rise missing',
            )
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
        with path.open(encoding='utf8') as stream:
            for line in stream:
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
    gate_accept = []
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
            if (options.get('traffic') or options.get('handoff')) and any(
                (a.startswith('H') and b.startswith('J'))
                or (a.startswith('J') and b.startswith('H'))
                or (a.startswith('M') and b.startswith('N'))
                or (a.startswith('N') and b.startswith('M'))
                for a, b in j['legs'][leg]
            ):
                crossings[(int(name[1:]) - 1) // 4].append((last, finished, key, leg))
        if j.get('clearance'):
            require(
                j['goals'][0] == j['clearance']
                and len(j['legs']) == 2
                and j['legs'][0][-1][1] == j['legs'][1][0][0] == j['clearance']
                and j['output_ns'] <= j['cleared_ns'] <= last,
                key + ' invalid clearance order',
            )
        if j.get('gate') and 'windows' not in j:
            require(
                len(j['legs']) == 2
                and j['goals'] == [j['gate'], j['spec']['target']]
                and j['legs'][0][-1][1] == j['legs'][1][0][0] == j['gate']
                and j['output_ns'] <= j['stopped_ns'] <= j['crossing_ns'] <= last,
                key + ' unverified stop line',
            )
            gate_wait.append(j['crossing_ns'] - j['stopped_ns'])
            gate_accept.append(last - j['stopped_ns'])
        if options.get('traffic') or options.get('handoff'):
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
    verify_crossings(folder, options, crossings, jobs, intents, received)
    windows = verify_windows(folder, options, jobs, intents, received)
    segment_count = len(ids)
    del ids, intents, expected, requested
    geometry = None
    if options.get('compact_tracks'):
        from robokit_track_audit import review

        geometry = review(folder)
        require(not geometry['violations'], 'overlap found on compact tracks')
    elif options.get('motion_audit'):
        from robokit_geometry import review

        geometry = review(folder)
        require(not geometry['violations'], 'overlap found by independent trajectory check')
    extra = {}
    if options.get('timing_revision') == 2 or options.get('compact_tracks'):
        from robokit_shift_audit import audit_shift

        require(
            all(
                j.get('wire_sends')
                and all(
                    w.get('feedback_ns') and w.get('commit_ns') and 'reply_ns' in w for w in j['wire_sends']
                )
                for j in jobs.values()
            ),
            'missing grant, wire output or vehicle feedback',
        )
        extra['shift'] = audit_shift(folder, jobs, received, batches, automatic)
    return dict(
        **extra,
        **({'windows': windows} if windows['confirmed_stops'] else {}),
        elapsed=elapsed_report(folder, window, options, jobs, batches) if options.get('seconds') else None,
        verified_crossings=sum(len(r) for r in crossings.values()),
        geometry=geometry,
        gate_wait_ms=distribution(gate_wait),
        gate_to_accept_ms=distribution(gate_accept),
        automatic=len(automatic),
        business_ms={k: distribution(v, 1000 if k == 'output' else None) for k, v in business.items()},
        automatic_ms={k: distribution(v, 1000 if k == 'output' else None) for k, v in energy.items()},
        orders=len(jobs),
        batches=len(batches),
        overlapping_batches=sum(b['prior_open'] > 0 for b in batches),
        legs=len(received),
        segments=segment_count,
        kinds=dict(Counter(j['kind'] for j in jobs.values())),
        ms={k: distribution(v, 1000 if k in ('output', 'accepted') else None) for k, v in metrics.items()},
        negative_peer_deltas=sum(t < 0 for t in metrics['peer_minus_output']),
        # Approach is a real upstream movement, not permission to enter the shared section.
        conflict_to_output_ms={k: distribution(v, 100) for k, v in conflicts.items()},
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.folder), indent=2))
