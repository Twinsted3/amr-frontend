"""Independent RoboKit commissioning peer. Only simulated appliances on loopback."""
import argparse
import zipfile
import json
import math
import os
import sys
import re
from http.server import BaseHTTPRequestHandler
import struct
import select
import socketserver
import threading
import time
import zlib
from collections import deque
from collections.abc import MutableMapping

if __package__:
    from .robokit_incidents import incidents
    from .robokit_laser import recordings, inspect_archive
    from .robokit_peer import Handler, Vehicle
    from .robokit_motion import Motion
    from .robokit_floor import PalletRack
    from .robokit_equipment import Equipment, EquipmentObserver, DRAFT, READS, WRITES, check, number, map_token, grayscale_png
else:
    from robokit_incidents import incidents
    from robokit_laser import recordings, inspect_archive
    from robokit_peer import Handler, Vehicle
    from robokit_motion import Motion
    from robokit_floor import PalletRack
    from robokit_equipment import Equipment, EquipmentObserver, DRAFT, READS, WRITES, check, number, map_token, grayscale_png


if __package__ == 'console.sim':
    from ..vehicle_orders import ADDITIONAL, FEATURE, QUEUE, RECEIPT, SUBMISSION, VehicleOrders
else:
    if not __package__:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from vehicle_orders import ADDITIONAL, FEATURE, QUEUE, RECEIPT, SUBMISSION, VehicleOrders


def scan_map(workshop=False):
    if workshop:
        if __package__:
            from .robokit_survey import survey_scan
        else:
            from robokit_survey import survey_scan
        return survey_scan()
    points = [{'x': i / 10, 'y': y} for i in range(-20, 201) for y in (-3, 12)]
    points += [{'x': x, 'y': i / 10} for i in range(-30, 121) for x in (-2, 20)]
    return {'header': {'mapName': 'scan_01', 'version': '1.0.6', 'resolution': 0.05}, 'normalPosList': points}


def trajectory(edge, *, linear=False):
    # Evaluate the controller's own SMAP, never ask the service for its planned polyline.
    start, end = edge['startPos']['pos'], edge['endPos']['pos']
    if 'controlPos1' not in edge or 'controlPos2' not in edge:
        return [(end['x'], end['y'])]
    a, b = edge['controlPos1'], edge['controlPos2']
    if linear and edge['className']=='DegenerateBezier' and all(
            abs(p[k] - (start[k]+i*(end[k]-start[k])/3))<=1e-8
            for i,p in enumerate((a,b),1) for k in ('x','y')):
        # The cubic is exactly a line with uniform parametrisation. Its
        # endpoint gives identical motion without 48 redundant float pairs.
        return [(end['x'],end['y'])]

    def sample(t, key):
        s = 1 - t
        return s**3 * start[key] + 3 * s * s * t * a[key] + 3 * s * t * t * b[key] + t**3 * end[key]

    return [(sample(i / 48, 'x'), sample(i / 48, 'y')) for i in range(1, 49)]


class CompactMaps(MutableMapping):
    """Per-controller SMAP documents. Keep the original nested JSON shape at the wire boundary."""

    def __init__(self):
        self._data = {}
        self.generation=0

    def __len__(self):
        return len(self._data)

    def __iter__(self):
        return iter(self._data)

    def __contains__(self, name):
        return name in self._data

    def __getitem__(self, name):
        return json.loads(zlib.decompress(self._data[name]))

    def __setitem__(self, name, document):
        encoded = json.dumps(document, allow_nan=False, separators=(',', ':')).encode()
        self._data[name] = zlib.compress(encoded, 1)
        self.generation+=1

    def __delitem__(self, name):
        del self._data[name]
        self.generation+=1


