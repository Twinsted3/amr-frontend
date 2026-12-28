"""Workshop approach permits: a stopped, verified handoff before a contested production aisle."""
import math
import time

from field.robokit_deployment import workshop_enabled
from field.robokit_evidence import require, stationary, matching_position, load_matches, statuses
from field.robokit_roads import CellMask, WORK_APPROACH
from field.robokit_site import idle_queue
from field.robokit_policy import business_rank


class CandidateAreas:
    """Exact intersections within one order's immutable candidate comparison.

    One road sweep can occur in dozens of overlapping offers. Compute each
    intersection once. Never cache release state, a winning offer or a grant.
    """

    def __init__(self, areas, *, single=False):
        self.single = single
        self.areas = tuple(areas.items())
        self.hits = {}

    def blocked(self, name, parts):
        if self.single:
            # No other candidate will reuse individual edge intersections.
            # A body intersects the union exactly when it intersects any part.
            full = CellMask.combine(parts)
            return sorted(n for n, area in self.areas if n != name and not full.isdisjoint(area))
        owners = set()
        for part in parts:
            if part not in self.hits:
                self.hits[part] = tuple(n for n, b in self.areas if not part.isdisjoint(b))
            owners.update(self.hits[part])
        owners.discard(name)
        return sorted(owners)


