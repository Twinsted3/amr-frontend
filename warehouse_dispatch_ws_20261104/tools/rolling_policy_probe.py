"""Deterministic candidate-policy ablation. Reports forecasts; execution metrics come from live probes."""
import argparse
from collections import Counter
from dataclasses import asdict, replace
import json
from pathlib import Path
import random
import statistics
import sys
import time

WS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WS/'src/warehouse_sim'),str(WS.parent)]
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.rolling_plan import RollingPolicy, PlanWindow, plan_jobs, queues
from warehouse_sim.route_graph import RouteGraph
from warehouse_sim.shared_warehouse import shared_warehouse


def run(graph, homes, seed, policy, interval):
    rng=random.Random(seed)
    fleet=Fleet(graph, homes)
    fleet.rolling_policy=policy
    names=list(homes)
    for i,n in enumerate(names):
        fleet.update(n,homes[n],.88,0.)
        fleet.robots[n].model='rare' if i==2 else 'ordinary'
    goals=[f'DROP_{i}' for i in range(25)]
    homes_list=[f'HOME_{i}' for i in range(25)]
    # Start genuine pinned tasks through Fleet before submitting the future work.
    for i,n in enumerate(names):
        fleet.submit(dict(id='active-'+n,type='move',robot=n,goal=goals[i]),0.)
    active=fleet.tick(0.)
    fleet.robots[names[0]].blocked=True
    fleet.update(names[1],homes[names[1]],.07,0.)
    orders=[]
    timings=[]
    priority={100:'urgent',0:'normal',-100:'low'}
    for batch in range(4):
        now=batch*interval
        for n in names:
            r=fleet.robots[n]
            fleet.update(n,r.station,r.soc,now)
        arrivals=[]
        for index in range(18):
            k=batch*18+index
            level=100 if k%7==0 else -100 if k%5==0 else 0
            request=dict(id=f'j{k}',type='move',priority=level,goal=rng.choice(homes_list if batch%2==0 else goals))
            if k%19==0:
                request['requirements']=dict(models=['rare'],deadline_s=220)
            j=fleet.submit(request,now)
            orders.append(j)
            arrivals.append(j)
        start=time.perf_counter()
        plan_jobs(fleet,[j for j in orders if not j.next_robot],now,set(),policy,10.)
        timings.append(round((time.perf_counter()-start)*1000,3))
    planned=[j for j in orders if j.next_robot]
    wait={label:[j.plan['start']-j.created for j in planned if priority[j.priority]==label] for label in priority.values()}
    groups=queues(fleet)
    projection=PlanWindow(fleet,now,set(),policy)
    totals=[projection.project(n,chain)[0] for n,chain in groups.items() if chain]
    return dict(policy=asdict(policy),seed=seed,arrival_interval=interval,active=len(active),legal=len(orders),
                planned=len(planned),rare_planned=sum(bool(j.next_robot) for j in orders if j.requirements),
                forecast_empty_m=sum(t[-1] for t in totals),forecast_makespan=max((j.plan['finish'] for j in planned),default=None),
                forecast_wait_s={k:dict(n=len(v),mean=statistics.mean(v) if v else None,max=max(v,default=None)) for k,v in wait.items()},
                counts={n:len(groups[n]) for n in names},revisions=sum(e['event']=='mutable_plan_revised' for e in fleet.events),
                compute_ms=timings, waiting={j.id:j.admission for j in orders if not j.next_robot})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    args=parser.parse_args()
    doc,homes,_,_=shared_warehouse(30)
    homes={k:v for k,v in homes.items() if v.startswith('HOME_')}
    graph=RouteGraph(document=doc,clearance=lambda x,y:True)
    default=RollingPolicy()
    settings=dict(selected={},one=dict(depth=1),five=dict(depth=5),adaptive=dict(depth=5,adaptive_depth=True),
                  append=dict(append_only=True),static_cost=dict(incremental_cost=False),
                  all=dict(top_k=0),top20=dict(top_k=20),fixed_priority=dict(adaptive_priority=False),
                  freeze0=dict(freeze_s=0),freeze60=dict(freeze_s=60),exchange=dict(local_exchange=True),
                  cross=dict(cross_vehicle=True))
    results=[]
    for seed,interval in ((22,1.),(37,1.),(53,.25),(71,3.)):
        for label,options in settings.items():
            results.append(dict(label=label,**run(graph,homes,seed,replace(default,**options),interval)))
    args.output.write_text(json.dumps(results,indent=2,ensure_ascii=False),encoding='utf-8')