class Controller(Motion, Vehicle):
    def __init__(self, number, version, speed, drop_reply=False):
        super().__init__(speed, drop_reply)
        self.identity = {
            'id': f'DEV-{number}',
            'vehicle_id': f'V{number}',
            'model': 'SFL-CDD20-Y',
            'version': f'3.{version+3}.0',
            'netprotocol_version': 'v1.2.0',
            'current_map': '',
            'current_map_md5': '',
        }
        self.station = ''
        self.points, self.edges, self.maps = {}, set(), {}
        self.x = self.y = self.angle = 0.0
        self.reloc_status = self.loadmap_status = 0
        self.scanning = False
        self.build_at = self.jog_until = 0.0
        self.soc, self.charging, self.attached = 0.85, False, False
        self.drain = 0.001
        self.fork.update(fork_pressure_actual=0.0, fork_height=0.085)
        self.reverse = set()
        self.tracks = {}
        self.docks = {}
        self.pallet_recognition = True
        self.reach_limit = 0.0
        self.track = deque()
        self.operations = []
        self.load = False
        self.delay = 0.0
        self.height_target = None
        self.charge_rate = 0.12
        self.debug = None
        self.nav = 0
        self.stations = []
        self.audit = None
        self.equipment = Equipment()
        self.relay_feedback = None
        self.edge_names = {}
        self.stock = set()
        self.unsupported = set(DRAFT)
        self.shape_target = ''
        self.push_options = {}
        self.push_id = 19301
        self.needs_location_confirmation = False
        self.scan_type = 0
        self.spatial_maps = False
        self.legacy_scan_udp = False
        self.raw_index_reply = None
        self.raw_scans = {}
        self.effects = None
        self.omit = set()
        self.faults = set()
        self.incident = None
        self.commands = {}
        self.align_points = set()
        self.zone = None
        self.append_routes = False
        self.replies = None
        self.business = self.order_log = None
        self.init_motion()

    def note_unlock(self):
        (host, port), name = self.owner
        self.equipment.history.append(
            dict(
                ip=host,
                port=port,
                nick_name=name,
                type=0,
                desc='',
                time_t=self.equipment.lock_at,
                time_t_unlock=int(time.time()),
            )
        )

    def tasks(self, ids=None):
        reply = super().tasks(ids)
        if self.queue:
            reply.update(source_name=self.queue[0]['source_id'], target_name=self.queue[0]['id'])
        return reply

    def tick(self):
        now = time.monotonic()
        if self.equipment.observer:
            self.equipment.observer.advance(self, now)
        manual_complete = False
        if self.height_target is not None and not any(self.emergency.values()):
            diff = self.height_target - self.fork['fork_height']
            done = (
                self.lift_step(self.height_target, max(0.0, now - self.last), self.load)
                if self.kinematic
                else None
            )
            if not self.kinematic:
                step = max(0.0, now - self.last) * 0.8
                self.fork['fork_height'] += math.copysign(min(abs(diff), step), diff)
                if abs(diff) <= step:
                    done = 0.0
            if done is not None:
                self.height_target = None
                manual_complete = True
                self.trace_motion('height-stable')
        if self.debug and not any(self.emergency.values()):
            duration = min(now - self.last, self.debug['left'])
            self.debug['left'] -= duration
            self.angle += duration * self.debug['turn']
            self.x += duration * self.debug['vx'] * math.cos(self.angle)
            self.y += duration * self.debug['vx'] * math.sin(self.angle)
            self.station = ''
            if self.debug['left'] <= 0:
                self.nav = 4
                self.debug = None
                manual_complete = True
                self.trace_motion('debug-stop')
        if self.charging:
            self.soc = min(1.0, self.soc + (now - self.last) * self.charge_rate)
        if self.last < self.jog_until:
            dt = min(now, self.jog_until) - self.last
            self.angle += self.turn * dt
            self.x += self.velocity * dt * math.cos(self.angle)
            self.y += self.velocity * dt * math.sin(self.angle)
            self.station = ''
            if now >= self.jog_until:
                manual_complete = True
                self.trace_motion('jog-stop')
        elapsed = max(0.0, now - self.last)
        self.last = now
        self.advance(elapsed)
        if self.incident:
            self.incident.observe(self)
        if manual_complete:
            # The last step cannot rely on another request or a graceful process exit.
            self.checkpoint(True)
        elif self.charging or self.debug or self.height_target is not None or self.jog_until > now:
            self.trace_motion('sample')
            self.checkpoint()

    def station_rows(self):
        return self.stations

    def status(self):
        s = super().status()
        if self.relay_feedback and 6003 not in self.unsupported:
            # 1012.electric is optional. The relay is not an emergency input.
            value = self.equipment.relay
            s[1012] = dict(s[1012], electric=int(value) if self.relay_feedback == 'number' else value)
        if self.queue:
            velocity = self.linear_speed if self.moving() else 0.0
            omega = self.yaw_speed if self.moving() else 0.
            s[1005].update(vx=velocity, w=omega, is_stop=abs(velocity) < 1e-6 and abs(omega)<1e-6)
        s[1300]['maps'] = list(self.maps)
        s[1007].update(
            battery_level=self.soc,
            charging=self.charging,
            auto_charge=self.attached,
            current=20.0 if self.charging else 0.0,
            voltage=24.0,
        )
        s[1020] = dict(
            task_type=7 if self.nav else 0, task_status=self.nav, containers=self.equipment.loaded_bins()
        )
        if self.queue:
            first = self.queue[0]
            s[1020].update(task_type=3, task_status=self.history[first['task_id']], target_id=first['id'])
        if self.debug:
            s[1005].update(is_stop=False, vx=self.debug['vx'], w=self.debug['turn'])
        if self.jog_until > time.monotonic():
            s[1005].update(is_stop=False, vx=self.velocity, w=self.turn)
        s[1025] = {'slam_status': self.scan_type if self.scanning else 0}
        return s

    def push(self):
        with self.lock:
            data = super().push()
            if self.relay_feedback == 'conflict' and 'electric' in data:
                data['electric'] = not data['electric']
            data.update(
                slam_status=self.scan_type if self.scanning else 0,
                task_type=7 if self.nav else 0,
                task_status=self.nav,
            )
            if self.queue:
                data.update(task_type=3, task_status=self.history[self.queue[0]['task_id']])
            for key in self.omit:
                data.pop(key, None)
            return data

    def enqueue(self, moves):
        if 'drop-before' in self.faults:
            self.faults.remove('drop-before')
            return None
        if 'reject-once' in self.faults:
            self.faults.remove('reject-once')
            return dict(ret_code=40003)
        # 3066 requires unique task IDs. A previous receipt is queried via
        # 1110. Replaying all or part of a batch cannot yield a fresh 13066.
        if isinstance(moves, list) and any(
            isinstance(m, dict) and isinstance(m.get('task_id'), str)
            and (m['task_id'] in self.history or m['task_id'] in self.commands)
            for m in moves
        ):
            return {'ret_code': 40003}
        if (
            not self.reloc_status
            or self.scanning
            or self.charging
            or any(self.emergency.values())
            or self.alarms['fatals']
            or self.alarms['errors']
            or self.fork.get('fork_auto_flag') is not True
            or self.reloc_status != 1
            or self.loadmap_status != 1
            or self.equipment.chain_end > time.monotonic()
            or self.debug
            or time.monotonic() < self.jog_until
            or self.blocked
            or not isinstance(moves, list)
            or not moves
            or (self.queue and not self.append_routes)
        ):
            return {'ret_code': 40001}
        depth = len(self.queue)
        if depth and (
            not self.moving() or self.load or self.cargo is not None or self.attached
            or any(t.get('operation') for t in self.queue)
            or any(not isinstance(t, dict) or t.get('operation') for t in moves)
            or any(self.history[t['task_id']] != (2 if i == 0 else 1) for i, t in enumerate(self.queue))
        ):
            return {'ret_code': 40001}
        start, seen, loaded = self.queue[-1]['id'] if depth else self.station, set(), self.load
        previous = self.commands.get(self.finished, {})
        at_reach = self.fork.get('forward_val') != 0 or self.fork.get('forward_in_place') is not True
        nodes = [start] + [m.get('id') if isinstance(m, dict) else None for m in moves]
        if not all(isinstance(key, str) for key in nodes):
            return {'ret_code': 40001}
        if self.zone and any(self.point_zones.get(k) != self.zone for k in nodes):
            return {'ret_code': 40001}
        cell = self.docks.get(nodes[-1])
        leaving = self.docks.get(start)
        if any(node in self.docks for node in nodes[1:-1]):
            return {'ret_code': 40001}
        if cell or leaving:
            # Validate against the map actually installed in this controller.
            path = cell['ingress'] if cell else leaving['egress']
            if nodes != path or any(
                not number(m.get('max_speed'))
                or not 0 < m['max_speed'] <= 0.28
                or m.get('method') != ('backward' if cell else 'forward')
                for m in moves
            ):
                return {'ret_code': 40001}
        if cell:
            op = 'ForkUnload' if loaded else 'ForkLoad'
            height = cell.get('fork_zero_m', 0.0) + cell['dropoff_height_m' if loaded else 'pickup_height_m']
            target = moves[-1]
            if (
                target.get('operation') != op
                or not number(target.get('end_height'))
                or abs(target['end_height'] - height) > 0.00001
                or cell.get('kind', 'transfer') not in ('transfer', 'dropoff' if loaded else 'pickup')
                or (
                    not loaded
                    and (
                        target.get('recognize', False) is not cell.get('recognition', True)
                        or not number(target.get('start_height'))
                        or abs(
                            target['start_height'] - cell.get('fork_zero_m', 0.0) - cell['dropoff_height_m']
                        )
                        > 0.00001
                    )
                )
            ):
                return {'ret_code': 40001}
        for m in moves:
            if not isinstance(m, dict) or set(m) - {
                'id',
                'source_id',
                'task_id',
                'operation',
                'method',
                'max_speed',
                'fork_mid_height',
                'start_height',
                'end_height',
                'recognize',
                'recfile',
                'fork_dist',
            }:
                return {'ret_code': 40001}
            target, uid = m.get('id'), m.get('task_id')
            if 'fork_dist' in m or m.get('operation') == 'ForkForward' or at_reach:
                dist = m.get('fork_dist')
                if not (
                    len(moves) == 1
                    and not loaded
                    and self.reach_limit
                    and number(dist)
                    and 0 <= dist <= self.reach_limit
                    and m.get('operation') == 'ForkForward'
                    and isinstance(uid, str)
                    and uid
                    and uid not in self.history
                    and not {'start_height', 'end_height', 'fork_mid_height', 'recognize'}.intersection(m)
                ):
                    return {'ret_code': 40001}
                if at_reach:
                    if not (
                        set(m) == {'source_id', 'id', 'task_id', 'operation', 'fork_dist'}
                        and self.fork['forward_in_place'] is True
                        and self.fork['forward_val'] > 0
                        and dist == 0
                        and m['source_id'] == target == 'SELF_POSITION'
                        and self.station
                        and previous.get('id') == self.station
                        and previous.get('operation') == 'ForkForward'
                        and previous.get('fork_dist') == self.fork['forward_val']
                        and self.history.get(self.finished) == 4
                    ):
                        return {'ret_code': 40001}
                    continue
                if dist < 0.01 or self.types.get(target) != 'LocationMark':
                    return {'ret_code': 40001}
            if (
                not isinstance(uid, str)
                or not uid
                or uid in seen
                or uid in self.history
                or m.get('source_id') != start
                or (start, target) not in self.edges
                or (
                    self.equipment.obstacles
                    and self.equipment.obstructed(
                        [self.points[start], *self.tracks[start, target]], m.get('fork_dist', 0.0)
                    )
                )
                or self.edge_names.get((start, target)) in self.equipment.disabled
            ):
                return {'ret_code': 40001}
            direction = 'backward' if (start, target) in self.reverse else 'forward'
            if m.get('method', direction) != direction or (
                'max_speed' in m and not (number(m['max_speed']) and 0 < m['max_speed'] <= 1.5)
            ):
                return {'ret_code': 40001}
            height = m.get('operation') == 'ForkHeight'
            if 'recognize' in m and (
                m.get('operation') != 'ForkLoad'
                or type(m['recognize']) is not bool
                or not self.pallet_recognition
            ):
                return {'ret_code': 40001}
            if 'recfile' in m and not (
                m.get('recognize') is True
                and isinstance(m['recfile'], str)
                and m['recfile'].startswith('shelf/')
                and m['recfile'].endswith('.shelf')
                and m['recfile'] in self.equipment.resources
            ):
                return {'ret_code': 40001}
            if any(
                k in m and (not number(m[k]) or not 0.085 <= m[k] <= 1.6)
                for k in ('fork_mid_height', 'start_height', 'end_height')
            ):
                return {'ret_code': 40001}
            if any(k in m for k in ('start_height', 'end_height')) and m.get('operation') not in (
                'ForkLoad',
                'ForkUnload',
                'ForkHeight',
            ):
                return {'ret_code': 40001}
            if height and (
                loaded
                or not {'fork_mid_height', 'end_height'}.intersection(m)
                or self.types[target] != 'LocationMark'
            ):
                return {'ret_code': 40001}
            if 'fork_mid_height' in m and (
                not (loaded or height) or not 0.085 <= m['fork_mid_height'] <= 1.6
            ):
                return {'ret_code': 40001}
            if m.get('operation', 'Wait') not in ('Wait', 'ForkHeight', 'ForkForward'):
                if (
                    self.types[target] != 'ActionPoint'
                    or m is not moves[-1]
                    or m['operation'] != ('ForkUnload' if loaded else 'ForkLoad')
                    or not 0.085 <= m.get('end_height', -1) <= 1.6
                    or 'start_height' not in m
                    or (m['start_height'] > m['end_height']) is not loaded
                    or m['start_height'] == m['end_height']
                ):
                    return {'ret_code': 40001}
            start = target
            seen.add(uid)
        try:
            consume = self.business and self.business.permit(moves, self)
        except (ValueError, KeyError, TypeError):
            return {'ret_code': 40003}
        if not depth:
            self.track.clear()
            self.phase = None
        if self.zone and self.kinematic:
            if not depth:
                self.through.clear()
            self.through.update(m['task_id'] for m in moves[:-1])
        for m in moves:
            self.commands[m['task_id']] = m.copy()
            self.history[m['task_id']] = 1 if self.queue else 2
            self.queue.append(m)
        if consume:
            self.business.finish('released')
        self.trace_motion('accepted', moves[0])
        if self.audit:
            # Acceptance on the controller clock after validation and enqueue, even for a lost reply.
            record = dict(
                accepted_ns=time.perf_counter_ns(), wall_ns=time.time_ns(),
                depth=depth, before=[m['task_id'] for m in self.queue[:depth]],
                before_states=[self.history[m['task_id']] for m in self.queue[:depth]],
                moves=moves, map=self.identity['current_map_md5'],
                positions=[self.history[m['task_id']] for m in moves],
                **({'business': self.business.status()} if consume else {}),
                source=moves[0]['source_id'], target=moves[-1]['id'],
                vehicle=self.identity['vehicle_id'],
                ids=[m['task_id'] for m in moves],
            )
            print(json.dumps(record), file=self.audit, flush=True)
        if 'fail-first' in self.faults:
            self.faults.remove('fail-first')
            self.fail_segment('injected-failure')
        if depth and 'drop-append' in self.faults:
            self.faults.discard('drop-append')
            return None
        if depth and 'fail-parent' in self.faults:
            self.faults.discard('fail-parent')
            self.fail_after_stop = self.queue[0]['task_id']
        if self.drop_reply:
            self.drop_reply = False
            return None
        return {'ret_code': 0}

    def request(self, channel, op, data, address, *, sequence=None, order_frame=None):
        if self.delay:
            time.sleep(self.delay)
        if self.incident:
            self.incident.before_query(self, op)
        with self.lock:
            first = self.queue[0] if self.queue else None
            if op in (4350, 4351, 4352) and 'miss-obstacle' in self.faults:
                self.faults.discard('miss-obstacle')
                self.trace_motion('obstacle-request-lost')
                return None
            monitor = self.equipment.observer
            target = monitor.target(op, data) if monitor else ''
            if op == 6900 and isinstance(data, dict) and (SUBMISSION in data or RECEIPT in data or ADDITIONAL in data or QUEUE in data):
                # Only the on-board business application consumes this namespace.
                # Device writes and manual IO keep their normal stopped-only checks.
                if not (self.business and self.state_file and channel == 19210 and self.owner
                        and self.owner[0][0] == address[0] and not self.debug and self.jog_until <= time.monotonic()):
                    return {'ret_code': 40020}
                self.calls[op] += 1
                previous = json.loads(json.dumps(self.business.export()))
                changed = self.business.receive(data, sequence, self)
                if changed:
                    try:
                        self.checkpoint(True)
                    except Exception:
                        self.business.restore(previous, self.identity['vehicle_id'])
                        raise
                    self.order_event('stored', seq=sequence, receipt=self.business.status(), rx=order_frame,
                                     pending=[m['task_id'] for m in self.queue], soc=self.soc,
                                     waiting=[r['task_id'] for r in self.business.waiting()],
                                     station=self.station, charging=self.charging, attached=self.attached)
                    if 'drop-order-write' in self.faults:
                        self.faults.remove('drop-order-write')
                        return None
                return {'ret_code': 0}
            result = self.dispatch(channel, op, data, address)
            if op == 3059 and data == ['getDisablePath']:
                # The road status query shares a command number with both
                # switches. Keep its trace and normal ticking, but never
                # reset speed or force an unchanged full vehicle snapshot.
                self.trace_motion('rpc-3059')
                return result
            if op == 1900 and self.business and isinstance(result, dict):
                result = dict(result)
                result.pop(RECEIPT, None)
                result.pop(ADDITIONAL, None)
                result[QUEUE] = self.business.inventory(self.identity['vehicle_id'])
            if op == 1900 and self.business and isinstance(result, dict) and self.business.current:
                result[RECEIPT] = self.business.status()
                if self.business.others:
                    result[ADDITIONAL] = self.business.additional()
                if 'drop-order-read' in self.faults:
                    self.faults.remove('drop-order-read')
                    return None
            if target and isinstance(result, dict) and not result.get('ret_code') and target not in monitor.stalled:
                monitor.applied(op, sequence, data)
            if op == 1019 and self.equipment.obstacles and 'shift-obstacle' in self.faults:
                self.faults.discard('shift-obstacle')
                result = json.loads(json.dumps(result))
                result['user_objects'][0]['objects'][0]['start_x'] += 0.5
            if (op in WRITES or channel != 19204 and op not in READS and op != 4011) and (
                result is None or not isinstance(result, dict) or not result.get('ret_code')
            ):
                if op in (3001, 3067, 6004) or not self.queue:
                    self.linear_speed = 0.0
                if op == 3067:
                    self.phase = None
                    self.track.clear()
                if op == 3001 and self.load and 'forget-previous' in self.faults:
                    self.faults.remove('forget-previous')
                    self.history.pop(self.finished, None)
                    self.finished = None
                    self.trace_motion('prior-forgotten')
                if self.effects and op in (1675, 1901, 1902, 1903, 1904, 4091, 4356, 4357, 6003, 6910):
                    equipment = self.equipment
                    print(
                        json.dumps(
                            dict(
                                at_ns=time.perf_counter_ns(),
                                vehicle=self.identity['vehicle_id'],
                                op=op,
                                sequence=sequence,
                                observer=monitor.read(self) if monitor else None,
                                battery=equipment.script_state['battery'],
                                indicator=equipment.script_state['indicator'],
                                relay=equipment.relay,
                                shelf=equipment.shelf,
                                goods=equipment.goods_shape,
                                projection=equipment.projection,
                                trace=equipment.trace,
                                recordings=sorted(equipment.recordings),
                                push=self.push_options,
                            )
                        ),
                        file=self.effects,
                        flush=True,
                    )
                self.trace_motion('rpc-' + str(op), first if op in (3001, 3002, 3067, 3068) else None)
                self.checkpoint(True)
                if target and target in monitor.lost:
                    monitor.lost.remove(target)
                    return None
                if op in (4350, 4351, 4352) and 'lost-obstacle' in self.faults:
                    self.faults.discard('lost-obstacle')
                    self.trace_motion('obstacle-reply-lost')
                    return None
                if op == 2002 and 'lost-location' in self.faults:
                    self.faults.discard('lost-location')
                    self.trace_motion('location-reply-lost')
                    return None
                if op == 6100 and 'lost-scan' in self.faults:
                    self.faults.discard('lost-scan')
                    self.trace_motion('scan-reply-lost')
                    return None
            return result

    def order_event(self, event, **payload):
        if self.order_log:
            record = dict(event=event, ns=time.perf_counter_ns(), vehicle=self.identity['vehicle_id'],
                          device=self.identity['id'], map=self.identity['current_map_md5'], **payload)
            print(json.dumps(record, ensure_ascii=False, separators=(',', ':')), file=self.order_log, flush=True)

    def dispatch(self, channel, op, data, address):
        with self.lock:
            self.tick()
            if channel == 19204 and op == 1780:
                check(self.raw_index_reply and type(data['index']) is int and data['index'] >= 0)
                return dict(list=list(self.raw_scans)[data['index'] :])
            if (
                channel == 19204
                and op == 1800
                and data.get('type') == 'users'
                and data.get('file_path') in self.raw_scans
            ):
                return self.raw_scans[data['file_path']]
            if op in READS or (op == 3059 and data == ['getDisablePath']):
                self.calls[op] += 1
                if op == 3059:
                    return self.equipment.write(self, op, data)
                return self.equipment.read(self, op, data)
            if op in WRITES:
                self.calls[op] += 1
                if (
                    not self.owner
                    or self.owner[0][0] != address[0]
                    or (channel == 19207 and self.owner[0] != address)
                ):
                    return {'ret_code': 40020}
                # 6901 publishes a fresh bin observation. Support it on a stopped,
                # paused queue without permitting motion or other device writes.
                detecting = (
                    op == 6901
                    and self.queue
                    and self.history.get(self.queue[0]['task_id']) == 3
                    and abs(self.linear_speed) < 1e-6
                    and self.height_target is None
                    and not any(self.emergency.values())
                )
                if detecting and 'paused-bin-busy' in self.faults:
                    self.faults.remove('paused-bin-busy')
                    return {'ret_code': 40102}
                if (
                    (self.queue and not detecting)
                    or self.debug
                    or self.charging
                    or self.jog_until > time.monotonic()
                ) and op != 3068:
                    return {'ret_code': 40102}
                monitor = self.equipment.observer
                if monitor and monitor.target(op, data) in monitor.stalled:
                    if op == 1675:
                        current = self.equipment.write(self, op, dict(data, type='getImage'))
                        return dict(current, type='setPoints')
                    if op == 6910:
                        return dict(api_type=data['api_type'], ret_code=0)
                    return {'ret_code': 0}
                if op == 6003 and self.relay_feedback == 'stuck':
                    check(type(data.get('status')) is bool)
                    return {'ret_code': 0}  # Simulate an ACK without switching the relay.
                return self.equipment.write(self, op, data)
            if op in (4005, 4006):
                if op == 4005 and (set(data) != {'nick_name'} or not isinstance(data['nick_name'], str)):
                    return dict(ret_code=40002)
                if op == 4006 and self.owner and self.owner[0] == address and not self.queue:
                    self.note_unlock()
                result = super().request(channel, op, data, address)
                if op == 4005 and result.get('ret_code') == 0:
                    self.equipment.lock_at = int(time.time())
                return result
            if op == 1110 and 'task_ids' in data:
                ids = data['task_ids']
                check(isinstance(ids, list) and all(isinstance(x, str) and x for x in ids))
            if op in (1007, 1020) and data.get('simple') is True:
                key = 'battery_level' if op == 1007 else 'task_status'
                self.calls[op] += 1
                return {key: self.status()[op][key]}
            if channel == 19204 and op == 1025:
                self.calls[op] += 1
                result = self.status()[1025]
                if data.get('return_resultmap'):
                    result['resultmap'] = (
                        json.dumps(scan_map(getattr(self, "survey_fixture", False))) if self.build_at and time.monotonic() >= self.build_at else ''
                    )
                return result
            if channel == 19207 and op == 4011:
                self.calls[op] += 1
                return self.maps.get(data.get('map_name'), {'ret_code': 40051})
            if op == 3051:
                self.calls[op] += 1
                if not self.owner or self.owner[0][0] != address[0]:
                    return dict(ret_code=40020)
                if self.equipment.obstacles:
                    return dict(ret_code=40001)
                start = self.station
                check(
                    start
                    and data.get('source_id', start) == start
                    and set(data) <= {'source_id', 'id', 'task_id'}
                )
                path = self.equipment.route(self, start, data['id'])
                key = data.get('task_id') or 'local-' + str(time.time_ns())
                check(isinstance(key, str) and len(path) == 1)
                return self.enqueue([dict(source_id=start, id=path[0], task_id=key)])
            if channel == 19206 and op in (3055, 3056, 3058, 3003):
                if not self.owner or self.owner[0][0] != address[0] or self.queue:
                    return {'ret_code': 40020}
                self.calls[op] += 1
                if op == 3003 and self.debug:
                    self.debug = None
                    self.nav = 6
                    return {}
                if (
                    self.debug
                    or op == 3003
                    or self.scanning
                    or self.equipment.obstacles
                    or any(self.emergency.values())
                ):
                    return {'ret_code': 40001}
                if op == 3055:
                    vx, w = data['vx'], 0
                    duration = data['dist'] / abs(vx)
                elif op == 3056:
                    vx, w = 0, data['vw']
                    duration = data['angle'] / abs(w)
                else:
                    w = data['rot_speed']
                    vx = w * data['rot_radius']
                    duration = math.radians(data['rot_degree']) / abs(w)
                self.debug = dict(left=duration, turn=w, vx=vx)
                self.nav = 2
                return {}
            if channel == 19204 or channel == 19206:
                return super().request(channel, op, data, address)
            self.calls[op] += 1
            bad = {'ret_code': 40001}
            if (
                not self.owner
                or self.owner[0][0] != address[0]
                or (channel == 19207 and self.owner[0] != address)
            ):
                return {'ret_code': 40020}
            if channel == 19210 and op == 6004:
                check(type(data['status']) is bool)
                self.emergency['soft_emc'] = data['status']
                self.jog_until = 0
                self.height_target = None
                if self.debug:
                    self.debug = None
                    self.nav = 6
                return {}
            if self.queue:
                return bad
            if op == 2025 and isinstance(data, bytes):
                if not self.spatial_maps:
                    return {'ret_code': 40000}
                try:
                    data = inspect_archive(data)
                except (ValueError, zipfile.BadZipFile):
                    return bad
            if (
                channel == 19210
                and op == 6100
                and not self.scanning
                and not self.equipment.obstacles
                and (
                    data in ({'slam_type': 1, 'real_time': False}, {'slam_type': 2, 'real_time': True})
                    or self.spatial_maps
                    and data
                    in (
                        {'slam_type': 3, 'real_time': False},
                        {'slam_type': 4, 'real_time': True},
                        {'slam_type': 4, 'real_time': False},
                    )
                )
            ):
                self.scan_type = data['slam_type']
                self.scan_start = time.monotonic()
                self.scanning, self.build_at = True, 0
                self.raw_scans = recordings(self) if self.scan_type in (3, 4) else {}
            elif channel == 19210 and op == 6101 and self.scanning:
                self.scanning, self.build_at = False, time.monotonic() + 0.35
            elif op in (4010, 2025) and isinstance(data, dict) and 'header' in data:
                name = data['header']['mapName']
                check(isinstance(name, str) and re.fullmatch('[A-Za-z0-9_-]+', name))
                if self.scanning or name in self.maps or op == 2025 and self.equipment.obstacles:
                    return bad
                self.maps[name] = data
                if op == 2025:
                    self.load_map(name)
            elif channel == 19205 and op == 2022 and data.get('map_name') in self.maps:
                name = data['map_name']
                self.load_map(name)
            elif channel == 19205 and op == 2002 and self.points:
                xy = (data.get('x', self.x), data.get('y', self.y))
                key = min(self.points, key=lambda k: math.dist(xy, self.points[k]))
                if self.zone and self.point_zones.get(key) != self.zone:
                    return bad
                if math.dist(xy, self.points[key]) > 0.09:
                    return bad
                self.x, self.y = self.points[key]
                self.angle, self.station = data.get('angle', self.angles[key]), key
                self.reloc_status = 2 if self.needs_location_confirmation else 1
            elif channel == 19205 and op == 2004:
                self.reloc_status = 0
            elif channel == 19205 and op == 2000:
                self.jog_until = 0
            elif channel == 19205 and op == 2010 and not self.emergency['soft_emc']:
                if self.equipment.obstacles and (data['vx'] or data['w']):
                    return bad
                self.velocity, self.turn = data['vx'], data['w']
                self.jog_until = time.monotonic() + data['duration'] / 1000
            elif channel == 19210 and op == 6040 and 0.08 <= data.get('height', -1) <= 1.6:
                self.height_target = data['height']
            elif channel == 19210 and op == 6041:
                self.height_target = None
            elif channel == 19210 and op == 6005 and self.attached:
                check(
                    type(data['status']) is bool and (not data['status'] or not any(self.emergency.values()))
                )
                self.charging = data['status']
                if self.business:
                    self.business.power(self.charging, self.soc, self.finished)
            else:
                return bad
            return {'ret_code': 0}

    def load_map(self, name):
        check(not self.equipment.obstacles)
        doc = self.maps[name]
        points = {p['instanceName']: (p['pos']['x'], p['pos']['y']) for p in doc['advancedPointList']}
        angles = {p['instanceName']: p.get('dir', 0) for p in doc['advancedPointList']}
        types = {p['instanceName']: p['className'] for p in doc['advancedPointList']}
        stations = [dict(id=k, x=x, y=y, r=angles[k], type=types[k]) for k, (x, y) in points.items()]
        tracks, names, reverse = {}, {}, set()
        for e in doc['advancedCurveList']:
            pair = (e['startPos']['instanceName'], e['endPos']['instanceName'])
            check(pair not in tracks and all(k in points for k in pair))
            tracks[pair] = trajectory(e,linear=bool(self.zone))
            names[pair] = e.get('instanceName', '-'.join(pair))
            if any(
                prop.get('key') == 'direction' and prop.get('int32Value') == 1
                for prop in e.get('property', [])
            ):
                reverse.add(pair)
        self.align_points = {p['instanceName'] for p in doc['advancedPointList'] if p.get('ignoreDir') is False}
        self.point_zones = {p['instanceName']: p.get('zone') for p in doc['advancedPointList']}
        self.point_roles = {p['instanceName']: p.get('role') for p in doc['advancedPointList']}
        self.points, self.angles, self.stations, self.types = points, angles, stations, types
        self.docks = {p['instanceName']: p['workcell'] for p in doc['advancedPointList'] if 'workcell' in p}
        self.tracks, self.reverse, self.edge_names, self.edges = tracks, reverse, names, set(tracks)
        self.stock = {k for k in points if types[k] == 'ActionPoint' and k.startswith('P')}
        self.identity.update(current_map=name, current_map_md5=map_token(doc))
        self.station, self.loadmap_status, self.reloc_status = '', 1, 0
        self.equipment.disabled.clear()


