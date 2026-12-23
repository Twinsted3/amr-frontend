"""Cheap directed-distance bids, followed by full geometric checks in the fleet."""
from collections import defaultdict
import math
import time
from heapq import heappop, heappush

from dispatch_core.finish_time import assign_finish
from dispatch_core.travel_time import duration
from field.robokit_cargo import selected_vehicle
from field.robokit_policy import business_rank


class FinishQuotes:
    def distance_table(self, target):
        roads = self.roads()
        if getattr(self, 'quote_graph', None) is not roads:
            self.quote_graph = roads
            self.incoming = defaultdict(list)
            self.quotes = {}
            for (a, b), e in roads.edges.items():
                self.incoming[b].append((a, e['length']))
        if target not in self.quotes:
            distances = {target: 0.0}
            queue = [(0.0, target)]
            while queue:
                cost, node = heappop(queue)
                if distances[node] != cost:
                    continue
                for start, d in self.incoming[node]:
                    new = cost + d
                    if start in roads.transit and new < distances.get(start, math.inf):
                        distances[start] = new
                        heappush(queue, (new, start))
            if len(self.quotes) >= 500:
                self.quotes.clear()
            self.quotes[target] = distances
        return self.quotes[target]

    def departures(self, pending, idle):
        """Non-binding lower bounds for shared start aisles in this priority window."""
        self.portals = {}
        if not self.cfg.get('zoning') or self.policy['mode'] in ('distance', 'classic'):
            return
        roads = self.roads()
        for j in pending:
            n = selected_vehicle(j)
            if not n or n not in idle or n in self.portals or j['kind'] not in ('move', 'return'):
                continue
            start = idle[n]['current_station']
            edges = roads.outgoing.get(start, ())
            if len(edges) == 1 and self.workshop_role(start) == 'home':
                self.portals[n] = j['id'], roads.cells(start, edges[0])

    def preserve_departure(self, j, name, legs, cells, distance, areas, idle):
        if (
            not getattr(self, 'portals', None)
            or j['kind'] not in ('move', 'return')
            or len(legs) != 1
            or j.get('yield_order')
            or not self.supports('detour', name)
            or not self.cfg.get('reroute', True)
        ):
            return
        conflicts = {
            n: m
            for n, (key, m) in self.portals.items()
            if n != name and n in idle and not cells.isdisjoint(m)
        }
        if not conflicts:
            return
        avoid = dict(self.routing_exclusions(name, areas))
        for n, mask in conflicts.items():
            avoid['future-start', n] = mask
        route = self.roads().alternative(legs[0][0][0], j['goals'][0], avoid, name)
        if not route or self.blocking(name, route[1], areas):
            return
        # Prefer the equal-cost bypass. Only pay a detour when even its
        # turn-aware cost is less than the other truck's avoided delay.
        a, b, d = route
        detour = self.projected(name, j, a, d)
        if idle[name]['battery_level'] < 0.2 + detour[2]:
            return
        baseline = self.projected(name, j, legs, distance)

        def cost(parts, metrics):
            return self.detailed_duration(j, parts, metrics, dict(robot=name), 0.0) or sum(metrics[:2]) / 1.8

        old, new = cost(legs, baseline), cost(a, detour)
        avoid_s = 0.0
        for n, mask in conflicts.items():
            length = 0.0
            for pair in legs[0]:
                edge = self.roads().cells(*pair)
                length += self.roads().edges[tuple(pair)]['length']
                if not edge.isdisjoint(mask):
                    avoid_s += length / 1.8
                    break
        if new - old > min(avoid_s, 10.0):
            return
        return (
            a,
            b,
            d,
            dict(
                vehicles=sorted(conflicts),
                before_s=round(old, 4),
                after_s=round(new, 4),
                avoided_s=round(avoid_s, 4),
                extra_m=round(d - distance, 4),
            ),
        )

    def prepare_quotes(self, pending, idle):
        self.departures(pending, idle)
        self.batch_choice = {}
        self.shortlist = {}
        if not self.cfg.get('append_routes') or self.policy['mode'] not in ('balanced', 'adaptive'):
            return
        now = time.time()
        groups = defaultdict(dict)
        for j in pending:
            if (
                selected_vehicle(j)
                or j['kind'] not in ('move', 'transport', 'standby', 'return')
                or j.get('exchange')
            ):
                continue
            dest = j['goals'][0]
            costs = {}
            quotes = self.distance_table(dest)
            # Shared costs don't affect the closest vehicle but *do* affect
            # which job is on the critical path of the entire batch.
            rest = 0.0
            for start, end in zip(j['goals'], j['goals'][1:]):
                try:
                    rest += self.path(start, end)[2] / 1.5
                except ValueError:
                    rest = math.inf
            if not math.isfinite(rest):
                continue
            if j.get('dock_heights'):
                for node in j['goals']:
                    dock = self.dock_graph().workcells.get(node)
                    if dock:
                        length = sum(
                            self.roads().edges[e]['length'] for e in zip(dock.ingress, dock.ingress[1:])
                        )
                        rest += 2 * length * (1 / 0.28 - 1 / 1.5) + dock.service_s + 2
            for n, p in idle.items():
                station = p['current_station']
                if (
                    station not in quotes
                    or not self.workshop_match(n, dest)
                    or self.qualified(n, j['spec'])
                    or not self.dock_capable(n, j)
                    or station == dest
                    and j['kind'] != 'standby'
                    or any(attempt['vehicle'] == n for attempt in j.get('retired', []))
                ):
                    continue
                profile = self.performance[n]
                energy = p['battery_level'] - 0.0005 * quotes[station]
                if energy < 0.2:
                    continue
                base = quotes[station] / profile['empty_speed_mps'] + rest
                price = (
                    profile['battery_penalty_s']
                    * max(0, profile['target_soc'] - energy)
                    * self.weights['energy']
                )
                price += self.weights['congestion'] * min(self.claims[n], 3) * profile['occupied_wait_s']
                costs[n] = base + price
            self.shortlist[j['id']] = costs
            if costs:
                rank = business_rank(j, now, self.policy)[0][:2]
                color = self.cfg['zoning']['stations'][dest][0] if self.cfg.get('zoning') else ''
                groups[rank, color][j['id']] = costs
        for rows in groups.values():
            if len(rows) < 2:
                continue
            keys = list(rows)
            for start in range(0, len(rows), 32):
                window = {k: rows[k] for k in keys[start : start + 32]}
                choices, score = assign_finish(window)
                for k, name in choices.items():
                    self.batch_choice[k] = dict(robot=name, estimate=round(window[k][name], 4), **score)

    def candidate_order(self, j, idle, selected):
        if selected:
            return [selected] if selected in idle else []
        costs = getattr(self, 'shortlist', {}).get(j['id'])
        if not costs:
            return idle
        first = self.batch_choice.get(j['id'], {}).get('robot')
        return sorted(idle, key=lambda n: (n != first, costs.get(n, math.inf)))

    def quote_dominated(self, j, name, p, best, count):
        if (
            not best
            or count < 2
            or not self.cfg.get('zoning')
            or self.policy['mode'] not in ('balanced', 'adaptive')
            or j['kind'] not in ('move', 'return')
            or j.get('yield_order')
            or len(j['goals']) != 1
            or name == self.batch_choice.get(j['id'], {}).get('robot')
            or not self.workshop_match(name, j['goals'][0])
        ):
            return False
        meters = self.distance_table(j['goals'][0]).get(p['current_station'])
        # A lower bound only. No energy, stop or contention penalties, and
        # maximum empty speed on every edge, even for the final reverse.
        return meters is not None and self.weights['travel'] * meters / 1.8 > best[0] + 1e-4

    def detailed_duration(self, j, legs, metrics, proposal, remaining):
        zone = self.cfg.get('zoning', {})
        profile = zone.get('kinematics')
        if (
            not profile
            or not legs
            or not legs[0]
            or j['kind'] not in ('move', 'return', 'transport', 'standby')
        ):
            return None
        roads = self.roads()
        steps = j.get('dock_steps', [])
        if j['kind'] == 'transport' and len(steps) != len(legs):
            return None
        first = legs[0][0][0]
        pose = zone.get('headings', {}).get(first)
        yaw = pose[0] if pose and not pose[1] else None
        if remaining == 0:
            current = self.units[proposal['robot']].observe()
            if current['current_station'] == first:
                yaw = current.get('angle')
        result = dict(travel=0.0, rotation=0.0, rolling=0.0, settle=0.0, handling=0.0, remaining_route=0.0)
        counted = 0.0
        for i, leg in enumerate(legs):
            step = steps[i] if steps else {}
            laden = step.get('stage') in ('travel', 'dropoff')
            vmax = profile['loaded' if laden else 'empty']
            vmax = min(vmax, step.get('max_speed', vmax))
            parts = []
            for a, b in leg:
                x, y = roads.stations[a]
                xx, yy = roads.stations[b]
                reverse = bool(zone['directions'][a + '-' + b])
                bearing = math.atan2(yy - y, xx - x) + (math.pi if reverse else 0)
                speed = min(vmax, profile['reverse']) if reverse else vmax
                distance = roads.edges[a, b]['length']
                counted += distance
                parts.append(
                    (
                        bearing,
                        distance,
                        speed,
                        reverse,
                        zone['stations'][b][1] in ('road', 'turn', 'gate', 'stop', 'junction'),
                    )
                )
            phases, yaw = duration(parts, yaw, profile)
            for k, value in phases.items():
                result[k] += value
            goal = leg[-1][1]
            pose = zone.get('headings', {}).get(goal)
            if pose and not pose[1]:
                result['rotation'] += abs(math.remainder(pose[0] - yaw, math.tau)) / profile['pivot']
                yaw = pose[0]
            result['settle'] += 0.22
            if i == 0 and j.get('approach_stop') == goal and step.get('motion') == 'staging':
                proposal['approach_s'] = round(sum(result.values()), 4)
            if step.get('stage') in ('pickup', 'dropoff'):
                # Separate the physical service time from final vehicle feedback.
                result['handling'] += (step.get('service_s') or 0) + 2.0
        # A short approach quote must still include the ungranted portion.
        result['remaining_route'] = max(0.0, metrics[0] + metrics[1] - counted) / profile['empty']
        if j['kind'] == 'standby':
            result['handling'] += j['spec'].get('wait_s', 0)
        proposal['duration_s'] = {k: round(v, 3) for k, v in result.items()}
        return sum(result.values())

    def price_quote(self, j, legs, metrics, proposal, *, delay=0.0, remaining=0.0):
        eta = self.detailed_duration(j, legs, metrics, proposal, remaining)
        if eta is None:
            eta = self.estimated_seconds(j, legs, metrics)
        detail = proposal['cost_s']
        # A scheduled wait for the same time interval is not additive.
        # A trip to the stop line runs concurrently with the incumbent's work.
        # Count only its residual delay. Neither value authorizes that next leg.
        overlap = min(delay, proposal.get('approach_s', 0.0))
        if overlap:
            proposal['overlap_s'] = round(overlap, 4)
        wait = max(detail['congestion'], delay - overlap, remaining)
        score = (
            eta * self.weights['travel']
            + wait * self.weights['congestion']
            + detail['energy'] * self.weights['energy']
        )
        detail.update(travel=round(eta, 4), congestion=round(wait, 4))
        proposal.update(score=round(score, 5), finish_s=round(eta + wait, 4), remaining_s=round(remaining, 4))

    def conflict_delay(self, blockers):
        estimates = []
        for n in blockers:
            active = self.pending_release.get(n)
            if not active:
                continue
            grant = active.get('selection', {}).get('chosen', {})
            now = time.perf_counter_ns()
            dt = max(0, now - active.get('commit_ns', 0)) / 1e9
            eta = grant.get('finish_s', 0) - dt
            receipt = active.get('approach_receipt')
            if receipt and 'approach_s' in grant and 'travel' in grant.get('cost_s', {}):
                moving = max(0, grant['cost_s']['travel'] - grant['approach_s'])
                release = receipt.get('released_ns')
                # Measured release supersedes all earlier queue predictions.
                # A truck still at a stop line has not driven the remaining route.
                if release:
                    eta = moving - max(0, now - release) / 1e9
                else:
                    eta = max(moving, eta)
            estimates.append(max(0.0, eta))
        return max(estimates, default=0.0)
