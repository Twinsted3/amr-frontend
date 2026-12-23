"""Routing on the active SMAP. Occupancy is reconstructed only from persisted, granted edges."""
import heapq
import math
from field.robokit_evidence import require
from field.robokit_lane import certified_lanes,corridor
from field import robokit_forks as forks


# Approved stop lines on the garage side of each merge. These are
# handover points for approach permits, never final parking destinations.
WORK_APPROACH = frozenset({'YOUT', 'GEXT', 'BL0', 'BF0', 'BL1', 'BL2', 'BL3',
                          'YL0','YL1','YL2','GL0','GL1','GL2'})


class CellMask(frozenset):
    """Immutable raster. Strict rectangle separation is sufficient, never necessary."""

    __slots__ = ('bounds',)

    def __new__(cls, cells=()):
        mask = super().__new__(cls, cells)
        if mask:
            xs, ys = zip(*mask)
            mask.bounds = (min(xs), max(xs), min(ys), max(ys))
        else:
            mask.bounds = None
        return mask

    @classmethod
    def combine(cls, parts):
        nonempty = [part for part in parts if part]
        if not nonempty:
            return cls()
        if not all(isinstance(a, cls) for a in nonempty):
            return cls(set().union(*nonempty))
        if len(nonempty) == 1:
            return nonempty[0]
        obj = frozenset.__new__(cls, frozenset().union(*nonempty))
        left, right, bottom, top = zip(*(v.bounds for v in nonempty))
        obj.bounds = (min(left), max(right), min(bottom), max(top))
        return obj

    def isdisjoint(self, other):
        if type(other) is CellMask and self.bounds and other.bounds:
            l, r, b, t = self.bounds
            x, y, u, v = other.bounds
            if r < x or y < l or t < u or v < b:
                return True
        return super().isdisjoint(other)


