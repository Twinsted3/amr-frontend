"""Join per-process G2 spans on revisions and command IDs for one localhost ROS run."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path


def distribution(values):
    ordered = sorted(values)
    def percentile(fraction):
        return round(ordered[math.ceil(len(ordered)*fraction)-1], 4) if ordered else None
    return dict(n=len(ordered), p50_ms=percentile(.50), p95_ms=percentile(.95),
                p99_ms=percentile(.99), max_ms=percentile(1.), over_100_ms=sum(v>100 for v in values))


def summarize(paths):
    events = []
    for path in paths:
        with path.open(encoding='utf-8') as src:
            for line in src:
                if line.strip():
                    events.append(json.loads(line))
    commits = [r for r in events if r['stage']=='traffic_commit']
    if not commits:
        raise ValueError('no traffic_commit samples')
    sql = {(r['process'],r['revision']):r for r in events if r['stage']=='sql_commit'}
    sent = {r['command']:r for r in events if r['stage']=='ros_send'}
    accepts = {r['command']:r for r in events if r['stage']=='peer_accept'}
    feedback = defaultdict(list)
    motion = defaultdict(dict)
    for r in commits:
        if r['feedback_command']:
            feedback[r['feedback_command']].append(r)
    for r in events:
        if r['stage']=='peer_motion':
            motion[r['command']].setdefault(r['phase'],r)
    measurements = defaultdict(list)
    slow = []
    issued = []
    for row in commits:
        proc = row['process']
        recv, enqueue, acquired, decision, committed = [
            row[k] for k in ('received_ns','queued_ns','acquired_ns','decision_ns','mono_ns')]
        if not row.get('arbitration'):
            continue
        key = row.get('command')
        received_wall = row['wall_ns']-(committed-recv)
        parts = dict(parse_and_enqueue=(enqueue-recv)/1e6, service_lock=(acquired-enqueue)/1e6,
                     validation_scheduling_and_decision=(decision-acquired)/1e6,
                     receive_to_decision=(decision-recv)/1e6, decision_to_commit_return=(committed-decision)/1e6,
                     receive_to_commit=(committed-recv)/1e6, query_to_locked_receive=row['query_age_ms'])
        entry = sql.get((proc,row['revision']))
        if entry:
            parts['sql_transaction'] = (entry['mono_ns']-entry['start_ns'])/1e6
        source = row.get('source_wall_ns')
        if source:
            parts['peer_sample_to_callback_localhost'] = (received_wall-source)/1e6
            parts['peer_sample_to_decision_localhost'] = (received_wall-source+decision-recv)/1e6
        if key and key in sent:
            tx = sent[key]['mono_ns']
            parts['receive_to_send'] = (tx-recv)/1e6
            parts['commit_to_send'] = (tx-committed)/1e6
            if source:
                parts['peer_sample_to_send_localhost'] = (received_wall-source+tx-recv)/1e6
            reports = sorted((r for r in feedback[key] if r['process']==proc and r['received_ns']>=tx),
                             key=lambda r:r['received_ns'])
            if reports:
                parts['send_to_first_matching_report'] = (reports[0]['received_ns']-tx)/1e6
            if key in accepts:
                parts['send_to_inbox_localhost'] = (accepts[key]['wall_ns']-sent[key]['wall_ns'])/1e6
                clear = motion[key].get('cleared')
                if clear and clear['process']==accepts[key]['process']:
                    parts['virtual_accept_to_clear'] = (clear['mono_ns']-accepts[key]['mono_ns'])/1e6
            issued.append(dict(command=key, robot=row['robot'], revision=row['revision'], times_ms=parts))
        for stage,value in parts.items():
            measurements[stage].append(value)
        if any(parts.get(stage,0)>100 for stage in ('receive_to_decision','receive_to_commit','receive_to_send')):
            slow.append(dict(robot=row['robot'], revision=row['revision'], stages_ms=parts))
    return dict(callbacks=len(commits), arbitrations=sum(bool(r.get('arbitration')) for r in commits),
                waiting_arbitrations=sum(bool(r.get('arbitration') and r['waiting']) for r in commits),
                distributions={k:distribution(v) for k,v in measurements.items()},
                internal_overruns=slow, issued=issued)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('trace', type=Path, nargs='+')
    args = parser.parse_args()
    args.output.write_text(json.dumps(summarize(args.trace), indent=2), encoding='utf-8')
