"""Candidate-only station adapters. All mutations occur inside CandidateDispatch.apply."""
from math import dist
import time

from warehouse_sim.energy import EnergyModel
from warehouse_sim.route_graph import RouteError
from warehouse_sim.traffic_authority import Passage
from warehouse_sim.vehicle_contract import check_charging_receipt


def configure(service, config):
    f = service.fleet
    if service.graph.workcells:
        if str(service.version) != service.graph.map_version:
            raise ValueError('profile map version mismatch')
        for cell in service.graph.workcells.values():
            if service.authority.model not in cell.models or service.authority.pallet != cell.pallet:
                raise ValueError('workcell geometry differs from vehicle')
            for path in cell.paths:
                pos = service.graph.stations[path[0]]
                service.authority.passage(path, [pos['pos']['x'],pos['pos']['y'],pos['dir']], True)
        for r in f.robots.values():
            r.model = service.authority.model
    f.charge_exits = config.get('charge_exits', {})
    if not f.charge_exits:
        return
    f.energy = EnergyModel(**config.get('battery', {}))
    profiles = {}
    for bay, exit_node in f.charge_exits.items():
        if (bay not in service.stops or not bay.startswith('CP_') or exit_node not in service.stops
                or not exit_node.startswith('PP_') or (bay, exit_node) not in f.graph.edges):
            raise ValueError('charger needs a directed, authorized parking exit')
        p, q = [f.graph.stations[x]['pos'] for x in (bay,exit_node)]
        if dist((p['x'],p['y']),(q['x'],q['y'])) < 5.:
            raise ValueError('exit does not clear charger footprint')
        opt = dict(config.get('chargers', {}).get(bay, {}))
        opt.setdefault('charge_rate',f.energy.power_kw/(3600*f.energy.capacity_kwh))
        opt['min_arrival_soc'] = max(f.energy.reserve,opt.get('min_arrival_soc',0.))
        profiles[bay] = opt
    f.configure_charger_profiles(profiles)
    f.configure_workload_charging(config.get('workload_charging', {'station_groups':{}}))
    f.predictive_charging = f.joint_charging = True
    f.charge_homes = service.homes
    f.regional_parking = config.get('regional_parking') is True


def workcell_passage(service, name, job, closed):
    """Hold the union of loaded sweeps while the stop-to-stop controller changes gears."""
    v = service.vehicles[name]
    cell = service.graph.workcells[job.workcell['station']]
    phase = job.workcell['phase']
    pickup = job.index == 0
    auth = service.authority
    legs = []
    for path in cell.paths:
        if not closed.isdisjoint(zip(path,path[1:])):
            raise RouteError('closed workcell lane')
        p = service.graph.stations[path[0]]
        pose = [p['pos']['x'],p['pos']['y'],p['dir']]
        legs.append(auth.passage(path, pose, True))
    envelope = set().union(*(leg.cells for leg in legs))
    resources = frozenset().union(*(leg.resources for leg in legs))
    if cell.adapter == 'action':
        if not cell.matches(service.graph,cell.approach,v['pose']):
            raise RouteError('action start mismatch')
        nodes = (cell.approach, *(n for path in cell.paths for n in path[1:]))
        points = [v['pose'], *(point for leg in legs for point in leg.points)]
        return Passage(nodes, points, envelope, resources, envelope, sum(x.distance for x in legs), False)
    path = (cell.station,) if phase == 'handling' else cell.nodes(phase)
    if path[0] != v['station']:
        raise RouteError('out of sequence workcell step')
    part = auth.passage(path,v['pose'],job.loaded,pickup and phase=='handling')
    part.cells.update(envelope)
    part.resources |= resources
    return part


def complete_action(service, name, job, sample):
    cell = service.graph.workcells[job.workcell['station']]
    booking = service.fleet.workstations[cell.station]
    if booking['job'] != job.id or booking['robot'] != name:
        raise ValueError('wrong station owner')
    job.loaded = job.index == 0
    service.core.traffic['cargo'][job.id] = name if job.loaded else cell.station
    service.event('pickup_confirmed' if job.loaded else 'dropoff_confirmed', name, task_id=job.id, station=cell.station)
    service.event('workstation_released', name, task_id=job.id, station=cell.station, pose=sample.pose)
    del service.fleet.workstations[cell.station]
    job.workcell = {}
    if job.loaded:
        job.index = 1
        job.state = 'NEXT_LEG'
    else:
        service.fleet.finish(job)