class Roads:
    MAX_HELD_CELLS = 450_000

    def __init__(self, geo, doc, raster):
        self.raster = raster
        self.lanes=certified_lanes(doc)
        self.stations = geo['stations']
        self.roles = {p['instanceName']:p.get('role') for p in doc['advancedPointList']}
        self.edges = {(e['from'], e['to']): e for e in geo['edges']}
        require(len(self.edges) == len(geo['edges']), '路线重名')
        self.outgoing = {s: [] for s in geo['stations']}
        self.forward = {s: [] for s in self.stations}
        for a, b in self.edges:
            self.outgoing[a].append(b)
            self.forward[a].append(self.edges[a, b])
        self.transit = {
            p['instanceName'] for p in doc['advancedPointList'] if p['className'] == 'LocationMark'
        }
        plugs = {p['instanceName'] for p in doc['advancedPointList'] if p['className'] == 'ChargePoint'}
        self.chargers = [(a, b) for a, b in self.edges if a in plugs and b in self.transit]
        self.zones = {}
        self.station_masks = {}
        self.routes = {}
        self.remaining = {}
        self.held_cells = 0

    def prime(self):
        # Bound the cache work for a freshly validated map. Larger maps fill on demand.
        remaining = 250000
        for a, b in self.edges:
            if remaining <= 0:
                break
            remaining -= len(self.cells(a, b))

    def cells(self, a, b):
        if (a, b) not in self.zones:
            require((a, b) in self.edges, '未决路线与车端地图不一致')
            if len(self.zones) >= 4096:
                self.zones.clear()
            if (a,b) in self.lanes:
                parts=[CellMask(corridor(self.stations[a],self.stations[b]))]
                parts.extend(self.stop_cells(p) for p in self.lanes[a,b])
                self.zones[a,b]=CellMask.combine(parts)
            else:
                self.zones[a, b] = CellMask(self.raster([self.edges[a, b]]))
        return self.zones[a, b]

    def detour_windows(self, edges, approved):
        """Only certified ordinary stops may divide an empty detour. Never cut an edge."""
        if len(edges) < 2 or not approved:
            return None
        windows, section = [], []
        for source, target in edges:
            section.append([source, target])
            if target in approved and target in self.transit:
                windows.append(section)
                section = []
        if section:
            windows.append(section)
        return windows if len(windows) > 1 else None

    def stop_cells(self, node):
        require(node in self.transit, '等位或目标点不是普通停车站')
        if node not in self.station_masks:
            if len(self.station_masks)>=512:
                self.station_masks.clear()
            self.station_masks[node]=CellMask(self.raster([{'points': [self.stations[node]]}]))
        return self.station_masks[node]

    def stall_exit(self, edges):
        # Only the single direct move out of a stall; the scheduler also
        # checks this car's home, the approved stop list and every swept area.
        if len(edges)!=1:
            return False
        a,b=edges[0]
        return (self.roles.get(a) in ('home','wait') and self.roles.get(b)=='stop'
                and self.outgoing.get(a)==[b] and (a,b) in self.edges)

    def window_cells(self, edges, destination):
        # Protect a parking place at the destination, not the roads leading to it.
        parts = [self.cells(a, b) for a, b in edges]
        if edges[-1][1] != destination:
            parts.append(self.stop_cells(destination))
        return CellMask.combine(parts)

    def window_hold(self, job):
        """Unsent windows are route proposals. Validate the current prefix and every handover."""
        plan, leg = job['windows'], job['leg']
        proofs = job.get('cleared_windows', [])
        parked = job['state'] == 'holding' or (job['state'] == 'unknown' and len(proofs) == leg + 1)
        target = job['spec']['target']
        require(
            job['kind'] in ('move', 'return') and not job.get('yield_order')
            and 2 <= len(plan) <= 64 and leg < len(plan)
            and len(job['legs']) == leg + 1 and len(proofs) == leg + int(parked)
            and len(job.get('completed_legs', [])) == leg
            and job['gate'] == plan[min(leg, len(plan) - 2)][-1][1]
            and plan[-1][-1][1] == target,
            '短段授权、任务类型或交接记录不符',
        )
        previous = job['start']
        visited = {previous}
        for i, section in enumerate(plan):
            require(section, '短段路线为空')
            for a, b in section:
                require(a == previous and b not in visited and b in self.transit and (a, b) in self.edges,
                        '短段路线不连续或已不可用')
                visited.add(b)
                previous = b
            if i <= leg:
                require(
                    section == [list(e) for e in job['legs'][i]] and previous == job['goals'][i],
                    '在途路线与分段计划不符',
                )
            if i < len(proofs):
                evidence = proofs[i]
                commands = job['completed_legs'][i] if i < leg else job['segments']
                require(
                    evidence['vehicle'] == job['vehicle'] and evidence['grant'] == job['grant']
                    and evidence['map_id'] == job['map_id'] and evidence['leg'] == i
                    and evidence['station'] == previous and evidence['stopped_ns'] > 0
                    and evidence['segments'] == [s['task_id'] for s in commands]
                    and [[s['source_id'], s['id']] for s in commands] == section,
                    '清场凭证不属于本车本段授权',
                )
        if parked:
            require(leg + 1 < len(plan) and job['progress'] == [4] * len(job['segments']), '等位终态缺失')
            return CellMask.combine([self.stop_cells(job['gate']), self.stop_cells(target)])
        return self.window_cells(plan[leg], target)

    def held(self, job):
        legs = job['legs']
        if job.get('local_standby'):
            require(
                job['kind'] == 'standby'
                and not legs
                and not job['segments']
                and job['goals'] == [job['start']]
                and job['start'] in self.transit,
                '待命授权异常',
            )
            return self.raster([{'points': [self.stations[job['start']]]}])
        require(len(legs) == len(job['goals']) and 0 <= job['leg'] < len(legs), '缺少授权路径')
        current = legs[job['leg']]
        require(
            [(s['source_id'], s['id']) for s in job['segments']] == [tuple(x) for x in current], '在车路径与持久授权冲突'
        )
        if job.get('rotation_id') and not job['leg'] and job['state']=='holding':
            proof=job.get('gate_stop') or {}
            require(proof.get('station')==job['gate']==job['goals'][0] and proof.get('ns',0)>0
                    and proof['vehicle']==job['vehicle'] and proof['grant']==job['grant']
                    and proof['map_id']==job['map_id'] and proof['ids']==[s['task_id'] for s in job['segments']]
                    and job['progress']==[4]*len(job['segments']) and proof['observed'],
                    '环内车辆未取得原出位段停车凭证')
            return self.stop_cells(job['gate'])
        if 'windows' in job:
            return self.window_hold(job)
        if job.get('state')=='holding' and job.get('gate_receipt'):
            proof=job['gate_receipt']
            node=job['gate']
            require(job['kind'] in ('move','return','standby') and self.roles.get(node)=='stop'
                    and node==proof.get('station')==job['goals'][-1]==current[-1][1]
                    and job['leg']==proof.get('leg')==len(legs)-1
                    and proof.get('vehicle')==job['vehicle'] and proof.get('grant')==job['grant']
                    and proof.get('map_id')==job['map_id'] and proof.get('ns',0)>0
                    and proof.get('run') and proof.get('observed')
                    and proof.get('ids')==[s['task_id'] for s in job['segments']]
                    and job['progress']==[4]*len(job['segments'])
                    and not any(s.get('operation') for s in job['segments'])
                    and all((a,b) in self.edges for a,b in current)
                    and current[0][0]==(job['goals'][-2] if job['leg'] else job['start'])
                    and all(a[1]==b[0] for a,b in zip(current,current[1:])),
                    '当前等候线未通过原车、原授权、逐段停车核对')
            for k in ('position','pushed'):
                xy=proof.get(k)
                require(isinstance(xy,list) and len(xy)==2 and all(type(x) in (float,int) for x in xy)
                        and math.dist(xy,self.stations[node])<=.08,'等候线实停坐标与停车点不符')
            return self.stop_cells(node)
        if job.get('approach_stop'):
            node = job['approach_stop']
            require(job['kind']=='transport' and legs[0][-1][1]==node==job['goals'][0]
                    and job['dock_steps'][0].get('motion')=='staging'
                    and (node in WORK_APPROACH or self.stall_exit(legs[0])
                         or job.get('rotation_id') and self.roles.get(node)=='stop')
                    and legs[1][0][0]==node,
                    '取货入口授权不连续')
            receipt = job.get('approach_receipt')
            if job['leg']==0:
                require(legs[0][0][0]==job['start']
                        and all(x[1]==y[0] for x,y in zip(legs[0],legs[0][1:])), '等位段不连续')
                if job.get('rotation_id'):
                    # The target is still physically occupied by another member.
                    # The whole verified plan is reserved against third parties
                    # in Traffic.check_cases. Only this prefix is authorized.
                    require(self.roles.get(node)=='stop' and self.roles.get(job['start'])=='wait'
                            and 1<=len(legs[0])<=2 and all(self.roles.get(b)=='stop' for a,b in legs[0]),
                            '共同出位只能经车位出口到核准的空载停点')
                    if job['state']=='awaiting_road':
                        require(receipt and receipt.get('station')==node and receipt.get('grant')==job['grant']
                                and receipt.get('vehicle')==job['vehicle'] and receipt.get('map_id')==job['map_id']
                                and receipt.get('ids')==[s['task_id'] for s in job['segments']]
                                and job['progress']==[4]*len(job['segments']) and receipt.get('stopped_ns',0)>0,
                                '未核实共同出位首段终态')
                        return self.stop_cells(node)
                    return CellMask.combine(self.cells(a,b) for a,b in legs[0])
                if job['state']=='awaiting_road':
                    return CellMask.combine([self.stop_cells(node), self.stop_cells(job['goals'][-1])])
                return self.window_cells(legs[0],job['goals'][-1])
            require(receipt and receipt['grant']==job['grant'] and receipt['vehicle']==job['vehicle']
                    and receipt['map_id']==job['map_id'] and receipt['station']==node
                    and receipt['ids']==[s['task_id'] for s in job['completed_legs'][0]]
                    and receipt['released_ns']>=receipt['stopped_ns']>0,
                    '未核实取货入口停稳或再次放行')
        path = []
        # A previous leg is retired only after stop, terminal and action checks.
        previous = job['start'] if job['leg'] == 0 else job['goals'][job['leg'] - 1]
        for index in range(job['leg'], len(legs)):
            require(legs[index], '空授权段')
            if forks.retract_at(job, index):
                require(
                    [tuple(edge) for edge in legs[index]] == [(forks.SELF, forks.SELF)]
                    and job['goals'][index] == previous,
                    '原地收回授权不一致',
                )
                continue
            for a, b in legs[index]:
                require(a == previous, '持久授权不连续')
                path.append((a, b))
                previous = b
            require(previous == job['goals'][index], '授权目标冲突')
        if job.get('charge_entry') is not None:
            path = self.docked_path(job)
        pair=job.get('bay_pair')
        pending_exit=False
        if pair:
            require(job['kind']=='transport' and job.get('auto_park') and len(legs)>=6
                    and pair['job']==job['id'] and pair['grant']==job['grant'] and pair['map_id']==job['map_id']
                    and pair['vehicle']==job['vehicle'] and pair['other_car']!=job['vehicle']
                    and pair['station']==job['goals'][-3] and pair['turn']==job['goals'][-2]
                    and pair['park']==job['goals'][-1] and pair['path']==[list(e) for e in legs[-1]]
                    and self.roles[pair['station']]=='work' and self.roles[pair['turn']]=='turn'
                    and self.roles[pair['park']] in ('home','wait')
                    and job['dock_steps'][-3]['stage']=='dropoff' and job['dock_steps'][-2]['motion']=='egress',
                    '并行作业的原车、图版、工位或保留出口不一致')
            if pair.get('released_ns'):
                stop=job.get('bay_stop') or {}
                require(job['leg']>=len(legs)-2 and pair['released_ns']>=stop.get('ns',0)>=pair['paired_ns']>0
                        and stop.get('station')==pair['station'] and stop.get('map_id')==pair['map_id']
                        and stop.get('vehicle')==pair['vehicle'] and stop.get('grant')==pair['grant']
                        and stop.get('ids')==[s['task_id'] for s in job['completed_legs'][len(legs)-3]],
                        '并行作业驶离前缺少卸货与出口复核记录')
            else:
                require(job['leg']<=len(legs)-3,'出口尚未获准，不得离开作业位')
                path=path[:-len(legs[-1])]
                pending_exit=True
        receipt=job.get('rearmost')
        if receipt:
            n=receipt['count']
            segments=job['segments']
            require(job['kind'] in ('move','transport','standby','return')
                    and receipt['vehicle']==job['vehicle'] and receipt['grant']==job['grant']
                    and receipt['map_id']==job['map_id'] and receipt['leg']==job['leg']
                    and type(n) is int and 0<n<len(current)-1 and job['progress'][:n+1]==[4]*(n+1)
                    and receipt['last']==segments[n-1]['task_id']
                    and receipt['buffer']==segments[n]['task_id']
                    and receipt['active'] in [s['task_id'] for s in segments[n+1:]]
                    and receipt['ns']>0 and receipt['push'],
                    '车后释放记录不属于当前车辆、本腿或原授权')
            protected={s for edge in path[:n] for s in edge if self.roles.get(s) in ('shared','turn','work','store','plug')}
            if protected:
                custody=job.get('custody',{})
                require(receipt.get('reserved_boundary')==sorted(protected)
                        and all(self.roles[s] in ('shared','turn') for s in protected)
                        and job['kind']=='transport' and job['leg']==len(legs)-1
                        and job.get('dock_steps') and job['dock_steps'][-1]['stage']=='exit'
                        and custody.get('state')=='at_station' and custody.get('grant')==job['grant']
                        and custody.get('cleared')==current[0][0] and custody.get('cleared_ns',0)>0,
                        '工位或借道尚无完整的清场凭证')
                remaining=CellMask.combine(self.cells(a,b) for a,b in path[n:])
                for point in ('position','pushed_pose'):
                    xy=receipt.get(point)
                    require(isinstance(xy,(tuple,list)) and len(xy)==2 and all(isinstance(v,(float,int)) and math.isfinite(v) for v in xy)
                            and (round(xy[0]*2),round(xy[1]*2)) in remaining
                            and all(math.dist(xy,self.stations[node])>=6.25 and remaining.isdisjoint(self.stop_cells(node))
                                    for node in protected), '转向点或借道未核实车尾已离开')
            if job.get('yield_order'):
                # A cycle plan cannot borrow the certificate from a
                # one-truck idle relocation. Both positions must remain
                # inside the original unretired envelope on restoration.
                points = (receipt.get('position'),receipt.get('pushed_pose'))
                retained=CellMask.combine(self.cells(a,b) for a,b in path[n:])
                require(
                    receipt.get('vacancy') == job['yield_order'] and job['kind']=='move'
                    and job['leg']==0 and len(legs)==1 and not protected
                    and type(receipt.get('fork_kg')) in (int,float) and receipt['fork_kg']==0
                    and not any(q.get('operation') for q in segments)
                    and all(isinstance(pt,(list,tuple)) and len(pt)==2
                            and all(type(v) in (float,int) and math.isfinite(v) for v in pt)
                            and (round(pt[0]*2),round(pt[1]*2)) in retained for pt in points)
                    and math.dist(*points)<=0.4, '单车腾位后方清场凭证不一致')
            path=path[n:]
        # The cache is local to an immutable map and closure revision.
        # Always check the active task, continuity and targets above before using it.
        key = tuple(path)
        base = self.remaining.get(key)
        if base is None:
            base = CellMask.combine(self.cells(a, b) for a, b in key)
            if self.held_cells + len(base) > self.MAX_HELD_CELLS or len(self.remaining) >= 512:
                self.remaining.clear()
                self.held_cells = 0
            if len(base) <= self.MAX_HELD_CELLS:
                self.held_cells += len(base)
                self.remaining[key] = base
        if pending_exit:
            base=CellMask.combine((base,self.stop_cells(pair['park'])))
        if forks.options(job):
            return CellMask.combine([base, *forks.margins(job, job['leg'], self.stations)])
        return base

    def docked_path(self, job):
        # Rebuild from the original grant. A retained receipt cannot change the
        # plug, trim a different task, or expose the last edge before departure.
        entry = job['charge_entry']
        require(
            isinstance(entry, dict)
            and job['kind'] == 'charge'
            and len(job['legs']) == 2
            and len(job['legs'][0]) > 1
            and job.get('contact_run')
            and entry.get('run') == job['contact_run']
            and job['initial_soc'] < job['rise_soc'] <= 1
            and job['contact_ns'] <= job['power_rise_ns'] <= entry.get('verified_ns', 0)
            and entry.get('grant') == job['grant']
            and entry.get('map_id') == job['map_id']
            and entry.get('vehicle') == job['vehicle']
            and entry.get('plug') == job['goals'][0] == job['spec']['target'],
            '充电进桩清场凭证与授权或实际补能不符',
        )
        inbound, departure = job['legs']
        if job['leg'] == 0:
            require(
                job.get('power') in ('starting', 'stopping') and job['progress'] == [4] * len(inbound),
                '进桩段未完成',
            )
            completed = job['segments']
        else:
            require(not job.get('power') and len(job.get('completed_legs', [])) == 1, '缺少进桩终态')
            completed = job['completed_legs'][0]
        require(
            entry.get('segments') == [s['task_id'] for s in completed]
            and [(s['source_id'], s['id']) for s in completed] == [tuple(edge) for edge in inbound]
            and entry.get('last_edge') == list(inbound[-1])
            and entry.get('exit_route') == [list(edge) for edge in departure]
            and all(tuple(edge) in self.edges for edge in inbound),
            '进桩历史或离桩路径与清场凭证不符',
        )
        return [tuple(inbound[-1]), *(tuple(edge) for edge in departure)]

    def approach(self, edges, stops, areas, vehicle):
        # Occupancy is fixed for this search. A prefix is clear iff every edge is clear.
        parts = []
        stop = 0
        for a, b in edges[:-1]:
            claim = self.cells(a, b)
            if any(n != vehicle and not claim.isdisjoint(zone) for n, zone in areas.items()):
                break
            parts.append(claim)
            if b in stops and b in self.transit:
                stop = len(parts)
        if not stop:
            return None
        return [edges[:stop]], CellMask.combine(parts[:stop])

    def alternative(self, start, end, areas, vehicle):
        """Search only free directed edges. Never truncate or replace an in-flight list."""
        # Avoid an O(edges * fleet) loop. Union exactly the same foreign
        # claims, including virtual zone/case/obstacle entries, once per search.
        foreign=frozenset().union(*(v for n,v in areas.items() if n!=vehicle))
        distances = {start: 0.0}
        prev = {}
        todo = [(0.0, start)]
        while todo:
            cost, a = heapq.heappop(todo)
            if cost != distances[a]:
                continue
            if a == end:
                edges = []
                area = []
                while a != start:
                    b = a
                    a = prev[b]
                    area.append(self.cells(a, b))
                    edges.append((a, b))
                if 0 < len(edges) <= 64:
                    return [edges[::-1]], CellMask.combine(area), cost
                return None
            for b in self.outgoing[a]:
                if b not in self.transit:
                    continue
                alt = cost + self.edges[a, b]['length']
                if alt >= distances.get(b, math.inf):
                    continue
                claim = self.cells(a, b)
                if not claim.isdisjoint(foreign):
                    continue
                distances[b] = alt
                prev[b] = a
                heapq.heappush(todo, (alt, b))
        return None