def scan_png(peer):
    # Progressively reveal the same synthetic floor boundary returned by 1025.
    with peer.lock:
        if not peer.scanning:
            return None
        progress = min(1.0, 0.12 + (time.monotonic() - peer.scan_start) / 12)
        x, y = peer.x, peer.y
    workshop = getattr(peer, 'survey_fixture', False)
    w, h = 560, 360
    rows = [bytearray([18]) * w for _ in range(h)]

    def plot(x, y, color, size):
        if workshop:
            col, line = int((x + 110) * 1.7), int((95 - y) * 1.7)
        else:
            col, line = int((x + 3) * 22), int((13 - y) * 21)
        for r in range(max(0, line - size), min(h, line + size + 1)):
            for c in range(max(0, col - size), min(w, col + size + 1)):
                rows[r][c] = color

    for i in range(0, w, 22):
        for r in range(0, h, 4):
            rows[r][i] = 46
    pts = scan_map(workshop)['normalPosList']
    for p in pts[: int(len(pts) * progress)]:
        plot(p['x'], p['y'], 216, 1)
    plot(x, y, 255, 4)
    return grayscale_png(rows)


class ScanHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        png = scan_png(self.server.peer) if self.path == '/slam' else None
        if not png:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'image/png')
        self.send_header('Content-Length', str(len(png)))
        self.end_headers()
        self.wfile.write(png)


