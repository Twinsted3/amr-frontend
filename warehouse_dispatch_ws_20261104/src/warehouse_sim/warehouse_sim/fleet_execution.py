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

from warehouse_sim.durable_dispatch import DurableDispatch
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.route_graph import RouteGraph, occupied_cells
from warehouse_sim.vehicle_contract import (AuthorizedMotion, ExecutionRef, HandlingCommand, SegmentArrival,
                                            StopRequest, VehicleIdentity, VehicleTelemetry, identifier, number)
from warehouse_sim import task_trace as trace


def uid():
    return uuid.uuid4().hex


def pose_at(graph, station):
    point = graph.stations[station]
    return [point['pos']['x'], point['pos']['y'], point.get('dir', 0.)]


VIRTUAL_RADIUS_M = 2.3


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
    return RouteGraph(document=document, clearance=inside)


class CandidateDispatch(DurableDispatch):
    def __init__(self, fleet, path, name, initial, now):
        self.initial = initial
        super().__init__(fleet, path, name, threaded=True, now=now)

    def checkpoint(self, *args, **kwargs):
        if not self.traffic:
            self.traffic = self.initial
        super().checkpoint(*args, **kwargs)

    def restore(self, saved, now):
        if saved.get('traffic', {}).get('configuration') != self.initial['configuration']:
            raise ValueError('candidate map, roster or holding points changed; reconcile before use')
        super().restore(saved, now)


