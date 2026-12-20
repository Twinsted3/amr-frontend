"""Quiescent same-frame cutovers. State and transition receipts live in CandidateDispatch."""
import json
import math
import time
import uuid
from types import SimpleNamespace

from warehouse_sim import reliability, station_contract
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.traffic_authority import TrafficAuthority


def build(config, spec):
    from warehouse_sim.fleet_execution import candidate_graph
    cfg = dict(config, map_version=spec['version'], chargers=spec['chargers'])
    doc = spec['document']
    graph = candidate_graph(cfg, doc)
    if not set(cfg['stops']) <= graph.stations.keys():
        raise ValueError('missing holding point')
    auth = TrafficAuthority(graph,cfg)
    preview = SimpleNamespace(graph=graph,authority=auth,version=spec['version'],homes=cfg['vehicles'],
                              fleet=Fleet(graph,cfg['vehicles'],feedback_handling=True),stops=set(cfg['stops']))
    station_contract.configure(preview,cfg)
    return preview


def install(s, spec):
    preview = build(s.config,spec)
    s.graph = s.fleet.graph = preview.graph
    s.authority, s.version = preview.authority, preview.version
    s.fleet.charger_profiles = preview.fleet.charger_profiles
    s.fleet.charger_observations.clear()
    s.fleet.set_dispatch_closures(s.authority.closed | set(map(tuple,s.core.traffic.get('closures',[]))))
    s.occupancy_cache.clear()
    s.challenges.clear()
    s.renew_until.clear()
    s.last_plan = -math.inf
    if s.plan_worker:
        from warehouse_sim.plan_worker import PlanWorker
        s.plan_worker.close()
        s.plan_worker = PlanWorker(s.graph)


def active(s):
    return s.core.traffic.get('map_active',s.base_map)


def frame(doc):
    return {k:({a:b for a,b in v.items() if a!='version'} if k=='header' else v)
            for k,v in doc.items() if k not in ('advancedPointList','advancedCurveList')}


def validate(s,spec):
    old, doc = active(s)['document'], spec['document']
    if frame(old)!=frame(doc) or old['header']['mapName']!=doc['header']['mapName']:
        raise ValueError('only the same scene and frame may be edited online')
    if len(json.dumps(spec,allow_nan=False))>110000:
        raise ValueError('map exceeds the candidate transport budget')
    if not set(spec['chargers'])<=s.fleet.charge_exits.keys():
        raise ValueError('unknown charger profile')
    candidate = build(s.config,spec)
    graph, auth = candidate.graph, candidate.authority
    if set(graph.workcells)!=set(s.graph.workcells):
        raise ValueError('missing or changed station identity')
    if len(doc['advancedPointList'])!=len(graph.stations):
        raise ValueError('duplicate stations')
    for key,point in s.graph.stations.items():
        other = graph.stations.get(key)
        if not other and key not in s.stops and key not in s.graph.workcells:
            continue
        if not other or any(point.get(k)!=other.get(k) for k in ('pos','dir','className')):
            raise ValueError('station removed or moved')
    closed = set(map(tuple,s.core.traffic.get('closures',[])))
    if not closed <= graph.edges.keys():
        raise ValueError('cannot silently remove a road restriction')
    for owner in s.core.traffic['cargo'].values():
        if owner is not None and owner not in graph.stations:
            raise ValueError('unresolved inventory')
    candidate.fleet.set_dispatch_closures(auth.closed | closed)
    if s.fleet.charge_exits:
        # Do not strand vehicles or make previously serviceable destinations lose all compatible energy exits.
        models = {}
        for robot in s.fleet.robots.values():
            models.setdefault((robot.model,tuple(sorted(robot.performance.items()))),robot)
        for robot in models.values():
            for stop in s.stops:
                before = s.fleet.charger_escape(stop,robot=robot,now=s.clock())[0]
                after = candidate.fleet.charger_escape(stop,robot=robot,now=s.clock())[0]
                if math.isfinite(before) and not math.isfinite(after):
                    raise ValueError('candidate loses compatible charging access at '+stop)
    for v in s.vehicles.values():
        if v['station'] in s.fleet.charge_exits:
            raise ValueError('clear the charging bay first')
        start = v['station']
        # Preserve every formerly reachable destination for this pose, including directed dead ends.
        for goal in s.stops:
            for loaded in (False,True):
                try:
                    s.authority.routes(start,goal,v['pose'][2],loaded,s.authority.closed|closed)
                except ValueError:
                    continue
                auth.routes(start,goal,v['pose'][2],loaded,auth.closed|closed)
    return candidate


def request(s,data):
    t, op = s.core.traffic, data['operation']
    proof = reliability.audit_fields(data)
    if type(data.get('expected')) is not int or data['expected']!=s.version:
        raise ValueError('refresh the current version')
    if t.get('map_tx'):
        if op!='map_rollback':
            raise ValueError('cutover already frozen')
        return rollback(s,'operator requested rollback',proof)
    if s.core.fenced or s.fleet.dispatch_paused or s.fleet.chargers or s.fleet.workstations or s.fleet.destinations or (
            any(j.state not in ('DONE','CANCELLED') or j.next_robot for j in s.fleet.jobs.values())
            or any(not reliability.retired(s,n) or s.fleet.robots[n].job or s.vehicles[n].get('loaded')
                   or s.vehicles[n].get('intent') or s.fleet.robots[n].blocked for n in s.homes)):
        raise ValueError('all sessions must be idle and reconciled, with no ticket, cargo, holds or grants')
    if op=='map_save':
        version = data.get('version')
        if type(version) is not int or version<=t.get('highest_map',s.version):
            raise ValueError('a new positive version is required')
        spec = dict(document=data['document'],version=version,chargers=data.get('chargers',active(s)['chargers']))
        if str(version)!=str(spec['document']['header'].get('version')):
            raise ValueError('document version must match')
        validate(s,spec)
        t['map_saved']=spec
        t['highest_map']=version
        s.event('map_saved',None,version=version,**proof)
        return dict(id=version,state='saved'),[],[]
    target = t.get('map_previous' if op=='map_rollback' else 'map_saved')
    if not target or target['version']!=data.get('version') or target['version']==s.version:
        raise ValueError('no matching saved map')
    validate(s,target)
    seq = t.get('map_seq',0)+1
    t['map_seq']=seq
    t['map_tx'] = dict(id=uuid.uuid4().hex,seq=seq,phase='preload',target=target,
                       receipts={},since=time.time(),operation=op)
    s.event('map_frozen',None,version=target['version'],sequence=seq,operation=op,**proof)
    return dict(id=seq,state='preload'),[],[]


