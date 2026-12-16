"""Bounded rolling insertion for Fleet. Predictions never acquire physical resources."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import time

from warehouse_sim import task_trace as trace
from warehouse_sim.assignment import match_jobs


@dataclass(frozen=True)
class RollingPolicy:
    depth: int = 3
    horizon_s: float = 1200.
    freeze_s: float = 20.
    top_k: int = 10
    append_only: bool = False
    incremental_cost: bool = True
    adaptive_priority: bool = True
    local_exchange: bool = False
    cross_vehicle: bool = False
    adaptive_depth: bool = False
    resource_windows: bool = False
    risk_limited_orders: bool = False

    def __post_init__(self):
        if type(self.depth) is not int or not 1 <= self.depth <= 5:
            raise ValueError('plan depth must be 1..5')
        if type(self.top_k) is not int or not 0 <= self.top_k <= 1000:
            raise ValueError('top_k must be 0..1000; zero evaluates all candidates')
        if not (0 <= self.freeze_s <= self.horizon_s <= 7200 and self.horizon_s > 0):
            raise ValueError('invalid rolling horizon')


def queues(fleet):
    result = defaultdict(list)
    for job in fleet.jobs.values():
        if job.state == 'QUEUED' and job.next_robot and job.plan:
            result[job.next_robot].append(job)
    for queue in result.values():
        queue.sort(key=lambda j: (j.plan['position'], j.created, j.id))
    return result


class PlanWindow:
    """A single calculation epoch; route and release caches expire with its input snapshot."""
    def __init__(self, fleet, now, absent, policy):
        self.fleet, self.now, self.absent, self.policy = fleet, now, set(absent), policy
        self.queues = queues(fleet)
        self.charging = fleet.reservation_vehicle_sets()[1]
        self.origins, self.legs, self.escapes = {}, {}, {}
        self.baselines = {}
        self.scale = getattr(fleet, 'plan_seconds_per_unit', 1.)
        self.resources = None
        self.timelines = {}
        if fleet.graph.workcells or policy.resource_windows:
            from warehouse_sim.resource_window import ResourceWindow
            self.resources = ResourceWindow(fleet, now, self.scale, self.absent)
        self.demand = Counter(fleet.remaining_stops(j)[0] for j in fleet.jobs.values()
                              if j.state=='QUEUED' and j.kind in ('transport','move','standby'))

    def origin(self, name):
        fleet, robot = self.fleet, self.fleet.robots[name]
        if (name in self.absent or name in fleet.unavailable or robot.blocked
                or robot.dispatch_state != 'enabled' or robot.station is None or robot.soc is None
                or self.now - robot.seen > fleet.freshness):
            raise ValueError('unavailable')
        if name in self.charging or not fleet.charger_movement_ready(name, self.now):
            raise ValueError('charging')
        if name not in self.origins:
            pose = fleet.reservation_pose(name, robot)
            if pose is None:
                raise ValueError('busy_transition')
            self.origins[name] = pose
        return self.origins[name]

    def leg(self, name, start, yaw, job):
        fleet, robot = self.fleet, self.fleet.robots[name]
        stops = fleet.remaining_stops(job)
        key = (robot.model, start, yaw, stops, job.kind, job.requirements.get('pallet'), tuple(sorted(robot.performance.items())))
        if key not in self.legs:
            legs = []
            if self.resources and job.kind == 'transport' and fleet.graph.workcells.keys() & set(stops):
                empty, loaded, route = fleet.workcell_trip(start, stops, robot, job.requirements.get('pallet'),
                                                           yaw, loaded=False, legs=legs)
            else:
                empty, loaded = fleet.dispatch_trip(start, stops, transport=job.kind == 'transport',
                                                     robot=robot, pallet=job.requirements.get('pallet'), yaw=yaw)
            es, ls, ee, le, service = fleet.vehicle_costs(robot)
            travel = empty / es + loaded / ls + (service if job.kind == 'transport' else 0.)
            wait = 0.
            if fleet.edge_wait_s and legs:
                wait = max((fleet.edge_wait_s.get(e,0.) for e in zip(route, route[1:])),default=0.)
            elif fleet.edge_wait_s:
                for a, b in zip((start, *stops), stops):
                    route, _ = fleet.graph.bid_route(a, b, fleet.dispatch_closed_edges)
                    wait = max(wait, max((fleet.edge_wait_s.get(edge, 0.) for edge in zip(route, route[1:])), default=0.))
            burn = empty * ee + loaded * le
            if fleet.energy:
                burn = max(burn, fleet.energy.burn(empty, loaded, fleet.dock_distance(job), service,
                                                   2 if job.kind == 'transport' else 0))
            self.legs[key] = travel, wait, burn, empty, [m/(ls if load else es) for m,load in legs]
        return self.legs[key]

    def project(self, name, chain):
        fleet, robot = self.fleet, self.fleet.robots[name]
        station, yaw, clock, energy = self.origin(name)
        travel = wait = late = empty = 0.
        times = []
        for job in chain:
            if job.requested_robot not in (None, name) or job.transfer_from == name or not fleet.vehicle_fits(job, robot):
                raise ValueError('incompatible')
            drive, traffic_wait, burn, empty_m, legs = self.leg(name, station, yaw, job)
            # A known busy station is a prediction, never an early booking.
            if self.resources:
                drive, delay, events = self.resources.project(name, job, clock, drive, traffic_wait, legs)
                if not math.isfinite(delay):
                    raise ValueError('release_unknown')
                self.timelines[name,job.id] = events
            else:
                service_wait = max((fleet.policy['handling_s'] for stop in fleet.remaining_stops(job)
                                    if fleet.workstations.get(stop, {}).get('robot') not in (None, name)), default=0.)
                delay = max(traffic_wait, service_wait)
            start = clock
            clock += drive + delay
            if fleet.energy:
                burn += fleet.energy.burn(waiting=delay)
            energy += burn
            travel += drive
            wait += delay
            empty += empty_m
            station = job.goals[-1]
            if station in fleet.graph.workcells:
                station = fleet.graph.workcells[station].clearance
            yaw = fleet.graph.stations[station].get('dir')
            escape_key = (station, robot.model, tuple(sorted(robot.performance.items())))
            if escape_key not in self.escapes:
                self.escapes[escape_key] = fleet.charger_escape(station, robot=robot, now=self.now)
            escape, reserve = self.escapes[escape_key]
            if not math.isfinite(escape):
                raise ValueError('unreachable')
            if robot.soc - (energy - burn) < fleet.low_soc or robot.soc - energy < reserve + escape * fleet.vehicle_costs(robot)[2]:
                raise ValueError('energy')
            if clock > self.policy.horizon_s:
                raise ValueError('time_horizon')
            deadline = job.requirements.get('deadline_s')
            if deadline is not None:
                late += max(0., (self.now-job.created)*self.scale + clock - deadline)
            times.append((self.now + start/self.scale, self.now + clock/self.scale))
        return (travel, wait, energy, late, empty), times

    def promise_feasible(self, name, chain):
        totals, eta = self.project(name, chain)
        if not self.policy.risk_limited_orders:
            return True
        remaining = max(0., eta[-1][0]-self.now)*self.scale
        margin = self.fleet.robots[name].soc - totals[2] - self.origin(name)[3]
        return (remaining <= min(120., self.policy.horizon_s/4)
                and name not in self.fleet.waiting_robots and margin >= self.fleet.low_soc
                and not any(e['queue_s'] > self.policy.freeze_s for e in self.timelines.get((name,chain[-1].id), [])))

    def options(self, job, names, rejected):
        bids = []
        fleet = self.fleet
        for name in names:
            chain = self.queues[name]
            limit = self.policy.depth
            if self.policy.adaptive_depth and chain:
                remaining = max(0., (chain[-1].plan['finish']-self.now)*self.scale)
                if remaining > .5*self.policy.horizon_s or name in fleet.waiting_robots:
                    limit = min(limit,2)
            if len(chain) >= limit:
                rejected['slot_full'] += 1
                continue
            try:
                if name not in self.baselines:
                    self.baselines[name] = self.project(name, chain)
                base, times = self.baselines[name]
            except ValueError as exc:
                rejected[str(exc)] += 1
                continue
            fixed = max((i+1 for i,j in enumerate(chain) if j.promise or
                         j.plan.get('start', math.inf) <= self.now + self.policy.freeze_s/self.scale), default=0)
            start = len(chain) if self.policy.append_only else fixed
            best = None
            for index in range(start, len(chain)+1):
                proposed = chain[:index] + [job] + chain[index:]
                try:
                    totals, eta = self.project(name, proposed)
                except ValueError as exc:
                    rejected[str(exc)] += 1
                    continue
                dt, dw, de, dl, distance = (b-a for a,b in zip(base, totals))
                weights = fleet.policy_state['weights']
                # Seconds at configured speed and marginal SOC replacement penalty.
                demand = max(0, self.demand[self.origin(name)[0]] - self.demand[proposed[-1].goals[-1]])
                parts = dict(travel=dt, wait=dw, energy=de*fleet.policy['battery_penalty_s'], late=dl,
                             balance=2*len(chain)+1, switch=len(chain)-index,
                             region=distance/fleet.vehicle_costs(fleet.robots[name])[0] + min(30.,float(demand)))
                cost = (weights['travel']*dt + weights['congestion']*dw + weights['energy']*parts['energy']
                        + dl + parts['balance'] + parts['switch'] + .05*parts['region'])
                if self.fleet.eta_profile=='freight-20s':
                    # A cheap insertion behind a long busy prefix still delays this order.
                    cost += .20*max(0.,(eta[index][0]-self.now)*self.scale)
                if not self.policy.incremental_cost:
                    cost = (eta[index][1] - self.now)*self.scale
                # Prefer a smaller urgent completion time among viable insertion points.
                if fleet.scheduling_priority(job, self.now)[0] <= 2:
                    cost += (eta[index][1] - self.now)*self.scale
                bid = dict(robot=name, cost=min(1e9,max(0.,cost)), position=index, eta=eta, parts=parts)
                if best is None or (bid['cost'], -index) < (best['cost'], -best['position']):
                    if self.resources:
                        bid['resources'] = self.timelines.get((name,job.id), [])
                    best = bid
            if best is not None:
                bids.append(best)
        return bids

    def ranked(self, job):
        point = self.fleet.graph.stations[self.fleet.remaining_stops(job)[0]]['pos']
        def lower(name):
            robot = self.fleet.robots[name]
            chain = self.queues[name]
            anchor = chain[-1].goals[-1] if chain else robot.station
            if not anchor:
                return math.inf
            pos = self.fleet.graph.stations[anchor]['pos']
            return math.hypot(point['x']-pos['x'], point['y']-pos['y']) / self.fleet.vehicle_costs(robot)[0]
        return sorted((name for name, robot in self.fleet.robots.items() if
                       job.requested_robot in (None, name) and self.fleet.vehicle_fits(job, robot) and
                       self.fleet.graph.component.get(robot.station)==self.fleet.graph.component.get(self.fleet.remaining_stops(job)[0])),
                      key=lambda n: (lower(n), n))

    def revise_suffixes(self, deadline):
        def score(name, chain):
            (travel,wait,energy,late,empty),eta = self.project(name,chain)
            urgent = sum((times[1]-self.now)*self.scale for j,times in zip(chain,eta)
                         if self.fleet.scheduling_priority(j,self.now)[0]<=2)
            return travel + wait + energy*self.fleet.policy['battery_penalty_s'] + late + urgent, eta

        def movable(job):
            return not job.promise and (job.plan['start']-self.now)*self.scale>self.policy.freeze_s

        attempts = 0
        for name, chain in list(self.queues.items()):
            if not chain or not movable(chain[-1]):
                continue
            alternatives = []
            if self.policy.local_exchange and len(chain)>1 and movable(chain[-2]):
                alternatives.append((name, chain[:-2]+[chain[-1],chain[-2]], None))
            if self.policy.cross_vehicle:
                for other in self.ranked(chain[-1])[:3]:
                    if other!=name and len(self.queues[other])<self.policy.depth:
                        alternatives.append((other,chain[:-1],self.queues[other]+[chain[-1]]))
            for other, first, second in alternatives:
                if attempts>=24 or time.perf_counter()>=deadline:
                    return
                attempts+=1
                try:
                    old,_ = score(name,chain)
                    new,eta = score(name,first)
                    if second is not None:
                        before,_ = score(other,self.queues[other])
                        after,other_eta = score(other,second)
                        old,new=old+before,new+after
                    if new+1. >= old:
                        continue
                except ValueError:
                    continue
                changes=[(name,chain,first,eta)]
                if second is not None:
                    changes.append((other,self.queues[other],second,other_eta))
                for vehicle,original,revised,times in changes:
                    original[:] = revised
                    for i,(j,(start,end)) in enumerate(zip(revised,times)):
                        if j.next_robot!=vehicle:
                            self.fleet.book_next_vehicle(j,vehicle)
                        j.plan.update(position=i,start=start,finish=end)
                self.fleet.emit('mutable_plan_revised', robot=name, other=other, improvement_s=old-new)
                break

    def allocate(self, jobs, deadline):
        ordered = sorted(jobs, key=lambda j:(self.fleet.scheduling_priority(j, self.now)[0], j.created, j.id))
        while ordered and time.perf_counter() < deadline:
            tier = self.fleet.scheduling_priority(ordered[0], self.now)[0]
            size = min(12, next((i for i,j in enumerate(ordered) if self.fleet.scheduling_priority(j,self.now)[0]!=tier), len(ordered)))
            window, ordered = ordered[:size], ordered[size:]
            offers, tails, reasons = {}, {}, defaultdict(Counter)
            for job in window:
                names = self.ranked(job)
                k = len(names) if tier <= 2 or not self.policy.top_k else self.policy.top_k
                offers[job.id] = self.options(job, names[:k], reasons[job.id])
                tails[job.id] = names[k:]
                if not names:
                    reasons[job.id]['incompatible'] += 1
            def solve():
                return match_jobs([dict(id=j.id, bids=offers[j.id]) for j in window if offers[j.id]])
            chosen = solve()
            if len(chosen) < len(window) and any(tails.values()):
                for job in window:
                    offers[job.id].extend(self.options(job, tails[job.id], reasons[job.id]))
                chosen = solve()
            retry = []
            for j in window:
                name = chosen.get(j.id)
                if not name:
                    if offers[j.id] and chosen:
                        retry.append(j)
                    j.admission = dict(state='waiting', reasons=dict(reasons[j.id]) or {'window_contention':1})
                    continue
                bid = next(b for b in offers[j.id] if b['robot'] == name)
                chain = self.queues[name]
                chain.insert(bid['position'], j)
                self.fleet.book_next_vehicle(j, name)
                j.admission = dict(state='planned', mode='rolling', reasons=dict(reasons[j.id]))
                j.plan = dict(components_s=bid['parts'], cost=bid['cost'])
                residual = 0.
                current = self.fleet.jobs.get(self.fleet.robots[name].job)
                if current:
                    base_s=self.origin(name)[2]
                    residual=self.fleet.calibrated_eta(current,base_s)-base_s
                for i, (member, (start, end)) in enumerate(zip(chain, bid['eta'])):
                    leg_s = (end-start)*self.scale
                    residual += self.fleet.calibrated_eta(member,leg_s)-leg_s
                    forecast = end + residual/self.scale
                    member.plan.update(position=i,start=start,finish=end,forecast_finish=forecast)
                    if trace.stream:
                        trace.record('plan_eta',job=member.id,robot=name,model=self.now,
                                     raw_finish=end,forecast_finish=forecast,scale=self.scale)
                if self.resources:
                    j.plan['resource_windows'] = bid.get('resources', [])
                    self.resources.reserve(j)
                self.baselines.pop(name, None)
            ordered = retry + ordered
        for job in ordered:
            job.admission = dict(state='waiting', reasons={'admission_budget':1})


def plan_jobs(fleet, jobs, now, absent, policy, budget_s=.25):
    jobs = [j for j in jobs if j.state=='QUEUED' and not j.next_robot and j.kind in ('move','standby','transport')]
    if not jobs:
        return
    if fleet.dispatch_paused:
        for j in jobs:
            j.admission = dict(state='waiting', reasons={'dispatch_paused':1})
        return
    window = PlanWindow(fleet, now, absent, policy)
    deadline = time.perf_counter()+budget_s
    window.allocate(jobs, deadline)
    if policy.local_exchange or policy.cross_vehicle:
        window.revise_suffixes(deadline)

