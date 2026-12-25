"""Report monotonic spans for accepted simulation jobs, including unbound tasks.

A reservation, a binding and an actual simulation send are separate milestones.
This tool does not measure RoboKit TCP output.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


EVENTS = (
    'created',
    'assigned',
    'next_vehicle_reserved',
    'enqueued',
    'sim_send',
    'sim_command_received',
    'feedback',
    'completed',
)


def events(path):
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            yield json.loads(line)


def valid_jobs(path):
    # Both submitters write request_validated *after* the admission transaction.
    # Index accepted IDs first, using the original arrival even on a retry.
    processes = set()
    jobs = {}
    for row in events(path):
        processes.add(row['process'])
        if row.get('speculative') or row['stage'] != 'request_validated':
            continue
        received = row['received_ns']
        if type(received) is not int or not 0 <= received <= row['mono_ns']:
            raise ValueError('invalid request clock')
        for key in row['jobs']:
            if key not in jobs or received < jobs[key]['received_ns']:
                jobs[key] = dict(
                    job=key,
                    received_ns=received,
                    received_tick=row.get('model'),
                    candidates_ms=0.0,
                    route_ms=0.0,
                    eta_ms=0.0,
                    window_solve_ms=0.0,
                    outside_ticks=0,
                )
    if len(processes) != 1:
        raise ValueError('separate traces by process before measuring local intervals')
    return jobs


def submitted(path, jobs, stages):
    for row in events(path):
        stage = row['stage']
        if row.get('speculative') or stage not in stages:
            continue
        end = row['mono_ns']
        for key in row.get('jobs', [row.get('job')]):
            if key in jobs and end >= jobs[key]['received_ns']:
                yield jobs[key], stage, end, row


def summarize(path):
    # The writer timestamps records before acquiring the log lock. Use monotonic
    # order even when rows arrive late. The passes keep no per-poll history.
    before = path.stat()
    jobs = valid_jobs(path)
    marked = defaultdict(dict)
    waiting = defaultdict(Counter)
    for job, stage, end, row in submitted(path, jobs, EVENTS):
        key = job['job']
        if stage in marked[key] and marked[key][stage] <= end:
            continue
        marked[key][stage] = end
        job[stage + '_ms'] = (end - job['received_ns']) / 1e6
        if stage in ('next_vehicle_reserved', 'assigned', 'sim_command_received'):
            job[stage + '_robot'] = row.get('robot')
        if stage == 'enqueued':
            job['initial_admission'] = row['admissions'][key]

    costs = ('commit', 'bids', 'reservation_offers', 'match', 'pre_match', 'outside_window')
    for job, stage, end, row in submitted(path, jobs, costs):
        key = job['job']
        if stage == 'commit':
            for event in ('assigned', 'next_vehicle_reserved'):
                # A transaction already in progress before a decision cannot prove it.
                if event in marked[key] and marked[key][event] <= row.get('start_ns', end):
                    label = event + '_commit_ms'
                    elapsed = (end - job['received_ns']) / 1e6
                    job[label] = min(elapsed, job.get(label, elapsed))
        elif stage == 'outside_window':
            job['outside_ticks'] += 1
        elif end <= marked[key].get('assigned', math.inf):
            duration = (end - row['start_ns']) / 1e6
            if stage in ('bids', 'reservation_offers'):
                job['candidates_ms'] += duration
                job['route_ms'] += row['route_ns'] / 1e6
                job['eta_ms'] += row.get('eta_ns', 0) / 1e6
                waiting[key].update(row['exclusions'])
            else:
                job['window_solve_ms'] += duration
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError('trace changed during review, retry on a stopped copy')
    for key, job in jobs.items():
        job['top_exclusions'] = waiting[key].most_common(4)
        choices = [job[k] for k in ('next_vehicle_reserved_commit_ms', 'assigned_commit_ms') if k in job]
        if choices:
            job['first_committed_vehicle_ms'] = min(choices)
    stats = {}
    for field in (
        'first_committed_vehicle_ms',
        'next_vehicle_reserved_commit_ms',
        'assigned_commit_ms',
        'sim_send_ms',
        'sim_command_received_ms',
        'feedback_ms',
        'completed_ms',
    ):
        values = sorted(j[field] for j in jobs.values() if field in j)
        stats[field] = dict(
            count=len(values),
            missing=len(jobs) - len(values),
            over_1s=sum(v > 1000 for v in values),
            **{
                label: values[math.ceil(p * len(values)) - 1] if values else None
                for label, p in [('p50', 0.5), ('p95', 0.95), ('p99', 0.99), ('max', 1)]
            }
        )
    return dict(count=len(jobs), stats=stats, tasks=list(jobs.values()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(summarize(args.trace), indent=2, ensure_ascii=False), encoding='utf-8')
