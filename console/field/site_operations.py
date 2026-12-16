"""Single-vehicle site dispatch with durable goal and map confirmation."""

import json
import logging
import math
import re
import threading
import time
import uuid

from common.telemetry import now
from field.operations import FieldError, TASK_ID
from field.site_execution import SiteExecution


LOG = logging.getLogger(__name__)
FINAL = {'succeeded', 'cancelled', 'failed', 'rejected'}
RECEIPTS = FINAL | {'accepted', 'executing', 'unknown'}
UNAVAILABLE = '车端反馈缺失、过期或身份不一致'


def finite(number):
    return type(number) in (int, float) and -1e9 <= number <= 1e9


def valid_pose(pose):
    return isinstance(pose, list) and len(pose) == 3 and all(map(finite, pose))


class SiteOperations:
    def __init__(self, dispatch, adapter: SiteExecution, vehicle_id, allow_commands, *, map_timeout=8):
        self.dispatch, self.adapter = dispatch, adapter
        self.vehicle_id, self.allow_commands = vehicle_id, allow_commands
        self.operations_lock = threading.RLock()
        self.map_timeout = map_timeout
        with dispatch.lock, dispatch.db:
            state = dispatch.state()
            known = state.setdefault('site_vehicle', vehicle_id)
            if known != vehicle_id:
                raise ValueError('现场数据库已绑定另一车号，请核对适配器或用单独运行库')
            if state.get('map_cutover'):
                state['site_map_status'] = {'state': 'uncertain', 'detail': '上次换图未获确认，请重新核对并应用'}
            dispatch.db.execute('''CREATE TABLE IF NOT EXISTS site_goals (
                seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, body TEXT NOT NULL)''')
            dispatch.store_state(state)
        self.stop = threading.Event()
        self.monitor = threading.Thread(target=self._monitor, name='site-receipts', daemon=True)
        self.monitor.start()

    def _vehicle(self):
        try:
            observed = self.adapter.snapshot()
            if (isinstance(observed, dict) and observed.get('id') == self.vehicle_id
                    and observed.get('online') is True and finite(observed.get('age_s'))
                    and 0 <= observed['age_s'] <= 2.0 and 'goal_task_id' in observed
                    and (observed['goal_task_id'] is None or isinstance(observed['goal_task_id'], str))
                    and isinstance(observed.get('site_warehouse'), str) and observed['site_warehouse']):
                pose = observed.get('pose')
                sample = {key: observed.get(key) is True for key in
                          ('online', 'stopped', 'control_owned', 'driver_ready', 'safety_ready',
                           'accepts_commands', 'navigation_ready', 'map_service_ready')}
                sample.update(id=self.vehicle_id, age_s=observed['age_s'], pose=pose if valid_pose(pose) else None,
                              localization_valid=observed.get('localization_valid') is True and valid_pose(pose),
                              site_warehouse=observed['site_warehouse'], goal_task_id=observed['goal_task_id'],
                              map_version=observed['map_version'] if type(observed.get('map_version')) is int else None)
                for key in ('warehouse', 'namespace', 'fault'):
                    if isinstance(observed.get(key), str):
                        sample[key] = observed[key]
                for key in ('endpoints', 'diagnostics', 'driver_state', 'velocity'):
                    raw = observed.get(key)
                    if isinstance(raw, dict):
                        sample[key] = {name: value for name, value in raw.items() if isinstance(name, str)
                                       and (value is None or isinstance(value, (str, bool)) or finite(value))}
                return sample
        except (OSError, ValueError, RuntimeError) as error:
            LOG.debug('Site telemetry unavailable: %s', error)
        return {'id': self.vehicle_id, 'online': False, 'localization_valid': False,
                'accepts_commands': False, 'fault': UNAVAILABLE}

    @staticmethod
    def _matches(vehicle, warehouse, map_id):
        return (vehicle.get('online') is True and vehicle.get('site_warehouse') == warehouse
                and vehicle.get('warehouse') == warehouse and type(vehicle.get('map_version')) is int
                and vehicle['map_version'] == map_id and vehicle.get('localization_valid') is True
                and valid_pose(vehicle.get('pose')))

    def _interlock(self, vehicle):
        if not self.allow_commands:
            return '当前部署为只读，禁止现场指令'
        if not vehicle.get('online'):
            return UNAVAILABLE
        if not all(vehicle.get(key) is True for key in
                   ('accepts_commands', 'control_owned', 'driver_ready', 'safety_ready')):
            return '车端控制权、驱动或独立安全许可尚未就绪'
        return None

    def _reason(self, vehicle, state, *, apply=False):
        reason = self._interlock(vehicle)
        if reason:
            return reason
        if state.get('site_goal') or vehicle.get('goal_task_id') is not None:
            return '存在未对账的车辆任务，暂不派单或换图'
        if vehicle.get('stopped') is not True:
            return '车端尚未确认停稳'
        if apply:
            return None if vehicle.get('map_service_ready') is True else '等待车端地图接口'
        binding = state.get('site_active')
        if state.get('map_cutover') or not binding or not self._matches(vehicle, binding['warehouse'], binding['id']):
            return '等待车端确认仓库、地图版本及定位'
        return None if vehicle.get('navigation_ready') is True else '等待车端导航就绪'

    def _map_state(self, state, vehicle):
        binding = state.get('site_active')
        active = binding and not state.get('map_cutover') and self._matches(vehicle, binding['warehouse'], binding['id'])
        status = state.get('site_map_status', {'state': 'unapplied', 'detail': '请选择已布站的仓库地图并应用'})
        if binding and not active and not state.get('map_cutover'):
            status = {'state': 'uncertain', 'detail': '尚未收到当前仓库、地图版本及定位确认，暂停派单'}
        return {'active_map_id': binding['id'] if active else None,
                'active_map_name': binding['name'] if active else None,
                'active_warehouse': binding['warehouse'] if active else None,
                'nav_map_name': f"{binding['warehouse']} · #{binding['id']}" if active else None,
                'map_status': status}

    def map_state(self):
        with self.operations_lock:
            vehicle = self._vehicle()
            with self.dispatch.lock:
                return self._map_state(self.dispatch.state(), vehicle)

    def _public(self, task):
        hidden = {'pose', 'sent_at', 'fault_cancelled'}
        return {**{key: value for key, value in task.items() if key not in hidden},
                'allowed_cancel': self.allow_commands and task['state'] not in FINAL}

    def snapshot(self):
        with self.operations_lock:
            vehicle = self._vehicle()
            with self.dispatch.lock:
                state = self.dispatch.state()
                maps = self._map_state(state, vehicle)
                stations = self._connected(self.dispatch.map(maps['active_map_id'])) if maps['active_map_id'] else []
                tasks = [self._public(json.loads(row[0])) for row in self.dispatch.db.execute(
                    'SELECT body FROM site_goals ORDER BY seq DESC LIMIT 100')]
            nav, swap = self._reason(vehicle, state), self._reason(vehicle, state, apply=True)
            shown_vehicle = {**vehicle, 'accepts_commands': self.allow_commands and vehicle.get('accepts_commands') is True}
            return {**maps, 'profile': 'site', 'vehicle': shown_vehicle, 'tasks': tasks, 'stations': stations,
                    'eligible_stations': stations, 'capabilities': {'navigate': not nav, 'apply_map': not swap,
                    'navigate_reason': nav or '', 'apply_map_reason': swap or ''}}

    @staticmethod
    def _connected(geometry):
        return sorted({edge[key] for edge in geometry['edges'] for key in ('from', 'to')})

    def _confirm_map(self, binding):
        expires = time.monotonic() + self.map_timeout
        while True:
            vehicle = self._vehicle()
            if (not self._interlock(vehicle) and self._matches(vehicle, binding['warehouse'], binding['id'])
                    and vehicle.get('stopped') is True and vehicle.get('goal_task_id') is None):
                return
            if time.monotonic() >= expires:
                raise ValueError('车端未确认新地图版本和停稳定位')
            time.sleep(0.15)

    def _finish_map(self, binding, status, detail):
        with self.dispatch.lock, self.dispatch.db:
            state = self.dispatch.state()
            state['site_active'], state['map_id'] = binding, binding['id']
            state['site_map_status'] = {'state': status, 'detail': detail}
            state.pop('map_cutover', None)
            self.dispatch.store_state(state)

    def apply(self, map_id):
        with self.operations_lock:
            vehicle = self._vehicle()
            with self.dispatch.lock, self.dispatch.db:
                state = self.dispatch.state()
                if reason := self._reason(vehicle, state, apply=True):
                    raise FieldError(reason)
                geometry = self.dispatch.map(map_id)
                warehouse = self.dispatch.map_warehouse(map_id)
                if not warehouse or warehouse != vehicle.get('site_warehouse'):
                    raise FieldError('候选图所属仓库与车端当前所在仓库不一致')
                if len(self._connected(geometry)) < 2:
                    raise FieldError('地图仍是草稿，请先布置至少两个相连的站点', 400)
                target = {'id': map_id, 'warehouse': warehouse, 'name': geometry['name']}
                source = state.get('site_active')
                raw = self.dispatch.map(map_id, raw=True)
                state['map_cutover'] = {'old': source['id'] if source else None, 'target': map_id}
                state['site_map_status'] = {'state': 'applying', 'detail': '等待车端确认地图和定位'}
                self.dispatch.store_state(state)
            try:
                self.adapter.stage_map(warehouse, map_id, raw)
                self.adapter.activate_map(warehouse, map_id)
                self._confirm_map(target)
            except (ValueError, OSError, RuntimeError) as error:
                self._rollback_map(source, target, str(error))
                raise FieldError(f'地图应用未完成：{error}。请查看地图状态', 503) from error
            self._finish_map(target, 'applied', f'车端已确认 {warehouse} · #{map_id} 和有效定位')
            return self.map_state()

    def _rollback_map(self, source, target, problem):
        vehicle = self._vehicle()
        safe = (not self._interlock(vehicle) and vehicle.get('site_warehouse') == target['warehouse']
                and vehicle.get('stopped') is True and vehicle.get('goal_task_id') is None)
        if source and source['warehouse'] == target['warehouse'] and safe:
            try:
                with self.dispatch.lock:
                    document = self.dispatch.map(source['id'], raw=True)
                self.adapter.stage_map(source['warehouse'], source['id'], document)
                self.adapter.activate_map(source['warehouse'], source['id'])
                self._confirm_map(source)
                self._finish_map(source, 'rolled_back', f'已确认恢复版本 #{source["id"]}。{problem}')
                return
            except (ValueError, OSError, RuntimeError) as error:
                problem += f'。恢复失败：{error}'
        with self.dispatch.lock, self.dispatch.db:
            state = self.dispatch.state()
            state['site_map_status'] = {'state': 'uncertain', 'detail': f'{problem}。暂停派单，请重新核对并应用当前仓库地图'}
            self.dispatch.store_state(state)

    def _task(self, task_id):
        row = self.dispatch.db.execute('SELECT body FROM site_goals WHERE id=?', (task_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _write_task(self, task, state, detail=None, **updates):
        task.update(updates, state=state, updated_at=now())
        if detail:
            task['detail'] = detail
        self.dispatch.db.execute('''INSERT INTO site_goals (id,body) VALUES (?,?)
            ON CONFLICT(id) DO UPDATE SET body=excluded.body''', (task['id'], json.dumps(task, ensure_ascii=False)))
        if state in FINAL:
            dispatch_state = self.dispatch.state()
            if dispatch_state.get('site_goal') == task['id']:
                dispatch_state.pop('site_goal')
                self.dispatch.store_state(dispatch_state)

    def create(self, body):
        task_id, name = body.get('id', str(uuid.uuid4())), body.get('name')
        target, map_id = body.get('target'), body.get('map_id')
        if (not isinstance(task_id, str) or not re.fullmatch(TASK_ID, task_id) or not isinstance(name, str)
                or not name.strip() or len(name) > 100 or not isinstance(target, str) or type(map_id) is not int):
            raise FieldError('任务资料无效', 400)
        if body.get('type') != 'standby':
            raise FieldError('当前接入仅支持到站待命', 400)
        spec = dict(id=task_id, name=name.strip(), type='standby', target=target, map_id=map_id)
        with self.operations_lock:
            vehicle = self._vehicle()
            with self.dispatch.lock, self.dispatch.db:
                task = self._task(task_id)
                if task:
                    if any(task.get(key) != value for key, value in spec.items()):
                        raise FieldError('同一任务编号不能用于不同内容')
                    return self._public(task)
                state = self.dispatch.state()
                if reason := self._reason(vehicle, state):
                    raise FieldError(reason)
                binding = state['site_active']
                if map_id != binding['id']:
                    raise FieldError('任务地图与当前生效版本不一致')
                geometry = self.dispatch.map(map_id)
                if target not in self._connected(geometry):
                    raise FieldError('目标站点未接入当前路网', 400)
                x, y = geometry['stations'][target]
                point = next(point for point in self.dispatch.map(map_id, raw=True)['advancedPointList']
                             if point['instanceName'] == target)
                yaw = point.get('dir')
                if point.get('ignoreDir') or not finite(yaw):
                    vx, vy, heading = vehicle['pose']
                    yaw = math.atan2(y - vy, x - vx) if math.hypot(y - vy, x - vx) > 0.2 else heading
                pose = [x, y, math.remainder(yaw, 2 * math.pi)]
                task = {**spec, 'warehouse': binding['warehouse'], 'vehicle_id': self.vehicle_id,
                        'created_at': now(), 'sent_at': time.time(), 'pose': pose}
                self._prepare_goal(task, vehicle, geometry)
                self._write_task(task, 'accepting', '已登记任务，等待车端回执')
                state['site_goal'] = task_id
                self.dispatch.store_state(state)
            self._submit_goal(task)
            return self._public(task)

    def _prepare_goal(self, task, vehicle, geometry):
        """Allow a routed executor to persist its exact intent before any send."""

    def _submit_goal(self, task):
        try:
            receipt = self.adapter.send_goal(task['id'], task['pose'], task['warehouse'], task['map_id'])
        except (OSError, ValueError, RuntimeError):
            receipt = None
        self._observe_goal(task, receipt, self._vehicle())

    def _observe_goal(self, task, receipt, vehicle):
        matched = (isinstance(receipt, dict) and receipt.get('task_id') == task['id']
                   and receipt.get('warehouse') == task['warehouse'] and type(receipt.get('map_version')) is int
                   and receipt['map_version'] == task['map_id'] and isinstance(receipt.get('state'), str)
                   and receipt['state'] in RECEIPTS)
        if not vehicle.get('online') or not matched:
            state, detail = 'unknown', '车端回执缺失或归属不一致，保留任务占用'
        else:
            state, detail = receipt['state'], receipt.get('detail')
            if state in FINAL:
                stopped = vehicle.get('stopped') is True and vehicle.get('goal_task_id') is None
                localized = self._matches(vehicle, task['warehouse'], task['map_id'])
                if not stopped or not localized:
                    state, detail = 'unknown', '等待原仓库版本及可靠停稳定位回执'
                elif state == 'succeeded':
                    pose, goal = vehicle['pose'], task['pose']
                    if math.dist(pose[:2], goal[:2]) > 0.4 or abs(math.remainder(pose[2] - goal[2], 2 * math.pi)) > 0.35:
                        state, detail = 'unknown', '终态位置未在到站容差内，保留任务占用'
                    else:
                        task['final_pose'] = pose
                elif state == 'cancelled':
                    task['final_pose'] = vehicle['pose']
            elif state in {'accepted', 'executing'} and (self._interlock(vehicle)
                 or vehicle.get('goal_task_id') not in (None, task['id'])
                 or not self._matches(vehicle, task['warehouse'], task['map_id'])):
                state, detail = 'unknown', '运行许可、定位或地图版本失效，保留任务占用'
        if task.get('cancel_requested') and state in {'accepted', 'executing'}:
            state = 'cancelling'
        elif task['state'] == 'executing' and state == 'accepted':
            state, detail = 'executing', task['detail']
        feedback = receipt.get('feedback') if matched else None
        remaining = feedback.get('distance_remaining') if isinstance(feedback, dict) else None
        detail = detail if isinstance(detail, str) else {
            'accepted': '车端已受理', 'executing': '车端正在执行', 'succeeded': '已核对到站位置和停稳',
            'cancelled': '已核对车端取消结果和停稳', 'failed': '车端执行失败并已停稳',
            'rejected': '车端拒绝任务并已停稳', 'cancelling': '等待取消回执和停稳', 'unknown': '等待可靠回执',
        }[state]
        updates = {'feedback': {'distance_remaining': remaining}} if finite(remaining) else {}
        with self.dispatch.lock, self.dispatch.db:
            self._write_task(task, state, detail, **updates)

    def cancel(self, task_id):
        with self.operations_lock:
            if not self.allow_commands:
                raise FieldError('当前部署为只读，禁止现场指令')
            vehicle = self._vehicle()
            with self.dispatch.lock, self.dispatch.db:
                task = self._task(task_id)
                if task is None:
                    raise FieldError('任务不存在', 404)
                if task['state'] in FINAL:
                    return self._public(task)
                if not vehicle.get('online') or vehicle.get('goal_task_id') not in (None, task_id):
                    raise FieldError('未确认当前车辆或任务归属，保留任务占用')
                self._write_task(task, 'cancelling', '已登记取消请求，等待车端结果', cancel_requested=True)
            try:
                receipt = self.adapter.cancel_goal(task_id)
            except (ValueError, OSError, RuntimeError):
                receipt = None
            self._observe_goal(task, receipt, self._vehicle())
            return self._public(task)

    def _monitor(self):
        while not self.stop.wait(0.35):
            with self.operations_lock:
                with self.dispatch.lock:
                    task = self._task(self.dispatch.state().get('site_goal'))
                if task is None:
                    continue
                try:
                    receipt = self.adapter.query_goal(task['id'])
                except (ValueError, OSError, RuntimeError):
                    receipt = None
                vehicle = self._vehicle()
                self._observe_goal(task, receipt, vehicle)
                overdue = time.time() - task['sent_at'] > 180
                fault = self._interlock(vehicle) or not self._matches(vehicle, task['warehouse'], task['map_id'])
                if (self.allow_commands and vehicle.get('online') and vehicle.get('goal_task_id') == task['id']
                        and task['state'] not in FINAL and not task.get('fault_cancelled') and (fault or overdue)):
                    with self.dispatch.lock, self.dispatch.db:
                        self._write_task(task, 'timed_out' if overdue else 'unknown',
                                         '尝试一次取消，等待车端对账及停稳', fault_cancelled=True)
                    try:
                        receipt = self.adapter.cancel_goal(task['id'])
                    except (ValueError, OSError, RuntimeError):
                        continue
                    self._observe_goal(task, receipt, self._vehicle())

    def close(self):
        self.stop.set()
        self.monitor.join()
        self.adapter.close()