class ApproachGrants:
    def candidate_areas(self, j, areas):
        if (
            self.cfg.get('zoning')
            and workshop_enabled(self)
            and j.get('dock_heights')
            and j['kind'] == 'transport'
            and not self.controls['zones']
            and not self.barrier_cells
            and not self.reservations
        ):
            return CandidateAreas(areas, single=bool(j['spec'].get('robot')))
        return None

    def work_prefix(self, job, legs, plan, name, areas, checks=None):
        """Keep the next exit available. A later section has no authority to move."""
        if (
            not self.cfg.get('zoning')
            or job['kind'] != 'transport'
            or not plan.get('dock_steps')
            or job.get('exchange')
            or job.get('yield_order')
            or plan['dock_steps'][0].get('motion') != 'approach'
        ):
            return None
        # Use the farthest accessible garage merge on the actual pickup route.
        # Never include a main aisle or a turning point in this set.
        safe = WORK_APPROACH
        parking = plan['goals'][-1]
        roads = self.roads()
        for i in reversed(range(1, len(legs[0]))):
            gate = legs[0][i - 1][1]
            early, rest = legs[0][:i], legs[0][i:]
            if gate not in safe and not (
                workshop_enabled(self)
                and gate in self.cfg.get('holding_stations', ())
                and roads.stall_exit(early)
                and self.workshop_match(name, early[0][0])
            ):
                continue
            if job.get('id') in getattr(self, 'material_holds', {}) and any(
                self.workshop_role(b) not in ('stop', 'gate') and b not in ('YOUT', 'GEXT') for _, b in early
            ):
                continue
            if checks:
                claim = tuple(roads.cells(a, b) for a, b in early) + (roads.stop_cells(parking),)
                if checks.blocked(name, claim):
                    continue
            else:
                claim = roads.window_cells(early, parking)
                if self.blocking(name, claim, areas):
                    continue
            # Never approach a waiting line that would obstruct another
            # vehicle's committed return from a workcell.
            if any(
                n != name
                and (
                    not roads.stop_cells(gate).isdisjoint(risk)
                    or not roads.stop_cells(parking).isdisjoint(risk)
                )
                for n, risk in self.work_exits.items()
            ):
                continue
            approach = dict(
                stage='approach',
                goal=gate,
                expected=None,
                motion='staging',
                travel=0.22,
                payload=plan['dock_steps'][0]['payload'],
            )
            section = dict(
                plan,
                goals=[gate, *plan['goals']],
                phases=['approach', *plan['phases']],
                dock_steps=[approach, *plan['dock_steps']],
                approach_stop=gate,
            )
            return [early, rest, *legs[1:]], claim, section
        return None

    def staged_group_choice(self, job, best, offers, bids, following):
        """Do not consume the last independent approach for another return in this batch.

        Only compare actual, otherwise eligible bids for *this* order.
        A free first leg is an opportunity, not a promise that any future
        pallet, parking place or production route will be available.
        """
        if (
            not workshop_enabled(self)
            or not self.cfg.get('zoning')
            or self.policy['mode'] != 'adaptive'
            or len(offers) < 2
            or job['id'] not in self.material_holds
            or job['kind'] != 'transport'
            or not job.get('auto_park')
            or job['spec'].get('robot')
            or self.workshop_role(job['spec']['exit']) != 'wait'
            or not all(o[6].get('approach_stop') and o[6]['goals'][-1] == job['spec']['exit'] for o in offers)
        ):
            return best, None
        group = [
            row
            for row in following[:31]
            if row['id'] in self.material_holds
            and row['received_ns'] == job['received_ns']
            and row['kind'] == 'transport'
            and row.get('auto_park')
            and not row['spec'].get('robot')
            and self.workshop_match(best[1], row['spec']['pickup'])
        ]
        if not group:
            return best, None
        exits = []
        for row in group:
            end = row['spec']['exit']
            if self.workshop_role(end) == 'wait':
                try:
                    exits.append(self.path(row['spec']['target'], end)[1])
                except ValueError:
                    return best, None
        roads = self.roads()
        quotes = {q['robot']: q for q in bids}
        ranked = sorted(offers, key=lambda o: self.bid_order(quotes[o[1]]))
        gates = {}
        for _, name, _, legs, _, _, plan in ranked:
            stop = plan['approach_stop']
            at = roads.stop_cells(stop)
            if any(not at.isdisjoint(exit_area) for exit_area in exits):
                continue
            gates[name] = (stop, at, self.route_area([legs[0]]))

        def remaining(offer):
            # Each following truck must have its own disjoint garage
            # segment. Count a shared stop at most once. The chosen car's
            # remaining work includes its protected return into the garage.
            own = offer[1]
            claim = self.route_area([offer[3][0]])
            tail = self.route_area(offer[3][1:])
            usable = {}
            for n, (gate, at, entry) in gates.items():
                if n == own or gate in usable or not at.isdisjoint(tail) or not entry.isdisjoint(claim):
                    continue
                if any(not used.isdisjoint(entry) for used in usable.values()):
                    continue
                usable[gate] = entry
                if len(usable) == len(group):
                    break
            return tuple(usable)

        baseline = remaining(best)
        if len(baseline) == len(group):
            return best, None
        winner, free = best, baseline
        # Once all following starts can fit, the sorted bids make this
        # the earliest-finishing qualifying offer at the current weights.
        for candidate in ranked:
            if candidate[1] == best[1]:
                continue
            after = remaining(candidate)
            if len(after) > len(free):
                winner, free = candidate, after
                if len(free) == len(group):
                    break
        if winner is best:
            return best, None
        return winner, dict(
            original=best[1],
            selected=winner[1],
            following=[r['id'] for r in group],
            before=list(baseline),
            after=list(free),
            parking=job['spec']['exit'],
            extra_s=round(quotes[winner[1]]['finish_s'] - quotes[best[1]]['finish_s'], 4),
        )

    def earlier_at_gate(self, job, mask, jobs=None, clock=None):
        """A departure must not acquire a new extension ahead of a stopped peer."""
        if not self.cfg.get('zoning'):
            return None
        clock = time.time() if clock is None else clock
        peers = getattr(self, 'gate_contenders', ()) if jobs is None else jobs
        rank = business_rank(job, clock, self.policy)[0]
        for other in peers:
            if other['state'] != 'awaiting_road' or other['id'] == job['id'] or other.get('bay_stop'):
                continue
            if other.get('material_stage') and not other['material_stage'].get('release'):
                # A truck waiting for physical stock cannot claim its parent's workcells.
                continue
            prior = business_rank(other, clock, self.policy)[0]
            if rank[:2] < prior[:2]:
                continue
            if not mask.isdisjoint(self.route_area(other['legs'][1:])):
                return dict(
                    candidate=job['id'],
                    waiting=other['id'],
                    ns=time.perf_counter_ns(),
                    own=rank,
                    earlier=prior,
                    stop_ns=other['approach_receipt']['stopped_ns'],
                )
        return None

    def prepare_sections(self, jobs):
        self.gate_contenders = [j for j in jobs if j['state'] == 'awaiting_road']
        self.work_exits = {}
        for j in jobs:
            if j.get('vehicle') and j.get('approach_stop') and not j['leg']:
                self.work_exits[j['vehicle']] = self.route_area(j['legs'][1:])

    def route_area(self, legs):
        roads = self.roads()
        return CellMask.combine(roads.cells(a, b) for leg in legs for a, b in leg)

    def stop_approach(self, j, u, p, states):
        node = j['approach_stop']
        require(
            self.cfg.get('zoning')
            and j['goals'][0] == node == j['legs'][0][-1][1]
            and j['dock_steps'][0].get('motion') == 'staging'
            and idle_queue(p)
            and load_matches(p['fork'])
            and load_matches(u.wire.call(1028))
            and all(v == 4 for v in states),
            '入口停车、回读或货物状态不符',
        )
        self.check_intent(j, 0, j['segments'])
        stamp = time.perf_counter_ns()
        if 'approach_receipt' in j:
            self.recheck_approach(j, u, p)
        self.save(
            j,
            'awaiting_road',
            '已在入口外停稳，未授予下一段',
            progress=states,
            approach_receipt=dict(
                station=node,
                vehicle=u.name,
                grant=j['grant'],
                map_id=self.mid,
                ids=[s['task_id'] for s in j['segments']],
                stopped_ns=stamp,
                push=p['create_on'],
            ),
        )

    def recheck_approach(self, j, u, p, *, active=False):
        node = j['approach_stop']
        receipt = j['approach_receipt']
        require(
            j['kind'] == 'transport'
            and j['leg'] == 0
            and node == receipt['station'] == j['goals'][0]
            and receipt['vehicle'] == u.name == j['vehicle']
            and receipt['grant'] == j['grant']
            and receipt['map_id'] == self.mid
            and receipt['ids'] == [s['task_id'] for s in j['segments']]
            and self.at(p, node)
            and stationary(p)
            and idle_queue(p)
            and load_matches(p['fork'])
            and statuses(p).get(receipt['ids'][-1]) == 4
            and j['progress'] == [4] * len(j['segments']),
            '入口等待期间车、货、位置或队列发生变化',
        )
        if active:
            u.guard(loaded=False, reserve_soc=j['reserve_soc'])
            self.verify_map(u, p)
            self.check_intent(j, 0, j['segments'])
            self.verify_active(u)
            self.verify_roads(u)
            self.verify_obstacles(j, u)
            current = u.wire.call(1004)
            require(
                self.at(current, node)
                and matching_position(p, current)
                and all(v == 4 for v in self.read_segments(u, j, p)),
                '入口停点或原段终态未确认',
            )

    def garage_prefix(self, path):
        """Return the last reachable garage stop before the first production edge."""
        limit = 0
        for i, (_, end) in enumerate(path[:-1], 1):
            if self.workshop_role(end) not in ('stop', 'gate') and end != 'YOUT':
                break
            if end in WORK_APPROACH:
                limit = i
        return limit

    def advance_after_delivery(self, j, u, areas, release):
        """Use at most one extra garage permit while the main aisle is still blocked."""
        stage = j.get('material_stage') or {}
        if (
            not workshop_enabled(self) or not release or not release.get('parked')
            or release.get('grant') != stage.get('grant') or release.get('vehicle') != stage.get('vehicle')
            or not (stage.get('forecast') or {}).get('joint_exit')
            or j.get('garage_pass') or j.get('rotation_id') or j.get('bay_pair')
            or j.get('leg') != 0 or j['state'] != 'awaiting_road'
            or self.controls['zones'] or self.barrier_cells or self.reservations
            or self.deferred_path or self.road_holds or self.stop.is_set()
            or u.name in self.busy or j.get('cancel') or j.get('change')
            or not j.get('approach_receipt') or j.get('completed_legs')
        ):
            return False
        path = j['legs'][1]
        # Never cross the first production edge. A later permit still needs
        # the final position check and both independent bin observations.
        limit = self.garage_prefix(path)
        if not limit:
            return False
        name = u.name
        roads = self.roads()
        node = path[limit - 1][1]
        claim = roads.window_cells(path[:limit], j['goals'][-1])
        if self.blocking(name, claim, areas) or any(
            peer != name and not claim.isdisjoint(mask) for peer, mask in self.work_exits.items()
        ):
            return False
        self.check_workshop_grant(j, name)
        self.recheck_approach(j, u, u.observe(), active=True)
        self.verify_fleet_control(name, claim)
        import uuid

        new = uuid.uuid4().hex
        j['garage_pass'] = dict(
            start=j['start'], station=j['approach_stop'], vehicle=name, grant=j['grant'],
            receipt=j.pop('approach_receipt'), segments=j['segments'], delivery=dict(release),
            map_id=self.mid, destination=node, successor=new, checked_ns=time.perf_counter_ns(),
        )
        j['start'] = j['approach_stop']
        j['grant'] = stage['authority'] = new
        j['approach_stop'] = j['goals'][0] = j['dock_steps'][0]['goal'] = node
        j['legs'][0], j['legs'][1] = path[:limit], path[limit:]
        self.work_exits[name] = self.route_area(j['legs'][1:])
        areas[name] = claim
        self.dispatch_leg(j, u)
        return True

    def admit_sections(self, jobs, areas, waits):
        if not self.cfg.get('zoning'):
            return
        clock = time.time()
        waiting = [j for j in jobs if j['state'] == 'awaiting_road' and not j.get('bay_stop')]
        waiting.sort(
            key=lambda j: (
                business_rank(j, clock, self.policy)[0][:2],
                j['approach_receipt']['stopped_ns'],
                j['received_ns'],
            )
        )
        by_id = {j['id']: j for j in jobs}
        for j in waiting:
            if j.get('rotation_id') and not self.ready_dock_cycle(j, jobs):
                continue
            name = j['vehicle']
            u = self.units[name]
            stage = j.get('material_stage')
            if stage:
                release = self.material_release(j, by_id)
                if not release:
                    self.waiting[j['id']] = '空载停稳，等待 ' + stage['job'] + ' 卸货并清场'
                    continue
            claim = self.work_exits[name]
            blockers = self.blocking(name, claim, areas)
            paired = self.pair_candidate(j, jobs, areas, blockers, claim) if blockers else None
            if blockers and not paired:
                if stage and self.advance_after_delivery(j, u, areas, release):
                    continue
                waits[name] = dict(blockers=blockers, job=j['id'])
                self.waiting[j['id']] = '入口 ' + j['approach_stop'] + '，等候 ' + ','.join(blockers) + ' 清场'
                continue
            self.recheck_approach(j, u, u.observe(), active=True)
            self.verify_fleet_control(name, claim)
            if stage:
                try:
                    bins = [
                        self.bin_state(u, stage['source'], True),
                        self.bin_state(u, stage['target'], False),
                    ]
                except (OSError, ValueError) as exc:
                    self.waiting[j['id']] = '待料停点未获放行，' + str(exc)
                    continue
                stage.update(bins=bins, release=release, rechecked_ns=time.perf_counter_ns())
                if not release.get('parked'):
                    j['cleared_before_park'] = [release]
            j['approach_receipt']['released_ns'] = time.perf_counter_ns()
            j.setdefault('completed_legs', []).append(j['segments'])
            j['leg'] = 1
            if paired:
                self.bind_bays(paired, j, areas, claim)
            areas[name] = claim
            self.dispatch_leg(j, u)
