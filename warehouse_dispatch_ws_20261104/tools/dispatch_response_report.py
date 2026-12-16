"""Join actual outputs to the transaction which owns each command. One localhost boot/run per report."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


def dist(values, limit):
    v = sorted(values)
    return dict(n=len(v), **{k:round(v[math.ceil(len(v)*p)-1],3) if v else None for k,p in
                [('p50',.5),('p95',.95),('p99',.99),('max',1.)]}, over=sum(x>limit for x in v))


def summarize(paths):
    events = []
    for path in paths:
        with path.open(encoding='utf-8') as src:
            events.extend(json.loads(line) for line in src if line.strip())
    # CLOCK_MONOTONIC is shared by processes on this Ubuntu host and boot.
    events.sort(key=lambda r:r['mono_ns'])
    jobs, commits, accepts = {}, {}, {}
    phases = defaultdict(Counter)
    simulated = {}
    for r in events:
        if r['stage']=='request_validated':
            for key in r['jobs']:
                j=jobs.setdefault(key,dict(job=key,received_ns=r['received_ns'],received_model=r.get('model'),
                                           reasons={},outside_window=0,submissions=0))
                j['received_ns'] = min(j['received_ns'],r['received_ns'])
                j['submissions'] += 1
    last = 0
    for r in events:
        if r.get('speculative'):
            continue
        stage, t = r['stage'], r['mono_ns']
        last = max(last,t)
        if stage in ('match','pre_match'):
            for key in r.get('jobs',[]):
                if key in jobs and 'output_ns' not in jobs[key]:
                    phases[key]['shared_solve_ms'] += (t-r['start_ns'])/1e6
        if stage=='commit':
            for command in r['commands']:
                commits.setdefault((r['process'],command),dict(ns=t,revision=r['revision']))
        if stage=='peer_accept':
            accepts.setdefault(r['command'],t)
        if stage=='outside_window':
            for key in r['jobs']:
                if key in jobs:
                    jobs[key]['outside_window']+=1
        if stage=='enqueued':
            for key,a in r['admissions'].items():
                if key in jobs:
                    jobs[key]['reasons'].update(a.get('reasons',{}))
        j = jobs.get(r.get('job') or r.get('task_id'))
        if j is None:
            continue
        if stage in ('next_vehicle_reserved','assigned'):
            j.setdefault('plan_ns',t)
            j.setdefault('planned_robot',r['robot'])
            if stage=='assigned':
                j['active_robot'] = r['robot']
                j.setdefault('assigned_ns',t)
                if r.get('eta_s') is not None:
                    j['eta_s'] = r['eta_s']
                    j['assigned_model'] = r.get('model')
                    j['seconds_per_unit'] = r.get('seconds_per_unit',1.)
        if stage=='legal_profile':
            j.update(priority=r['priority'],kind=r['kind'],roster_fits=r['roster_fits'])
        if stage=='order_eligible' and r.get('at_request'):
            j.setdefault('eligible_at_request_ns',t)
        if stage=='plan_eta' and 'chain_forecast' not in j:
            j['chain_forecast']=dict(raw=r['raw_finish'],adjusted=r['forecast_finish'],scale=r['scale'])
        if stage=='assigned' and r.get('raw_eta_s') is not None:
            j['raw_eta_s']=r['raw_eta_s']
        if stage=='sim_order_delivery' and r['op']=='book_order' and 'output_ns' not in j:
            tx=commits.get((r['process'],r['command']))
            if tx and tx['ns']<=r['output_ns']<=r['receive_ns']:
                j.update(output_ns=r['output_ns'],receive_ns=r['receive_ns'],commit_ns=tx['ns'],
                         revision=tx['revision'],command=r['command'],robot=r['robot'],output_kind='book_order')
        if stage=='sim_motion_grant' or stage=='ros_send' and r.get('op')=='segment':
            j.setdefault('motion_ns',t)
        if stage=='sim_command_received':
            j.setdefault('active_handoff_ns',t)
        if stage=='completed':
            j.setdefault('complete_ns',t)
            j['complete_model'] = r.get('model')
        if stage in ('reservation_offers','bids') and 'output_ns' not in j:
            phases[j['job']]['candidate_ms'] += (t-r['start_ns'])/1e6
            for reason,n in r['exclusions'].items():
                j['reasons'][reason] = j['reasons'].get(reason,0)+n
        if stage=='sim_send':
            simulated[(r['process'],j['job'])]=r
        if stage=='sim_command_received':
            sent=simulated.pop((r['process'],j['job']),None)
            if sent and 'output_ns' not in j:
                tx=commits.get((r['process'],sent['command']))
                if tx:
                    # The integrated executor has accepted the command into its real pending queue.
                    # Capture this handoff at the receipt rather than the pre-publication bookkeeping span.
                    j.update(output_ns=t,receive_ns=t,commit_ns=tx['ns'],revision=tx['revision'],
                             command=sent['command'],robot=r['robot'],output_kind='simulated_handoff')
        if stage=='ros_send' and r.get('op') in ('segment','handling','book_order'):
            tx = commits.get((r['process'],r['command']))
            if tx and 'output_ns' not in j:
                j.update(output_ns=t, commit_ns=tx['ns'], revision=tx['revision'], command=r['command'],
                         robot=r.get('robot') or j.get('active_robot'), output_kind=r.get('op',stage))
        if stage=='order_committed':
            j.setdefault('future_ticket',r.get('ticket'))
    for j in jobs.values():
        if j.get('command') in accepts:
            j['receive_ns'] = accepts[j['command']]
        for source in ('plan','commit','output','receive','complete','active_handoff','motion'):
            if source+'_ns' in j:
                j[source+'_ms'] = (j[source+'_ns']-j['received_ns'])/1e6
        if 'output_ns' not in j:
            j['pending_ms']=(last-j['received_ns'])/1e6
        if j.get('assigned_model') is not None and j.get('complete_model') is not None and 'eta_s' in j:
            elapsed=(j['complete_model']-j['assigned_model'])*j['seconds_per_unit']
            j['eta_error_s'] = elapsed - j['eta_s']
            if 'raw_eta_s' in j:
                j['raw_eta_error_s']=elapsed-j['raw_eta_s']
        if j.get('complete_model') is not None and 'chain_forecast' in j:
            forecast=j['chain_forecast']
            for field in ('raw','adjusted'):
                j['chain_'+field+'_error_s']=(j['complete_model']-forecast[field])*forecast['scale']
        j.update(phases[j['job']])
    stats = {k:dist([j[k+'_ms'] for j in jobs.values() if k+'_ms' in j],1000)
             for k in ('plan','commit','output','receive','complete','active_handoff','motion')}
    n = len(jobs)
    within = sum(j.get('output_ms',math.inf)<=1000 for j in jobs.values())
    return dict(legal_tasks=n, repeat_submissions=sum(j['submissions']-1 for j in jobs.values()), within_1s=within, fraction_within_1s=within/n if n else None,
                not_output=n-stats['output']['n'], stats_ms=stats, tasks=list(jobs.values()))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('traces',type=Path,nargs='+')
    args=parser.parse_args()
    args.output.write_text(json.dumps(summarize(args.traces),indent=2,ensure_ascii=False),encoding='utf-8')