class RoadOperations:
    """3059 is a per-controller change. Freeze admissions until every readback agrees."""

    def routing_graph(self):
        key = self.mid, tuple(self.closures), self.reference
        if getattr(self, 'route_key', None) != key:
            names = {}
            edges = []
            ordinary = {
                p['instanceName'] for p in self.doc['advancedPointList'] if p['className'] == 'LocationMark'
            }
            for raw, edge in zip(self.doc['advancedCurveList'], self.geometry['edges']):
                if self.reference and not {edge['from'], edge['to']} <= ordinary:
                    continue
                name = raw.get('instanceName') or edge['from'] + '-' + edge['to']
                require(isinstance(name, str) and name and name not in names, '路线标识缺失或重名')
                names[name] = (edge['from'], edge['to'])
                if name not in self.closures:
                    edges.append(edge)
            require(set(self.closures) <= set(names), '禁用线路不属于当前地图')
            self.edge_names = names
            self.routing = dict(self.geometry, edges=edges)
            self.route_key = key
        return self.routing

    @staticmethod
    def disabled_paths(unit):
        result = unit.wire.call(3059, ['getDisablePath'])
        if result == 'No disabled path.':
            return set()
        require(
            isinstance(result, list)
            and all(isinstance(x, str) and x for x in result)
            and len(result) == len(set(result)),
            '控制器未返回有效禁行表',
        )
        return set(result)

    def verify_roads(self, u):
        if 'routes' in u.caps.interfaces:
            require(self.disabled_paths(u) == set(self.closures), '控制器禁行表与本地图版不符')
        else:
            require(not self.closures, '无法核实已关闭线路')

    def change_path(self, body):
        from field.robokit_devices import firmware

        require(
            self.mid
            and type(body.get('map_id')) is int
            and body.get('map_id') == self.mid
            and body.get('confirm') is True
            and not self.pending
            and not self.scan
            and not self.fork_request
            and not self.device_intent,
            '切换路线须核对图版和调试状态',
        )
        require(
            len(self.units) == len(self.roster)
            and all(
                'routes' in u.caps.interfaces and self.supports('closures', u.name)
                for u in self.units.values()
            ),
            '未核准全车队线路切换',
        )
        require(not any(case['phase'] == 'rotating' for case in self.cases.values()), '等待让行计划结束后再切换道路')
        require(not self.road_holds, '仍有未核实的路中停车')
        self.routing_graph()
        name = body.get('path')
        require(isinstance(name, str) and name in self.edge_names, '线路不属于当前图版')
        if body['operation'] == 'cancel_path_request':
            require(self.deferred_path.get('path') == name and not self.closure_pending, '仅可撤销尚未向车端写入的原路线请求')
            self.persist(rk_deferred_path={})
            self.deferred_path = {}
            self.event('*', 'path-withdrawn', name)
            self.arrival.set()
            return dict(detail='已撤销尚未发出的切换请求')
        disable = body['operation'] == 'close_path'
        change = {'map_id': self.mid, 'path': name, 'disabled': disable}
        require(not self.closure_pending or self.closure_pending == change, '请先核对未完成的线路切换')
        require(not self.deferred_path or self.deferred_path == change, '仅允许一项待清场路线切换')
        before = set(self.closures)
        after = before | {name} if disable else before - {name}
        require(before != after, '线路已是该状态')
        active = [j for j in self.open_jobs() if j.get('vehicle')]
        if active or self.busy:
            require(
                body.get('defer') is True
                and not self.closure_pending
                # A pending closure suppresses new grants. Vehicles waiting
                # for a second section or an exit would never clear the route.
                and not any(j.get('gate') or j.get('approach_stop') or j.get('bay_pair') for j in active),
                '请等待既有授权清场，禁止改写在途路线',
            )
            self.persist(rk_deferred_path=change)
            self.deferred_path = change
            self.event('*', 'path-request', change)
            return dict(detail='保留在途授权，暂停新派单。清场后再同步车端禁行表。', deferred=change)
        self.persist(rk_path_pending=change, rk_deferred_path={})
        self.deferred_path = {}
        self.closure_pending = change
        self.event('*', 'path-intent', change)
        for u in self.units.values():
            with u.serial:
                p = u.guard(permit=False)
                self.verify_map(u, p)
                require(firmware(u.info['version']) >= (3, 4, 6, 13), '3059 版本不适用')
                actual = self.disabled_paths(u)
                # A previous reply may have been lost. Never re-send to a peer that already changed.
                require(actual in (before, after), '控制器存在未知封路，保留冻结')
                if actual != after:
                    response = u.wire.call(3059, {'disablePath' if disable else 'enablePath': {'id': name}})
                    require(response is True or response == 'True', '未确认切换应答')
                require(self.disabled_paths(u) == after, '线路切换回读不一致')
                require(u.owned(u.wire.call(1060)), '线路切换期间失权')
                self.event(u.name, 'path-verified', change)
        self.persist(rk_closures=sorted(after), rk_path_pending={})
        self.closures = sorted(after)
        self.closure_pending = {}
        self.cache.clear()
        self.road_map = self.graph_id = None
        self.arrival.set()
        return {'closed': self.closures, 'verified': sorted(self.units)}
