"""Single-vehicle, exclusive-route lab. No site configuration or live target support."""

import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
import uuid

from common.maps import shortest_edges
from common.telemetry import normalize, now, source_receive_delta
from field.operations import FieldError
from field.robokit_tcp import Connection
from field.site_operations import FINAL, SiteOperations, finite, valid_pose

WAREHOUSE = 'TCP-LAB'
NICK = 'lab-dispatch'
LOG = logging.getLogger(__name__)
FIELDS = {
    1004: ('x', 'y', 'angle', 'confidence', 'current_station'),
    1005: ('vx', 'vy', 'w', 'is_stop'),
    1006: ('blocked',),
    1007: ('battery_level', 'charging', 'manual_charge', 'auto_charge'),
    1012: ('emergency', 'driver_emc', 'soft_emc'),
    1021: ('reloc_status',),
    1022: ('loadmap_status',),
    1050: ('fatals', 'errors', 'warnings', 'notices'),
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def statuses(data):
    package = data.get('task_status_package', data)
    require(isinstance(package, dict), '任务包无效')
    rows = package.get('task_status_list')
    require(isinstance(rows, list) and data.get('task_status_list', rows) == rows, '任务列表缺失或冲突')
    result = {}
    for row in rows:
        require(isinstance(row, dict), '任务条目无效')
        uid, status = row.get('task_id'), row.get('status')
        require(isinstance(uid, str) and uid and uid not in result and type(status) is int
                and status in (0, 1, 2, 3, 4, 5, 6, 7, 404), '任务 ID 或状态无效')
        result[uid] = status
    return result


def check_route(data, segments, states):
    """Preserve the reported execution order. Only compare current endpoints on active reports."""
    view = statuses(data)
    active = [(s['task_id'], code) for s, code in zip(segments, states) if code in (1, 2, 3)]
    for segment, code in zip(segments,states):
        observed=view.get(segment['task_id'])
        if observed is not None and observed!=code:
            return False
    actual = [(key, value) for key, value in view.items() if value in (1, 2, 3)]
    if actual != active:
        return False
    package = data.get('task_status_package', data)
    for segment, code in zip(segments, states):
        if code in (2, 3):
            for key, field in [('source_name', 'source_id'), ('target_name', 'id')]:
                if package.get(key) not in (None, '', segment[field]):
                    raise ValueError('车端当前执行路径与已发授权不符')
    return True


def check_permits(values):
    for key in ('emergency', 'driver_emc', 'soft_emc', 'blocked', 'charging', 'auto_charge', 'manual_charge'):
        require(values.get(key) is False, f'{key} 异常或缺失')
    for key in ('fatals', 'errors', 'warnings', 'notices'):
        alarms = values.get(key)
        require(isinstance(alarms, list) and (key not in ('fatals', 'errors') or not alarms), f'{key} 异常')
        for alarm in alarms:
            require(isinstance(alarm, dict) and not {'54004', '54025', '54013'}.intersection(alarm),
                    '禁止派单的报警')
    fork = values.get('fork')
    require(isinstance(fork, dict) and fork.get('fork_auto_flag') is True, '货叉不在自动模式')
    soc = values.get('battery_level')
    require(finite(soc) and 0 < soc <= 1, '电量无效或耗尽')


def stationary(values):
    speeds = [values.get(key) for key in ('vx', 'vy', 'w')]
    require(all(map(finite, speeds)) and type(values.get('is_stop')) is bool, '速度或停稳标志无效')
    return values['is_stop'] and max(map(abs, speeds)) <= .01


def setup_map(dispatch, base, version, slot):
    asset = 'robokit_bridge.smap' if slot else 'robokit_lab.smap'
    raw = (Path(__file__).resolve().parents[1] / 'sim' / asset).read_bytes()
    doc = json.loads(raw)
    maps = dispatch.map_snapshot()['maps']
    if not maps:
        dispatch.add_map(doc, warehouse=WAREHOUSE)
        maps = dispatch.map_snapshot()['maps']
    mid = maps[0]['id']
    fingerprint = hashlib.md5(raw, usedforsecurity=False).hexdigest()
    with dispatch.lock, dispatch.db:
        require(len(maps) == 1 and dispatch.map(mid, raw=True) == doc and dispatch.map_warehouse(mid) == WAREHOUSE,
                '模拟车数据库的预装图不匹配')
        state = dispatch.state()
        profile = [base, version, fingerprint]
        require(state.setdefault('lab_profile', profile) == profile, '模拟端口、版本或地图已变化，请使用独立库')
        state['site_active'] = dict(warehouse=WAREHOUSE, name=maps[0]['name'], id=mid)
        state['site_map_status'] = dict(state='applied', detail='隔离模拟车预装图')
        dispatch.store_state(state)
    return mid, fingerprint, dispatch.map(mid)


class LabOperations(SiteOperations):
    """Reuse the site ledger and admission checks, with a segment-based TCP executor."""

    def __init__(self, dispatch, base, version=2, writable=False, *, slot=None, validate_grant=None):
        require(20000 <= base <= 65438 and version in (1, 2), '模拟车端口或版本无效')
        self.slot, self.grant = slot, None
        self.validate_grant = validate_grant
        self.mid, self.fingerprint, self.geometry = setup_map(dispatch, base, version, slot)
        self.base = base
        self.acquire = writable
        self.last_stop = None
        self.last_source = ''
        car = 'LAB-TCP-' + (slot or '01')
        self.cached = dict(id=car, online=False, fault='等待模拟车推送')
        self.feed = None
        connection = Connection(lambda port: ('127.0.0.1', base + port - 19204), version, writable)
        try:
            super().__init__(dispatch, connection, car, writable)
        except Exception:
            connection.close()
            raise

    def _verify_map(self, values):
        require(values.get('current_map') == self.geometry['name']
                and values.get('current_map_md5') == self.fingerprint, '车端地图名称或内容不一致')
        for key in ('loadmap_status', 'reloc_status'):
            require(type(values.get(key)) is int and values[key] == 1, f'{key} 未就绪')
        require(finite(values.get('confidence')) and values['confidence'] >= .8, '定位置信度不足')

    def _read(self, task, *, acquire=False):
        wire = self.adapter
        call = wire.call
        push, age, count = wire.latest()
        stamp = push.get('create_on')
        delta = source_receive_delta(stamp, now())
        require(push.get('vehicle_id') == self.vehicle_id and delta is not None and abs(delta) < 1
                and stamp >= self.last_source, '推送车号或源时间异常')
        self.last_source = stamp
        self._verify_map(push)
        require(type(push.get('loc_state')) is int and push['loc_state'] == 0, '定位异常')
        info = call(1000)
        require(info.get('vehicle_id') == self.vehicle_id and info.get('id') == 'lab-device-' + (self.slot or '01')
                and info.get('model') == 'loopback-fork' and info.get('version') == f'3.{wire.version+3}-lab'
                and info.get('netprotocol_version') == str(wire.version), '非指定模拟车或协议版本不符')
        active = call(1300)
        require(all(info.get(k) == active.get(k) for k in ('current_map', 'current_map_md5')), '身份和载图结果冲突')
        stations = call(1301).get('stations')
        expected = self.geometry['stations']
        require(isinstance(stations, list) and len(stations) == len(expected), '站点数量不一致')
        seen = set()
        for station in stations:
            require(isinstance(station, dict), '站点格式错误')
            name = station.get('id')
            xy = [station.get('x'), station.get('y')]
            require(isinstance(name, str) and name in expected and name not in seen and all(map(finite, xy))
                    and math.dist(xy, expected[name]) < .001 and station.get('r') == 0, '站点档案不一致')
            seen.add(name)
        snapshot = {k: active.get(k) for k in ('current_map', 'current_map_md5')}
        for kind, keys in FIELDS.items():
            reply = call(kind)
            snapshot.update({k: reply.get(k) for k in keys})
        snapshot['fork'] = call(1028)
        self._verify_map(snapshot)
        pose = [snapshot.get(k) for k in ('x', 'y', 'angle')]
        require(valid_pose(pose), '位姿无效')
        position = snapshot.get('current_station')
        at_station = (isinstance(position, str) and position in expected
                      and math.dist(pose[:2], expected[position]) <= .08)
        stopped = stationary(snapshot) and stationary(push)
        pushed_pose = [push.get(k) for k in ('x', 'y', 'angle')]
        require(valid_pose(pushed_pose), '缺少推送位姿')
        if stopped:
            require(math.dist(pose[:2], pushed_pose[:2]) < .08 and push.get('current_station') == position
                    and abs(math.remainder(pose[2] - pushed_pose[2], math.tau)) < .1, '停稳位姿尚未一致')
        package = statuses(push)
        report = call(1110)
        queue = statuses(report)
        ids = [s['task_id'] for s in task['segments']] if task else []
        require(all(s in (1, 2, 3, 4, 5, 6) and (s in (4, 5, 6) or uid in ids)
                    for view in (queue, package) for uid, s in view.items()), '存在外来任务或未决状态')
        segment_states = []
        if task:
            result = statuses(call(1110, {'task_ids': ids}))
            require(set(result) == set(ids), '未返回完整的逐段结果')
            segment_states = [result[i] for i in ids]
        aligned = not task or all(check_route(v, task['segments'], segment_states) for v in (report, push))
        reason = ''
        try:
            check_permits(push)
            check_permits(snapshot)
        except ValueError as exc:
            reason = str(exc)
        lock = call(1060)
        if (self.acquire and acquire and lock.get('locked') is False and not reason
                and (task and all(s in (1, 2, 3, 4, 5, 6) for s in segment_states)
                     or not task and stopped and at_station)):
            self.acquire = False
            call(4005, {'nick_name': NICK})
            lock = call(1060)
        owned = wire.owns(lock) and lock.get('nick_name') == NICK
        pushed_lock = push.get('current_lock')
        confirmed = (owned and isinstance(pushed_lock, dict) and wire.owns(pushed_lock)
                     and pushed_lock.get('nick_name') == NICK)
        if not confirmed and not reason:
            reason = '未确认本控制连接持有控制权' if self.allow_commands else '模拟车只读模式'
        age = max(age, abs(source_receive_delta(stamp, now())))
        require(age <= .85, '本次核对耗时过长，车况已过期')
        self.feed = dict(mode='tcp', simulated=True, online=True, stream_active=True, status='模拟车推送',
                         vehicle=normalize(dict(data=push, received_at=now())), frame_count=count, age_seconds=age)
        return dict(id=self.vehicle_id, online=True, age_s=age, pose=pose, stopped=stopped,
                    station=position if at_station else None, navigation_ready=at_station, localization_valid=True,
                    accepts_commands=not reason, control_owned=confirmed, safety_ready=not reason, driver_ready=not reason,
                    warehouse=WAREHOUSE, site_warehouse=WAREHOUSE, map_version=self.mid, map_service_ready=False,
                    goal_task_id=task['id'] if task else None, fault=reason, statuses=segment_states,
                    push_count=count, push_time=stamp, queue=queue, pushed=package,
                    battery_percent=self.feed['vehicle']['battery_percent'],
                    protocol=wire.version, aligned=aligned)

    def _pending(self):
        with self.dispatch.lock:
            uid = self.dispatch.state().get('site_goal')
            task = self._task(uid)
            require(uid is None or task is not None, '任务台账不完整')
            return task

    def _vehicle(self):
        return self.cached

    def _public(self, task):
        record = super()._public(task)
        record['allowed_cancel'] = (record['allowed_cancel'] and self.cached.get('accepts_commands') is True
                                    and task['state'] in ('accepted', 'executing', 'paused')
                                    and not task.get('cancel_requested'))
        return record

    def _reason(self, vehicle, state, *, apply=False):
        if apply:
            return '隔离环境只允许使用预装图'
        if vehicle.get('fault'):
            return vehicle['fault']
        if not state.get('site_goal') and not vehicle.get('station'):
            return '未在可信站点，禁止从路中起步'
        return super()._reason(vehicle, state)

    def snapshot(self):
        with self.operations_lock:
            result = super().snapshot()
            car = result['vehicle']
            result['profile'] = 'robokit'
            result['stations'] = result['eligible_stations'] = []
            if car.get('station'):
                for dest in self.geometry['stations']:
                    try:
                        if shortest_edges(self.geometry, car['station'], dest):
                            result['stations'].append(dest)
                    except ValueError:
                        continue
            return result

    def vehicles(self):
        with self.operations_lock:
            return [dict(id=2 if self.slot == 'B' else 1, vehicle_id=self.vehicle_id, name='RoboKit 隔离模拟车', source='tcp', host='127.0.0.1',
                         port=self.base + 97, telemetry=self.feed)]

    def create(self, body):
        with self.operations_lock:
            require(not self.stop.is_set(), '执行端已停止')
            self._refresh()
            return super().create(body)

    def _prepare_goal(self, task, vehicle, geometry):
        edges = shortest_edges(geometry, vehicle['station'], task['target'])
        require(edges and len(edges) <= (3 if self.slot else 2), '需要预装图内有向直连路径')
        if self.slot:
            nodes = [vehicle['station']] + [e['to'] for e in edges]
            require(self.grant and self.grant['order'] == task['id'] and self.grant['nodes'] == nodes
                    and self.grant['vehicle'] == self.vehicle_id, '路径与授权不一致')
            task['grant'] = self.grant
        task['segments'] = [dict(source_id=e['from'], id=e['to'], task_id=uuid.uuid4().hex) for e in edges]
        task['authorized_to'] = edges[-1]['to']
        task['send_phase'] = 'prepared'
        task['pose'][2] = math.atan2(edges[-1]['points'][-1][1] - edges[-1]['points'][0][1],
                                    edges[-1]['points'][-1][0] - edges[-1]['points'][0][0])

    def _save(self, task, state, detail, **updates):
        with self.dispatch.lock, self.dispatch.db:
            self._write_task(task, state, detail, **updates)

    def _submit_goal(self, task):
        try:
            # No bytes sent before the persisted list and a final recheck of the exclusive route.
            if self.slot:
                require(callable(self.validate_grant), '缺少车队授权复核')
                self.validate_grant(task['grant'])
            current = self._read(None)
            require(current['accepts_commands'] and current['stopped']
                    and current['station'] == task['segments'][0]['source_id'], '发送前许可或起点已变化')
        except (ValueError, OSError) as exc:
            self._save(task, 'rejected', str(exc), send_phase='not_sent')
            return
        self._save(task, 'accepting', '等待 13066 和逐段对账', send_phase='sending')
        try:
            self.adapter.call(3066, {'move_task_list': task['segments']})
        except (ValueError, OSError) as exc:
            self._save(task, 'unknown', str(exc), send_phase='unconfirmed')
        else:
            self._save(task, 'accepting', '已收到 13066，等待 1110 对账', send_phase='acknowledged')
        self.last_stop = None
        self._refresh(task)

    def _reconcile(self, task, car):
        statuses_now = car['statuses']
        ids = [s['task_id'] for s in task['segments']]
        prior = task.get('segment_states', [])
        for old, new in zip(prior, statuses_now):
            require(old not in (4, 5, 6) or old == new, '车端终态冲突')
            require(not (old in (2, 3) and new == 1), '车端进度倒退')
        require(all(s in (1, 2, 3, 4, 5, 6) for s in statuses_now),
                f'逐段结果 {statuses_now}，保留占用，不自动重发')
        remaining = [s for s in statuses_now if s != 4]
        require(statuses_now == [4] * (len(ids) - len(remaining)) + remaining, '段完成顺序异常')
        require(not car['fault'], car['fault'])
        detail = ''
        state = 'unknown'
        if remaining and remaining[0] in (1, 2, 3):
            require(all(s == 1 for s in remaining[1:]), '在车队列顺序异常')
            self.last_stop = None
            if not self._aligned(task, car):
                state, detail = 'accepting', '等待 19301 推送与 1110 队列一致'
                car['accepts_commands'] = False
            elif task.get('cancel_requested'):
                state, detail = 'cancelling', '已请求清队，等待真实终态'
            elif remaining[0] == 3:
                state = 'paused' if car['stopped'] else 'accepting'
                detail = '已挂起并停稳' if car['stopped'] else '挂起中，等待停稳'
            else:
                state = 'executing' if remaining[0] == 2 else 'accepted'
                detail = f'已完成 {statuses_now.count(4)}/{len(ids)} 段'
        else:
            require(all(s in (5, 6) for s in remaining), '后续段尚未确认清除')
            for view in (car['queue'], car['pushed']):
                require(not any(s in (1, 2, 3) for s in view.values())
                        and view.get(ids[-1]) == statuses_now[-1], '等待队列和推送核对终态')
            require(car['stopped'], '终态已返回，仍需核实停稳')
            if not remaining:
                goal = task['pose']
                require(car['station'] == task['authorized_to'] and math.dist(car['pose'][:2], goal[:2]) < .08
                        and abs(math.remainder(car['pose'][2] - goal[2], 2 * math.pi)) < .1, '终点位姿不符')
            if self.last_stop is None:
                self.last_stop = car['push_time']
            if self.last_stop == car['push_time']:
                detail = '等待第二帧停稳确认'
            elif not remaining:
                state, detail = 'succeeded', '各段完成，终点和停稳已核实'
            elif 5 in remaining:
                state, detail = 'failed', '车端执行失败，已核对停稳及后段'
            else:
                state, detail = 'cancelled', '已核对取消及停稳'
        if state in FINAL:
            task['final_pose'] = car['pose']
            car['goal_task_id'] = None
        if (state, detail, statuses_now) != (task['state'], task['detail'], prior):
            self._save(task, state, detail, segment_states=statuses_now)

    def _refresh(self, task=None, *, acquire=False):
        if task is None:
            task = self._pending()
        try:
            self.cached = self._read(task, acquire=acquire)
            if task:
                if task['send_phase'] == 'prepared':
                    self._save(task, 'rejected', '任务尚未写出时服务重启', send_phase='not_sent')
                else:
                    self._reconcile(task, self.cached)
        except (OSError, ValueError, OverflowError) as exc:
            self.last_stop = None
            self.feed = None
            self.cached = dict(id=self.vehicle_id, online=False, accepts_commands=False, fault=str(exc))
            if task and (task['state'] != 'unknown' or task['detail'] != str(exc)):
                self._save(task, 'unknown', str(exc))

    @staticmethod
    def _aligned(task, car):
        active = {s['task_id']: status for s, status in zip(task['segments'], car['statuses'])
                  if status in (1, 2, 3)}
        return bool(active) and car.get('aligned', False) and all(
            list(active.items()) == [(k, v) for k, v in view.items() if v in (1, 2, 3)]
            for view in (car['queue'], car['pushed']))

    def action(self, uid, operation):
        with self.operations_lock:
            require(not self.stop.is_set(), '执行端已停止')
            task = self._pending()
            if not self.allow_commands or not task or task['id'] != uid:
                raise FieldError('非当前任务或只读模式')
            deadline = time.monotonic() + .35
            while True:
                self._refresh(task)
                if (task['state'] != 'accepting' or not self.cached.get('online')
                        or self._aligned(task, self.cached) or time.monotonic() >= deadline):
                    break
                time.sleep(.04)
            car = self.cached
            if task['state'] in FINAL:
                return self._public(task)
            if not car.get('accepts_commands') or task.get('cancel_requested'):
                raise FieldError('无法确认执行许可或已请求取消')
            if not self._aligned(task, car):
                raise FieldError('在车队列尚未一致，禁止操作')
            if operation == 'resume' and task['state'] != 'paused':
                raise FieldError('仅可继续已挂起且停稳的任务')
            if operation == 'pause' and task['state'] != 'executing':
                raise FieldError('仅运行中可暂停')
            code = {'cancel': 3067, 'pause': 3001, 'resume': 3002}[operation]
            self._save(task, 'cancelling' if operation == 'cancel' else 'unknown',
                       f'已登记 {code}，等待对账', cancel_requested=operation == 'cancel', last_action=code)
            try:
                self.adapter.call(code)
            except (ValueError, OSError) as exc:
                self._save(task, 'unknown', str(exc))
            self._refresh(task)
            return self._public(task)

    def cancel(self, task_id):
        return self.action(task_id, 'cancel')

    def _monitor(self):
        while not self.stop.wait(.18):
            with self.operations_lock:
                try:
                    self._refresh(acquire=True)
                except (sqlite3.Error, ValueError):
                    LOG.exception('模拟车任务台账不可用，停止放行')
                    self.cached = dict(id=self.vehicle_id, online=False, fault='台账异常，请检查运行库')
                    self.feed = None
                    self.stop.set()

    def close(self):
        self.stop.set()
        self.monitor.join()
        with self.operations_lock:
            try:
                if self.allow_commands and not self._pending() and self.cached.get('stopped'):
                    wire = self.adapter
                    lock = wire.call(1060)
                    if (wire.owns(lock) and lock.get('nick_name') == NICK
                            and all(s in (4, 5, 6) for s in statuses(wire.call(1110)).values())):
                        wire.call(4006)
                        require(wire.call(1060).get('locked') is False, '释放未确认')
            except (OSError, ValueError, sqlite3.Error) as exc:
                LOG.warning('退出模拟车时无法核实控制权释放，%s', exc)
            finally:
                self.adapter.close()
