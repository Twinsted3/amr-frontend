"""Deterministic, finite-window queue experiment with prescheduled orders and DC energy accounting."""
import argparse
import json
import math
from pathlib import Path
import random
from statistics import mean

from warehouse_sim.charging_policy import plan_fleet_charge_queue
from warehouse_sim.energy import EnergyModel, joint_slots


SEC = 3600
WINDOW = 24*SEC
MODEL = EnergyModel(idle_kw=.005)
SCENES = ('normal','crowded','peak_valley','offline')
ARMS = ('nearest','predictive','joint_v1','joint')
SEEDS = (22,37,97)
# A zero baseline or a pending demand makes a gate verdict impossible.
RULE = dict(start='fixed release after inbound work at SOC < .20', end='positive DC power after docking',
            censor='charge start not observed: count through window end as lower bound, reject verdict',
            comparability='same completed vehicle tasks, complete demand set, equal individual terminal SOC (1e-8)',
            target=.8, reserve=MODEL.reserve, window_s=WINDOW, fleet=16, models=['A','B'],
            travel_speed_mps=1, issue_age_cap_s=7200, pressure='orders due in next 30 minutes, same zone',
            pre_orders_per_vehicle=3, post_orders_per_vehicle=3, handling_s=30,
            map='two areas. Lane distances in metres are the predeclared route matrix.',
            equipment='reference energy and device events, no traffic interference or hardware')


