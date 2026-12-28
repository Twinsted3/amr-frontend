"""RoboKit vehicle profiles and commissioning. Never infer control from a configured IP."""
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
import math
import re
from datetime import datetime
import threading
import time
import uuid

from common.telemetry import now, invalid_constant, finite_float, normalize
from field.robokit_evidence import (
    scan_state, require, stationary, statuses, check_alarms, check_permits, measured_position,
)
from field.robokit_tcp import Connection
from field.robokit_forks import verify_reach, verify_stopped
from field.robokit_capabilities import OPTION_KEYS, capabilities, validate_device
from field.robokit_devices import DeviceOperations, extension_names
from field.robokit_registry import Registry
from field.robokit_startup import FleetStartup
from field.robokit_deployment import SiteConfig, soc_limits, workshop_enabled
from field.robokit_spatial import SpatialMaps
from field.site_operations import finite, valid_pose


def decode(raw):
    return json.loads(raw, parse_constant=invalid_constant, parse_float=finite_float)


def same_map(left, right, key=''):
    """Compare SMAP values, accepting only order changes in uniquely named collections."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same_map(left[k], v, k) for k, v in right.items())
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        if key in ('advancedPointList', 'advancedCurveList') and all(
            isinstance(a, dict) and isinstance(a.get('instanceName'), str) for a in left + right
        ):
            a, b = ({row['instanceName']: row for row in items} for items in (left, right))
            return len(a) == len(left) and len(b) == len(right) and same_map(a, b)
        return all(same_map(a, b) for a, b in zip(left, right))
    return (type(left) is type(right) or finite(left) and finite(right)) and left == right


def read_config(path):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), '部署文件包含重复字段')
        return obj

    return json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=invalid_constant,
                      parse_float=finite_float, object_pairs_hook=unique)


def configuration(path, acceptance=None):
    return validate_config(read_config(path), acceptance)


def validate_config(cfg, acceptance=None):
    require(
        isinstance(cfg, dict)
        and set(cfg)
        <= {
            'mode',
            'vehicles',
            'warehouse',
            'write',
            'allow_motion',
            'auto_charge',
            'idle_forecast',
            'energy_limits',
            'zoning',
            'append_routes',
            'business_orders',
            'charging_strategy',
            'yield_stations',
            'holding_stations',
            'clearance_stations',
            'reserve',
            'scan_preview',
            'reroute',
            'dispatch_policy',
        },
        '配置字段无效',
    )
    require(
        cfg.get('mode') in ('loopback', 'field')
        and all(
            type(cfg.get(k, False)) is bool
            for k in ('write', 'allow_motion', 'auto_charge', 'scan_preview', 'reroute')
        ),
        '必须明确模式，权限使用布尔值',
    )
    require(
        isinstance(cfg.get('warehouse'), str) and re.fullmatch(r'[\w.-]{1,64}', cfg['warehouse']), '仓库编号无效'
    )
    site = SiteConfig(cfg, read_config(acceptance)) if acceptance else None
    workshop = site.scope == 'workshop' if site else cfg['mode'] == 'loopback'
    require('energy_limits' not in cfg or site and site.scope == 'workshop', '电量参数仅限已核准车队')
    require(
        type(cfg.get('idle_forecast', False)) is bool
        and (not cfg.get('idle_forecast') or cfg.get('auto_charge') and workshop),
        '空闲期预测须先核准自动补能与车间调度',
    )
    bays = cfg.get('yield_stations', [])
    if 'dispatch_policy' in cfg:
        from field.robokit_policy import checked_policy

        require(workshop, '须先核准车间调度策略')
        checked_policy(cfg['dispatch_policy'])
    require(
        isinstance(bays, list)
        and all(isinstance(b, str) and b for b in bays)
        and (not bays or workshop),
        '让行点须由车间授权',
    )
    stops = cfg.get('holding_stations', [])
    require(
        isinstance(stops, list)
        and all(isinstance(s, str) and s for s in stops)
        and len(set(stops)) == len(stops)
        and (not stops or workshop),
        '等待线必须是车间指定的不重复普通站点',
    )
    cut = cfg.get('clearance_stations', [])
    require(
        isinstance(cut, list)
        and all(isinstance(n, str) for n in cut)
        and len(set(cut)) == len(cut)
        and set(cut) <= set(stops),
        '段间清场点须为指定等待站的子集',
    )
    robots = cfg.get('vehicles')
    require(isinstance(robots, list) and 1 <= len(robots) <= 100, '配置 1 至 100 台车')
    reserve = cfg.get('reserve', [])
    require(isinstance(reserve, list) and len(robots) + len(reserve) <= 100, '最多配置 100 台受信设备')
    robots = robots + reserve
    addresses, ids, devices = set(), set(), set()
    for r in robots:
        require(
            isinstance(r, dict)
            and set(r) - OPTION_KEYS == {'id', 'device', 'host', 'base', 'model', 'version'},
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
        validate_device(r, cfg['mode'] == 'loopback', site)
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
        ports = {(str(host), port + i) for i in (0, 1, 2, 3, 6, 9, 97)}
        require(not ports & addresses and r['id'] not in ids and r['device'] not in devices, '车号、设备或端口冲突')
        ids.add(r['id'])
        devices.add(r['device'])
        addresses.update(ports)
    require('charging_strategy' not in cfg or cfg['mode']=='loopback' and cfg.get('zoning')
            and cfg['charging_strategy'] in ('fixed','adaptive'),'桩位对照策略仅限隔离车间')
    policy = cfg.get('zoning')
    if 'zoning' in cfg:
        require(workshop and isinstance(policy, dict)
                and set(policy) - {'initial_stock','coordinates','kinematics','cells','headings','basis'} == {'homes', 'stations', 'directions', 'red'}
                and set(policy['homes']) == ids and len(set(policy['homes'].values())) == len(ids)
                and all(policy['stations'][h][1] == 'home' for h in policy['homes'].values()),
                '车间分色须使用已登记的车队及独立车位')
    require(type(cfg.get('business_orders', False)) is bool and (not cfg.get('business_orders')
            or workshop and cfg.get('zoning') and all('io' in v.get('interfaces', [])
                for v in cfg['vehicles'])), '业务队列须逐车核对透传与车间权限')
    require(type(cfg.get('append_routes', False)) is bool
            and (not cfg.get('append_routes') or cfg['mode'] == 'loopback'), '续排仅限核准的独立回环控制器')
    if site:
        site.source = acceptance.resolve()
    return site or cfg


def idle_queue(data):
    return all(code in (4, 5, 6) for code in statuses(data).values())


# An omitted push field is not a negative reading. Only fill it from the
# documented status channel, for this push, without copying arbitrary fields
# (e.g. create_on or indicators belonging to another sensor) across messages.
QUERY_FIELDS = {
    1004: ('x', 'y', 'angle', 'confidence', 'current_station'),
    1005: ('vx', 'vy', 'w', 'is_stop'),
    1006: ('blocked',),
    1007: ('battery_level', 'charging', 'manual_charge', 'auto_charge'),
    1012: ('emergency', 'driver_emc', 'soft_emc'),
    1021: ('reloc_status',),
    1022: ('loadmap_status',),
    1025: ('slam_status',),
    1050: ('fatals', 'errors', 'warnings', 'notices'),
    1300: ('current_map', 'current_map_md5'),
}


class DelayedPush(ValueError):
    """An out-of-order sample cannot grant motion. Waiters can watch for a newer network frame."""

    def __init__(self, unit, count):
        super().__init__('车辆推送乱序或重复')
        self.unit = unit
        self.count = count


class Unit:
    def __init__(self, row, writable, mode, site=None):
        self.row = row
        self.name = row['id']
        self.caps = capabilities(row, mode, site)
        self.order_required = bool(site and site.get('business_orders'))
        self.wire = Connection(
            lambda p: (row['host'], row['base'] + p - 19204),
            row['version'],
            writable,
            commissioned=True,
            groups=self.caps.interfaces,
            push_id=row.get('push_id', 19301),
            raw_index_reply=row.get('raw_index_reply'),
            recognition_reply=row.get('recognition_reply'),
            projection_reply=row.get('projection_reply'),
            legacy_udp=row.get('legacy_scan_udp', False),
        )
        self.serial = threading.RLock()
        self.info = {}
        self.stamp = None
        self.resolved = None
        self.error = ''
        self.verified = 0.0
        self.sample_guard = threading.RLock()
        self.nick = 'amr-dispatch'
        self.debug = None

    def observe(self):
        with self.sample_guard:
            return self._observe()

    def _observe(self):
        p, age, count = self.wire.latest()
        stamp = p.get('create_on')
        if self.stamp and self.stamp[1] == count:
            require(abs(time.time() - self.stamp[0]) < 0.95, '车辆推送已过期')
            return self.resolved
        require(p.get('vehicle_id') == self.name, '推送车号缺失或不符')
        require(isinstance(stamp, str), '推送缺少 create_on，无法核验新鲜度')
        require(type(p.get('ret_code', 0)) is int and not p.get('ret_code'), '推送错误码异常')
        parsed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        require(parsed.tzinfo is not None, '推送缺少时区')
        source = parsed.timestamp()
        require(abs(time.time() - source) < 0.95, '车辆推送已过期')
        if self.stamp and source <= self.stamp[0]:
            raise DelayedPush(self, count)
        started = time.monotonic()
        p = p.copy()
        queries = []
        for code, names in QUERY_FIELDS.items():
            missing = [key for key in names if key not in p]
            if missing:
                live = self.wire.call(code)
                queries.append(code)
                p.update((key, live[key]) for key in missing if key in live)
        for key, code in (('current_lock', 1060), ('fork', 1028), ('task_status_package', 1110)):
            if key not in p:
                live = self.wire.call(code)
                queries.append(code)
                p[key] = live.get(key, live) if code == 1110 else live
        if queries:
            require(age + time.monotonic() - started < 0.65 and abs(time.time() - source) < 0.95, '补查期间推送已过期')
        self.queries = queries
        self.stamp, self.resolved = (source, count), p
        return p

    def identify(self, *, safety_stop=False):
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
        require(info['version'] == self.row.get('firmware', info['version']), '控制器软件版本与配置不符')
        if self.order_required and not safety_stop:
            from field.robokit_onboard import capable
            require(capable(info), '车端未明确启用业务等待队列，禁止提前接单和运动')
        self.info = info
        self.verified = time.monotonic()
        return info

    def owned(self, lock):
        return isinstance(lock, dict) and self.wire.owns(lock) and lock.get('nick_name') == self.nick

    def guard(
        self, *, idle=True, own=True, permit=True, reach=0.0, paused=False,
        loaded=None, reserve_soc=0.0, leaving=False, safety_stop=False,
    ):
        if safety_stop:
            self.identify(safety_stop=True)
        else:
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
            if leaving:
                require(p.get('charging') is False and p.get('auto_charge') is True, '离桩状态未核实')
            check_permits(dict(p, auto_charge=False) if leaving else p)
            actual = self.live_permits(p, leaving=leaving, reach=reach, paused=paused)
            require(scan_state(p) == 0, '正在扫图')
            # 1007 must cover the same leg as the push, including a departure after power-off.
            require(finite(reserve_soc) and 0 <= reserve_soc <= 1, '任务电量储备无效')
            if min(p['battery_level'], actual['battery_level']) < reserve_soc:
                raise ValueError(
                    f"电量不足，推送 {p['battery_level']:.2%}，主动回读 {actual['battery_level']:.2%}，"
                    f"本段需 {reserve_soc:.2%}"
                )
            if loaded is not None:
                verify_stopped(self.caps, p.get('fork'), actual['fork'], loaded=loaded)
        return p

    def live_permits(self, p, *, leaving=False, reset=False, reach=0.0, paused=False):
        # Independent reads immediately before a new execution. Stale pushes alone do not grant permission.
        observed = {}
        for kind in (1006, 1007, 1012, 1050):
            live = self.wire.call(kind)
            observed.update((key, live[key]) for key in QUERY_FIELDS[kind] if key in live)
        observed['fork'] = self.wire.call(1028)
        if reset:
            require(
                observed.get('soft_emc') is True and p.get('soft_emc') is True and scan_state(p) == 0,
                '未核实当前软急停',
            )
            observed['soft_emc'] = False
        if leaving:
            require(
                observed.get('auto_charge') is True
                and observed.get('charging') is False
                and scan_state(p) == 0,
                '未主动确认断电并允许驶离',
            )
            observed['auto_charge'] = False
        check_permits(observed)
        for sample in (p.get('fork'), observed['fork']):
            verify_reach(self.caps, sample, reach, paused=paused)
        if self.caps.reach:
            require(abs(p['fork']['forward_val'] - observed['fork']['forward_val']) < 0.002, '前移轴回读与推送矛盾')
        require(p.get('fork', {}).get('fork_auto_flag') is True, '货叉许可变化')
        return observed

    def public(self, expected_token=None):
        result = dict(
            id=self.name,
            features=sorted(self.caps.enabled),
            reach_limit_m=self.caps.reach,
            interfaces=sorted(self.caps.interfaces),
            operations=extension_names(self),
            spatial_maps='spatial_maps' in self.caps.enabled
            and {'diagnostics', 'localization'} <= self.caps.interfaces,
            raw_scans=bool(self.row.get('raw_index_reply')),
            push_id=self.row.get('push_id', 19301),
            equipment_feedback=self.row.get('equipment_feedback') is True,
            shape_target=self.row.get('shape_target'),
            map_log=dict(
                count=self.wire.log_count, bytes=self.wire.log_bytes, session=self.wire.scan_log.public()
            ),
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
                    type(p.get('reloc_status')) is int
                    and p['reloc_status'] == 1
                    and type(p.get('loc_state')) is int
                    and p['loc_state'] == 0
                    and finite(p.get('confidence'))
                    and 0.8 <= p['confidence'] <= 1
                    and valid_pose([p.get(k) for k in ('x', 'y', 'angle')])
                ),
                online=True,
                status_queries=self.queries,
                owned=self.owned(p.get('current_lock')),
                station=p.get('current_station'),
                map=p.get('current_map'),
                map_verified=bool(
                    expected_token
                    and p.get('current_map_md5') == expected_token
                    and type(p.get('loadmap_status')) is int
                    and p['loadmap_status'] == 1
                ),
                pose=[p.get(k) for k in ('x', 'y', 'angle')],
                stopped=stationary(p),
                soc=p.get('battery_level'),
                charging=p.get('charging'),
                current=p.get('current'),
                voltage=p.get('voltage'),
                attached=p.get('auto_charge'),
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
            try:
                check_alarms(p)
            except ValueError as exc:
                result['fault'] = result['fault'] or str(exc)
        except (ValueError, OSError, AttributeError) as exc:
            result.update(fault=str(exc), online=False)
        return result


class Commissioning(FleetStartup, Registry, DeviceOperations, SpatialMaps):
    def __init__(self, dispatch, cfg, enable):
        self.dispatch, self.db, self.cfg = dispatch, dispatch.db, cfg
        self.site = cfg if isinstance(cfg, SiteConfig) else None
        self.scope = self.site.scope if self.site else None
        self.energy_limits = soc_limits(self.site)
        if self.site:
            self.site.check(cfg)
        self.simulated = cfg['mode'] == 'loopback'
        self.lab = self.simulated and not self.site
        require(workshop_enabled(self) or not (cfg.get('zoning') or cfg.get('business_orders')
                or cfg.get('append_routes')), '未经核准不能启用分色调度或车端队列')
        self.writable = enable and cfg.get('write', False)
        self.motion = self.writable and cfg.get('allow_motion', False)
        self.profiles = {
            r['id']: capabilities(r, cfg['mode'], self.site) for r in cfg['vehicles'] + cfg.get('reserve', [])
        }
        require(workshop_enabled(self) or not self.motion or len(cfg['vehicles']) == 1, '现场多车运动尚未核定')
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
                CREATE TABLE IF NOT EXISTS rk_raw_scans(scan TEXT,idx INTEGER,vehicle TEXT,name TEXT,
                    archive BLOB NOT NULL,PRIMARY KEY(scan,idx));
                CREATE TABLE IF NOT EXISTS rk_spatial_receipts(map_id INTEGER,vehicle TEXT,token TEXT,
                    PRIMARY KEY(map_id,vehicle));
                CREATE TABLE IF NOT EXISTS rk_device_ops(ticket TEXT PRIMARY KEY,vehicle TEXT,action TEXT,
                    api INTEGER,at REAL,detail TEXT,state TEXT DEFAULT 'pending',sequence INTEGER);
                CREATE TABLE IF NOT EXISTS rk_device_feedback(
                    ticket TEXT PRIMARY KEY REFERENCES rk_device_ops(ticket),intent TEXT NOT NULL,
                    reply TEXT,observed TEXT);
                CREATE TABLE IF NOT EXISTS rk_cargo(grant_id TEXT NOT NULL,leg INTEGER NOT NULL,
                    job TEXT NOT NULL,vehicle TEXT NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(grant_id,leg));
                CREATE TABLE IF NOT EXISTS rk_redo(original TEXT PRIMARY KEY, successor TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS rk_road_holds(job TEXT PRIMARY KEY, vehicle TEXT NOT NULL,
                    active INTEGER NOT NULL, body TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS rk_one_stop ON rk_road_holds(vehicle) WHERE active=1;
                CREATE TABLE IF NOT EXISTS rk_jobs(seq INTEGER PRIMARY KEY, id TEXT UNIQUE,
                    state TEXT, priority INTEGER, body TEXT);
                CREATE TABLE IF NOT EXISTS rk_intents(
                    grant_id TEXT NOT NULL, leg INTEGER NOT NULL, job TEXT NOT NULL, vehicle TEXT NOT NULL,
                    map_id INTEGER NOT NULL, segments TEXT NOT NULL, PRIMARY KEY(grant_id,leg));
                -- seq is the rowid. Equal states are already ordered by seq, so
                -- both history pagination and forecast startup can seek backwards.
                -- Existing databases keep their older priority-based rk_open.
                CREATE INDEX IF NOT EXISTS rk_job_state ON rk_jobs(state);
                CREATE INDEX IF NOT EXISTS rk_job_events ON rk_events(job,seq);
                CREATE INDEX IF NOT EXISTS rk_final_events ON rk_events(seq DESC,job)
                    WHERE event IN ('cancelled','succeeded','failed','rejected') AND job<>'';
                CREATE INDEX IF NOT EXISTS rk_job_cargo ON rk_cargo(job);
                CREATE INDEX IF NOT EXISTS rk_job_intents ON rk_intents(job);
                CREATE INDEX IF NOT EXISTS rk_active_seq ON rk_jobs(seq)
                    WHERE state NOT IN ('cancelled','succeeded','failed','rejected');
            """
            )
            state = dispatch.state()
            self.road_holds = {
                v: json.loads(data)
                for v, data in self.db.execute('SELECT vehicle,body FROM rk_road_holds WHERE active=1')
            }
            profile = [cfg['warehouse'], cfg['vehicles']]
            # No implicit migration of a lab, legacy or survey database. Reviewed
            # revisions may extend the map list, never alter a live map or roster.
            if self.site:
                binding = [self.site.purpose, self.scope, self.site.snapshot]
                if 'rk_profile' in state:
                    require(state.get('rk_site') == binding, '运行库与核准用途或参数不符，请用对应独立库')
                state['rk_site'] = binding
            else:
                require('rk_site' not in state, '本库必须使用原车队核准单启动')
            require(state.setdefault('rk_profile', profile) == profile, '运行库绑定的站场或车队配置不一致')
            require(state.setdefault('rk_zoning', cfg.get('zoning')) == cfg.get('zoning'),
                    '禁止变更运行库的车间通行权限')
            self.load_registry(state)
            self.load_obstacles(state)
            require(workshop_enabled(self) or not self.motion or len(self.roster) == 1, '现场禁止多车自动运行')
            dispatch.store_state(state)
            self.mid = state.get('map_id')
            self.pending = state.get('rk_pending')
            self.scan = state.get('rk_scan', {})
            self.fork_request = state.get('rk_fork', {})
            self.location = state.get('rk_location', {})
            self.device_intent = state.get('rk_device', {})
            self.closures = state.get('rk_closures', [])
            self.closure_pending = state.get('rk_path_pending', {})
            self.deferred_path = state.get('rk_deferred_path', {})
            self.reference = state.get('rk_reference', False)
            self.fork_sample = None
            self.tokens = state.get('rk_tokens', {})
            self.geometry = dispatch.map(self.mid) if self.mid else None
            self.doc = dispatch.map(self.mid, raw=True) if self.mid else None
            if self.site:
                require(not self.reference, '现场核准禁止参考图通行')
                if self.doc:
                    self.site.approved_map(self.doc)
                if self.pending:
                    self.site.approved_map(dispatch.map(self.pending, raw=True))
        self.units = {
            n: Unit(self.catalog[n], self.writable, cfg['mode'], self.site)
            for n, r in self.roster.items()
            if r['connected']
        }
        self.pool = ThreadPoolExecutor(max_workers=min(len(self.catalog), 16), thread_name_prefix='rk')
        self.busy = set()

    def supports(self, feature, name=None):
        if name:
            return name in self.profiles and feature in self.profiles[name].enabled
        return any(feature in self.profiles[n].enabled for n in self.roster)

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
        require(not self.barrier_pending, '动态障碍物操作待复核')
        require(not self.closure_pending, '请先核实全车队禁行表')
        require(not self.deferred_path, '请先完成清场后的路线切换')
        require(not self.road_holds, '存在未确认清场的路中停车，禁止调试、重定位或切图')
        require(not self.device_intent, '原单车调试未决，按原编号重新核对')
        require(self.writable, '只读部署')
        require(not self.busy and not self.open_jobs(), '请先核对未结束任务')
        require(not self.fork_request, '货叉指令尚未核实，禁止继续操作')
        require(not self.location, '存在未核实的定位请求，请在原车复核')

    def map_state(self):
        with self.lock:
            mid = self.mid if not self.pending and len(self.units) == len(self.roster) else None
            if mid:
                try:
                    for unit in self.units.values():
                        self.verify_map(unit, unit.observe(), loc=False)
                except (ValueError, OSError):
                    mid = None
            return dict(
                active_map_id=mid,
                reference=self.reference,
                active_map_name=self.geometry['name'] if mid else None,
                active_warehouse=self.cfg['warehouse'],
                map_status=dict(
                    state='applied' if mid else 'uncertain' if self.mid or self.pending else 'unapplied',
                    detail=('已核对参考图，仅限普通站点之间空载通行' if self.reference else '已核对载图，派单另核定位')
                    if mid
                    else '待载图核对或重新应用',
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
                and measured_position(p),
                '定位未确认',
            )

    def verify_active(self, u):
        """A newly connected controller may reuse a vehicle name and the same map name."""
        identity = u.identify()
        loaded = u.wire.call(1300)
        for data in (identity, loaded):
            require(
                data.get('current_map', self.geometry['name']) == self.geometry['name']
                and data.get('current_map_md5', self.tokens[u.name]) == self.tokens[u.name],
                '身份和载图回读冲突',
            )
        loc = u.wire.call(1021).get('reloc_status')
        status = u.wire.call(1022).get('loadmap_status')
        require(
            loaded.get('current_map') == self.geometry['name']
            and loaded.get('current_map_md5') == self.tokens[u.name]
            and type(loc) is int
            and loc == 1
            and type(status) is int
            and status == 1,
            '控制器载图或定位已变化',
        )
        require(u.owned(u.wire.call(1060)), '失去控制权')

    def vehicles(self):
        # The configured catalog has a fixed order bound to this database. Never
        # renumber debug URLs when a vehicle disconnects or a reserve joins.
        result = []
        with self.lock:
            for index, (name, row) in enumerate(self.catalog.items(), 1):
                if name not in self.roster:
                    continue
                record = self.roster[name]
                telemetry = {'online': False, 'mode': 'tcp', 'simulated': self.simulated}
                unit = self.units.get(name)
                if unit:
                    try:
                        sample = unit.observe()
                        telemetry.update(
                            online=True,
                            stream_active=True,
                            vehicle=normalize(dict(data=sample, received_at=now())),
                        )
                    except (ValueError, OSError):
                        pass
                result.append(
                    dict(
                        id=index,
                        vehicle_id=name,
                        name=record['alias'],
                        source='tcp',
                        host=row['host'],
                        port=row['base'] + 97,
                        telemetry=telemetry,
                        vehicle_type='叉车式',
                        model=row['model'],
                        **record.get('profile', {}),
                    )
                )
        return result

    def check_install(self, u, doc):
        with u.serial:
            try:
                u.guard(loaded=False)
                self.check_waiting_orders(u, ())
                maps = u.wire.call(1300).get('maps')
                require(isinstance(maps, list), '缺少地图清单')
                name = doc['header']['mapName']
                if name in maps:
                    require(same_map(u.wire.call(4011, {'map_name': name}), doc), '同名地图内容不符')
            except (OSError, ValueError) as exc:
                raise ValueError(f'{u.name} {exc}') from exc

    def install(self, u, doc, spatial=None):
        with u.serial:
            u.guard(loaded=False if self.site else None)
            call = u.wire.call
            name = doc['header']['mapName']
            maps = call(1300).get('maps')
            require(isinstance(maps, list), '缺少控制器地图清单')
            request = {'map_name': name}
            combined = name not in maps and (spatial is not None or u.row.get('map_transfer') == 'combined')
            previous_token = None
            if spatial is not None and not combined:
                with self.dispatch.lock:
                    saved = self.db.execute(
                        'SELECT token FROM rk_spatial_receipts WHERE map_id=? AND vehicle=?',
                        (self.pending, u.name),
                    ).fetchone()
                require(saved and saved[0], '同名 3D 地图无本版回执，禁止覆盖或仅凭导航层切图')
                previous_token = saved[0]
                listing = call(1302, {'map_names': [name + u.row.get('map_suffix', '')]}).get('map_info')
                require(
                    isinstance(listing, list)
                    and len(listing) == 1
                    and listing[0].get('name') == name + u.row.get('map_suffix', '')
                    and listing[0].get('md5') == previous_token,
                    '原 3D 地图版本已变化',
                )
            if name not in maps:
                call(2025 if combined else 4010, spatial if spatial is not None else doc)
            stored = call(4011, request)
            require(same_map(stored, doc), '同名地图内容不符，禁止覆盖')
            u.guard(loaded=False if self.site else None)
            if not combined:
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
                filename = name + u.row.get('map_suffix', '')
                rows = call(1302, {'map_names': [filename]}).get('map_info')
                require(
                    isinstance(rows, list)
                    and len(rows) == 1
                    and isinstance(rows[0], dict)
                    and rows[0].get('name') == filename
                    and rows[0].get('md5') == token
                    and isinstance(token, str)
                    and token.strip(),
                    '控制器存图与载图版本不一致',
                )
                points = {a['instanceName']: a for a in doc['advancedPointList']}
                stations = call(1301).get('stations')
                require(isinstance(stations, list) and len(stations) == len(points), '站点数量不一致')
                for s in stations:
                    a = points.pop(s['id'], None)
                    require(
                        a
                        and s.get('type', a['className']) == a['className']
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
                u.identify()
                require(u.owned(call(1060)), '切图期间失权')
                if spatial is not None:
                    require(not previous_token or previous_token == token, '3D 载图与原存图回执不符')
                    with self.dispatch.lock, self.db:
                        self.db.execute(
                            'INSERT OR REPLACE INTO rk_spatial_receipts(map_id,vehicle,token) VALUES(?,?,?)',
                            (self.pending, u.name, token),
                        )
                return token
            raise ValueError('载图未确认')

    def apply(self, mid, *, reference=False):
        with self.lock:
            self.fence()
            require(not self.closures, '请先核对和解除当前图版的封路')
            require(not self.barriers, '请先核实并具名解除当前图版的动态障碍物')
            if self.mid:
                self.verify_obstacles(manual=True)
            require(not self.controls['zones'] and not self.controls['chargers'], '请先核对当前图版的限流区和隔离桩位，再切图')
            require(len(self.units) == len(self.roster), '请先连接全部已登记车辆')
            require(not self.scan and type(mid) is int, '扫图尚未结束或地图编号错误')
            with self.dispatch.lock:
                doc = self.dispatch.map(mid, raw=True)
                geo = self.dispatch.map(mid)
                spatial = self.dispatch.map_archive(mid)
                require(self.dispatch.map_warehouse(mid) == self.cfg['warehouse'], '地图站场不一致')
            if spatial is not None:
                require(
                    not reference and all(self.supports_spatial(u) for u in self.units.values()),
                    '须全车队核准 3D 地图，不允许以参考图代替',
                )
                from field.robokit_spatial import decode_spatial

                require(same_map(decode_spatial(spatial)[0], doc), '3D 地图与本版导航层不符')
            require(re.fullmatch('[A-Za-z0-9_-]+', geo['name']), '控制器图名限英文字母、数字、下划线与短横线')
            require(type(reference) is bool and (not reference or self.lab), '参考图通行仅限隔离验证')
            self.validate_graph(doc, geo, reference=reference)
            if self.site:
                self.site.approved_map(doc)
                checks = [self.pool.submit(self.check_install, u, doc) for u in self.units.values()]
                errors = [str(f.exception()) for f in checks if f.exception() is not None]
                require(not errors, '整队预检未通过，未下发地图。' + ' / '.join(errors[:3]))
            self.pending = mid
            self.persist(rk_pending=mid, map_cutover={'old': self.mid, 'target': mid})
            self.event('*', 'map-staged', mid)
            # Spread large workshop downloads over the three independent TCP groups.
            # Bound load without changing timeouts or relaxing a single map receipt.
            devices = list(self.units.values())
            if self.cfg.get('zoning'):
                from itertools import zip_longest
                policy = self.cfg['zoning']
                groups = [[u for u in devices if policy['stations'][policy['homes'][u.name]][0] == z]
                          for z in 'BYG']
                devices = [u for group in zip_longest(*groups) for u in group if u]
            futures = {}
            for i, u in enumerate(devices):
                if self.cfg.get('zoning') and i >= 6:
                    futures[devices[i - 6].name].exception()
                futures[u.name] = self.pool.submit(self.install, u, doc, spatial)
            results, errors = {}, []
            for k, f in futures.items():
                try:
                    results[k] = f.result()
                except Exception as exc:
                    errors.append(f'{k} {exc}')
            require(not errors, '切图未完成，冻结派单。可重新应用已核对版本。' + ' / '.join(errors[:3]))
            controls = dict(map_id=mid, revision=self.controls['revision'] + 1, zones={}, chargers={})
            self.persist(
                map_id=mid,
                preview_map_id=mid,
                rk_tokens=results,
                rk_pending=None,
                map_cutover=None,
                rk_reference=reference,
                rk_controls=controls,
            )
            self.controls = controls
            self.mid, self.geometry, self.doc, self.tokens, self.pending = mid, geo, doc, results, None
            self.reference = reference
            self.graph_id = self.road_map = None
            self.cache.clear()
            self.event('*', 'map-confirmed', mid)
            return self.map_state()

    def verify_fork(self):
        item = self.fork_request
        u = self.units[item['vehicle']]
        p = u.observe()
        require(stationary(p) and u.owned(p.get('current_lock')), '货叉核对等待停车和控制权')
        height = u.wire.call(1028).get('fork_height')
        reported = p.get('fork', {}).get('fork_height')
        if not (
            finite(height)
            and finite(reported)
            and abs(height - reported) < 0.005
            and (item.get('stop') or abs(height - item['height']) < 0.005)
        ):
            self.fork_sample = None
            return
        if not self.fork_sample or abs(height - self.fork_sample[0]) >= 0.005:
            self.fork_sample = (height, p['create_on'])
        elif p['create_on'] != self.fork_sample[1]:
            self.persist(rk_fork={})
            self.fork_request = {}
            self.fork_sample = None
            self.event(u.name, 'fork-stopped' if item.get('stop') else 'fork-confirmed', height)

    def stop_feedback(self, u, op):
        # Read after the command. Never retry a write because the feedback timed out.
        soft = {'soft_stop': True, 'soft_reset': False}.get(op)
        seen = None
        for _ in range(16):
            time.sleep(0.055)
            p = u.observe()
            if not (
                u.owned(p.get('current_lock'))
                and stationary(p)
                and (op != 'cancel_debug' or p.get('task_status') == 6)
                and (soft is None or p.get('soft_emc') is soft)
            ):
                seen = None
                continue
            if seen and seen != p['create_on']:
                if (
                    stationary(u.wire.call(1005))
                    and u.owned(u.wire.call(1060))
                    and (soft is None or u.wire.call(1012).get('soft_emc') is soft)
                ):
                    self.event(u.name, op + '-confirmed')
                    return dict(confirmed=True, stopped=True, soft=soft)
            seen = p['create_on']
        self.event(u.name, op + '-unverified')
        return dict(confirmed=False)

    def operate(self, body):
        with self.lock:
            return self._operate(body)

    def _operate(self, body):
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
                    identity_matches=matches and info.get('version') == u.row.get('firmware', info.get('version')), device=info, lock=call(1060), scan=call(1025), tasks=call(1110)
                )
            if op == 'device_history':
                return dict(records=self.device_history(u, body.get('ticket')))
            if op in ('stop', 'soft_stop', 'fork_stop', 'release'):
                u.identify(safety_stop=True)
            else:
                u.identify()
            if op == 'review_effect':
                return self.review_effect(u, body.get('ticket'))
            if op == 'device':
                return self.device(u, body)
            if op == 'verify_obstacles':
                return self.review_obstacles(u, body)
            if op == 'verify_device':
                require(self.writable, '只读部署')
                return self.verify_device(u, body.get('ticket'))
            if op == 'verify':
                p = u.observe()
                return dict(
                    owned=u.owned(call(1060)),
                    stopped=stationary(p) and stationary(call(1005)),
                    emergency=call(1012),
                    fork=call(1028),
                    battery=call(1007),
                    position=call(1004),
                    localization=call(1021),
                    map=call(1300),
                    queue=call(1110),
                )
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
                require(call(1060).get('locked') is False, '已有控制方，不自动抢占')
                u.wire.begin_session()
                u.identify()
                p = u.observe()
                require(stationary(p) and stationary(call(1005)), '车辆未停稳')
                require(self.can_acquire(u, call(1110)), '存在未核对的在车任务')
                if self.site:
                    self.check_waiting_orders(u, self.open_jobs())
                require(call(1060).get('locked') is False, '核对期间出现其他控制方')
                self.event(name, op)
                call(4005, {'nick_name': u.nick})
                require(u.owned(call(1060)), '获取控制权未确认')
                return {'owned': True}
            require(u.owned(call(1060)), '控制权不属于本服务')
            if op == 'fork_stop' and self.fork_request:
                require(self.fork_request['vehicle'] == name, '待核货叉属于另一车辆')
                self.fork_request['stop'] = True
                self.fork_sample = None
                self.persist(rk_fork=self.fork_request)
            if op in ('stop', 'fork_stop', 'soft_stop'):
                self.event(name, op)
                if op == 'fork_stop':
                    return call(6041)
                if op == 'soft_stop':
                    call(6004, {'status': True})
                else:
                    call(2000)
                return self.stop_feedback(u, op)
            if self.location and op in ('locate', 'cancel_loc', 'check_location'):
                require(self.scope == 'workshop' and self.location['vehicle'] == name
                        and type(body.get('map_id')) is int and body['map_id'] == self.mid
                        and not self.busy and not self.open_jobs(), '须按原车和原图版核对定位')
                if op == 'cancel_loc':
                    return self.location_request(u)
                require(op == 'check_location' or body.get('station') == self.location['station'],
                        '不能变更待核定位的目标站')
                return self.check_location(u)
            self.fence()
            if self.scope == 'workshop':
                require(op not in ('jog', 'scan', 'fork', 'raise', 'lower', 'translate', 'rotate', 'arc'),
                        '分色调度期间不可单车点动、建图或手动升降，请使用单车隔离调试')
            if op == 'release':
                require(not self.scan, '请先完成扫图')
                u.guard(permit=False, safety_stop=True)
                self.event(name, op)
                call(4006)
                require(call(1060).get('locked') is False, '释放控制权未确认')
                return {'owned': False}
            if op == 'scan_sync':
                require(
                    self.scan.get('vehicle') == name and self.scan.get('state') in ('starting', 'building'),
                    '无本车待核扫图请求',
                )
                # A lost 6100/6101 response may be followed by one push from before the change.
                # Only retry observations. Keep the pending ticket on an invalid or persistent mismatch.
                deadline = time.monotonic() + 0.7
                while True:
                    count = u.wire.count
                    p = u.guard(permit=False)
                    observed = scan_state(call(1025))
                    require(
                        observed in (0, self.scan.get('mode', 1), self.scan.get('mode', 2)),
                        '扫图模式与待核请求不符',
                    )
                    if scan_state(p) == observed:
                        break
                    require(
                        time.monotonic() < deadline and u.wire.wait_sample(count, deadline),
                        '等待扫图查询和推送一致',
                    )
                if observed:
                    updated = dict(self.scan, state='scanning')
                else:
                    # A finish in flight may still generate a map. Never discard it on an idle reading.
                    require(self.scan['state'] == 'starting', '请继续获取建图结果')
                    time.sleep(0.25)
                    again = u.guard(permit=False)
                    second = call(1025, {'return_resultmap': True})
                    require(
                        again['create_on'] != p['create_on']
                        and scan_state(again) == 0
                        and scan_state(second) == 0
                        and not second.get('resultmap'),
                        '控制器有待核结果或状态不稳定，保留原请求',
                    )
                    updated = {}
                    u.wire.scan_log.close()
                self.persist(rk_scan=updated)
                self.scan = updated
                self.event(name, 'scan-checked', updated.get('state', 'idle'))
                return updated
            if op == 'rawmaps':
                return self.collect_raw(u, body)
            if op in ('scan', 'finish', 'result'):
                require(not self.scan or self.scan['vehicle'] == name, '其他车辆正在扫图')
                p = u.guard(permit=False)
                check_permits(p)
                u.live_permits(p)
                if op == 'scan':
                    require(not self.barriers, '开始扫图前须先核实并解除具名障碍物')
                    if self.mid:
                        self.verify_obstacles(manual=True)
                    require(not self.scan and not self.pending and scan_state(call(1025)) == 0, '扫图或切图未决')
                    preview = self.cfg.get('scan_preview', self.lab)
                    mode = body.get('slam_type', 2 if preview else 1)
                    require(
                        type(mode) is int
                        and (
                            mode == 1
                            or mode == 2
                            and preview
                            or mode in (3, 4)
                            and self.supports_spatial(u)
                            and 'diagnostics' in u.caps.interfaces
                        ),
                        '未授权此类扫图或缺少状态回读能力',
                    )
                    real = body.get('real_time', mode in (2, 4))
                    require(type(real) is bool and (real == (mode in (2, 4)) or mode == 4), '实时参数与扫描类型不符')
                    self.scan = {'vehicle': name, 'state': 'starting'}
                    if mode in (3, 4):
                        self.scan.update(mode=mode, ticket=uuid.uuid4().hex, next=0)
                    self.persist(rk_scan=self.scan)
                    self.event(name, op)
                    call(6100, {'slam_type': mode, 'real_time': real})
                    require(scan_state(call(1025)) == mode, '等待控制器确认扫图')
                    if mode in (3, 4):
                        require(scan_state(call(1100, {'keys': ['slam_status']})) == mode, '3D 扫图批量查询与单项状态冲突')
                    self.scan['state'] = 'scanning'
                elif op == 'finish':
                    require(
                        self.scan
                        and self.scan['state'] in ('starting', 'scanning')
                        and scan_state(call(1025)) in (self.scan.get('mode', 1), self.scan.get('mode', 2)),
                        '请核对当前扫图状态',
                    )
                    self.scan['state'] = 'building'
                    self.persist(rk_scan=self.scan)
                    self.event(name, op)
                    call(6101)
                else:
                    require(self.scan and self.scan['state'] == 'building', '请先结束扫图')
                    for _ in range(20):
                        reply = call(1025, {'return_resultmap': True})
                        raw = reply.get('resultmap')
                        if scan_state(reply) == 0 and raw:
                            doc = decode(raw) if isinstance(raw, str) else raw
                            item = self.dispatch.add_map(
                                doc, allow_empty=True, warehouse=self.cfg['warehouse']
                            )
                            if self.scan.get('mode') in (3, 4):
                                item.update(
                                    representation='2D 导航层草稿',
                                    scan_ticket=self.scan['ticket'],
                                    raw_files=self.scan['next'],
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
                require(self.motion and len(self.roster) == 1 and not self.pending, '仅开放单车调试')
                require(not self.site or self.supports('manual_motion', name), '未核准单车点动')
                p = u.guard(permit=False)
                check_permits(p)
                actual = u.live_permits(p)
                verify_stopped(u.caps, p.get('fork'), actual['fork'], loaded=False)
                if self.scan:
                    require(
                        self.scan == dict(vehicle=name, state='scanning')
                        and scan_state(call(1025)) in (1, 2),
                        '扫图未确认，禁止点动',
                    )
                else:
                    require(scan_state(call(1025)) == 0, '存在未知扫图')
                key = body.get('direction')
                moves = {
                    'forward': (0.1, 0.0),
                    'reverse': (-0.1, 0.0),
                    'left': (0.1, 0.05),
                    'right': (0.1, -0.05),
                }
                require(key in moves, '方向无效')
                vx, w = moves[key]
                speed = body.get('speed', 0.1)
                turn = body.get('turn', 0.05)
                require(
                    finite(speed) and 0.01 <= speed <= 0.1 and finite(turn) and 0.01 <= turn <= 0.05,
                    '点动速度限 0.01–0.10 m/s，角速度限 0.01–0.05 rad/s',
                )
                vx = math.copysign(speed, vx)
                w = math.copysign(turn, w) if w else 0.0
                self.verify_obstacles(manual=True)
                self.event(name, op, dict(direction=key, vx=vx, w=w))
                return call(2010, dict(vx=vx, w=w, duration=250))
            require(not self.scan and not self.pending, '请完成扫图和地图核对')
            if op == 'soft_reset':
                require(self.supports('reset', name) and body.get('confirm') is True, '复位未核准')
                u.guard(permit=False)
                self.event(name, op)
                call(6004, {'status': False})
                return self.stop_feedback(u, op)
            if op == 'cancel_debug':
                require(
                    self.supports('manual_motion', name) and u.debug and idle_queue(call(1110)), '仅取消本会话调试'
                )
                nav = call(1020)
                require(nav.get('task_type') == 7 and nav.get('task_status') == 2, '当前没有调试运动')
                self.event(name, op)
                call(3003)
                result = call(1020)
                require(result.get('task_type') == 7 and result.get('task_status') == 6, '调试终态未确认，禁止重新下发')
                stopped = self.stop_feedback(u, op)
                require(stopped['confirmed'], '调试已取消，等待停稳和控制权复核')
                u.debug = None
                return dict(result, **stopped)
            if op in ('translate', 'rotate', 'arc'):
                self.verify_obstacles(manual=True)
                require(
                    self.supports('manual_motion', name) and self.motion and len(self.roster) == 1,
                    '只允许经核准的单车调试',
                )
                p = u.guard(loaded=False)
                self.verify_map(u, p)
                verify_stopped(u.caps, p.get('fork'), call(1028))
                value = body.get('amount')
                require(finite(value) and 0 < abs(value) <= (1 if op == 'translate' else 90), '调试量超出范围')
                require(call(1020).get('task_status') in (0, 4, 5, 6), '当前导航未结束')
                limit = 0.05 if op == 'arc' else 0.1
                speed = body.get('speed', limit)
                require(finite(speed) and 0.01 <= speed <= limit, '导航调试速度超出允许范围')
                if op == 'translate':
                    code, args = 3055, dict(dist=abs(value), vx=math.copysign(speed, value), mode=0)
                elif op == 'rotate':
                    code, args = 3056, dict(
                        angle=math.radians(abs(value)), vw=math.copysign(speed, value), mode=0
                    )
                else:
                    radius = body.get('radius')
                    require(finite(radius) and 1.27 <= radius <= 3, '模拟弧线半径超出范围')
                    code, args = 3058, dict(
                        rot_radius=math.copysign(radius, value),
                        rot_degree=abs(value),
                        rot_speed=math.copysign(speed, value),
                        mode=0,
                    )
                self.event(name, op, args)
                u.debug = code
                call(code, args)
                return call(1020)
            if op in ('fork', 'raise', 'lower'):
                height = body.get('height')
                if op != 'fork':
                    current = call(1028).get('fork_height')
                    require(finite(current), '无法读取当前叉高')
                    height = round(current + (0.05 if op == 'raise' else -0.05), 3)
                require(
                    self.supports('height', name) and self.motion and u.caps.height(height), '调试未授权或超出车型叉高'
                )
                p = u.guard(loaded=False)
                verify_stopped(u.caps, p.get('fork'), call(1028))
                self.fork_request = dict(vehicle=name, height=height)
                self.fork_sample = None
                self.persist(rk_fork=self.fork_request)
                self.event(name, op, height)
                call(6040, {'height': height})
                for _ in range(8):
                    time.sleep(0.075)
                    self.verify_fork()
                    if not self.fork_request:
                        return dict(confirmed=True, height=height)
                return dict(confirmed=False, height=height)
            p = u.guard()
            self.verify_map(u, p, loc=False)
            require(body.get('map_id') == self.mid and type(body.get('map_id')) is int, '图版已变化')
            if op == 'cancel_loc':
                if self.scope == 'workshop':
                    return self.location_request(u)
                self.event(name, op)
                call(2004)
                code = call(1021).get('reloc_status')
                return {'reloc_status': code, 'confirmed': code == 0, 'detail': '取消定位结果以控制器状态为准'}
            require(op == 'locate', '不支持的操作')
            station = body.get('station')
            if self.cfg.get('zoning'):
                require(station and self.workshop_match(name, station) and self.workshop_role(station)
                        in ('home', 'wait', 'store'), '车间图仅允许定位到本色核准停车位')
            args = {'isAuto': True}
            if body.get('pose') is not None:
                pose = body['pose']
                require(not station and valid_pose(pose) and abs(pose[2]) <= math.pi, '坐标或朝向无效')
                points = list(self.geometry['stations'].values()) + self.geometry['background']
                require(
                    all(min(a[i] for a in points) <= pose[i] <= max(a[i] for a in points) for i in (0, 1)),
                    '重定位点超出当前地图',
                )
                args = dict(x=pose[0], y=pose[1], angle=pose[2])
            elif station:
                require(station in self.geometry['stations'], '站点无效')
                x, y = self.geometry['stations'][station]
                angle = body.get('angle', next((v['dir'] for v in self.doc['advancedPointList']
                                                  if v['instanceName'] == station), 0) if self.cfg.get('zoning') else 0)
                require(finite(angle) and abs(angle) <= math.pi, '朝向必须为弧度')
                if self.cfg.get('zoning'):
                    point = next(p for p in self.doc['advancedPointList'] if p['instanceName']==station)
                    require(point.get('ignoreDir') or abs(math.remainder(angle-point['dir'],math.tau))<.0001,
                            '车位方向必须符合当前标定')
                    if self.site and self.workshop_role(station) == 'home':
                        require(self.cfg['zoning']['homes'][name] == station, '只能定位到本车核准车位')
                    # Only dedicated homes are pairwise clear by construction at first commissioning.
                    if self.workshop_role(station)!='home':
                        target=self.roads().stop_cells(station)
                        for n,peer in self.units.items():
                            if n==name:
                                continue
                            live=peer.observe()
                            self.verify_map(peer,live)
                            require(stationary(live) and idle_queue(live),'其他车未停稳，不能重定位')
                            other=self.roads().raster([dict(points=[(live['x'],live['y'])])])
                            require(target.isdisjoint(other),'目标待停位或邻近通道已有车辆')
                args = dict(x=x, y=y, angle=angle)
            if self.controls['zones']:
                require(not args.get('isAuto'), '限流区生效时请指定定位站或坐标')
                other_areas = {}
                for peer in self.units.values():
                    if peer.name != name:
                        now_at = peer.observe()
                        self.verify_map(peer, now_at)
                        require(stationary(now_at) and idle_queue(now_at), '其他车辆定位或停车状态未核实')
                        other_areas[peer.name] = self.roads().raster(
                            [dict(points=[(now_at['x'], now_at['y'])])]
                        )
                test = self.roads().raster([dict(points=[(args['x'], args['y'])])])
                require(not self.blocking(name, test, other_areas), '定位点已有车辆或限流区容量不足')
            if self.scope == 'workshop':
                return self.location_request(u, station, args)
            self.event(name, op, args)
            call(2002, args)
            reply = call(1021)
            current = call(1004)
            actual = [current.get(k) for k in ('x', 'y', 'angle')]
            if u.row.get('legacy_location') and reply.get('reloc_status') == 2:
                require(
                    not args.get('isAuto')
                    and measured_position(current)
                    and math.dist(actual[:2], [args['x'], args['y']]) < 0.08
                    and abs(math.remainder(args['angle'] - actual[2], math.tau)) < 0.1,
                    '旧版确认定位前须独立核实坐标、朝向与置信度',
                )
                self.verify_map(u, u.guard(), loc=False)
                call(2003)
                reply = call(1021)
                current = call(1004)
                actual = [current.get(k) for k in ('x', 'y', 'angle')]
            ok = (
                type(reply.get('reloc_status')) is int
                and reply.get('reloc_status') == 1
                and measured_position(current)
            )
            if not args.get('isAuto'):
                ok = (
                    ok
                    and math.dist(actual[:2], [args['x'], args['y']]) < 0.08
                    and abs(math.remainder(args['angle'] - actual[2], math.tau)) < 0.1
                )
            return {
                'reloc_status': reply.get('reloc_status'),
                'pose': actual,
                'readback': ok,
                'detail': '派单前另核对实时定位、站点及图版',
            }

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
        try:
            with self.lock:
                self.record_sends()
        finally:
            with ThreadPoolExecutor(16) as pool:
                list(pool.map(lambda u: u.wire.close(), self.units.values()))
