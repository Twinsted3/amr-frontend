"""Two independent loopback vehicles. One writer arbitrates the entire authorized passage."""

from contextlib import ExitStack
import json
import logging
import math
from pathlib import Path
import re
import sys
import threading
import uuid

from common.maps import shortest_edges
from common.telemetry import now
from field.operations import FieldError, TASK_ID
from field.robokit_lab import LabOperations, require
from field.site_operations import FINAL

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / 'warehouse_dispatch_ws_20261104/src/warehouse_sim'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

wheel = ROOT / 'warehouse_dispatch_ws_20261104/vendor/networkx-3.4.2-py3-none-any.whl'
if wheel.is_file():
    sys.path.append(str(wheel))

from dispatch_core.assignment import match_jobs
from warehouse_sim.route_graph import RouteGraph
from warehouse_sim.traffic_authority import TrafficAuthority
from warehouse_sim.traffic_policy import wait_cycles


STOPS = ('A', 'B', 'C', 'D')
LOG = logging.getLogger(__name__)


class VehicleLedger:
    """Vehicle-local state keys, global order IDs, same SQLite transaction and mutex."""

    def __init__(self, dispatch, slot):
        self.shared = dispatch
        self.db, self.lock = dispatch.db, dispatch.lock
        self.map, self.map_warehouse = dispatch.map, dispatch.map_warehouse
        self.map_snapshot, self.add_map = dispatch.map_snapshot, dispatch.add_map
        self.slot = slot

    def state(self):
        return self.shared.state().get('pair_' + self.slot, {})

    def store_state(self, state):
        shared = self.shared.state()
        shared['pair_' + self.slot] = state
        self.shared.store_state(shared)


