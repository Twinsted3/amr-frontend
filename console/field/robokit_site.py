"""RoboKit vehicle profiles and commissioning. Never infer control from a configured IP."""
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
import math
import re
from datetime import datetime
import threading
import time

from common.telemetry import now, invalid_constant, finite_float, normalize
from field.robokit_lab import require, stationary, statuses, check_permits
from field.robokit_tcp import Connection
from field.site_operations import finite, valid_pose


def decode(raw):
    return json.loads(raw, parse_constant=invalid_constant, parse_float=finite_float)


def configuration(path):
    cfg = decode(path.read_text(encoding='utf-8-sig'))
    require(
        isinstance(cfg, dict)
        and set(cfg)
        <= {'mode', 'vehicles', 'warehouse', 'write', 'allow_motion', 'auto_charge', 'yield_stations'},
        '配置字段无效',
    )
    require(
        cfg.get('mode') in ('loopback', 'field')
        and all(type(cfg.get(k, False)) is bool for k in ('write', 'allow_motion', 'auto_charge')),
        '必须明确模式，权限使用布尔值',
    )
    require(
        isinstance(cfg.get('warehouse'), str) and re.fullmatch(r'[\w.-]{1,64}', cfg['warehouse']), '仓库编号无效'
    )
    bays = cfg.get('yield_stations', [])
    require(
        isinstance(bays, list)
        and all(isinstance(b, str) and b for b in bays)
        and (not bays or cfg['mode'] == 'loopback'),
        '仅隔离验证允许使用指定让行点',
    )
    robots = cfg.get('vehicles')
    require(isinstance(robots, list) and 1 <= len(robots) <= 100, '配置 1 至 100 台车')
    addresses, ids, devices = set(), set(), set()
    for r in robots:
        require(
            isinstance(r, dict) and set(r) == {'id', 'device', 'host', 'base', 'model', 'version'},
            '车辆须填写 id/device/host/base/model/version',
        )
        require(
            all(
                isinstance(r[k], str) and r[k].strip() == r[k] and 0 < len(r[k]) <= 64
                for k in ('id', 'device', 'model', 'host')
            ),
            '车辆标识无效',
        )
        host = IPv4Address(r['host'])
        port = r['base']
        require(type(port) is int and type(r['version']) is int and r['version'] in (1, 2), '协议或端口错误')
        if cfg['mode'] == 'loopback':
            require(str(host) == '127.0.0.1' and 20000 <= port <= 65438, '模拟车仅限回环独立端口')
        else:
            require(
                not (host.is_multicast or host.is_unspecified or host.is_loopback or host.is_reserved)
                and port == 19204,
                '现场车辆需指定实际 IPv4 与标准端口',
            )
        ports = {(str(host), port + i) for i in (0, 1, 2, 3, 6, 97)}
        require(not ports & addresses and r['id'] not in ids and r['device'] not in devices, '车号、设备或端口冲突')
        ids.add(r['id'])
        devices.add(r['device'])
        addresses.update(ports)
    return cfg


def idle_queue(data):
    return all(code in (4, 5, 6) for code in statuses(data).values())


