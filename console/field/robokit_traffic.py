"""Map-bound capacity limits, independent conflict records and verified vacancy rotations."""
import json
import time
import uuid

from warehouse_sim.traffic_policy import capacity_blockers, passage_blockers, wait_cycles
from warehouse_sim.cycle_recovery import CycleVehicle, ring_order
from field.robokit_deployment import soc_limits, workshop_enabled
from field.robokit_orders import EMPTY, timestamp
from field.robokit_cargo import selected_vehicle
from field.robokit_evidence import require


def key():
    return uuid.uuid4().hex


class Traffic:
    def load_traffic(self):
        with self.dispatch.lock, self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS rk_wait_cases(
                    id TEXT PRIMARY KEY,phase TEXT NOT NULL,body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rk_conflicts(
                    id TEXT PRIMARY KEY,job TEXT NOT NULL,first_seen INTEGER NOT NULL,body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS rk_inc_job ON rk_conflicts(job);
            """
            )
            self.cases = {
                i: json.loads(body)
                for i, body in self.db.execute(
                    "SELECT id,body FROM rk_wait_cases WHERE phase IN ('protected','rotating')"
                )
            }
            self.controls = self.dispatch.state().get(
                'rk_controls', dict(map_id=self.mid, revision=1, zones={}, chargers={})
            )
            require(
                self.controls['map_id'] == self.mid
                or not (self.controls['zones'] or self.controls['chargers']),
                '限流或桩位配置与生效图版不符',
            )
            self.conflicts = {}
            self.gate_conflicts = {}
            for k, state, body in self.db.execute(
                """
                SELECT j.id,j.state,c.body FROM rk_jobs j INNER JOIN rk_conflicts c ON j.id=c.job
                WHERE j.state IN ('queued','holding') ORDER BY c.rowid"""
            ):
                saved = json.loads(body)
                if saved.get('phase') == 'held_destination':
                    if state == 'holding':
                        self.gate_conflicts[saved['authority'], saved['gate'], saved['owner']] = saved
                elif state == 'queued' and 'decided_ns' not in saved and not saved.get('retired'):
                    self.conflicts[k] = saved
        self.reservations = {}
        self.cycle_next = {}
        self.deferred_conflicts = {}
        self.recheck = {}

    def traffic_view(self):
        return dict(
            **self.controls,
            cases=list(self.cases.values()),
            editable=self.motion and all(self.supports('closures', n) for n in self.roster)
        )

    def set_control(self, body):
        require(
            self.can_run()
            and self.traffic_view()['editable']
            and body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == self.mid
            and type(body.get('revision')) is int
            and body['revision'] == self.controls['revision'],
            '请核实权限、限流修订号和地图版本',
        )
        jobs = self.open_jobs()
        require(
            not self.busy and not any(c['phase'] == 'rotating' for c in self.cases.values()),
            '请等待正在签发的授权或让行计划结束',
        )
        new = dict(
            map_id=self.mid,
            revision=self.controls['revision'] + 1,
            zones=self.controls['zones'].copy(),
            chargers=self.controls['chargers'].copy(),
        )
        if body['operation'] == 'set_traffic_zone':
            name, stations, limit = body.get('zone'), body.get('stations'), body.get('capacity')
            require(not any(j.get('vehicle') for j in jobs), '已有路权，不能变更区域容量')
            require(
                isinstance(name, str)
                and name.strip() == name
                and 1 <= len(name) <= 64
                and all(ord(c) >= 32 for c in name),
                '区域名称无效',
            )
            if stations == []:
                require(name in new['zones'], '区域未配置')
                del new['zones'][name]
            else:
                require(
                    isinstance(stations, list)
                    and 1 <= len(stations) <= 200
                    and all(isinstance(s, str) and s in self.geometry['stations'] for s in stations)
                    and len(stations) == len(set(stations))
                    and type(limit) is int
                    and 1 <= limit <= len(self.units)
                    and (name in new['zones'] or len(new['zones']) < 64),
                    '限流区站点或容量无效',
                )
                _, areas = self.occupancy(jobs)
                anchors = self.anchors(stations)
                require(sum(not a.isdisjoint(anchors) for a in areas.values()) <= limit, '现有停车占用已超过拟设容量')
                new['zones'][name] = dict(stations=stations, capacity=limit)
            subject = name
        else:
            station = body.get('charger')
            reason = body.get('reason')
            require(
                isinstance(station, str)
                and station in {x for x, _ in self.roads().chargers}
                and type(body.get('available')) is bool
                and isinstance(reason, str)
                and 1 <= len(reason.strip()) <= 160,
                '请指定充电桩、状态与核实原因',
            )
            require(not any(j.get('vehicle') and station in j['goals'] for j in jobs), '该桩存在未结授权，请先核实停止供电及清场')
            if body['available']:
                require(station in new['chargers'], '该桩尚未隔离')
                del new['chargers'][station]
            else:
                new['chargers'][station] = dict(reason=reason.strip(), at=timestamp())
            subject = station
        with self.dispatch.lock, self.db:
            state = self.dispatch.state()
            state['rk_controls'] = new
            self.dispatch.store_state(state)
            self.db.execute(
                'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
                (timestamp(), '*', '', body['operation'], json.dumps(body, ensure_ascii=False)[:512]),
            )
        self.controls = new
        self.arrival.set()
        return dict(traffic=self.traffic_view(), detail=subject + ' 管制设置已更新')

    def anchors(self, stations):
        return {(round(x / 0.5), round(y / 0.5)) for x, y in (self.geometry['stations'][s] for s in stations)}

    def limits(self, name, areas):
        for region in self.controls['zones'].values():
            cells = self.anchors(region['stations'])
            users = {n for n, area in areas.items() if not area.isdisjoint(cells)}
            blockers = capacity_blockers(users, region['capacity'], name)
            if blockers:
                yield cells, users, region['capacity']

    def blocking(self, name, claim, areas, *, include_cases=True):
        limits = (
            [
                (users, limit)
                for anchors, users, limit in self.limits(name, areas)
                if not anchors.isdisjoint(claim)
            ]
            if self.controls['zones']
            else ()
        )
        blockers = passage_blockers(name, claim, areas.items(), limits)
        if self.barrier_cells and not self.barrier_cells.isdisjoint(claim):
            blockers.add(self.barrier_label)
        if include_cases:
            for case_id, reserved in self.reservations.items():
                if name not in self.cases[case_id]['members'] and not reserved.isdisjoint(claim):
                    blockers.update(self.cases[case_id]['members'])
        return sorted(blockers)

    def routing_exclusions(self, name, areas):
        if not self.controls['zones'] and not self.reservations and not self.barrier_cells:
            return areas
        result = dict(areas)
        if self.barrier_cells:
            result['obstacles', 0] = self.barrier_cells
        # Virtual exclusions are used only in path search, never as controller names.
        for i, (anchors, _, _) in enumerate(self.limits(name, areas)):
            result['capacity', i] = anchors
        for case_id, reserved in self.reservations.items():
            if name not in self.cases[case_id]['members']:
                result['case', case_id] = reserved
        return result

    def record_conflict(self, j, name, blockers, via):
        if j['id'] not in self.conflicts:
            stamp = time.perf_counter_ns()
            item = dict(
                id=key(),
                run=self.run_id,
                detected_ns=getattr(self, 'projected_pairs', {}).get(j['id'], stamp),
                confirmed_ns=stamp,
                map_id=self.mid,
                job=j['id'],
                blockers=blockers,
                candidate=name,
                via=via,
            )
            self.conflicts[j['id']] = item
            self.deferred_conflicts[item['id']] = item

    def write_pending_conflicts(self):
        # The caller owns the transaction. For joint departures, the chosen
        # action, case and movement intents must either all commit or all roll back.
        if not self.deferred_conflicts:
            return
        self.db.executemany(
            'INSERT INTO rk_conflicts(id,job,first_seen,body) VALUES(?,?,?,?) '
            'ON CONFLICT(id) DO UPDATE SET body=excluded.body',
            [
                (c['id'], c['job'], c['detected_ns'], json.dumps(c))
                for c in self.deferred_conflicts.values()
            ],
        )

    def flush_conflicts(self):
        if not self.deferred_conflicts:
            return
        with self.dispatch.lock, self.db:
            self.write_pending_conflicts()
        self.deferred_conflicts.clear()

    def save_case(self, c, phase, reason):
        if c.get('phase') == phase and c.get('reason') == reason:
            return
        item = dict(c, phase=phase, reason=reason, last_ns=time.perf_counter_ns())
        with self.dispatch.lock, self.db:
            self.write_case(item)
        c.update(item)
        if phase in ('rotating', 'protected'):
            self.cases[c['id']] = c
        else:
            self.cases.pop(c['id'], None)
            self.recheck.pop(c['id'], None)

    def write_case(self, item):
        self.db.execute(
            'INSERT INTO rk_wait_cases(id,phase,body) VALUES (?,?,?) '
            'ON CONFLICT(id) DO UPDATE SET phase=excluded.phase,body=excluded.body',
            (item['id'], item['phase'], json.dumps(item)),
        )
        self.db.execute(
            'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
            (
                timestamp(),
                ','.join(item['members']),
                '',
                'cycle-' + item['phase'],
                (item['id'] + ' ' + item['reason'])[:512],
            ),
        )

    def check_cases(self, jobs):
        self.reservations = {}
        self.cycle_next = {}
        if not self.cases:
            return
        open_by_id = {j['id']: j for j in jobs}
        for item in list(self.cases.values()):
            order = item.get('sequence') or list(item['jobs'].values())
            active = None
            issue = None
            for job_id in order:
                row = open_by_id.get(job_id)
                if row:
                    if active is None:
                        active = job_id
                    if row['map_id'] != item['map_id'] or row['spec'] != item['specs'][job_id]:
                        issue = '参与单据或图版已变更'
                        break
                else:
                    with self.dispatch.lock:
                        saved = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (job_id,)).fetchone()
                    require(saved, '等待环原始任务缺失')
                    terminal = json.loads(saved[0])
                    if terminal['state'] != 'succeeded':
                        issue = '有任务被取消或未成功，结束旧计划并重新审核其余授权'
                        break
            if issue:
                for identity in item.get('yield_jobs',[item.get('yield_job')]):
                    extra = open_by_id.get(identity)
                    if extra and extra['state'] == 'queued':
                        self.save(extra, 'cancelled', '等待环发生变化，撤销未下发的让行单', end=timestamp())
                self.save_case(item, 'interrupted', issue)
                continue
            if not active:
                self.save_case(item, 'resolved', '所有原业务与让行任务均已核实完成')
                continue
            if item['phase'] == 'rotating' and item.get('kind')!='gate_detour':
                area = set()
                for step in item['plan']:
                    for a, b in step['edges']:
                        area.update(self.roads().cells(a, b))
                # Only the single vehicle's already certified, driven
                # prefix may leave its reservation. Every multi-truck plan
                # keeps its complete mask until the case is resolved.
                row = open_by_id[active]
                receipt = row.get('rearmost') or {}
                if (item.get('kind') == 'idle_release' and receipt.get('vacancy') == item['id']
                        and self.single_return(row)):
                    kept = self.roads().held(row)
                    require(kept and kept.issubset(area), '回库尾部占用不在原腾位范围内')
                    area = kept
                self.reservations[item['id']] = area
                for n in item['members']:
                    self.cycle_next[n] = active

    def park_area(self, node):
        return self.roads().raster([dict(points=[self.geometry['stations'][node]])])

    def rotation(self, item, by_id, idle, areas, waits):
        members = item['members']
        if self.cfg.get('zoning'):
            from field.robokit_rotation import vacancy_search
            return vacancy_search(self,item,by_id,idle,areas)
        if any(n not in idle or not self.supports('yield', n) or n in self.cycle_next for n in members):
            return None, '车辆未停稳、无让行权限或已有活动让行'
        bays = [node for node in self.cfg.get('yield_stations', []) if node in self.roads().transit]
        if not bays:
            return None, '没有已指定且有效的让行站'
        vehicles = []
        for name in members:
            job = by_id[item['jobs'][name]]
            if (
                job['state'] != 'queued'
                or job['kind'] not in EMPTY
                or job.get('yield_order')
                or job['spec'].get('robot') != name
                or len(job['goals']) != 1
            ):
                return None, '只自动处理已停在普通站且无执行段的指定空载任务'
            node = idle[name]['current_station']
            if node not in self.roads().transit:
                return None, '当前位置不允许空载让行'
            vehicles.append(
                CycleVehicle(
                    name,
                    node,
                    job['goals'][0],
                    None,
                    frozenset(areas[name]),
                    tuple(self.geometry['stations'][node]),
                )
            )
        order = ring_order(vehicles, waits)
        if not order:
            return None, '等待关系含多个依赖，未证明单个让行站可解'
        deadline = time.monotonic() + 0.05
        for i, first in enumerate(order):
            sequence = order[i:] + order[:i]
            for bay in bays:
                if time.monotonic() > deadline:
                    return None, '本轮搜索到时，保持停车，下轮可重查'
                if any(bay in (v.start, v.goal) for v in order):
                    continue
                plan = []
                positions = {v.name: v.start for v in order}
                footprints = dict(areas)
                costs = {v.name: 0.0 for v in order}
                moves = [(first, bay)] + [(v, v.goal) for v in sequence[1:]] + [(first, first.goal)]
                for vehicle, target in moves:
                    n = vehicle.name
                    try:
                        legs, cells, meters = self.route(positions[n], [target])
                    except ValueError:
                        break
                    costs[n] += meters * max(0.0005, self.performance[n].get('empty_soc_per_m', 0.0005))
                    if self.blocking(n, cells, footprints) or idle[n]['battery_level'] < soc_limits(self).work_reserve + costs[n]:
                        break
                    plan.append(
                        dict(
                            vehicle=n, start=positions[n], target=target, edges=legs[0], total_debit=costs[n]
                        )
                    )
                    positions[n] = target
                    footprints[n] = self.park_area(target)
                else:
                    return plan, '已逐段核对让行、接续、回位及占用'
        return None, '候选让行站均无完整可执行的回位过程'

    def waiting_door(self,job,name,station,risk,idle,areas,active):
        """Both marked stores share one narrow entrance. Validate the *current* obstruction."""
        if self.workshop_role(station) != 'store' or job['kind'] not in (*EMPTY,'transport'):
            return False
        actor = selected_vehicle(job) or risk.get('candidate')
        if (actor==name or actor not in idle or actor in self.busy or actor in self.cycle_next
                or job.get('exchange') or self.qualified(actor,job['spec'])
                or not self.dock_capable(actor,job)
                or not self.workshop_match(actor,station)
                or not self.stock_available(job,active)):
            return False
        start=idle[actor]['current_station']
        try:
            bound=self.workshop_job(job,actor,start)
            legs,mask,meters,plan=self.planned_route(start,bound)
            projected=self.projected(actor,dict(bound,**plan),legs,meters)
        except ValueError:
            return False
        # The caller has verified that the idle owner is not assigned,
        # booked or waiting on a grant. Never clear a car for a stale quote.
        return (
            idle[actor]['battery_level']>=soc_limits(self).work_reserve+projected[2]
            and not mask.isdisjoint(areas[name])
            and self.blocking(actor,mask,areas)==[name]
        )

    def approach_store(self, job, name, edges, blockers, areas):
        """A waiting inbound truck never acquires the active store or its exit.

        Allow only the first real link from this truck's own stall. The
        standby's complete return to its own home must remain independently
        feasible. The two marked stores share a throat but not a destination.
        """
        target = job['spec']['target']
        if (not workshop_enabled(self) or not self.cfg.get('zoning') or self.controls['zones']
                or job['kind'] not in ('move','return') or len(blockers)!=1
                or job.get('yield_order') or job.get('rotation_id') or job.get('dependency')
                or job.get('change') or job.get('cut') or not edges
                or self.workshop_role(target)!='store'):
            return
        other = blockers[0]
        leader = self.pending_release.get(other, {})
        homes = self.cfg['zoning']['homes']
        store = leader.get('spec',{}).get('target')
        roads = self.roads()
        source, node = edges[0]
        if (leader.get('state')!='standby' or leader.get('kind')!='standby'
                or leader.get('map_id') != self.mid or leader.get('vehicle')!=other
                or not leader.get('parked_at') or not leader.get('grant')
                or store==target or self.workshop_role(store)!='store'
                or other not in homes or other in self.busy or other in self.cycle_next
                or not self.supports('yield',other) or homes.get(name)!=source
                or not self.workshop_match(name,target) or edges[-1][1]!=target
                or not roads.stall_exit(edges[:1]) or node not in self.cfg['holding_stations']):
            return
        try:
            _, back, _ = self.route(store,[homes[other]])
        except ValueError:
            return
        claim = roads.cells(source,node)
        if (not back.isdisjoint(claim) or self.blocking(name,claim,areas)
                or self.blocking(other,back,areas) or self.route_area([edges]).isdisjoint(areas[other])):
            return
        return [edges[:1]], claim, dict(leader=leader['id'], grant=leader['grant'], station=store,
                                         vehicle=other, gate=node, target=target, map_id=self.mid)

    def gate_idle_risk(self, job, blockers, edges, idle):
        """One new resource conflict when an already stopped applicant needs a vacated bay.

        Its clock starts at the first verified idle obstruction, even when the
        owner's way home is not available yet. Preserve it through restarts.
        """
        if (
            not workshop_enabled(self) or not self.cfg.get('zoning') or len(blockers) != 1
            or job['state'] != 'holding' or job['kind'] not in EMPTY
            or job.get('map_id') != self.mid or not job.get('grant') or not job.get('stopped_ns')
            or not job.get('segments') or job.get('progress') != [4] * len(job['segments'])
            or any(job.get(k) for k in ('rotation_id','yield_order','change','cut','dependency','windows'))
        ):
            return
        owner = blockers[0]
        target = job['spec']['target']
        parked = idle.get(owner,{}).get('current_station')
        entry = job.get('store_approach') or {}
        door = (entry.get('station') == parked and parked and entry.get('target') == target
                and entry.get('vehicle') == owner and entry.get('map_id') == self.mid
                and self.workshop_role(parked)=='store' and self.workshop_role(target)=='store'
                and not self.route_area([edges]).isdisjoint(self.roads().stop_cells(parked)))
        if (
            not (door or target in self.cfg.get('yield_stations',()) and parked==target)
            or owner == job['vehicle'] or owner not in idle
            or owner in self.busy or owner in self.cycle_next
            or job['gate'] != job['segments'][-1]['id'] or job['gate'] != job['goals'][-1]
            or not edges or edges[0][0] != job['gate'] or edges[-1][1] != target
            or not self.workshop_match(owner, target) or not self.workshop_match(job['vehicle'],target)
        ):
            return
        token = (job['grant'], job['gate'], owner)
        known = self.gate_conflicts.get(token)
        if known:
            return known
        stamp = time.perf_counter_ns()
        risk = dict(
            id=key(), run=self.run_id, detected_ns=stamp, confirmed_ns=stamp, map_id=self.mid,
            job=job['id'], blockers=[owner], candidate=job['vehicle'], via=edges, phase='held_destination',
            owner=owner, gate=job['gate'], authority=job['grant'], target=target, stopped_ns=job['stopped_ns'],
            store=parked if door else None,
        )
        self.gate_conflicts[token] = self.deferred_conflicts[risk['id']] = risk
        return risk

    def verified_aisle_neighbour(self, name, areas):
        """Never assume a moving neighbour will have reached its gate.

        Only an acknowledged empty approach with its entire segment still
        covered is comparable to a stopped neighbour for this calculation.
        The return must be disjoint from all those cells in vacate_idle.
        """
        row = self.pending_release.get(name, {})
        if (row.get('vehicle') != name or row.get('map_id') != self.mid
                or name in self.cycle_next or name in self.busy or name not in areas):
            return False
        if row.get('state') == 'holding':
            return row.get('gate_receipt',{}).get('run') == self.run_id
        if (
            row.get('state') != 'executing' or row.get('kind') != 'move'
            or not self.ordinary_stop(row) or not row.get('grant')
            or row.get('cancel') or row.get('yield_order') or row.get('gate_detour')
            or not row.get('goals') or row['goals'][-1] != row['gate']
            or not row.get('legs') or row['leg'] != len(row['legs']) - 1
            or not row.get('wire_sends') or not row.get('segments')
            or len(row.get('progress', ())) != len(row['segments']) or 2 not in row['progress']
            or any(s.get('operation') for s in row['segments'])
        ):
            return False
        states = row['progress']
        cursor = states.index(2)
        if states != [4]*cursor+[2]+[1]*(len(states)-cursor-1):
            return False
        sent = row['wire_sends'][-1]
        edges = row['legs'][-1]
        return bool(
            sent.get('vehicle') == name and sent.get('grant') == row['grant']
            and sent.get('leg') == row['leg'] and sent.get('reply_ns')
            and sent.get('task_id') == row['segments'][0]['task_id']
            and edges and edges[-1][1] == row['gate']
            and [(q['source_id'],q['id']) for q in row['segments']] == [tuple(e) for e in edges]
            and self.route_area([edges]).issubset(areas[name])
        )

    def prepare_gate_vacancies(self, jobs, idle, areas):
        """Give a ready exit precedence over new arrivals across the same aisle.

        Only materialize a departure after the idle check and route validation.
        No projected return is added to current physical occupancy.
        """
        if not workshop_enabled(self) or not self.cfg.get('zoning'):
            return set()
        bays = set(self.cfg.get('yield_stations', ()))
        occupied = {p['current_station']:n for n,p in idle.items() if p['current_station'] in bays}
        if not occupied:
            return set()
        approved = {}
        selected = set()
        for j in self.gate_queue(jobs):
            name, target = j['vehicle'], j['spec']['target']
            if (target not in occupied or target in selected or name in self.cycle_next
                    or j.get('gate_receipt',{}).get('run')!=self.run_id
                    or j['kind'] not in EMPTY or j.get('rotation_id')):
                continue
            try:
                legs,claim,_ = self.route(j['gate'],[target])
            except ValueError:
                continue
            owner = occupied[target]
            blockers = self.blocking(name,claim,areas)
            if owner not in blockers:
                continue
            # The parked vehicle and this stopped applicant are already
            # known. Record that conflict now, even if the rest of the
            # approach has not cleared. Only a verified aisle may dispatch.
            risk = self.gate_idle_risk(j,[owner],legs[0],idle)
            if risk and len(blockers)>1:
                risk.setdefault('approach_blockers',blockers)
            if len(blockers) > 1:
                # A verified neighbour can block the *requester's* aisle while
                # leaving the idle bay user's way home completely available.
                # Check the bay as a separate resource. Never clear the aisle
                # or give the waiting vehicle a permit through that neighbour.
                if (self.controls['zones'] or self.barrier_cells or owner not in areas
                        or self.blocking(name,self.roads().stop_cells(target),areas) != [owner]):
                    continue
                if not all(self.verified_aisle_neighbour(n,areas) for n in blockers if n != owner):
                    continue
            if risk and not self.withdraw_gate(j,risk,areas,idle):
                approved[name]=dict(job=j['id'],blockers=[owner],gate_risk=risk)
                selected.add(target)
        if not approved:
            return set()
        return self.vacate_idle(jobs,idle,areas,approved,held_only=True)

    def vacate_idle(self,jobs,idle,areas,waits=None,*,held_only=False):
        """Free a requested shared pause bay. Never move active standby, pending or unknown vehicles."""
        if not self.cfg.get('zoning') or not workshop_enabled(self):
            return set()
        booked = {selected_vehicle(j) for j in jobs if j.get('state') == 'queued'}
        active = {j['id'] for j in jobs}
        result=set()
        for job in jobs:
            if job.get('yield_order') or job.get('energy') or job.get('waiting_for'):
                continue
            if job['state']=='holding':
                wait = (waits or {}).get(job['vehicle'], {})
                risk = wait.get('gate_risk')
                if (not risk or wait['job'] != job['id'] or risk['job'] != job['id']
                    or risk['authority'] != job['grant'] or risk['gate'] != job['gate']
                    or risk['candidate'] != job['vehicle'] or risk['target'] != job['spec']['target']
                    or wait['blockers'] != [risk['owner']] or job['vehicle'] in self.cycle_next):
                    continue
                candidates=wait['blockers']
            elif not held_only and job['state']=='queued' and not job.get('vehicle') and job['id'] in self.conflicts:
                risk=self.conflicts[job['id']]
                candidates=self.latest_obstructions.get(job['id'],())
            else:
                continue
            desired = job['goals'][-1] if job.get('exchange') else job['spec'].get('exit') or job['spec']['target']
            pause = desired in self.cfg.get('yield_stations',())
            for name in candidates:
                if (name not in idle or name in booked or name in self.cycle_next or name in self.busy
                        or not self.supports('yield',name)):
                    continue
                parked = idle[name]['current_station']
                if job['state']=='holding':
                    if not (pause and parked==desired or risk.get('store')==parked
                            and job.get('store_approach',{}).get('vehicle')==name):
                        continue
                elif not (pause and parked==desired) and not self.waiting_door(
                        job,name,parked,risk,idle,areas,active):
                    continue
                home=self.cfg['zoning']['homes'][name]
                try:
                    legs,mask,distance=self.route(parked,[home])
                except ValueError:
                    continue
                if self.blocking(name,mask,areas):
                    if not self.supports('detour',name) or not self.cfg.get('reroute',True):
                        continue
                    alternative=self.roads().alternative(parked,home,self.routing_exclusions(name,areas),name)
                    if not alternative:
                        continue
                    legs,mask,distance=alternative
                if self.blocking(name,mask,areas) or idle[name]['battery_level']<soc_limits(self).work_reserve+distance*max(
                        .0005,self.performance[name].get('empty_soc_per_m',.0005)):
                    continue
                order='vacate-'+key()
                req=dict(id=order,robot=name,target=home,priority=100)
                stamp=time.perf_counter_ns()
                item=dict(id=key(),kind='idle_release',phase='rotating',cause=job['id'],
                          members=[name],jobs={name:order},specs={order:req},detected_ns=stamp,
                          first_ns=risk['detected_ns'],current_blocker=name,run=self.run_id,map_id=self.mid,
                          obstruction=risk.get('id'), phase_at_detection=job['state'],
                          reason='已核实闲车停稳、空载及回库路线，为在等业务腾出共用停位或入口',
                          sequence=[order],plan=[dict(vehicle=name,start=parked,target=home,edges=legs[0])],
                          yield_job=order,yield_jobs=[order],last_ns=stamp)
                self.submit([req],self.mid,stamp,yield_plan=item)
                self.cases[item['id']]=item
                self.reservations[item['id']]=mask
                self.cycle_next[name]=order
                result.add(order)
                break
        return result

    def cycle_report(self, jobs, idle, areas, waits):
        self.flush_conflicts()
        created = set()
        active = {j['id']: j for j in jobs if j['state'] in ('queued', 'holding')}
        waits = {k: v for k, v in waits.items() if v.get('job') in active and k not in self.cycle_next}
        self.cycles = wait_cycles(waits)
        for group in self.cycles:
            mapping = {n: waits[n]['job'] for n in group}
            if len(set(mapping.values())) != len(group):
                continue
            found = next((item for item in self.cases.values() if item['jobs'] == mapping), None)
            if found is None:
                stamp = time.perf_counter_ns()
                found = dict(
                    id=key(),
                    map_id=self.mid,
                    members=group,
                    jobs=mapping,
                    specs={k: active[k]['spec'] for k in mapping.values()},
                    run=self.run_id,
                    detected_ns=stamp,
                    first_ns=min(
                        self.conflicts.get(k, {}).get('detected_ns', stamp) for k in mapping.values()
                    ),
                    blockers={n: waits[n]['blockers'] for n in group},
                )
            if self.recheck.get(found['id'], 0) > time.monotonic():
                continue
            if workshop_enabled(self) and self.cfg.get('zoning') and all(active[k]['state']=='holding' for k in mapping.values()):
                if not found.get('risk_id'):
                    name=group[0]
                    found['risk_id']=key()
                    stamp=found['first_ns']
                    self.deferred_conflicts[found['risk_id']]=dict(
                        id=found['risk_id'],run=found['run'],map_id=self.mid,job=mapping[name],candidate=name,
                        phase='held_cycle',case_id=found['id'],detected_ns=stamp,confirmed_ns=stamp,
                        blockers=waits[name]['blockers'],via=[],action='gate_detour')
                    self.flush_conflicts()
                if self.dispatch_held_cycle(found,active,idle,areas):
                    continue
            if self.split_cycle(found,active,idle,areas):
                continue
            plan, reason = self.rotation(found, active, idle, areas, waits)
            if not plan:
                self.save_case(found, 'protected', reason)
                self.recheck[found['id']] = time.monotonic() + 0.8
                for identity in mapping.values():
                    self.waiting[identity] = '互等保护 · ' + reason
                continue
            # Only the head may be granted. Materialize the full sequence
            # atomically so that a restart cannot lose the second vacancy.
            sequence, requests = [], []
            for index, step in enumerate(plan):
                if step.get('temporary',index==0):
                    request = dict(id='yield-'+key(), robot=step['vehicle'], target=step['target'], priority=100)
                    requests.append(request)
                    found['specs'][request['id']] = request
                    sequence.append(request['id'])
                else:
                    sequence.append(mapping[step['vehicle']])
            if not requests or sequence[0]!=requests[0]['id']:
                self.save_case(found,'protected','尚未确认首次腾位，禁止进入')
                continue
            job_id=sequence[0]
            found.update(phase='rotating',plan=plan,reason=reason,yield_job=job_id,
                         yield_jobs=[r['id'] for r in requests],sequence=sequence,last_ns=time.perf_counter_ns())
            self.submit(requests, self.mid, found['detected_ns'], yield_plan=found)
            self.cases[found['id']] = found
            self.reservations[found['id']] = set().union(
                *(self.roads().cells(a, b) for step in plan for a, b in step['edges'])
            )
            for name in group:
                self.cycle_next[name] = job_id
            created.add(job_id)
        return created

    def traffic_history(self):
        with self.dispatch.lock:
            return dict(
                cases=[
                    json.loads(row[0])
                    for row in self.db.execute('SELECT body FROM rk_wait_cases ORDER BY rowid DESC LIMIT 100')
                ],
                conflicts=[
                    json.loads(row[0])
                    for row in self.db.execute('SELECT body FROM rk_conflicts ORDER BY rowid DESC LIMIT 100')
                ],
            )
