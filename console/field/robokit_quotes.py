"""Cheap directed-distance bids, followed by full geometric checks in the fleet."""
from collections import defaultdict
import math
import time
from heapq import heappop, heappush

from dispatch_core.finish_time import assign_finish
from dispatch_core.travel_time import duration
from field.robokit_deployment import soc_limits, workshop_enabled
from field.robokit_cargo import selected_vehicle
from field.robokit_policy import business_rank


class FinishQuotes:
    def finish_quotes_enabled(self):
        # A reviewed fleet prices a whole assignment even when the device has
        # no waiting queue. This cannot grant an append or a motion permit.
        return self.policy['mode'] in ('balanced', 'adaptive') and (
            getattr(self, 'scope', None) == 'workshop' or self.cfg.get('append_routes', False)
        )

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
        if idle[name]['battery_level'] < soc_limits(self).work_reserve + detour[2]:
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
        if not self.finish_quotes_enabled():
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
                        # Workcell profiles retain the physical entry and exit
                        # even when a directed link is temporarily disabled.
                        links = [edge for path in (dock.ingress, dock.egress) for edge in zip(path, path[1:])]
                        roads = self.roads().edges
                        if any(edge not in roads for edge in links):
                            rest = math.inf
                            break
                        length = sum(roads[edge]['length'] for edge in links)
                        rest += length * (1 / 0.28 - 1 / 1.5) + dock.service_s + 2
                if not math.isfinite(rest):
                    continue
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
                energy = p['battery_level'] - max(0.0005, profile.get('empty_soc_per_m', 0.0005)) * quotes[station]
                if energy < soc_limits(self).work_reserve:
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
        advance = 0
        stage = j.get('material_stage') or {}
        if (
            stage.get('forecast', {}).get('joint_exit') and not j.get('garage_pass')
            and len(legs) > 1 and steps and steps[0].get('motion') == 'staging'
        ):
            advance = self.garage_prefix(legs[1])
            if advance:
                # A forecast changes only the cost of this offer. Keep the
                # original permitted route and estimate a second stop locally.
                legs = [legs[0], legs[1][:advance], legs[1][advance:], *legs[2:]]
                steps = [steps[0], steps[0], *steps[1:]]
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
                # Price overlap at full precision. Rounding a shared prefix here
                # can reward a longer drive at a millisecond tie boundary.
                proposal['approach_s'] = sum(result.values())
            if advance and i == 1 and 'approach_s' in proposal:
                proposal['garage_advance_s'] = sum(result.values()) - proposal['approach_s']
                proposal['garage_advance_to'] = goal
            if i + 2 == len(legs) and step.get('stage') == 'exit' and step.get('motion') == 'egress':
                proposal['unloaded_clear_s'] = round(sum(result.values()), 4)
            if step.get('stage') in ('pickup', 'dropoff'):
                # Separate the physical service time from final vehicle feedback.
                result['handling'] += (step.get('service_s') or 0) + 2.0
        # A short approach quote must still include the ungranted portion.
        result['remaining_route'] = max(0.0, metrics[0] + metrics[1] - counted) / profile['empty']
        if j['kind'] == 'standby':
            result['handling'] += j['spec'].get('wait_s', 0)
        proposal['duration_s'] = {k: round(v, 3) for k, v in result.items()}
        return sum(result.values())

    def work_backlog(self, job, areas, at_ns):
        """Price the remaining workload on shared routes, without creating a reservation.

        Use only already assigned vehicles and the time of this comparison.
        Earlier congestion estimates never become service time on a later bid.
        """
        if (
            not workshop_enabled(self)
            or not self.cfg.get('zoning')
            or job['kind'] != 'transport'
            or not job.get('dock_heights')
            or self.policy['mode'] != 'adaptive'
            or job.get('exchange')
            or job.get('rotation_id')
        ):
            return
        from field.robokit_sections import CandidateAreas

        masks, prices = {}, {}
        zones = self.cfg['zoning']['stations']
        own = zones[job['spec']['pickup']][0]
        for name, active in self.pending_release.items():
            if (
                active.get('kind') != 'transport'
                or not active.get('grant')
                or active.get('vehicle') != name
                or active.get('map_id') != self.mid
                or active.get('state') not in ('executing', 'awaiting_road', 'sending', 'checking')
                or active.get('exchange')
                or active.get('rotation_id')
                or active.get('dependency')
                or active.get('change')
                or active.get('cancel')
                or not active.get('dock_steps')
                or active['id'] == job['id']
            ):
                continue
            quote = (active.get('selection') or {}).get('chosen', {})
            travel = quote.get('cost_s', {}).get('travel', 0.0)
            if not travel or quote.get('robot') != name:
                continue
            elapsed_from = active.get('commit_ns')
            staged = active.get('approach_stop')
            if staged:
                travel -= quote.get('approach_s', 0.0)
                elapsed_from = active.get('approach_receipt', {}).get('released_ns')
            # A truck still on its way to the gate has not worked down
            # its production route. The approaches can proceed in parallel.
            if elapsed_from:
                travel -= max(0, at_ns - elapsed_from) / 1e9
            mask = self.work_exits.get(name) if staged and not active['leg'] else areas.get(name)
            if not mask or travel <= 0.0:
                continue
            masks[name] = mask
            prices[name] = (active['id'], travel, zones[active['spec']['pickup']][0] == own)
        if len(masks) >= 2:
            return CandidateAreas(masks), prices

    def queue_cost(self, backlog, name, legs):
        if not backlog:
            return
        index, prices = backlog
        roads = self.roads()
        hits = index.blocked(name, (roads.cells(a, b) for leg in legs for a, b in leg))
        if len(hits) < 2:
            return
        same, serial = 0.0, 0.0
        orders = []
        for k in hits:
            order, remaining, related = prices[k]
            if related:
                same += remaining
            serial += remaining
            orders.append(order)
        return dict(orders=orders, same_zone_s=round(same, 4), serial_s=round(serial, 4))

    def price_quote(self, j, legs, metrics, proposal, *, delay=0.0, remaining=0.0, backlog=None):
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
        if backlog:
            # Compare two assumptions about the crossing roads: the other
            # zone can overlap, or its intersecting work must be done serially.
            # Take the centre of those estimates. Never add a second copy
            # of the physical wait or of the drive to the garage stop.
            prep = proposal.get('approach_s', 0.0)
            local = max(wait, backlog['same_zone_s'] - prep)
            serial = max(wait, backlog['serial_s'] - prep)
            proposal['backlog'] = dict(
                backlog,
                direct_s=round(eta + wait, 4),
                local_wait_s=round(local, 4),
                serial_wait_s=round(serial, 4),
            )
            if serial > wait:
                overlap = max(overlap, min(prep, backlog['serial_s']))
                proposal['overlap_s'] = round(overlap, 4)
                wait = (local + serial) / 2
                # Only the residual shared-aisle wait AFTER delivery can
                # absorb this move. Never subtract a handling or energy cost.
                extra = min(proposal.get('garage_advance_s', 0.0), max(0.0, wait - local))
                if extra:
                    wait -= extra
                    overlap += extra
                    proposal['garage_overlap_s'] = round(extra, 4)
                    proposal['overlap_s'] = round(overlap, 4)
        score = (
            eta * self.weights['travel']
            + wait * self.weights['congestion']
            # Even at a large congestion weight, driving an extra metre
            # to the same release time cannot create a cheaper arrival.
            + overlap * max(0.0, self.weights['congestion'] - self.weights['travel'])
            + detail['energy'] * self.weights['energy']
        )
        for key in ('approach_s', 'garage_advance_s'):
            if key in proposal:
                proposal[key] = round(proposal[key], 4)
        detail.update(travel=round(eta, 4), congestion=round(wait, 4))
        proposal.update(score=round(score, 5), finish_s=round(eta + wait, 4), remaining_s=round(remaining, 4))

    def bid_order(self, proposal):
        score = proposal['score']
        if not self.cfg.get('zoning') or self.policy['mode'] in ('classic', 'distance'):
            return (score,)
        # Use the same millisecond resolution for every quote. At a tie
        # prefer less empty travel and then retain more battery.
        return (round(score, 3), proposal['empty_m'], -proposal['predicted_soc'], proposal['robot'])

    def after_clearance_bid(
        self, estimates, job, name, start, legs, distance, metrics, soc, blockers, at_ns, backlog=None
    ):
        """Compare a real short route after clearance to an immediate long garage approach.

        This is an estimate only. Never count the blocked car as eligible or change
        any truck's reservation. Limit the alternatives to already released cargo.
        """
        if not (
            workshop_enabled(self)
            and self.cfg.get('zoning')
            and self.policy['mode'] == 'adaptive'
            and job.get('stock_after')
            and job.get('auto_park')
            and job['kind'] == 'transport'
            and len(job.get('stock_moves', ())) == 1
            and not selected_vehicle(job)
            and not job.get('urgent')
            and not job.get('exchange')
            and not self.claims[name]
            and self.workshop_role(start) == 'wait'
            and blockers
            and all(
                self.pending_release.get(n, {}).get('state') in ('sending', 'executing', 'awaiting_road')
                for n in blockers
            )
        ):
            return
        delay = self.conflict_delay(blockers, at_ns=at_ns)
        if delay <= 0:
            return
        candidate = self.bid(job, name, distance, metrics, soc, True)
        self.price_quote(
            job, legs, metrics, candidate, delay=delay, backlog=self.queue_cost(backlog, name, legs)
        )
        candidate.update(blockers=tuple(blockers), available_after_s=round(delay, 3))
        estimates.append(candidate)

    def prefer_short_return(self, job, staged, estimates, blockers, at_ns):
        """Reconsider no longer than one set of live blocking authorities.

        A shared release is required for both choices. If any extra truck would
        have to clear the nearer route, or any blocker changes, do not wait.
        """
        if not estimates or not blockers or not staged.get('approach_s'):
            return False
        viable = [
            r
            for r in estimates
            if (
                set(r['blockers']).issubset(blockers)
                and r['empty_m'] < staged['empty_m']
                and r['finish_s'] < staged['finish_s']
                and self.bid_order(r) < self.bid_order(staged)
            )
        ]
        if not viable:
            return False
        near = min(viable, key=self.bid_order)
        grants = {n: self.pending_release[n]['grant'] for n in near['blockers']}
        earlier = job.get('after_clearance_bid')
        if earlier:
            if (
                earlier['run'] != self.run_id
                or earlier['grants'] != grants
                or earlier['near']['robot'] != near['robot']
                or at_ns >= earlier['expires_ns']
                or at_ns < earlier['at_ns']
            ):
                return False
        else:
            # Do not spend more time waiting than this choice can save,
            # even if the conflicting job becomes stuck or gets paused.
            gain = staged['finish_s'] - near['finish_s']
            budget = min(near['available_after_s'], gain)
            if budget <= 0.0:
                return False
            proof = dict(
                run=self.run_id,
                near=near,
                staged=staged,
                at_ns=at_ns,
                expires_ns=at_ns + int(budget * 1e9),
                grants=grants,
            )
            self.save(job, 'queued', '两条路线均待清场，复核近车完工时间', after_clearance_bid=proof)
        self.waiting[job['id']] = (
            f"等待同一路段清场。{near['robot']} 预计 {near['finish_s']:.1f} 秒，"
            f"{staged['robot']} 先出库预计 {staged['finish_s']:.1f} 秒。未下发"
        )
        self.reasons[job['id']] = dict(
            rank=self.priority_text[job['id']],
            mode=self.policy['mode'],
            revision=self.policy_revision,
            after_clearance=near,
            approach=staged,
        )
        return True

    def conflict_delay(self, blockers, *, at_ns=None):
        estimates = []
        now = at_ns if at_ns is not None else time.perf_counter_ns()
        for n in blockers:
            active = self.pending_release.get(n)
            if not active:
                continue
            grant = active.get('selection', {}).get('chosen', {})
            dt = max(0, now - active.get('commit_ns', 0)) / 1e9
            eta = grant.get('backlog',{}).get('direct_s',grant.get('finish_s', 0)) - dt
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
