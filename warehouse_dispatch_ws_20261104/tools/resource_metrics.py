"""Summarize one observation directory. Historical raw inputs remain read-only."""
from collections import Counter,defaultdict
import json, math, statistics, sys
from pathlib import Path
from dispatch_response_report import summarize
from traffic_incidents_report import report as incidents
root=Path(sys.argv[1]).resolve()
def read(p): return json.loads(p.read_text(encoding='utf-8'))
def save(path,value): path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
def stats(v):
    v=sorted(v)
    if not v: return {'n':0}
    return dict(n=len(v),mean=round(statistics.mean(v),3),p50=round(v[math.ceil(.5*len(v))-1],3),p95=round(v[math.ceil(.95*len(v))-1],3),p99=round(v[math.ceil(.99*len(v))-1],3),max=round(v[-1],3))
def errors(x,k):
    values=[j[k] for j in x if k in j]
    return dict(bias=round(statistics.mean(values),2),**stats([abs(t) for t in values])) if values else {}
def derive(tag):
    paths=sorted(root.glob(tag+'-*.jsonl'))
    raw=read(root/(tag+'.json'))
    d=summarize(paths)
    save(root/('dispatch-'+tag+'.json'),d)
    js=d['tasks']; pairs=[j for j in js if j.get('active_robot') and j.get('planned_robot')]
    def subset(sample):
        return [len(sample),sum(j.get('output_ms',math.inf)<=1000 for j in sample),sum('output_ms' not in j for j in sample)]
    priorities={}
    for p in sorted(set(j['priority'] for j in js if 'priority' in j)):
        members=[j for j in js if j.get('priority')==p]
        priorities[p]=dict(legal=len(members),completed=sum('complete_ns' in j for j in members),
                           output_s=stats([j['output_ms']/1000 for j in members if 'output_ms' in j]),
                           activation_s=stats([(j['assigned_ns']-j['received_ns'])/1e9 for j in members if 'assigned_ns' in j]))
    cnt=Counter()
    seg=[];svc=[];observed=[];release=[];wait=[];prefix=[]
    pending_service={};last_handled={};first_plan={};active_by_robot={};predecessors={}
    booking_pairs=[];finished_clock={};first_command={};booked_at={}
    trace_tick=None
    legal_ids={j['job'] for j in js}
    poses=defaultdict(list)
    for path in paths:
        for line in path.open(encoding='utf-8'):
            ev=json.loads(line); k=ev['stage']
            if ev.get('speculative'): continue
            job,robot=ev.get('job'),ev.get('robot')
            if k=='outside_window':trace_tick=ev['model']
            if k=='sim_order_delivery' and ev['op']=='book_order':
                booked_at[job]=ev['receive_ns']
                if robot in active_by_robot and active_by_robot[robot]!=job:booking_pairs.append((job,active_by_robot[robot]))
            if k=='completed':finished_clock[job]=ev['mono_ns']
            if k=='sim_command_received':first_command.setdefault(job,ev['mono_ns'])
            if k=='assigned':active_by_robot[robot]=job
            if k=='completed' and active_by_robot.get(robot)==job:active_by_robot.pop(robot,None)
            if k=='plan_eta' and job not in first_plan:
                first_plan[job]=ev['model']
                previous=active_by_robot.get(robot)
                if previous and previous!=job:predecessors[job]=previous
            if k=='sim_segment_finished':seg.append(ev['model']-ev['start_model'])
            if k=='sim_motion_grant':wait.append(ev['wait_ticks'])
            if k=='sim_service':
                svc.append(ev['seconds']);pending_service[job]=(ev['model'],ev['action'])
            if k=='feedback' and ev.get('event')=='handling_done' and job in pending_service:
                start,action=pending_service.pop(job);observed.append(ev['model']-start)
                last_handled.setdefault(job,[]).append((action,ev['model']))
            if k=='workstation_released':
                cnt[k]+=1
                if last_handled.get(job) and trace_tick is not None:
                    action,handled=last_handled[job].pop(0)
                    if trace_tick>=handled:release.append(trace_tick-handled)
            if k=='sim_order_delivery':cnt[ev['op']]+=1
            if k in ('next_vehicle_reserved','assigned'):poses[ev['job']].append(ev['robot'])
    lookup={j['job']:j for j in js}
    for job,previous in predecessors.items():
        end=lookup.get(previous,{}).get('complete_model')
        if end is not None and end>=first_plan[job]:prefix.append(end-first_plan[job])
    met=raw.get('traffic_measurements',{})
    defects={j:entry for j,entry in raw.get('jobs',{}).items() if entry.get('state')!='DONE' and entry.get('completed') is None}
    return dict(all=subset(js),eligible_proven=subset([j for j in js if 'eligible_at_request_ns'in j]),no_model=subset([j for j in js if j.get('roster_fits') is False]),
                booked_while_busy=len(booking_pairs),paired_predecessor=sum(a in first_command and b in finished_clock for a,b in booking_pairs),
                before_predecessor_done=sum(first_command[a]<finished_clock[b] for a,b in booking_pairs if a in first_command and b in finished_clock),
                roster_known=sum('roster_fits'in j for j in js),outputs=Counter(j.get('output_kind','missing') for j in js),traffic=cnt,
                segments=stats(seg),service_model_s=stats(svc),observed_handling_ticks=stats(observed),feedback_to_release_ticks=stats(release),grant_wait_ticks=stats(wait),previous_remaining_ticks=stats(prefix),stats=d['stats_ms'],done=sum('complete_ns'in j for j in js),
                states=raw.get('states'),window=raw.get('window_states'),ticks=raw['ticks'],busy=raw.get('initial_busy'),
                error={k:errors(js,k) for k in ('eta_error_s','raw_eta_error_s','chain_raw_error_s','chain_adjusted_error_s')},
                plan_diff=sum(j['planned_robot']!=j['active_robot'] for j in pairs),pairs=len(pairs),
                first_at_activation=sum(j['plan_ns']==j['assigned_ns'] for j in pairs),revisions=sum(sum(a!=b for a,b in zip(poses[j['job']],poses[j['job']][1:])) for j in js),
                empty_m=met.get('empty_granted_m'),traffic_wait=[met.get(k) for k in ('mean_wait_ticks','p95_wait_ticks','max_wait_ticks')],
                failed=[k for k,v in raw.get('checks',{}).items() if not v],outstanding=raw.get('outstanding',[]),
                remaining=defects,priority=priorities)