class Unit:
    def __init__(self, row, writable):
        self.row = row
        self.name = row['id']
        self.wire = Connection(
            lambda p: (row['host'], row['base'] + p - 19204), row['version'], writable, commissioned=True
        )
        self.serial = threading.RLock()
        self.info = {}
        self.stamp = None
        self.error = ''
        self.verified = 0.0
        self.sample_guard = threading.RLock()
        self.nick = 'amr-dispatch'
        self.debug = None

    def observe(self):
        with self.sample_guard:
            return self._observe()

    def _observe(self):
        p, _, count = self.wire.latest()
        stamp = p.get('create_on')
        if self.stamp and self.stamp[1] == count:
            require(abs(time.time() - self.stamp[0]) < 0.95, '车辆推送已过期')
            return p
        require(isinstance(stamp, str) and p.get('vehicle_id') == self.name, '车号或时钟异常')
        parsed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        require(parsed.tzinfo is not None, '推送缺少时区')
        source = parsed.timestamp()
        require(abs(time.time() - source) < 0.95, '车辆推送已过期')
        require(not self.stamp or source > self.stamp[0], '车辆推送乱序或重复')
        self.stamp = source, count
        return p

    def identify(self):
        info = self.wire.call(1000)
        require(
            all(
                info.get(k) == self.row[f]
                for k, f in [('vehicle_id', 'id'), ('model', 'model'), ('id', 'device')]
            )
            and isinstance(info.get('version'), str)
            and info['version'],
            '控制器身份或车型不符',
        )
        self.info = info
        self.verified = time.monotonic()
        return info

    def owned(self, lock):
        return isinstance(lock, dict) and self.wire.owns(lock) and lock.get('nick_name') == self.nick

    def guard(self, *, idle=True, own=True, permit=True):
        self.identify()
        p = self.observe()
        if own:
            require(self.owned(self.wire.call(1060)) and self.owned(p.get('current_lock')), '未确认本连接持有控制权')
        if idle:
            require(
                stationary(p)
                and stationary(self.wire.call(1005))
                and idle_queue(self.wire.call(1110))
                and idle_queue(p),
                '车辆未停稳或有在车任务',
            )
        if permit:
            check_permits(p)
            self.live_permits(p)
            require(not p.get('slam_status'), '正在扫图')
        return p

    def live_permits(self, p):
        # Independent reads immediately before a new execution. Stale pushes alone do not grant permission.
        observed = {}
        for kind in (1006, 1007, 1012, 1050):
            observed.update(self.wire.call(kind))
        observed['fork'] = self.wire.call(1028)
        check_permits(observed)
        require(p.get('fork', {}).get('fork_auto_flag') is True, '货叉许可变化')

    def public(self):
        result = dict(
            id=self.name,
            host=self.row['host'],
            version=self.info.get('version'),
            online=False,
            owned=False,
            fault=self.error,
        )
        try:
            p = self.observe()
            result.update(
                localization_valid=(
                    p.get('reloc_status') == 1
                    and p.get('loc_state') == 0
                    and finite(p.get('confidence'))
                    and 0.8 <= p['confidence'] <= 1
                ),
                online=True,
                owned=self.owned(p.get('current_lock')),
                station=p.get('current_station'),
                map=p.get('current_map'),
                pose=[p.get(k) for k in ('x', 'y', 'angle')],
                stopped=stationary(p),
                soc=p.get('battery_level'),
                charging=p.get('charging'),
                fork=p.get('fork'),
                scan=p.get('slam_status'),
                reloc=p.get('reloc_status'),
                blocked=p.get('blocked'),
                emergency=p.get('emergency'),
                soft=p.get('soft_emc'),
                navigation=p.get('task_status'),
                errors=p.get('errors'),
                owner=(p.get('current_lock') or {}).get('nick_name'),
            )
        except (ValueError, OSError, AttributeError) as exc:
            result.update(fault=str(exc), online=False)
        return result


