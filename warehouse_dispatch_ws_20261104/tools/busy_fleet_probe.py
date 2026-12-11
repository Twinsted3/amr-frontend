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


def run(server, impaired, max_ticks=160):
    engine=server.fleet.execution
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
    for _ in range(max_ticks):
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
                         exclusions=dict(Counter(job.exclusions.values())))
    return dict(legal=len(jobs),initial_busy=initial_busy,impaired=impaired,requests=replies,ticks=engine.tick,
                states=dict(Counter(j['state'] for j in jobs.values())),jobs=jobs,load=rows,
                overlap_cells=engine.overlap_cells,peak_rss_mib=peak_rss_mib())


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--impaired',action='store_true')
    parser.add_argument('--ticks', type=int, default=160, help='observation window after the three waves')
    opt=parser.parse_args()
    if opt.ticks < 1:
        parser.error('--ticks must be positive')
    with tempfile.TemporaryDirectory() as td, console(100,Path(td)) as server:
        result=run(server,opt.impaired,opt.ticks)
    opt.output.write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf-8')
