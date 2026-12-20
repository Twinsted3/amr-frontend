"""Candidate fleet execution service. The Journal transaction owns every execution decision."""
import copy
import hashlib
import json
import math
from pathlib import Path
import re
import threading
import time
import uuid

from warehouse_sim.business_orders import order_command
from warehouse_sim.durable_dispatch import DurableDispatch
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.rolling_plan import PlanWindow, RollingPolicy, queues
from warehouse_sim.web_requests import MAX_BATCH_TASKS
from warehouse_sim.route_graph import RouteGraph, RouteError
from warehouse_sim.traffic_authority import TrafficAuthority, VIRTUAL_RADIUS_M
from warehouse_sim.traffic_policy import wait_cycles
from warehouse_sim.cycle_recovery import CycleVehicle, plan_cycle
from warehouse_sim import station_contract, reliability, candidate_map
from warehouse_sim.vehicle_contract import (AuthorizedMotion, ExecutionRef, HandlingCommand, SegmentArrival,
                                            StopRequest, VehicleIdentity, VehicleTelemetry, identifier, number)
from warehouse_sim import task_trace as trace


def uid():
    return uuid.uuid4().hex


def pose_at(graph, station):
    point = graph.stations[station]
    return [point['pos']['x'], point['pos']['y'], point.get('dir', 0.)]


def candidate_graph(config, document):
    """The virtual profile declares a rectangular, obstacle-free test floor in SMAP coordinates."""
    bounds = config['virtual_free_space_m']
    if not isinstance(bounds, list) or len(bounds) != 4:
        raise ValueError('virtual free space requires xmin, ymin, xmax, ymax in metres')
    for value in bounds:
        number(value, 'virtual floor boundary')
    xmin, ymin, xmax, ymax = bounds
    def inside(x, y):
        return xmin + VIRTUAL_RADIUS_M <= x <= xmax - VIRTUAL_RADIUS_M and ymin + VIRTUAL_RADIUS_M <= y <= ymax - VIRTUAL_RADIUS_M
    if not all(inside(p['pos']['x'], p['pos']['y']) for p in document['advancedPointList']):
        raise ValueError('holding footprint extends outside the candidate floor')
    return RouteGraph(document=document, clearance=inside, legacy_traffic=True)


class CandidateDispatch(DurableDispatch):
    def __init__(self, fleet, path, name, initial, now):
        self.initial = initial
        self.clock = now
        super().__init__(fleet, path, name, threaded=True, now=now())

    def checkpoint(self, *args, **kwargs):
        if not self.traffic:
            self.traffic = self.initial
        super().checkpoint(*args, **kwargs)

    def state(self, *, for_storage=False):
        result = super().state(for_storage=for_storage)
        result['monotonic'] = self.clock()
        return result

    def restore(self, saved, now):
        if saved.get('traffic', {}).get('configuration') != self.initial['configuration']:
            raise ValueError('candidate map, roster or holding points changed; reconcile before use')
        super().restore(saved, now)
        offset = now - saved['monotonic'] - max(0., time.time()-saved['wall'])
        for vehicle in self.traffic['vehicles'].values():
            if vehicle.get('grant') and 'issued' in vehicle['grant']:
                vehicle['grant']['issued'] += offset
            if vehicle.get('charge'):
                vehicle['charge']['at'] += offset
        legacy = self.traffic.pop('recovery', None)
        if legacy:
            self.traffic.setdefault('recoveries', {})[legacy['id']] = legacy
        for v in self.traffic['vehicles'].values():
            v.pop('verified_at',None)
            v.update(safe=False, forecast=None, blockers=[], waiting_for=None)
            v.pop('wait_since', None)
            v.pop('expected_clear', None)
        for incident in self.traffic.get('wait_events', {}).values():
            incident.pop('retry', None)