class Commissioning:
    def __init__(self, dispatch, cfg, enable):
        self.dispatch, self.db, self.cfg = dispatch, dispatch.db, cfg
        self.lab = cfg['mode'] == 'loopback'
        self.writable = enable and cfg.get('write', False)
        self.motion = self.writable and cfg.get('allow_motion', False)
        require(self.lab or not self.motion or len(cfg['vehicles']) == 1, '现场多车运动尚未核定')
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.error = ''
        self.hold = ''
        self.cycles = []
        self.waiting = {}
        with dispatch.lock, self.db:
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS rk_events(seq INTEGER PRIMARY KEY, at TEXT, vehicle TEXT,
                    job TEXT, event TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS rk_jobs(seq INTEGER PRIMARY KEY, id TEXT UNIQUE,
                    state TEXT, priority INTEGER, body TEXT);
                CREATE INDEX IF NOT EXISTS rk_open ON rk_jobs(state,priority DESC,seq);
            """
            )
            state = dispatch.state()
            profile = [cfg['warehouse'], cfg['vehicles']]
            require(state.setdefault('rk_profile', profile) == profile, '运行库绑定的站场或车队配置不一致')
            dispatch.store_state(state)
            self.mid = state.get('map_id')
            self.pending = state.get('rk_pending')
            self.scan = state.get('rk_scan', {})
            self.tokens = state.get('rk_tokens', {})
            self.geometry = dispatch.map(self.mid) if self.mid else None
            self.doc = dispatch.map(self.mid, raw=True) if self.mid else None
        self.units = {r['id']: Unit(r, self.writable) for r in cfg['vehicles']}
        self.pool = ThreadPoolExecutor(max_workers=min(len(self.units), 16), thread_name_prefix='rk')
        self.busy = set()

    def event(self, name, action, detail='', job=''):
        with self.dispatch.lock, self.db:
            self.db.execute(
                'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
                (now(), name, job, action, str(detail)[:512]),
            )

    def persist(self, **changes):
        with self.dispatch.lock, self.db:
            state = self.dispatch.state()
            state.update(changes)
            self.dispatch.store_state(state)

    def fence(self):
        require(not self.stop.is_set() and not self.error, self.error or '服务已停止')
        require(self.writable, '只读部署')
        require(not self.busy and not self.open_jobs(), '请先核对未结束任务')

    def map_state(self):
        with self.lock:
            mid = self.mid if not self.pending else None
            if mid:
                try:
                    for unit in self.units.values():
                        self.verify_map(unit, unit.observe(), loc=False)
                except (ValueError, OSError):
                    mid = None
            return dict(
                active_map_id=mid,
                active_map_name=self.geometry['name'] if mid else None,
                active_warehouse=self.cfg['warehouse'],
                map_status=dict(
                    state='applied' if mid else 'uncertain' if self.mid or self.pending else 'unapplied',
                    detail='已核对载图，派单另核定位' if mid else '待载图核对或重新应用',
                ),
            )

    def verify_map(self, unit, p, *, loc=True):
        require(
            self.mid
            and not self.pending
            and p.get('current_map') == self.geometry['name']
            and self.tokens.get(unit.name)
            and p.get('current_map_md5') == self.tokens[unit.name]
            and type(p.get('loadmap_status')) is int
            and p['loadmap_status'] == 1,
            '地图标识或版本不符',
        )
        if loc:
            require(
                type(p.get('reloc_status')) is int
                and p['reloc_status'] == 1
                and type(p.get('loc_state')) is int
                and p['loc_state'] == 0
                and finite(p.get('confidence'))
                and 0.8 <= p['confidence'] <= 1
                and valid_pose([p.get(k) for k in ('x', 'y', 'angle')]),
                '定位未确认',
            )

    def vehicles(self):
        result = []
        for i, u in enumerate(self.units.values(), 1):
            try:
                p = u.observe()
                telemetry = dict(
                    online=True,
                    mode='tcp',
                    stream_active=True,
                    simulated=self.lab,
                    vehicle=normalize(dict(data=p, received_at=now())),
                )
            except (ValueError, OSError):
                telemetry = {'online': False}
            result.append(
                dict(
                    id=i,
                    vehicle_id=u.name,
                    name=u.name,
                    source='tcp',
                    host=u.row['host'],
                    port=u.row['base'] + 97,
                    telemetry=telemetry,
                )
            )
        return result

    def install(self, u, doc):
        with u.serial:
            u.guard()
            call = u.wire.call
            name = doc['header']['mapName']
            maps = call(1300).get('maps')
            require(isinstance(maps, list), '缺少控制器地图清单')
            request = {'map_name': name}
            if name not in maps:
                call(4010, doc)
            require(call(4011, request) == doc, '同名地图内容不符，禁止覆盖')
            u.guard()
            call(2022, request)
            end = time.monotonic() + 8
            while time.monotonic() < end:
                time.sleep(0.1)
                loaded = call(1300)
                token = loaded.get('current_map_md5')
                if not token or loaded.get('current_map') != name or call(1022).get('loadmap_status') != 1:
                    continue
                p = u.observe()
                if (
                    p.get('current_map') != name
                    or p.get('current_map_md5') != token
                    or p.get('loadmap_status') != 1
                ):
                    continue
                points = {a['instanceName']: a for a in doc['advancedPointList']}
                stations = call(1301).get('stations')
                require(isinstance(stations, list) and len(stations) == len(points), '站点数量不一致')
                for s in stations:
                    a = points.pop(s['id'], None)
                    require(
                        a
                        and finite(s.get('r'))
                        and all(finite(s.get(k)) for k in ('x', 'y'))
                        and math.dist([s['x'], s['y']], [a['pos']['x'], a['pos']['y']]) < 0.001
                        and (
                            a.get('ignoreDir')
                            or a.get('dir') is None
                            or abs(math.remainder(a['dir'] - s['r'], math.tau)) < 0.001
                        ),
                        '站点坐标或朝向不符',
                    )
                require(u.owned(call(1060)), '切图期间失权')
                return token
            raise ValueError('载图未确认')

    def apply(self, mid):
        with self.lock:
            self.fence()
            require(not self.scan and type(mid) is int, '扫图尚未结束或地图编号错误')
            with self.dispatch.lock:
                doc = self.dispatch.map(mid, raw=True)
                geo = self.dispatch.map(mid)
                require(self.dispatch.map_warehouse(mid) == self.cfg['warehouse'], '地图站场不一致')
            require(re.fullmatch('[A-Za-z0-9_-]+', geo['name']), '控制器图名限英文字母、数字、下划线与短横线')
            self.validate_graph(doc, geo)
            self.pending = mid
            self.persist(rk_pending=mid, map_cutover={'old': self.mid, 'target': mid})
            self.event('*', 'map-staged', mid)
            futures = {u.name: self.pool.submit(self.install, u, doc) for u in self.units.values()}
            results, errors = {}, []
            for k, f in futures.items():
                try:
                    results[k] = f.result()
                except Exception as exc:
                    errors.append(f'{k} {exc}')
            require(not errors, '切图未完成，冻结派单。可重新应用已核对版本。' + ' / '.join(errors[:3]))
            self.persist(map_id=mid, preview_map_id=mid, rk_tokens=results, rk_pending=None, map_cutover=None)
            self.mid, self.geometry, self.doc, self.tokens, self.pending = mid, geo, doc, results, None
            self.event('*', 'map-confirmed', mid)
            return self.map_state()

    def operate(self, body):
        op, name = body.get('op'), body.get('vehicle')
        require(isinstance(name, str) and name in self.units and isinstance(op, str), '请选择已登记车辆和操作')
        u = self.units[name]
        call = u.wire.call
        with self.lock, u.serial:
            require(not self.error and not self.stop.is_set(), '调度已冻结')
            if op == 'status':
                info = call(1000)
                matches = all(
                    info.get(key) == u.row[prop]
                    for key, prop in (('vehicle_id', 'id'), ('model', 'model'), ('id', 'device'))
                )
                return dict(
                    identity_matches=matches, device=info, lock=call(1060), scan=call(1025), tasks=call(1110)
                )
            u.identify()
            if op == 'maps':
                return call(1300)
            if op == 'download':
                key = body.get('name')
                require(isinstance(key, str) and re.fullmatch('[A-Za-z0-9_-]+', key), '地图名称无效')
                return self.dispatch.add_map(
                    call(4011, {'map_name': key}), allow_empty=True, warehouse=self.cfg['warehouse']
                )
            require(self.writable, '部署为只读')
            if op == 'acquire':
                p = u.observe()
                require(call(1060).get('locked') is False, '已有控制方，不自动抢占')
                require(stationary(p) and stationary(call(1005)), '车辆未停稳')
                require(self.can_acquire(u, call(1110)), '存在未核对的在车任务')
                self.event(name, op)
                call(4005, {'nick_name': u.nick})
                require(u.owned(call(1060)), '获取控制权未确认')
                return {'owned': True}
            require(u.owned(call(1060)), '控制权不属于本服务')
            if op in ('stop', 'fork_stop', 'soft_stop'):
                self.event(name, op)
                return (
                    call(6004, {'status': True})
                    if op == 'soft_stop'
                    else call(2000 if op == 'stop' else 6041)
                )
            self.fence()
            if op == 'release':
                require(not self.scan, '请先完成扫图')
                u.guard(permit=False)
                self.event(name, op)
                call(4006)
                require(call(1060).get('locked') is False, '释放控制权未确认')
                return {'owned': False}
            if op in ('scan', 'finish', 'result'):
                require(not self.scan or self.scan['vehicle'] == name, '其他车辆正在扫图')
                p = u.guard(permit=False)
                check_permits(p)
                u.live_permits(p)
                if op == 'scan':
                    require(
                        not self.scan and not self.pending and call(1025).get('slam_status') == 0, '扫图或切图未决'
                    )
                    self.scan = {'vehicle': name, 'state': 'starting'}
                    self.persist(rk_scan=self.scan)
                    self.event(name, op)
                    call(6100, {'slam_type': 1, 'real_time': False})
                    require(call(1025).get('slam_status') == 1, '等待控制器确认扫图')
                    self.scan['state'] = 'scanning'
                elif op == 'finish':
                    require(self.scan and call(1025).get('slam_status') == 1, '当前无本次扫图')
                    self.scan['state'] = 'building'
                    self.persist(rk_scan=self.scan)
                    self.event(name, op)
                    call(6101)
                else:
                    require(self.scan and self.scan['state'] == 'building', '请先结束扫图')
                    for _ in range(20):
                        reply = call(1025, {'return_resultmap': True})
                        raw = reply.get('resultmap')
                        if reply.get('slam_status') == 0 and raw:
                            doc = decode(raw) if isinstance(raw, str) else raw
                            item = self.dispatch.add_map(
                                doc, allow_empty=True, warehouse=self.cfg['warehouse']
                            )
                            self.persist(rk_scan={}, preview_map_id=item['id'])
                            self.scan = {}
                            self.event(name, 'scan-saved', item['id'])
                            return item
                        time.sleep(0.15)
                    raise ValueError('建图结果暂未返回，请稍后重新获取')
                self.persist(rk_scan=self.scan)
                return self.scan
            if op == 'jog':
                require(self.motion and len(self.units) == 1 and not self.pending, '仅开放单车调试')
                p = u.guard(permit=False)
                check_permits(p)
                u.live_permits(p)
                key = body.get('direction')
                moves = {
                    'forward': (0.1, 0.0),
                    'reverse': (-0.1, 0.0),
                    'left': (0.1, 0.05),
                    'right': (0.1, -0.05),
                }
                require(key in moves, '方向无效')
                vx, w = moves[key]
                self.event(name, op, key)
                return call(2010, dict(vx=vx, w=w, duration=250))
            require(not self.scan and not self.pending, '请完成扫图和地图核对')
            if op == 'soft_reset':
                require(self.lab and body.get('confirm') is True, '现场复位未核准')
                u.guard(permit=False)
                self.event(name, op)
                return call(6004, {'status': False})
            if op == 'cancel_debug':
                require(self.lab and u.debug and idle_queue(call(1110)), '仅取消本会话模拟调试')
                nav = call(1020)
                require(nav.get('task_type') == 7 and nav.get('task_status') == 2, '当前没有调试运动')
                self.event(name, op)
                call(3003)
                u.debug = None
                return call(1020)
            if op in ('translate', 'rotate', 'arc'):
                require(self.lab and self.motion and len(self.units) == 1, '仅限隔离单车调试')
                p = u.guard()
                self.verify_map(u, p)
                value = body.get('amount')
                require(finite(value) and 0 < abs(value) <= (1 if op == 'translate' else 90), '调试量超出范围')
                require(call(1020).get('task_status') in (0, 4, 5, 6), '当前导航未结束')
                if op == 'translate':
                    code, args = 3055, dict(dist=abs(value), vx=math.copysign(0.1, value), mode=0)
                elif op == 'rotate':
                    code, args = 3056, dict(
                        angle=math.radians(abs(value)), vw=math.copysign(0.1, value), mode=0
                    )
                else:
                    radius = body.get('radius')
                    require(finite(radius) and 1.27 <= radius <= 3, '模拟弧线半径超出范围')
                    code, args = 3058, dict(
                        rot_radius=math.copysign(radius, value),
                        rot_degree=abs(value),
                        rot_speed=math.copysign(0.05, value),
                        mode=0,
                    )
                self.event(name, op, args)
                u.debug = code
                call(code, args)
                return call(1020)
            if op == 'fork':
                height = body.get('height')
                require(self.lab and self.motion and finite(height) and 0.085 <= height <= 1.6, '仅模拟车支持限定高度')
                u.guard()
                self.event(name, op, height)
                call(6040, {'height': height})
                return call(1028)
            p = u.guard()
            self.verify_map(u, p, loc=False)
            require(body.get('map_id') == self.mid and type(body.get('map_id')) is int, '图版已变化')
            if op == 'cancel_loc':
                self.event(name, op)
                return call(2004)
            require(op == 'locate', '不支持的操作')
            station = body.get('station')
            args = {'isAuto': True}
            if station:
                require(station in self.geometry['stations'], '站点无效')
                x, y = self.geometry['stations'][station]
                angle = body.get('angle', 0)
                require(finite(angle) and abs(angle) <= math.pi, '朝向必须为弧度')
                args = dict(x=x, y=y, angle=angle)
            self.event(name, op, args)
            call(2002, args)
            return {'reloc_status': call(1021).get('reloc_status')}

    def events(self):
        with self.dispatch.lock:
            return [
                dict(seq=s, at=t, vehicle=v, job=j, event=e, detail=d)
                for s, t, v, j, e, d in self.db.execute('SELECT * FROM rk_events ORDER BY seq DESC LIMIT 100')
            ]

    def close(self):
        self.stop.set()
        self.worker.join()
        self.pool.shutdown(wait=True)
        with ThreadPoolExecutor(16) as pool:
            list(pool.map(lambda u: u.wire.close(), self.units.values()))
