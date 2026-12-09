"""Summarize local monotonic spans for every submitted business ID, including unbound tasks."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


def summarize(path):
    jobs = {}
    waiting = defaultdict(Counter)
    processes = set()
    for line in path.open(encoding='utf-8'):
        row = json.loads(line)
        stage, end = row['stage'], row['mono_ns']
        processes.add(row['process'])
        for key in row.get('jobs', [row.get('job')]):
            if stage == 'request_validated':
                jobs.setdefault(key, dict(job=key, received_ns=row['received_ns'], received_tick=row['model'],
                                          candidates_ms=0., route_ms=0., eta_ms=0., window_solve_ms=0., outside_ticks=0))
            if key not in jobs:
                continue
            job = jobs[key]
            if stage in ('created', 'assigned', 'next_vehicle_reserved', 'enqueued', 'sim_send',
                         'sim_command_received', 'feedback', 'completed'):
                job.setdefault(stage + '_ms', (end - job['received_ns']) / 1e6)
            if stage == 'commit':
                for event in ('assigned', 'next_vehicle_reserved'):
                    if event + '_ms' in job:
                        job.setdefault(event + '_commit_ms', (end - job['received_ns']) / 1e6)
            if stage == 'enqueued':
                job['initial_admission'] = row['admissions'][key]
            if stage == 'outside_window':
                job['outside_ticks'] += 1
            if stage in ('bids', 'reservation_offers') and 'assigned_ms' not in job:
                job['candidates_ms'] += (end - row['start_ns']) / 1e6
                job['route_ms'] += row['route_ns'] / 1e6
                job['eta_ms'] += row.get('eta_ns', 0) / 1e6
                waiting[key].update(row['exclusions'])
            if stage in ('match', 'pre_match') and 'assigned_ms' not in job:
                job['window_solve_ms'] += (end - row['start_ns']) / 1e6
    if len(processes) != 1:
        raise ValueError('separate traces by process before measuring local intervals')
    for key, job in jobs.items():
        job['top_exclusions'] = waiting[key].most_common(4)
        choices = [job[k] for k in ('next_vehicle_reserved_commit_ms', 'assigned_commit_ms') if k in job]
        if choices:
            job['first_committed_vehicle_ms'] = min(choices)
    stats = {}
    for field in ('first_committed_vehicle_ms', 'next_vehicle_reserved_commit_ms', 'assigned_commit_ms'):
        values = sorted(j[field] for j in jobs.values() if field in j)
        stats[field] = dict(count=len(values), missing=len(jobs)-len(values), over_1s=sum(v > 1000 for v in values),
                            **{label: values[math.ceil(p * len(values))-1] if values else None
                               for label, p in [('p50', .5), ('p95', .95), ('p99', .99), ('max', 1)]})
    return dict(count=len(jobs), stats=stats, tasks=list(jobs.values()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(summarize(args.trace), indent=2, ensure_ascii=False), encoding='utf-8')
