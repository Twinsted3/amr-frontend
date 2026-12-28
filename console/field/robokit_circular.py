"""Jointly route a vacancy rotation through separated garage exits in the workshop.

Only move original orders along connected, load-free paths that actually reach their requested bay.
No movement is sent until a complete collision-free continuation is available for every participant.
"""
from collections import Counter
import time
import uuid
from field.robokit_deployment import soc_limits, workshop_enabled
from field.robokit_evidence import require
from field.robokit_roads import CellMask
from field.robokit_rotation import transferable


class ConcurrentFirstLegs(list):
    def __init__(self, case):
        super().__init__()
        self.case = case


class GarageRotations:
    def dispatch_plan_after_staging(self, job, name, prefix, idle, case_id):
        """Empty, on-route departure only. Keep every later dock operation unissued."""
        stop = prefix[-1][1]
        # Build the complete footprint once. The per-leg masks from path()
        # would be immediately discarded when testing a staging alternative.
        legs, parts, distance, plan = self.planned_route(stop, job, pieces=True)
        mask = CellMask.combine(parts)
        steps = plan['dock_steps']
        require(
            steps[0].get('motion') == 'approach'
            and steps[1]['stage'] == 'pickup'
            and not any(self.workshop_role(a) not in ('wait', 'stop') for a, b in prefix),
            '腾出停车位后须重新核实空载取货路径',
        )
        first = dict(
            stage='approach',
            goal=stop,
            expected=None,
            motion='staging',
            travel=0.22,
            payload=steps[0]['payload'],
        )
        plan = dict(
            plan,
            goals=[stop, *plan['goals']],
            phases=['approach', *plan['phases']],
            dock_steps=[first, *steps],
            approach_stop=stop,
        )
        route = [prefix, *legs]
        distance += sum(self.roads().edges[e]['length'] for e in prefix)
        proposal = dict(job, **plan, legs=route, rotation_id=case_id)
        self.check_workshop_grant(proposal, name)
        metrics = self.projected(name, proposal, route, distance)
        require(idle[name]['battery_level'] >= soc_limits(self).work_reserve + metrics[2], '完成搬运和停车的电量不足')
        seconds = self.detailed_duration(proposal, route, metrics, dict(robot=name), 0.0)
        require(seconds and metrics[1] > 0 and metrics[3] == 2, '未计入取卸或载货段')
        return route, mask, seconds, plan

    def match_dock_cycle(self, job):
        """Reject any mismatch between the atomic departure plan and a persisted truck route."""
        case = self.cases.get(job['rotation_id'])
        n = job['vehicle']
        require(
            workshop_enabled(self)
            and case
            and case.get('kind') == 'split_cycle'
            and case.get('workcells')
            and case['phase'] == 'rotating'
            and case['map_id'] == self.mid == job['map_id']
            and case['jobs'].get(n) == job['id']
            and case['specs'].get(job['id']) == job['spec'],
            '尚未核实共同出位计划、参与车辆和地图版号',
        )
        step = next((s for s in case['plan'] if s['vehicle'] == n), None)
        require(
            step
            and step.get('grant') == job['grant']
            and step['start'] == job['start']
            and step['gate'] == job['approach_stop'] == job['goals'][0]
            and step['target'] == job['goals'][-1] == job['spec']['exit']
            and [step['cargo']] == job['stock_moves']
            and step['gate'] in self.cfg['holding_stations']
            and step['job'] == job['id']
            and [[tuple(e) for e in leg] for leg in step['legs']]
            == [[tuple(e) for e in leg] for leg in job['legs']],
            '共同出位涉及的取卸、空驶或接续路径不符',
        )
        return case

    def ready_dock_cycle(self, job, jobs):
        case = self.match_dock_cycle(job)
        live = [j for j in jobs if j['id'] in case['sequence']]
        if self.cycle_next.get(job['vehicle']) != job['id'] or any(
            j['state'] != 'awaiting_road' or not j.get('approach_receipt') for j in live
        ):
            self.waiting[job['id']] = '等候环内所有车辆停稳并完成前序取卸'
            return False
        for peer in live:
            require(self.match_dock_cycle(peer) is case, '环内计划发生变化')
            u = self.units[peer['vehicle']]
            self.recheck_approach(peer, u, u.observe())
        require(self.stock_available(job, {j['id'] for j in jobs}), '接续前实物归属发生变化')
        return True

    def separate_vacancies(self, group):
        """All active reservations must be known single-truck returns.

        They remain hard exclusions in blocking() and routing_exclusions()
        throughout the search, including the steps that will be rechecked
        after the first detour completes.
        """
        for token, cells in self.reservations.items():
            item = self.cases.get(token, {})
            owner = item.get('current_blocker')
            if (
                not cells
                or not owner
                or owner in group
                or item.get('id') != token
                or item.get('map_id') != self.mid
                or item.get('kind') != 'idle_release'
                or item.get('phase') != 'rotating'
                or item.get('members') != [owner]
                or not item.get('yield_job')
                or self.cycle_next.get(owner) != item['yield_job']
                or item.get('jobs') != {owner: item['yield_job']}
            ):
                return False
        return True

    def gate_detour(self, case, rows, idle, areas):
        """Find a complete empty egress for a stopped cycle without releasing a live claim.

        In the projected sequence each participant keeps its own target, car
        and grant. A resting third party may go to its home only if it really
        is idle. Issue just the first original job. Recheck the rest on new
        observations after each arrival.
        """
        if (
            not workshop_enabled(self)
            or not self.cfg.get('zoning')
            or not self.cfg.get('reroute', True)
            or self.barrier_cells
            or self.controls['zones']
            or not self.separate_vacancies(case['members'])
            or not 2 <= len(case['members']) <= 6
            or case.get('phase') == 'rotating'
            or case['map_id'] != self.mid
        ):
            return
        group = case['members']
        jobs = {n: rows[case['jobs'][n]] for n in group}
        bays = self.cfg['yield_stations']
        for name, j in jobs.items():
            if (
                name in self.busy
                or name in self.cycle_next
                or j.get('vehicle') != name
                or j['state'] != 'holding'
                or not self.ordinary_stop(j)
                or j['kind'] not in ('move', 'return')
                or j['spec']['target'] not in bays
                or j['spec'] != case['specs'][j['id']]
                or j['map_id'] != self.mid
                or j.get('gate_receipt', {}).get('run') != self.run_id
                or j.get('gate_detour')
                or j.get('yield_order')
                or j.get('energy')
                or j.get('cancel')
                or j['leg'] >= 62
                or not self.supports('detour', name)
                or not self.workshop_match(name, j['spec']['target'])
            ):
                return
        targets = {j['spec']['target'] for j in jobs.values()}
        if len(targets) != len(jobs):
            return
        booked = {selected_vehicle(j) for j in rows.values() if j['state'] == 'queued'}
        available = {
            p['current_station']: n
            for n, p in idle.items()
            if n not in booked
            and n not in self.cycle_next
            and n not in self.busy
            and p['current_station'] in targets
            and self.supports('yield', n)
        }
        samples = {n: self.units[n].observe() for n in group}
        roads = self.roads()

        def step(name, start, goal, claims, sample):
            try:
                path = self.route(start, [goal])
            except ValueError:
                return
            if self.blocking(name, path[1], claims):
                if not self.supports('detour', name):
                    return
                path = roads.alternative(start, goal, self.routing_exclusions(name, claims), name)
            if not path or self.blocking(name, path[1], claims):
                return
            legs, mask, cost = path
            if (
                sample['current_station'] != start
                or not all(self.workshop_match(name, b) for a, b in legs[0])
                or sample['battery_level']
                < soc_limits(self).work_reserve + cost * max(0.0005, self.performance[name].get('empty_soc_per_m', 0.0005))
            ):
                return
            return dict(vehicle=name, start=start, target=goal, edges=legs[0], distance=cost)

        deadline = time.monotonic() + 0.040
        best = None

        def search(left, claims, plan, cost):
            nonlocal best
            if not left:
                if best is None or cost < best[0]:
                    best = cost, plan
                return
            for name in sorted(left):
                if time.monotonic() >= deadline:
                    return
                j = jobs[name]
                goal = j['spec']['target']
                forecast = dict(claims)
                route = list(plan)
                added = 0.0
                owner = available.get(goal)
                if owner:
                    if not plan:
                        continue
                    home = self.cfg['zoning']['homes'][owner]
                    leave = step(owner, goal, home, forecast, idle[owner])
                    if not leave:
                        continue
                    forecast[owner] = roads.stop_cells(home)
                    route.append(leave)
                    added += leave['distance']
                advance = step(name, j['gate'], goal, forecast, samples[name])
                if not advance:
                    continue
                forecast[name] = roads.stop_cells(goal)
                route.append(dict(advance, job=j['id'], grant=j['grant'], leg=j['leg'] + 1))
                search(left - {name}, forecast, route, cost + added + advance['distance'])

        search(set(group), dict(areas), [], 0.0)
        return best and best[1]

    def dispatch_held_cycle(self, case, active, idle, areas):
        plan = self.gate_detour(case, active, idle, areas)
        if not plan:
            return False
        first = plan[0]
        name = first['vehicle']
        job = active[first['job']]
        mask = self.route_area([first['edges']])
        if self.blocking(name, mask, areas):
            return False
        for step in plan:
            if 'job' not in step:
                continue
            row = active[step['job']]
            p = self.confirm_gate(row)
            self.check_intent(row, row['leg'], row['segments'])
            if (
                p['battery_level']
                < soc_limits(self).work_reserve + self.projected(step['vehicle'], row, [step['edges']], step['distance'])[2]
            ):
                return False
        self.verify_fleet_control(name, mask)
        stamp = time.perf_counter_ns()
        item = dict(
            case,
            kind='gate_detour',
            simultaneous_returns=sorted(self.reservations),
            plan=plan,
            sequence=[q['job'] for q in plan if 'job' in q],
            phase='rotating',
            last_ns=stamp,
            decision_ns=stamp,
            controller_run=self.run_id,
            reason='按原车原单绕开等候线互阻，后车仍须逐一申请',
        )
        # The case, revised route and intent for that leg commit together.
        job['_gate_case'] = item
        job['gate_detour'] = dict(
            case=item['id'],
            station=job['gate'],
            approved_ns=stamp,
            leg=first['leg'],
            grant=job['grant'],
            old_ids=job['gate_receipt']['ids'],
        )
        job.setdefault('completed_legs', []).append(job['segments'])
        job['leg'] += 1
        job['legs'].append(first['edges'])
        job['goals'].append(first['target'])
        job.setdefault('crossing_ns', stamp)
        self.dispatch_leg(job, self.units[name])
        self.cases[item['id']] = item
        areas[name] = mask
        return True

    def split_cycle(self, case, by_id, idle, areas):
        names = case['members']
        if (
            not self.cfg.get('zoning')
            or not workshop_enabled(self)
            or not 2 <= len(names) <= 6
            or self.barrier_cells
            or self.closures
            or self.controls['zones']
            or self.deferred_path
            or not self.cfg.get('reroute', True)
        ):
            return False
        orders = {n: by_id[case['jobs'][n]] for n in names}
        delivery = all(transferable(j, n) for n, j in orders.items())
        if delivery and (
            not self.cfg['zoning'].get('initial_stock')
            or any(
                self.qualified(n, j['spec']) or not self.dock_capable(n, j) or j.get('stock_after')
                for n, j in orders.items()
            )
        ):
            return False
        starts = {}
        ends = {}
        first = {}
        initial = {}
        stops = set(self.cfg.get('holding_stations', []))
        roads = self.roads()
        fixed = {n: m for n, m in areas.items() if n not in names}
        for n, j in orders.items():
            if (
                n not in idle
                or n in self.cycle_next
                or n in self.busy
                or (not delivery and j['kind'] != 'move')
                or j['state'] != 'queued'
                or j['spec'].get('robot') != n
                or j.get('yield_order')
                or j.get('retired')
                or j.get('waiting_for')
                or (not delivery and len(j['goals']) != 1)
                or not all(self.supports(x, n) for x in ('yield', 'holding', 'detour'))
                or j['id'] not in self.conflicts
            ):
                return False
            start = idle[n]['current_station']
            out = roads.outgoing[start]
            if (
                self.workshop_role(start) != 'wait'
                or len(out) != 1
                or out[0] not in stops
                or not self.workshop_match(n, out[0])
            ):
                return False
            gate = out[0]
            starts[n] = start
            ends[n] = j['goals'][-1]
            first[n] = gate
            mask = roads.cells(start, gate)
            if self.blocking(n, mask, areas) or self.blocking(n, mask, initial):
                return False
            initial[n] = mask
        if set(starts.values()) != set(ends.values()):
            return False
        # All trucks must leave their own stall through this single outlet.
        # One continues to the next free holding mark to clear the incoming throat.
        inverse = {s: n for n, s in ends.items()}
        alternatives = []
        dock_routes = {}
        begin = time.perf_counter()
        for lead in names:
            sequence = []
            n = lead
            while len(sequence) < len(names):
                n = inverse[starts[n]]
                if n in sequence:
                    return False
                sequence.append(n)
            for pocket in roads.outgoing[first[lead]]:
                if pocket not in stops or pocket in first.values() or not self.workshop_match(lead, pocket):
                    continue
                if alternatives and time.perf_counter() - begin > 0.022:
                    break
                if self.blocking(lead, roads.cells(first[lead], pocket), {**areas, **initial}):
                    continue
                gates = dict(first)
                gates[lead] = pocket
                positions = {**fixed, **{k: roads.stop_cells(s) for k, s in gates.items()}}
                plan = []
                cost = 0.0
                cumulative = 0.0
                for n in sequence:
                    dest = ends[n]
                    if delivery:
                        # Every truck must physically leave its ordered pickup's
                        # departure bay. A pocket frees the entrance for its peer.
                        prefix = [(starts[n], first[n])]
                        if n == lead:
                            prefix.append((first[n], pocket))
                        path_key = n, gates[n]
                        try:
                            if path_key not in dock_routes:
                                dock_routes[path_key] = self.dispatch_plan_after_staging(
                                    orders[n], n, prefix, idle, case['id']
                                )
                            journey, mask, dt, _ = dock_routes[path_key]
                        except ValueError:
                            break
                        if self.blocking(n, mask, positions):
                            break
                        cost += dt
                        cumulative += cost
                        plan.append(
                            dict(
                                vehicle=n,
                                job=orders[n]['id'],
                                start=starts[n],
                                target=dest,
                                gate=gates[n],
                                prefix=prefix,
                                cargo=orders[n]['stock_moves'][0],
                                legs=journey,
                                edges=[edge for leg in journey for edge in leg],
                            )
                        )
                        positions[n] = roads.stop_cells(dest)
                        continue
                    try:
                        legs, mask, d = self.route(gates[n], [dest])
                    except ValueError:
                        break
                    if self.blocking(n, mask, positions):
                        other = roads.alternative(gates[n], dest, self.routing_exclusions(n, positions), n)
                        if not other or self.blocking(n, other[1], positions):
                            break
                        legs, mask, d = other
                    prefix = [(starts[n], first[n])]
                    if n == lead:
                        prefix.append((first[n], pocket))
                    path = prefix + legs[0]
                    if len(set(path)) != len(path) or any(not self.workshop_match(n, b) for a, b in path):
                        break
                    debit = self.projected(n, orders[n], [path], sum(roads.edges[e]['length'] for e in path))[
                        2
                    ]
                    if idle[n]['battery_level'] < soc_limits(self).work_reserve + debit:
                        break
                    cost += d / self.performance[n]['empty_speed_mps']
                    cumulative += cost
                    plan.append(
                        dict(
                            vehicle=n,
                            job=orders[n]['id'],
                            start=starts[n],
                            target=dest,
                            gate=gates[n],
                            prefix=prefix,
                            tail=legs[0],
                            edges=path,
                        )
                    )
                    positions[n] = roads.stop_cells(dest)
                if len(plan) == len(names):
                    alternatives.append(
                        ((cost, cumulative, -orders[sequence[0]]['priority'], lead, pocket), plan)
                    )
        if not alternatives:
            return False
        score, plan = min(alternatives, key=lambda row: row[0])
        case.update(
            kind='split_cycle',
            workcells=delivery,
            phase='rotating',
            plan=plan,
            sequence=[step['job'] for step in plan],
            alternatives=len(alternatives),
            best_score=score,
            reason='已核各车独立出位段及腾位顺序，等待实停后逐一复核下一段',
            last_ns=time.perf_counter_ns(),
        )
        batch = ConcurrentFirstLegs(case)
        for step in plan:
            n = step['vehicle']
            j = orders[n]
            route = step['edges']
            d = sum(roads.edges[e]['length'] for e in route)
            soc = idle[n]['battery_level']
            if delivery:
                j.update(**dock_routes[n, step['gate']][3], legs=step['legs'])
            costing = j['legs'] if delivery else [route]
            metrics = self.projected(n, j, costing, d)
            proposal = self.bid(j, n, d, metrics, soc, True)
            self.price_quote(j, costing, metrics, proposal)
            self.record_selection(j, n, [proposal], Counter())
            j['selection']['reason'] += ' · 环内独立出位，停稳重新核权'
            incident = dict(
                self.conflicts[j['id']],
                action='clear_gate',
                case_id=case['id'],
                decided_ns=time.perf_counter_ns(),
            )
            self.deferred_conflicts[incident['id']] = incident
            j.update(
                start=step['start'],
                start_soc=soc,
                planned_ns=time.perf_counter_ns(),
                vehicle=n,
                leg=0,
                grant=uuid.uuid4().hex,
                rotation_id=case['id'],
                conflict=incident,
            )
            if delivery:
                step['grant'] = j['grant']
            else:
                j.update(
                    legs=[step['prefix']], goals=[step['gate']], gate=step['gate'], rotation_tail=step['tail']
                )
            self.dispatch_leg(j, self.units[n], batch)
        self.flush_grants(batch)
        self.cases[case['id']] = case
        self.reservations[case['id']] = CellMask.combine(
            roads.cells(a, b) for s in plan for a, b in s['edges']
        )
        for n in names:
            self.cycle_next[n] = plan[0]['job']
            idle.pop(n, None)
            areas[n] = self.roads().held(orders[n])
        self.flush_conflicts()
        return True

    def rotation_tail(self, j, jobs):
        case = self.cases.get(j['rotation_id'])
        n = j['vehicle']
        require(
            case
            and case.get('kind') == 'split_cycle'
            and case['phase'] == 'rotating'
            and case['map_id'] == j['map_id'] == self.mid
            and case['jobs'][n] == j['id'],
            '未确认腾位计划，保留现有路权',
        )
        live = {r['id']: r for r in jobs if r['id'] in case['sequence']}
        if self.cycle_next.get(n) != j['id'] or any(r['state'] != 'holding' for r in live.values()):
            self.waiting[j['id']] = '等待环内车辆停稳及前车清场'
            return
        step = next(s for s in case['plan'] if s['vehicle'] == n)
        # Edges from the route solver are tuples in memory, arrays after
        # SQLite JSON decoding. Compare exact directed pairs in both cases.
        require(
            step['gate'] == j['gate']
            and [tuple(e) for e in step['prefix']] == [tuple(e) for e in j['legs'][0]]
            and [tuple(e) for e in step['tail']] == [tuple(e) for e in j['rotation_tail']]
            and step['target'] == j['spec']['target']
            and step['tail'][0][0] == j['gate']
            and step['tail'][-1][1] == step['target']
            and j['leg'] == 0,
            '未核实环内前段和继续通行的终点',
        )
        roads = self.roads()
        tail = step['tail']
        return [tail], self.route_area([tail]), sum(roads.edges[a, b]['length'] for a, b in tail)
