"""Three waves on the shared warehouse, with the second and third sent while the first is active."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.error import HTTPError

ROOT=Path(os.environ.get('AMR_SOURCE_ROOT',Path(__file__).resolve().parents[2]))
W=ROOT/'warehouse_dispatch_ws_20261104'
sys.path[:0]=[str(W/'tools'),str(W/'src/warehouse_sim'),str(ROOT/'console'),str(ROOT)]
from shared_fleet_acceptance import api, console, peak_rss_mib


def run(server, impaired, max_ticks=160, drain_ticks=0, *, restore_at=None, resource_policy=False):
    engine=server.fleet.execution
    if resource_policy:
        from dataclasses import replace
        engine.fleet.rolling_policy = replace(engine.fleet.rolling_policy,resource_windows=True,risk_limited_orders=True)
    names=list(engine.positions)
    for i,name in enumerate(names):
        engine.soc[name]=.94
        engine.fleet.update(name,engine.positions[name],.94,engine.tick)
    state=api(server,'/api/fleet/state')
    def send(req):
        try:
            return api(server,'/api/fleet/commands',dict(session=state['session'],connection=state['connection'],request=req))
        except HTTPError as exc:
            raise ValueError(exc.read().decode()) from exc
    if impaired:
        for n in names[:3]:
            engine.soc[n]=.06
            engine.fleet.update(n,engine.positions[n],.06,engine.tick)
        for n in names[3:6]:
            send(dict(operation='disable_vehicle',robot=n))
    rows=[]
    sent_at={}
    replies=[]
    initial_busy=None
    for wave in range(3):
        batch=[]
        for i,n in enumerate(names):
            goal=(f'DROP_{i}' if i<95 else f'EXIT_{i-95}') if wave!=1 else engine.homes[n]
            j=dict(id=f'w{wave}-{i}',type='move',goal=goal,priority=(100 if i%9==0 else -100 if i%5==0 else 0))
            if impaired and i in (6,7):
                j['requirements']=dict(models=['unavailable-model'])
            batch.append(j)
        if wave==1:
            initial_busy=sum(bool(r.job) for r in engine.fleet.robots.values())
            send(dict(operation='set_rolling_admission',enabled=True))
        first=time.perf_counter()
        reply=send(dict(operation='submit_batch',tasks=batch))
        for j in batch:
            sent_at[j['id']]=engine.tick
        replies.append(dict(wave=wave,wall_ms=(time.perf_counter()-first)*1000,
                            plans=len(reply['assignments']),admission=reply.get('admission',{})))
        if wave==0:
            server.fleet.step()
    recovery = []
    window_states = None
    for step in range(max_ticks+drain_ticks):
        if step==max_ticks:
            window_states=dict(Counter(engine.fleet.jobs[k].state for k in sent_at))
        if step == restore_at:
            for name in names[3:6]:
                robot = engine.fleet.robots[name]
                if (robot.job or robot.blocked or engine.tick-robot.seen > engine.fleet.freshness
                        or engine.positions[name] != robot.station):
                    raise ValueError('no fresh stationary model at recorded stop')
                send(dict(operation='enable_vehicle', robot=name))
                recovery.append(dict(robot=name,tick=engine.tick,station=robot.station,soc=robot.soc))
        if all(engine.fleet.jobs[k].state=='DONE' for k in sent_at):
            break
        server.fleet.step()
        rows.append(dict(tick=engine.tick,active=sum(bool(r.job) for r in engine.fleet.robots.values()),
                         pending=sum(engine.fleet.jobs[k].state=='QUEUED' for k in sent_at)))
    jobs={k:dict(state=engine.fleet.jobs[k].state,reason=engine.fleet.jobs[k].reason,
                 vehicle=engine.fleet.jobs[k].robot,admission=engine.fleet.jobs[k].admission) for k in sent_at}
    for key, entry in jobs.items():
        job = engine.fleet.jobs[key]
        if job.state != 'DONE':
            name = job.robot
            wait = engine.waiting.get(name, {})
            entry.update(goals=list(job.goals), station=engine.positions.get(name),
                         blockers=sorted(wait.get('blockers', ())), traffic_reason=wait.get('reason'),
                         exclusions=dict(Counter(job.exclusions.values())),planned_vehicle=job.next_robot,
                         promise=job.promise.get('state'),priority=job.priority,
                         destination_owner=engine.fleet.destinations.get(job.goals[-1]),
                         occupants=[n for n,p in engine.positions.items() if p==job.goals[-1]])
    vehicles={n:dict(station=r.station,soc=r.soc,dispatch=r.dispatch_state,job=r.job,blocked=r.blocked,
                     waiting=engine.waiting.get(n)) for n,r in engine.fleet.robots.items()}
    return dict(recovery=recovery,window_states=window_states or dict(Counter(j['state'] for j in jobs.values())),
                vehicles=vehicles,legal=len(jobs),initial_busy=initial_busy,impaired=impaired,requests=replies,ticks=engine.tick,
                states=dict(Counter(j['state'] for j in jobs.values())),jobs=jobs,load=rows,
                overlap_cells=engine.overlap_cells,peak_rss_mib=peak_rss_mib())


def priority_stream(server):
    """Offer each class one job per tick while all three compete for the same stations."""
    app = server.fleet
    engine = app.execution
    goals = sorted(n for n in engine.fleet.graph.stations if n.startswith('DROP_'))[:6]
    if len(goals) < 3:
        raise ValueError('priority stream needs three distinct business goals')
    state = api(server,'/api/fleet/state')
    def send(request):
        return api(server,'/api/fleet/commands',dict(session=state['session'],connection=state['connection'],request=request))
    send(dict(operation='set_rolling_admission',enabled=True))
    admitted = {}
    for step in range(500):
        if step < 36:
            batch = []
            for rank, priority in enumerate((100,0,-100)):
                key = f'service-{step}-{rank}'
                batch.append(dict(id=key,type='move',priority=priority,goal=goals[(step+2*rank)%len(goals)]))
                admitted[key] = dict(priority=priority,arrival=engine.tick)
            send(dict(operation='submit_batch',tasks=batch))
        app.step()
        for key, row in admitted.items():
            job=engine.fleet.jobs[key]
            if job.robot and 'activated' not in row:
                row.update(activated=engine.tick,robot=job.robot)
            if job.state=='DONE':
                row.setdefault('completed',engine.tick)
        if step >= 35 and all('completed' in row for row in admitted.values()):
            break
    return dict(legal=len(admitted),arrival_steps=36,ticks=engine.tick,overlap_cells=engine.overlap_cells,jobs=admitted)


def extra_bay(size):
    # Separate infrastructure sensitivity test. Never move a disabled peer or retire its bay.
    from warehouse_sim.shared_warehouse import shared_warehouse
    doc, positions, stops, tasks = shared_warehouse(size)
    points = {n['instanceName']:n for n in doc['advancedPointList']}
    for key,x,y in [('CP_AUX',18,35),('PP_EXIT_AUX_0',10,35),('PP_EXIT_AUX_1',11,44),
                    ('PP_EXIT_AUX_2',11,26)]:
        points[key] = dict(instanceName=key,pos=dict(x=x,y=y))
        doc['advancedPointList'].append(points[key])
    for node in ('HOME_0','HOME_1','HOME_2','PP_EXIT_AUX_0','PP_EXIT_AUX_1','PP_EXIT_AUX_2'):
        for a,b in [(points[node],points['CP_AUX']),(points['CP_AUX'],points[node])]:
            controls = [{k:(a['pos'][k]*(3-i)+b['pos'][k]*i)/3 for k in ('x','y')} for i in (1,2)]
            doc['advancedCurveList'].append(dict(startPos=a,endPos=b,controlPos1=controls[0],controlPos2=controls[1]))
    return doc,positions,stops,tasks


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--impaired',action='store_true')
    parser.add_argument('--ticks', type=int, default=160, help='observation window after the three waves')
    parser.add_argument('--drain-ticks', type=int, default=0, help='additional ticks after recording the original window')
    parser.add_argument('--priority-stream', action='store_true',help='36 successive mixed-priority arrivals on a ten-vehicle warehouse')
    parser.add_argument('--restore-at',type=int,help='changed condition: repair disabled peers after this many steps')
    parser.add_argument('--extra-bay',action='store_true')
    parser.add_argument('--resource-policy',action='store_true')
    opt=parser.parse_args()
    if opt.restore_at is not None and (not opt.impaired or not 0 <= opt.restore_at < opt.ticks+opt.drain_ticks):
        parser.error('restore-at requires an impaired run and a step in its observation window')
    if opt.extra_bay:
        if not opt.impaired:
            parser.error('extra bay is only a changed-infrastructure impaired sensitivity')
        import sim.lightweight
        sim.lightweight.shared_warehouse = extra_bay
    if opt.ticks < 1 or opt.drain_ticks < 0:
        parser.error('--ticks must be positive')
    with tempfile.TemporaryDirectory() as td, console(10 if opt.priority_stream else 100,Path(td)) as server:
        if opt.priority_stream and opt.resource_policy:
            from dataclasses import replace
            f = server.fleet.execution.fleet
            f.rolling_policy = replace(f.rolling_policy,resource_windows=True,risk_limited_orders=True)
        result=priority_stream(server) if opt.priority_stream else run(server,opt.impaired,opt.ticks,opt.drain_ticks,resource_policy=opt.resource_policy,restore_at=opt.restore_at)
        result.update(extra_bay=opt.extra_bay, resource_policy=opt.resource_policy,restore_at=opt.restore_at)
    opt.output.write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf-8')
