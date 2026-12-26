"""Release only certified traversed prefixes and advance ordinary waiting lines."""
import math
import time
from field.robokit_deployment import soc_limits, workshop_enabled
from field.robokit_evidence import measured_position, require, load_matches
from field.robokit_policy import business_rank
from field.robokit_orders import EMPTY


class Following:

    def single_return(self, j):
        """A single idle relocation is not an interdependent cycle plan.

        Only its original empty, acknowledged route from a common bay
        directly to the owner's home may retire certified, ordinary edges.
        """
        token = j.get('yield_order')
        case = getattr(self, 'cases', {}).get(token, {})
        name = j.get('vehicle')
        if (
            not workshop_enabled(self)
            or not token
            or not name
            or j.get('kind') != 'move'
            or j.get('state') != 'executing'
            or j.get('leg') != 0
            or j.get('start') not in self.cfg.get('yield_stations', ())
            or not j.get('grant')
            or not j.get('segments')
            or not j.get('wire_sends')
            or j.get('map_id') != self.mid
            or case.get('map_id') != self.mid
            or case.get('id') != token
            or case.get('kind') != 'idle_release'
            or case.get('phase') != 'rotating'
            or case.get('current_blocker') != name
            or case.get('members') != [name]
            or case.get('jobs') != {name: j['id']}
            or case.get('sequence') != [j['id']]
            or case.get('yield_job') != j['id']
            or case.get('yield_jobs') != [j['id']]
            or case.get('specs', {}).get(j['id']) != j.get('spec')
            or len(case.get('plan', ())) != 1
            or len(j.get('legs', ())) != 1
            or any(
                j.get(k)
                for k in (
                    'gate',
                    'gate_detour',
                    'rotation_id',
                    'windows',
                    'retired',
                    'cancel',
                    'dependency',
                    'next_job',
                    'cut',
                    'change',
                    'interruption',
                    'exchange',
                )
            )
        ):
            return False
        home = self.cfg['zoning']['homes'].get(name)
        plan = case['plan'][0]
        sent = j['wire_sends'][-1]
        route = [tuple(e) for e in j['legs'][0]]
        return bool(
            home
            and home == j['spec'].get('target') == plan.get('target')
            and j.get('goals') == [home]
            and name == j['spec'].get('robot') == plan.get('vehicle')
            and plan.get('start') == j['start']
            and route
            and route[0][0] == j['start']
            and route[-1][1] == home
            and route == [tuple(e) for e in plan.get('edges', ())]
            and route == [(s['source_id'], s['id']) for s in j['segments']]
            and not any(s.get('operation') for s in j['segments'])
            and sent.get('leg') == 0
            and sent.get('grant') == j['grant']
            and sent.get('vehicle') == name
            and sent.get('task_id') == j['segments'][0]['task_id']
            and sent.get('reply_ns')
        )

    def vacancy_probe_due(self, j, p):
        """A hint to collect fresh evidence, never evidence of clearance by itself."""
        hint = j.get('vacancy_probe')
        if not hint or j['state'] != 'executing' or not p.get('create_on'):
            return False
        return (
            hint.get('run') == self.run_id
            and hint.get('grant') == j.get('grant')
            and hint.get('vehicle') == j.get('vehicle')
            and hint.get('map_id') == self.mid == j['map_id']
            and hint.get('push') != p['create_on']
            and hint.get('states') == j['progress']
            and self.single_return(j)
        )

    def update_return_tail(self, j, u, p, states, retry):
        hint = j.pop('vacancy_probe', None)
        if j['state'] == 'unknown':
            # Never retire from an unknown grant. After the first matched
            # queue report has been persisted as executing, require a new
            # push and a second complete pair of 1110 reads on that grant.
            case = getattr(self, 'cases', {}).get(j.get('yield_order'), {})
            if (
                workshop_enabled(self) and self.cfg.get('zoning') and case.get('kind') == 'idle_release'
                and 2 in states and states.index(2) - 1 > j.get('rearmost', {}).get('count', 0)
                and p.get('create_on') and load_matches(p.get('fork'))
            ):
                j['vacancy_probe'] = dict(
                    run=self.run_id, grant=j['grant'], vehicle=u.name, map_id=self.mid,
                    push=p['create_on'], states=list(states), ns=time.perf_counter_ns(),
                )
            return
        repeated = retry and states == j['progress']
        if repeated:
            require(self.single_return(j) and u.owned(u.wire.call(1060)), '回库复核时控制权不符')
            self.verify_active(u)
            require(load_matches(p.get('fork')) and load_matches(u.wire.call(1028)), '回库复核时空载不符')
        previous = j.get('rearmost')
        self.retire_driven(j, u, p, states)
        if repeated and j.get('rearmost') is not previous:
            j['rearmost']['rechecked_from'] = hint
            j['road_releases'][-1]['rechecked_from'] = hint

    def retire_driven(self, j, u, p, states):
        if (
            not self.cfg.get('zoning')
            or j['kind'] not in (*EMPTY, 'transport')
            or len(j['segments']) < 3
            or j.get('dependency')
            or (j.get('yield_order') and (not self.single_return(j) or not load_matches(p.get('fork'))))
            or j.get('windows')
            or j.get('cut')
            or j.get('exchange')
            or j.get('next_job')
            or (j.get('approach_stop') and not j['leg'])
            or 2 not in states
            or j.get('cancel')
            or j.get('change')
            or j['state'] == 'paused'
            or any(s.get('operation') for s in j['segments'])
        ):
            return
        # Keep the last *completed* edge as a buffer including its turn, and
        # all roads that the car can still reach under the current authority.
        count = states.index(2) - 1
        old = j.get('rearmost', {}).get('count', 0)
        if count <= old:
            return
        edges = j['legs'][j['leg']]
        critical = {'shared', 'work', 'turn', 'store', 'plug'}
        cleared = self.exit_cleared(j, p, edges)
        protected = set()
        for i, (a, b) in enumerate(edges[:count]):
            marks = {q for q in (a, b) if self.workshop_role(q) in critical}
            if not marks:
                continue
            if not cleared or any(self.workshop_role(q) not in ('turn', 'shared') for q in marks):
                count = i
                break
            protected.update(marks)
        if count <= old:
            return
        ids = [s['task_id'] for s in j['segments']]
        require(states[: count + 1] == [4] * (count + 1), '连续终态不足，保留前车占用')
        self.check_intent(j, j['leg'], j['segments'])
        live = u.wire.call(1004)
        # Both independently read positions must be in the retained envelope.
        # A stale push, a delayed query or a deviation never opens another cell.
        if not measured_position(live) or not measured_position(p):
            return
        retained = self.route_area([edges[count:]])
        if any((round(s['x'] * 2), round(s['y'] * 2)) not in retained for s in (p, live)):
            return
        if math.hypot(p['x'] - live['x'], p['y'] - live['y']) > 0.4:
            return
        if protected:
            # An independently cleared, empty final egress may retire a turn or
            # shared throat only after both pose observations and the entire
            # remaining sweep are outside it. Include both sides of a red link.
            for mark in protected:
                if not retained.isdisjoint(self.park_area(mark)):
                    return
                xy = self.geometry['stations'][mark]
                if any(math.dist((r['x'], r['y']), xy) < 6.25 for r in (p, live)):
                    return
        stamp = time.perf_counter_ns()
        j['rearmost'] = dict(
            grant=j['grant'],
            map_id=self.mid,
            vehicle=u.name,
            leg=j['leg'],
            count=count,
            last=ids[count - 1],
            buffer=ids[count],
            active=ids[states.index(2)],
            position=[live['x'], live['y']],
            reserved_boundary=sorted(protected),
            pushed_pose=[p['x'], p['y']],
            push=p['create_on'],
            ns=stamp,
        )
        if j.get('yield_order'):
            j['rearmost'].update(vacancy=j['yield_order'], fork_kg=p['fork']['fork_pressure_actual'])
        j.setdefault('road_releases', []).append(dict(j['rearmost']))

    @staticmethod
    def exit_cleared(j, p, edges):
        custody = j.get('custody', {})
        return bool(
            j['kind'] == 'transport'
            and j.get('dock_steps')
            and j['leg'] + 1 == len(j['legs'])
            and j['dock_steps'][-1]['stage'] == 'exit'
            and custody.get('state') == 'at_station'
            and custody.get('grant') == j.get('grant')
            and custody.get('cleared_ns')
            and custody.get('cleared') == edges[0][0]
            and load_matches(p.get('fork'))
        )

    def gate_queue(self, jobs):
        queue = [j for j in jobs if j['state'] == 'holding']
        if self.cfg.get('zoning'):
            stamp = time.time()
            # Never preempt a moving grant. Re-rank only stopped contenders,
            # preserving FIFO at equal effective priority and aging long waits.
            queue.sort(
                key=lambda j: (
                    business_rank(j, stamp, self.policy)[0][:2],
                    j.get('stopped_ns', 0),
                    j['received_ns'],
                )
            )
        return queue

    def bay_predecessors(self, jobs, queue):
        """Identify earlier users before choosing an optional second stop.

        A truck may have advanced beyond its own garage aisle without yet
        reaching the bay. It still needs the aisle to return later. Stopped
        users keep their arbitration order. Moving users keep their grant.
        """
        if not workshop_enabled(self) or not self.cfg.get('zoning') or not queue:
            return {}
        bays = set(self.cfg.get('yield_stations', ()))
        earlier, before = {}, {}
        for row in jobs:
            if row['state'] not in ('sending', 'checking', 'executing'):
                continue
            target = row['spec']['target']
            if (
                target in bays
                and row['kind'] == 'move'
                and row.get('vehicle')
                and row.get('grant')
                and row.get('map_id') == self.mid
                and not any(row.get(k) for k in ('rotation_id', 'yield_order', 'dependency', 'windows'))
                and row.get('goals')
                and row['goals'][-1] in (row.get('gate'), target)
            ):
                earlier.setdefault(target, []).append(row['vehicle'])
        for row in queue:
            target = row['spec']['target']
            if (
                target not in bays
                or row['kind'] != 'move'
                or row.get('gate_receipt', {}).get('run') != self.run_id
                or row.get('rotation_id')
                or row.get('windows')
            ):
                continue
            users = earlier.setdefault(target, [])
            before[row['vehicle']] = tuple(users)
            users.append(row['vehicle'])
        return before

    def safe_approach_stops(self, job, blockers, stops):
        """Leave each preceding user's only way into its home bay available."""
        if (
            not self.cfg.get('zoning')
            or job.get('yield_order')
            or job['spec']['target'] not in self.cfg.get('yield_stations', ())
        ):
            return stops
        homes = self.cfg['zoning']['homes']
        legal = set(stops)
        for n in blockers:
            if n not in homes or not self.workshop_match(n, job['spec']['target']):
                continue
            intended = getattr(self, 'pending_release', {}).get(n)
            if (
                intended
                and (intended['spec'].get('exit') or intended['spec']['target']) != job['spec']['target']
            ):
                continue
            try:
                # Preserve the *path* from the shared destination to the
                # preceding user's home. Its last crossing alone is insufficient.
                paths = self.route_edges(job['spec']['target'], homes[n])
            except ValueError:
                return set()
            legal.difference_update(edge['to'] for edge in paths)
        return legal

    def alternate_return(self, job, name, edges, areas, blockers):
        """Reconsider a blocked stall exit when the bay's previous user has a disjoint way home."""
        target = job['spec']['target']
        if (
            not workshop_enabled(self)
            or not self.cfg.get('zoning')
            or not self.cfg.get('reroute', True)
            or job['kind'] != 'move'
            or job.get('yield_order')
            or job.get('rotation_id')
            or len(blockers) != 1
            or len(edges) < 2
            or not self.roads().stall_exit(edges[:1])
            or target not in self.cfg.get('yield_stations', ())
            or self.controls['zones']
            or self.reservations
            or self.barrier_cells
        ):
            return
        homes = self.cfg['zoning']['homes']
        owner = blockers[0]
        leader = self.pending_release.get(owner, {})
        start, stop = edges[0]
        if (
            homes.get(name) != start
            or owner not in homes
            or owner == name
            or stop not in self.cfg['holding_stations']
            or not self.workshop_match(name, target)
            or leader.get('kind') != 'move'
            or leader['spec']['target'] != target
            or leader.get('vehicle') != owner
            or leader.get('map_id') != self.mid
            or leader.get('yield_order')
            or leader.get('dependency')
            or leader.get('rotation_id')
            or not self.supports('detour', owner)
            or not self.supports('yield', owner)
        ):
            return
        roads = self.roads()
        mask = roads.cells(start, stop)
        if self.blocking(name, mask, areas):
            return
        pending = dict(areas)
        pending[name] = mask
        alt = roads.alternative(target, homes[owner], pending, owner)
        if not alt:
            return
        route, claim, distance = alt
        soc = leader.get('selection', {}).get('chosen', {}).get('predicted_soc')
        if (
            not soc
            or soc < soc_limits(self).work_reserve + max(0.0005, self.performance[owner].get('empty_soc_per_m', 0.0005)) * distance
            or self.blocking(owner, claim, pending)
            or not all(self.workshop_match(owner, b) for a, b in route[0])
        ):
            return
        shortest = sum(e['length'] for e in self.route_edges(target, homes[owner]))
        if distance > shortest + roads.edges[start, stop]['length'] + 1e-4:
            return
        # No authority to move the other truck. The actual vacancy is
        # replanned and rechecked after it is stopped and idle.
        return (
            [edges[:1]],
            mask,
            dict(
                owner=owner,
                job=leader['id'],
                grant=leader['grant'],
                gate=stop,
                home=homes[owner],
                target=target,
                edges=route[0],
                distance=distance,
                shortest=shortest,
            ),
        )

    def withdraw_gate(self, job, risk, areas, idle):
        """Recover a stopped queue that has already closed its leader's home.

        Only retrace the last empty advance within the same aisle to a previously occupied
        approved waiting point. Prove all three paths against the current map
        before signing that first step. No later movement is authorized here.
        """
        name, gate, target = job['vehicle'], job['gate'], job['spec']['target']
        if (
            not workshop_enabled(self)
            or job['kind'] not in ('move', 'return')
            or not risk
            or job.get('windows')
            or job.get('rotation_id')
            or job.get('yield_order')
            or job.get('dependency')
            or job.get('cut')
            or job.get('change')
            or not job.get('advances')
            or job['leg'] >= 62
            or job['leg'] != len(job['advances'])
            or risk['authority'] != job['grant']
            or risk['gate'] != gate
            or risk['candidate'] != name
            or risk['target'] != target
            or any(a.get('withdraw_for') for a in job['advances'])
            or name in self.cycle_next
        ):
            return
        owner = risk['owner']
        home = self.cfg['zoning']['homes'][owner]
        roads = self.roads()
        previous = job['advances'][-1]
        back = previous['from_gate']
        if (
            owner not in idle
            or idle[owner]['current_station'] != target
            or owner in self.busy
            or owner in self.cycle_next
            or not self.supports('yield', owner)
            or previous['gate'] != gate
            or previous['grant'] != job['grant']
            or previous['map_id'] != self.mid
            or job['map_id'] != self.mid
            or previous.get('ids') != [s['task_id'] for s in job['completed_legs'][-1]]
            or job['goals'][-2:] != [back, gate]
            or back not in self.cfg['holding_stations']
            or self.workshop_role(back) != 'stop'
            or not job['segments']
            or job['progress'] != [4] * len(job['segments'])
            or any(s.get('operation') for s in job['segments'])
            or job['segments'][0]['source_id'] != back
            or job['segments'][-1]['id'] != gate
            or not self.workshop_match(name, back)
        ):
            return
        nodes = [gate] + [s['source_id'] for s in reversed(job['segments'])]
        retreat = list(zip(nodes, nodes[1:]))
        if (
            len(nodes) != len(set(nodes))
            or not all(
                n in self.cfg['holding_stations']
                and self.workshop_role(n) == 'stop'
                and self.workshop_match(name, n)
                for n in nodes
            )
            or any(a['id'] != b['source_id'] for a, b in zip(job['segments'], job['segments'][1:]))
            or any(edge not in roads.edges for edge in retreat)
        ):
            return
        claim = self.route_area([retreat])
        if self.blocking(name, claim, areas):
            return
        try:
            out, road, meters = self.route(target, [home])
            tail, path, length = self.route(back, [target])
        except ValueError:
            return
        if roads.stop_cells(gate).isdisjoint(road):
            return
        after = dict(areas)
        after[name] = roads.stop_cells(back)
        if (
            self.blocking(owner, road, after)
            or idle[owner]['battery_level']
            < soc_limits(self).work_reserve + max(0.0005, self.performance[owner].get('empty_soc_per_m', 0.0005)) * meters
        ):
            return
        after[owner] = roads.stop_cells(home)
        if self.blocking(name, path, after):
            return
        return ([retreat], claim, back), sum(roads.edges[e]['length'] for e in retreat) + length

    def bay_exit(self, j):
        """Forecast only. An actual departure always goes through vacate_idle."""
        name = j['vehicle']
        if (
            j['kind'] != 'move'
            or not name
            or name not in self.cfg['zoning']['homes']
            or j.get('yield_order')
            or j.get('rotation_id')
            or j.get('windows')
            or j.get('cancel')
            or j.get('cut')
            or j.get('dependency')
            or j.get('next_job')
            or name in self.cycle_next
            or not self.supports('yield', name)
        ):
            return
        try:
            _, mask, meters = self.path(j['spec']['target'], self.cfg['zoning']['homes'][name])
        except ValueError:
            return
        soc = j.get('selection', {}).get('chosen', {}).get('predicted_soc', 0.0)
        if soc >= soc_limits(self).work_reserve + meters * max(0.0005, self.performance[name].get('empty_soc_per_m', 0.0005)):
            return mask

    def inbound_bay_leg(self, j):
        """Verify a longer final approach before estimating the remaining crossing time."""
        tx = (j.get('wire_sends') or [{}])[-1]
        segments = j.get('segments') or []
        states = j.get('progress') or []
        return bool(
            len(states) == len(segments)
            and 2 in states
            and states == [4] * states.index(2) + [2] + [1] * (len(states) - 1 - states.index(2))
            and j.get('map_id') == self.mid
            and j.get('grant')
            and j.get('vehicle') == tx.get('vehicle')
            and tx.get('grant') == j['grant']
            and tx.get('leg') == j.get('leg')
            and tx.get('reply_ns')
            and segments
            and tx.get('task_id') == segments[0]['task_id']
            and segments[-1]['id'] == j['spec']['target']
            and all(not step.get('operation') for step in segments)
        )

    def imminent_returns(self, jobs, queue, areas):
        """Do not send a crossing approach across an available exit.

        An inbound vehicle needs an actual final approach, a competing
        follower and a free route all the way home. A forecast never
        replaces a road grant or makes an occupied cell free.
        """
        if not queue or not workshop_enabled(self) or not self.cfg.get('zoning'):
            return {}
        due = {row['spec']['target'] for row in queue if row.get('kind') in EMPTY}
        due.intersection_update(self.cfg.get('yield_stations', ()))
        if not due:
            return {}
        exits = {}
        for j in jobs:
            n = j.get('vehicle')
            target = j['spec']['target']
            states = j.get('progress') or []
            if (
                target not in due
                or not n
                or j['kind'] != 'move'
                or j['state'] != 'executing'
                or j['goals'][-1] != target
                or 2 not in states
                or (2 not in states[-2:] and not self.inbound_bay_leg(j))
            ):
                continue
            mask = self.bay_exit(j)
            if mask and not self.blocking(n, mask, areas):
                exits[n] = mask
        return exits

    def ready_exit_user(self, blockers, areas):
        """A holder already on the exit can go first if it can actually clear it.

        Do not wait for another stopped truck that would itself have to wait.
        This only changes the order among applicants. It never issues a permit.
        """
        for name in blockers:
            row = self.pending_release.get(name)
            if (
                not row
                or row.get('state') != 'holding'
                or row['kind'] != 'move'
                or row.get('map_id') != self.mid
                or row.get('vehicle') != name
                or row.get('gate_receipt', {}).get('run') != self.run_id
                or row['spec']['target'] not in self.cfg.get('yield_stations', ())
                or not self.ordinary_stop(row)
            ):
                continue
            try:
                _, path, _ = self.path(row['gate'], row['spec']['target'])
            except ValueError:
                continue
            exit_area = self.bay_exit(row)
            if (
                exit_area
                and not self.blocking(name, path, areas)
                and not self.blocking(name, exit_area, areas)
            ):
                return name

    def contested_bays(self, queue):
        if not workshop_enabled(self) or not self.cfg.get('zoning'):
            return set()
        first, due = set(), set()
        for j in queue:
            target = j['spec']['target']
            if j.get('kind') not in EMPTY or target not in self.cfg.get('yield_stations', ()):
                continue
            if target in first:
                due.add(target)
            first.add(target)
        return due

    def meeting_at_stop(self, j, stop, tail, blockers):
        """Avoid creating two opposing queues with an optional short advance.

        The incoming neighbour is still moving. Look at both shortest
        continuations from the two proposed stops, without changing either
        current claim. Never require another truck to follow a forecast.
        """
        if not workshop_enabled(self) or not self.cfg.get('zoning') or not tail:
            return False
        roads = self.roads()
        for name in blockers:
            other = getattr(self, 'pending_release', {}).get(name)
            if (
                not other
                or other.get('state') != 'executing'
                or other.get('map_id') != self.mid
                or not other.get('grant')
                or other.get('vehicle') != name
                or not self.ordinary_stop(other)
                or not other.get('goals')
                or other['goals'][-1] != other['gate']
                or other.get('yield_order')
                or other.get('cancel')
                or other['gate'] == other['spec']['target']
                or other['spec']['target'] == j['spec']['target']
            ):
                continue
            gate = other['gate']
            if all(roads.stop_cells(gate).isdisjoint(roads.cells(a, b)) for a, b in tail):
                continue
            try:
                _, other_tail, _ = self.path(gate, other['spec']['target'])
            except ValueError:
                continue
            if not other_tail.isdisjoint(roads.stop_cells(stop)) and other_tail.isdisjoint(
                roads.stop_cells(j['gate'])
            ):
                return True
        return False

    def next_clear_window(self, j, edges, areas, blockers, moving, predecessors=()):
        if (
            not self.cfg.get('zoning')
            or j['kind'] not in ('move', 'return')
            or j.get('windows')
            or j.get('yield_order')
            or not blockers
            or not set(blockers) <= moving
            or j['leg'] >= 62
        ):
            return
        name = j['vehicle']
        exclusions = self.routing_exclusions(name, areas)
        # A secondary advance is optional. Crossing the leading truck's
        # return path just before it parks can lock two adjacent queues.
        # Keep the stopped truck at its already verified gate in that case.
        target = j['spec']['target']
        if target in self.cfg.get('yield_stations', ()):
            for n in blockers:
                head = getattr(self, 'pending_release', {}).get(n)
                if (
                    not head
                    or head['kind'] != 'move'
                    or head['goals'][-1] != target
                    or head.get('yield_order')
                    or head.get('rotation_id')
                ):
                    continue
                try:
                    _, exit_route, _ = self.route(target, [self.cfg['zoning']['homes'][n]])
                except ValueError:
                    return
                exclusions = dict(exclusions)
                exclusions['return', n] = exit_route
        granted = self.roads().approach(
            edges,
            self.safe_approach_stops(
                j, set(blockers).union(predecessors), self.cfg.get('holding_stations', [])
            ),
            exclusions,
            name,
        )
        if not granted or self.blocking(name, granted[1], areas):
            return
        legs, mask = granted
        node = legs[0][-1][1]
        if node == j['gate'] or node in j['goals'] or node == j['start']:
            return
        if self.meeting_at_stop(j, node, edges[len(legs[0]) :], blockers):
            return
        return legs, mask, node
