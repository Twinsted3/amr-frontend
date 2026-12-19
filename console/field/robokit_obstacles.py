"""Map-bound user obstacles. Device replies alone never release a protected area."""
import math
import time

from field.robokit_evidence import measured_position, require, stationary
from field.site_operations import finite


def vertices(d, pose=None):
    points = [[d['x' + str(i)], d['y' + str(i)]] for i in range(1, 5)]
    if pose:
        c, s = math.cos(pose['angle']), math.sin(pose['angle'])
        points = [[pose['x'] + c * x - s * y, pose['y'] + s * x + c * y] for x, y in points]
    return points


def matches(objects, expected):
    """1019 may enumerate edges in either direction or order. Check the geometry, not just names."""
    if not isinstance(objects, list) or len(objects) != len(expected):
        return False
    seen = set()
    for item in objects:
        if not isinstance(item, dict):
            return False
        name = item.get('name')
        edges = item.get('objects')
        if (
            not isinstance(name, str)
            or name not in expected
            or name in seen
            or not isinstance(edges, list)
            or len(edges) != 4
        ):
            return False
        seen.add(name)
        points = expected[name]
        remaining = list(zip(points, points[1:] + points[:1]))
        tolerance = min(0.001, min(math.dist(a, b) for a, b in remaining) / 100)
        for e in edges:
            if not isinstance(e, dict) or not all(
                finite(e.get(k)) for k in ('start_x', 'start_y', 'end_x', 'end_y')
            ):
                return False
            x, y = (e['start_x'], e['start_y']), (e['end_x'], e['end_y'])
            for pair in remaining:
                if any(
                    math.dist(x, a) <= tolerance and math.dist(y, b) <= tolerance
                    for a, b in (pair, pair[::-1])
                ):
                    remaining.remove(pair)
                    break
            else:
                return False
    return True