class PairLab:
    def __init__(self, dispatch, base, second, version=2, writable=False):
        require(20000 <= base <= 65438 and 20000 <= second <= 65438
                and abs(second - base) >= 98, '双车模拟端口组需间隔至少 98')
        self.dispatch, self.writable = dispatch, writable
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.cars = {}
        self.hold = '等待两车身份、图版与位置'
        self.waiting = {}
        self.cycles = []
        self.error = ''
        with dispatch.lock, dispatch.db:
            dispatch.db.execute('''CREATE TABLE IF NOT EXISTS lab_orders(
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, spec TEXT NOT NULL,
                priority INTEGER NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0)''')
        try:
            for slot, port in zip('AB', (base, second)):
                car = LabOperations(VehicleLedger(dispatch, slot), port, version, writable, slot=slot,
                                    validate_grant=self._validate_grant)
                self.cars[car.vehicle_id] = car
            self.mid, self.geometry = car.mid, car.geometry
            graph = RouteGraph(document=dispatch.map(self.mid, raw=True),
                               clearance=lambda x, y: 0 <= x <= 36 and 0 <= y <= 22)
            self.authority = TrafficAuthority(graph, {
                'stops': STOPS, 'traffic_resources': {'M-N': {'capacity': 1, 'stations': ['M', 'N']}}})
        except Exception:
            for car in self.cars.values():
                car.close()
            raise
        self.worker = threading.Thread(target=self._worker, daemon=True, name='robokit-pair')
        self.worker.start()

    def _freeze(self, stack):
        for car in self.cars.values():
            stack.enter_context(car.operations_lock)

    def _rows(self, *, pending=False):
        where = 'WHERE g.id IS NULL AND o.cancelled=0' if pending else ''
        order = 'o.priority DESC, o.seq' if pending else 'o.seq DESC'
        with self.dispatch.lock:
            rows = self.dispatch.db.execute(f'''
                SELECT o.spec,o.priority,o.cancelled,g.body FROM lab_orders o
                LEFT JOIN site_goals g ON o.id=g.id {where} ORDER BY {order}''').fetchall()
        result = []
        for raw, priority, cancelled, body in rows:
            spec = json.loads(raw)
            item = dict(**spec, state='cancelled' if cancelled else 'queued')
            if body:
                item.update(json.loads(body))
            elif not cancelled:
                item['detail'] = self.hold or self.waiting.get(item['id'], '等待分配')
            item['priority'] = priority
            result.append(item)
        return result

    def _submit(self, body):
        require(not set(body) - {'orders', 'map_id', 'operation'}, '提交字段无效')
        orders = body.get('orders')
        require(type(body.get('map_id')) is int and body['map_id'] == self.mid, '地图版本不一致')
        require(isinstance(orders, list) and 1 <= len(orders) <= 32, '每批支持 1 到 32 单')
        seen = set()
        with self.dispatch.lock, self.dispatch.db as db:
            for order in orders:
                require(isinstance(order, dict) and not set(order) - {'id','target','robot','priority'}, '订单字段无效')
                uid, target = order.get('id'), order.get('target')
                robot, priority = order.get('robot'), order.get('priority', 0)
                require(isinstance(uid, str) and re.fullmatch(TASK_ID, uid) and uid not in seen, '批内编号无效或重复')
                require(target in STOPS and (robot is None or isinstance(robot, str) and robot in self.cars),
                        '未知车辆或目标不是停车点')
                require(type(priority) is int and priority in (-100, 0, 100), '优先级无效')
                seen.add(uid)
                spec = dict(id=uid, target=target, robot=robot, initial_priority=priority)
                row = db.execute('SELECT spec FROM lab_orders WHERE id=?', (uid,)).fetchone()
                if row:
                    previous = json.loads(row[0])
                    previous.pop('submitted_at')
                    require(previous == spec, '任务编号已被不同内容占用')
                else:
                    spec['submitted_at'] = now()
                    db.execute('INSERT INTO lab_orders(id,spec,priority) VALUES (?,?,?)',
                               (uid, json.dumps(spec), priority))
            count = db.execute('''SELECT count(*) FROM lab_orders o LEFT JOIN site_goals g ON g.id=o.id
                                  WHERE o.cancelled=0 AND g.id IS NULL''').fetchone()[0]
            require(count <= 32, '本次实验最多保留 32 个待派订单')

    def request(self, body):
        with self.lock:
            require(self.writable and not self.error and not self.stop.is_set(), '当前模式禁止写入')
            operation = body.get('operation', 'submit')
            if operation == 'submit':
                self._submit(body)
            else:
                uid = body.get('id')
                require(isinstance(uid, str), '缺少任务号')
                task = next((o for o in self._rows() if o['id'] == uid), None)
                require(task and task['state'] not in FINAL, '无活动订单')
                if task['state'] == 'queued':
                    with self.dispatch.lock, self.dispatch.db as db:
                        if operation == 'cancel':
                            db.execute('UPDATE lab_orders SET cancelled=1 WHERE id=?', (uid,))
                        else:
                            value = body.get('priority')
                            require(operation == 'priority' and type(value) is int and value in (-100, 0, 100),
                                    '仅排队中可调优先级或撤销')
                            db.execute('UPDATE lab_orders SET priority=? WHERE id=?', (value, uid))
                else:
                    require(operation in ('pause', 'resume', 'cancel'), '已下发订单不能重新分配或变更优先级')
                    with ExitStack() as stack:
                        self._freeze(stack)
                        if operation == 'resume':
                            self._occupancy()
                        self.cars[task['vehicle_id']].action(uid, operation)
            return self.snapshot()

    def _validate_grant(self, grant):
        """After staging, re-read every other vehicle while all order writers are locked."""
        require(not self.stop.is_set(), '调度服务已停止')
        passage = self.authority.passage(grant['nodes'], grant['start'], False)
        require(passage.resources == {'M-N'}, '通道范围有误')
        occupied = {}
        for name, car in self.cars.items():
            if name == grant['vehicle']:
                continue
            require(not car.stop.is_set() and not car._pending(), '其他车辆有未决任务或监控中断')
            other = car._read(None)
            require(other['accepts_commands'] and other['stopped'] and other['station'] in STOPS,
                    f'{name} 发包前未确认停稳或许可')
            parked = self.authority.passage([other['station']], other['pose'], False)
            occupied[name] = parked.cells, parked.resources
        require(not self.authority.blockers(passage, occupied), '发包前路线占用已变化')

    def _occupancy(self):
        occupied, idle = {}, {}
        for name, car in self.cars.items():
            require(not car.stop.is_set(), f'{name} 监控已停止')
            car._refresh()
            observed = car.cached
            require(observed.get('online') and observed.get('control_owned') and not observed.get('fault'),
                    name + ' · ' + (observed.get('fault') or '状态未确认'))
            task = car._pending()
            pose = observed['pose']
            if task:
                grant = task['grant']
                nodes = [task['segments'][0]['source_id']] + [s['id'] for s in task['segments']]
                require(task['state'] != 'unknown' and grant['order'] == task['id'] and grant['vehicle'] == name
                        and grant['nodes'] == nodes and task['map_id'] == self.mid,
                        f'{name} 未决，保留已发路线')
                path = self.authority.passage(grant['nodes'], grant['start'], False)
                require(min(math.dist(pose[:2], point[:2]) for point in path.points) < .3,
                        f'{name} 偏离授权通道')
            else:
                require(observed['stopped'] and observed['station'] in STOPS, f'{name} 尚未在停车点清场')
                path = self.authority.passage([observed['station']], pose, False)
                idle[name] = observed
            require(not self.authority.blockers(path, occupied), '占用冲突，冻结新授权')
            occupied[name] = path.cells, path.resources
        return occupied, idle

    def _arbitrate(self):
        self.waiting, self.cycles = {}, []
        try:
            occupied, idle = self._occupancy()
        except ValueError as exc:
            self.hold = str(exc)
            return
        self.hold = ''
        proposals, candidates, waiting = [], {}, {}
        queue = self._rows(pending=True)
        for order in queue:
            uid, target = order['id'], order['target']
            bids, reasons = [], []
            for name, car in idle.items():
                if order['robot'] and order['robot'] != name:
                    continue
                if car['station'] == target:
                    reasons.append(f'{name} 已在目标站')
                    continue
                nodes = [car['station']] + [e['to'] for e in shortest_edges(self.geometry, car['station'], target)]
                path = self.authority.passage(nodes, car['pose'], False)
                blockers = self.authority.blockers(path, {k: v for k, v in occupied.items() if k != name})
                if blockers:
                    reasons.append('等待 ' + '、'.join(blockers) + ' 清场')
                    if order['robot']:
                        waiting.setdefault(name, dict(blockers=blockers))
                    continue
                candidates[uid, name] = path
                bids.append(dict(robot=name, cost=path.distance))
            self.waiting[uid] = ' · '.join(reasons) or '等待可用车辆或共享通道'
            if bids:
                proposals.append(dict(id=uid, bids=bids, resource='M-N'))
        self.cycles = wait_cycles(waiting)
        # Every permitted movement in this graph traverses M or N. Never prebook a second list.
        for uid, name in match_jobs(proposals).items():
            path = candidates[uid, name]
            car = self.cars[name]
            car.grant = dict(id=uuid.uuid4().hex, vehicle=name, order=uid, nodes=list(path.nodes),
                             start=idle[name]['pose'], resources=sorted(path.resources), issued=now())
            try:
                car.create(dict(id=uid, name=uid, type='standby', target=path.nodes[-1], map_id=self.mid))
            finally:
                car.grant = None

    def _worker(self):
        while not self.stop.wait(.20):
            if not self.writable:
                self.hold = '只读联测'
                continue
            with self.lock, ExitStack() as stack:
                self._freeze(stack)
                try:
                    self._arbitrate()
                except FieldError as exc:
                    self.hold = str(exc)
                except Exception as exc:
                    LOG.exception('双车调度已冻结')
                    self.error = self.hold = '调度已停止，请核查台账和占用 · ' + str(exc)
                    self.stop.set()

    def map_state(self):
        with self.lock:
            states = [car.map_state() for car in self.cars.values()]
            return next((s for s in states if not s['active_map_id']), states[0])

    def vehicles(self):
        return [car.vehicles()[0] for car in self.cars.values()]

    def snapshot(self):
        with self.lock, ExitStack() as stack:
            self._freeze(stack)
            rows = self._rows()
            active = [o for o in rows if o['state'] not in FINAL]
            return dict(**self.map_state(), profile='robokit-pair', writable=self.writable and not self.error,
                        stops=STOPS, vehicles={k: v.cached for k, v in self.cars.items()},
                        tasks=active + [o for o in rows if o['state'] in FINAL][:30],
                        hold=self.hold, cycles=self.cycles, error=self.error,
                        capabilities={'navigate': False, 'apply_map': False})

    def close(self):
        self.stop.set()
        self.worker.join()
        for car in self.cars.values():
            car.close()