class LoopbackServer(socketserver.ThreadingTCPServer):
    # POSIX may retain the previous controller's TIME_WAIT sockets after a trial.
    # Never enable SO_REUSEPORT or Windows address sharing.
    allow_reuse_address = os.name == 'posix'


class Station:
    def __init__(self, base, number=1, version=2, speed=1.0, drop_reply=False, init_peer=None):
        if not 20000 <= base <= 65438 or not 0 < speed <= 20 or version not in (1, 2):
            raise ValueError('模拟车参数无效')
        self.peer = Controller(number, version, speed, drop_reply)
        if init_peer:
            init_peer(self.peer)
        self.servers = []
        self.stop = threading.Event()
        try:
            for port in (19204, 19205, 19206, 19207, 19210, 19213, 19301):
                here = ('127.0.0.1', base + port - 19204)
                try:
                    s = LoopbackServer(here, ScanHandler if port == 19213 else Handler)
                except OSError as exc:
                    raise OSError(exc.errno, f'V{number} cannot listen at {here} for {port}: {exc}') from exc
                s.daemon_threads = True
                s.peer, s.stop, s.channel, s.version = self.peer, self.stop, port, version
                s.timeout = 0.15
                self.servers.append(s)
            self.listener = threading.Thread(target=self.serve, daemon=True)
            self.listener.start()
        except Exception:
            self.close()
            raise

    def serve(self):
        while not self.stop.is_set():
            for server in select.select(self.servers, [], [], 0.1)[0]:
                server.handle_request()
            # Accepted controller work outlives a TCP connection. Advance the same
            # monotonic clock even with no subscribers, without generating new requests.
            peer = self.peer
            with peer.lock:
                if self.stop.is_set() or time.monotonic() - peer.last < 0.075:
                    continue
                if (
                    peer.queue
                    or peer.charging
                    or peer.debug
                    or peer.height_target is not None
                    or peer.last < peer.jog_until
                    or peer.incident
                    or peer.equipment.observer is not None
                ):
                    peer.tick()
                if (
                    peer.motion_log
                    and peer.station
                    and peer.finished
                    and not peer.queue
                    and not any(getattr(peer, 'clients', {}).values())
                ):
                    # An arrived vehicle can be waiting at a gate without a queued
                    # segment. Record its actual position during a service outage.
                    peer.trace_motion('sample')

    def close(self):
        self.stop.set()
        if hasattr(self, 'listener'):
            self.listener.join()
        for server in self.servers:
            server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='隔离环境无图 TCP 控制器')
    parser.add_argument('--base', type=int, default=24004)
    parser.add_argument('--zone', choices=('B', 'Y', 'G'), help='独立车队颜色及本组虚拟货架')
    parser.add_argument('--append-routes', action='store_true')
    parser.add_argument('--business-log', help='仅在分区独立车上启用车端待执行订单和持久化回证')
    parser.add_argument('--reply-log', help='只记录 3066 及可对账的 1110 发送时间')
    parser.add_argument('--first', type=int, default=1)
    parser.add_argument('--count', type=int, default=1)
    parser.add_argument('--version', type=int, choices=(1, 2), default=2)
    parser.add_argument('--speed', type=float, default=1.0)
    parser.add_argument('--charge-rate', type=float, default=0.12, help='模拟每秒电量增幅')
    parser.add_argument('--drop-reply', action='store_true')
    parser.add_argument(
        '--fault',
        action='append',
        choices=[
            'drop-before',
            'reject-once',
            'fail-first',
            'fail-parent',
            'drop-append',
            'drop-order-write',
            'drop-order-read',
            'no-pallet',
            'no-recognition',
            'lost-scan',
            'lost-location',
            'miss-obstacle',
            'lost-obstacle',
            'shift-obstacle',
            'no-pressure',
            'lose-suffix',
            'forget-previous',
            'bin-offline',
            'paused-bin-busy',
            'reach-stuck',
        ],
        default=[],
        help='一次性故障，由虚拟控制器独立触发',
    )
    parser.add_argument('--accept-log', help='独立记录本进程控制器接单时刻')
    parser.add_argument('--wire-log', help='按连接记录独立模拟器收到和发出的完整帧，仅用于隔离协议复核')
    parser.add_argument('--initial-shelf', action='store_true', help='从预装标准货架描述启动隔离控制器')
    parser.add_argument('--equipment-observer', action='store_true', help='回环车发布独立设备观测，使用 1900 自定义数据')
    observed = ('1675', '1901', '1902', '1903', '1904', '4356', '4357',
                'record_start', 'record_end', 'replay', 'replay_end')
    parser.add_argument('--stalled-effect', action='append', choices=observed, default=[])
    parser.add_argument('--lost-effect', action='append', choices=observed, default=[])
    parser.add_argument('--effect-log', help='模拟选配设备实际状态，仅供独立事后核对')
    parser.add_argument('--drain', type=float, default=0.001)
    parser.add_argument('--start-low', action='store_true', help='每四车第三辆以低电启动')
    parser.add_argument('--initial-soc', action='append', default=[], metavar='V1=0.35', help='首次启动时按车设置电量')
    parser.add_argument('--without', type=int, nargs='+', default=[], help='模拟未安装的接口编号')
    parser.add_argument('--omit', nargs='+', default=[], help='19301 省略字段，主动查询仍保留')
    parser.add_argument(
        '--relay-feedback',
        choices=('reported', 'stuck', 'number', 'conflict'),
        help='隔离试验中为普通继电器提供 electric 状态，或注入卡滞、类型错误、推送相反。默认省略该字段',
    )
    parser.add_argument('--push-id', type=int, choices=(19301, 9301), default=19301)
    parser.add_argument('--draft', choices=('goods', 'shelf'), help='显式选取争议页候选，并指定 4356 的清除对象')
    parser.add_argument('--recognition-reply', type=int, choices=(11675, 11676), default=11675)
    parser.add_argument('--projection-reply', type=int, choices=(11675, 11672), default=11675)
    parser.add_argument('--legacy-location', action='store_true', help='旧版定位等待 2003 确认')
    parser.add_argument('--legacy-scan-udp', action='store_true', help='旧版 19301 映射端口上的 UDP 扫图试验')
    parser.add_argument('--spatial-maps', action='store_true', help='模拟 3D 扫图与 ZIP 上传')
    parser.add_argument('--raw-index-reply', type=int, help='隔离样例对 1780 约定的响应编号，非官方编号')
    parser.add_argument('--inventory', help='独立模拟货架，JSON 为站点到唯一 RFID 正整数的映射')
    parser.add_argument('--motion-log', help='控制器运动、作业、充电和终态记录')
    parser.add_argument('--track-dir', help='长稳专用，位置样本分车存储，运动事件仍记入 motion-log')
    parser.add_argument('--archive-traces', action='store_true', help='隔离长稳按文件无损压缩位置和动作记录')
    parser.add_argument('--mirror-traces', action='store_true', help='另存普通日志供逐字节比较')
    parser.add_argument('--navigation-error-mm', action='append', default=[])
    parser.add_argument('--alignment-error-mm', action='append', default=[])
    parser.add_argument('--disturb', action='append', default=[], metavar='V1=empty-lock', help='单车在途故障')
    parser.add_argument('--state-dir', help='控制器独立恢复目录，禁止与调度库共用')
    parser.add_argument('--manual-parking', help='单车停机检修演练，恢复时从已取消的路中位置人工移回普通站')
    parser.add_argument('--ready-file', help='监听全部建立后，在新文件内写入进程号')
    parser.add_argument('--exit-on-stdin-close', action='store_true', help='随本次隔离部署的父进程管道关闭而退出')
    parser.add_argument('--forget-history', action='store_true', help='重启时清空任务记录，保留地图、位置和货态')
    parser.add_argument('--survey-fixture', action='store_true', help='返回带仿真标记的车间扫描点云')
    parser.add_argument('--kinematic', action='store_true', help='采用限速、加减速及参考叉高速度')
    parser.add_argument('--without-recognition', action='store_true', help='模拟未安装托盘识别功能的控制器')
    parser.add_argument('--reach-limit', type=float, help='仿真前移轴行程（米），默认未安装')
    parser.add_argument(
        '--stored-map', action='append', default=[], metavar='V2=sample.smap', help='在指定模拟车预存独立 SMAP 文件，不激活'
    )
    args = parser.parse_args()
    if args.exit_on_stdin_close and (not sys.stdin or sys.stdin.isatty()):
        parser.error('请通过隔离场景启动器运行')
    if args.reach_limit is not None and not 0.01 <= args.reach_limit <= 0.30:
        parser.error('隔离样例的前移行程须为 0.01 到 0.30 m')
    if args.track_dir and (not args.motion_log or not os.path.isdir(args.track_dir)):
        parser.error('分车轨迹需要 motion-log 和独立的试验目录')
    if args.archive_traces and not (args.track_dir and args.exit_on_stdin_close):
        parser.error('压缩记录需要分车轨迹和受监督的正常停止')
    if args.mirror_traces and not args.archive_traces:
        parser.error('双写核对需要启用压缩记录')
    try:
        disturbances = incidents(args.disturb)
        if __package__:
            from .robokit_alignment import deviations
        else:
            from robokit_alignment import deviations
        navigation = deviations(args.navigation_error_mm)
        alignment = deviations(args.alignment_error_mm)
        if (navigation or alignment) and not (args.zone and args.kinematic):
            raise ValueError('工位偏差需要车间标速控制器')
    except ValueError as exc:
        parser.error(str(exc))
    if args.initial_shelf and not (args.equipment_observer and args.draft == 'shelf' and not args.state_dir):
        parser.error('预装货架仅用于新建的货架回读试验')
    if (args.stalled_effect or args.lost_effect) and not args.equipment_observer:
        parser.error('设备故障试验需要独立设备观测')
    if args.legacy_scan_udp and args.version != 1:
        parser.error('UDP 只在旧版场景启用')
    if args.raw_index_reply is not None and not (args.spatial_maps and 1 <= args.raw_index_reply <= 65535):
        parser.error('须指定隔离的 3D 响应编号')
    if args.forget_history and not args.state_dir:
        parser.error('丢历史试验需指定控制器恢复目录')
    if args.manual_parking and (not args.state_dir or args.count != 1 or args.forget_history):
        parser.error('人工移车需要单车原控制器状态和段历史')
    levels = {}
    existing = {}
    for item in args.stored_map:
        key, sep, path = item.partition('=')
        if not sep or not re.fullmatch(r'V[1-9][0-9]{0,2}', key) or args.state_dir:
            parser.error('预存地图仅用于全新模拟车，须指定 V2=sample.smap')
        with open(path, 'r', encoding='utf-8-sig') as f:
            document = json.load(f)
        name = document['header']['mapName']
        if not re.fullmatch('[A-Za-z0-9_-]{1,120}', name) or name in existing.setdefault(key, {}):
            parser.error('预存地图名无效或重复')
        existing[key][name] = document
    for item in args.initial_soc:
        name, sep, value = item.partition('=')
        if (
            not sep
            or not re.fullmatch(r'V[1-9][0-9]{0,2}', name)
            or name in levels
            or not re.fullmatch(r'0\.\d{1,6}|1(?:\.0{1,6})?', value)
            or not 0 < float(value) <= 1
        ):
            parser.error('初始电量应为不重复的 V1=0.35，取值大于 0 且不超过 1')
        levels[name] = float(value)
    if not 0 < args.drain <= 0.004:
        parser.error('模拟每段耗电量无效')
    if not 1 <= args.count <= 100:
        parser.error('车辆数须为 1 至 100')
    if not 0 < args.charge_rate <= 1:
        parser.error('模拟补能速率无效')
    if args.business_log and not (args.state_dir and args.zone and args.reply_log):
        parser.error('车端业务队列要求独立分区、持久化与回证日志')
    business_log = open(args.business_log, 'x', encoding='utf8') if args.business_log else None
    audit = open(args.accept_log, 'x', encoding='utf8') if args.accept_log else None
    trace = open(args.wire_log, 'x', encoding='utf8') if args.wire_log else None
    archive = None
    if args.archive_traces:
        if __package__:
            from .robokit_recording import TraceArchive
        else:
            from robokit_recording import TraceArchive

        archive = TraceArchive(args.track_dir, args.motion_log, args.first, args.count, args.mirror_traces)
        motions = archive.motion
    else:
        motions = open(args.motion_log, 'x', encoding='utf8') if args.motion_log else None
    effects = open(args.effect_log, 'x', encoding='utf8') if args.effect_log else None

    rack = PalletRack(args.inventory, args.zone) if args.inventory else None
    replies = open(args.reply_log, 'x', encoding='utf8') if args.reply_log else None

    def configure(peer):
        peer.rack = rack
        peer.zone = args.zone
        peer.append_routes = args.append_routes
        if args.append_routes:
            peer.identity.setdefault('features', []).append(dict(name='loopback.append-3066', active=True))
        if business_log:
            peer.business, peer.order_log = VehicleOrders(), business_log
            peer.identity.setdefault('features', []).append(dict(name=FEATURE, active=True))
        peer.replies = replies
        peer.incident = disturbances.get(peer.identity['vehicle_id'])
        if args.count > 1 and (not args.state_dir or args.zone):
            # Workshop controllers persist complete, versioned sidecar documents.
            peer.maps = CompactMaps()
        peer.maps.update(existing.get(peer.identity['vehicle_id'], {}))
        peer.legacy_scan_udp = args.legacy_scan_udp
        peer.spatial_maps = args.spatial_maps
        peer.raw_index_reply = args.raw_index_reply
        peer.image_replies = {1676: args.recognition_reply, 1675: args.projection_reply}
        peer.motion_log = motions
        if args.track_dir:
            number = int(peer.identity['vehicle_id'][1:])
            peer.track_log = archive.track(number) if archive else open(
                os.path.join(args.track_dir, f'V{number}.bin'), 'xb', buffering=0
            )
            peer.track_log.write(struct.pack('<4sI', b'RKT1', number))
        peer.kinematic = args.kinematic
        peer.survey_fixture = args.survey_fixture
        peer.navigation_error = navigation.get(peer.identity['vehicle_id'], 0.0)
        peer.alignment_error = alignment.get(peer.identity['vehicle_id'], 0.0)
        peer.pallet_recognition = not args.without_recognition
        peer.reach_limit = args.reach_limit or 0.0
        peer.faults.update(args.fault)
        peer.trace_output = trace
        peer.effects = effects
        if args.equipment_observer:
            peer.equipment.observer = EquipmentObserver(args.stalled_effect, args.lost_effect)
        peer.relay_feedback = args.relay_feedback
        if args.draft:
            # A local fixture module in the optional 1000 features list. Both frame versions support
            # either profile, and neither profile changes the empty 4356 request or its reply.
            peer.identity.setdefault('features', []).append(dict(name='loopback.4356.' + args.draft, active=True))
            if args.draft == 'goods':
                peer.equipment.goods_shape = 'fixture'
            peer.unsupported.clear()
            peer.shape_target = args.draft
        if args.initial_shelf:
            peer.equipment.shelf = 'shelf/standard.shelf'
        peer.unsupported.update(args.without)
        peer.omit.update(args.omit)
        peer.push_id = args.push_id
        peer.needs_location_confirmation = args.legacy_location
        if args.start_low and int(peer.identity['vehicle_id'][1:]) % 4 == 3:
            peer.soc = 0.18
        if peer.identity['vehicle_id'] in levels:
            peer.soc = levels[peer.identity['vehicle_id']]
        peer.drain = args.drain
        peer.audit = audit
        peer.charge_rate = args.charge_rate
        if args.state_dir:
            peer.restore(args.state_dir, args.forget_history)
            if args.manual_parking:
                target = args.manual_parking
                if (
                    peer.station
                    or peer.queue
                    or peer.load
                    or peer.attached
                    or peer.charging
                    or peer.history.get(peer.finished) not in (5, 6)
                    or peer.types.get(target) != 'LocationMark'
                    or peer.fork.get('fork_pressure_actual') != 0
                    or any(peer.emergency.values())
                ):
                    raise ValueError('仅支持无未决动作且已空载停在路中的独立控制器')
                peer.station = target
                peer.x, peer.y = peer.points[target]
                peer.angle = peer.angles[target]
                peer.trace_motion('maintenance-parked')
            peer.checkpoint(True)

    peers = [
        Station(args.base + 100 * i, args.first + i, args.version, args.speed, args.drop_reply, configure)
        for i in range(args.count)
    ]
    if rack:
        rack.verify([station.peer for station in peers])
    if args.ready_file:
        with open(args.ready_file, 'x', encoding='ascii') as marker:
            print(os.getpid(), file=marker)
    print(f'{len(peers)} controllers ready on loopback', flush=True)
    try:
        if args.exit_on_stdin_close:
            while os.read(sys.stdin.fileno(), 1):
                pass
        else:
            threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for peer in peers:
            peer.stop.set()
        for peer in peers:
            peer.close()
            with peer.peer.lock:
                peer.peer.checkpoint(True)
        if archive:
            archive.finish()