def before_change(objects, unchanged, names):
    """Bound the baseline for uncertain named removals, including out-of-band additions."""
    require(isinstance(objects, list) and len(objects) <= len(unchanged) + len(names), '请具名核对控制器上的所有未登记障碍物')
    seen = set()
    prior = unchanged.copy()
    for obj in objects:
        require(
            isinstance(obj, dict) and isinstance(obj.get('name'), str) and obj['name'] not in seen,
            '障碍物回读名称缺失或重复',
        )
        name = obj['name']
        seen.add(name)
        if name not in names:
            continue
        edges = obj.get('objects')
        require(isinstance(edges, list) and len(edges) == 4, '障碍物边界不完整')
        corners = set()
        for edge in edges:
            require(
                isinstance(edge, dict)
                and all(finite(edge.get(k)) for k in ('start_x', 'start_y', 'end_x', 'end_y')),
                '障碍物坐标无效',
            )
            corners.update(((edge['start_x'], edge['start_y']), (edge['end_x'], edge['end_y'])))
        require(len(corners) == 4, '障碍物四角不闭合')
        cx, cy = (sum(axis) / 4 for axis in zip(*corners))
        prior[name] = sorted(corners, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    require(matches(objects, prior), '请核对其他障碍物的名称、数量和几何')
    return prior


def protected_cells(owners):
    # Match the half-metre grid used for vehicle sweeps. Enclose the complete rectangle
    # including its interior. A rotated shape may reserve some additional space.
    cells = set()
    budget = 100000
    count = 0
    for record in owners.values():
        for points in record['items'].values():
            count += 1
            require(
                count <= 128
                and len(points) == 4
                and all(len(p) == 2 and all(finite(v) and abs(v) < 200000 for v in p) for p in points),
                '动态障碍物数量或坐标越界',
            )
            x, y = zip(*points)
            left, right = math.floor(2 * min(x)) - 1, math.ceil(2 * max(x)) + 1
            low, high = math.floor(2 * min(y)) - 1, math.ceil(2 * max(y)) + 1
            budget -= (right - left + 1) * (high - low + 1)
            require(budget >= 0, '动态障碍物保守包络超出预算')
            cells.update((i, j) for i in range(left, right + 1) for j in range(low, high + 1))
    return frozenset(cells)


class ObstacleRules:
    def load_obstacles(self, state):
        self.barriers = state.get('rk_barriers', {})
        self.barrier_pending = state.get('rk_barrier_pending', {})
        self.barrier_cells = protected_cells(self.barriers)
        self.barrier_label = '动态障碍物'
        while self.barrier_label in self.catalog:
            self.barrier_label += '#'
        self.barrier_capable = any('obstacles' in c.interfaces for c in self.profiles.values())
        self.barrier_check = 0
        self.barrier_fault = ''

    def expected_objects(self, u, owners):
        record = owners.get(u.name)
        if record is None:
            return {}
        require(record['map_id'] == self.mid and record['device'] == u.row['device'], '动态障碍物车辆或图版不一致')
        return record['items']

    def check_obstacle_source(self, u, expected):
        actual = u.wire.call(1019).get('user_objects')
        require(matches(actual, expected), u.name + ' 动态障碍物回读缺失、重复或几何不符')
        return actual

    def verify_obstacles(self, job=None, unit=None, *, manual=False):
        require(not self.barrier_pending, '动态障碍物写入待核对')
        if not self.barrier_capable and not self.barriers:
            return
        require(set(self.barriers) <= self.units.keys(), '动态障碍物所属车辆未连接')
        # Senders already hold their own serial lock. They never take a peer lock.
        for u in self.units.values() if unit is None else (unit,):
            expected = self.expected_objects(u, self.barriers)
            if 'obstacles' not in u.caps.interfaces:
                require(not expected, '动态障碍物读取能力缺失')
                continue
            require(u.serial.acquire(blocking=False), '车辆正在核对或发送，等待复核障碍物')
            try:
                self.check_obstacle_source(u, expected)
            finally:
                u.serial.release()
        if manual:
            require(not self.barriers, '存在动态障碍物，禁止未规划的单车运动')
        if job and self.barrier_cells:
            require(self.barrier_cells.isdisjoint(self.roads().held(job)), '原授权与动态障碍物冲突')
        if unit is None:
            self.barrier_check = time.monotonic()
            self.barrier_fault = ''

    def monitor_obstacles(self, jobs):
        if not (
            self.barriers
            or self.barrier_pending
            or self.barrier_capable
            and (jobs or self.barrier_fault or self.cfg.get('auto_charge'))
        ):
            return
        try:
            self.verify_obstacles()
        except (ValueError, OSError) as exc:
            self.barrier_check = 0
            self.barrier_fault = '动态障碍物待核实 ' + str(exc)
            raise ValueError(self.barrier_fault) from exc

    def obstacle_view(self, units):
        pending = self.barrier_pending
        current = bool(self.barrier_check and time.monotonic() - self.barrier_check < 1.5)
        ok = (
            current
            and not pending
            and not self.barrier_fault
            and not self.pending
            and all(
                units.get(v, {}).get('online')
                and units[v].get('owned')
                and units[v].get('localization_valid')
                and units[v].get('map_verified')
                for v in self.barriers
            )
        )
        return dict(
            map_id=self.mid,
            verified=bool(ok),
            fault=self.barrier_fault,
            pending={k: pending[k] for k in ('ticket', 'vehicle', 'map_id', 'op', 'names') if k in pending},
            regions=[
                dict(vehicle=v, name=k, points=p)
                for v, r in self.barriers.items()
                for k, p in r['items'].items()
            ]
            if ok
            else [],
            protected=sum(len(r['items']) for r in self.barriers.values()),
        )

    def prepare_obstacles(self, u, op, data, ticket, pose):
        require(not self.barrier_pending, '动态障碍物存在尚未核实的操作')
        self.verify_map(u, pose)
        self.verify_active(u)
        current = self.expected_objects(u, self.barriers)
        records = data if isinstance(data, list) else [data]
        names = [d['name'] for d in records]
        planned = {k: v for k, v in current.items() if k not in names}
        prior = before_change(u.wire.call(1019).get('user_objects'), planned, names)
        if op != 4352:
            require(not set(names).intersection(prior), '动态障碍物已存在，禁止覆盖')
            if op == 4350:
                live = u.wire.call(1004)
                require(
                    stationary(pose)
                    and measured_position(live)
                    and all(
                        finite(live.get(k)) and finite(pose.get(k)) and abs(live[k] - pose[k]) <= 0.001
                        for k in ('x', 'y', 'angle')
                    ),
                    '机器人坐标障碍物缺少一致的停稳位姿',
                )
            for item in records:
                name = item['name']
                points = vertices(item, pose if op == 4350 else None)
                require(name not in current or points == current[name], '已保护的同名障碍物仅可按原几何恢复')
                planned[name] = points
        new = self.barriers.copy()
        if planned:
            new[u.name] = dict(map_id=self.mid, device=u.row['device'], items=planned)
        else:
            new.pop(u.name, None)
        protected_cells(new)
        return dict(
            ticket=ticket,
            vehicle=u.name,
            device=u.row['device'],
            map_id=self.mid,
            op=op,
            names=names,
            prior=prior,
            target=new,
        )

    def complete_obstacles(self, u, ticket, phase, *, sequence=None):
        pending = self.barrier_pending
        require(
            pending
            and ticket == pending['ticket']
            and u.name == pending['vehicle']
            and self.mid == pending['map_id']
            and u.row['device'] == pending['device'],
            '动态障碍物票据或设备变化',
        )
        desired = pending['target'] if phase == 'verified' else self.barriers
        cells = protected_cells(desired)
        with self.dispatch.lock, self.db:
            result = self.db.execute(
                'UPDATE rk_device_ops SET state=?,sequence=COALESCE(?,sequence) WHERE vehicle=? AND ticket=? AND api=?',
                (phase, sequence, u.name, ticket, pending['op']),
            )
            require(result.rowcount == 1, '障碍物票据缺失')
            state = self.dispatch.state()
            state.update(rk_barriers=desired, rk_barrier_pending={})
            self.dispatch.store_state(state)
        self.barriers, self.barrier_cells = desired, cells
        self.barrier_pending = {}
        self.barrier_check = 0
        self.barrier_fault = ''

    def review_obstacles(self, u, body):
        """Explicit reconciliation after a lost ACK. No obstacle request is reissued."""
        p = self.barrier_pending
        require(
            self.writable
            and p
            and p['ticket'] == body.get('ticket')
            and u.name == p['vehicle']
            and body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == self.mid == p['map_id']
            and type(body.get('revision')) is int
            and body['revision'] == self.revision
            and 'obstacles' in u.caps.interfaces
            and 'maintenance' in u.caps.enabled
            and isinstance(body.get('reason'), str)
            and 0 < len(body['reason'].strip()) <= 160,
            '核对动态障碍物需要原票据、设备、修订和说明',
        )
        require(
            not self.busy and not self.open_jobs() and not self.pending and not self.scan, '请先保留现场并核实未决任务和图版'
        )
        prior = p['prior']
        target = self.expected_objects(u, p['target'])
        evidence = []
        stamps = []
        for i in range(2):
            if i:
                require(u.wire.wait_sample(u.wire.count, time.monotonic() + 0.65), '没有新的停车反馈')
            # A soft stop must remain engaged during a read-only reconciliation. A reset
            # still needs its own authorization after the pending write has been resolved.
            observed = u.guard(permit=False)
            self.verify_map(u, observed)
            self.verify_active(u)
            stamps.append(observed['create_on'])
            objects = u.wire.call(1019).get('user_objects')
            if matches(objects, prior):
                evidence.append('not_applied')
            elif matches(objects, target):
                evidence.append('verified')
            else:
                raise ValueError('障碍物与原清单及目标均不符，继续冻结')
        require(stamps[0] != stamps[1] and evidence[0] == evidence[1], '反馈未更新或两次核对不一致')
        self.event(u.name, 'obstacle-review', p['ticket'] + ' ' + body['reason'])
        self.complete_obstacles(u, p['ticket'], evidence[0])
        return dict(ticket=p['ticket'], state=evidence[0], confirmed=evidence[0] == 'verified')
