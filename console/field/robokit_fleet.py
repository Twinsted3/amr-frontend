"""Server-owned durable orders and conflict-free RoboKit movement grants."""
import json
import logging
import queue
import math
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import Counter, deque
from concurrent.futures import wait as wait_for_workers
from contextlib import contextmanager
from functools import lru_cache

from field.robokit_deployment import soc_limits, workshop_enabled
from field.operations import TASK_ID
from field.task_records import TABLES as CAS_TABLES, UUID as CAS_UUID
from field.robokit_roads import CellMask, Roads, RoadOperations
from field.robokit_recovery import Recovery, missing_suffix
from field.robokit_orders import OrderOperations, EMPTY, public_order
from field.robokit_cargo import CargoOperations, cargo_leg, needs_load, phases, selected_vehicle
from field.robokit_tcp import Rejected
from field import robokit_forks as forks
from field.robokit_evidence import (
    load_matches,
    measured_position,
    matching_position,
    scan_state,
    check_route,
    check_permits,
    stationary,
    statuses,
    require,
)
from field.robokit_site import Commissioning, DelayedPush, idle_queue, finite, now
from common.maps import shortest_edges

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'warehouse_dispatch_ws_20261104/src/warehouse_sim'))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from dispatch_core.scheduling_policy import valid_business_priority
from field.robokit_policy import Selection
from field.robokit_workshop import WorkshopAccess, validate_workshop
from field.robokit_continuation import Continuations
from field.robokit_intake import OrderIntake
from field.robokit_onboard import OnboardOrders, pending_ticket
from field.robokit_sections import ApproachGrants
from field.robokit_quotes import FinishQuotes
from field.robokit_interruption import Interruptions
from field.robokit_direct import DirectDispatch
from field.robokit_bays import BayInterlock, reserve_pair
from field.robokit_follow import Following
from field.robokit_circular import GarageRotations,ConcurrentFirstLegs
from warehouse_sim.route_graph import occupied_cells
from field.robokit_traffic import Traffic

FINAL = ('cancelled', 'succeeded', 'failed', 'rejected')


class AwaitPush(ValueError):
    """No state transition until push and the two active queries agree."""


def uid():
    return uuid.uuid4().hex


def zone(points):
    return occupied_cells(points, radius=2.4)


@lru_cache(maxsize=1024)
def stopped_body(x, y):
    """Only the immutable geometry is shared. Use the freshly verified pose on every read."""
    return CellMask(zone([(x, y)]))


BODY = CellMask(zone([(0.0, 0.0)]))


def body_clear(claim, x, y):
    """Use the same half-metre grid and body as arbitration. Cull only disjoint bounds."""
    require(claim, '空授权区域')
    if not isinstance(claim, CellMask):
        return claim.isdisjoint(zone([(x, y)]))
    left, right, bottom, top = claim.bounds
    dx0, dx1, dy0, dy1 = BODY.bounds
    cx, cy = round(x * 2), round(y * 2)
    if cx + dx1 < left or right < cx + dx0 or cy + dy1 < bottom or top < cy + dy0:
        return True
    return claim.isdisjoint(zone([(x, y)]))


def sweep(edges):
    # occupied_cells uses the identical half-metre quantisation for circular envelopes.
    # Each repeated centre has exactly the same set of offsets.
    centres = set()
    for e in edges:
        for a, b in zip(e['points'], e['points'][1:]):
            n = max(1, math.ceil(math.dist(a, b) / 0.25))
            centres.update(
                (round((a[0] + (b[0] - a[0]) * i / n) * 2), round((a[1] + (b[1] - a[1]) * i / n) * 2))
                for i in range(n)
            )
        x, y = e['points'][-1]
        centres.add((round(x * 2), round(y * 2)))
    return zone((x * 0.5, y * 0.5) for x, y in centres)


class BayDepartures(list):
    """Independent idle departures from one pass over freshly confirmed stops."""

    def __init__(self):
        super().__init__()
        self.senders = []


class FirstMoves(list):
    """Order initial empty departures within one submitted request, after the usual commit."""

    def __init__(self, start, barrier):
        super().__init__()
        self.start = start
        self.barrier = barrier
        self.waiting = deque()

    def drain(self):
        while self.waiting:
            self.start(*self.waiting.popleft())

    def submit(self, entries, stamp):
        # A burst of urgent detours must not sit behind the full round of ordinary
        # controller reads. Never change who owns a road, a car or a business priority.
        def eligible(job):
            return (
                job['kind'] == 'move' and job['priority'] == 0 and not job['leg']
                and not job.get('urgent') and not job.get('yield_order') and not job.get('retired')
                and not job.get('windows') and not job.get('gate') and not job.get('clearance')
                and type(job.get('received_ns')) is int and 0 < job['received_ns'] <= stamp
            )

        def bypass(job):
            c = job.get('conflict')
            return c and c['action'] == 'detour' and self.barrier in c['blockers']

        # RoboKitFleet.submit accepts at most 100 orders per request with one receipt clock.
        # SQLite can commit several smaller groups for that request. Do not inject a
        # backlog of ordinary starts in front of the next detour on an internal timer.
        def group(job):
            return job['received_ns'], job['selection']['rank']

        jobs = [j for j, _, _ in entries]
        allowed = all(eligible(j) and ('conflict' not in j or bypass(j)) for j in jobs)
        same = allowed and len({group(j) for j in jobs}) == 1
        continuing = same and bool(self.waiting) and group(self.waiting[0][0]) == group(jobs[0])
        expedite = continuing or (same and any(bypass(j) for j in jobs))
        if not continuing:
            self.drain()
        for entry in entries:
            if expedite and not bypass(entry[0]):
                self.waiting.append(entry)
            else:
                self.start(*entry)