def mixed(tag):
    paths=sorted(root.glob(tag+'-*.jsonl'))
    raw=read(root/tag/'result.json')
    inc=incidents(root/tag,paths,'injected');save(root/('incidents-'+tag+'.json'),inc)
    import sqlite3
    with sqlite3.connect((root/tag/'authority.db').as_uri()+'?mode=ro',uri=True) as con:
        registry={k:json.loads(body) for k,body in con.execute('SELECT id,body FROM commands')}
    requests={}; commits={}; preps={}; phases=defaultdict(list); samples=defaultdict(list)
    for p in paths:
        for line in p.open():
            e=json.loads(line);k=e['stage'];t=e['mono_ns']
            if e.get('speculative'):continue
            if k=='request_validated':
                for j in e['jobs']:requests[j]=min(requests.get(j,t),e['received_ns'])
            if k=='commit':
                for cmd in e['commands']:commits.setdefault(cmd,t)
            if k=='next_vehicle_reserved':preps.setdefault(e['job'],t)
            if k in ('request_lock','worker_snapshot','worker_review','owner_rollback_snapshot','sql_commit'):
                phases[k].append((t-e['start_ns'])/1e6)
            if k=='worker_snapshot':
                phases['copy'].append(e['copy_ns']/1e6);phases['serialize'].append(e['serialize_ns']/1e6)
            if k=='worker_review':phases['compute'].append(e['compute_ns']/1e6)
            if k=='sql_commit' and 'encode_ns' in e:phases['encode'].append(e['encode_ns']/1e6)
            if k=='traffic_commit':
                if e.get('phase')=='idle':samples[e['robot']].append((t,e['acquired_ns']))
                for field,a,b in [('traffic_lock','acquired_ns','queued_ns'),('decision','decision_ns','acquired_ns')]:
                    phases[field].append((e[a]-e[b])/1e6)
                if e.get('schedule_ns'):phases['schedule'].append(e['schedule_ns']/1e6)
    first={};active={};received={}
    for out in sorted(raw['outputs'],key=lambda o:o['output_ns']):
        j=out['job']; cmd=out['command']
        if (j not in requests or cmd not in commits or registry.get(cmd,{}).get('job')!=j or commits[cmd]>out['output_ns']
            or out['op'] not in ('segment','book_order','handling')):continue
        first.setdefault(j,out)
        if out['op']=='segment':active.setdefault(j,out['output_ns'])
        if out.get('receive_ns'):received.setdefault(cmd,out['receive_ns'])
    phases['callback']=[(e['end_ns']-e['begin_ns'])/1e6 for e in raw['callbacks']]
    tasks={}
    for j,t in requests.items():
        row=tasks[j]=dict(received_ns=t)
        if j.startswith('background-'):
            name='v_'+j.split('-')[-1]
            prior=[acquired for committed,acquired in samples[name] if committed<=t]
            if prior:
                row['last_idle_age_ms']=(t-max(prior))/1e6
        if j in first:
            o=first[j]; cid=o['command'];row.update(command=cid,op=o['op'],commit_ns=commits[cid],output_ns=o['output_ns'],inbox_ns=received.get(cid),segment_ns=active.get(j))
            phases['commit_to_publish'].append((o['output_ns']-commits[cid])/1e6)
    by_vehicle = defaultdict(list)
    for callback in raw['callbacks']:
        by_vehicle[callback['robot']].append(callback['begin_ns'])
    for key, item in tasks.items():
        owner = raw['jobs'][key].get('robot')
        t = item['received_ns']
        nxt = next((value for value in by_vehicle.get(owner,()) if value>=t),None)
        if nxt is not None:
            item['next_callback_ms'] = (nxt-t)/1e6
            phases['next_callback'].append(item['next_callback_ms'])
    save(root/('mixed-tasks-'+tag+'.json'),tasks)
    def pick(field):return [(x[field]-x['received_ns'])/1e6 for x in tasks.values() if x.get(field)]
    v=pick('output_ns')
    ready=[x for x in tasks.values() if x.get('last_idle_age_ms',math.inf)<=1000]
    return dict(ready_idle_component=[len(ready),sum(x.get('output_ns',math.inf)-x['received_ns']<=1e9 for x in ready)],idle_sample_age_ms=stats([x['last_idle_age_ms'] for x in tasks.values() if 'last_idle_age_ms'in x]),legal=len(requests),within=sum(x<=1000 for x in v),done=sum(j['state']=='DONE' for j in raw['jobs'].values()),output=stats(v),motion=stats(pick('segment_ns')),receive=stats(pick('inbox_ns')),op=Counter(x['op'] for x in first.values()),
                phases={k:stats(v) for k,v in phases.items()},episodes={k:{m:o for m,o in d.items() if m!='events'} for k,d in inc.items()})
tags=sys.argv[2:] or ['ref1','mix1','busy','impaired','stream','seed22','seed37','seed97']
out={}
for tag in tags:
    if (root/tag/'result.json').is_file():out[tag]=mixed(tag)
    elif (root/(tag+'.json')).is_file():out[tag]=derive(tag)
save(root/('metrics-'+('-'.join(tags) if len(tags)<4 else 'review')+'.json'),out)