def workload(scene,seed):
    rng = random.Random(seed)
    bays = dict(N1=1.9,N2=1.25,S1=1.9,S2=1.25)
    if scene=='offline':
        del bays['S1']
    rows = {}
    for i in range(16):
        zone = 'NS'[i%2]
        key = f'v_{i+1}'
        arrival = {'normal':i*2300, 'crowded':0, 'peak_valley':(i//8)*18000+(i%8)*100,
                   'offline':i*550}[scene]+1200
        model = 'B' if i%5==0 else 'A'
        distance = {b: rng.randint(20,55)+(40 if b[0]!=zone else 0)
                    for b in bays if model=='A' or b.endswith('1')}
        lengths = [rng.randint(90,160) for _ in range(6)]
        rows[key] = dict(zone=zone,model=model,demand=arrival,route_m=distance,
                         initial_soc=rng.uniform(.215,.244),business_m=lengths,
                         releases=[arrival-1200+j*300 for j in range(3)]+[arrival+7200+j*600 for j in range(3)])
    return dict(vehicles=rows,bays_kw=bays)


def replay(spec,arm,window=WINDOW):
    bays,rows = spec['bays_kw'],spec['vehicles']
    tasks,events,ready,pending,end_soc = [],{},dict.fromkeys(bays,0.),set(rows),{}
    def orders(n,soc,available,indices):
        row = rows[n]
        for i in indices:
            d = row['business_m'][i]
            start = max(row['releases'][i],available)
            available = start+d+30
            cost = MODEL.burn(empty=.35*d,loaded=.65*d,maneuver=6,waiting=30,lifts=2)
            done = available<=window and soc-cost>=MODEL.reserve
            if done:
                soc -= cost
            tasks.append(dict(vehicle=n,index=i,release=row['releases'][i],distance_m=d,start=start if start<window else None,
                              completed_s=available if done else None))
        return soc
    for n,r in rows.items():
        soc = orders(n,r['initial_soc'],0,range(3))
        assert MODEL.reserve < soc < .20
        events[n] = dict(vehicle=n,demand_s=r['demand'],soc=soc)
    now = 0
    while pending and now < window:
        waiting = [n for n in rows if n in pending and rows[n]['demand']<=now]
        free_in = {b:max(0.,value-now) for b,value in ready.items()}
        age = {n:now-rows[n]['demand'] for n in waiting}
        critical = {n for n in waiting if events[n]['soc']<.10 or age[n]>=RULE['issue_age_cap_s']}
        service = {}
        for n in waiting:
            service[n] = {}
            for b,d in rows[n]['route_m'].items():
                soc = events[n]['soc']-MODEL.burn(empty=d,waiting=age[n]+MODEL.dock_s)
                if soc >= MODEL.reserve:
                    service[n][b] = (d+MODEL.dock_s+MODEL.duration(soc,.8,bays[b]),MODEL.clear_s)
        if arm=='nearest':
            # Fixed threshold, oldest first (critical first), nearest free compatible bay.
            chosen = {}
            for n in sorted(waiting,key=lambda x:(x not in critical,-age[x],x)):
                possible = [b for b in service[n] if free_in[b]==0 and b not in chosen.values()]
                if possible:
                    chosen[n] = min(possible,key=rows[n]['route_m'].get)
        elif arm=='predictive':
            order = sorted(waiting,key=lambda n:(n not in critical, -age[n],len(service[n]),n))
            chosen = plan_fleet_charge_queue(order,service,free_in,prioritize_now=critical)
        else:
            pressure = {n:sum(now<=t<now+1800 for r in rows.values() if r['zone']==rows[n]['zone']
                              for t in r['releases'][3:]) for n in waiting}
            chosen = joint_slots(waiting,service,free_in,critical,age,pressure,wait_first=arm=='joint')
        for n,b in chosen.items():
            assert ready[b]<=now
            pending.remove(n)
            travel = rows[n]['route_m'][b]
            start = now+travel+MODEL.dock_s
            end = now+service[n][b][0]
            ready[b] = end+MODEL.clear_s
            at_bay = events[n]['soc']-MODEL.burn(empty=travel,waiting=age[n]+MODEL.dock_s)
            seconds = max(0.,min(window,end)-start)
            kwh = seconds*min(bays[b],MODEL.power_kw)/3600
            events[n].update(bay=b,queue_s=age[n],approach_s=travel,dock_s=MODEL.dock_s,
                             start_s=start if start<=window else None,charging_s=seconds,clear_s=MODEL.clear_s,
                             cleared_s=ready[b] if ready[b]<=window else None,energy_kwh=kwh,arrival_soc=at_bay)
            soc = at_bay+kwh/MODEL.capacity_kwh
            if ready[b]<=window:
                soc -= MODEL.burn(empty=10)
            end_soc[n] = orders(n,soc,ready[b],range(3,6))
        now = min([window]+[r['demand'] for r in rows.values() if now<r['demand']]+[t for t in ready.values() if t>now])
    for n in sorted(pending):
        e = events[n]
        e.update(start_s=None,cleared_s=None,queue_s=max(0.,window-e['demand_s']))
        end_soc[n] = orders(n,e['soc']-MODEL.burn(waiting=e['queue_s']),window,range(3,6))
    observed = [e for e in events.values() if e['demand_s']<window]
    for e in observed:
        e['wait_s'] = (e['start_s'] or window)-e['demand_s']
    waits = sorted(e['wait_s'] for e in observed)
    completed = [j for j in tasks if j['completed_s'] is not None]
    def total(k):
        return sum(e.get(k,0.) for e in observed)
    result = dict(events=len(observed),not_started=sum(not e['start_s'] for e in observed),
                  unfinished=sum(not e['cleared_s'] for e in observed),mean_wait_s=mean(waits) if waits else None,
                  p95_wait_s=waits[math.ceil(.95*len(waits))-1] if waits else None,
                  total_wait_h=sum(waits)/3600,unavailable_h=sum((e['cleared_s'] or window)-e['demand_s'] for e in observed)/3600,
                  mean_phases_s={k:total(k)/max(1,len(observed)) for k in ('approach_s','queue_s','dock_s','charging_s','clear_s')},
                  utilization=total('charging_s')/(len(bays)*window),kwh=total('energy_kwh'),terminal_soc=end_soc,
                  business=len(tasks),done=len(completed),completion=len(completed)/len(tasks),
                  throughput_h=len(completed)*3600/window,mean_turnaround_s=mean(j['completed_s']-j['release'] for j in completed) if completed else None)
    return dict(metric=result,events=list(events.values()),orders=tasks)


def compare(base,other):
    paired = (base['events']==other['events'] and not (base['unfinished'] or other['unfinished'])
              and base['business']==other['business']==base['done']==other['done']
              and all(abs(v-other['terminal_soc'][n])<1e-8 for n,v in base['terminal_soc'].items()))
    gain = 1-other['mean_wait_s']/base['mean_wait_s'] if paired and base['mean_wait_s'] else None
    return dict(comparable=paired,gain=gain,above_25=gain is not None and gain>.25)


def run(out):
    out.mkdir(parents=True,exist_ok=False)
    plan = dict(rule=RULE,model=vars(MODEL),seeds=SEEDS,scenes=SCENES,arms=ARMS)
    (out/'protocol.json').write_text(json.dumps(plan,indent=2))
    summary = {}
    for scene in SCENES:
        for seed in SEEDS:
            key = f'{scene}-{seed}'
            spec = workload(scene,seed)
            details = {arm:replay(spec,arm) for arm in ARMS}
            metrics = {arm:details[arm]['metric'] for arm in ARMS}
            summary[key] = dict(metrics=metrics,comparison={arm:compare(metrics['nearest'],metrics[arm]) for arm in ARMS[1:]})
            (out/(key+'.json')).write_text(json.dumps(dict(input=spec,results=details),indent=1))
    (out/'summary.json').write_text(json.dumps(summary,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    run(parser.parse_args().output)
