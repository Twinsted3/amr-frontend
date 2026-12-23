"""Release only certified traversed prefixes and advance ordinary waiting lines."""
import math
import time
from field.robokit_evidence import measured_position, require, load_matches
from field.robokit_policy import business_rank
from field.robokit_orders import EMPTY


class Following:
    def retire_driven(self, j, u, p, states):
        if (
            not self.cfg.get('zoning')
            or j['kind'] not in (*EMPTY, 'transport')
            or len(j['segments']) < 3
            or j.get('dependency')
            or j.get('yield_order')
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
            not self.lab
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
            or soc < 0.2 + max(0.0005, self.performance[owner].get('empty_soc_per_m', 0.0005)) * distance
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
            not self.lab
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
            < 0.2 + max(0.0005, self.performance[owner].get('empty_soc_per_m', 0.0005)) * meters
        ):
            return
        after[owner] = roads.stop_cells(home)
        if self.blocking(name, path, after):
            return
        return ([retreat], claim, back), sum(roads.edges[e]['length'] for e in retreat) + length

    def imminent_returns(self, jobs, queue, areas):
        """A short ordering preference for the last two segments into a contested bay.

        These masks are not occupancy or permissions. A free exit that the
        next arrival would cut off can go first. Never wait for a forecast
        across a parked obstruction or for a vehicle that is no longer moving.
        """
        if not queue or not self.lab or not self.cfg.get('zoning'):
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
                or j['kind'] != 'move'
                or j['state'] != 'executing'
                or j['goals'][-1] != target
                or j.get('yield_order')
                or j.get('rotation_id')
                or j.get('cancel')
                or j.get('cut')
                or j.get('dependency')
                or not n
                or n in self.cycle_next
                or 2 not in states[-2:]
                or not self.supports('yield', n)
            ):
                continue
            try:
                _, mask, meters = self.route(target, [self.cfg['zoning']['homes'][n]])
            except ValueError:
                continue
            soc = j.get('selection', {}).get('chosen', {}).get('predicted_soc', 0.0)
            if soc >= 0.2 + meters * max(
                0.0005, self.performance[n].get('empty_soc_per_m', 0.0005)
            ) and not self.blocking(n, mask, areas):
                exits[n] = mask
        return exits

    def next_clear_window(self, j, edges, areas, blockers, moving):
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
            self.safe_approach_stops(j, blockers, self.cfg.get('holding_stations', [])),
            exclusions,
            name,
        )
        if not granted or self.blocking(name, granted[1], areas):
            return
        legs, mask = granted
        node = legs[0][-1][1]
        if node == j['gate'] or node in j['goals'] or node == j['start']:
            return
        return legs, mask, node
