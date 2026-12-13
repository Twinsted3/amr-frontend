"""Per planning epoch only. No physical grants or expiry-based release."""
from collections import Counter
from math import inf


class ResourceWindow:
    def __init__(self, fleet, now, scale, absent):
        self.fleet, self.now, self.scale = fleet, now, scale
        self.busy = {}
        self.reservations = {}
        self.projections = {}
        self.absent = absent
        for key, claim in fleet.workstations.items():
            self.busy[key] = (claim['robot'], claim['phase'], claim['job'])
        for key, owner in fleet.destinations.items():
            self.busy.setdefault(key, (owner, 'destination', fleet.robots[owner].job))
        for key, owner in fleet.chargers.items():
            self.busy[key] = (owner, 'charging', fleet.robots[owner].job)
        for job in fleet.jobs.values():
            if job.state == 'QUEUED' and job.next_robot and job.plan:
                self.reserve(job)

    def reserve(self, job):
        for node in self.fleet.remaining_stops(job):
            self.reservations.setdefault(node, {})[job.id] = (
                job.next_robot, max(0., (job.plan['finish']-self.now)*self.scale),
                'committed' if job.promise else 'predicted')

    def duration(self, station, phase='reserved'):
        fleet = self.fleet
        profile = fleet.graph.workcells.get(station)
        if profile:
            def travel(nodes):
                return sum(fleet.graph.edges[edge][1] for edge in zip(nodes, nodes[1:])) / .28
            entering = (travel(profile.maneuver) if phase in ('reserved','maneuvering') else 0.)
            if phase in ('reserved','maneuvering','ingressing'):
                entering += travel(profile.ingress)
            return entering, profile.service_s if phase != 'egressing' else 0., travel(profile.egress)
        return 0., (0. if phase == 'departing' else fleet.policy['handling_s']), max(3., self.scale)

    def remaining(self, node):
        owner, phase, key = self.busy[node]
        fleet = self.fleet
        job = fleet.jobs.get(key)
        r = fleet.robots[owner]
        if (owner in self.absent or phase == 'uncertain' or r.blocked or not r.station
                or r.dispatch_state != 'enabled' or self.now-r.seen > fleet.freshness):
            return inf
        if phase == 'charging':
            return fleet.charge_forecasts.get(node, inf)
        if phase == 'destination':
            return max(self.scale, (job.plan.get('finish', self.now)-self.now)*self.scale) if job else inf
        remaining = sum(self.duration(node, phase))
        if job and phase == 'handling':
            remaining -= min(max(0., (self.now-job.ready_at+fleet.handling_seconds)*self.scale),
                             self.duration(node,phase)[1])
        if phase == 'reserved':
            cell = fleet.graph.workcells.get(node)
            try:
                remaining += fleet.dispatch_distance(r.station, cell.approach if cell else node)/fleet.vehicle_costs(r)[0]
            except ValueError:
                return inf
            if job and job.index == 0 and node == job.goals[-1]:
                remaining += sum(self.duration(job.goals[0]))
        return remaining

    def project(self, name, job, start, drive, traffic):
        fleet = self.fleet
        stops = fleet.remaining_stops(job)
        queue, service_delta, events = 0., 0., []
        handling = fleet.vehicle_costs(fleet.robots[name])[4] if job.kind == 'transport' else 0.
        speed = fleet.vehicle_costs(fleet.robots[name])[0]
        # Driving already contains dock lane distance. Only replace its speed and service time.
        for index, node in enumerate(stops):
            cell = fleet.graph.workcells.get(node)
            if not cell and node not in self.busy and node not in self.reservations:
                continue
            entering, service, exit_s = self.duration(node)
            if job.kind != 'transport' or node not in job.goals:
                entering = service = exit_s = 0.
            arrival = start + traffic + max(0., drive-handling)*(index+1)/len(stops) + queue + service_delta
            if cell:
                nominal = (entering+exit_s)*.28/speed
                arrival = max(start, arrival-nominal)
                service_delta += entering+service+exit_s-nominal
            release = 0.
            if node in self.busy and self.busy[node][0] != name:
                if node not in self.projections:
                    self.projections[node] = self.remaining(node)
                release = self.projections[node]
            # A tentative reservation is not a physical barrier. Only earlier commitments queue here.
            for key, (robot, until, status) in self.reservations.get(node, {}).items():
                if key != job.id and robot != name and status == 'committed':
                    release = max(release, until)
            wait = max(0., release-arrival)
            queue += wait
            end = arrival+wait+entering+service
            events.append(dict(station=node, arrival_s=arrival, queue_s=wait, entering_s=entering,
                               service_s=service, handled_s=end, exit_s=exit_s, release_s=end+exit_s))
        if any(n in fleet.graph.workcells for n in stops):
            service_delta -= handling
        return drive + service_delta, traffic+queue, events


def parking_cost(fleet, positions, now):
    """Opportunity cost in metres, with a bound on extra travel to relieve a zone."""
    policy = fleet.workload_charging
    if policy is None:
        return None
    demand = Counter(policy.group(fleet.remaining_stops(j)[0]) for j in fleet.jobs.values()
                     if j.state == 'QUEUED' and j.kind in ('move','transport','standby'))
    ready = Counter(policy.group(positions[n]) for n,r in fleet.robots.items()
                    if n in positions and not r.job and not r.blocked and r.dispatch_state=='enabled'
                    and r.soc is not None and r.soc >= fleet.low_soc and now-r.seen <= fleet.freshness)
    def score(origin, bay, distance):
        zone = policy.group(bay)
        source = policy.group(origin)
        if not zone or zone == source or ready[source] <= policy.protected_ready:
            return distance
        gap = min(3, max(0, demand[zone]+policy.protected_ready-ready[zone]))
        return distance + 2. - gap*5.
    return score