class FleetExecution:
    freshness = 1.0
    lease = 2.0

    def __init__(self, config_path, journal, clock=time.monotonic):
        config_path = Path(config_path)
        config = json.loads(config_path.read_text(encoding='utf-8'))
        document = json.loads((config_path.parent / config['smap']).read_text(encoding='utf-8-sig'))
        self.graph = candidate_graph(config, document)
        self.homes = config['vehicles']
        if (not self.homes or any(not re.fullmatch(r'v_[a-z0-9_]+', n) for n in self.homes)
                or len(set(self.homes.values())) != len(self.homes)
                or not set(self.homes.values()) <= self.graph.stations.keys()):
            raise ValueError('invalid candidate vehicle roster or homes')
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
        vehicles = {name: dict(home=home, station=home, pose=None, boot=0, seq=-1, box=None,
                               grant=None, settled=None, intent=None, generation=0, safe=False,
                               reason='awaiting registration') for name, home in self.homes.items()}
        self.core = CandidateDispatch(self.fleet, journal, self.map_name,
                                      dict(configuration=binding, vehicles=vehicles, cargo={}), clock())
        self.heard = {}
        self.rejections = {}

    @property
    def vehicles(self):
        return self.core.traffic['vehicles']

    def event(self, event, name, **details):
        self.fleet.emit(event, robot=name, wall_ns=time.time_ns(), mono_ns=time.perf_counter_ns(), **details)

    def query(self, name):
        with self.lock:
            nonce = uid()
            self.challenges[name] = nonce, self.clock()
            return dict(op='query', robot=name, map_name=self.map_name, map_version=self.version,
                        server=self.session, nonce=nonce, settled=self.vehicles[name]['settled'])

    def fresh(self, name):
        return self.clock() - self.last_seen.get(name, -math.inf) <= self.freshness and self.vehicles[name]['safe']

    def request(self, data, received_ns=None):
        with self.lock:
            now = self.clock()
            if data.get('operation') == 'confirm_stock':
                job = self.fleet.jobs.get(data.get('id'))
                if not job or job.kind != 'transport' or data.get('station') != job.goals[0]:
                    raise ValueError('stock report must identify the requested cargo and source station')
                def stock():
                    cargo = self.core.traffic['cargo']
                    if cargo.get(job.id) is None and job.state == 'QUEUED':
                        cargo[job.id] = job.goals[0]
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
                    if job.state == 'RECONCILING':
                        raise ValueError('reconcile vehicle before changing execution')
                    command = self.fleet.cancel(job.id, now=now)
                    if command:
                        v = self.vehicles[job.robot]
                        v['cancel'] = True
                        self.event('stop_required', job.robot, task_id=job.id)
                    return None, [], []
                self.core.apply(cancel)
            else:
                if 'operation' in data or data.get('type') not in ('move', 'standby', 'transport'):
                    raise ValueError('candidate accepts move, standby and transport')
                if not {data.get(k) for k in ('pickup', 'dropoff', 'goal') if k in data} <= self.stops:
                    raise ValueError('task endpoint must be a configured holding point')
                if set(data.get('requirements', {}).get('via', [])) - self.stops:
                    raise ValueError('via must be a holding point')
                self.fleet.validate_submission(data)
                if trace.stream:
                    trace.record('request_validated', jobs=[data['id']], received_ns=received_ns or time.perf_counter_ns())
                def submit():
                    new = data['id'] not in self.fleet.jobs
                    job = self.fleet.submit(data, now)
                    if new:
                        if job.kind == 'transport':
                            self.core.traffic['cargo'][job.id] = None
                        else:
                            self.fleet.reserve_next(job, now, {n for n in self.homes if not self.fresh(n)})
                    return None, [], []
                self.core.apply(submit)
                job = self.fleet.jobs[data['id']]
            return dict(id=job.id, state=job.state, reserved=job.next_robot, robot=job.robot)

    def observe(self, name, msg):
        with self.lock:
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
                if not (sample.localization_valid and sample.cargo_verified and msg.get('control') == 'auto'
                        and msg.get('safety') == 'ready' and msg.get('fault') is False):
                    self.hold(name, 'localization, load, control or safety unknown')
                    return None, [], []
                if previous_boot != boot:
                    self.event('vehicle_boot', name, boot=boot, previous=previous_boot, box=box)
                acks = []
                self.consume(name, msg, sample, acks)
                if v['safe']:
                    self.last_seen[name] = now
                if all(item['pose'] is not None for item in self.vehicles.values()):
                    if self.core.fenced and all(self.fresh(n) for n in self.homes):
                        self.core.fenced = False
                        self.fleet.dispatch_paused = self.core.resume_hold
                        self.event('server_reconciled', name)
                    if not self.core.fenced:
                        self.schedule(now)
                commands = []
                if self.fresh(name) and not self.core.fenced:
                    command = self.next_command(name)
                    if command:
                        commands.append(command)
                return None, commands, acks
            _, commands = self.core.apply(transaction)
            return [dict(command=c, nonce=msg['nonce'], peer_nonce=msg['peer_nonce'], server=self.session) for c in commands]

    def hold(self, name, reason):
        v = self.vehicles[name]
        if v['reason'] != reason:
            self.event('protection', name, reason=reason)
        v.update(safe=False, reason=reason)

    def consume(self, name, msg, sample, acks):
        v = self.vehicles[name]
        grant = v['grant']
        cargo = self.core.traffic['cargo']
        expected = next((key for key, owner in cargo.items() if owner == name), None)
        job = self.fleet.jobs.get(self.fleet.robots[name].job)
        phase = msg.get('phase')
        if grant:
            keys = ('job', 'task_id', 'command_id', 'grant_id', 'generation')
            if (type(msg.get('generation')) is not int or type(msg.get('origin_boot')) is not int
                    or any(msg.get(k) != grant[k] for k in keys) or msg.get('origin_boot') != grant['boot']):
                self.hold(name, 'awaiting matching durable command receipt')
                return
            if phase not in ('accepted', 'executing', 'done', 'cleared', 'stopped', 'interrupted'):
                self.hold(name, 'unknown execution state')
                return
            if not self.footprint(sample.pose) <= set(map(tuple, grant['cells'])):
                self.hold(name, 'pose outside granted envelope')
                return
            if grant['op'] == 'handling' and phase == 'cleared':
                expected = job.id if grant['action'] == 'pickup' else None
            if sample.cargo_id != expected:
                self.hold(name, 'cargo ledger mismatch')
                return
        elif (phase != 'idle' or not sample.stopped or sample.active_grant_id is not None
              or sample.active_command_id is not None or sample.cargo_id != expected
              or math.dist(sample.pose[:2], pose_at(self.graph, v['station'])[:2]) > .05):
            self.hold(name, 'idle position, execution or load mismatch')
            return
        v.update(pose=list(sample.pose), safe=True, reason='', phase=phase)
        self.fleet.update(name, v['station'], sample.soc, self.clock())
        if job and job.state == 'RECONCILING':
            job.state = job.reconcile_state
            self.fleet.robots[name].blocked = False
            self.event('execution_reconciled', name, task_id=job.id, boot=v['boot'])
        if not grant:
            return
        if grant.get('last_phase') != phase:
            self.event('vehicle_feedback', name, task_id=job.id, grant_id=grant['grant_id'], phase=phase,
                       source_wall_ns=msg.get('source_wall_ns'), pose=list(sample.pose))
            grant['last_phase'] = phase
        ref = ExecutionRef(sample.vehicle, grant['task_id'], grant['command_id'])
        if v.get('stop_id') and StopRequest(ref, v['stop_id'], grant['grant_id']).confirms(msg.get('stop_command_id'), sample):
            acks.append((grant['task_id'], 'cancel', v['stop_id']))
        if phase != 'cleared' or msg.get('retired') is not True:
            return
        arrival = SegmentArrival(ref, sample.active_grant_id, sample)
        if not arrival.confirms(ref, grant['grant_id'], grant['points'][-1]):
            self.hold(name, 'clearance pose or stop unconfirmed')
            return
        v.update(station=grant['end'], grant=None, settled=grant['grant_id'])
        self.fleet.update(name, v['station'], sample.soc, self.clock())
        self.event('grant_cleared', name, task_id=job.id, grant_id=grant['grant_id'], station=v['station'],
                   stopped=sample.stopped, pose=list(sample.pose), boot=v['boot'])
        acks.append((grant['task_id'], 'goal', grant['command_id']))
        v.pop('stop_id', None)
        if grant['op'] == 'handling':
            cargo[job.id] = name if expected else grant['end']
        if v.get('cancel'):
            job.loaded = sample.cargo_id == job.id
            self.finish_cancel(name, job)
        elif v['station'] == v['intent']['goal']:
            event = dict(robot=name, task_id=job.execution_id, station=v['station'], event='arrived')
            if grant['op'] == 'handling':
                event.update(event='handling_done', cargo_id=job.id, loaded=bool(expected))
            self.fleet.on_route(event, self.clock())
            v['intent'] = None

    def finish_cancel(self, name, job):
        v = self.vehicles[name]
        self.fleet.fail(job, job.cancel_reason, cancelled=True)
        v.update(cancel=False, intent=None)

    def schedule(self, now):
        absent = {name for name in self.homes if not self.fresh(name)}
        positions = {n: v['pose'] for n, v in self.vehicles.items() if n not in absent and not v['grant']}
        self.fleet.clear_departed_workstations(positions)
        self.fleet.update_charger_occupancy(positions)
        supplied = {key for key, loc in self.core.traffic['cargo'].items() if loc == self.fleet.jobs[key].goals[0]}
        for intent in self.fleet.tick(now, feedback_unavailable=absent, supplied=supplied):
            self.vehicles[intent['robot']]['intent'] = intent

    @staticmethod
    def footprint(pose):
        # Conservative circular envelope for the configured virtual unloaded/loaded peer.
        return occupied_cells([pose[:2]], radius=VIRTUAL_RADIUS_M)

    def next_command(self, name):
        v = self.vehicles[name]
        grant = v['grant']
        job = self.fleet.jobs.get(self.fleet.robots[name].job)
        if not job:
            return
        if grant:
            if v.get('cancel') and not v.get('stop_id'):
                v['stop_id'] = uid()
                return dict(op='stop', cancel=True, command_id=v['stop_id'], task_id=grant['task_id'],
                            job=job.id, robot=name, boot=v['boot'], grant_id=grant['grant_id'],
                            generation=grant['generation'], map_version=self.version)
            return
        if v.get('cancel'):
            self.finish_cancel(name, job)
            return
        intent = v['intent']
        if not intent or v['phase'] != 'idle':
            return
        if any(not other['safe'] for other in self.vehicles.values()):
            return
        route = self.graph.route(v['station'], intent['goal'])
        end = next((i for i in range(1, len(route)) if route[i] in self.stops), len(route)-1)
        nodes = route[:end+1]
        points = [tuple(v['pose'])]
        directions = {edge in self.graph.reverse_edges for edge in zip(nodes, nodes[1:])}
        if len(directions) > 1:
            v['reason'] = 'direction change requires a configured holding point'
            return
        for edge in zip(nodes, nodes[1:]):
            points.extend(self.graph.vehicle_edge_points(edge))
        if len(points) == 1:
            points.append(points[0])
        cells = occupied_cells([p[:2] for p in points], radius=VIRTUAL_RADIUS_M)
        for other_name, other in self.vehicles.items():
            if name == other_name:
                continue
            occupied = (set(map(tuple, other['grant']['cells'])) if other['grant'] else self.footprint(other['pose']))
            if not cells.isdisjoint(occupied):
                if v.get('waiting_for') != other_name:
                    self.event('grant_wait', name, task_id=job.id, owner=other_name, conflict_cells=len(cells & occupied))
                v['waiting_for'] = other_name
                return
        v['waiting_for'] = None
        v['generation'] += 1
        ident = VehicleIdentity(name, self.map_name, str(v['boot']))
        ref = ExecutionRef(ident, intent['task_id'], uid())
        motion = AuthorizedMotion(ref, uid(), v['generation'], tuple(points), self.lease, .5,
                                  drive_reverse=True in directions)
        if intent.get('action'):
            HandlingCommand(ref, intent['action'], intent['goal'], intent['cargo_id'])
        grant = dict(op='handling' if intent.get('action') else 'segment', job=job.id, task_id=ref.execution_id,
                     robot=name, boot=v['boot'], map_version=self.version, command_id=ref.command_id,
                     grant_id=motion.grant_id, generation=motion.grant_sequence, nodes=nodes, end=nodes[-1],
                     points=list(motion.points), lease_s=motion.lease_s, max_speed_mps=motion.max_speed_mps,
                     drive_reverse=motion.drive_reverse,
                     control_seq=v['generation'], action=intent.get('action'), cargo_id=intent.get('cargo_id'))
        v['grant'] = {**grant, 'cells': sorted(cells)}
        self.event('grant_committed', name, task_id=job.id, grant_id=motion.grant_id, nodes=nodes,
                   cells=len(cells), generation=v['generation'], command_id=ref.command_id)
        return grant

    def rejected(self, name, error):
        with self.lock:
            count = self.rejections.get(name, {}).get('count', 0)
            self.rejections[name] = dict(count=count+1, reason=str(error), receive_mono_ns=time.perf_counter_ns())

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(dict(server=self.session, revision=self.core.revision, map_name=self.map_name, map_version=self.version,
                        fenced=self.core.fenced, storage_fault=self.core.failed, stops=sorted(self.stops), rejected=self.rejections,
                        vehicles={n: {**v, 'online': self.clock()-self.heard.get(n, -math.inf) <= self.freshness,
                                      'feedback_ready': self.fresh(n)} for n, v in self.vehicles.items()},
                        jobs={k: dict(state=j.state, goals=j.goals, robot=j.robot, next_robot=j.next_robot, loaded=j.loaded,
                                      execution_id=j.execution_id) for k, j in self.fleet.jobs.items()},
                        cargo=dict(self.core.traffic['cargo']), workstations=dict(self.fleet.workstations),
                        chargers=dict(self.fleet.chargers), audit=self.fleet.events[-60:]))

    def close(self):
        self.core.close()
