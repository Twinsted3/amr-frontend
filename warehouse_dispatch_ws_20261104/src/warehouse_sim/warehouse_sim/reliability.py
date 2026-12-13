"""Authority-side recovery for isolated virtual sessions, inside the Journal transaction."""
import math
import shutil
import sqlite3
import time
import uuid

OPERATIONS = {'isolate', 'restore_auto', 'take_manual', 'transfer', 'handoff', 'recheck'}


def audit_fields(data):
    fields = {}
    for key in ('operator', 'reason', 'evidence'):
        value = data.get(key)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 256:
            raise ValueError('operator, reason and evidence required')
        fields[key] = value.strip()
    return fields


def retired(s, name):
    v = s.vehicles[name]
    return (s.fresh(name) and v.get('phase') == 'idle' and not v['grant']
            and not any(v.get(k) for k in ('charge','cell_hold','cancel','station_hold','switch','ticket_inventory'))
            and not s.group_for(name))


def act(s, data):
    op, name = data['operation'], data.get('robot')
    f, t = s.fleet, s.core.traffic
    if name not in s.homes or (s.core.fenced and op!='recheck'):
        raise ValueError('registered vehicle and reconciled authority required')
    proof = audit_fields(data)
    r, v = f.robots[name], s.vehicles[name]
    j = f.jobs.get(data.get('id'))
    result = op
    if op == 'recheck':
        # Reopen the observation interval only. Never change physical facts or reissue an action.
        g = v.get('grant')
        if (not j or j.id != r.job or not (j.workcell or v.get('charge'))
                or (g or {}).get('grant_id') != data.get('grant_id')
                or s.clock()-s.heard.get(name,-math.inf) > s.freshness):
            raise ValueError('current station operation and responding peer required')
        if j.workcell:
            j.workcell['started'] = s.clock()
        if v.get('charge'):
            v['charge']['at'] = s.clock()
        s.hold(name,'waiting for current receipt')
        result = 'awaiting_evidence'
    elif op == 'isolate':
        if v.get('switch'):
            raise ValueError('control switch pending')
        v['isolated'] = True
        if r.job:
            v['pause_job'] = r.job
        s.hold(name,'isolated by operator')
    elif op=='restore_auto' and v.get('isolated') and v.get('owner','auto')=='auto':
        if (v.get('grant') or v.get('switch') or s.clock()-v.get('verified_at',-math.inf)>s.freshness):
            raise ValueError('reconcile the current execution and verified stop first')
        v.pop('isolated')
        s.hold(name,'waiting for fresh auto confirmation')
        result='awaiting_auto'
    elif op in ('take_manual','restore_auto'):
        manual = v.get('owner') == 'manual'
        if v.get('switch') or r.job or v.get('loaded') or v.get('grant') or v.get('charge') or v.get('cell_hold') or v.get('station_hold'):
            raise ValueError('control transfer requires an empty stationary vehicle without reservations')
        if any(j.promise and j.next_robot == name for j in f.jobs.values()):
            raise ValueError('withdraw business orders first')
        if (manual or v.get('isolated')):
            if op != 'restore_auto' or s.clock()-v.get('verified_at',-math.inf) > s.freshness:
                raise ValueError('await current stop, safety and load confirmation')
        elif op != 'take_manual' or not retired(s,name):
            raise ValueError('control source has not exited')
        v['switch'] = dict(id=uuid.uuid4().hex, step='exit', target='manual' if op=='take_manual' else 'auto')
        s.hold(name,'waiting for source exit')
        result = 'exit_requested'
    else:
        if not j or j.kind != 'transport' or j.handoff.get('phase') in ('to_bay','clearing'):
            raise ValueError('eligible transport required')
        owner = t['cargo'].get(j.id)
        if j.state == 'QUEUED' and op == 'transfer':
            if (j.next_robot or j.requested_robot) != name or owner != j.goals[0]:
                raise ValueError('reserved vehicle and confirmed source required')
            if j.promise:
                if j.promise['state']=='withdrawing' and not j.promise.get('transfer'):
                    raise ValueError('cancellation in progress')
                j.promise.update(state='withdrawing',transfer=True)
                result = 'withdrawal_requested'
            else:
                f.release_next(j,'transfer before activation')
                j.requested_robot, j.transfer_from = None, name
        else:
            if (j.robot != name or r.job != j.id or not retired(s,name)
                    or not v.get('paused_at_stop') or v.get('pause_job')!=j.id
                    or j.state not in ('EXECUTING','HANDLING','NEXT_LEG')
                    or any(k.promise and k.next_robot==name for k in f.jobs.values())):
                raise ValueError('pause at a retired boundary and withdraw all future orders first')
            if j.workcell and j.workcell['phase'] != 'approach':
                raise ValueError('finish station sequence and prove clearance first')
            if op == 'transfer':
                if j.loaded or v.get('loaded') or j.index or owner != j.goals[0]:
                    raise ValueError('transfer requires empty vehicle and cargo at source')
                if v['station']==owner and owner in f.workstations:
                    f.workstations[owner]['phase']='departing'
                f.release_job(j)
                f.transfer_pre_pickup(j)
                j.promise = {}
                v.update(intent=None, blockers=[], physical_blockers=[], waiting_for=None)
            else:
                bay, clear = data.get('bay'),data.get('clearance')
                if (not j.loaded or not v.get('loaded') or owner != name or j.index!=1 or
                        len(set([bay,clear,*j.goals]))!=4 or not {bay,clear} <= s.stops
                        or any(k in f.workstations or k in f.destinations or k in f.charge_exits
                               or k in s.graph.workcells or k in t['cargo'].values() for k in (bay,clear))):
                    raise ValueError('verified load and two free distinct transfer stops required')
                s.authority.stops.validate_destinations([bay,clear])
                if math.dist(*(tuple(s.graph.stations[k]['pos'][d] for d in ('x','y')) for k in (bay,clear))) < 5:
                    raise ValueError('clearance too close')
                for a,b in ((v['station'],bay),(bay,clear),(bay,j.goals[1])):
                    f.dispatch_distance(a,b)
                # Pausing during the last loaded segment can leave a handling booking
                # at the original destination. Keep it until the former truck really leaves.
                old = f.workstations.get(v['station'])
                if (v['station']==j.goals[1] and old and old['job']==j.id and old['robot']==name
                        and old['phase']=='handling' and not j.workcell):
                    old['phase']='departing'
                j.workcell = {}
                v['intent'] = f.begin_loaded_handoff(j,bay,clear)
                result = 'to_bay'
            v.pop('pause_job',None)
            v.pop('paused_at_stop',None)
        s.last_plan = -math.inf
    s.event('operator_action',name,operation=op,task_id=data.get('id'),result=result,**proof)
    return dict(id=data.get('id') or name,state=result,robot=name), [], []