class RoboKitFleet(
    OnboardOrders, GarageRotations, Following, BayInterlock, DirectDispatch, Interruptions, FinishQuotes, ApproachGrants, OrderIntake, Continuations, WorkshopAccess, Commissioning, RoadOperations, Recovery, CargoOperations, OrderOperations, Selection, Traffic
):
    # These transient hints are never read by motion authorization or recovery.
    cycle_senders = ()
    cycle_read_until = 0.0

    def __init__(self, dispatch, cfg, enable=False):
        self.load_policy(cfg, dispatch)
        super().__init__(dispatch, cfg, enable)
        self.cache = {}
        self.graph_id = None
        self.stops = {}
        self.energy_wait = {}
        self.recent_use = {}
        self.power_demands = {}
        self.deferred_forecasts = {}
        self.order_owners = {}
        self.road_map = None
        self.conflicts = {}
        self.run_id = uid()
        self.sent_results = queue.SimpleQueue()
        self.arrival = threading.Event()
        self.feedback_change = threading.Condition(self.lock)
        # A persisted pause is not proof that the current connection owns that pause.
        # Fence every outstanding grant before HTTP can expose an actionable state.
        try:
            if self.doc:
                validate_workshop(self.doc, cfg.get('zoning'))
            self.load_traffic()
            if cfg.get('idle_forecast'):
                with self.dispatch.lock:
                    history = self.db.execute(
                        "SELECT body FROM rk_jobs WHERE state='succeeded' ORDER BY seq DESC LIMIT 1600"
                    ).fetchall()
                for (raw,) in reversed(history):
                    self.observe_use(json.loads(raw))
            if self.mid and not self.pending:
                self.prime_map()
            for job in self.open_jobs():
                if job.get('vehicle'):
                    self.save(job, 'unknown', '服务重启，等待原授权、控制权、队列和车辆状态对账')
        except Exception:
            self.stop.set()
            self.pool.shutdown()
            for unit in self.units.values():
                unit.wire.close()
            raise
        self.worker = threading.Thread(target=self.run, daemon=True, name='robokit-coordinator')
        self.worker.start()

    def prime_map(self):
        """Build immutable routing data before advertising readiness, including on restart."""
        self.roads().prime()
        if self.cfg.get('zoning'):
            self.dock_graph()
            for k, (_, role) in self.cfg['zoning']['stations'].items():
                if role in ('work', 'plug', 'wait'):
                    self.reachable_sources(k)

    def apply(self, mid, *, reference=False):
        with self.lock:
            result = super().apply(mid, reference=reference)
            self.prime_map()
            return result

    def validate_graph(self, doc, geo, *, reference=False):
        zoning = getattr(self, 'cfg', {}).get('zoning')
        RoboKitFleet.validate_layout(doc, geo, zoning, reference=reference)

    @staticmethod
    def validate_layout(doc, geo, zoning, *, reference=False):
        validate_workshop(doc, zoning)
        require(not reference or not zoning, '车间权限不可降级为参考图')
        require(geo['edges'] and not doc.get('advancedLineList'), '需先布站并连接有向曲线')
        types = {p['instanceName']: p['className'] for p in doc['advancedPointList']}
        require(set(types.values()) <= {'LocationMark', 'ActionPoint', 'ChargePoint'}, '未支持的工位类型')
        require(forks.SELF not in types, 'SELF_POSITION 是原地操作保留值，不能作站名')
        directions = {}
        seen = set()
        names = set()
        for point in doc['advancedPointList']:
            require(finite(point.get('dir', 0)), '站点朝向无效')
            require('workcell' not in point or point['className'] == 'ActionPoint', '工位只能绑定到 AP')
        for edge, c in zip(geo['edges'], doc['advancedCurveList']):
            pair = edge['from'], edge['to']
            name = c.get('instanceName') or '-'.join(pair)
            require(isinstance(name, str) and name not in names, '线路标识重名或无效')
            names.add(name)
            require(
                pair not in seen
                and edge['length'] <= 500
                and c.get('className') in ('BezierPath', 'DegenerateBezier'),
                '线路重名、过长或类型不支持',
            )
            for k, node in zip(('startPos', 'endPos'), pair):
                pos = c[k].get('pos', {})
                require([pos.get('x'), pos.get('y')] == geo['stations'][node], '线路端点坐标不一致')
            props = {}
            for a in c.get('property', []):
                key = a.get('key')
                if key not in ('direction', 'movestyle'):
                    continue
                v = a.get('int32Value')
                require(
                    key not in props
                    and type(v) is int
                    and v in (0, 1)
                    and a.get('value', ('MA==', 'MQ==')[v]) == ('MA==', 'MQ==')[v],
                    '运动属性有冲突',
                )
                props[key] = v
            gear = props.get('direction', 0)
            require(
                not props.get('movestyle') and c.get('drive_reverse', bool(gear)) is bool(gear),
                '未核定运动属性，禁止自动应用',
            )
            if not reference and 'ActionPoint' in (types[pair[1]], types[pair[0]]):
                require(gear == int(types[pair[1]] == 'ActionPoint'), 'AP 需要倒入正出')
            directions[pair] = gear
            seen.add(pair)
        if reference:
            require(any(types[a] == types[b] == 'LocationMark' for a, b in directions), '参考图没有直连普通站点')
            return
        for (a, b), gear in directions.items():
            if types[b] == 'ChargePoint':
                require((b, a) in directions and directions[b, a] != gear, 'CP 需要方向相反的进出路线')

    def open_jobs(self):
        with self.dispatch.lock:
            return [
                json.loads(r[0])
                for r in self.db.execute(
                    "SELECT body FROM rk_jobs WHERE state NOT IN ('cancelled','succeeded','failed','rejected') ORDER BY seq"
                )
            ]

    def save(self, j, state, detail='', **changes):
        with self.dispatch.lock, self.db:
            self.write_job(j, state, detail, **changes)
        if state == 'succeeded' and self.cfg.get('idle_forecast'):
            self.observe_use(j)
        if changes.get('road_hold'):
            self.road_holds[j['vehicle']] = changes['road_hold']

    def write_job(self, j, state, detail='', **changes):
        proof = j.pop('_cargo_record', None)
        hold = changes.get('road_hold')
        j.update(changes, state=state, detail=detail, revision=j.get('revision', 0) + 1)
        if hold:
            self.db.execute(
                'INSERT INTO rk_road_holds(job,vehicle,active,body) VALUES(?,?,1,?)',
                (j['id'], j['vehicle'], json.dumps(hold)),
            )
        if proof and state != 'unknown':
            self.db.execute(
                'INSERT INTO rk_cargo(grant_id,leg,job,vehicle,evidence) VALUES(?,?,?,?,?)',
                (proof['grant'], proof['leg'], proof['job'], proof['vehicle'], json.dumps(proof)),
            )
        if state == 'sending':
            # One irreversible intent per grant and leg. Keep it across cycle rollover and reassignment.
            self.db.execute(
                'INSERT INTO rk_intents(grant_id, leg, job, vehicle, map_id, segments) VALUES(?,?,?,?,?,?)',
                (j['grant'], j['leg'], j['id'], j['vehicle'], j['map_id'], json.dumps(j['segments'])),
            )
        self.db.execute(
            'UPDATE rk_jobs SET state=?,priority=?,body=? WHERE id=?',
            (state, j['priority'], json.dumps(j), j['id']),
        )
        self.db.execute(
            'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
            (now(), j.get('vehicle', ''), j['id'], state, detail[:512]),
        )

    def flush_grants(self, batch):
        # All paths in this group were already excluded from arbitration in memory.
        # No sender may see a job before SQLite has durably committed every intent.
        if not batch:
            return
        joint = isinstance(batch, ConcurrentFirstLegs)
        with self.dispatch.lock, self.db:
            if joint:
                self.write_case(batch.case)
                self.write_pending_conflicts()
            for j, _, changes in batch:
                gate_case=j.pop('_gate_case',None)
                if gate_case:
                    self.write_case(gate_case)
                partner=j.pop('_bay_owner',None)
                if partner:
                    self.write_job(partner,partner['state'],partner.get('detail',''))
                cleared=j.pop('_cleared',None)
                if cleared:
                    self.write_job(cleared,'succeeded','已清场，按新路权直达下一取货点')
                head = j.pop('_link', None)
                if head:
                    self.write_job(head, head['state'], '已为后单保留连续路权', next_job=j['id'])
                self.write_job(j, 'sending', **changes)
        if joint:
            self.deferred_conflicts.clear()
        stamp = time.perf_counter_ns()
        entries = []
        priority_starts = isinstance(batch, (ConcurrentFirstLegs, BayDepartures))
        if priority_starts:
            self.cycle_senders = tuple(f for f in self.cycle_senders if not f.done())
            self.cycle_read_until = time.monotonic() + .070
        for j, u, _ in batch:
            j['leg_commit_ns'] = stamp
            if not j['leg'] and not j.get('commit_ns'):
                j.update(commit_ns=stamp, command=j['segments'][0]['task_id'])
            self.busy.add(u.name)
            claim = self.combined_hold(j)
            if isinstance(batch, FirstMoves):
                entries.append((j, u, claim))
            else:
                worker = self.start_committed(j, u, claim)
                if isinstance(batch, BayDepartures):
                    batch.senders.append(worker)
                if priority_starts and worker is not None:
                    self.cycle_senders += (worker,)
        batch.clear()
        if entries:
            batch.submit(entries, stamp)

    def start_committed(self, job, unit, claim):
        worker=self.pool.submit(self.transmit, job, unit, claim)
        if (job.get('conflict') and job.get('approach_stop') and not job.get('rotation_id') and job['leg']==0
                and self.cfg.get('zoning') and workshop_enabled(self)):
            # Give the sender time for its serial, independently verified TCP
            # preflight before the next CPU-heavy offer comparison. A timeout
            # releases only this scheduling turn, never a permit or the vehicle.
            wait_for_workers((worker,), timeout=.015)
        return worker

    def can_acquire(self, u, data):
        live = [j for j in self.open_jobs() if j.get('vehicle') == u.name]
        if not live:
            return idle_queue(data)
        ids = [s['task_id'] for j in live for s in j['segments']]
        return all(k in ids or v in (4, 5, 6) for k, v in statuses(data).items())

    def qualified(self, name, spec):
        profile = self.profiles[name]
        if getattr(self, 'cfg', {}).get('zoning') and not self.workshop_match(name, spec.get('target')):
            return '车色、目标区域或固定车位不符'
        kind = spec.get('type', 'move')
        work = spec.get('work', {})
        needed = {
            'inspection': 'human_work',
            'maintenance': 'human_work',
            'transport': 'transport',
            'charge': 'charge',
            'return': 'parking',
            'standby': 'parking',
        }.get(kind)
        if len(self.roster) > 1 and 'multi' not in profile.enabled:
            return '未核准多车运行'
        if needed and needed not in profile.enabled:
            return '未配置业务能力 ' + needed
        if kind == 'chain' and work and 'chain_options' not in profile.enabled:
            return '未核准任务链附加动作'
        if spec.get('model') and self.catalog[name]['model'] != spec['model']:
            return '车型不匹配'
        if spec.get('weight_kg', 0) > profile.capacity:
            return '载荷超限'
        if kind == 'transport':
            if spec.get('recfile') and (
                'pallet_recognition' not in profile.enabled or 'resources' not in profile.interfaces
            ):
                return '未配置托盘识别或用户资源回读'
            lift, down = self.dock_defaults(spec.get('pickup'), spec.get('target'))
            for field, default in (('lift', lift), ('down', down), ('travel', work.get('lift', lift))):
                if not profile.height(work.get(field, default)):
                    return '车型叉高受限'
        if any(
            any(h in step and not profile.height(step[h]) for h in forks.HEIGHTS)
            for step in work.get('options', [])
        ):
            return '任务链叉高超限'
        for step in work.get('options', []):
            if step.get('operation') == 'ForkHeight' and 'height' not in profile.enabled:
                return '未核准定高机构'
            if step.get('operation') == 'ForkForward' and (
                not profile.reach or step['fork_dist'] > profile.reach
            ):
                return '未核准前移机构或超过行程'
        return ''

    def submit(self, orders, mid, received, *, from_record=False, energy=None, redo=None, yield_plan=None, preview=False, prepared=None):
        require(self.motion and not self.error and not self.stop.is_set(), '未开放任务执行')
        require(not self.barrier_pending, '动态障碍物操作待复核')
        require(
            self.mid
            and mid == self.mid
            and type(mid) is int
            and not self.pending
            and not self.scan
            and not self.device_intent
            and not self.fork_request
            and not getattr(self, 'location', None),
            '请核实当前地图、定位及扫图状态',
        )
        require(isinstance(orders, list) and 1 <= len(orders) <= 100, '每批 1 至 100 单')
        kinds = {p['instanceName']: p['className'] for p in self.doc['advancedPointList']}
        with self.dispatch.lock, self.db:
            open_transports = None
            for spec in orders:
                require(
                    isinstance(spec, dict)
                    and set(spec)
                    <= {
                        'id',
                        'robot',
                        'target',
                        'priority',
                        'type',
                        'pickup',
                        'exit',
                        'chain',
                        'work',
                        'model',
                        'weight_kg',
                        'pallet',
                        'recfile',
                        'wait_s',
                        'additional',
                        'handover',
                    },
                    '订单字段无效',
                )
                key, robot, dest = spec.get('id'), spec.get('robot'), spec.get('target')
                kind = spec.get('type', 'move')
                require(
                    not self.reference or (kind in ('move', 'chain') and not spec.get('work')),
                    '参考图只可在普通站点之间空载通行',
                )
                require(
                    from_record or ('work' not in spec and 'chain' not in spec and kind != 'chain'),
                    '请从任务链原记录执行',
                )
                require(
                    isinstance(key, str)
                    and re.fullmatch(TASK_ID, key)
                    and (robot is None or robot in self.units)
                    and valid_business_priority(spec.get('priority', 0)),
                    '订单号、车号或优先级无效',
                )
                if not from_record and re.fullmatch(CAS_UUID, key):
                    for table in CAS_TABLES.values():
                        if self.db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                        ).fetchone():
                            require(
                                not self.db.execute(f'SELECT 1 FROM {table} WHERE id=?', (key,)).fetchone(),
                                '草稿编号已保留，请从原任务记录执行',
                            )
                require(
                    dest in kinds
                    and (
                        kind in ('move', 'chain')
                        or (kind in ('standby', 'return') and self.supports('parking', robot))
                        or kind in ('transport', 'charge', 'maintenance', 'inspection')
                        and self.supports(
                            'human_work' if kind in ('maintenance', 'inspection') else kind, robot
                        )
                    ),
                    '未知目标或未开放的业务',
                )
                require(
                    'model' not in spec or isinstance(spec['model'], str) and 0 < len(spec['model']) <= 64,
                    '要求车型无效',
                )
                require(
                    'weight_kg' not in spec
                    or kind == 'transport'
                    and finite(spec['weight_kg'])
                    and spec['weight_kg'] > 0,
                    '预计载荷仅用于搬运且须为正数 kg',
                )
                require(
                    'pallet' not in spec
                    or kind == 'transport'
                    and spec['pallet'] in ('800x1200', '1000x1200', '1000x1000'),
                    '请核对搬运托盘规格',
                )
                if 'recfile' in spec:
                    require(
                        kind == 'transport'
                        and isinstance(spec['recfile'], str)
                        and re.fullmatch(r'shelf/[A-Za-z0-9_-]{1,64}\.shelf', spec['recfile']),
                        '识别文件须为用户货架目录中的 .shelf 文件',
                    )
                    require(
                        any(not self.qualified(n, spec) for n in ([robot] if robot else self.roster)),
                        '指定识别文件须有已核准托盘识别及资源回读的车辆',
                    )
                require(
                    kind == 'transport' or not set(spec).intersection({'additional', 'handover', 'pickup'}),
                    '工位与交接仅供搬运任务',
                )
                require('handover' not in spec or isinstance(spec['handover'], dict), '交接参数无效')
                require(
                    'wait_s' not in spec
                    or kind == 'standby'
                    and type(spec['wait_s']) is int
                    and 0 <= spec['wait_s'] <= 86400,
                    '仅待命单可指定 0 至 86400 秒，0 为人工结束',
                )
                require(kind not in EMPTY or 'exit' not in spec, '普通移动不附加独立驶离点')
                original = spec
                auto = kind not in (*EMPTY, 'chain') and not spec.get('exit') and (self.cfg.get('zoning') or
                        self.lab and from_record)
                if auto:
                    park = self.auto_park if self.cfg.get('zoning') else self.ordinary_parking
                    spec = dict(spec, exit=park(spec, self.open_jobs()+(prepared or [])))
                self.validate_workshop_order(spec, internal=bool(energy or yield_plan))
                goals = [dest]
                if kind == 'chain':
                    goals = spec['chain'][1:]
                    require(any(not self.qualified(n, spec) for n in self.roster), '车队无满足任务链能力、叉高或前移行程的车辆')
                elif kind not in EMPTY:
                    exit_node = spec.get('exit')
                    require(kinds.get(exit_node) == 'LocationMark', '需要独立的驶离点')
                    if kind == 'transport':
                        pickup = spec.get('pickup')
                        require(
                            pickup != dest and kinds.get(pickup) == kinds[dest] == 'ActionPoint', '取卸需两个不同 AP'
                        )
                        work = spec.get('work', {})
                        via = work.get('via', [])
                        require(all(kinds.get(n) == 'LocationMark' for n in via), '必经点须为普通站点')
                        goals = [pickup, *via, dest]
                    elif kind in ('maintenance', 'inspection'):
                        require(from_record and kinds[dest] == 'LocationMark', '人工工序仅接受已登记的普通站')
                        via = spec['work']['via']
                        require(all(kinds.get(n) == 'LocationMark' for n in via), '人工工序途经点需要普通站')
                        goals = [*via, dest]
                    else:
                        require(kinds[dest] == 'ChargePoint', '充电需 CP')
                    goals.append(exit_node)
                    for a, b in zip(goals, goals[1:]):
                        self.path(a, b)
                else:
                    require(kinds[dest] == 'LocationMark', '普通移动请选择 LM 停车点')
                previous = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (key,)).fetchone()
                if previous:
                    prior = json.loads(previous[0])
                    require(
                        prior.get('original_spec', prior['spec']) == original and prior['map_id'] == mid,
                        '订单号已被其他内容使用',
                    )
                    continue
                require(
                    len(self.units) == len(self.roster)
                    and any(r['enabled'] for r in self.roster.values())
                    and (not robot or self.roster[robot]['enabled']),
                    '请先连接清单内所有车辆并纳入待派车辆',
                )
                j = dict(
                    id=key,
                    spec=spec,
                    grant_seed=uid(),
                    revision=1,
                    priority=spec.get('priority', 0),
                    map_id=mid,
                    goals=goals,
                    state='queued',
                    created=time.time(),
                    received_ns=received,
                    kind=kind,
                )
                if kind == 'transport':
                    if open_transports is None:
                        open_transports = [job for job in self.open_jobs()+(prepared or []) if job['kind'] == 'transport']
                    j.update(self.prepare_cargo(spec, kinds, goals, open_transports))
                    if spec.get('recfile') and j.get('exchange'):
                        require(not self.qualified(j['exchange']['receiver'], spec), '接续车未核准识别或资源回读')
                    self.validate_docks(j)
                    self.bind_stock(j,open_transports)
                    open_transports.append(j)
                if auto:
                    j.update(auto_park=True, original_spec=original)
                if yield_plan:
                    j['yield_order'] = yield_plan['id']
                    if spec is orders[0]:
                        self.write_case(yield_plan)
                if energy:
                    j['energy'] = energy
                if redo:
                    require(
                        not self.db.execute(
                            'SELECT 1 FROM rk_redo WHERE original=?', (redo['id'],)
                        ).fetchone(),
                        '原终态已有重做任务',
                    )
                    self.db.execute('INSERT INTO rk_redo(original,successor) VALUES(?,?)', (redo['id'], key))
                    j['redo_of'] = redo
                if preview:
                    if prepared is not None:
                        prepared.append(j)
                    continue
                self.db.execute(
                    "INSERT INTO rk_jobs(id,state,priority,body) VALUES(?,?,?,?)",
                    (key, 'queued', j['priority'], json.dumps(j)),
                )

        if not preview:
            self.arrival.set()

    def chain_options(self, step):
        # 3066 accepts the path attributes of 3051. Never call 3051 to run a dispatch.
        require(
            set(step) <= {'source_id', 'id', 'operation', 'method', 'maxSpeed', *forks.HEIGHTS, 'fork_dist'},
            '未知任务链参数',
        )
        if set(step) == {'source_id', 'id'}:
            return {}
        require(self.supports('chain_options'), '未授权任务链附加属性')
        opts = {}
        if 'method' in step:
            edge = self.roads().edges[step['source_id'], step['id']]
            curve = next(
                c
                for c in self.doc['advancedCurveList']
                if c['startPos']['instanceName'] == edge['from'] and c['endPos']['instanceName'] == edge['to']
            )
            reverse = any(
                p.get('key') == 'direction' and p.get('int32Value') == 1 for p in curve.get('property', [])
            )
            require(step['method'] == ('backward' if reverse else 'forward'), '任务链行驶方向与地图不符')
            opts['method'] = step['method']
        if 'maxSpeed' in step:
            limit = step['maxSpeed']
            require(finite(limit) and 0 < limit <= 1.5, '任务链限速须大于 0 且不超过 1.5 m/s')
            opts['max_speed'] = limit
        opts.update(forks.fork_attributes(step))
        return opts

    def execute_record(self, records, body, received_ns):
        with self.lock, self.dispatch.lock:
            kind = body.get('kind')
            record = records.get(body.get('id'), kind=kind)
            require(
                record['state'] == 'draft'
                and type(body.get('revision')) is int
                and record['revision'] == body['revision'],
                '草稿已归档或版本变化',
            )
            require(self.mid and type(body.get('map_id')) is int and body['map_id'] == self.mid, '地图版本已变化')
            require(body.keys() <= {'id', 'kind', 'map_id', 'revision', 'repeats'}, '执行参数须来自原任务记录')
            if kind == 'chain':
                require(type(body.get('repeats', 1)) is int and body.get('repeats', 1) == 1, '任务链不能指定循环')
            spec = {'id': record['id']}
            if kind == 'chain':
                require(
                    self.dispatch.state().get('chain_' + record['id']) == [record['revision'], self.mid],
                    '任务链未绑定当前地图，请核对并重新保存',
                )
                steps = record['steps']
                nodes, options = forks.chain_steps(self, steps)
                spec.update(type='chain', target=nodes[-1], chain=nodes)
                if any(options):
                    spec['work'] = {'options': options}
            else:
                require(
                    record['map_id'] == self.mid and (record['endPoint'] or workshop_enabled(self)) and record['endPos'],
                    '请确认图版、目标和驶离点',
                )
                self.validate_record(record)
                if record.get('robot'):
                    spec['robot'] = record['robot']
                a, b = record['startPos'], record['endPos']
                repeats = body.get('repeats', 1)
                require(
                    type(repeats) is int and (2 <= repeats <= 100 if record['isCycle'] else repeats == 1),
                    '循环任务执行时须明确 2 至 100 次，普通任务只能执行一次',
                )
                if record['taskType'] == 'transport':
                    require(
                        a and a['operation'] in ('none', 'pickup') and b['operation'] in ('none', 'dropoff'),
                        '请核对取货、卸货动作',
                    )
                    pickup_height, unload_height = self.dock_defaults(a['station'], b['station'])
                    lift = a['forkHeight'] if a['forkHeight'] is not None else pickup_height
                    down = b['forkHeight'] if b['forkHeight'] is not None else unload_height
                    travel = record['runHeight'] if record['runHeight'] is not None else lift
                    require(
                        self.supports('transport')
                        and all(finite(h) and 0.085 <= h <= 1.6 for h in (lift, down, travel))
                        and lift > down
                        and travel > down,
                        '叉高限 0.085–1.60 m 且须符合车型，取货及运输高度应高于卸货高度',
                    )
                    spec.update(
                        type='transport',
                        pickup=a['station'],
                        work=dict(
                            via=record['waypoint'], lift=lift, down=down, travel=travel, repeats=repeats
                        ),
                    )
                    if repeats > 1 and record['endPoint']:
                        self.path(record['endPoint'], a['station'])
                elif record['taskType'] in ('maintenance', 'inspection'):
                    require(
                        self.supports('human_work')
                        and repeats == 1
                        and b['operation'] == 'none'
                        and record['runHeight'] is None
                        and (not a or a['operation'] == 'none'),
                        '此处只支持到站、人工记录与驶离',
                    )
                    via = ([a['station']] if a else []) + record['waypoint']
                    spec.update(type=record['taskType'], work={'via': via})
                else:
                    require(
                        record['taskType'] == 'charging'
                        and not a
                        and b['operation'] == 'none'
                        and repeats == 1
                        and not record['waypoint']
                        and record['runHeight'] is None
                        and b['forkHeight'] is None,
                        '该业务未配置可核实的作业回执',
                    )
                    spec.update(type='charge')
                spec.update(
                    target=b['station'],
                    exit=record['endPoint'],
                    priority={'high': 100, 'medium': 0, 'low': -100}[record['pry']],
                )
            self.submit([spec], self.mid, received_ns, from_record=True)
            return {'id': spec['id']}

    def await_other_feedback(self, j):
        """Wait for ordinary reconciliation, without retrying a command or ignoring an unknown grant."""

        def resolved():
            return self.stop.is_set() or not any(
                row['id'] != j['id'] and row.get('vehicle') and row['state'] in ('checking', 'unknown')
                for row in self.open_jobs()
            )

        if resolved():
            return
        self.arrival.set()
        ready = self.feedback_change.wait_for(resolved, timeout=0.36)
        # wait_for releases the coordinator lock. A stale dialog must not act on a changed grant.
        current = next((row for row in self.open_jobs() if row['id'] == j['id']), None)
        require(
            self.can_run() and current == j and j['vehicle'] not in self.busy,
            '等待其他车辆反馈时本车任务已变化，请刷新后核实',
        )
        require(ready, '其他车辆原授权仍待核对，禁止继续')

    def request(self, body, received_ns):
        with self.lock:
            require(self.motion and not self.error and not self.stop.is_set(), '调度未开放')
            op = body.get('operation', 'submit')
            if op == 'confirm_clear':
                return self.confirm_clear(body)
            if op == 'redo':
                return self.redo(body, received_ns)
            if op in ('set_traffic_zone', 'set_charger'):
                return self.set_control(body)
            if op == 'policy':
                return self.change_policy(body)
            if op in ('close_path', 'open_path', 'cancel_path_request'):
                return self.change_path(body)
            if op == 'map_submit':
                orders = body.get('orders')
                require(self.cfg.get('zoning') and self.can_run() and self.mid == body.get('map_id')
                        and set(body) == {'map_id', 'operation', 'orders'}
                        and isinstance(orders, list) and len(orders) == 1 and isinstance(orders[0], dict)
                        and set(orders[0]) <= {'id', 'type', 'robot', 'pickup', 'target', 'priority'}
                        and orders[0].get('type') in ('transport', 'move', 'charge')
                        and (orders[0]['type'] != 'charge' or orders[0].get('robot')),
                        '请核对地图派单权限、图版和所选站点')
                with self.dispatch.lock:
                    require(self.dispatch.state().get('preview_map_id') == self.mid, '预览图与生效图不一致')
                    self.submit(orders, self.mid, received_ns)
                return {'received': 1}
            if op == 'submit':
                self.submit(body.get('orders'), body.get('map_id'), received_ns)
                return {'received': len(body['orders'])}
            j = next((j for j in self.open_jobs() if j['id'] == body.get('id')), None)
            require(j and j.get('vehicle') not in self.busy, '任务不存在或发送中')
            if 'revision' in body:
                require(type(body['revision']) is int and body['revision'] == j.get('revision', 0), '任务修订已变化')
            if 'grant' in body:
                require(body['grant'] == j.get('grant'), '任务授权已变化')
            if 'robot' in body:
                require(
                    body['robot'] == j.get('vehicle')
                    or (not j.get('vehicle') and body['robot'] == selected_vehicle(j)),
                    '任务车辆已变化',
                )
            if 'map_id' in body:
                require(type(body['map_id']) is int and body['map_id'] == self.mid == j['map_id'], '任务图版已变化')
            if pending_ticket(j):
                ticket = j['onboard']
                require(j['state'] == 'queued' and not ticket.get('withdrawing') and ticket.get('receipt')
                        and ticket.get('session') == self.run_id, '待核清原车受理或撤回结果，暂不能变更')
                require(op in ('priority','expedite','replace','reassign','cancel'), '待放行单仅支持排队变更或撤回')
                self.require_current(j, body)
                if op == 'cancel':
                    self.withdraw_onboard(j, '操作员撤销', cancel=True)
                    self.save(j, 'cancelled', '原车确认撤回，未发运动许可', end=now())
                    self.arrival.set()
                    return j
            if j.get('dependency') and not j['dependency'].get('released_ns'):
                raise ValueError('后单已在车端，须先核实前序及真实队列')
            if j.get('rotation_id') and j.get('vehicle'):
                require(op in ('pause','resume'),'共同腾位期间仅允许暂停和继续，保留全部回位路径')
            if j.get('next_job'):
                require(op in ('pause', 'resume', 'cancel'), '前单已有在车后单，请先安全截停或等待前单完成')
                if op == 'cancel':
                    u = self.units[j['vehicle']]
                    p = u.guard(idle=False, loaded=False)
                    self.verify_map(u, p)
                    self.verify_active(u)
                    return self.linked_cancel(j, u, p)
            if op in ('insert_charge','interpose','cancel_at_stop'):
                return self.break_request(j,body)
            if j.get('waiting_for'):
                require(op=='cancel','原单已安全截停，须先核实插入任务结果')
            if op == 'resend':
                return self.resend(j, body)
            if op == 'retry_leg':
                return self.retry_leg(j, body)
            if op == 'review_dock':
                return self.review_dock(j, body)
            if op == 'review_legacy_load':
                return self.review_previous_load(j, body)
            if op == 'approve_legacy_step':
                return self.approve_previous_step(j, body)
            if op == 'reset_paused':
                return self.reset_paused(j, body)
            if op == 'stop_after':
                return self.cut_order(j, body)
            if op in ('replace', 'reassign', 'expedite'):
                return self.propose_change(j, body)
            if op == 'finish_standby':
                self.require_current(j, body)
                require(j['kind'] == 'standby' and j['state'] == 'standby', '未处于待命状态')
                return self.finish_standby(j, self.units[j['vehicle']], manual=True)
            if op == 'cancel' and j['state'] == 'holding':
                self.confirm_gate(j)
                self.save(j, 'cancelled', '已核实等待线停稳，取消未下发的后段', end=now())
                return j
            if op == 'receipt':
                if self.scope == 'workshop':
                    self.require_current(j, body)
                note = body.get('note')
                require(
                    self.supports('human_work', j.get('vehicle'))
                    and j['kind'] in ('inspection', 'maintenance')
                    and j['state'] == 'awaiting_receipt'
                    and j['grant'] == body.get('grant')
                    and not j.get('receipt')
                    and isinstance(note, str)
                    and 1 <= len(note.strip()) <= 256,
                    '请核对当前作业、授权及人工确认记录',
                )
                u = self.units[j['vehicle']]
                p = u.guard(loaded=False)
                self.verify_map(u, p)
                if self.scope == 'workshop':
                    self.verify_active(u)
                    require(matching_position(p, u.wire.call(1004)), '人工工位定位推送与回读不一致')
                require(
                    self.at(p, j['spec']['target']) and load_matches(p.get('fork')),
                    '尚未核实空载及人工工位停靠',
                )
                self.save(
                    j,
                    'checking',
                    '已记录人工回执，等待驶离核对',
                    receipt=dict(note=note.strip(), at=now(), grant=j['grant'],
                                 source='operator-simulation' if self.simulated else 'operator-field'),
                )
                return j
            if op == 'finish_cycle':
                require(
                    j['kind'] == 'transport'
                    and j['spec'].get('work', {}).get('repeats', 1) > 1
                    and j['state'] != 'queued',
                    '没有运行中的循环作业',
                )
                self.save(j, j['state'], '当前轮驶离后结束循环', finish_cycle=True)
                return j
            if op == 'stop_charge':
                require(
                    self.supports('charge', j.get('vehicle'))
                    and j['kind'] == 'charge'
                    and j.get('power') == 'starting'
                    and body.get('robot') == j.get('vehicle'),
                    '仅可中止本车当前充电作业',
                )
                u = self.units[j['vehicle']]
                p = u.guard(permit=False)
                self.verify_map(u, p)
                require(
                    self.at(p, j['goals'][0]) and p.get('auto_charge') is True and p.get('charging') is True,
                    '未核实桩位或充电反馈',
                )
                live = u.wire.call(1007)
                require(
                    live.get('auto_charge') is True
                    and live.get('charging') is True
                    and live.get('manual_charge') is False,
                    '请先主动核实供电和桩位反馈',
                )
                self.save(
                    j,
                    'checking',
                    '已请求停止补能，待断电、退出核对',
                    power='stopping',
                    interrupted=True,
                    power_stop_ns=time.perf_counter_ns(),
                    interrupted_soc=live.get('battery_level'),
                )
                u.wire.call(6005, {'status': False})
                return j
            if j['state'] == 'queued':
                if op == 'cancel':
                    require(not j.get('exchange', {}).get('released_ns'), '交接货物未接续，禁止取消')
                    self.save(j, 'cancelled')
                else:
                    require(op == 'priority' and valid_business_priority(body.get('priority')), '排队中只可调级或撤销')
                    require(
                        self.supports('priority_change', selected_vehicle(j))
                        and not j.get('energy')
                        and not j.get('yield_order'),
                        '未获准调整系统任务优先级',
                    )
                    if not self.amend_waiting(j, dict(priority=body['priority'], urgent=None)):
                        self.save(j, 'queued', priority=body['priority'], urgent=None)
                return j
            require(
                op in ('pause', 'resume', 'cancel')
                and j['state'] in ('executing', 'paused')
                and not j.get('cancel')
                and (op == 'cancel' or (op == 'resume') == (j['state'] == 'paused')),
                '任务状态不允许操作',
            )
            require(op != 'cancel' or not j.get('cut'), '已截停的任务请先驶至指定中间站')
            require(op != 'cancel' or j['segments'][-1].get('operation') != 'ForkHeight', '定高段需核实货叉后再退出')
            require(op != 'cancel' or j['kind'] in (*EMPTY, 'chain'), '作业中需要先核实货态、桩位与退出方案')
            require(op != 'cancel' or j['segments'][-1].get('operation') != 'ForkForward', '前移作业须先原地收回')
            if op == 'resume':
                self.await_other_feedback(j)
            u = self.units[j['vehicle']]
            reach = forks.pause_limit(j) if op == 'resume' else 0.0
            # Pausing or cancelling must remain available even if a new motion would be unsafe.
            resume = dict(loaded=needs_load(j), reserve_soc=j.get('reserve_soc')) if op == 'resume' else {}
            p = u.guard(idle=False, permit=op == 'resume', reach=reach, paused=True, **resume)
            self.verify_map(u, p)
            states = self.read_segments(u, j, p)
            require(any(s in (2, 3) for s in states), '当前无执行段')
            if op == 'resume':
                height = self.resume_evidence(j, u, p, states)
                before = forks.verify_pause(self, j, u, p)
                require(u.wire.wait_sample(u.wire.count, time.monotonic() + 0.6), '等待暂停后的新鲜车辆反馈')
                recent = u.guard(idle=False, reach=reach, paused=True, **resume)
                self.verify_map(u, recent)
                again = self.read_segments(u, j, recent)
                require(
                    recent['create_on'] != p['create_on']
                    and states == again
                    and abs(self.resume_evidence(j, u, recent, again) - height) < 0.005
                    and abs(forks.verify_pause(self, j, u, recent) - before) < 0.002,
                    '暂停状态、载荷或货叉高度发生变化',
                )
            self.save(j, 'checking', op, cancel=op == 'cancel')
            u.wire.call({'pause': 3001, 'resume': 3002, 'cancel': 3067}[op])
            return j

    def reachable_sources(self, dest):
        # Build once per map. A reverse reachability test is only a filter, never a grant.
        if self.graph_id != self.mid:
            self.predecessors = {s: [] for s in self.geometry['stations']}
            for edge in self.routing_graph()['edges']:
                self.predecessors[edge['to']].append(edge['from'])
            self.sources = {}
            self.graph_id = self.mid
            self.cache.clear()
        if dest not in self.sources:
            todo = [dest]
            seen = {dest}
            while todo:
                for start in self.predecessors[todo.pop()]:
                    if start not in seen:
                        seen.add(start)
                        todo.append(start)
            if len(self.sources) >= 256:
                self.sources.clear()
            self.sources[dest] = seen
        return self.sources[dest]

    def route_edges(self,a,b):
        roads=self.roads()
        if (a,b) not in roads.routes:
            edges = shortest_edges(self.routing_graph(), a, b, outgoing=roads.forward, transit=roads.transit)
            require(edges and len(edges) <= 64, '空路径或超长路径')
            require(all(e['to'] in roads.transit for e in edges[:-1]), '路径穿过其他作业点')
            if len(roads.routes)>=2048:
                roads.routes.clear()
            roads.routes[a,b]=edges
        return roads.routes[a,b]

    def path(self, a, b):
        key = (self.mid, a, b)
        if key not in self.cache:
            roads = self.roads()
            edges = self.route_edges(a,b)
            if len(self.cache) >= 1024:
                self.cache.clear()
            area = CellMask.combine(roads.cells(e['from'], e['to']) for e in edges)
            self.cache[key] = (edges, area, sum(e['length'] for e in edges))
        return self.cache[key]

    def route(self, start, goals):
        legs, cells, cost = [], [], 0
        for end in goals:
            edges, area, distance = self.path(start, end)
            legs.append([(e['from'], e['to']) for e in edges])
            cells.append(area)
            cost += distance
            start = end
        return legs, CellMask.combine(cells), cost

    def dispatch_leg(self, j, u, batch=None):
        j.pop('rearmost',None)
        if j.get('gate_receipt'):
            j.setdefault('gate_receipts',[]).append(j.pop('gate_receipt'))
        self.check_workshop_grant(j, u.name)
        k = j['leg']
        segments = [dict(source_id=a, id=b, task_id=uid()) for a, b in j['legs'][k]]
        self.bind_business_motion(j, segments)
        if j['kind'] == 'chain' and j['spec'].get('work'):
            require(self.supports('chain_options', u.name) and len(segments) == 1, '附加属性只允许已授权直连段')
            segments[0].update(j['spec']['work']['options'][k])
        if j['kind'] == 'transport':
            j.pop('dock_stopped', None)
            cargo_leg(j, segments)
        remaining = sum(
            self.roads().edges[a, b]['length']
            for leg in j['legs'][k:]
            for a, b in leg
            if (a, b) != (forks.SELF, forks.SELF)
        )
        if j.get('rotation_id') and not k and j['kind'] == 'move':
            remaining+=sum(self.roads().edges[a,b]['length'] for a,b in j['rotation_tail'])
        elif 'windows' in j:
            remaining += sum(self.roads().edges[a, b]['length'] for part in j['windows'][k + 1:] for a, b in part)
        elif j.get('gate') and j['gate']==j['goals'][k] and j['gate']!=j['spec']['target']:
            remaining += self.path(j['gate'], j['spec']['target'])[2]
        j['reserve_soc'] = soc_limits(self).reserve(j['kind']) + self.projected(
            u.name, j, j['legs'][k:], remaining, k
        )[2]
        initial = batch is not None
        if not initial:
            batch = []
        batch.append((j, u, dict(segments=segments, progress=[], intent_ns=time.perf_counter_ns())))
        # All return paths have already been mutually excluded. Commit up
        # to one sender pool together so the second half does not have to
        # contend with the first half's TCP preflights during the next commit.
        limit = 16 if isinstance(batch, BayDepartures) else 6
        if not isinstance(batch,ConcurrentFirstLegs) and (not initial or j.get('conflict') or len(batch) >= limit):
            self.flush_grants(batch)

    def verify_fleet_control(self, vehicle, claim):
        require(self.units.keys() == self.roster.keys(), '车辆连接不完整，原占用保留')
        if len(self.units) > 1:
            for other in self.units.values():
                observed = other.observe()
                self.verify_map(other, observed)
                require(other.owned(observed.get('current_lock')), other.name + ' 控制权未确认，保留原授权')
                if other.name != vehicle:
                    require(
                        body_clear(claim, observed['x'], observed['y']),
                        other.name + ' 实际位置与原授权占用重叠，等待清场',
                    )

    def preflight(self, j, u, claim):
        # Do not reuse a prior check after waiting for a different controller's fresh frame.
        require(
            not self.stop.is_set()
            and not self.error
            and self.mid == j['map_id']
            and self.units.get(u.name) is u
            and j['vehicle'] == u.name,
            '发送前车辆或图版已变化',
        )
        require(not self.qualified(u.name, j['spec']) and self.dock_capable(u.name, j), '发送前车辆能力不符')
        self.check_workshop_grant(j, u.name)
        self.check_business_release(j, u)
        if j.get('dependency') and not j['dependency'].get('released_ns'):
            return self.append_preflight(j, u, claim)
        leaving = j['kind'] == 'charge' and j['leg'] == 1
        reach = forks.distance_before(j)
        loaded = needs_load(j)
        p = u.guard(loaded=loaded, reserve_soc=j.get('reserve_soc'), leaving=leaving, reach=reach)
        self.verify_map(u, p)
        actual = u.wire.call(1028)
        forks.verify_stopped(u.caps, p.get('fork'), actual, loaded=loaded)
        forks.verify_reach(u.caps, actual, reach)
        start = j['segments'][0]['source_id']
        if reach:
            require(
                start == j['segments'][0]['id'] == forks.SELF
                and len(j['segments']) == 1
                and j['segments'][0].get('operation') == 'ForkForward'
                and j['segments'][0].get('fork_dist') == 0,
                '只能按原地收回授权执行',
            )
            start = j['goals'][j['leg']]
        require(self.at(p, start), '发送前起点已变化')
        current = u.wire.call(1004)
        require(
            self.at(current, start) and matching_position(p, current),
            '主动查询起点或定位不符',
        )
        self.verify_active(u)
        self.verify_roads(u)
        self.verify_obstacles(j, u)
        self.check_dock_pose(j, p, current, before=True)
        self.cargo_before(j, u)
        require(not self.stop.is_set() and not self.error, '服务已冻结')
        if not j.get('output_ns'):
            j['checked_ns'] = time.perf_counter_ns()
        self.verify_fleet_control(u.name, claim)
        latest = u.observe()
        self.verify_map(u, latest)
        require(
            u.owned(latest.get('current_lock'))
            and self.at(latest, start)
            and stationary(latest)
            and idle_queue(latest)
            and scan_state(latest) == 0
            and matching_position(latest, current)
            and (not leaving or latest.get('auto_charge') is True)
            and not self.stop.is_set()
            and not self.error,
            '发送前状态已变化',
        )
        check_permits(dict(latest, auto_charge=False) if leaving else latest)
        forks.verify_reach(u.caps, latest.get('fork'), reach)
        forks.verify_stopped(u.caps, latest.get('fork'), actual, loaded=loaded)
        require(latest['battery_level'] >= j['reserve_soc'], '发送前电量低于所需余量')

    def wait_ordered(self, problem, deadline):
        # Wait outside every unit lock. Other controls (including an emergency
        # stop) remain available. Nothing is sent by a previous time stamp.
        while time.monotonic() < deadline and not self.stop.is_set() and not self.error:
            unit = problem.unit
            if not unit.wire.wait_sample(problem.count, deadline):
                break
            try:
                unit.observe()
                return
            except DelayedPush as updated:
                problem = updated
        raise problem

    def transmit(self, j, u, claim):
        sent = False
        reply_ns = None
        if not j.get('output_ns'):
            j['sender_ns'] = time.perf_counter_ns()
        deadline = None
        try:
            while True:
                try:
                    with u.serial:
                        self.preflight(j, u, claim)
                        u.wire.last_motion_ns = None
                        sent = True
                        u.wire.call(3066, {'move_task_list': j['segments']})
                        reply_ns = time.perf_counter_ns()
                    break
                except DelayedPush as interrupted:
                    # A handover may already have requested a 6901 bin scan. Never reissue
                    # a scan, a 3066 or an acknowledged operation in this read-only loop.
                    if sent or j.get('exchange'):
                        raise
                    began = time.monotonic()
                    if deadline is None:
                        deadline = began + 0.95
                    self.wait_ordered(interrupted, deadline)
                    j.setdefault('preflight_waits', []).append(
                        dict(
                            leg=j['leg'],
                            task_id=j['segments'][0]['task_id'],
                            vehicle=interrupted.unit.name,
                            reason=str(interrupted),
                            elapsed_ms=round((time.monotonic() - began) * 1000, 3),
                        )
                    )
            state, reason = 'checking', '已应答，等待逐段回读'
        except Exception as e:
            state, reason = (
                'unknown' if sent or j['leg'] or j.get('onboard') or j.get('exchange', {}).get('released_ns')
                else 'rejected'
            ), str(e)
            if not sent:
                j['blocked_send'] = dict(
                    task_id=j['segments'][0]['task_id'],
                    grant=j['grant'],
                    leg=j['leg'],
                    detail=reason,
                    at=now(),
                )
            if sent and isinstance(e, Rejected):
                j['rejected_api'] = e.code
                reason = '控制器明确返回错误，禁止自动重发。' + reason
        # Do not occupy a sender thread waiting for a large batch to finish arbitration.
        # The durable 'sending' grant and busy flag remain in force until the owner records this result.
        times = {'output_ns': u.wire.last_motion_ns} if sent and not j.get('output_ns') else {}
        if sent and u.wire.last_motion_ns:
            j.setdefault('wire_sends', []).append(
                {
                    'grant': j['grant'],
                    'leg': j['leg'],
                    'vehicle': u.name,
                    'task_id': j['segments'][0]['task_id'],
                    'sequence': u.wire.motion_sequence,
                    'commit_ns': j.get('leg_commit_ns'),
                    'output_ns': u.wire.last_motion_ns,
                    'begin_send_ns': getattr(u.wire, 'motion_begin_ns', None),
                    'reply_ns': reply_ns,
                }
            )
        self.sent_results.put((j, state, reason, times))

    @staticmethod
    def unsent_reason(job):
        return '发送前校验未通过，原段尚未发出。' + job['blocked_send']['detail']

    def record_sends(self):
        while True:
            try:
                job, state, reason, times = self.sent_results.get_nowait()
            except queue.Empty:
                break
            vehicle=job['vehicle']
            if job.get('dependency') and not job['dependency'].get('released_ns') and job.get('blocked_send'):
                self.unstarted_append(job, reason)
            else:
                # Publish the final reason on the first revision. Reconciliation
                # must not invalidate a user's retry solely to prefix this text.
                if state == 'unknown' and job.get('blocked_send'):
                    reason = self.unsent_reason(job)
                self.save(job, state, reason, **times)
            self.busy.discard(vehicle)

    def at(self, p, node):
        return (
            measured_position(p)
            and p.get('current_station') == node
            and math.dist([p['x'], p['y']], self.geometry['stations'][node]) <= 0.08
        )

    def read_segments(self, u, j, p):
        if j.get('next_job'):
            return self.joint_feedback(j, self.linked_pair(j), u, p)[0]
        segments = j['segments']
        ids = [s['task_id'] for s in segments]
        report = u.wire.call(1110)
        raw = statuses(u.wire.call(1110, {'task_ids': ids}))
        idx = missing_suffix(segments, raw)
        if idx is not None:
            j['missing'] = {'index': idx, 'task_id': ids[idx]}
            require(not j.get('rejected_api'), f"控制器先前返回 {j.get('rejected_api')}，404 不能覆盖明确拒绝")
            raise ValueError('1110 确认 404，保留授权，待核实能否从段 ' + ids[idx] + ' 重发')
        j.pop('missing', None)
        require(all(code in (1, 2, 3, 4, 5, 6) for code in raw.values()), '任务状态未知或超时，保留占用')
        states = [raw[k] for k in ids]
        for old, new in zip(j['progress'], states):
            require((old not in (4, 5, 6) or old == new) and not (old in (2, 3) and new == 1), '任务进度倒退')
        if not all(check_route(data, segments, states) for data in (p, report)):
            raise AwaitPush('等待推送和逐段队列同步')
        visible = states
        last = -1
        if j.get('cut'):
            last = j['cut']['index']
            require(all(code == 6 for code in states[last + 1 :]), '截停后段尚未确认全部取消')
            visible = states[: last + 1]
        tail = visible[visible.count(4) :]
        require(
            visible == [4] * visible.count(4) + tail
            and (
                not tail
                or tail[0] in (1, 2, 3)
                and all(v == 1 for v in tail[1:])
                or all(v in (5, 6) for v in tail)
            ),
            '段状态顺序异常',
        )
        if not tail or tail[0] in (5, 6):
            if not all(statuses(d).get(ids[last]) == states[last] for d in (p, report)):
                raise AwaitPush('等待终态交叉核对')
        sent = j.get('wire_sends')
        if sent and sent[-1]['task_id'] == ids[0] and 'feedback_ns' not in sent[-1]:
            sent[-1].update(feedback_ns=time.perf_counter_ns(), feedback_states=states)
        return states

    def confirm_charge_entry(self, j, u):
        # Only after a terminal approach, two stop samples and actual power rise.
        # Recheck the vehicle at the plug before retiring any upstream occupancy.
        p = u.guard(permit=False)
        self.verify_map(u, p)
        self.verify_active(u)
        position = u.wire.call(1004)
        plug = j['goals'][0]
        require(
            self.at(p, plug)
            and self.at(position, plug)
            and matching_position(p, position)
            and p.get('auto_charge') is True
            and p.get('manual_charge') is False
            and p.get('charging') is True
            and all(p.get(k) is False for k in ('emergency', 'soft_emc', 'driver_emc')),
            '充电停靠位置或供电反馈未核实',
        )
        for reading in (p.get('fork'), u.wire.call(1028)):
            require(load_matches(reading), '充电停靠后未核实空载')
            forks.verify_reach(u.caps, reading)
        return dict(
            vehicle=u.name,
            grant=j['grant'],
            map_id=j['map_id'],
            plug=plug,
            run=self.run_id,
            segments=[s['task_id'] for s in j['segments']],
            last_edge=list(j['legs'][0][-1]),
            exit_route=[list(edge) for edge in j['legs'][1]],
            verified_ns=time.perf_counter_ns(),
            observed=p['create_on'],
        )

    def reconcile(self, j, u):
        p = u.observe()
        self.verify_map(u, p)
        require(u.owned(p.get('current_lock')), '控制权未确认')
        require(j['map_id'] == self.mid and j.get('grant') and j['vehicle'] == u.name, '任务授权身份或地图异常')
        if j.get('next_job'):
            return self.reconcile_link(j, u, p)
        area = self.combined_hold(j)
        require((round(p['x'] / 0.5), round(p['y'] / 0.5)) in area, '偏离授权区域')
        k = j['leg']
        if j['kind'] == 'transport' and not j.get('dock_steps'):
            graph = self.dock_graph()
            require(not graph or not set(j['goals']).intersection(graph.workcells), '旧版工位授权需人工核查，未核准继续')
        if j.get('blocked_send'):
            raise ValueError(self.unsent_reason(j))
        if j['kind'] == 'standby' and j.get('parked_at'):
            require(
                self.at(p, j['goals'][0]) and stationary(p) and idle_queue(p) and load_matches(p.get('fork')),
                '待命车辆位置、停车、空载或队列变化',
            )
            check_permits(p)
            delay = j['spec'].get('wait_s', 0)
            if j['state'] != 'standby':
                self.parked_proof(j, u)
                self.save(j, 'standby', '已核实待命状态')
            elif delay and time.time() - j['parked_at'] >= delay:
                self.finish_standby(j, u)
            return
        if j.get('bay_stop') and not j['bay_pair'].get('released_ns'):
            self.verify_bay_stop(j,u,p)
            if j['state']!='awaiting_road':
                self.save(j,'awaiting_road','原卸货已核实，保留工位等待出口')
            return
        if j['state'] == 'awaiting_road':
            self.recheck_approach(j,u,p)
            return
        if j['state'] == 'holding':
            self.holding_pose(j, u, p)
            # On recovery, reconstruct the proof through the ordinary two-stop,
            # active-pose and segment checks below before retiring old cells.
            if not self.ordinary_stop(j) or j.get('gate_receipt',{}).get('run')==self.run_id:
                return
        if j['state'] == 'awaiting_receipt':
            require(self.at(p, j['spec']['target']) and stationary(p) and idle_queue(p), '人工工位状态已变化')
            return
        if j.get('power'):
            require(
                p.get('manual_charge') is False
                and p.get('emergency') is False
                and p.get('soft_emc') is False
                and p.get('driver_emc') is False,
                '充电状态存在异常',
            )
            require(stationary(p) and self.at(p, j['goals'][0]) and p.get('auto_charge') is True, '未确认充电位占用')
            if j.get('charge_entry'):
                require(idle_queue(p) and load_matches(p.get('fork')), '充电期间队列或载荷变化')
                forks.verify_reach(u.caps, p.get('fork'))
            if j['state'] != 'charging' or j['power'] == 'stopping' or p.get('battery_level', 0) >= soc_limits(self).target:
                # Neither a retained relay flag nor battery rise proves the original docking task.
                # After reconnect and before a phase change, recheck its terminal history.
                require(all(v == 4 for v in self.read_segments(u, j, p)) and idle_queue(p), '充电停靠授权无完整终态')
                live = u.wire.call(1007)
                require(
                    live.get('charging') is p.get('charging')
                    and live.get('auto_charge') is True
                    and live.get('manual_charge') is False,
                    '桩位反馈未同步',
                )
            if j['power'] == 'starting':
                require(
                    p.get('charging') is True
                    and finite(p.get('battery_level'))
                    and j['initial_soc'] < p['battery_level'] <= 1,
                    '等待实际补能',
                )
                if j['state'] != 'charging' or p['battery_level'] >= soc_limits(self).target:
                    require(
                        finite(live.get('battery_level')) and j['initial_soc'] < live['battery_level'] <= 1,
                        '主动查询未证实实际电量增加',
                    )
                    j.setdefault('power_rise_ns', time.perf_counter_ns())
                    j.setdefault('rise_soc', live['battery_level'])
                if p['battery_level'] < soc_limits(self).target:
                    if j['state'] != 'charging':
                        if j.get('charge_entry'):
                            # A reconnect or uncertain observation must be cleared again
                            # before this occupied plug can coexist with new traffic.
                            self.confirm_charge_entry(j, u)
                        elif len(j['segments']) > 1 and j.get('contact_run') == self.run_id:
                            j['charge_entry'] = self.confirm_charge_entry(j, u)
                        self.save(j, 'charging')
                    return
                u.guard(permit=False)
                require(live.get('battery_level', 0) >= soc_limits(self).target, '主动查询未达到断电目标')
                self.save(
                    j,
                    'checking',
                    power='stopping',
                    charged_soc=p['battery_level'],
                    power_stop_ns=time.perf_counter_ns(),
                )
                u.wire.call(6005, {'status': False})
                return
            require(p.get('charging') is False and u.wire.call(1007).get('charging') is False, '等待停供确认')
            # Never delay cutting power. Keep the contact and the original arrival leg
            # until the whole fleet can be verified, before committing a departure.
            self.verify_fleet_control(u.name, area)
            j.setdefault('completed_legs', []).append(j['segments'])
            j.update(leg=1, power=None, power_off_ns=time.perf_counter_ns())
            self.dispatch_leg(j, u)
            return
        # Push is the hot path. Query before changes, terminal release and after any disconnect.
        current = statuses(p)
        retry_return = bool(j.get('vacancy_probe')) and self.vacancy_probe_due(j, p)
        if (
            j['state'] == 'executing'
            and not retry_return
            and not self.dock_timeout(j)
            and not j.get('cancel')
            and [current.get(s['task_id']) for s in j['segments']] == j['progress']
            and check_route(p, j['segments'], j['progress'])
        ):
            return
        states = self.read_segments(u, j, p)
        if any(v in (1, 2, 3) for v in states):
            self.stops.pop(j['id'], None)
            require(not self.dock_timeout(j) or 3 in states, '工位动作超时，保留路权等待停车与反馈')
            state = (
                'cancelling'
                if j.get('cancel')
                else (
                    'paused' if 3 in states and stationary(p) else 'checking' if 3 in states else 'executing'
                )
            )
            if state != j['state'] or states != j['progress'] or retry_return:
                if state == 'executing':
                    if j.get('yield_order'):
                        self.update_return_tail(j, u, p, states, retry_return)
                    else:
                        self.retire_driven(j, u, p, states)
                else:
                    j.pop('vacancy_probe', None)
                self.save(j, state, progress=states)
            return
        require(stationary(p) and stationary(u.wire.call(1005)), '等待停车反馈')
        self.verify_active(u)
        position = u.wire.call(1004)
        require(matching_position(p, position), '停稳位置冲突或置信度无效')
        if self.stops.setdefault(j['id'], p['create_on']) == p['create_on']:
            return
        self.stops.pop(j['id'], None)
        if j['kind'] != 'transport':
            forks.verify_stopped(u.caps, p.get('fork'), u.wire.call(1028))
        if j['segments'][-1].get('operation') != 'ForkForward' or not all(v == 4 for v in states):
            forks.verify_reach(u.caps, p.get('fork'))
            if u.caps.reach:
                forks.verify_reach(u.caps, u.wire.call(1028))
        if not all(v == 4 for v in states):
            if j.get('cut'):
                limit = j['cut']['index'] + 1
                require(
                    states[:limit] == [4] * limit and self.at(p, j['cut']['target']) and idle_queue(p),
                    '截停位置或前段状态不符，保留原占用',
                )
                if j.get('interruption'):
                    self.park_interruption(j,u,p,j['interruption'],states)
                    return
                if j.get('change'):
                    u.guard()
                    self.verify_map(u, u.observe())
                    self.apply_change(j, j['change'], states, j['cut']['target'])
                    return
                self.save(j, 'cancelled', '已确认截停并取消后续段', progress=states, end=now())
                return
            if (
                self.supports('transfer', u.name)
                and 5 in states
                and not j.get('gate')
                and not j.get('clearance')
                and (j['kind'] in EMPTY or self.failed_empty_approach(j, states))
                and not j['spec'].get('robot')
                and not j.get('cancel')
                and len(self.units) > 1
                and len(j.get('retired', [])) < len(self.units) - 1
            ):
                parked = p.get('current_station')
                require(
                    parked in self.geometry['stations']
                    and self.at(p, parked)
                    and parked != j['goals'][0]
                    and idle_queue(p)
                    and load_matches(p.get('fork')),
                    '故障转派需要确认空载、原车停靠与队列退役',
                )
                u.guard(permit=False)
                require(load_matches(u.wire.call(1028)), '转派前载态发生变化')
                proof = self.retire_approach(j,u,p,states,parked) if j['kind']=='transport' else None
                history = j.setdefault('retired', [])
                history.append(
                    dict(
                        vehicle=u.name,
                        grant=j['grant'],
                        segments=j['segments'],
                        statuses=states,
                        parked=parked,
                        at=now(),
                        **({'before_pickup':proof} if proof else {}),
                    )
                )
                for key in ('grant', 'vehicle', 'segments', 'progress', 'start', 'legs', 'leg'):
                    j.pop(key)
                self.save(j, 'queued', '原车已核实停靠，另选空车')
                return
            require(j['kind'] in (*EMPTY, 'chain'), '作业中断，需核实货物和设备状态')
            terminal = 'failed' if 5 in states else 'cancelled'
            point = p.get('current_station')
            if point in self.roads().transit and self.at(p, point):
                self.save(j, terminal, progress=states, end=now())
            else:
                self.save(
                    j,
                    terminal,
                    '路中停车，保留原授权区域，等待确认物理清场',
                    progress=states,
                    end=now(),
                    road_hold=dict(
                        active=True,
                        vehicle=u.name,
                        job=j['id'],
                        grant=j['grant'],
                        map_id=self.mid,
                        position=[p['x'], p['y']],
                        at=now(),
                        anchors=sorted({s[k] for s in j['segments'] for k in ('source_id', 'id')}),
                    ),
                )
            return
        end = j['goals'][k]
        require(self.at(p, end), '终点不符')
        point = next(a for a in self.doc['advancedPointList'] if a['instanceName'] == end)
        if not point.get('ignoreDir') and 'dir' in point:
            require(abs(math.remainder(point['dir'] - p['angle'], math.tau)) < 0.1, '终点朝向不符')
        # A reconnect may restore individual locks minutes apart. An unchanged grant
        # does not justify retiring this leg or generating a new intent during that gap.
        # Do this before recording fork/cargo side effects. The sender checks again.
        if k + 1 < len(j['legs']):
            self.verify_fleet_control(u.name, area)
        forks.feedback(j, u, p)
        if j['kind'] == 'transport':
            check_permits(p)
            self.check_dock_pose(j, p, position)
            require(not j.get('legacy_hold'), '已复核货物，须另行确认续办旧单')
            if self.previous_pickup(j):
                j.update(legacy_stopped=True, progress=states)
                raise ValueError('旧单在车段已完成，需核实原取卸段及当前货物归属')
            if j.get('approach_stop') and k==0:
                self.stop_approach(j,u,p,states)
                return
            self.cargo_after(j, u, p)
            if self.dock_timeout(j):
                j['dock_stopped'] = True
                raise ValueError('工位动作超时且已停稳，待人工复核工位与货物')
            if j.get('bay_pair') and k==len(j['legs'])-3:
                self.stop_unloaded(j,u,p,states)
                return
            if self.direct_job(j,u,p,states):
                return
        if j['kind'] in ('maintenance', 'inspection') and k == len(j['legs']) - 2 and not j.get('receipt'):
            self.save(j, 'awaiting_receipt', '已停靠。请核实工序完成及人员清场，确认后才驶离', progress=states)
            return
        if j['kind'] == 'charge' and k == 0:
            require(p.get('auto_charge') is True and p.get('charging') is False, '等待核实充电桩接触')
            u.guard(permit=False)
            check_permits(dict(p, auto_charge=False))
            live = u.wire.call(1007)
            require(
                live.get('charging') is False
                and live.get('auto_charge') is True
                and live.get('manual_charge') is False
                and finite(live.get('battery_level'))
                and 0 < live['battery_level'] < 1,
                '未核实接桩、供电初态或电量',
            )
            self.save(
                j,
                'checking',
                power='starting',
                initial_soc=live['battery_level'],
                progress=states,
                contact_run=self.run_id,
                contact_ns=time.perf_counter_ns(),
            )
            u.wire.call(6005, {'status': True})
            return
        check_permits(p)
        if j.get('clearance') and k == 0:
            require(
                self.supports('holding', u.name)
                and j['kind'] in EMPTY
                and j['clearance'] == end
                and idle_queue(p)
                and load_matches(p.get('fork'))
                and load_matches(u.wire.call(1028)),
                '段间清场未确认',
            )
            j['cleared_ns'] = time.perf_counter_ns()
        if j.get('gate') and (k == 0 or k + 1 < len(j.get('windows', [])) or j.get('advances') and end==j['gate']):
            self.holding_pose(j, u, p)
            if j.get('rotation_id'):
                self.check_intent(j, k, j['segments'])
                self.verify_fleet_control(u.name,area)
                require(load_matches(u.wire.call(1028)),'环内出位后载荷有变')
                j['gate_stop']=dict(station=end,vehicle=u.name,map_id=self.mid,grant=j['grant'],
                                    observed=p['create_on'],ids=[s['task_id'] for s in j['segments']],
                                    ns=time.perf_counter_ns())
            if self.ordinary_stop(j):
                self.check_intent(j, k, j['segments'])
                self.verify_fleet_control(u.name, self.roads().stop_cells(end))
                require(self.at(position,end) and all(x==4 for x in states)
                        and not any(m.get('operation') for m in j['segments']),
                        '等候线清场缺少原段空驶、定位或完成证据')
                j['gate_receipt']=dict(vehicle=u.name, station=end, grant=j['grant'], map_id=self.mid, leg=k,
                    ids=[m['task_id'] for m in j['segments']], ns=time.perf_counter_ns(), run=self.run_id,
                    observed=p['create_on'], position=[position['x'],position['y']], pushed=[p['x'],p['y']])
            if 'windows' in j:
                # Do not shrink a moving robot's envelope. At this point all current IDs are
                # terminal and two fresh stops, location, load, reach and active map agree.
                require(j['gate'] in self.cfg.get('clearance_stations', []), '未核准的绕行等位点')
                self.check_intent(j, k, j['segments'])
                self.verify_fleet_control(u.name, area)
                receipt = dict(
                    map_id=self.mid, grant=j['grant'], vehicle=u.name, station=end, leg=k,
                    segments=[s['task_id'] for s in j['segments']], stopped_ns=time.perf_counter_ns(),
                    observed=p['create_on'], run=self.run_id,
                )
                j['cleared_windows'] = j.get('cleared_windows', [])[:k] + [receipt]
            self.save(
                j,
                'holding',
                '已核实等待线停车，等待共享区域清场',
                progress=states,
                stopped_ns=j.get('stopped_ns', time.perf_counter_ns()),
            )
            return
        if k + 1 == len(j['legs']):
            if j['kind'] == 'standby':
                self.start_standby(j, u)
                return
            if self.advance_exchange(j, u):
                return
            work = j['spec'].get('work', {})
            if work.get('repeats', 1) > 1:
                j['rounds_done'] = j.get('rounds_done', 0) + 1
                self.event(u.name, 'cycle-exit', str(j['rounds_done']), j['id'])
                if j['rounds_done'] < work['repeats'] and not j.get('finish_cycle'):
                    if j.get('dock_order'):
                        j.update(j.pop('dock_order'))
                        j.pop('dock_steps', None)
                        j.pop('approach_stop', None)
                        j.pop('approach_receipt', None)
                    for key in (
                        'grant',
                        'vehicle',
                        'segments',
                        'progress',
                        'start',
                        'legs',
                        'leg',
                        'completed_legs',
                    ):
                        j.pop(key, None)
                    self.save(j, 'queued', '已驶离，下一轮重新选车和申请路权')
                    return
            if j['kind'] == 'charge':
                # An interrupted visit clears the bay too, but is not a successful job.
                j['charge_exit_ns'] = time.perf_counter_ns()
            if j.get('interrupted'):
                self.save(j, 'cancelled', '已中止充电并确认驶离', progress=states, end=now())
            else:
                self.save(
                    j,
                    'succeeded',
                    progress=states,
                    end=now(),
                    complete_ns=time.perf_counter_ns(),
                    end_soc=p.get('battery_level'),
                )
        else:
            j.setdefault('completed_legs', []).append(j['segments'])
            j['leg'] += 1
            self.dispatch_leg(j, u)

    def roads(self):
        if self.road_map != self.mid:
            self.road_index = Roads(self.routing_graph(), self.doc, sweep)
            self.road_map = self.mid
        return self.road_index

    def occupancy(self, jobs, *, inspecting_stops=False):
        require(inspecting_stops or not self.road_holds, '路中停车待清场 ' + ','.join(self.road_holds))
        active = {}
        for j in jobs:
            if j.get('vehicle'):
                if j.get('rotation_id') and j['kind'] == 'transport':
                    self.match_dock_cycle(j)
                active.setdefault(j['vehicle'], []).append(j)
        require(len(self.units) == len(self.roster), '车辆连接不完整，原占用保留')
        areas, idle = {}, {}
        occupied = set()
        for name, u in self.units.items():
            p = u.observe()
            self.verify_map(u, p)
            require(u.owned(p.get('current_lock')), name + ' 控制权未确认')
            if name in active:
                group = active[name]
                require(all(j['state'] != 'unknown' and j['map_id'] == self.mid for j in group), '未决任务占用')
                if len(group) > 1:
                    require(len(group) == 2 and any(j.get('next_job') == other['id'] and
                            other.get('dependency', {}).get('grant') == j['grant']
                            for j, other in (group, group[::-1])), '同车未绑定的多重授权')
                cells = CellMask.combine(self.combined_hold(j) for j in group)
                require((round(p['x'] / 0.5), round(p['y'] / 0.5)) in cells, '偏离授权区域')
            else:
                station = p.get('current_station')
                require(
                    station in self.geometry['stations']
                    and self.at(p, station)
                    and stationary(p)
                    and idle_queue(p),
                    name + ' 未在已核实停车点清场',
                )
                forks.verify_reach(u.caps, p.get('fork'))
                cells = stopped_body(p['x'], p['y'])
                try:
                    check_permits(p)
                    require(scan_state(p) == 0 and load_matches(p.get('fork')), '未核实空载')
                    if self.roster[name]['enabled']:
                        idle[name] = p
                except ValueError:
                    pass
            require(occupied.isdisjoint(cells), '车辆占用重叠')
            occupied.update(cells)
            areas[name] = cells
        if any(j.get('bay_pair') for j in jobs):
            reserve_pair(jobs,areas,self.roads())
        self.monitor_obstacles(jobs)
        return idle, areas

    def ordinary_stop(self, job):
        return (workshop_enabled(self) and self.cfg.get('zoning') and job['kind'] in EMPTY
                and not any(job.get(k) for k in ('windows','rotation_id','dependency','next_job','cut','change'))
                and job.get('gate') in self.cfg.get('holding_stations',())
                and self.workshop_role(job['gate']) == 'stop')

    def holding_pose(self, j, u, p):
        require(
            self.supports('holding', u.name)
            and j['kind'] in EMPTY
            and (j['leg'] == 0 or j['leg'] + 1 < len(j.get('windows', [])) or
                 self.cfg.get('zoning') and len(j.get('advances',[]))==j['leg']
                 and j['advances'][-1]['gate']==j['gate'] and j['gate'] in self.cfg['holding_stations'])
            and len(j['legs']) == len(j['goals']) == j['leg'] + 1
            and j['goals'][-1] == j['gate']
            and self.at(p, j['gate'])
            and stationary(p)
            and idle_queue(p)
            and load_matches(p.get('fork')),
            '等待线停车、空载或授权未核实',
        )
        require(
            all(statuses(p).get(s['task_id']) in (None, 4) for s in j['segments'])
            and statuses(p).get(j['segments'][-1]['task_id']) == 4,
            '等待线终态未知',
        )

    def confirm_gate(self, j):
        u = self.units[j['vehicle']]
        p = u.guard()
        self.verify_map(u, p)
        self.holding_pose(j, u, p)
        position = u.wire.call(1004)
        if 'windows' in j:
            require(j['gate'] in self.cfg.get('clearance_stations', []), '等位站配置已变化')
            self.roads().window_hold(j)
            self.check_intent(j, j['leg'], j['segments'])
            self.verify_active(u)
        require(
            self.at(position, j['gate']) and matching_position(p, position)
            and load_matches(u.wire.call(1028))
            and all(k == 4 for k in self.read_segments(u, j, p)),
            '等待线车辆任务状态不一致',
        )
        return p

    def admit_gates(self, jobs, areas, waits, idle=None):
        active = {j['grant'] for j in jobs if j['state']=='holding'}
        self.gate_conflicts = {k:v for k,v in getattr(self,'gate_conflicts',{}).items() if k[0] in active}
        moving={x['vehicle'] for x in jobs if x.get('vehicle') and x['state']=='executing'}
        queue_at_stop = self.gate_queue(jobs)
        imminent = self.imminent_returns(jobs, queue_at_stop, areas)
        predecessors = self.bay_predecessors(jobs, queue_at_stop)
        contested = self.contested_bays(queue_at_stop)
        crossing = set(moving)
        if contested:
            # An intersecting route can already be irrevocably committed
            # while its sender is awaiting the first TCP reply. It must
            # protect the future exit just as an executing route does.
            # This can only postpone an approach. Never count a pending
            # send as motion for following, prefix release or a detour.
            crossing.update(
                r['vehicle'] for r in jobs
                if r['state'] in ('sending', 'checking') and r.get('vehicle') in areas
                and r.get('map_id') == self.mid and r.get('grant') and r.get('segments')
            )
        for j in queue_at_stop:
            if self.ordinary_stop(j) and j.get('gate_receipt',{}).get('run') != self.run_id:
                continue
            name = j['vehicle']
            target = j['spec']['target']
            plan = j.get('windows')
            next_leg = j['leg'] + 1
            if j.get('rotation_id'):
                continuation=self.rotation_tail(j,jobs)
                if not continuation:continue
                legs,claim,cost=continuation
            elif plan:
                roads = self.roads()
                require(next_leg < len(plan), '停靠后的分段路径缺失')
                legs = [plan[next_leg]]
                claim = roads.window_cells(legs[0], target)
                cost = sum(roads.edges[a, b]['length'] for part in plan[next_leg:] for a, b in part)
                if next_leg + 1 < len(plan):
                    require(legs[0][-1][1] in self.cfg.get('clearance_stations', []), '后段停车点未核准')
            else:
                legs, claim, cost = self.route(j['gate'], [target])
            blockers = self.blocking(name, claim, areas)
            advance=None if j.get('rotation_id') else self.next_clear_window(
                j,legs[0],areas,blockers,moving,predecessors.get(name,()))
            if (not blockers or advance) and not plan and not j.get('rotation_id') and j['kind']=='move':
                planned_area = advance[1] if advance else claim
                closing = [n for n,mask in imminent.items() if not mask.isdisjoint(planned_area)]
                if closing:
                    self.waiting[j['id']] = '已停在 '+j['gate']+'，先保留临近到站车的可用出口 '+','.join(closing)
                    continue
            turnover = None
            if not blockers and target in contested and not plan and not j.get('rotation_id'):
                exit_area = self.bay_exit(j)
                if exit_area:
                    blocked_exit = self.blocking(name,exit_area,areas)
                    if not blocked_exit:
                        if any(not mask.isdisjoint(exit_area) for mask in imminent.values()):
                            self.waiting[j['id']] = '同站有后车，先让已进站的车通过共同出口'
                            continue
                        turnover = exit_area
                    elif set(blocked_exit) <= crossing or self.ready_exit_user(blocked_exit,areas):
                        self.waiting[j['id']] = '同站有后车，先等已授权车辆通过出口 '+','.join(blocked_exit)
                        continue
            withdrawal = None
            if blockers and not advance:
                risk = self.gate_idle_risk(j, blockers, legs[0], idle or {})
                withdrawal = self.withdraw_gate(j, risk, areas, idle) if risk else None
                if withdrawal:
                    advance, cost = withdrawal
                else:
                    waits[name] = dict(blockers=blockers, job=j['id'], gate_risk=risk)
                    self.waiting[j['id']] = '等待线 ' + j['gate'] + ' 已停稳，等待清场 ' + ','.join(blockers)
                    continue
            try:
                p = self.confirm_gate(j)
                require(p['battery_level'] >= soc_limits(self).work_reserve + self.projected(name, j, legs, cost)[2], '等待线剩余电量不足')
            except (ValueError, OSError) as exc:
                self.save(j, 'unknown', str(exc))
                raise ValueError('等待线未再次核实') from exc
            stamp = time.perf_counter_ns()
            if advance:
                legs,claim,node=advance
                self.check_intent(j,j['leg'],j['segments'])
                j.setdefault('advances',[]).append(dict(gate=node,from_gate=j['gate'],grant=j['grant'],
                           map_id=j['map_id'],push=p['create_on'],stopped_ns=stamp,ids=[s['task_id'] for s in j['segments']]))
                if withdrawal:
                    j['advances'][-1].update(withdraw_for=risk['owner'],obstruction=risk['id'])
                j['gate']=node
            if plan:
                j['cleared_windows'][-1]['next_decision_ns'] = stamp
                if next_leg + 1 < len(plan):
                    j['gate'] = legs[0][-1][1]
            j.setdefault('crossing_ns', stamp)
            j.setdefault('completed_legs', []).append(j['segments'])
            j['leg'] = next_leg
            j['legs'].extend(legs)
            j['goals'].append(legs[0][-1][1])
            areas[name] = claim
            self.dispatch_leg(j, self.units[name])
            crossing.add(name)
            if turnover:
                imminent[name]=turnover

    def observe_use(self, job):
        # Learn only from completed business grants on this map and this vehicle.
        name = job.get('vehicle')
        if (
            job.get('map_id') != self.mid
            or name not in self.profiles
            or job.get('kind') == 'charge'
            or job.get('yield_order')
            or job.get('exchange')
            or job.get('retired')
        ):
            return
        start = job.get('start_soc')
        end = job.get('end_soc')
        estimate = job.get('selection', {}).get('chosen', {}).get('predicted_soc')
        if all(finite(v) and 0 <= v <= 1 for v in (start, end, estimate)) and start > min(end, estimate):
            history = self.recent_use.setdefault((self.mid, name), deque(maxlen=8))
            history.append(start - min(end, estimate))

    def can_serve_before_charge(self, name, j, idle, areas):
        """An optional forecast must not take the only exit from a ready business order."""
        if (not workshop_enabled(self) or not self.cfg.get('business_orders') or self.policy['mode'] != 'adaptive'
                or self.cfg.get('charging_strategy') == 'fixed' or selected_vehicle(j)
                or j.get('stock_after') or j.get('waiting_for') or j['kind'] not in ('move','transport','return')):
            return False
        for other, sample in idle.items():
            if (other == name or other in self.order_owners or other in self.cycle_next
                    or sample['battery_level'] <= soc_limits(self).work_reserve or not self.roster[other]['enabled']
                    or self.qualified(other, j['spec']) or not self.dock_capable(other, j)
                    or any(old['vehicle'] == other for old in j.get('retired', []))):
                continue
            try:
                start = sample['current_station']
                bound = self.workshop_job(j, other, start)
                legs, claim, distance, plan = self.planned_route(start, bound)
                reserve = soc_limits(self).work_reserve + self.projected(other, dict(bound, **plan) if plan else bound, legs, distance)[2]
                if sample['battery_level'] >= reserve and not self.blocking(other, claim, areas):
                    return True
            except ValueError:
                continue
        return False

    def plan_energy(self, idle, areas, pending):
        # Low SOC first. Select only a reachable, currently clear route including the exit.
        # An occupied plug is reconsidered on the next arbitration, not reserved by a stale request.
        planned = False
        fixed = self.cfg.get('charging_strategy')=='fixed'
        claims = dict(areas)
        charge_orders = [j for j in pending if j['kind'] == 'charge']
        used = {j['spec']['target'] for j in charge_orders}
        requests = [j for j in charge_orders if not selected_vehicle(j) and not j.get('energy')]
        candidates = []
        for name in sorted(idle, key=lambda n: (idle[n]['battery_level'], n)):
            p = idle[name]
            if (
                name in self.cycle_next
                or not self.supports('automatic_charge', name)
                or not self.supports('charge', name)
            ):
                continue
            if any(j['spec'].get('robot') == name for j in charge_orders):
                continue
            start = p['current_station']
            soc = p['battery_level']
            limits = soc_limits(self)
            need = 'interruption' if name in self.charge_tickets else 'low' if soc <= limits.work_reserve else None
            demand = any(selected_vehicle(job) == name and job['kind'] != 'charge' for job in pending)
            pinned = demand
            deficit = None
            queued = self.deferred_forecasts.get(name)
            if queued and (queued['map_id'] != self.mid or soc >= queued['required']):
                self.deferred_forecasts.pop(name, None)
                queued = None
            if queued and not need:
                need = 'forecast'
            if not need and pinned and soc < soc_limits(self).target and any(
                self.needs_charge_after_work(j, name, start) for j in pending
            ):
                # A pinned order accepted while busy explicitly needs a full
                # charge. Only the idle vehicle may now be sent to the plug.
                need = 'forecast'
            # Adjust the high-SOC shortcut for stricter site reserves. A
            # higher consumption model still needs the complete route forecast.
            high = False
            if self.cfg.get('zoning') and soc >= limits.work_reserve + .4:
                profile = self.performance[name]
                high = max(profile.get('empty_soc_per_m', 0), profile.get('loaded_soc_per_m', 0)) <= .0006
            for j in pending:
                if need or soc >= limits.target or high:
                    break
                if j['kind'] == 'charge' or selected_vehicle(j) not in (None, name):
                    continue
                ticket = pending_ticket(j)
                if ticket and ticket['order']['condition'] == 'previous_charge':
                    # Only the matched completion above may trigger its
                    # forecast. Do not price an obsolete or cancelled parent.
                    continue
                if start not in self.reachable_sources(j['goals'][0]) or start == j['goals'][0]:
                    continue
                if (
                    self.qualified(name, j['spec'])
                    or not self.dock_capable(name, j)
                    or any(old['vehicle'] == name for old in j.get('retired', []))
                ):
                    continue
                if j['kind'] == 'chain' and j['spec']['chain'][0] != start:
                    continue
                try:
                    legs, _, distance, plan = self.planned_route(start, j)
                except ValueError:
                    continue
                demand = True
                required = soc_limits(self).work_reserve + self.projected(name, dict(j, **plan) if plan else j, legs, distance)[2]
                if soc < required:
                    need = 'forecast'
                    deficit = j
            if (
                not need
                and not demand
                and self.cfg.get('idle_forecast')
                and soc < soc_limits(self).target
                and self.policy['mode'] != 'classic'
            ):
                history = self.recent_use.get((self.mid, name), ())
                if history and soc <= soc_limits(self).work_reserve + max(history):
                    need = 'idle_forecast'
            if not need:
                self.power_demands.pop(name,None)
                continue
            self.power_demands.setdefault(name,time.perf_counter_ns())
            # The low vehicle has no right to accept this job. Give a
            # qualified car one arbitration pass, then retain the forecast
            # and find a plug whose complete route fits the granted traffic.
            if not pinned and deficit and not requests and self.can_serve_before_charge(name, deficit, idle, areas):
                self.deferred_forecasts[name] = dict(map_id=self.mid, job=deficit['id'], required=required)
                self.energy_wait[name] = '有足电车辆可直接服务，下轮按实际路权安排预测补能'
                self.arrival.set()
                continue
            choices = []
            nearest = None
            reachable = False
            for cp, out in self.roads().chargers:
                if need == 'idle_forecast' and not self.cfg.get('zoning') and out != start:
                    # A precautionary visit must not consume a downstream assignment or displace the idle car.
                    continue
                if self.cfg.get('zoning'):
                    out = self.cfg['zoning']['homes'][name]
                if start not in self.reachable_sources(cp):
                    continue
                try:
                    _, area, cost = self.route(start, [cp, out])
                except ValueError:
                    continue
                if soc < soc_limits(self).charge_reserve + cost * max(0.0005, self.performance[name].get('empty_soc_per_m', 0.0005)):
                    continue
                reachable = True
                if fixed:
                    distance = self.path(start,cp)[2]
                    nearest = min(nearest,(distance,cp)) if nearest else (distance,cp)
                if cp in used or cp in self.controls['chargers'] or self.blocking(name, area, claims):
                    continue
                choices.append((cost, out != start, cp, out, area))
            if fixed and nearest:
                choices=[row for row in choices if row[2]==nearest[1]]
            alternatives = len({cp for _, _, cp, _, _ in choices})
            # Preserve the lower SOC priority. Only break ties by actual available plugs,
            # counting multiple legal exits of a single plug once.
            count = alternatives if self.policy['mode'] != 'classic' else 0
            candidates.append((soc, count, name, start, need, reachable, choices))
        if self.cfg.get('zoning'):
            candidates.sort(key=lambda row:(row[0],row[1],min((c[0] for c in row[-1]),default=math.inf),row[2]))
        else:
            candidates.sort()
        limited = {}
        if self.policy['mode'] == 'adaptive' and not requests:
            for _, count, name, _, need, _, initial in candidates:
                if need == 'low' and count == 1:
                    limited.setdefault(initial[0][2], []).append((name, initial))
        group_picks = (
            self.joint_plug_choices(candidates, claims, limited) if limited and len(candidates) >= 3 else {}
        )
        for soc, _, name, start, need, reachable, initial in candidates:
            # Honour an existing unbound charge request when the same car can safely
            # service it. Do not reserve a second plug for an identical need.
            if (requests and need!='interruption' and self.policy['mode'] != 'classic'
                    and name not in self.order_owners):
                matches = []
                for other in requests:
                    if (
                        other['id'] in self.energy_booking
                        or other['goals'][0] in self.controls['chargers']
                        or start not in self.reachable_sources(other['goals'][0])
                        or self.qualified(name, other['spec'])
                    ):
                        continue
                    try:
                        legs, area, cost = self.route(start, other['goals'])
                    except ValueError:
                        continue
                    if soc >= soc_limits(self).charge_reserve + self.projected(name, other, legs, cost)[2] and not self.blocking(
                        name, area, claims
                    ):
                        matches.append((-other['priority'], cost, other['id'], area))
                if matches:
                    _, _, order_id, area = min(matches)
                    self.energy_booking[order_id] = name
                    claims[name] = area
                    continue
            # Earlier awards include entry AND departure. Recheck geometry and finite capacity.
            choices = [
                choice
                for choice in initial
                if choice[2] not in used and not self.blocking(name, choice[4], claims)
            ]
            if not choices:
                self.energy_wait[name] = (
                    '空闲期补能等待可返回原站的空闲桩'
                    if need == 'idle_forecast'
                    else '等待充电通道或桩位清场'
                    if reachable
                    else '无电量足够且可驶离的充电路径'
                )
                continue
            if name in group_picks and group_picks[name][0] in choices:
                selected, alternative = group_picks[name]
            elif need == 'low' and limited:
                selected, alternative = self.select_plug(name, choices, claims, limited)
            else:
                selected, alternative = min(choices), None
            cost, _, cp, out, area = selected
            used.add(cp)
            claims[name] = area
            self.submit(
                [dict(id=self.charge_tickets[name][0] if need=='interruption' else 'energy-' + uid(),
                      robot=name, type='charge', target=cp, exit=out, priority=100)],
                self.mid,
                time.perf_counter_ns(),
                energy=dict(
                    reason=need,
                    demand_ns=self.power_demands[name],
                    **({'deferred_for': self.deferred_forecasts[name]['job']} if name in self.deferred_forecasts else {}),
                    strategy='fixed' if fixed else 'adaptive',
                    **({'parent':self.charge_tickets[name][1]} if need=='interruption' else {}),
                    soc=soc,
                    distance=cost,
                    idle_estimate=max(self.recent_use.get((self.mid, name), ()), default=0.0),
                    available=len({c[2] for c in initial}),
                    considered=len({c[2] for c in choices}),
                    policy=self.policy['mode'],
                    **({'alternative': alternative} if alternative else {}),
                ),
            )
            self.power_demands.pop(name,None)
            self.deferred_forecasts.pop(name, None)
            planned = True
        return planned

    def arbitrate(self, jobs):
        idle, areas = self.occupancy(jobs)
        self.hold = ''
        self.waiting = {}
        waits = {}
        self.check_cases(jobs)
        if self.deferred_path:
            if any(j.get('vehicle') for j in jobs) or self.busy:
                self.hold = '等待在途授权清场后切换路线 ' + self.deferred_path['path']
                return
            self.change_path(
                dict(
                    operation='close_path' if self.deferred_path['disabled'] else 'open_path',
                    map_id=self.deferred_path['map_id'],
                    path=self.deferred_path['path'],
                    confirm=True,
                )
            )
            return
        self.reconcile_onboard(jobs)
        self.release_bays(jobs,areas,waits)
        self.requested_stops=self.parking_requests(jobs) if self.cfg.get('zoning') else {}
        self.prepare_sections(jobs)
        self.admit_sections(jobs,areas,waits)
        self.pending_release = {j['vehicle']:j for j in jobs if j.get('vehicle')}
        departures = self.prepare_gate_vacancies(jobs,idle,areas)
        if departures:
            # The bay occupants have stopped and real waiting jobs need their
            # exits. Dispatch these committed requests first. Resample before
            # admitting unrelated traffic that might cross the exit.
            self.flush_conflicts()
            self.energy_booking, self.material_holds, self.latest_obstructions = {}, {}, {}
            self.busy_heads = {}
            senders = self.admit_new_yields(departures, set(), [], initialize=True)
            self.arrival.set()
            return senders
        self.admit_gates(jobs, areas, waits, idle)
        moving = {
            j['vehicle']
            for j in jobs
            if j.get('vehicle') and j['state'] not in ('holding', 'paused', 'awaiting_receipt', 'standby')
        }
        stops = self.cfg.get('holding_stations', []) if self.supports('holding') else []
        pending = [j for j in jobs if j['state'] == 'queued']
        self.release_preempted(pending)
        pending_ids = {j['id'] for j in pending}
        self.conflicts = {key: c for key, c in self.conflicts.items() if key in pending_ids}
        self.energy_wait = {}
        self.energy_booking = {}
        if (
            not self.reference
            and self.cfg.get('auto_charge')
            and self.supports('automatic_charge')
            and self.plan_energy(idle, areas, pending)
        ):
            pending = [j for j in self.open_jobs() if j['state'] == 'queued']
        available = self.available_orders(pending, jobs)
        # In the isolated shop, a pending physical return may have a real
        # garage approach independent of the first truck. Keep stock validation
        # unchanged, and give ready traffic first choice of vehicles and routes.
        self.material_holds = {}
        if workshop_enabled(self) and self.cfg.get('zoning', {}).get('initial_stock') and not self.barrier_cells:
            by_id = {j['id']:j for j in jobs}
            ready_ids = {j['id'] for j in available}
            for j in pending:
                if j['id'] in ready_ids or j.get('waiting_for') or pending_ticket(j):
                    continue
                ticket = self.pending_pallet(j, by_id, areas)
                if ticket:
                    self.material_holds[j['id']] = ticket
                    available.append(j)
        pending = self.deliver_waiting(pending, available, jobs)
        self.busy_heads = {j['vehicle']: j for j in jobs if self.appendable(j) and j['vehicle'] not in self.order_owners}
        self.prepare_selection(pending, jobs, idle)
        if self.material_holds:
            pending.sort(key=lambda row: row['id'] in self.material_holds)
        self.prepare_quotes(pending,idle)
        self.latest_obstructions = {}
        self.grant_pending(pending, idle, areas, moving, stops, waits)
        created = self.cycle_report(jobs, idle, areas, waits)
        created.update(self.vacate_idle(jobs,idle,areas,waits))
        if created and self.can_run() and not self.deferred_path:
            self.admit_new_yields(created, moving, stops)
        # A new order can wake the loop while a joint departure is still
        # in flight. Yield outside both locks, just as for idle departures.
        if self.cycle_senders and time.monotonic() < self.cycle_read_until:
            return tuple(f for f in self.cycle_senders if not f.done())

    def admit_new_yields(self, created, moving, stops, *, initialize=False):
        # The first parking order is already durable. Do not make it wait for unrelated
        # controllers to finish their next push cycle. Rebuild the entire occupancy and
        # all reservations. Only newly created heads may enter this single extra pass.
        jobs = self.open_jobs()
        idle, areas = self.occupancy(jobs)
        self.check_cases(jobs)
        ready = []
        for j in jobs:
            if j['id'] not in created or j['state'] != 'queued':
                continue
            case = self.cases.get(j.get('yield_order'))
            if not case or case['phase'] != 'rotating' or case['yield_job'] != j['id']:
                continue
            if not all(n in idle and self.cycle_next.get(n) == j['id'] for n in case['members']):
                continue
            step = case['plan'][0]
            name = step['vehicle']
            if j['spec'].get('robot') != name or idle[name]['current_station'] != step['start']:
                continue
            ready.append(j)
        if ready:
            if initialize:
                self.prepare_selection(ready,jobs,idle)
                self.prepare_quotes(ready,idle)
            else:
                self.rank_pending(ready, idle)
            departures = initialize and workshop_enabled(self) and self.cfg.get('zoning') and all(
                self.cases[j['yield_order']].get('kind') == 'idle_release' for j in ready
            )
            senders = self.grant_pending(ready, idle, areas, moving, stops, {}, departures=departures)
            self.flush_conflicts()
            return senders

    def grant_pending(self, pending, idle, areas, moving, stops, waits, *, departures=False):
        if departures and not self.barrier_cells:
            batch = BayDepartures()
            self.select_pending(pending, idle, areas, moving, stops, waits, batch)
            return batch.senders
        if not self.barrier_cells:
            return self.select_pending(pending, idle, areas, moving, stops, waits, [])
        batch = FirstMoves(self.start_committed, self.barrier_label)
        try:
            self.select_pending(pending, idle, areas, moving, stops, waits, batch)
        finally:
            # No separate timer or queue survives this arbitration pass.
            batch.drain()

    def select_pending(self, pending, idle, areas, moving, stops, waits, batch):
        self.projected_pairs = {}
        for index, j in enumerate(pending):
            spec = j['spec']
            selected = self.energy_booking.get(j['id']) or selected_vehicle(j)
            if j['kind'] == 'charge' and j['goals'][0] in self.controls['chargers']:
                self.waiting[j['id']] = '充电桩已隔离，等待复核或取消未发任务'
                continue
            material = getattr(self, 'material_holds', {}).get(j['id'])
            bids, refusals = [], Counter()
            occupied_by = set()
            offers = []
            best = None
            reason = '无空闲合格车辆'
            sources = self.reachable_sources(j['goals'][0])
            checks = self.candidate_areas(j,areas)
            # The same moving obstacle has one release time throughout this
            # comparison. A later iteration must not win on CPU time alone.
            quotation_ns = time.perf_counter_ns()
            backlog = self.work_backlog(j, areas, quotation_ns) if checks else None
            estimates, delayed = [], {}
            best_key = None
            for name in self.candidate_order(j,idle,selected):
                if getattr(self, 'order_owners', {}).get(name, j['id']) != j['id'] and not j.get('energy'):
                    refusals['车辆已接收另一张待执行单'] += 1
                    continue
                if self.quote_dominated(j, name, idle[name], best, len(offers)):
                    refusals['最快无阻行驶也不优于当前可行方案']+=1
                    continue
                if name in self.cycle_next and self.cycle_next[name] != j['id']:
                    reason = '等待上一项让行及清场确认'
                    refusals[reason] += 1
                    continue
                if any(attempt['vehicle'] == name for attempt in j.get('retired', [])):
                    reason = '该车已因执行失败退出本单'
                    refusals[reason] += 1
                    continue
                condition = self.qualified(name, spec)
                if not self.dock_capable(name, j):
                    condition = '工位车型或叉高不符'
                if condition:
                    reason = condition
                    refusals[reason] += 1
                    continue
                p = idle[name]
                start = p['current_station']
                if j['kind'] == 'standby' and start == j['goals'][0]:
                    bids.append(self.bid(j, name, 0.0, (0.0, 0.0, 0.0, 0), p['battery_level'], False))
                    best = 0.0, name, start, [], areas[name], False, {}
                    break
                if start not in sources or start == j['goals'][0]:
                    reason = '已在目标站' if start == j['goals'][0] else '当前站到首个目标不可达'
                    refusals[reason] += 1
                    continue
                if j['kind'] == 'chain' and start != spec['chain'][0]:
                    reason = '等待已在任务链起点的车辆'
                    refusals[reason] += 1
                    continue
                try:
                    binding = self.workshop_job(j, name, start)
                    if self.cfg.get('zoning') and binding['spec'].get('exit') and not self.workshop_match(name, binding['goals'][-1]):
                        raise ValueError('退出车位不属于候选车')
                    legs, cells, distance, plan = (self.planned_route(start,binding,pieces=True) if checks
                                                   else self.planned_route(start,binding))
                    if binding is not j:
                        plan.setdefault('goals', binding['goals'])
                        plan['spec'] = binding['spec']
                        if 'parking_reuse' in binding:
                            plan['parking_reuse']=binding['parking_reuse']
                except ValueError as exc:
                    reason = str(exc)
                    refusals[reason] += 1
                    continue
                if j['kind'] == 'charge' and p['battery_level'] >= 1.0:
                    reason = '满电，无法取得补能增量'
                    refusals[reason] += 1
                    continue
                planned = dict(j, **plan) if plan else j
                metrics = self.projected(name, planned, legs, distance)
                if p['battery_level'] < metrics[2] + soc_limits(self).reserve(j['kind']):
                    reason = '电量不足或需补能'
                    refusals[reason] += 1
                    continue
                blockers = checks.blocked(name,cells) if checks else self.blocking(name, cells, areas)
                if not blockers and not material:
                    cooperation=self.preserve_departure(j,name,legs,cells,distance,areas,idle)
                    if cooperation:
                        legs,cells,distance,plan['cooperation']=cooperation
                        metrics=self.projected(name,planned,legs,distance)
                if blockers or material:
                    if blockers:
                        self.record_conflict(j, name, blockers, legs[0])
                    exclusions = self.routing_exclusions(name, areas)
                    replacement = None
                    # A retired or parked vehicle has no proof of future departure.
                    # Do not strand its replacement behind a stationary blocker.
                    staged = (self.work_prefix(j, legs, plan, name, areas, checks)
                              if set(blockers) <= moving else None)
                    if staged:
                        early, permit, plan = staged
                        if material:
                            plan['material_stage'] = material
                        replacement = (early,permit,distance)
                        planned = dict(j, **plan)
                    if self.supports('detour', name) and self.cfg.get('reroute', True) and j['kind'] in EMPTY:
                        replacement = self.roads().alternative(start, j['goals'][0], exclusions, name)
                    if (
                        not replacement
                        and stops
                        and self.supports('holding', name)
                        and j['kind'] in EMPTY
                        and set(blockers) <= moving
                    ):
                        choices = self.safe_approach_stops(j, blockers, stops)
                        prefix = self.roads().approach(legs[0], choices, exclusions, name)
                        if prefix:
                            replacement = (*prefix, distance)
                        else:
                            shared = self.alternate_return(j, name, legs[0], areas, blockers)
                            if shared:
                                entry, area, plan['return_alternative'] = shared
                                replacement = (entry, area, distance)
                    if not replacement and stops and self.supports('holding', name) and j['kind'] in EMPTY:
                        safe = self.approach_store(j, name, legs[0], blockers, areas)
                        if safe:
                            entry, area, plan['store_approach'] = safe
                            replacement = (entry, area, distance)
                    if replacement and not checks and self.blocking(name, replacement[1], areas):
                        replacement = None
                    if replacement:
                        metrics = self.projected(name, planned, replacement[0], replacement[2])
                    if not replacement or p['battery_level'] < metrics[2] + soc_limits(self).work_reserve:
                        if not replacement and checks and not material:
                            self.after_clearance_bid(estimates,planned,name,start,legs,distance,metrics,
                                                     p['battery_level'],blockers,quotation_ns,backlog)
                        reason = ('等待清场 ' + ','.join(blockers) if blockers else '实物未清场且无独立车库停点')
                        occupied_by.update(blockers)
                        refusals[reason] += 1
                        if selected:
                            waits.setdefault(name, dict(blockers=blockers, job=j['id']))
                        continue
                    legs, cells, distance = replacement
                waiting = pending_ticket(j)
                if waiting and (not legs or start != waiting['order']['origin']
                                or legs[0][-1][1] != waiting['order']['first_goal']
                                or planned['spec'].get('exit') != waiting['order']['exit']
                                or j['kind'] in EMPTY and blockers
                                or j['kind'] in EMPTY and any(
                                    b in self.cfg.get('clearance_stations', ()) for _, b in legs[0][:-1]
                                )):
                    reason = '待执行单的原始起点、停靠点或首段尚未具备完整路权'
                    refusals[reason] += 1
                    if blockers:
                        occupied_by.update(blockers)
                        waits.setdefault(name, dict(blockers=blockers, job=j['id']))
                    continue
                if p['battery_level'] < metrics[2] + soc_limits(self).reserve(j['kind']):
                    refusals['调整路径后电量不足'] += 1
                    continue
                proposal = self.bid(
                    planned, name, distance, metrics, p['battery_level'],
                    bool(planned.get('approach_stop')) or legs[-1][-1][1] != planned['goals'][-1]
                )
                bids.append(proposal)
                if self.cfg.get('append_routes') and self.policy['mode'] not in ('classic', 'distance'):
                    pending_cars = set(blockers)
                    if material:
                        pending_cars.add(material['vehicle'])
                    delay = self.conflict_delay(pending_cars, at_ns=quotation_ns) if planned.get('approach_stop') else 0.
                    pressure = self.queue_cost(backlog,name,legs[1:]) if planned.get('approach_stop') else None
                    self.price_quote(planned, legs, metrics, proposal, delay=delay, backlog=pressure)
                if planned.get('approach_stop'):
                    delayed[name] = proposal, blockers
                cost = proposal['score']
                offer = cost, name, start, legs, cells, bool(blockers), plan
                offers.append(offer)
                order_key = self.bid_order(proposal)
                if best is None or order_key < best_key:
                    best, best_key = offer, order_key
            joint = getattr(self,'batch_choice',{}).get(j['id'])
            if joint:
                assigned = next((o for o in offers if o[1]==joint['robot']), None)
                if assigned and not assigned[5]:
                    best=assigned
            successor = None if material or pending_ticket(j) else self.offer_append(j, areas, bids, refusals, best)
            if successor:
                self.attach(j, successor, areas, bids, refusals, uid())
                continue
            if not best:
                if occupied_by:
                    # Preserve the original detection timestamp separately from
                    # the cars physically obstructing the route in this pass.
                    self.latest_obstructions[j['id']] = sorted(occupied_by)
                    reason = '等待清场 ' + ','.join(sorted(occupied_by))
                self.waiting[j['id']] = reason
                self.reasons[j['id']] = dict(
                    rank=self.priority_text[j['id']],
                    excluded=dict(refusals),
                    revision=self.policy_revision,
                    mode=self.policy['mode'],
                )
                continue
            if estimates and best[1] in delayed and all(o[6].get('approach_stop') for o in offers):
                staged, blockers = delayed[best[1]]
                if self.prefer_short_return(j, staged, estimates, blockers, quotation_ns):
                    continue
            future = None
            if not joint and 1 < len(offers) <= 8 and j['kind'] == 'move' and self.policy['mode'] == 'adaptive':
                best, future = self.protect_next_move(
                    j, best, offers, pending[index + 1 : index + 9], idle, areas
                )
            staging = None
            if material and checks:
                best, staging = self.staged_group_choice(j,best,offers,bids,pending[index+1:index+32])
            _, name, start, legs, cells, detoured, plan = best
            if checks:
                # Independently reconstruct the chosen envelope before dispatch.
                actual=(self.roads().window_cells(legs[0],plan['goals'][-1])
                        if plan.get('approach_stop') else self.route_area(legs))
                require(actual==CellMask.combine(cells) and not self.blocking(name,actual,areas),
                        '候选占用与实际授权不符')
                cells=actual
            j.update(plan)
            if j.get('approach_stop'):
                self.work_exits[name]=self.route_area(legs[1:])
            self.record_selection(j, name, bids, refusals)
            if material:
                require(j.get('material_stage') and j.get('approach_stop'), '准备接货必须分段授权')
                j['selection']['reason'] += ' · 仅进车库等候点，待前车实物清场复核'
            if staging:
                j['selection']['staging'] = staging
                j['selection']['reason'] += (' · 预计为同批后单保留的独立出库点由 '
                                             +str(len(staging['before']))+' 增至 '+str(len(staging['after'])))
            if j.get('cooperation'):
                j['selection']['reason']+=' · 留出 '+','.join(j['cooperation']['vehicles'])+' 出库通道'
            if joint:
                j['selection']['batch']=dict(joint,honored=name==joint['robot'])
            if self.cfg.get('zoning'):
                j['selection']['estimates']={n:round(x,3) for n,x in self.shortlist.get(j['id'],{}).items()}
            if future:
                j['selection']['paired'] = future
                j['selection']['reason'] += ' · 为 ' + future['job'] + ' 保留可行通路'
            if not j.get('planned_ns'):
                j['planned_ns'] = time.perf_counter_ns()
            if not legs:
                require(j['kind'] == 'standby' and j['goals'] == [start], '待命位置无效')
                idle.pop(name)
                j.update(
                    vehicle=name, start=start, leg=0, legs=[], segments=[], grant=uid(), local_standby=True
                )
                self.start_standby(j, self.units[name])
                continue
            gate = legs[-1][-1][1] if legs[-1][-1][1] != j['goals'][-1] else None
            if gate:
                require(j['kind'] in EMPTY and gate in stops, '非指定等待点')
                j.update(gate=gate, goals=[gate])
            elif (
                detoured and stops and self.supports('holding', name)
                and j['kind'] in ('move', 'return') and not j.get('yield_order') and len(legs) == 1
            ):
                # Alternative routing proved the entire proposal feasible. Only authorize the
                # first configured section. The rest must pass arbitration again at every stop.
                roads = self.roads()
                windows = roads.detour_windows(legs[0], self.cfg.get('clearance_stations', []))
                if windows:
                    node = windows[0][-1][1]
                    require(node in stops and windows[-1][-1][1] == spec['target'], '绕行分段目标无效')
                    legs = [windows[0]]
                    cells = roads.window_cells(legs[0], spec['target'])
                    require(not self.blocking(name, cells, areas), '绕行等位点或终点已被占用')
                    j.update(windows=windows, gate=node, goals=[node])
            elif stops and self.supports('holding', name) and j['kind'] in EMPTY and not detoured:
                # On the original graph, stop beyond the merge before retiring its approach.
                # The whole remaining route stays reserved until this intermediate stop is confirmed.
                cuts = self.cfg.get('clearance_stations', [])
                for i in range(len(legs[0]) - 1, 0, -1):
                    node = legs[0][i - 1][1]
                    if node in cuts and node in self.roads().transit:
                        j.update(clearance=node, goals=[node, j['spec']['target']])
                        legs = [legs[0][:i], legs[0][i:]]
                        break
            incident = self.conflicts.get(j['id'])
            if incident:
                j['conflict'] = dict(
                    incident,
                    action='approach'
                    if gate or j.get('approach_stop')
                    else 'detour'
                    if detoured
                    else ('wait_clear' if incident['candidate'] == name else 'reselect'),
                    decided_ns=time.perf_counter_ns(),
                )
            if incident:
                self.deferred_conflicts[incident['id']] = j['conflict']
            j['start_soc'] = idle.pop(name)['battery_level']
            areas[name] = cells
            moving.add(name)
            self.pending_release[name]=j
            j.update(vehicle=name, start=start, legs=legs, leg=0, grant=uid())
            if material:
                j['material_stage'].update(assigned=name, authority=j['grant'])
            self.dispatch_leg(j, self.units[name], batch)
        self.flush_grants(batch)

    def check_jobs(self, jobs):
        waiting = {}
        for j in jobs:
            name = j.get('vehicle')
            if not name or name in self.busy:
                continue
            if j.get('dependency') and not j['dependency'].get('released_ns'):
                continue
            try:
                self.reconcile(j, self.units[name])
                # A recovered terminal report is still unknown until a second fresh stop sample.
                if j['state'] != 'unknown' or j['id'] not in self.stops:
                    continue
            except (ValueError, OSError, KeyError, TypeError, ArithmeticError) as e:
                self.stops.pop(j['id'], None)
                if j['state'] != 'unknown' or j['detail'] != str(e):
                    self.save(j, 'unknown', str(e))
                if not isinstance(e, AwaitPush):
                    continue
            wire = self.units[name].wire
            with wire.sample_lock:
                waiting[j['id']] = (wire, wire.count)
        return waiting

    def can_run(self):
        return self.motion and getattr(self, 'scope', None) != 'survey' and not (
            self.stop.is_set()
            or self.error
            or self.barrier_pending
            or not self.mid
            or self.pending
            or self.scan
            or self.fork_request
            or getattr(self, 'location', None)
            or self.device_intent
            or self.closure_pending
        )

    def follow_push(self, waiting):
        # At most two shared intervals: queue convergence, then stop confirmation.
        # Release the owner lock while waiting. No retries of control requests.
        for _ in range(2):
            if not waiting:
                break
            deadline = time.monotonic() + 0.11
            for wire, count in waiting.values():
                if self.stop.is_set():
                    return
                wire.wait_sample(count, deadline)
            with self.lock:
                if not self.can_run():
                    return
                subset = [j for j in self.open_jobs() if j['id'] in waiting and j['state'] == 'unknown']
                waiting = self.check_jobs(subset)
                self.feedback_change.notify_all()

    def run(self):
        while not self.stop.is_set():
            self.arrival.wait(0.07)
            self.arrival.clear()
            if self.stop.is_set():
                return
            try:
                with self.lock:
                    self.record_sends()
                    if self.fork_request and self.motion and not self.error:
                        try:
                            self.verify_fork()
                        except (OSError, ValueError):
                            self.fork_sample = None
                        continue
                    if not self.can_run():
                        continue
                    jobs = self.open_jobs()
                    waiting = self.check_jobs(jobs)
                    self.feedback_change.notify_all()
                if waiting and any(j['state'] == 'queued' for j in jobs):
                    self.follow_push(waiting)
                with self.lock:
                    if not self.can_run():
                        continue
                    try:
                        senders = self.arbitrate(self.open_jobs())
                    except (ValueError, OSError) as exc:
                        self.hold = str(exc)
                        continue
                if senders and not self.stop.is_set():
                    # These occupied bays already have durable grants. Give
                    # their senders the CPU before rebuilding the entire fleet.
                    # No coordinator lock is held. A timeout cannot grant,
                    # cancel or confirm a movement. Every RPC remains serial
                    # on its own vehicle and gets the complete preflight.
                    # One arbitration tick is 70 ms. Finish earlier as
                    # soon as the last worker returns, even for a single car.
                    wait_for_workers(senders, timeout=.060)
            except Exception as exc:
                self.error = '调度已冻结 ' + str(exc)
                logging.exception('RoboKit coordinator failed')

    @contextmanager
    def status_view(self):
        # Reading the fleet builds the full occupancy and vehicle projections.
        # Let the committed first moves out of contested bays finish
        # their serial safety reads first. No site or dispatch lock is held
        # during this wait. A reader can defer at most one coordinator tick
        # from the grant, even when a vehicle stops responding.
        with self.lock:
            remaining = self.cycle_read_until - time.monotonic()
            pending = tuple(f for f in self.cycle_senders if not f.done()) if remaining > 0 else ()
            self.cycle_senders = pending
            if not pending:
                with self.dispatch.lock:
                    yield
                return
        wait_for_workers(pending, timeout=remaining)
        with self.lock, self.dispatch.lock:
            yield

    def snapshot(self):
        with self.status_view():
            jobs = self.open_jobs()
            for j in jobs:
                if j['state'] == 'paused' or (j['state'] == 'unknown' and j.get('legacy_stopped')):
                    pickup = self.previous_pickup(j)
                    if pickup:
                        aboard = phases(j)[j['leg']] == 'travel' if j.get('legacy_stopped') else needs_load(j)
                        j['legacy_pickup'] = pickup
                        j['legacy_holder'] = j['vehicle'] if aboard else j['spec']['target']
                        if j['state'] == 'paused':
                            j['detail'] = '旧版暂停运输，需先核实原取卸段及货物归属'
                admitted = j.get('onboard')
                if (admitted and admitted.get('grant') and admitted['grant'] == j.get('grant')
                        and admitted.get('session') == self.run_id and admitted.get('receipt')
                        and admitted['order']['vehicle'] == j.get('vehicle')):
                    # A motion send in progress must not erase an earlier,
                    # independently confirmed business admission.
                    j['accepted_by'] = j['vehicle']
                if j['state'] == 'queued':
                    j['detail'] = self.waiting.get(j['id'], '等待派单')
                    j['decision'] = self.reasons.get(j['id'])
                    if pending_ticket(j):
                        ticket = j['onboard']
                        if ticket.get('withdrawing'):
                            j['detail'] = '待原车核实撤回，禁止发车'
                        elif ticket.get('receipt') and ticket.get('session') == self.run_id:
                            j['accepted_by'] = ticket['order']['vehicle']
                            condition = ticket['order']['condition']
                            reason = {
                                'charge': '补能、停供及离桩',
                                'previous_charge': '前单完成、补能、停供、离桩及路权',
                            }.get(condition, '前单完成、清场及路权')
                            j['detail'] = '车端已接单，等待' + reason
                        else:
                            j['detail'] = '等待原车接单回证，禁止重派'
                elif j['state'] in ('holding','awaiting_road') and j['id'] in self.waiting:
                    j['detail'] = self.waiting[j['id']]
            # Recent execution means last terminal transition. An older standby or an
            # interrupted cycle may finish well after dozens of later requests.
            # SQLite may otherwise start from every closed job and sort the join
            # while holding the dispatch lock. Walk rk_final_events newest first,
            # looking up a single job by ID until 30 matching events are found.
            recent = dict(
                self.db.execute(
                    """
                SELECT j.id,j.body FROM rk_events e CROSS JOIN rk_jobs j ON j.id=e.job
                WHERE e.event IN ('cancelled','succeeded','failed','rejected') AND e.job<>''
                      AND e.event=j.state
                ORDER BY e.seq DESC LIMIT 30
            """
                )
            )
            if len(recent) < 30:
                # Older databases can lack companion events. seq is the rowid, so
                # reverse table order also avoids sorting the legacy fallback.
                for key, raw in self.db.execute(
                    "SELECT id,body FROM rk_jobs NOT INDEXED "
                    "WHERE state IN ('cancelled','succeeded','failed','rejected') ORDER BY seq DESC LIMIT 30"
                ):
                    recent.setdefault(key, raw)
                    if len(recent) >= 30:
                        break
            jobs.extend(json.loads(raw) for raw in recent.values())
            if self.road_holds:
                shown = {j['id'] for j in jobs}
                for held in self.road_holds.values():
                    if held['job'] not in shown:
                        jobs.append(
                            json.loads(
                                self.db.execute(
                                    'SELECT body FROM rk_jobs WHERE id=?', (held['job'],)
                                ).fetchone()[0]
                            )
                        )
            units = {
                n: (
                    self.units[n].public(self.tokens.get(n))
                    if n in self.units
                    else dict(id=n, online=False, owned=False, fault='已断开')
                )
                for n in self.roster
            }
            can = (
                self.scope != 'survey'
                and self.writable
                and not self.error
                and not self.scan
                and not self.busy
                and not self.open_jobs()
                and not self.device_intent
                and not self.fork_request
                and not self.location
                and not self.road_holds
                and not self.barriers
                and not self.barrier_pending
                and not self.closures
                and not self.deferred_path
                and not self.controls['zones']
                and not self.controls['chargers']
            )
            return dict(
                **self.map_state(),
                profile='rk',
                vehicles=units,
                vehicle=next(iter(units.values())),
                roster=self.roster_view(),
                preview=self.cfg.get('scan_preview', self.lab),
                point_types={p['instanceName']: p['className'] for p in self.doc['advancedPointList']}
                if self.mid
                else {},
                simulated=self.simulated,
                deployment=self.deployment_view(),
                writable=self.writable,
                motion=self.motion,
                scan=self.scan,
                fork_request=self.fork_request,
                location_pending=self.location,
                device_intent=self.device_intent,
                user_obstacles=self.obstacle_view(units),
                closed_paths=self.closures,
                path_pending=self.closure_pending,
                deferred_path=self.deferred_path,
                path_names=list(self.edge_names) if self.mid and self.routing_graph() else [],
                intake=dict(csv=True, save_execute=True, automatic_exit=workshop_enabled(self)),
                workshop=(dict(stock=self.workshop_stock(), stations=self.cfg['zoning']['stations'],
                               cars={n: self.cfg['zoning']['stations'][h][0]
                                     for n,h in self.cfg['zoning']['homes'].items()},
                               headings=self.cfg['zoning'].get('headings',{}),homes=self.cfg['zoning']['homes']) if self.cfg.get('zoning') and self.mid else None),
                tasks=[public_order(j) for j in jobs],
                stations=list(self.geometry['stations']) if self.mid else [],
                capabilities=dict(
                    apply_map=bool(can),
                    apply_map_reason=''
                    if can
                    else '单车调试仅建图，应用分色地图请使用已核准车队'
                    if self.scope == 'survey'
                    else '请先核实当前图版并具名解除动态障碍物'
                    if self.barriers or self.barrier_pending
                    else '请检查控制权限、扫图和未结任务',
                ),
                hold=self.location['vehicle'] + ' 定位未决，请在原车复核' if self.location else self.hold,
                energy_wait=self.energy_wait,
                error=self.error,
                cycles=self.cycles,
                policy=self.policy_view(),
                traffic=self.traffic_view(),
                road_holds=dict(self.road_holds),
            )

    def health(self):
        with self.status_view():
            try:
                self.db.execute("SELECT 1 FROM rk_jobs WHERE state='sending' LIMIT 1").fetchone()
            except sqlite3.Error:
                return dict(ready=False, dispatch_ready=False, error='运行库读取失败')
            live = self.worker.is_alive() and not self.error
            online = sum(u.public()['online'] for u in self.units.values())
            try:
                eligible = self.occupancy(self.open_jobs())[0] if self.motion and self.mid else {}
            except (ValueError, OSError, KeyError, TypeError):
                eligible = {}
            return dict(
                ready=bool(live),
                eligible=len(eligible),
                online=online,
                total=len(self.roster),
                error=self.error,
                dispatch_ready=bool(
                    live
                    and eligible
                    and self.motion
                    and self.mid
                    and not self.pending
                    and not self.scan
                    and not self.fork_request
                    and not self.location
                    and not self.device_intent
                    and not self.barrier_pending
                    and not self.closure_pending
                    and not self.hold
                    and online == len(self.units)
                ),
            )
