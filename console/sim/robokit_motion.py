"""Fixture dynamics and restart state, wholly on the controller side of the socket."""
from collections import deque
import json
import math
import os
import struct
from pathlib import Path
import threading
import time

if __package__:
    from .robokit_steering import route
    from .robokit_alignment import fine_position, misaligned, offset
else:
    from robokit_steering import route
    from robokit_alignment import fine_position, misaligned, offset

WRITE_LOCK = threading.Lock()


class Motion:
    def init_motion(self):
        self.phase = None
        self.cargo = None
        self.rack = None
        self.motion_log = None
        self.track_log = None
        self.charge_start = None
        self.state_file = None
        self.last_trace = 0.0
        self.kinematic = False
        self.navigation_error = self.alignment_error = 0.0
        self.linear_speed = 0.0
        self.last_saved = 0.0
        self.map_snapshot = None
        self.through = set()
        self.yaw_speed=0.
        self.fork.update(forward_val=0.0, forward_in_place=True)
        self.deleted_history = False

    def checkpoint(self, force=False):
        if not self.state_file:
            return
        now = time.monotonic()
        if not force and now - self.last_saved < 0.20:
            return
        keys = (
            'station',
            'x',
            'y',
            'angle',
            'reloc_status',
            'loadmap_status',
            'history',
            'finished',
            'queue',
            'commands',
            'operations',
            'fork',
            'load',
            'soc',
            'attached',
            'charging',
            'phase',
            'cargo',
            'emergency',
            'alarms',
            'blocked',
            'height_target',
            'scan_type',
            'scanning',
        )
        data = {k: getattr(self, k) for k in keys}
        # Write the bulky immutable maps only on changes. Each checkpoint
        # refers to an already durable controller-local generation.
        maps = self.maps if self.maps else {}
        if self.zone and maps:
            generation = maps.generation if hasattr(maps,'generation') else tuple((k, id(v)) for k, v in maps.items())
            if not self.map_snapshot or self.map_snapshot[0] != generation:
                version = time.time_ns()
                path = self.state_file.with_suffix(f'.{version}.maps')
                with path.open('x', encoding='utf8') as f:
                    f.write(json.dumps(dict(maps), allow_nan=False, separators=(',', ':')))
                    f.flush()
                    os.fsync(f.fileno())
                self.map_snapshot = (generation, version)
            maps = None
        record = dict(
            schema=1,
            map_generation=self.map_snapshot[1] if maps is None else None,
            zone=self.zone,
            reach_limit=self.reach_limit,
            inventory=self.rack.snapshot() if self.rack else None,
            identity=self.identity,
            maps=maps,
            stock=sorted(self.stock),
            track=list(self.track),
            through=sorted(self.through),
            state=data,
            disabled=sorted(self.equipment.disabled),
            obstacles=self.equipment.obstacles,
            push=self.equipment.persistent_push,
            containers=self.equipment.containers,
            recorded_ns=time.time_ns(),
        )
        if self.business:
            record['business_orders'] = self.business.export()
        if self.equipment.observer:
            record['optional_devices'] = self.equipment.save_optional(self.shape_target)
        temp = self.state_file.with_suffix('.tmp')
        with temp.open('w', encoding='utf8') as dst:
            json.dump(record, dst, allow_nan=False, separators=(',', ':'))
            dst.flush()
            os.fsync(dst.fileno())
        temp.replace(self.state_file)
        self.last_saved = now

    def restore(self, folder, forget):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.state_file = folder / (self.identity['vehicle_id'] + '.json')
        if not self.state_file.exists():
            if forget:
                raise ValueError('丢历史重启需要原控制器状态')
            return
        state = json.loads(self.state_file.read_text(encoding='utf8'))
        if state.get('reach_limit', 0.0) != self.reach_limit:
            raise ValueError('恢复时不得更换前移机构或行程')
        if bool(state.get('inventory')) != bool(self.rack):
            raise ValueError('恢复时不得切换虚拟库位模式')
        if self.rack:
            self.rack.restore(state['inventory'])
        if state['schema'] != 1 or any(
            state['identity'][k] != self.identity[k] for k in ('id', 'vehicle_id', 'model', 'version')
        ):
            raise ValueError('控制器状态与设备身份不符')
        if self.zone != state.get('zone'):
            raise ValueError('虚拟车分色与原库不符')
        saved = state['maps']
        if saved is None:
            version = int(state['map_generation'])
            path = self.state_file.with_suffix(f'.{version}.maps')
            saved = json.loads(path.read_text(encoding='utf8'))
        if hasattr(self.maps,'generation'):
            self.maps.clear()
            self.maps.update(saved)
            generation=self.maps.generation
        else:
            self.maps=saved
            generation=tuple((k,id(v)) for k,v in self.maps.items())
        if state['maps'] is None:
            self.map_snapshot = (generation,version)
        name = state['identity']['current_map']
        if name:
            self.load_map(name)
            if self.identity['current_map_md5'] != state['identity']['current_map_md5']:
                raise ValueError('控制器保存的地图与版本不一致')
        self.stock = set(state['stock'])
        self.track = deque(state['track'])
        self.through = set(state.get('through', []))
        self.equipment.disabled = set(state['disabled'])
        self.equipment.obstacles = state.get('obstacles', {})
        self.push_options = self.equipment.persistent_push = state['push']
        self.equipment.containers = state['containers']
        if bool(self.equipment.observer) != ('optional_devices' in state):
            raise ValueError('恢复时不得切换独立设备观测配置')
        if self.equipment.observer:
            self.equipment.restore_optional(self, state['optional_devices'])
        for key in (
            'station',
            'x',
            'y',
            'angle',
            'reloc_status',
            'loadmap_status',
            'history',
            'finished',
            'queue',
            'commands',
            'operations',
            'fork',
            'load',
            'soc',
            'attached',
            'charging',
            'phase',
            'cargo',
            'emergency',
            'alarms',
            'blocked',
            'height_target',
            'scan_type',
            'scanning',
        ):
            setattr(self, key, state['state'][key])
        if 'business_orders' in state:
            if not self.business:
                raise ValueError('原控制器有待执行订单记录，不得移除车端模块')
            self.business.restore(state['business_orders'], self.identity['vehicle_id'])
        # A reboot never resumes a motion or control connection by itself.
        self.owner = None
        self.height_target = None
        self.jog_until = 0
        self.last = time.monotonic()
        self.scan_start = self.last
        if forget:
            self.history.clear()
            self.commands.clear()
            self.queue.clear()
            self.track.clear()
            self.finished = self.phase = None
            self.deleted_history = True
        elif self.queue:
            self.history[self.queue[0]['task_id']] = 3
        self.trace_motion('boot-forgot' if forget else 'boot-restored')

    def trace_motion(self, event, seg=None):
        if not self.motion_log:
            return
        ts = time.monotonic()
        if event == 'sample' and ts - self.last_trace < 0.075:
            return
        self.last_trace = ts
        stamp = time.perf_counter_ns()
        if self.track_log:
            # Per-vehicle append-only records. Keep the same sampling cadence as the full JSON witness.
            self.track_log.write(struct.pack('<Qdd', stamp, self.x, self.y))
            if event == 'rpc-6005':
                self.charge_start = self.soc if self.charging else None
            if event == 'sample':
                if self.charging and self.charge_start is not None and self.soc > self.charge_start:
                    event = 'charge-increase'
                    self.charge_start = None
                else:
                    return
        if not seg and self.queue:
            seg = self.queue[0]
        s = seg or {}
        row = dict(
            ns=stamp,
            vehicle=self.identity['vehicle_id'],
            device=self.identity['id'],
            map=self.identity.get('current_map_md5'),
            event=event,
            task_id=s.get('task_id'),
            source=s.get('source_id'),
            target=s.get('id'),
            operation=s.get('operation'),
            recognition_file=s.get('recfile'),
            phase=(self.phase or {}).get('name'),
            status=self.history.get(s.get('task_id')),
            position=[round(self.x, 5), round(self.y, 5), round(self.angle, 6)],
            station=self.station,
            vx=round(self.linear_speed, 5),
            omega=round(self.yaw_speed, 6),
            height=round(self.fork['fork_height'], 5),
            reach=self.fork.get('forward_val'),
            reach_done=self.fork.get('forward_in_place'),
            kg=self.fork.get('fork_pressure_actual'),
            cargo=self.cargo,
            soc=round(self.soc, 6),
            contact=self.attached,
            charging=self.charging,
            queue=len(self.queue),
        )
        with WRITE_LOCK:
            print(json.dumps(row, separators=(',', ':')), file=self.motion_log, flush=True)

    def stage(self, name, seconds=0.0):
        self.phase = dict(name=name, remaining=seconds)
        self.trace_motion(name)

    def lift_step(self, target, seconds, carrying):
        delta = target - self.fork['fork_height']
        # SFL-CDD20-Y nominal lift/lower rates (m/s) at loaded and empty endpoints.
        rate = (0.115 if carrying else 0.170) if delta > 0 else (0.160 if carrying else 0.125)
        scale = 1.0 if self.kinematic else max(1.0, self.speed / 1.5)
        duration = abs(delta) / (rate * scale)
        if seconds + 1e-10 < duration:
            self.fork['fork_height'] += math.copysign(seconds * rate * scale, delta)
            return None
        self.fork['fork_height'] = target
        return max(0.0, seconds - duration)

    def fail_segment(self, reason):
        self.linear_speed = 0.0
        for idx, row in enumerate(self.queue):
            self.finished = row['task_id']
            self.history[self.finished] = 6 if idx else 5
            self.trace_motion('cancel-tail' if idx else reason, row)
        self.phase = None
        self.track.clear()
        self.queue.clear()
        self.checkpoint(True)

    def complete_segment(self):
        segment = self.queue.pop(0)
        self.finished = segment['task_id']
        self.history[self.finished] = 4
        if not (self.kinematic and self.zone):
            self.soc = max(0.0, self.soc - self.drain)
        self.through.discard(self.finished)
        self.attached = self.types.get(self.station) == 'ChargePoint'
        self.trace_motion('completed', segment)
        self.phase = None
        if (self.queue and self.incident and not self.incident.fired
                and self.incident.kind==('loaded-failure' if self.load else 'empty-failure')):
            self.incident.fired=True
            self.linear_speed=0.0
            self.trace_motion('fault-at-stop',self.queue[0])
            self.fail_segment('injected-failure')
            return
        if self.queue and getattr(self, 'fail_after_stop', None) == self.finished:
            self.fail_after_stop = None
            self.fail_segment('injected-failure')
            return
        if self.queue and 'lose-suffix' in self.faults:
            self.faults.remove('lose-suffix')
            for entry in self.queue:
                self.history.pop(entry['task_id'])
                self.commands.pop(entry['task_id'])
            self.queue.clear()
            self.trace_motion('forgot-suffix', segment)
        if self.queue:
            self.history[self.queue[0]['task_id']] = 2
        else:
            self.linear_speed = 0.0
        self.checkpoint(True)

    def workshop_drive(self, segment, dt, reverse, vmax):
        phase = self.phase
        if not self.track:
            path, exit_speed = route(self,segment,vmax)
            if segment["id"] in self.docks and segment.get("operation") in ("ForkLoad", "ForkUnload"):
                path[-1] = offset(self, segment["id"], self.navigation_error)
            self.track.extend(path)
            phase.update(rolling=len(path)>1,full_size=len(path),exit_speed=exit_speed, pivot=False)
            self.trace_motion('reverse' if reverse else 'forward')
        while self.track and dt > 1e-9:
            x, y = self.track[0]
            dx, dy = x - self.x, y - self.y
            length = math.hypot(dx, dy)
            if length < 1e-8:
                self.x, self.y = self.track.popleft()
                continue
            bearing = math.remainder(math.atan2(dy, dx) + (math.pi if reverse else 0),math.tau)
            delta = math.remainder(bearing-self.angle,math.tau)
            if abs(delta)>.041:
                # Only at a verified station, never roll sideways at a discontinuity.
                self.linear_speed=0.
                if not phase.get('pivot'):
                    phase['pivot']=True
                    self.trace_motion('pivot')
                self.yaw_speed=math.copysign(.55,delta)
                step=min(dt,abs(delta)/.55)
                self.angle=math.remainder(self.angle+math.copysign(.55*step,delta),math.tau)
                dt-=step
                continue
            self.yaw_speed=0.
            self.angle=bearing
            step=min(.025,dt)
            arc=phase.get('rolling') and len(self.track) < phase['full_size']
            if arc and not phase.get('arc_started'):
                phase['arc_started']=True
                self.trace_motion('bend')
            exit_speed=phase.get('exit_speed',0.)
            if len(self.queue)==1 and not arc:
                exit_speed=0.
            # Stop at any new cut target. A curved interior was reserved before departure.
            limit=.68 if arc else vmax
            velocity=min(vmax,limit,abs(self.linear_speed)+.55*step,math.sqrt(exit_speed**2+1.5*length))
            self.linear_speed=-velocity if reverse else velocity
            if arc and self.track:
                self.yaw_speed=math.copysign(velocity/1.30,phase.setdefault("turn_sign",delta))
            travel=min(length,velocity*step)
            self.equipment.distance+=travel
            self.soc=max(0.,self.soc-travel*(.00055 if self.load else .0004))
            dt=max(0.,dt-travel/velocity)
            self.station=''
            if self.attached:
                self.attached=False
                self.trace_motion('undocked')
            if travel<length:
                self.x+=travel*dx/length
                self.y+=travel*dy/length
            else:
                self.x,self.y=self.track.popleft()
        if self.track:
            return None
        if phase.get('rolling'):
            self.trace_motion('bend-exit')
        else:
            self.station=segment['id']
        if not phase.get('exit_speed') or len(self.queue)==1:
            self.linear_speed=0.
        return dt

    def drive(self, segment, dt):
        key = segment['source_id'], segment['id']
        reverse = key in self.reverse
        vmax = min(self.speed, segment.get('max_speed', self.speed))
        if self.kinematic:
            vmax = min(vmax, .4 if reverse else 1.5 if self.load else 1.8)
            if self.zone:
                return self.workshop_drive(segment,dt,reverse,vmax)
        if not self.track:
            self.track.extend(self.tracks[key])
            self.trace_motion('reverse' if reverse else 'forward')
        while self.track and dt > 1e-9:
            x, y = self.track[0]
            dx, dy = x - self.x, y - self.y
            length = math.hypot(dx, dy)
            if length < 1e-9:
                self.x, self.y = self.track.popleft()
                continue
            bearing = math.atan2(dy, dx)
            self.angle = math.remainder(bearing + (math.pi if reverse else 0), math.tau)
            velocity = vmax
            step = dt
            if self.kinematic:
                # The acceleration and braking values are simulation inputs. Never use them as site data.
                step = min(0.025, dt)
                remaining = length + sum(math.dist(a, b) for a, b in zip(self.track, list(self.track)[1:]))
                braking = math.sqrt(2 * 0.75 * remaining) if len(self.queue) == 1 else vmax
                velocity = min(vmax, abs(self.linear_speed) + 0.55 * step, braking)
            self.linear_speed = -velocity if reverse else velocity
            travel = min(length, velocity * step)
            self.equipment.distance += travel
            dt = max(0.0, dt - travel / velocity)
            self.station = ''
            if self.attached:
                self.attached = False
                self.trace_motion('undocked')
            if travel < length:
                self.x += travel * dx / length
                self.y += travel * dy / length
            else:
                self.x, self.y = self.track.popleft()
        if self.track:
            return None
        self.station = segment['id']
        return dt

    def advance(self, dt):
        self.yaw_speed=0.
        if not self.queue:
            self.phase = None
            self.linear_speed = 0.0
            return
        if (
            not self.moving()
            or any(self.emergency.values())
            or self.alarms['errors']
            or self.alarms['fatals']
        ):
            self.linear_speed = 0.0
            self.trace_motion('sample')
            return
        while dt > 1e-9 and self.queue:
            segment = self.queue[0]
            op = segment.get('operation')
            if self.phase is None:
                self.stage('prepare')
            if self.phase['name'] == 'prepare':
                if 'start_height' in segment or op != 'ForkHeight' and 'fork_mid_height' in segment:
                    height = segment.get('start_height', segment.get('fork_mid_height'))
                    self.linear_speed = 0.0
                    dt = self.lift_step(height, dt, self.load)
                    if dt is None:
                        break
                if segment['id'] == 'SELF_POSITION':
                    self.linear_speed = 0.0
                    self.stage('settling', 0.15)
                elif segment.get('recognize'):
                    self.stage('recognizing', 0.25)
                else:
                    self.stage('drive')
            if self.phase['name'] == 'recognizing':
                length = min(dt, self.phase['remaining'])
                self.phase['remaining'] -= length
                dt -= length
                if self.phase['remaining'] > 0:
                    break
                if 'no-recognition' in self.faults or self.rack and not self.rack.contains(segment['id']):
                    self.faults.discard('no-recognition')
                    self.fail_segment('recognition-failed')
                    break
                self.trace_motion('recognized', segment)
                self.stage('drive')
            if self.phase['name'] == 'drive':
                available = dt
                dt = self.drive(segment, dt)
                if op == 'ForkHeight' and 'fork_mid_height' in segment:
                    self.lift_step(segment['fork_mid_height'], available - (dt or 0.0), False)
                if dt is None:
                    break
                boundary = self.zone and self.kinematic and segment['task_id'] not in self.through
                if (len(self.queue) == 1 or boundary) and self.station in self.align_points and not op:
                    delta = math.remainder(self.angles[self.station] - self.angle, math.tau)
                    if abs(delta) > .00001:
                        self.linear_speed = 0.0
                        self.stage('aligning', abs(delta) / .55)
                        continue
                if len(self.queue) > 1 and not op and not boundary:
                    self.complete_segment()
                    continue
                self.linear_speed = 0.0
                # A successful RPC/arrival cannot skip settling or a workcell operation.
                dwell = 0.15 if op or self.types[segment['id']] == 'ChargePoint' else 0.025
                if segment['id'] in self.docks and op in ('ForkLoad', 'ForkUnload'):
                    if self.zone and self.kinematic:
                        self.trace_motion('navigation-measured', segment)
                        if misaligned(self, segment, math.inf):
                            self.fail_segment('navigation-out-of-range')
                            break
                        self.stage('fine-position')
                        continue
                    dwell = max(dwell, self.docks[segment['id']].get('service_s', 8.0))
                if op == 'ForkHeight' and 'fork_mid_height' in segment:
                    self.stage('finish-mid-height', dwell)
                else:
                    self.stage('settling', dwell)
            if self.phase['name'] == 'fine-position':
                dt = fine_position(self, segment, dt)
                if dt is None:
                    break
            if self.phase['name'] == 'aligning':
                delta = math.remainder(self.angles[self.station] - self.angle, math.tau)
                step = min(dt, self.phase['remaining'])
                self.yaw_speed=math.copysign(.55,delta)
                self.angle = math.remainder(self.angle + math.copysign(.55 * step, delta), math.tau)
                self.phase['remaining'] -= step
                dt -= step
                if self.phase['remaining'] > 1e-8:
                    break
                self.yaw_speed=0.
                self.angle = self.angles[self.station]
                self.trace_motion('aligned', segment)
                self.stage('settling', .15)
            if self.phase['name'] == 'finish-mid-height':
                dt = self.lift_step(segment['fork_mid_height'], dt, False)
                if dt is None:
                    break
                self.stage('settling', self.phase['remaining'])
            if self.phase['name'] == 'settling':
                length = min(dt, self.phase['remaining'])
                self.phase['remaining'] -= length
                dt -= length
                if self.phase['remaining'] > 0:
                    break
                if op in ('ForkLoad', 'ForkUnload'):
                    if op == 'ForkLoad' and 'no-pallet' in self.faults:
                        self.faults.remove('no-pallet')
                        self.fail_segment('missing-pallet')
                        break
                    self.stage('lifting' if op == 'ForkLoad' else 'lowering')
                elif op == 'ForkHeight' and 'end_height' in segment:
                    self.stage('arrival-height')
                elif op == 'ForkForward':
                    self.fork['forward_in_place'] = False
                    self.stage('extending' if segment['fork_dist'] else 'retracting')
                else:
                    self.complete_segment()
                    continue
            if self.phase['name'] == 'arrival-height':
                dt = self.lift_step(segment['end_height'], dt, False)
                if dt is None:
                    break
                self.trace_motion('height-stable')
                self.complete_segment()
                continue
            if self.phase['name'] in ('extending', 'retracting'):
                # Configurable reach is a local fixture, 0.1 m/s is an experiment parameter.
                target = segment['fork_dist']
                delta = target - self.fork['forward_val']
                duration = abs(delta) / 0.1
                if dt < duration:
                    self.fork['forward_val'] += math.copysign(0.1 * dt, delta)
                    break
                dt -= duration
                self.fork.update(forward_val=target, forward_in_place='reach-stuck' not in self.faults)
                self.trace_motion('reach-feedback')
                self.complete_segment()
                continue
            if self.phase['name'] in ('lifting', 'lowering'):
                dt = self.lift_step(segment['end_height'], dt, True)
                if dt is None:
                    break
                if self.rack:
                    if op == 'ForkLoad':
                        tag = self.rack.collect(self.station)
                        if tag is None:
                            self.fail_segment('rack-empty')
                            break
                        self.cargo = tag
                    else:
                        if not self.rack.deposit(self.station, self.cargo):
                            self.fail_segment('rack-occupied')
                            break
                        self.cargo = None
                self.operations.append((segment['task_id'], op))
                self.load = op == 'ForkLoad'
                if self.load and not self.rack:
                    self.stock.discard(self.station)
                    self.cargo = 'pallet-' + segment['task_id']
                elif not self.rack:
                    self.stock.add(self.station)
                    self.cargo = None
                self.fork['fork_pressure_actual'] = 250.0 if self.load else 0.0
                if self.load and 'no-pressure' in self.faults:
                    self.faults.remove('no-pressure')
                    self.fork['fork_pressure_actual'] = 0.0
                self.trace_motion('loaded' if self.load else 'unloaded', segment)
                self.complete_segment()
        if self.queue:
            self.trace_motion('sample')
            self.checkpoint()
