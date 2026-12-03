"""Local dispatch records and the ROS 2 station/map coordination boundary."""

import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import uuid

from common.maps import parse_map
from common.telemetry import now
from field.execution import FieldExecution


TASK_ID = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}'
FINISHED = {'succeeded', 'rejected', 'failed', 'cancelled'}
UNCERTAIN = {'timed_out', 'unknown'}
READ_ONLY = '当前 ROS 2 联调为只读，车辆命令与导航换图已停用'


def _driver_blocks_motion(vehicle):
    driver = vehicle.get('driver_state') or {}
    return (driver.get('terminal_stop') is True or driver.get('motor_ready') is False
            or driver.get('driver_started') is False)


class FieldError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def offline_state():
    reason = '未启用隔离的 ROS 2 执行连接'
    return {'profile': 'offline', 'vehicle': None, 'tasks': [], 'stations': [],
            'eligible_stations': [], 'active_map_id': None, 'active_map_name': None,
            'nav_map_name': None, 'map_status': {'state': 'offline', 'detail': reason},
            'capabilities': {'navigate': False, 'apply_map': False,
                             'navigate_reason': reason, 'apply_map_reason': reason}}


class NavMap:
    """A lab map pair in one coordinate frame, read from trusted server files."""

    def __init__(self, yaml_path, reference, runtime):
        import yaml
        from PIL import Image

        self.name = yaml_path.name
        try:
            raw = yaml.safe_load(yaml_path.read_text(encoding='utf-8'))
            image_path = yaml_path.parent / raw['image']
            self.resolution = float(raw['resolution'])
            self.origin = tuple(map(float, raw['origin']))
            self.free_thresh = float(raw['free_thresh'])
            self.negate = raw['negate']
            if (len(self.origin) != 3 or not all(map(math.isfinite, self.origin))
                    or not math.isfinite(self.resolution) or self.resolution <= 0
                    or not 0 < self.free_thresh < float(raw['occupied_thresh']) < 1
                    or self.negate not in (0, 1) or raw.get('mode', 'trinary') != 'trinary'
                    or image_path.suffix.lower() != '.pgm'):
                raise ValueError('需要有效的 trinary PGM/YAML 地图')
            self.snapshot_dir = tempfile.TemporaryDirectory(prefix='ros-nav-map-', dir=runtime)
            self.path = Path(self.snapshot_dir.name) / self.name
            shutil.copyfile(image_path, self.path.parent / 'occupancy.pgm')
            self.path.write_text(yaml.safe_dump({**raw, 'image': 'occupancy.pgm'}), encoding='utf-8')
            with Image.open(self.path.parent / 'occupancy.pgm') as source:
                self.image = source.convert('L')
            self.width, self.height = self.image.size
            geometry = parse_map(json.loads(reference.read_text(encoding='utf-8-sig')))
            points = sorted(geometry['stations'].items())
            if len(points) < 3:
                raise ValueError('配对的 SMAP 至少需要三个固定参考点')
            a = points[0]
            b = max(points[1:], key=lambda item: math.dist(a[1], item[1]))

            def cross(point):
                return (b[1][0] - a[1][0]) * (point[1][1] - a[1][1]) - (b[1][1] - a[1][1]) * (point[1][0] - a[1][0])

            c = max(points, key=lambda item: abs(cross(item)))
            if abs(cross(c)) < self.resolution ** 2:
                raise ValueError('配对的 SMAP 参考点不能共线')
            self.anchors = dict((a, b, c))
            self.eligible(geometry)
        except (KeyError, TypeError, ValueError, yaml.YAMLError, OSError) as error:
            if hasattr(self, 'snapshot_dir'):
                self.snapshot_dir.cleanup()
            raise ValueError(f'无法建立 SMAP 与 Nav2 栅格配对：{error}') from error

    def pixel(self, x, y):
        x -= self.origin[0]
        y -= self.origin[1]
        cos, sin = math.cos(self.origin[2]), math.sin(self.origin[2])
        return (math.floor((cos * x + sin * y) / self.resolution),
                math.floor((-sin * x + cos * y) / self.resolution))

    def eligible(self, geometry):
        stations = geometry['stations']
        if any(name not in stations or math.dist(stations[name], point) > 0.001
               for name, point in self.anchors.items()):
            raise ValueError('候选 SMAP 缺少固定参考点或与已配对的 Nav2 坐标不一致')
        connected = {edge[key] for edge in geometry['edges'] for key in ('from', 'to')}
        eligible = []
        for name, point in stations.items():
            x, y = self.pixel(*point)
            if not (0 <= x < self.width and 0 <= y < self.height):
                raise ValueError(f'站点 {name} 超出配对栅格范围')
            shade = self.image.getpixel((x, self.height - y - 1)) / 255
            if name in connected and (shade if self.negate else 1 - shade) < self.free_thresh:
                eligible.append(name)
        if len(eligible) < 2:
            raise ValueError('候选 SMAP 需要至少两个位于已知可通行栅格的连通站点')
        return sorted(eligible)

    def confirm(self, result):
        if (result['frame_id'] != 'map' or result['width'] != self.width or result['height'] != self.height
                or not math.isclose(result['resolution'], self.resolution, abs_tol=1e-6)
                or len(result['origin']) != 3 or math.dist(result['origin'], self.origin) > 1e-5):
            raise ValueError('Nav2 回执的地图坐标或栅格参数与候选配对不一致')
        return result

    def close(self):
        self.snapshot_dir.cleanup()