def rollback(s,reason,proof=None):
    tx = s.core.traffic['map_tx']
    tx.update(phase='rollback',receipts={},since=time.time(),reason=reason)
    s.event('map_rollback',None,sequence=tx['seq'],reason_detail=reason,**(proof or {}))
    return dict(id=tx['seq'],state='rollback'),[],[]


def query(s):
    tx = s.core.traffic.get('map_tx')
    if not tx:
        return None
    if tx['phase']!='rollback' and time.time()-tx['since']>15:
        s.core.apply(lambda:rollback(s,'confirmation timeout'))
    return dict(id=tx['id'],seq=tx['seq'],phase=tx['phase'],
                spec=active(s) if tx['phase']=='rollback' else tx['target'])


def receive(s,name,msg):
    t = s.core.traffic
    tx = t['map_tx']
    ack = msg.get('map_ack') or {}
    phase = tx['phase']
    if ack.get('id')!=tx['id'] or ack.get('phase')!=phase:
        return None,[],[]
    expected = tx['target']['version'] if phase=='activate' else s.version
    v = s.vehicles[name]
    pose = msg.get('pose')
    valid = (ack.get('ok') is True and type(msg.get('map_version')) is int and msg['map_version']==expected
             and msg.get('map_name')==s.map_name and msg.get('localized') is True and msg.get('stopped') is True
             and msg.get('safety')=='ready' and msg.get('control')=='auto' and msg.get('fault') is False
             and msg.get('phase')=='idle' and msg.get('executed_generation')==v['generation']
             and msg.get('cargo_known') is True and msg.get('cargo_id') is None
             and not any(msg.get(k) for k in ('command_id','grant_id','orders','station_hold'))
             and isinstance(pose,list) and len(pose)==3 and math.dist(pose[:2],v['pose'][:2])<=.05
             and abs(math.remainder(pose[2]-v['pose'][2],math.tau))<=.01)
    if not valid:
        tx['receipts'].pop(name,None)
        s.event('map_rejected',name,phase=phase,sequence=tx['seq'])
        if phase!='rollback':
            rollback(s,'peer rejected or unsafe: '+name)
        return None,[],[]
    if name not in tx['receipts']:
        s.event('map_confirmed',name,phase=phase,sequence=tx['seq'],version=expected,boot=v['boot'])
    tx['receipts'][name] = dict(boot=v['boot'],at=time.time())
    if set(tx['receipts'])!=set(s.homes) or any(not 0<=time.time()-r['at']<=s.freshness for r in tx['receipts'].values()):
        return None,[],[]
    if phase=='preload':
        tx.update(phase='activate',receipts={},since=time.time())
        s.event('map_activation_barrier',None,sequence=tx['seq'])
    else:
        if phase=='activate':
            t['map_previous']=active(s)
            t['map_active']=tx['target']
            t.pop('map_saved',None)
        s.event('map_committed' if phase=='activate' else 'map_reverted',None,sequence=tx['seq'],version=expected)
        t.pop('map_tx')
        s.core.fenced = True
        s.fleet.dispatch_paused = True
        for other in s.vehicles.values():
            other.update(safe=False,bounded=False,reason='post-cutover reconciliation')
    return None,[],[]


def peer_apply(peer,action):
    stage = action['phase']
    order = [action['seq'],{'preload':0,'activate':1,'rollback':2}[stage]]
    state = peer.state
    ack = dict(id=action['id'],phase=stage,ok=False)
    if (order < state.get('map_order',[0,0]) or state.get('active') or state.get('orders')
            or state.get('cargo_id') or state.get('station_hold') or state.get('control','auto')!='auto'):
        return ack
    spec = action['spec']
    try:
        if frame(spec['document'])!=frame(peer.original):
            return ack
        if stage=='activate' and (state.get('staged_id')!=action['id'] or state.get('staged')!=spec):
            return ack
        build(peer.config,spec)
    except (KeyError,TypeError,ValueError):
        return ack
    state['map_order']=order
    if stage=='preload':
        state.update(staged=spec,staged_id=action['id'])
    else:
        state['running']=spec
        peer.version=spec['version']
        if stage=='rollback':
            state.pop('staged',None)
            state.pop('staged_id',None)
    peer.store.save_metadata({'model':state})
    ack['ok']=True
    return ack


def status(s):
    t = s.core.traffic
    tx = t.get('map_tx',{})
    return dict(phase=tx.get('phase','idle'), sequence=t.get('map_seq',0),
                target=tx.get('target',{}).get('version'), confirmed=sorted(tx.get('receipts',{})),
                reason=tx.get('reason'),saved=t.get('map_saved',{}).get('version'),
                previous=t.get('map_previous',{}).get('version'))