class FleetExecution:
    freshness = 1.0
    lease = 2.0

    def __init__(self, config_path, journal, clock=time.monotonic):
        config_path = Path(config_path)
        config = json.loads(config_path.read_text(encoding='utf-8'))
        document = json.loads((config_path.parent / config['smap']).read_text(encoding='utf-8-sig'))
        self.charge_timeout = {'dock':60., 'start':60., 'stop':60., 'supply':60., 'unlock':60., 'depart':120.}
        for key, seconds in config.get('charge_timeout_s',{}).items():
            if key not in self.charge_timeout or type(seconds) not in (int,float) or not 0 < seconds <= 86400:
                raise ValueError('invalid charging step timeout')
            self.charge_timeout[key] = seconds
        self.graph = candidate_graph(config, document)
        self.config = config
        self.base_map = dict(document=document,version=config['map_version'],chargers=config.get('chargers',{}))
        self.homes = config['vehicles']
        if (not self.homes or any(not re.fullmatch(r'v_[a-z0-9_]+', n) for n in self.homes)
                or len(set(self.homes.values())) != len(self.homes)
                or not set(self.homes.values()) <= self.graph.stations.keys()):
            raise ValueError('invalid candidate vehicle roster or homes')
        self.authority = TrafficAuthority(self.graph, config)
        self.search_states = config.get('recovery_max_states', 192)
        if type(self.search_states) is not int or not 0 <= self.search_states <= 192:
            raise ValueError('recovery_max_states must be between 0 and 192')
        self.stops = set(config['stops'])
        if not set(self.homes.values()) <= self.stops <= self.graph.stations.keys():
            raise ValueError('unknown or missing holding point')
        self.map_name = document['header']['mapName']
        self.version = config['map_version']
        if type(self.version) is not int or self.version < 1:
            raise ValueError('map_version must be a positive integer')
        binding = hashlib.sha256(json.dumps([config, document], sort_keys=True).encode()).hexdigest()
        self.clock, self.lock = clock, threading.RLock()
        self.session = uid()
        self.challenges = {}
        self.last_seen = {}
        self.fleet = Fleet(self.graph, self.homes, feedback_handling=True)
        self.fleet.strict_plan = True
        station_contract.configure(self,config)
        self.fleet.rolling_policy = RollingPolicy(**config.get('rolling_plan', {}))
        self.fleet.set_dispatch_closures(self.authority.closed)
        self.last_plan = -math.inf
        self.plan_worker = None
        if len(self.homes) >= 10:
            from warehouse_sim.plan_worker import PlanWorker
            self.plan_worker = PlanWorker(self.graph)
        vehicles = {name: dict(home=home, station=home, pose=None, boot=0, seq=-1, box=None,
                               grant=None, settled=None, intent=None, generation=0, safe=False,
                               reason='awaiting registration') for name, home in self.homes.items()}
        self.core = CandidateDispatch(self.fleet, journal, self.map_name,
                                      dict(configuration=binding, vehicles=vehicles, cargo={}), clock)
        self.heard = {}
        self.rejections = {}
        self.decision_serial = 0
        self.renew_until = {}
        self.occupancy_cache = {}
        if self.core.traffic.get('map_active'):
            candidate_map.install(self,self.core.traffic['map_active'])
        if self.core.traffic.get('map_tx'):
            self.core.apply(lambda:candidate_map.rollback(self,'authority restarted during cutover'))

    @property
    def vehicles(self):
        return self.core.traffic['vehicles']

    def event(self, event, name, **details):
        self.fleet.emit(event, robot=name, wall_ns=time.time_ns(), mono_ns=time.perf_counter_ns(), **details)
        if trace.stream and event in ('physical_wait_changed', 'traffic_cycle', 'traffic_recovery_plan', 'grant_committed',
                                      'order_committed', 'order_received'):
            trace.record(event, robot=name, **details)

    def query(self, name):
        with self.lock:
            nonce = uid()
            self.challenges[name] = nonce, self.clock()
            return dict(op='query', robot=name, map_name=self.map_name, map_version=self.version,
                        map_action=candidate_map.query(self), switch=self.vehicles[name].get('switch'),
                        server=self.session, nonce=nonce, settled=self.vehicles[name]['settled'])

    def fresh(self, name):
        return self.clock() - self.last_seen.get(name, -math.inf) <= self.freshness and self.vehicles[name]['safe'] and not self.vehicles[name].get('isolated')

    def request(self, data, received_ns=None):
        received_ns = received_ns if received_ns is not None else time.perf_counter_ns()
        queued = time.perf_counter_ns()
        with self.lock:
            if trace.stream:
                trace.record('request_lock',start_ns=queued)
            now = self.clock()
            if data.get('operation') in ('map_save','map_apply','map_rollback'):
                result = self.core.apply(lambda:candidate_map.request(self,data))[0]
                self.challenges.clear()
                return result
            if self.core.traffic.get('map_tx'):
                raise ValueError('admission frozen for map reconciliation')
            if data.get('operation') in reliability.OPERATIONS:
                return self.core.apply(lambda:reliability.act(self,data))[0]
            if data.get('operation') == 'renew':
                name = data.get('robot')
                v = self.vehicles.get(name)
                g = v and v['grant']
                if (not g or not self.fresh(name) or v.get('cancel') or v.get('withdrawn') or v.get('renew_id')
                        or g['grant_id'] != data.get('grant_id') or g['boot'] != v['boot']
                        or self.renew_until.get(g['grant_id'], 0) <= now or self.core.fenced):
                    raise ValueError('renewal requires the current live unexpired authority')
                def renew():
                    v['renew_requested'] = g['grant_id']
                    return None, [], []
                self.core.apply(renew)
                return dict(id=g['grant_id'], state='renewal_requested')
            if data.get('operation') == 'set_closures':
                closed = self.authority.edges(data.get('edges'))
                if type(data.get('map_version')) is not int or data['map_version'] != self.version:
                    raise ValueError('closure map version differs')
                def restrict():
                    self.discard_recovery('road restrictions changed')
                    self.core.traffic['closures'] = sorted(closed)
                    self.fleet.set_dispatch_closures(self.authority.closed | closed)
                    for vehicle in self.vehicles.values():
                        grant = vehicle['grant']
                        if grant and not closed.isdisjoint(zip(grant['nodes'], grant['nodes'][1:])):
                            vehicle['withdrawn'] = True
                    self.event('closure_changed', name=None, edges=sorted(closed))
                    return None, [], []
                self.core.apply(restrict)
                return dict(id='closures', state='applied')
            if data.get('operation') == 'confirm_stock':
                job = self.fleet.jobs.get(data.get('id'))
                if not job or job.kind != 'transport' or data.get('station') != job.goals[0]:
                    raise ValueError('stock report must identify the requested cargo and source station')
                def stock():
                    cargo = self.core.traffic['cargo']
                    if cargo.get(job.id) is None and job.state == 'QUEUED':
                        cargo[job.id] = job.goals[0]
                        self.plan([job],now)
                        self.last_plan = -math.inf
                        self.fleet.emit('stock_confirmed', task_id=job.id, station=job.goals[0])
                    elif cargo.get(job.id) != job.goals[0]:
                        raise ValueError('stock report conflicts with existing ownership or task state')
                    return None, [], []
                self.core.apply(stock)
            elif data.get('operation') == 'cancel':
                job = self.fleet.jobs.get(data.get('id'))
                if job is None:
                    raise ValueError('unknown business task')
                def cancel():
                    if job.state in ('DONE', 'CANCELLED', 'FAILED', 'CANCELING'):
                        return None, [], []
                    if job.promise and job.state == 'QUEUED':
                        job.promise['state'] = 'withdrawing'
                        return None, [], []
                    if job.loaded or (job.robot and self.vehicles[job.robot].get('cell_hold')):
                        raise ValueError('protected cargo or workcell requires reconciliation')
                    if job.kind == 'charge' and job.robot:
                        raise ValueError('active charge requires confirmed device stop and unlock')
                    if job.state == 'RECONCILING':
                        raise ValueError('reconcile vehicle before changing execution')
                    if self.group_for(job.robot):
                        self.discard_recovery('member cancelled', job.robot)
                    if job.state=='NEXT_LEG' and job.robot:
                        v = self.vehicles[job.robot]
                        if v['grant'] or not self.fresh(job.robot) or v['phase']!='idle':
                            raise ValueError('await confirmed stop and retired prefix')
                        job.cancel_reason = 'operator requested cancellation'
                        self.finish_cancel(job.robot, job)
                        return None, [], []
                    command = self.fleet.cancel(job.id, now=now)
                    if command:
                        v = self.vehicles[job.robot]
                        v['cancel'] = True
                        self.event('stop_required', job.robot, task_id=job.id)
                    return None, [], []
                self.core.apply(cancel)
            elif data.get('operation') in ('pause','resume') and (
                    (active := self.fleet.jobs.get(data.get('id'))) and active.robot and
                    self.fleet.robots[active.robot].job == active.id):
                job = active
                name, op = job.robot, data['operation']
                v = self.vehicles[name]
                if self.core.fenced or not self.fresh(name) or v.get('cancel') or self.group_for(name):
                    raise ValueError('active adjustment requires reconciled feedback outside joint recovery')
                def boundary():
                    if op=='pause':
                        v['pause_job'] = job.id
                    elif v.get('pause_job')==job.id and v.get('paused_at_stop') and not v['grant'] and v['phase']=='idle':
                        v.pop('pause_job', None)
                        v.pop('paused_at_stop', None)
                    else:
                        raise ValueError('resume requires a verified idle stop and retired prefix')
                    self.event('boundary_'+op, name, task_id=job.id)
                    return None, [], []
                self.core.apply(boundary)
            elif data.get('operation') in ('priority', 'pause', 'resume', 'update'):
                job = self.fleet.jobs.get(data.get('id'))
                if not job or job.state not in ('PAUSED','QUEUED') or job.promise:
                    raise ValueError('operation requires a mutable task without an execution commitment')
                if data['operation'] == 'update':
                    self.validate_order(data.get('task', {}))
                    if job.kind == 'transport' and self.core.traffic['cargo'].get(job.id) is not None:
                        raise ValueError('confirmed cargo must be reconciled before replacement')
                def change():
                    self.fleet.operation(data, now)
                    if data['operation'] == 'update':
                        if job.kind == 'transport':
                            self.core.traffic['cargo'][job.id] = None
                        else:
                            self.core.traffic['cargo'].pop(job.id, None)
                    self.last_plan = -math.inf
                    return None, [], []
                self.core.apply(change)
            elif data.get('operation') == 'submit_batch' or 'operation' not in data:
                batch = 'operation' in data
                items = data.get('tasks') if batch else [data]
                if not isinstance(items,list) or not 1 <= len(items) <= MAX_BATCH_TASKS:
                    raise ValueError('invalid batch size')
                for item in items:
                    self.validate_order(item)
                keys = [item['id'] for item in items]
                if len(keys) != len(set(keys)):
                    raise ValueError('duplicate task in batch')
                def submit():
                    new = []
                    for item in items:
                        exists = item['id'] in self.fleet.jobs
                        j = self.fleet.submit(item, now)
                        if not exists:
                            if j.kind == 'transport':
                                self.core.traffic['cargo'][j.id] = None
                            else:
                                new.append(j)
                    if new:
                        self.plan(new, now)
                    return None, [], []
                self.core.apply(submit, fresh_admission=set(keys)-self.fleet.jobs.keys(), append_candidate=True)
                if trace.stream:
                    trace.record('request_validated', jobs=keys, received_ns=received_ns)
                if batch:
                    return dict(state='accepted', tasks=[self.order_status(k) for k in keys])
                job = self.fleet.jobs[keys[0]]
            else:
                raise ValueError('unknown candidate operation')
            return self.order_status(job.id)

    def recovery_heads(self):
        with self.lock:
            return {(r['id'],r['steps'][0]['robot'],len(r['steps']))
                    for r in self.core.traffic.get('recoveries',{}).values() if r['steps']}

    @staticmethod
    def business_targets(result):
        return {item.get('reserved') or item.get('robot') for item in result.get('tasks',[result])} - {None}

    def activated_peers(self, since_ns, reporter):
        """Ordinary peers with a newly committed intent still awaiting a challenge."""
        with self.lock:
            return {name for name,v in self.vehicles.items() if name != reporter and v.get('intent')
                    and not v['grant'] and v.get('intent_ns',0) >= since_ns}

    def order_status(self, key):
        j = self.fleet.jobs[key]
        return dict(id=key, state=j.state, reserved=j.next_robot, robot=j.robot,
                    plan=j.plan.copy(), commitment=j.promise.get('state'), admission=j.admission.copy())

    def validate_order(self, data):
        if not isinstance(data, dict) or 'operation' in data or data.get('type') not in ('move', 'standby', 'transport','charge'):
            raise ValueError('candidate accepts move, standby, transport and charge')
        if data['type']=='charge':
            r = self.fleet.robots.get(data.get('robot'))
            if not r or data.get('goal') not in self.fleet.charge_exits:
                raise ValueError('charge requires a vehicle and a configured charger exit')
            if data.get('id') not in self.fleet.jobs:
                if not self.fresh(data['robot']) or r.soc is None or r.soc >= self.fleet.release_soc:
                    raise ValueError('charge requires fresh telemetry below release SOC')
                if not self.fleet.charger_compatible(data['goal'],r):
                    raise ValueError('incompatible charger')
        if not {data.get(k) for k in ('pickup', 'dropoff', 'goal') if k in data} <= self.stops:
            raise ValueError('task endpoint must be a configured holding point')
        if set(data.get('requirements', {}).get('via', [])) - self.stops:
            raise ValueError('via must be a holding point')
        self.authority.stops.validate_destinations([data[k] for k in ('goal', 'dropoff', 'pickup') if k in data])
        self.fleet.validate_submission(data)

    def plan(self, jobs, now):
        absent = {n for n in self.homes if not self.fresh(n)}
        jobs = [j for j in jobs if j.state=='QUEUED' and not j.next_robot and j.kind in ('transport','move','standby')]
        if not jobs:
            return
        # A small batch pinned to known vehicles has no fleet-wide candidate search.
        # It can progress while a large speculative match is pending or starting up.
        pinned = len(jobs)<=12 and all(j.requested_robot for j in jobs)
        if self.plan_worker and not pinned and len(jobs)==1:
            j=jobs[0]
            component=self.graph.component[self.fleet.remaining_stops(j)[0]]
            # A disconnected region with a single possible vehicle needs no global CPU round trip.
            pinned=sum(self.graph.component.get(r.station)==component for r in self.fleet.robots.values())==1
        if self.plan_worker and not pinned:
            self.plan_worker.start(self.fleet, jobs, now, absent)
        else:
            self.fleet.reserve_batch_next(jobs, now, absent, budget_s=.025 if self.plan_worker else .1)

    def observe(self, name, msg, received_ns=None):
        queued_ns = time.perf_counter_ns()
        with self.lock:
            acquired_ns = time.perf_counter_ns()
            previous_grant = self.vehicles[name]['grant']
            waiting_before = self.vehicles[name].get('blockers', ())
            self.schedule_ns = self.search_ns = 0
            now = self.clock()
            challenge = self.challenges.get(name)
            if msg.get('robot') != name:
                raise ValueError('vehicle identity differs from subscription')
            if (not challenge or msg.get('nonce') != challenge[0] or now-challenge[1] > self.freshness
                    or msg.get('server') != self.session):
                raise ValueError('expired or replayed query')
            identifier(msg.get('peer_nonce'), 'peer challenge')
            del self.challenges[name]
            def transaction():
                v = self.vehicles[name]
                boot, seq, box = msg.get('boot'), msg.get('seq'), msg.get('box')
                identifier(box, 'execution inbox identity')
                if type(boot) is not int or boot < 1 or boot < v['boot']:
                    raise ValueError('old or invalid vehicle boot')
                if type(seq) is not int or seq < 0 or (boot == v['boot'] and seq <= v['seq']):
                    raise ValueError('non-increasing or invalid vehicle sequence')
                if v['box'] not in (None, box):
                    self.hold(name, 'execution inbox changed')
                    return None, [], []
                self.heard[name] = now
                previous_boot = v['boot']
                v.update(boot=boot, seq=seq, box=box)
                if self.core.traffic.get('map_tx'):
                    return candidate_map.receive(self,name,msg)
                if msg.get('map_name') != self.map_name or type(msg.get('map_version')) is not int or msg['map_version'] != self.version:
                    self.hold(name, 'wrong map version')
                    return None, [], []
                try:
                    sample = VehicleTelemetry(
                        VehicleIdentity(name, self.map_name, str(boot)), seq, msg['pose'], msg['soc'],
                        msg['stopped'], msg['localized'], msg['cargo_known'], msg.get('cargo_id'),
                        msg.get('command_id'), msg.get('grant_id'))
                except (KeyError, TypeError, ValueError, OverflowError):
                    self.hold(name, 'invalid telemetry')
                    return None, [], []
                if reliability.control(self,name,sample,msg):
                    return None, [], []
                if not (sample.localization_valid and sample.cargo_verified and msg.get('control') == 'auto'
                        and msg.get('safety') == 'ready' and msg.get('fault') is False):
                    self.hold(name, 'localization, load, control or safety unknown')
                    # Under the virtual peer contract, a stopped fault cannot extend its reserved corridor.
                    if (sample.stopped and sample.localization_valid and sample.cargo_verified
                            and msg.get('control')=='auto' and v['pose'] and
                            self.authority.parked(sample.pose,bool(sample.cargo_id)) <= self.occupied(name)[0]):
                        v['bounded'] = True
                    return None, [], []
                if previous_boot != boot:
                    self.event('vehicle_boot', name, boot=boot, previous=previous_boot, box=box)
                acks = []
                self.consume(name, msg, sample, acks)
                # A matched, stopped execution can confirm a durable ticket withdrawal
                # even while the motion itself remains interrupted and fully protected.
                if v['safe'] or (v.get('bounded') and msg.get('phase') in ('interrupted','stopped')):
                    self.order_feedback(name, msg, acks)
                if v.get('isolated') and v['safe']:
                    self.hold(name,'isolated by operator')
                    v['bounded'] = True
                    if sample.stopped and not v['grant'] and v['phase']=='idle':
                        v['verified_at'] = now
                if v['safe']:
                    self.last_seen[name] = now
                if all(item['pose'] is not None for item in self.vehicles.values()):
                    if self.core.fenced and all(self.fresh(n) or
                            (self.vehicles[n].get('bounded') and now-self.vehicles[n].get('verified_at',-math.inf)<=self.freshness)
                            for n in self.homes):
                        self.core.fenced = False
                        self.fleet.dispatch_paused = self.core.resume_hold
                        self.event('server_reconciled', name)
                    urgent_traffic = v.get('blockers') or self.core.traffic.get('recoveries')
                    due = now - getattr(self,'last_activation',-math.inf) >= .1
                    ready_here = not self.fleet.robots[name].job and any(
                        j.next_robot==name and j.state=='QUEUED' for j in self.fleet.jobs.values())
                    activation_due = (not self.plan_worker or ready_here
                                      or now-getattr(self,'last_activation',-math.inf)>=.025)
                    if not self.core.fenced and activation_due and (not urgent_traffic or not v.get('intent') or due):
                        self.last_activation = now
                        began = time.perf_counter_ns()
                        self.schedule(now, preferred=name)
                        self.schedule_ns = time.perf_counter_ns() - began
                commands = []
                if self.fresh(name) and not self.core.fenced:
                    command = self.next_command(name)
                    if command:
                        commands.append(command)
                    order = self.future_order(name, now)
                    if order:
                        commands.append(order)
                return None, commands, acks
            prior_serial = self.decision_serial
            decision_ns = []
            def timed_transaction():
                result = transaction()
                decision_ns.append(time.perf_counter_ns())
                return result
            cutover = self.core.traffic.get('map_tx')
            _, commands = self.core.apply(timed_transaction, preserve_completed=True)
            if cutover and not self.core.traffic.get('map_tx'):
                candidate_map.install(self,candidate_map.active(self))
            if trace.stream:
                trace.record('traffic_commit', robot=name, boot=msg.get('boot'), seq=msg.get('seq'),
                             arbitration=self.decision_serial != prior_serial, schedule_ns=self.schedule_ns,
                             search_ns=self.search_ns, waiting_before=waiting_before,
                             retired=previous_grant['grant_id'] if previous_grant and
                             self.vehicles[name]['settled']==previous_grant['grant_id'] else None,
                             query_age_ms=(now-challenge[1])*1000,
                             phase=msg.get('phase'), source_wall_ns=msg.get('source_wall_ns'),
                             received_ns=received_ns or queued_ns, queued_ns=queued_ns, acquired_ns=acquired_ns,
                             decision_ns=decision_ns[0], revision=self.core.revision,
                             waiting=self.vehicles[name].get('blockers', []),
                             command=commands[0]['command_id'] if commands else None,
                             feedback_command=msg.get('command_id'))
            return [dict(command=c, nonce=msg['nonce'], peer_nonce=msg['peer_nonce'], server=self.session) for c in commands]

    def hold(self, name, reason):
        v = self.vehicles[name]
        if v['reason'] != reason:
            self.event('protection', name, reason=reason)
        v.pop('verified_at',None)
        v.update(safe=False, reason=reason, bounded=False)

    def consume(self, name, msg, sample, acks):
        v = self.vehicles[name]
        grant = v['grant']
        cargo = self.core.traffic['cargo']
        expected = next((key for key, owner in cargo.items() if owner == name), None)
        job = self.fleet.jobs.get(self.fleet.robots[name].job)
        phase = msg.get('phase')
        if job and job.workcell and self.clock()-job.workcell['started'] > self.graph.workcells[job.workcell['station']].timeout_s:
            self.hold(name,'workcell timeout, reconcile occupied envelope')
            return
        if grant:
            keys = ('job', 'task_id', 'command_id', 'grant_id', 'generation')
            if (type(msg.get('generation')) is not int or type(msg.get('origin_boot')) is not int
                    or any(msg.get(k) != grant[k] for k in keys) or msg.get('origin_boot') != grant['boot']):
                self.hold(name, 'awaiting matching durable command receipt')
                return
            if phase not in ('accepted', 'executing', 'done', 'cleared', 'stopped', 'interrupted'):
                self.hold(name, 'unknown execution state')
                return
            if not self.authority.parked(sample.pose, bool(sample.cargo_id)) <= set(map(tuple, grant.get('motion_cells', grant['cells']))):
                self.hold(name, 'pose outside granted envelope')
                return
            if phase in ('interrupted','stopped'):
                v['phase'] = phase
                self.hold(name,'interrupted operation, reconcile occupied envelope')
                v['bounded'] = sample.stopped
                return
            if (grant['op']=='segment' and phase in ('accepted','executing')
                    and self.clock()-grant.get('issued',self.clock()) > grant['lease_s']
                    and self.clock() >= self.renew_until.get(grant['grant_id'],0)):
                self.hold(name,'execution timeout, preserve corridor')
                return
            if grant.get('charge_step') and (msg.get('charger_fault') is True or station_contract.expired(self,v['charge'])):
                self.hold(name,'charger fault or timeout')
                return
            if grant['op'] in ('handling','workcell_action') and phase == 'cleared':
                expected = job.id if grant['action'] == 'pickup' else None
            if sample.cargo_id != expected:
                self.hold(name, 'cargo ledger mismatch')
                return
        elif type(msg.get('executed_generation')) is not int or msg['executed_generation']!=v['generation']:
            self.hold(name,'execution generation differs from restored authority')
            return
        elif (phase != 'idle' or not sample.stopped or sample.active_grant_id is not None
              or sample.active_command_id is not None or sample.cargo_id != expected
              or math.dist(sample.pose[:2], pose_at(self.graph, v['station'])[:2]) > .05):
            self.hold(name, 'idle position, execution or load mismatch')
            return
        if not grant and self.authority.shape(False):
            expected_pose = v['pose'] or pose_at(self.graph, v['station'])
            if abs(math.remainder(sample.pose[2]-expected_pose[2], math.tau)) > .01:
                self.hold(name, 'idle forklift orientation changed without a granted trajectory')
                return
        barrier = v.get('station_hold')
        reported = msg.get('station_hold')
        if barrier and grant and grant.get('release_hold') == barrier['token']:
            if reported is not None:
                self.hold(name,'motion receipt did not retire station hold')
                return
            v.pop('station_hold')
        elif barrier:
            if reported == barrier['token']:
                barrier['confirmed'] = True
                c = barrier['command']
                acks.append((c['task_id'],'goal',c['command_id']))
            elif reported is not None or barrier.get('confirmed'):
                self.hold(name,'station hold inventory differs')
                return
        elif reported is not None:
            self.hold(name,'foreign station hold')
            return
        if grant and phase == 'cleared' and not station_contract.station_feedback(self,name,grant,msg,sample,job):
            self.hold(name,'station evidence incomplete')
            return
        v.update(soc=sample.soc,pose=list(sample.pose), safe=True, reason='', phase=phase, loaded=bool(sample.cargo_id))
        self.fleet.update(name, v['station'], sample.soc, self.clock())
        if job and job.state == 'RECONCILING':
            job.state = job.reconcile_state
            self.fleet.robots[name].blocked = False
            self.event('execution_reconciled', name, task_id=job.id, boot=v['boot'])
        if v.get('pause_job') and (not job or v['pause_job']!=job.id):
            v.pop('pause_job',None)
            v.pop('paused_at_stop',None)
        if not grant:
            if v.get('pause_job') and phase=='idle' and sample.stopped:
                v['paused_at_stop'] = True
            return
        if grant.get('last_phase') != phase:
            self.event('vehicle_feedback', name, task_id=job.id, grant_id=grant['grant_id'], phase=phase,
                       source_wall_ns=msg.get('source_wall_ns'), pose=list(sample.pose))
            grant['last_phase'] = phase
        ref = ExecutionRef(sample.vehicle, grant['task_id'], grant['command_id'])
        if v.get('stop_id') and StopRequest(ref, v['stop_id'], grant['grant_id']).confirms(msg.get('stop_command_id'), sample):
            acks.append((grant['task_id'], 'cancel', v['stop_id']))
        if v.get('renew_id') and msg.get('renew_id') == v['renew_id']:
            acks.append((grant['task_id'], 'goal', v.pop('renew_id')))
        if phase != 'cleared' or msg.get('retired') is not True:
            return
        arrival = SegmentArrival(ref, sample.active_grant_id, sample)
        if not arrival.confirms(ref, grant['grant_id'], grant['points'][-1]):
            self.hold(name, 'clearance pose or stop unconfirmed')
            return
        v.update(station=grant['end'], grant=None, settled=grant['grant_id'], claim_ns=time.perf_counter_ns())
        self.fleet.update(name, v['station'], sample.soc, self.clock())
        self.event('grant_cleared', name, task_id=job.id, grant_id=grant['grant_id'], station=v['station'],
                   stopped=sample.stopped, pose=list(sample.pose), boot=v['boot'])
        self.advance_recovery(name, grant)
        acks.append((grant['task_id'], 'goal', grant['command_id']))
        v.pop('stop_id', None)
        self.renew_until.pop(grant['grant_id'], None)
        for field in ('withdrawn','renew_requested','renew_id'):
            v.pop(field, None)
        if grant.get('charge_step'):
            station_contract.advance_session(self,name,job,msg.get('device'),arrived=True)
            return
        if grant['op'] == 'workcell_action':
            station_contract.complete_action(self,name,job,sample)
            v['intent'] = None
            v.pop('cell_hold', None)
            return
        if grant['op'] == 'handling':
            cargo[job.id] = name if expected else grant['end']
        if v.get('cancel'):
            job.loaded = sample.cargo_id == job.id
            self.finish_cancel(name, job)
        elif v['station'] == v['intent']['goal']:
            event = dict(robot=name, task_id=job.execution_id, station=v['station'], event='arrived')
            if grant['op'] == 'handling':
                event.update(event='handling_done', cargo_id=job.id, loaded=bool(expected))
            if job.workcell:
                event['clearance_pose'] = sample.pose
                if grant['op'] == 'handling':
                    for field in ('joint_position','recognized','docked'):
                        event[field] = msg['handling_result'].get(field)
            self.fleet.on_route(event, self.clock())
            if job.handoff.get('phase')=='cleared' and job.state=='QUEUED':
                job.promise = {}
                self.last_plan = -math.inf
            if not job.workcell:
                v.pop('cell_hold',None)
            v['intent'] = None
            if job.kind == 'charge' and job.state=='CHARGING':
                station_contract.begin_session(self,name,job)

    def finish_cancel(self, name, job):
        v = self.vehicles[name]
        self.fleet.fail(job, job.cancel_reason, cancelled=True)
        v.update(cancel=False, intent=None, blockers=[], waiting_for=None, forecast=None)

    def schedule(self, now, preferred=None):
        absent = {name for name in self.homes if not self.fresh(name)}
        positions = {n: v['pose'] for n, v in self.vehicles.items() if n not in absent and not v['grant']}
        self.fleet.clear_departed_workstations(positions)
        self.fleet.update_charger_occupancy(positions)
        supplied = {key for key, loc in self.core.traffic['cargo'].items() if loc == self.fleet.jobs[key].goals[0]}
        self.fleet.set_dispatch_closures(self.authority.closed | set(map(tuple, self.core.traffic.get('closures', ()))))
        self.fleet.charge_closed_edges = self.fleet.dispatch_closed_edges | self.graph.workcell_edges
        if self.fleet.regional_parking:
            from warehouse_sim.admission_policy import parking_for_idle_workstations
            parking = parking_for_idle_workstations(self.fleet,{n:v['station'] for n,v in self.vehicles.items()},
                self.homes,absent,closed=self.fleet.dispatch_closed_edges,now=now)
            if parking:
                self.fleet.queue_returns(self.fleet.return_plan(parking, clearance=True),now)
        if self.plan_worker:
            self.plan_worker.collect(self.fleet, absent, supplied)
        if now - self.last_plan >= (.1 if self.plan_worker else 1.):
            self.last_plan = now
            self.revisit_plans(now, absent)
            self.plan([j for j in self.fleet.jobs.values() if j.kind!='transport' or j.id in supplied], now)
        eligible = {j.id for j in self.fleet.jobs.values() if j.kind not in ('move','standby','transport')}
        for name, chain in queues(self.fleet).items():
            head = chain[0]
            if not self.fleet.robots[name].job and (not head.promise or head.promise['state']=='accepted'):
                eligible.add(head.id)
        if self.plan_worker and len(eligible)>4:
            ranked = sorted((self.fleet.jobs[k] for k in eligible),
                            key=lambda j:(self.fleet.scheduling_priority(j, now)[0],j.created,j.id))
            # Rotate equal-priority blocked heads so independent vehicles keep receiving work.
            cursor = getattr(self,'slice_cursor',0) % len(ranked)
            rotated=(ranked+ranked)[cursor:cursor+len(ranked)]
            here = next((j for j in ranked if j.next_robot==preferred),None)
            batch=([here] if here else [])+[j for j in rotated if j is not here]
            eligible={j.id for j in batch[:4]}
            self.slice_cursor=cursor+(3 if here else 4)
        for intent in self.fleet.tick(now, feedback_unavailable=absent, supplied=supplied, eligible=eligible):
            self.vehicles[intent['robot']].update(intent=intent,intent_ns=time.perf_counter_ns())

    def revisit_plans(self, now, absent):
        window = PlanWindow(self.fleet, now, absent, self.fleet.rolling_policy)
        for name, chain in window.queues.items():
            for index, job in enumerate(chain):
                if job.promise:
                    continue
                try:
                    window.project(name,chain[:index+1])
                except ValueError as exc:
                    self.fleet.release_next(job,str(exc))
                    job.admission['reasons'] = {str(exc):1}

    def order_feedback(self, name, msg, acks):
        orders = msg.get('orders', {})
        receipt = msg.get('order_receipt')
        known = {j.promise['ticket']:j.id for j in self.fleet.jobs.values() if j.promise and
                 (j.next_robot==name or j.robot==name) and j.state not in ('DONE','FAILED','CANCELLED')}
        if not isinstance(orders, dict) or any(known.get(k)!=v for k,v in orders.items()):
            self.hold(name, 'invalid business order inventory')
            return
        if orders:
            self.vehicles[name]['ticket_inventory'] = dict(orders)
        else:
            self.vehicles[name].pop('ticket_inventory',None)
        for job in self.fleet.jobs.values():
            p = job.promise
            if not p or job.next_robot != name or job.state != 'QUEUED':
                continue
            command = p.get('command', {})
            matches = receipt == command.get('command_id') and receipt is not None
            if matches:
                acks.append((command['task_id'], 'goal', receipt))
            if p['state'] == 'withdrawing':
                if matches and command['op']=='withdraw_order' and p['ticket'] not in orders:
                    job.promise = {}
                    if p.get('transfer'):
                        self.fleet.release_next(job,'withdrawal confirmed')
                        job.requested_robot, job.transfer_from = None, name
                        self.last_plan = -math.inf
                        self.event('transfer_withdrawn', name, task_id=job.id)
                    else:
                        self.fleet.cancel(job.id, now=self.clock())
            elif orders.get(p['ticket']) == job.id:
                if p['state'] != 'accepted':
                    self.event('order_received', name, task_id=job.id, ticket=p['ticket'])
                p['state'] = 'accepted'
            elif p['state']=='accepted':
                self.hold(name, 'committed order missing from execution inbox')
                return

    def future_order(self, name, now):
        chain = queues(self.fleet).get(name, ())
        for index, job in enumerate(chain):
            p = job.promise
            if p.get('state') == 'accepted':
                continue
            if not p:
                if (not self.fleet.robots[name].job or index >= 2 or self.vehicles[name].get('cancel')
                        or self.vehicles[name].get('pause_job')):
                    return
                # Recheck the complete chain under the authority lock on fresh data.
                try:
                    window = PlanWindow(self.fleet, now, (), self.fleet.rolling_policy)
                    if not window.promise_feasible(name, chain[:index+1]):
                        return
                    self.verify_order_route(name, chain[:index+1])
                except ValueError as exc:
                    job.reason = str(exc)
                    return
                if any(j.kind=='transport' and self.core.traffic['cargo'].get(j.id)!=j.goals[0] for j in chain[:index+1]):
                    return
                p.update(ticket=uid(), state='committed')
                self.event('order_committed', name, task_id=job.id, ticket=p['ticket'])
            op = 'withdraw_order' if p['state']=='withdrawing' else 'book_order'
            old = p.get('command', {})
            if old.get('boot') != self.vehicles[name]['boot'] or old.get('op') != op:
                p['command'] = order_command(job, name, self.vehicles[name]['boot'], self.version,
                                             op, self.fleet.remaining_stops(job))
            return p['command']
        return None

    def verify_order_route(self, name, chain):
        v = self.vehicles[name]
        station, yaw = v['station'], v['pose'][2]
        active = self.fleet.jobs.get(self.fleet.robots[name].job)
        closed = self.fleet.dispatch_closed_edges
        robot = self.fleet.robots[name]
        _,_,empty_rate,loaded_rate,_ = self.fleet.vehicle_costs(robot)
        soc = robot.soc
        grant = v['grant']
        if grant:
            soc -= self.authority.length(grant['nodes'])*(loaded_rate if v.get('loaded') else empty_rate)
            station, yaw = grant['end'], grant['points'][-1][2]

        def certified_leg(start, heading, goal, loaded):
            if start==goal:
                return 0.,heading
            for route in self.authority.routes(start,goal,heading,loaded,closed):
                origin, angle, segment = start, heading, [start]
                try:
                    for node in route[1:]:
                        segment.append(node)
                        if node in self.stops:
                            pose = pose_at(self.graph,origin)
                            pose[2] = angle
                            passage = self.authority.passage(segment,pose,loaded)
                            origin,angle,segment = node,passage.points[-1][2],[node]
                    if origin==goal:
                        return self.authority.length(route),angle
                except RouteError:
                    continue
            raise RouteError('no certified stop-to-stop route for the business order')

        for job in ([active] if active else []) + list(chain):
            if soc < self.fleet.low_soc:
                raise ValueError('energy')
            for i, goal in enumerate(self.fleet.remaining_stops(job)):
                loaded = job.loaded or job.kind=='transport' and i>0
                distance,yaw = certified_leg(station,yaw,goal,loaded)
                soc -= distance*(loaded_rate if loaded else empty_rate)
                station = goal
            if job is active:
                continue
            for bay in self.stops:
                if (not bay.startswith('CP_') or self.graph.component.get(bay)!=self.graph.component.get(station)
                        or not self.fleet.charger_compatible(bay,robot)):
                    continue
                profile = self.fleet.charger_profile(bay)
                status = self.fleet.charger_observation(bay,self.clock())
                if profile.feedback_required and (status is None or status.state=='unavailable'):
                    continue
                try:
                    escape,_ = certified_leg(station,yaw,bay,False)
                except RouteError:
                    continue
                if soc-escape*empty_rate >= max(self.fleet.policy['reserve_soc'],profile.min_arrival_soc):
                    break
            else:
                raise ValueError('no geometry- and energy-feasible return to charger')

    def occupied(self, name):
        v = self.vehicles[name]
        grant = v['grant']
        loaded = v.get('loaded',False) or not self.fresh(name)
        pose_key = None if grant else (v['station'],tuple(v['pose']),loaded,bool(v.get('cell_hold')))
        cached = self.occupancy_cache.get(name)
        if cached and cached[0] is grant and cached[1]==pose_key:
            return cached[2]
        if grant:
            cells=frozenset(map(tuple,grant['cells']))
            resources=(frozenset(grant['resources']) if 'resources' in grant else self.authority.claims(tuple(grant['nodes'])))
        else:
            parked=self.authority.parked(v['pose'],loaded)
            resources=self.authority.claims((v['station'],)) | self.authority.spatial_claims(parked)
            cells=self.authority.guard(parked,resources)
        if v.get('cell_hold'):
            cells = cells | frozenset(map(tuple,v['cell_hold']['cells']))
            resources = resources | frozenset(v['cell_hold']['resources'])
        result=frozenset(cells),frozenset(resources)
        self.occupancy_cache[name]=(grant,pose_key,result)
        return result

    def queue_rank(self, key, direction, name, now):
        since = self.vehicles[name].get('wait_since', now)
        flow = self.core.traffic.get('aisle_batches', {}).get(key)
        if now - since >= 4.:
            return (0, since, name)
        preference = 0
        if flow and direction:
            same = direction == flow['direction']
            preference = int(same if flow['count'] >= 2 else not same)
        return (1 + preference, since, name)

    def choose_passage(self, name, intent, job, fixed=None):
        v = self.vehicles[name]
        authority = self.authority
        self.decision_serial += 1
        others = {n: self.occupied(n) for n in self.vehicles if n != name}
        protected, reserved = self.planned_corridors(name)
        closed = authority.closed | frozenset(map(tuple, self.core.traffic.get('closures', [])))
        if job.workcell and job.workcell['phase'] != 'approach':
            passage = station_contract.workcell_passage(self,name,job,closed)
            blockers = authority.blockers(passage,others)
            if blockers or not protected.isdisjoint(passage.cells) or not reserved.isdisjoint(passage.resources):
                v.update(blockers=blockers,waiting_for=next(iter(blockers),None))
                return None
            v.update(blockers=[],physical_blockers=[],waiting_for=None,forecast=None)
            return passage
        closed |= self.graph.workcell_edges
        if intent.get('charge_step') == 'depart':
            fixed = (v['station'],intent['goal'])
        routes = [fixed] if fixed else authority.routes(v['station'], intent['goal'], v['pose'][2],
                                                        bool(v.get('loaded')), closed)
        now = self.clock()
        options = []
        for index, route in enumerate(routes):
            end = next((i for i in range(1, len(route)) if route[i] in self.stops), len(route)-1)
            nodes = tuple(route) if fixed else tuple(route[:end+1])
            if nodes[0] != v['station'] or not closed.isdisjoint(zip(nodes, nodes[1:])):
                continue
            try:
                passage = authority.passage(nodes, v['pose'], bool(v.get('loaded')), intent.get('action') == 'pickup')
            except RouteError:
                continue
            blockers = authority.blockers(passage, others)
            physical = tuple(blockers)
            guarded = not protected.isdisjoint(passage.cells) or not reserved.isdisjoint(passage.resources)
            if guarded:
                blockers.append('recovery corridor')
            directions = authority.travel_directions(nodes)
            unknown = guarded or any(not self.vehicles[n]['grant'] or not self.fresh(n) for n in physical)
            predicted = now
            for owner in physical:
                other = self.vehicles[owner]
                # A late or parked owner has an unknown release. Polls never retire that claim.
                predicted = max(predicted, other.get('expected_clear', now) if other['grant'] else now + 30.)
            # A forecast only orders contenders that could physically enter at this decision.
            for owner, other in self.vehicles.items():
                window = other.get('forecast')
                if (owner == name or fixed or not window or not self.fresh(owner) or other['grant']
                        or not other['intent'] or other.get('cancel') or window['until'] < now):
                    continue
                shared = set(window['exclusive']) & passage.resources
                if (name not in other.get('physical_blockers', []) and any(
                        self.queue_rank(r, window.get('directions', {}).get(r), owner, now) <
                        self.queue_rank(r, directions.get(r), name, now) for r in shared)):
                    previous_nodes = window.get('nodes')
                    if not previous_nodes or previous_nodes[0] != other['station']:
                        continue
                    try:
                        pending = authority.passage(previous_nodes, other['pose'], bool(other.get('loaded')),
                                                    other['intent'].get('action') == 'pickup')
                    except RouteError:
                        continue
                    rivals = {n:claim for n,claim in others.items() if n != owner}
                    rivals[name] = self.occupied(name)
                    if closed.isdisjoint(zip(previous_nodes, previous_nodes[1:])) and not authority.blockers(pending, rivals):
                        blockers.append(owner)
                        predicted = max(predicted, window['until'])
            duration = authority.length(route) / .5
            switched = v.get('preferred') and v['preferred'] != list(route)
            penalty = 2. if switched else 0.
            options.append(((unknown, predicted + duration + penalty, bool(blockers), index), passage,
                            sorted(set(blockers)), predicted, list(route), physical, directions))
        if not options:
            raise RouteError('no permitted stop-to-stop trajectory')
        rank, passage, blockers, predicted, route, physical, directions = min(options, key=lambda row: row[0])
        if blockers:
            if blockers != v.get('blockers'):
                self.event('grant_wait', name, task_id=job.id, owner=blockers[0], blockers=blockers,
                           resources=sorted(passage.resources), nodes=passage.nodes)
            v.setdefault('wait_since', now)
            v.update(blockers=blockers, physical_blockers=list(physical), waiting_for=blockers[0], preferred=route,
                     forecast=dict(nodes=passage.nodes, start=predicted, until=predicted + passage.distance/.5 + .2,
                                   directions=directions, exclusive=sorted(r for r in passage.resources if authority.resources[r][0] == 1)))
            return
        if rank[-1]:
            self.event('traffic_reroute', name, task_id=job.id, nominal=list(routes[0]), route=route)
        v.pop('wait_since', None)
        v.update(blockers=[], physical_blockers=[], waiting_for=None, preferred=None, forecast=None,
                 expected_clear=now + passage.distance/.5 + .2)
        flows = self.core.traffic.setdefault('aisle_batches', {})
        for key, direction in directions.items():
            last = flows.get(key, {})
            count = last.get('count', 0) + 1 if last.get('direction') == direction else 1
            flows[key] = dict(direction=direction, count=min(2, count))
        return passage

    def group_for(self, name):
        return next((r for r in self.core.traffic.get('recoveries', {}).values() if name in r['members']), None)

    def planned_corridors(self, name):
        guarded, resources = set(), set()
        for group in self.core.traffic.get('recoveries', {}).values():
            if name not in group['members']:
                for step in group['steps']:
                    guarded.update(map(tuple, step.get('cells', ())))
                    resources.update(step.get('resources', ()))
        return guarded, resources

    def discard_recovery(self, reason, name=None):
        groups = self.core.traffic.get('recoveries', {})
        for key, group in list(groups.items()):
            if name is None or name in group['members']:
                del groups[key]
                self.event('traffic_recovery_replan', name, incident=key, reason=reason)

    def recovery_step(self, name, *, edges_changed=False):
        ledger = self.core.traffic
        recovery = self.group_for(name)
        if recovery:
            members = recovery['members']
            if any(not self.fresh(n) or self.vehicles[n].get('cancel') for n in members):
                return False
            step = recovery['steps'][0]
            if step['robot'] != name:
                return False
            if (self.vehicles[name]['intent'] or {}).get('task_id') != step['task']:
                return False
            return step['nodes']
        waits = {n: dict(blockers=v.get('physical_blockers', v['blockers'])) for n, v in self.vehicles.items()
                 if v.get('blockers') and v['intent'] and not v['grant'] and not v.get('cancel')}
        # An SCC containing the changed waiter is reachable along its physical edges.
        # Periodic rechecks also recover from an expired search budget or a lost notification.
        reachable = {}
        pending = [name]
        while pending:
            member = pending.pop()
            if member in reachable or member not in waits:
                continue
            reachable[member] = waits[member]
            pending.extend(waits[member]['blockers'])
        groups = [m for m in wait_cycles(reachable) if name in m and all(not self.group_for(n) for n in m)]
        incidents = ledger.setdefault('wait_events', {})
        for key in list(incidents):
            if name in key.split('|') and key.split('|') not in groups and not self.group_for(name):
                incidents.pop(key)
        for members in groups:
            if name not in members or not all(self.fresh(n) and self.vehicles[n]['phase'] == 'idle' for n in members):
                continue
            key = '|'.join(members)
            incident = incidents.get(key)
            if not incident:
                incident = incidents[key] = dict(id=uid(), status='detected')
                self.event('traffic_cycle', name, members=members, incident=incident['id'], edge_triggered=edges_changed,
                           appeared_ns=max(self.vehicles[n].get('edge_changed_ns', 0) for n in members))
            if self.clock() < incident.get('retry', 0):
                continue
            outside = [n for n in self.vehicles if n not in members]
            other_claims = {n:self.occupied(n) for n in outside}
            guarded, reserved = self.planned_corridors(name)
            occupied = guarded.union(*(claim[0] for claim in other_claims.values()))
            vehicles = []
            for n in members:
                v = self.vehicles[n]
                vehicles.append(CycleVehicle(n, v['station'], v['intent']['goal'], 'loaded' if v.get('loaded') else None,
                                             frozenset(self.occupied(n)[0]), tuple(v['pose'][:2]), v['pose'][2]))
            def trajectory(robot, nodes, yaw):
                loaded = bool(self.vehicles[robot].get('loaded'))
                pose = pose_at(self.graph, nodes[0])
                pose[2] = yaw
                path = self.authority.passage(nodes, pose, loaded)
                return path.cells, self.authority.parked(path.points[-1], loaded), path.points[-1][2]
            def capacity_ok(robot, nodes, positions, footprints, travel):
                required = self.authority.claims(tuple(nodes)) | self.authority.spatial_claims(travel)
                if not reserved.isdisjoint(required):
                    return False
                for key in required:
                    count = sum(key in claims for _, claims in other_claims.values())
                    for peer, station in positions.items():
                        if peer != robot and (key in self.authority.claims((station,))
                                or key in self.authority.spatial_claims(footprints[peer])):
                            count += 1
                    if count >= self.authority.resources[key][0]:
                        return False
                return True
            started = time.perf_counter_ns()
            self.decision_serial += 1
            moves, status = plan_cycle(self.graph, vehicles, self.authority.stops,
                        {self.vehicles[n]['station'] for n in outside}, set(), occupied, waits=waits,
                        closed_edges=self.authority.closed | set(map(tuple, ledger.get('closures', []))),
                        trajectory=trajectory, geometry=lambda *_: {'split_reverse': True},
                        capacity_ok=capacity_ok, max_states=self.search_states, budget_s=.045)
            self.search_ns = time.perf_counter_ns() - started
            if incident['status'] != status:
                self.event('traffic_recovery_plan', name, incident=incident['id'], status=status,
                           plan_ns=time.perf_counter_ns()-started, moves=len(moves))
            incident.update(status=status, retry=self.clock()+1.)
            if moves:
                ledger.setdefault('recoveries', {})[incident['id']] = dict(id=incident['id'], members=members, steps=[
                    dict(robot=m.robot, nodes=list(m.nodes), task=self.vehicles[m.robot]['intent']['task_id'],
                         cells=sorted(m.cells), resources=sorted(self.authority.claims(m.nodes) | self.authority.spatial_claims(m.cells)))
                    for m in moves])
                return self.recovery_step(name)
        return None

    def advance_recovery(self, name, grant):
        r = self.group_for(name)
        if not r or grant.get('recovery') != r['id']:
            return
        step = r['steps'][0]
        if (step['robot'], step['nodes'], step['task']) != (name, list(grant['nodes']), grant['task_id']):
            raise ValueError('recovery clearance does not match committed step')
        r['steps'].pop(0)
        self.event('traffic_recovery_clear', name, incident=r['id'], grant_id=grant['grant_id'],
                   remaining=len(r['steps']))
        if not r['steps']:
            self.core.traffic['recoveries'].pop(r['id'])
            self.core.traffic.get('wait_events', {}).pop('|'.join(r['members']), None)

    def next_command(self, name):
        v = self.vehicles[name]
        grant = v['grant']
        job = self.fleet.jobs.get(self.fleet.robots[name].job)
        if not job:
            return
        if grant:
            if (v.get('cancel') or v.get('withdrawn')) and not v.get('stop_id'):
                v['stop_id'] = uid()
                return dict(op='stop', cancel=True, command_id=v['stop_id'], task_id=grant['task_id'],
                            job=job.id, robot=name, boot=v['boot'], grant_id=grant['grant_id'],
                            generation=grant['generation'], map_version=self.version)
            if (v.pop('renew_requested', None) == grant['grant_id'] and not v.get('withdrawn')
                    and not v.get('cancel') and v['phase'] in ('accepted','executing') and grant['boot'] == v['boot']
                    and self.clock() < self.renew_until.get(grant['grant_id'], 0)):
                v['renew_id'] = uid()
                self.renew_until[grant['grant_id']] = self.clock() + self.lease
                return dict(op='renew', command_id=v['renew_id'], robot=name, job=job.id, boot=v['boot'],
                            task_id=grant['task_id'], grant_id=grant['grant_id'], generation=grant['generation'],
                            map_version=self.version, lease_s=self.lease)
            return
        if v.get('cancel'):
            self.finish_cancel(name, job)
            return
        if v.get('pause_job') == job.id:
            return
        intent = v['intent']
        if not intent or v['phase'] != 'idle':
            return
        if any(not other['safe'] and not other.get('bounded') for other in self.vehicles.values()):
            return
        if v.get('charge') and station_contract.expired(self,v['charge']):
            self.hold(name,'charger timeout, hold bay')
            return
        previous_edges = tuple(v.get('physical_blockers', ()))
        step = self.recovery_step(name) if previous_edges or self.group_for(name) else None
        if step is False:
            return
        try:
            passage = self.choose_passage(name, intent, job, fixed=step)
        except RouteError as error:
            if step:
                self.discard_recovery(str(error), name)
            v.update(reason=str(error), blockers=[], physical_blockers=[], waiting_for=None, forecast=None)
            return
        current_edges = tuple(v.get('physical_blockers', ()))
        if current_edges != previous_edges:
            v['edge_changed_ns'] = time.perf_counter_ns()
            # The new prefix cannot conflict before both its intent and the blocking claims exist.
            appearance = max([v.get('intent_ns',0),v.get('claim_ns',0)] +
                             [self.vehicles[n].get('claim_ns',0) for n in current_edges])
            self.event('physical_wait_changed', name, previous=previous_edges, blockers=current_edges,
                       appeared_ns=appearance, task_id=job.id)
            if current_edges and not step:
                new_step = self.recovery_step(name, edges_changed=True)
                if new_step:
                    step = new_step
                    passage = self.choose_passage(name, intent, job, fixed=step)
        if not passage:
            if step:
                self.discard_recovery('next step blocked', name)
            if current_edges and not v.get('station_hold'):
                token, command_id = uid(), uid()
                command = dict(op='hold_position', command_id=command_id, task_id=command_id, job=job.id,
                               robot=name, boot=v['boot'], map_version=self.version, token=token, pose=list(v['pose']))
                v['station_hold'] = dict(token=token, command=command, confirmed=False)
            barrier = v.get('station_hold')
            if barrier and not barrier['confirmed']:
                return self.hold_command(name,barrier)
            return
        barrier = v.get('station_hold')
        if barrier and not barrier['confirmed']:
            return self.hold_command(name,barrier)
        nodes, points, cells = list(passage.nodes), passage.points, passage.cells
        v['generation'] += 1
        ident = VehicleIdentity(name, self.map_name, str(v['boot']))
        ref = ExecutionRef(ident, intent['task_id'], uid())
        motion = AuthorizedMotion(ref, uid(), v['generation'], tuple(points), self.lease, .5,
                                  drive_reverse=passage.reverse)
        action = intent.get('action') if nodes[-1] == intent['goal'] and len(nodes) == 1 else None
        if action:
            HandlingCommand(ref, intent['action'], intent['goal'], intent['cargo_id'])
        grant = dict(op='handling' if action else 'segment', job=job.id, task_id=ref.execution_id,
                     robot=name, boot=v['boot'], map_version=self.version, command_id=ref.command_id,
                     grant_id=motion.grant_id, generation=motion.grant_sequence, nodes=nodes, end=nodes[-1],
                     points=list(motion.points), lease_s=motion.lease_s, max_speed_mps=motion.max_speed_mps,
                     drive_reverse=motion.drive_reverse,
                     control_seq=v['generation'], action=action, cargo_id=intent.get('cargo_id'),
                     resources=sorted(passage.resources), directions=self.authority.travel_directions(nodes),
                     recovery=self.group_for(name)['id'] if step else None)
        if job.workcell and job.workcell['phase'] != 'approach':
            cell = self.graph.workcells[job.workcell['station']]
            v['cell_hold'] = dict(cells=sorted(cells), resources=sorted(passage.resources))
            grant.update(parent=job.workcell['parent'],workcell=cell.station, max_speed_mps=.28,
                         workcell_phase=job.workcell['phase'])
            if cell.adapter == 'action':
                grant.update(op='workcell_action', action='pickup' if not job.index else 'dropoff',
                             cargo_id=job.id, legs=[dict(nodes=list(path),reverse=path==cell.ingress) for path in cell.paths])
            if grant['action']:
                grant.update(target_height_m=cell.fork_height(grant['action']), recognition=cell.recognition)
        if intent.get('charge_step'):
            for field in ('charge_step','bay','target_soc'):
                grant[field] = intent[field]
            if grant['charge_step'] != 'depart':
                grant.update(op='charge', power_kw=min(self.fleet.energy.power_kw,
                             self.fleet.charger_rate(grant['bay'])*self.fleet.energy.capacity_kwh*3600))
        if barrier:
            grant['release_hold'] = barrier['token']
        if job.promise:
            grant['ticket'] = job.promise['ticket']
        self.renew_until[grant['grant_id']] = self.clock() + self.lease
        v['grant'] = {**grant, 'issued':self.clock(), 'cells': sorted(cells)}
        v['claim_ns'] = time.perf_counter_ns()
        if cells != passage.motion_cells:
            v['grant']['motion_cells'] = sorted(passage.motion_cells)
        self.event('grant_committed', name, task_id=job.id, grant_id=motion.grant_id, nodes=nodes,
                   cells=len(cells), generation=v['generation'], command_id=ref.command_id)
        return grant

    def hold_command(self, name, barrier):
        command = barrier['command']
        if command['boot'] != self.vehicles[name]['boot']:
            command_id = uid()
            command = {**command,'boot':self.vehicles[name]['boot'],'task_id':command_id,'command_id':command_id}
            barrier['command'] = command
        return command

    def rejected(self, name, error):
        with self.lock:
            count = self.rejections.get(name, {}).get('count', 0)
            self.rejections[name] = dict(count=count+1, reason=str(error), receive_mono_ns=time.perf_counter_ns())

    def snapshot(self):
        with self.lock:
            groups = [{**g, 'steps':[{k:v for k,v in step.items() if k != 'cells'} for step in g['steps']]}
                      for g in self.core.traffic.get('recoveries', {}).values()]
            return copy.deepcopy(dict(server=self.session, revision=self.core.revision, map_name=self.map_name, map_version=self.version,
                        map_change=candidate_map.status(self), health=reliability.diagnostics(self), fenced=self.core.fenced, storage_fault=self.core.failed, stops=sorted(self.stops), rejected=self.rejections,
                        vehicles={n: {**v, 'online': self.clock()-self.heard.get(n, -math.inf) <= self.freshness,
                                      'feedback_ready': self.fresh(n)} for n, v in self.vehicles.items()},
                        jobs={k: dict(**self.order_status(k), goals=j.goals, next_robot=j.next_robot, priority=j.priority, loaded=j.loaded,
                                      execution_id=j.execution_id) for k, j in self.fleet.jobs.items()},
                        recoveries=groups, recovery=next(iter(groups), None), closures=self.core.traffic.get('closures', []),
                        cargo=dict(self.core.traffic['cargo']), workstations=dict(self.fleet.workstations),
                        chargers=dict(self.fleet.chargers), charge_exits=self.fleet.charge_exits,
                        charge_waiting=self.fleet.charge_waiting, audit=self.fleet.events[-60:]))

    def close(self):
        if self.plan_worker:
            self.plan_worker.close()
        self.core.close()