class FieldOperations:
    def __init__(self, dispatch, adapter: FieldExecution, nav_map: NavMap | None, profile, *,
                 accept_timeout=15, execution_timeout=180):
        self.dispatch = dispatch
        self.adapter = adapter
        self.nav_map = nav_map
        self.profile = profile
        self.lock = dispatch.lock
        self.command_lock = threading.Lock()
        self.db = dispatch.db
        self.active_id = None
        self.active_name = None
        self.stations = []
        self.status = ({'state': 'read_only', 'detail': READ_ONLY} if nav_map is None else
                       {'state': 'unapplied', 'detail': '启动后请先确认并应用地图版本'})
        self.accept_timeout = accept_timeout
        self.execution_timeout = execution_timeout
        self.deadline = None
        self.active_task = None
        with self.lock, self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS field_ros_tasks
                               (seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
                                state TEXT NOT NULL, body TEXT NOT NULL)''')
            marks = ','.join('?' for _ in FINISHED)
            for (body,) in self.db.execute(f'SELECT body FROM field_ros_tasks WHERE state NOT IN ({marks})',
                                           tuple(FINISHED)).fetchall():
                task = json.loads(body)
                self._update(task, 'unknown', '进程重启后未确认旧目标终态，保持车辆锁定')
                self.active_task = task['id']
            if self.nav_map is not None and self.dispatch.state().get('map_cutover'):
                self.status = {'state': 'uncertain', 'detail': '上次换图中断，停稳后请重新应用地图'}
        self.stop = threading.Event()
        self.monitor = threading.Thread(target=self._monitor, name='field-task-monitor', daemon=True)
        self.monitor.start()

    def _task(self, task_id):
        row = self.db.execute('SELECT body FROM field_ros_tasks WHERE id=?', (task_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _public(task):
        visible = {key: value for key, value in task.items() if key != 'expected_pose'}
        visible['allowed_cancel'] = not task.get('nav_terminal') and task['state'] in {
            'accepting', 'accepted', 'executing', *UNCERTAIN}
        return visible

    def _update(self, task, state, detail, **data):
        task.update(data, state=state, detail=detail, updated_at=now())
        if state != (task['events'][-1]['state'] if task['events'] else None):
            task['events'].append({'at': task['updated_at'], 'state': state, 'message': detail})
        self.db.execute('''INSERT INTO field_ros_tasks (id,state,body) VALUES (?,?,?)
                           ON CONFLICT(id) DO UPDATE SET state=excluded.state,body=excluded.body''',
                        (task['id'], state, json.dumps(task, ensure_ascii=False, allow_nan=False)))
        if state in FINISHED and self.active_task == task['id']:
            self.active_task = self.deadline = None

    def _reason(self, vehicle, applying=False):
        if self.nav_map is None or not vehicle.get('accepts_commands', True):
            return READ_ONLY
        if self.status['state'] == 'applying':
            return '正在等待地图加载回执'
        if self.active_task or vehicle.get('busy') or vehicle.get('map_busy'):
            return '车上有任务或未确认操作，请等待终态'
        if not (vehicle.get('online') and vehicle.get('stopped')):
            return '需要车辆在线，并有持续停稳的里程计反馈'
        if applying:
            return '' if vehicle.get('map_service_ready') else 'Nav2 地图加载服务未就绪'
        if not self.active_id or self.status['state'] == 'uncertain':
            return '请先应用地图并确认回执'
        if _driver_blocks_motion(vehicle):
            return '驱动未就绪或报告终停，禁止下发'
        if not (vehicle.get('localization_valid') and vehicle.get('navigation_ready')):
            return 'Nav2 导航或地图坐标定位尚未就绪'
        return ''

    def map_state(self):
        with self.lock:
            return {'map_status': dict(self.status), 'active_map_id': self.active_id,
                    'active_map_name': self.active_name, 'nav_map_name': self.nav_map.name if self.nav_map else None}

    def snapshot(self):
        vehicle = self.adapter.snapshot()
        with self.lock:
            rows = self.db.execute('SELECT body FROM field_ros_tasks ORDER BY seq DESC LIMIT 100').fetchall()
            tasks = [self._public(json.loads(row[0])) for row in rows]
            navigate, apply_map = self._reason(vehicle), self._reason(vehicle, applying=True)
            return {**self.map_state(), 'profile': self.profile, 'vehicle': vehicle, 'tasks': tasks,
                    'stations': list(self.stations), 'eligible_stations': list(self.stations),
                    'capabilities': {'navigate': not navigate, 'apply_map': not apply_map,
                                     'navigate_reason': navigate, 'apply_map_reason': apply_map}}

    def apply(self, map_id):
        vehicle = self.adapter.snapshot()
        with self.lock, self.db:
            reason = self._reason(vehicle, applying=True)
            if reason:
                raise FieldError(reason)
            try:
                candidate = self.dispatch.map(map_id)
                stations = self.nav_map.eligible(candidate)
            except ValueError as error:
                raise FieldError(str(error), 400) from error
            previous = self.active_id
            state = self.dispatch.state()
            state['map_cutover'] = {'old': previous, 'target': map_id}
            self.dispatch.store_state(state)
            self.status = {'state': 'applying', 'detail': f'等待 Nav2 确认版本 #{map_id} 的配对栅格'}

        def load():
            return self.nav_map.confirm(self.adapter.load_map(str(self.nav_map.path), timeout=12))

        try:
            receipt = load()
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as error:
            detail = f'地图应用失败：{error}'
            rolled_back = False
            if previous is not None:
                try:
                    load()
                    rolled_back = True
                except (KeyError, TypeError, ValueError, RuntimeError, OSError) as rollback_error:
                    detail += f'。旧版恢复未获确认：{rollback_error}'
            with self.lock, self.db:
                if rolled_back:
                    state = self.dispatch.state()
                    state.pop('map_cutover', None)
                    self.dispatch.store_state(state)
                    self.status = {'state': 'rolled_back', 'detail': f'{detail}。已恢复版本 #{previous}'}
                else:
                    self.active_id = self.active_name = None
                    self.stations = []
                    self.status = {'state': 'uncertain', 'detail': f'{detail}。停稳并确认连接后重新应用'}
                raise FieldError(self.status['detail'], 503) from error
        with self.lock:
            try:
                with self.db:
                    state = self.dispatch.state()
                    state['map_id'] = map_id
                    state.pop('map_cutover', None)
                    self.dispatch.store_state(state)
            except Exception:
                self.active_id = self.active_name = None
                self.stations = []
                self.status = {'state': 'uncertain', 'detail': 'Nav2 已确认加载，调度版本记录失败，请停稳后重新应用'}
                raise
            self.active_id, self.active_name, self.stations = map_id, candidate['name'], stations
            self.status = {'state': 'applied', 'detail': f'版本 #{map_id} 已写入调度记录，Nav2 已确认栅格加载',
                           'receipt': receipt}
            return self.map_state()

    def create(self, body):
        with self.command_lock:
            return self._create(body)

    def _create(self, body):
        task_id = body.get('id', str(uuid.uuid4()))
        name, target, map_id = body.get('name'), body.get('target'), body.get('map_id')
        if (not isinstance(task_id, str) or not re.fullmatch(TASK_ID, task_id)
                or not isinstance(name, str) or not name.strip() or len(name) > 100
                or not isinstance(target, str) or not target or type(map_id) is not int):
            raise FieldError('请填写名称、目标站点和地图版本', 400)
        if body.get('type') != 'standby':
            raise FieldError('该任务类型等待车端工序和回执确认', 400)
        spec = {'id': task_id, 'name': name.strip(), 'type': 'standby', 'target': target, 'map_id': map_id}
        vehicle = self.adapter.snapshot()
        with self.lock, self.db:
            existing = self._task(task_id)
            if existing:
                if any(existing[key] != value for key, value in spec.items()):
                    raise FieldError('任务编号已被不同内容使用')
                return self._public(existing)
            reason = self._reason(vehicle)
            if reason:
                raise FieldError(reason)
            if map_id != self.active_id or target not in self.stations:
                raise FieldError('请选择当前生效地图上的可用目标站点')
            geometry = self.dispatch.map(map_id)
            raw = self.dispatch.map(map_id, raw=True)
            x, y = geometry['stations'][target]
            point = next(point for point in raw['advancedPointList'] if point['instanceName'] == target)
            yaw = point.get('dir')
            if point.get('ignoreDir') or type(yaw) not in (int, float) or not math.isfinite(yaw):
                start_x, start_y, start_yaw = vehicle['pose']
                yaw = math.atan2(y - start_y, x - start_x) if math.hypot(x - start_x, y - start_y) > 0.2 else start_yaw
            yaw = math.atan2(math.sin(yaw), math.cos(yaw))
            pose = [x, y, yaw]
            task = {**spec, 'created_at': now(), 'events': [], 'feedback': {}, 'expected_pose': pose,
                    'vehicle_id': vehicle['id']}
            self._update(task, 'accepting', '目标已登记，等待 Nav2 接单')
            self.active_task = task_id
            self.deadline = time.monotonic() + self.accept_timeout
        try:
            self.adapter.navigate(task_id, pose, lambda event, **fields: self._event(task_id, event, **fields))
        except ValueError as error:
            self._event(task_id, 'rejected', detail=str(error))
        except (OSError, RuntimeError) as error:
            self._event(task_id, 'unknown', detail=f'发出目标时连接异常：{error}')
        with self.lock:
            return self._public(self._task(task_id))

    def cancel(self, task_id):
        with self.command_lock:
            return self._cancel(task_id)

    def _cancel(self, task_id):
        if self.nav_map is None or not self.adapter.snapshot().get('accepts_commands', True):
            raise FieldError(READ_ONLY)
        with self.lock, self.db:
            task = self._task(task_id)
            if task is None:
                raise FieldError('任务不存在', 404)
            if task['state'] in FINISHED or task['state'] == 'cancelling' or task.get('nav_terminal'):
                return self._public(task)
            self._update(task, 'cancelling', '已请求取消，等待 Nav2 确认并停稳')
            self.deadline = time.monotonic() + self.accept_timeout
        try:
            if self.adapter.cancel(task_id) is False:
                self._event(task_id, 'unknown', detail='当前连接未持有该目标，无法确认是否已取消')
        except (ValueError, OSError, RuntimeError) as error:
            self._event(task_id, 'unknown', detail=f'无法确认取消请求：{error}')
        with self.lock:
            return self._public(self._task(task_id))

    def _event(self, task_id, event, **fields):
        with self.lock, self.db:
            task = self._task(task_id)
            if not task or task['state'] in FINISHED or task.get('nav_terminal'):
                return
            state = task['state']
            detail = fields.pop('detail', None) or fields.pop('reason', None)
            if event == 'accepted':
                if state in {'cancelling', *UNCERTAIN}:
                    self._update(task, state, task['detail'], goal_id=fields.get('goal_id'))
                else:
                    self._update(task, 'accepted', 'Nav2 已接单', goal_id=fields.get('goal_id'))
                    self.deadline = time.monotonic() + self.execution_timeout
            elif event == 'feedback':
                if state not in {'cancelling', *UNCERTAIN}:
                    self._update(task, 'executing', '车辆正在执行到站任务', feedback=fields)
            elif event in {'succeeded', 'cancelled'}:
                message = 'Nav2 报告到达，正在核对定位和停稳' if event == 'succeeded' else 'Nav2 已取消，正在核对停稳'
                self._update(task, 'executing' if event == 'succeeded' else 'cancelling', message,
                             nav_terminal=event, nav_receipt=fields)
                self.deadline = time.monotonic() + self.accept_timeout
            elif event == 'cancel_rejected':
                self._update(task, state, detail or 'Nav2 未接受取消请求，继续等待原目标终态')
            elif event in {'rejected', 'failed', *UNCERTAIN}:
                messages = {'rejected': 'Nav2 拒绝目标', 'failed': 'Nav2 执行失败',
                            'unknown': '目标执行状态未知', 'timed_out': '目标回执超时'}
                self._update(task, event, detail or messages[event], nav_receipt=fields)
                if event in UNCERTAIN:
                    self.deadline = None

    def _monitor(self):
        while not self.stop.wait(0.2):
            cancel = None
            vehicle = self.adapter.snapshot()
            with self.lock, self.db:
                if self.active_task is None:
                    continue
                task = self._task(self.active_task)
                pose = vehicle.get('pose')
                nav_terminal = task.get('nav_terminal')
                stopped = vehicle.get('online') and vehicle.get('stopped')
                if stopped and nav_terminal == 'cancelled':
                    self._update(task, 'cancelled', '已收到取消回执，里程计确认车辆停稳', final_pose=pose)
                elif stopped and nav_terminal == 'succeeded' and vehicle.get('localization_valid') and pose:
                    x, y, yaw = task['expected_pose']
                    angle = math.atan2(math.sin(pose[2] - yaw), math.cos(pose[2] - yaw))
                    if math.hypot(pose[0] - x, pose[1] - y) <= 0.4 and abs(angle) <= 0.35:
                        self._update(task, 'succeeded', 'Nav2 已到达，实测位姿在容差内且车辆停稳', final_pose=pose)
                        continue
                if self.active_task is None:
                    continue
                if task['state'] not in UNCERTAIN:
                    if _driver_blocks_motion(vehicle):
                        self._update(task, 'unknown', '驱动未就绪或报告终停，等待停车回执')
                    elif not vehicle.get('online'):
                        self._update(task, 'unknown', '里程计反馈中断，保留车辆占用并等待明确回执')
                    elif not vehicle.get('localization_valid') and task['state'] in {'accepted', 'executing'}:
                        self._update(task, 'unknown', '地图定位反馈中断，保留车辆占用并等待明确回执')
                    elif self.deadline is not None and time.monotonic() >= self.deadline:
                        self._update(task, 'timed_out', '等待执行或停稳超时，保留车辆占用')
                if task['state'] in UNCERTAIN:
                    self.deadline = None
                    if (not task.get('fault_cancel_requested') and not nav_terminal
                            and vehicle.get('accepts_commands') and vehicle.get('goal_task_id') == task['id']):
                        cancel = task['id']
                        self._update(task, task['state'], task['detail'], fault_cancel_requested=True)
            if cancel:
                self._cancel_after_fault(cancel)

    def _cancel_after_fault(self, task_id):
        # A best-effort navigation cancellation does not confirm that the vehicle stopped.
        with self.command_lock:
            if self.adapter.snapshot().get('goal_task_id') != task_id:
                return
            try:
                self.adapter.cancel(task_id)
            except (ValueError, OSError, RuntimeError) as error:
                with self.lock, self.db:
                    task = self._task(task_id)
                    if task and task['state'] in UNCERTAIN and not task.get('nav_terminal'):
                        self._update(task, task['state'], f"{task['detail']}。故障取消请求未获确认：{error}")

    def close(self):
        self.stop.set()
        self.monitor.join()
        self.adapter.close()
        if self.nav_map is not None:
            self.nav_map.close()