def begin_session(service, name, job):
    v = service.vehicles[name]
    f = service.fleet
    bay = job.goals[0]
    if f.chargers.get(bay) != name or v['station'] != bay:
        raise ValueError('charger ownership mismatch')
    upcoming = [j for j in f.jobs.values() if j.state=='QUEUED' and j.kind in ('move','standby','transport')
                and (j.next_robot or j.requested_robot) in (name,None)]
    burn = 0.
    for following in upcoming[:4]:
        try:
            distance = f.dispatch_distance(f.charge_exits[bay], f.remaining_stops(following)[0])
            burn = max(burn,f.energy.burn(empty=distance,lifts=2 if following.kind=='transport' else 0))
        except ValueError:
            continue
    target = f.energy.target(burn,job.charge_trigger in ('idle_topup','workload_topup'),bool(upcoming))
    v['charge'] = dict(bay=bay, job=job.id, target=max(target,f.robots[name].soc),
                       step='dock', last_soc=f.robots[name].soc, at=service.clock())
    advance_session(service,name,job)


def advance_session(service, name, job, receipt=None, *, arrived=False):
    f, v = service.fleet, service.vehicles[name]
    session = v['charge']
    bay, target = session['bay'], session['target']
    if arrived:
        step = session['step']
        session.update(at=service.clock(), last_soc=f.robots[name].soc)
        if step == 'depart':
            service.event('charger_cleared',name,task_id=job.id,station=bay,pose=v['pose'])
            v.pop('charge')
            v['intent'] = None
            f.finish(job)
            return
        service.event('charger_feedback',name,task_id=job.id,station=bay,step=step,
                      soc=session['last_soc'], power_kw=receipt['power_kw'], locked=receipt['locked'],
                      charging=receipt['charging'], source='virtual_candidate')
        reached = session['last_soc'] >= target
        session['step'] = {'dock':'start', 'start':'stop' if reached else 'supply',
                           'supply':'stop' if reached else 'supply','stop':'unlock','unlock':'depart'}[step]
    step = session['step']
    f.serial += 1
    job.execution_id = f'{job.id}:energy:{f.serial}'
    v['intent'] = dict(robot=name,task_id=job.execution_id,goal=f.charge_exits[bay] if step=='depart' else bay,
                       charge_step=step, bay=bay, target_soc=target)
    v['intent_ns'] = time.perf_counter_ns()


def expired(service, session):
    # One observation interval per acknowledged BMS increment, never a whole-session limit.
    return service.clock()-session['at'] > service.charge_timeout[session['step']]


def station_feedback(service, name, grant, msg, sample, job):
    step = grant.get('charge_step')
    if step:
        s = service.vehicles[name]['charge']
        if (step != s['step'] or s['job'] != job.id or service.fleet.chargers.get(s['bay']) != name
                or expired(service,s)):
            return False
        if step == 'depart':
            bay = service.graph.stations[s['bay']]['pos']
            return (grant['end'] == service.fleet.charge_exits[s['bay']]
                    and dist(sample.pose[:2],(bay['x'],bay['y'])) >= 4.9)
        receipt = msg.get('device')
        if not check_charging_receipt(grant,receipt,sample.soc,s['last_soc']):
            return False
        if step=='supply':
            seconds = receipt.get('model_seconds')
            if type(seconds) not in (int,float) or not 0 < seconds <= 86400:
                return False
            energy = service.fleet.energy
            possible = receipt['power_kw']*seconds/(3600*energy.capacity_kwh)
            return sample.soc <= s['last_soc']+possible+1e-6
        return True
    if not job.workcell or grant['op'] not in ('handling','workcell_action'):
        return True
    cell = service.graph.workcells[job.workcell['station']]
    result = msg.get('handling_result')
    return (isinstance(result,dict) and result.get('parent')==job.workcell['parent']
            and result.get('grant_id') == grant['grant_id'] and result.get('station') == cell.station
            and result.get('cargo_id')==job.id and cell.confirmed(result,grant['action'])
            and (grant['op'] != 'workcell_action' or cell.cleared(service.graph,sample.pose)))
