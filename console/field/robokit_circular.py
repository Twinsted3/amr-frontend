"""Jointly route a vacancy rotation through separated garage exits in the workshop.

Only move original orders along connected, load-free paths that actually reach their requested bay.
No movement is sent until a complete collision-free continuation is available for every participant.
"""
from collections import Counter
import time
import uuid
from field.robokit_evidence import require
from field.robokit_roads import CellMask


class ConcurrentFirstLegs(list):
    def __init__(self, case):
        super().__init__()
        self.case = case


class GarageRotations:
    def split_cycle(self, case, by_id, idle, areas):
        names = case['members']
        if (
            not self.cfg.get('zoning')
            or not self.lab
            or not 2 <= len(names) <= 6
            or self.barrier_cells
            or self.closures
            or self.controls['zones']
            or self.deferred_path
            or not self.cfg.get('reroute', True)
        ):
            return False
        orders = {n: by_id[case['jobs'][n]] for n in names}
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
                or j['kind'] != 'move'
                or j['state'] != 'queued'
                or j['spec'].get('robot') != n
                or j.get('yield_order')
                or j.get('retired')
                or j.get('waiting_for')
                or len(j['goals']) != 1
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
            ends[n] = j['goals'][0]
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
                    if idle[n]['battery_level'] < 0.2 + debit:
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
            metrics = self.projected(n, j, [route], d)
            proposal = self.bid(j, n, d, metrics, soc, True)
            self.price_quote(j, [route], metrics, proposal)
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
                legs=[step['prefix']],
                goals=[step['gate']],
                gate=step['gate'],
                grant=uuid.uuid4().hex,
                rotation_id=case['id'],
                conflict=incident,
            )
            j['rotation_tail'] = step['tail']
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