def control(s, name, sample, msg):
    v = s.vehicles[name]
    switch = v.get('switch')
    if not (switch or v.get('isolated') or v.get('owner')=='manual'):
        return False
    if v.get('isolated') and not switch and v.get('owner','auto')=='auto':
        # Run the ordinary identity, cargo, device and clearance checks even while isolated.
        v.pop('verified_at',None)
        return False
    pos = s.graph.stations[v['station']]['pos']
    ok = (sample.localization_valid and sample.cargo_verified and not sample.cargo_id
          and msg.get('executed_generation')==v['generation'] and not v.get('loaded') and not v['grant'] and msg.get('phase')=='idle'
          and sample.stopped and not sample.active_command_id and not sample.active_grant_id
          and msg.get('safety')=='ready' and msg.get('fault') is False and not msg.get('orders')
          and math.dist(sample.pose[:2],(pos['x'],pos['y']))<=.05 and v['pose']
          and abs(math.remainder(sample.pose[2]-v['pose'][2],math.tau))<=.01)
    v.pop('verified_at',None)
    if ok and switch and msg.get('control_ack')==switch['id']:
        expected = 'none' if switch['step']=='exit' else switch['target']
        if msg.get('control')==expected:
            v['owner'] = expected
            s.event('source_confirmed',name,owner=expected,change=switch['id'])
            if expected == 'none':
                switch['step']='acquire'
            else:
                v.pop('switch')
                if expected=='auto':
                    v.pop('isolated',None)
                    return False
    s.hold(name,'isolated or control transfer')
    if ok and not v.get('switch') and msg.get('control')==v.get('owner','auto'):
        v['verified_at']=s.clock()
    v['bounded'] = bool(ok)
    return True


def peer_control(peer, request):
    state = peer.state
    if state.get('active') or state.get('orders') or state.get('cargo_id') or state.get('station_hold'):
        return
    if request['step']=='exit':
        state.update(control='none',control_ack=request['id'])
    elif (request['step']=='acquire' and state.get('control')=='none'
          and state.get('control_ack')==request['id'] and request['target'] in ('auto','manual')):
        state['control']=request['target']
    else:
        return
    peer.store.save_metadata({'model':state})


def diagnostics(s):
    now, journal = s.clock(), s.core.journal
    def age(n):
        return round(max(0,now-s.heard[n]),3) if n in s.heard else None
    protected = {}
    for n,v in s.vehicles.items():
        if v['pose'] is not None and (not s.fresh(n) or v['grant'] or v.get('cell_hold')):
            cells, resources = s.occupied(n)
            protected[n]=dict(cells=len(cells), resources=sorted(resources),
                              stops=(v['grant'] or {}).get('nodes',[v['station']]))
    backlog = {j.id:round(now-j.created,2) for j in s.fleet.jobs.values()
               if j.state not in ('DONE','CANCELLED') and (now-j.created>60 or j.state in ('FAILED','RECONCILING'))}
    try:
        outbox = dict(journal.db.execute('SELECT status,count(*) FROM commands GROUP BY status'))
        free = shutil.disk_usage(journal.path.parent).free
        db_bytes = sum(p.stat().st_size for p in (journal.path,journal.path.with_name(journal.path.name+'-wal')) if p.exists())
    except (OSError, sqlite3.Error):
        free = db_bytes = outbox = None
    return dict(age_s={n:age(n) for n in s.homes},protected=protected,backlog_s=backlog,
                queue=sum(j.state=='QUEUED' for j in s.fleet.jobs.values()),outbox=outbox,
                storage_free=free,db_bytes=db_bytes,server_cpu_s=time.process_time(),
                grants=sum(bool(v['grant']) for v in s.vehicles.values()))
