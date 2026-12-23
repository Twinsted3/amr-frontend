"""Workshop approach permits: a stopped, verified handoff before a contested production aisle."""
import math
import time

from field.robokit_evidence import require, stationary, matching_position, load_matches, statuses
from field.robokit_roads import CellMask, WORK_APPROACH
from field.robokit_site import idle_queue
from field.robokit_policy import business_rank


class CandidateAreas:
    """Exact intersections within one order's immutable candidate comparison.

    One road sweep can occur in dozens of overlapping offers. Compute each
    intersection once. Never cache release state, a winning offer or a grant.
    """

    def __init__(self, areas):
        self.areas = tuple(areas.items())
        self.hits = {}

    def blocked(self, name, parts):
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
            and self.lab
            and j.get('dock_heights')
            and j['kind'] == 'transport'
            and not self.controls['zones']
            and not self.barrier_cells
            and not self.reservations
        ):
            return CandidateAreas(areas)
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
                self.lab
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
