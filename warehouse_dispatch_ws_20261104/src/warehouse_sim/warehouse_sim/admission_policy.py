"""Rolling business admission ahead of hard workstation and road reservations."""
from collections import Counter


def next_window(fleet, pending, positions, zones, now, *, limit=96, window_slack=2):
    """Use overlap between expected job demand and current regional capacity.

    No resource is granted here. The fleet solver and the traffic executor
    still acquire exclusive stations and swept road segments.
    """
    station_zones = {}
    capacity = {}
    for name, (stations, _, users, places) in zones.items():
        capacity[name] = max(places - len(users), 0)
        for station in stations:
            station_zones.setdefault(station, set()).add(name)
    incoming = Counter()
    for robot, command in pending.items():
        goal = command['goal']
        for name in station_zones.get(goal, ()):
            if name not in station_zones.get(positions[robot], ()):
                incoming[name] += 1
    queue = sorted((job for job in fleet.jobs.values() if job.state == 'QUEUED' and job.kind != 'charge'),
                   key=lambda job: (fleet.scheduling_priority(job, now)[0], job.created, job.id))
    allowed = set()
    offered = Counter()
    for job in queue:
        if len(allowed) >= limit:
            job.reason = '等待下一轮滚动派单'
            continue
        stops = fleet.remaining_stops(job)
        # Keep several compatible bids for the same station, but stop a full
        # station backlog from occupying an entire solver iteration.
        contested = [station for station in stops if (
            station in fleet.destinations or (station in fleet.workstations
            and fleet.workstations[station]['phase'] != 'departing'))]
        if contested and (not job.next_robot or job.admission.get('mode') in ('batch','rolling')):
            job.reason = '等待取放货位释放'
            continue
        areas = set().union(*(station_zones.get(station, ()) for station in stops))
        ready = [name for name in areas if incoming[name] < capacity[name] + window_slack]
        if len(ready) != len(areas) and fleet.scheduling_priority(job, now)[0] > 2:
            job.reason = '等待目标区域释放通行容量'
            continue
        if any(offered[station] >= window_slack for station in stops):
            job.reason = '同一工位已有本轮候选任务'
            continue
        allowed.add(job.id)
        offered.update(set(stops))
        incoming.update(areas)
    return allowed


def parking_for_idle_workstations(fleet, positions, homes, unavailable, *, blocked_idle=(), closed=(), now=None, blocked_route=None):
    """Offer nearby parking to an idle truck physically blocking queued work."""
    demand = {station for job in fleet.jobs.values() if job.kind == 'transport'
              and job.state in ('QUEUED', 'EXECUTING', 'NEXT_LEG', 'HANDLING')
              for station in fleet.remaining_stops(job)}
    if now is not None:
        demand.update(j.goals[-1] for j in fleet.jobs.values() if j.kind in ('move','standby')
                      and j.state=='QUEUED' and now-j.created>=10 and j.goals)
    for name in blocked_idle:
        demand.add(positions[name])
    reserved = set(positions.values()) | set(fleet.destinations) | demand
    if blocked_idle:
        reserved.update(j.goals[-1] for j in fleet.jobs.values() if j.state in ('QUEUED','EXECUTING') and j.goals)
    waiting_for_parking = {job.requested_robot for job in fleet.jobs.values()
                           if job.kind == 'return' and job.state == 'QUEUED'}
    options = {station for station in homes.values() if station.startswith(('HOME_', 'PP_'))} - reserved
    if blocked_idle or getattr(fleet,'regional_parking', False):
        options.update(n for n in fleet.graph.stations if n.startswith(('PP_', 'RING_PARK_')) and n not in reserved)
    if closed:
        options.difference_update(n for n in options.copy() if not any((p,n) not in closed for p,_ in fleet.graph.incoming(n)))
    cost = None
    if getattr(fleet, 'regional_parking', False) and now is not None:
        from warehouse_sim.resource_window import parking_cost
        cost = parking_cost(fleet, positions, now)
    parking = {}
    ordered = sorted(blocked_idle) + [name for name in positions if name not in blocked_idle]
    for name in ordered:
        station = positions[name]
        robot = fleet.robots[name]
        if (station not in demand or name in unavailable or name in waiting_for_parking or robot.job
                or robot.blocked or robot.dispatch_state != 'enabled' or robot.soc is None or robot.soc < fleet.low_soc):
            continue
        forbidden = frozenset(closed)
        if name in blocked_idle and blocked_route:
            forbidden = forbidden | blocked_route(name)
        reachable = []
        for bay in sorted(options):
            try:
                if cost:
                    from warehouse_sim.route_graph import forklift_footprint
                    _, distance = fleet.graph.vehicle_bid_route(
                        station,bay,forklift_footprint(robot.model),forbidden | fleet.dispatch_closed_edges | fleet.graph.workcell_edges,
                        start_yaw=fleet.route_headings.get(name),no_stop_stations=fleet.route_no_stop_stations)
                    escape, reserve = fleet.charger_escape(bay,robot=robot,now=now)
                    if robot.soc < reserve + (distance+escape)*fleet.vehicle_costs(robot)[2]:
                        continue
                elif forbidden:
                    _, distance = fleet.graph.bid_route(station, bay, forbidden | fleet.dispatch_closed_edges)
                else:
                    distance = fleet.dispatch_distance(station, bay)
            except ValueError:
                continue
            if cost and (not fleet.charger_movement_ready(name, now)
                         or robot.soc - distance*fleet.vehicle_costs(robot)[2] < fleet.policy['reserve_soc']):
                continue
            reachable.append((cost(station, bay, distance) if cost else distance, bay))
        if reachable:
            _, bay = min(reachable)
            parking[name] = bay
            options.remove(bay)
    return parking
