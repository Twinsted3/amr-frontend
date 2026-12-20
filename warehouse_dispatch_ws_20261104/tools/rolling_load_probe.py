"""Concurrent admission and physical wait-cycle callbacks on one real FleetExecution journal.
Uses 100 local VirtualPeer sessions, a real monotonic clock and the candidate handshake (no DDS).
Run the same driver against another checkout with AMR_SOURCE_ROOT.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import threading
import time

ROOT = Path(os.environ.get('AMR_SOURCE_ROOT', Path(__file__).resolve().parents[2]))
WS = ROOT/'warehouse_dispatch_ws_20261104'
sys.path[:0] = [str(WS/'src/warehouse_sim'), str(ROOT), str(WS/'tools')]
from candidate_fleet_probe import prepare_traffic
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer


def profile_at(path, resources=False):
    p = prepare_traffic(path)
    cfg = json.loads(p.read_text())
    smap = path / cfg['smap']
    doc = json.loads(smap.read_text())
    for i in range(5,101):
        x, y = 60 + (i%16)*12, (i//16)*15
        names = [f'HOME_{i}', f'DROP_{i}', f'CP_{i}']
        points = [dict(instanceName=n, pos=dict(x=x, y=y+5*j)) for j,n in enumerate(names)]
        doc['advancedPointList'].extend(points)
        for start,end in zip(points, points[1:]):
            for a,b in ((start,end),(end,start)):
                doc['advancedCurveList'].append(dict(startPos=a,endPos=b,controlPos1=a['pos'],controlPos2=b['pos']))
        cfg['vehicles'][f'v_{i}'] = names[0]
        cfg['stops'].extend(names)
    if resources:
        # Two extra orders; the original 98 and the traffic cycle keep their identities.
        # Each isolated lane retains a reachable CP and a distinct verified exit.
        cfg['charge_exits'] = {}
        for i in range(4,101):
            cp = f'CP_{i}' if i>4 else 'CP_TEST'
            a = next(n for n in doc['advancedPointList'] if n['instanceName']==cp)
            b = dict(instanceName=f'PP_OUT_{i}',pos=dict(x=a['pos']['x']+5.5,y=a['pos']['y']))
            doc['advancedPointList'].append(b)
            doc['advancedCurveList'].append(dict(startPos=a,endPos=b,controlPos1=a['pos'],controlPos2=b['pos']))
            cfg['stops'].append(b['instanceName'])
            cfg['charge_exits'][cp] = b['instanceName']
        cfg['initial_soc'] = {'v_4':.61}
        cfg['rolling_plan'] = dict(resource_windows=True, risk_limited_orders=True)
    cfg['virtual_free_space_m'] = [-20,-20,270,130]
    smap.write_text(json.dumps(doc))
    p.write_text(json.dumps(cfg))
    return p


def exercise(path, intensity, event_delivery=False, activation_wake=False, resources=False):
    profile = profile_at(path,resources)
    service = FleetExecution(profile,path/'authority.db')
    peers = {n:VirtualPeer(n, profile,path/(n+'.db')) for n in service.homes}
    callbacks, outputs, failures = [], [], []
    # Same post-commit notifications as the ROS bridge; round-robin work is still serviced.
    wake_lock=threading.Lock()
    ready_traffic,ready_orders={},{}
    def notify(queue,names):
        with wake_lock:
            for name in sorted(names):
                queue[name]=None
    def priority_peer():
        with wake_lock:
            for queue in (ready_traffic,ready_orders):
                if queue:
                    first=next(iter(queue))
                    del queue[first]
                    return first
    def exchange(n):
        peer = peers[n]
        peer.advance()
        started = time.perf_counter_ns()
        msg = peer.query(service.query(n))
        before=service.recovery_heads() if event_delivery else set()
        envelopes = service.observe(n, msg, started)
        if event_delivery:
            notify(ready_traffic,{name for _,name,_ in service.recovery_heads()-before})
            if activation_wake:
                notify(ready_orders,service.activated_peers(started,n))
        for e in envelopes:
            c = e['command']
            sent = time.perf_counter_ns()
            accepted=peer.accept(e)
            received=time.perf_counter_ns()
            if event_delivery and accepted and c['op']=='hold_position':
                notify(ready_traffic,[n])
            with service.lock:
                service.core.published(c)
            outputs.append(dict(job=c['job'], robot=n, op=c['op'], command=c['command_id'], output_ns=sent,receive_ns=received if accepted else None))
        callbacks.append(dict(robot=n, begin_ns=started, end_ns=time.perf_counter_ns()))
    def order(key, n, goal):
        body = dict(id=key,type='move',goal=goal)
        if n:
            body['robot'] = n
        result=service.request(body,time.perf_counter_ns())
        if event_delivery:
            notify(ready_orders,service.business_targets(result))
        return result
    def submit():
        try:
            for i in range(5,101):
                order(f'background-{i}', None, f'DROP_{i}')
                if intensity:
                    time.sleep(intensity)
        except Exception as exc:
            failures.append(repr(exc))
    thread = None
    try:
        for n in peers:
            exchange(n)
        for n in ('v_1','v_2'):
            exchange(n)
        order('swap-a','v_1','B')
        exchange('v_1')
        if resources:
            service.request(dict(id='charge', type='charge', robot='v_4', goal='CP_TEST'))
            service.request(dict(id='transfer', type='transport',robot='v_3',pickup='C',dropoff='D'))
            service.request(dict(id='transfer',operation='confirm_stock',station='C'))
        thread = threading.Thread(target=submit)
        thread.start()
        order('swap-b','v_2','A')
        until = time.monotonic()+(100 if resources else 30)
        index = 5
        cycle_finished = None
        while time.monotonic() < until:
            for peer in peers.values():
                if peer.state['active']:
                    peer.advance()
            for n in ('v_1','v_2',*(('v_3','v_4') if resources else ()),*(f'v_{5+(index-5+j)%96}' for j in range(8))):
                if event_delivery:
                    priority=priority_peer()
                    if priority and priority!=n:
                        exchange(priority)
                exchange(n)
            index = 5 + (index-5+8)%96
            if not thread.is_alive() and all(service.fleet.jobs[k].state=='DONE' for k in ('swap-a','swap-b')):
                cycle_finished = cycle_finished or time.monotonic()
                if time.monotonic()-cycle_finished >= 6. and (not resources or all(j.state=='DONE' for j in service.fleet.jobs.values())):
                    break
            time.sleep(.012)
        thread.join()
        events = [e for e in service.fleet.events if e['event'] in ('traffic_cycle','physical_wait_changed','grant_wait','grant_committed','traffic_recovery_plan')]
        jobs = {k:dict(state=j.state,robot=j.robot,reason=j.reason or j.admission) for k,j in service.fleet.jobs.items()}
        result = dict(vehicles=len(peers),dds_sessions=0, interval_s=intensity, event_delivery=event_delivery,activation_wake=activation_wake,
                      swaps_done=all(jobs[k]['state']=='DONE' for k in ('swap-a','swap-b')),
                      worker_errors=failures,callbacks=callbacks, outputs=outputs,events=events,jobs=jobs)
        (path/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
        return result['swaps_done'] and not failures
    finally:
        if thread:
            thread.join()
        service.close()
        for p in peers.values():
            p.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--interval',type=float,default=0.)
    parser.add_argument('--event-delivery',action='store_true',help='also service real committed-order and traffic wakeups, with ordinary callbacks interleaved')
    parser.add_argument('--activation-wake',action='store_true',help='also prompt peers activated on another callback')
    parser.add_argument('--resources', action='store_true')
    opts = parser.parse_args()
    if opts.activation_wake and not opts.event_delivery:
        parser.error('--activation-wake requires --event-delivery')
    raise SystemExit(not exercise(opts.directory, opts.interval, opts.event_delivery, opts.activation_wake, opts.resources))

