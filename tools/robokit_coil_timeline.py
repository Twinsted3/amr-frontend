"""Add independent timestamps to stopped coil-shop trials. Never edit runtime state or change a verdict."""
from collections import Counter, defaultdict
from datetime import datetime

from robokit_coil_audit import duration, stats


def alignment(rows):
    """Keep wall-clock state changes separate from monotonic receipt and control timing."""
    opened = {}
    spans = []
    labels = Counter()
    states = {
        'checking',
        'executing',
        'sending',
        'accepted',
        'awaiting_road',
        'awaiting_receipt',
        'queued',
        'standby',
        'holding',
        'cancelling',
        'paused',
        'cancelled',
        'succeeded',
        'failed',
        'rejected',
    }
    for seq, at, job, name, state, detail in rows:
        if not job:
            continue
        if state == 'unknown':
            labels[detail] += 1
            if job not in opened:
                gap = dict(job=job, vehicle=name, seq=seq, at=at, reason=detail)
                opened[job] = gap
                spans.append(gap)
            continue
        if job not in opened or state not in states:
            continue
        item = opened.pop(job)
        item.update(next_seq=seq, next_at=at, next_state=state)
        dt = (datetime.fromisoformat(at) - datetime.fromisoformat(item['at'])).total_seconds()
        if dt >= 0:
            item['wall_ms'] = round(dt * 1000, 3)
    summary = dict(
        total=len(spans),
        pending=sorted(opened),
        reasons=labels,
        wall_ms=stats(r.get('wall_ms') for r in spans),
        invalid_wall=sum('next_at' in r and 'wall_ms' not in r for r in spans),
        next_state=Counter(r.get('next_state', 'unresolved') for r in spans),
    )
    return dict(summary=summary, intervals=spans)


def parked_before(job, command, terminal):
    """Last independently completed parking segment, not the time of a database write."""
    goals = job.get('goals')
    if job.get('state') != 'succeeded' or not job.get('complete_ns') or not goals:
        return
    last = next(
        (
            b
            for b in reversed(command['batches'])
            if b['vehicle'] == job['vehicle'] and b['grant'] == job['grant'] and b['leg'] == len(goals) - 1
        ),
        None,
    )
    if not last or not last['ack'] or not last['ids']:
        return
    stamp = terminal.get(last['ids'][-1])
    if stamp and stamp <= job['complete_ns']:
        return job['vehicle'], job['map_id'], goals[-1], stamp


def control_timeline(raw, jobs, terminal, begin):
    """Link the exact effective wire output to motion, stops and completion.

    For a bay obstruction we can bound physical coexistence by the two
    vehicles' final incoming segments. A queued application's arrival at
    the server is context only, never a substitute for conflict detection.
    """
    orders = {r['id']: r for r in raw['jobs']}
    arrivals = defaultdict(list)
    sent = defaultdict(list)
    for key, row in orders.items():
        proof = parked_before(jobs[key], row, terminal)
        if proof:
            name, mid, station, ns = proof
            arrivals[name, mid, station].append(ns)
        for b in row['batches']:
            if b.get('issued'):
                sent[b['vehicle']].append(b['issued'])
    for row in raw['conflicts']:
        order = orders[row['job']]
        detected = row['detected_ns']
        row['request_received_ns'] = order.get('received_ns')
        row['original_done_ns'] = order.get('complete_ns')
        owner = row.get('owner')
        if owner and row.get('phase') == 'held_destination':
            pos = row.get('store') or row['target']
            bay = max((t for t in arrivals[owner, row['map_id'], pos] if t <= detected), default=None)
            if bay and not any(bay < t <= detected for t in sent[owner]):
                row['owner_arrived_ns'] = bay
            job = jobs[row['job']]
            gates = list(job.get('gate_receipts', [])) + [job.get('gate_receipt') or {}]
            at_gate = [
                g.get('ids')
                for g in gates
                if g.get('station') == row['gate']
                and g.get('map_id') == row['map_id']
                and g.get('vehicle') == row['candidate']
                and g.get('grant') == row['authority']
                and g.get('ns', detected + 1) <= detected
            ]
            stop = max(
                (
                    terminal[b['ids'][-1]]
                    for b in order['batches']
                    if b['grant'] == row['authority']
                    and b['vehicle'] == row['candidate']
                    and b['ids'] in at_gate
                    and b['ids']
                    and terminal.get(b['ids'][-1], detected + 1) <= detected
                ),
                default=None,
            )
            if stop and row.get('owner_arrived_ns'):
                row['coexist_ns'] = max(stop, bay)
                row['coexist_to_detection_ms'] = duration(detected, row['coexist_ns'])
        if not row.get('effective_job') or not row.get('output_ns'):
            continue
        result = orders[row['effective_job']]
        effective = next(
            (
                b
                for b in result['batches']
                if b['issued'] == row['output_ns']
                and b['ack'] == row.get('confirmed_ns_tcp')
                and row['effective_segment'] in b['ids']
            ),
            None,
        )
        if not effective:
            continue
        ids = effective['ids']
        starts = [begin[k] for k in ids if k in begin]
        row.update(
            control_vehicle=effective['vehicle'],
            control_grant=effective['grant'],
            control_commit_ns=effective.get('commit_ns'),
            control_before_send_ns=effective.get('before_send'),
            control_enter_ns=effective.get('enter'),
            control_reply_ns=effective.get('reply_ns'),
            control_motion_ns=min(starts, default=None),
            control_arrival_ns=terminal.get(ids[-1]),
            original_motion_ns=min(
                (begin[k] for b in order['batches'] for k in b['ids'] if k in begin and begin[k] >= detected),
                default=None,
            ),
        )
    return {
        tag: stats(duration(r.get(field), r['detected_ns']) for r in raw['conflicts'])
        for tag, field in [
            ('commit_ms', 'control_commit_ns'),
            ('publication_ms', 'output_ns'),
            ('enqueue_ms', 'control_enter_ns'),
            ('ack_ms', 'confirmed_ns_tcp'),
            ('first_motion_ms', 'control_motion_ns'),
            ('last_segment_ms', 'control_arrival_ns'),
            ('control_done_ms', 'control_end_ns'),
            ('original_done_ms', 'original_done_ns'),
        ]
    }
