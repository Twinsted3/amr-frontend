"""Stop-to-stop planning for an isolated fleet. Physical claims outlive all estimates."""
from dataclasses import dataclass
from functools import lru_cache


from warehouse_sim.route_graph import (FORKLIFT_MODEL, RouteError, forklift_footprint, heading_change,
                                       occupied_cells)
from warehouse_sim.traffic_policy import TrafficStops

VIRTUAL_RADIUS_M = 2.3


@dataclass
class Passage:
    nodes: tuple
    points: list
    cells: set
    resources: frozenset
    distance: float
    reverse: bool


class TrafficAuthority:
    def __init__(self, graph, config):
        self.graph = graph
        self.model = config.get('geometry', 'virtual_disc')
        if self.model not in ('virtual_disc', FORKLIFT_MODEL):
            raise ValueError('unknown candidate geometry')
        self.stations = frozenset(config['stops'])
        bays = frozenset(config.get('yield_bays', ()))
        if not bays <= self.stations:
            raise ValueError('yield bays must be authorized holding points')
        self.stops = TrafficStops(self.stations, bays, frozenset(graph.stations) - self.stations)
        self.closed = self.edges(config.get('closed_edges', []))
        self.resources = {}
        for name, rule in config.get('traffic_resources', {}).items():
            if set(rule) - {'stations', 'edges', 'capacity', 'clearance'}:
                raise ValueError(f'unknown traffic resource field: {name}')
            capacity = rule.get('capacity', 1)
            members = frozenset(rule.get('stations', ()))
            edges = self.edges(rule.get('edges', []))
            guards = set(rule.get('clearance', ()))
            if (not (members or edges) or not (members | guards) <= graph.stations.keys()
                    or type(capacity) is not int or capacity < 1 or (guards and capacity != 1)):
                raise ValueError(f'invalid traffic resource: {name}')
            clearance = set()
            for station in guards:
                p = graph.stations[station]['pos']
                clearance.update(occupied_cells([(p['x'], p['y'])], radius=VIRTUAL_RADIUS_M))
            self.resources[name] = (capacity, members, edges, clearance)

        self.turn_locks = {}
        for node, compatible in config.get('compatible_turns', {}).items():
            if node not in graph.stations or node in self.stations:
                raise ValueError('junction must be a non-stopping map point')
            turns = sorted((a, node, b) for a, _ in graph.incoming(node) for b, _ in graph.adj[node])
            allowed = set()
            for pair in compatible:
                if len(pair) != 2 or any(tuple(t) not in turns for t in pair):
                    raise ValueError('unknown junction movement')
                allowed.add(frozenset(map(tuple, pair)))
            for i, first in enumerate(turns):
                for j, second in enumerate(turns[i:], i):
                    if first != second and frozenset((first, second)) in allowed:
                        continue
                    key = f'junction/{node}/{i}/{j}'
                    if key in self.resources:
                        raise ValueError('duplicate resource identifier')
                    self.resources[key] = (1, frozenset(), frozenset(), frozenset())
                    for turn in (first, second):
                        self.turn_locks.setdefault(turn, set()).add(key)
        for dock, point in graph.stations.items():
            profile = point.get('workcell')
            if profile is None:
                continue
            ingress, egress = tuple(profile['ingress']), tuple(profile['egress'])
            if (min(len(ingress), len(egress)) < 2 or ingress[-1] != dock or egress[0] != dock
                    or not {dock, ingress[0], egress[-1]} <= self.stations):
                raise ValueError('workcell requires approach, dock and exit holding points')
            inside = set(ingress[1:]) | set(egress[:-1])
            if inside & {ingress[0], egress[-1]}:
                raise ValueError('workcell clearance point lies inside the operation')
            lanes = set()
            for path, reverse in ((ingress, True), (egress, False)):
                for edge in zip(path, path[1:]):
                    if edge not in graph.edges or (edge in graph.reverse_edges) != reverse:
                        raise ValueError('workcell edge direction differs from profile')
                    lanes.add(edge)
            if any(e not in lanes for e in graph.edges if inside.intersection(e)):
                raise ValueError('unprofiled workcell entrance or exit')
            key = f'workcell/{dock}'
            if key in self.resources:
                raise ValueError('duplicate workcell resource')
            p = graph.stations[egress[-1]]['pos']
            guard = occupied_cells([(p['x'], p['y'])], radius=VIRTUAL_RADIUS_M)
            for n in inside:
                q = graph.stations[n]['pos']
                if not occupied_cells([(q['x'], q['y'])], radius=VIRTUAL_RADIUS_M).isdisjoint(guard):
                    raise ValueError('workcell exit does not clear the operating footprint')
            self.resources[key] = (1, inside, lanes, guard)

    def edges(self, values):
        if not isinstance(values, list) or any(not isinstance(edge, list) or len(edge) != 2 or
                tuple(edge) not in self.graph.edges for edge in values):
            raise ValueError('expected directed SMAP edges')
        return frozenset(map(tuple, values))

    def shape(self, loaded):
        return forklift_footprint(self.model, loaded=loaded)

    def parked(self, pose, loaded):
        shape = self.shape(loaded)
        if shape:
            return occupied_cells([pose], footprint=shape)
        return occupied_cells([pose[:2]], radius=VIRTUAL_RADIUS_M)

    @lru_cache(maxsize=2048)
    def claims(self, nodes):
        edges = set(zip(nodes, nodes[1:]))
        claimed = {name for name, (_, members, lanes, _) in self.resources.items()
                   if members.intersection(nodes) or lanes.intersection(edges)}
        for turn in zip(nodes, nodes[1:], nodes[2:]):
            claimed.update(self.turn_locks.get(turn, ()))
        return frozenset(claimed)

    def guard(self, cells, resources):
        for resource in resources:
            cells.update(self.resources[resource][3])
        return cells

    @lru_cache(maxsize=8)
    def restrictions(self, loaded):
        shape = self.shape(loaded)
        if not shape:
            return frozenset(), frozenset()
        graph = self.graph
        edges, turns = graph.footprint_restrictions(shape)
        # A declared clear circle alone cannot realize a heading discontinuity.
        turns = set(turns)
        for node in graph.stations:
            for previous, _ in graph.incoming(node):
                for following, _ in graph.adj[node]:
                    a, b = (previous, node), (node, following)
                    if heading_change(graph.vehicle_edge_points(a)[-1][2], graph.vehicle_edge_points(b)[0][2]) > .01:
                        turns.add((previous, node, following))
        return edges | (graph.edges.keys() - graph.lane_widths.keys()), frozenset(turns)

    @lru_cache(maxsize=2048)
    def routes(self, start, goal, yaw, loaded, closed):
        graph = self.graph
        unavailable, turns = self.restrictions(loaded)
        unavailable = set(unavailable) | closed
        if self.shape(loaded):
            unavailable.update((start, end) for end, _ in graph.adj[start] if
                               heading_change(yaw, graph.vehicle_edge_points((start, end))[0][2]) > .01)
        bays = self.stops.yield_bays - {start}
        first = tuple(graph.route(start, goal, forbidden_nodes=bays, forbidden_directed_edges=unavailable,
                                  forbidden_turns=turns))
        choices = {first}
        # Bounded single-edge deviations; intentionally not exhaustive Yen enumeration.
        for edge in list(zip(first, first[1:]))[:16]:
            try:
                path = graph.route(start, goal, forbidden_nodes=bays, forbidden_directed_edges=unavailable | {edge},
                                   forbidden_turns=turns)
            except RouteError:
                continue
            if len(set(path)) == len(path):
                choices.add(tuple(path))
        return sorted(choices, key=lambda nodes: (self.length(nodes), nodes != first, nodes))[:3]

    def length(self, nodes):
        return sum(self.graph.edges[e][1] for e in zip(nodes, nodes[1:]))

    def passage(self, nodes, pose, loaded, pickup=False):
        nodes = tuple(nodes)
        graph = self.graph
        shape = self.shape(loaded)
        edges = list(zip(nodes, nodes[1:]))
        gears = {e in graph.reverse_edges for e in edges}
        if len(gears) > 1 or nodes[-1] not in self.stations:
            raise RouteError('direction change or endpoint requires an authorized stop')
        points = [tuple(pose)]
        if edges and shape:
            forbidden, turns = self.restrictions(loaded)
            if (not forbidden.isdisjoint(edges) or not turns.isdisjoint(zip(nodes, nodes[1:], nodes[2:]))
                    or heading_change(pose[2], graph.vehicle_edge_points(edges[0])[0][2]) > .01):
                raise RouteError('no continuous forklift trajectory')
            path, cells = graph.vehicle_path(nodes, shape, start_yaw=pose[2])
            points.extend(path)
            end_yaw = graph.stations[nodes[-1]].get('dir')
            if end_yaw is not None and heading_change(end_yaw, points[-1][2]) > .01:
                raise RouteError('holding orientation requires a feasible approach')
        else:
            for edge in edges:
                points.extend(graph.vehicle_edge_points(edge))
            cells = occupied_cells([p[:2] for p in points], radius=VIRTUAL_RADIUS_M) if not shape else set()
        cells.update(self.parked(pose, loaded))
        cells.update(self.parked(points[-1], loaded or pickup))
        resources = self.claims(nodes)
        return Passage(nodes, points if edges else points * 2, self.guard(cells, resources), resources,
                       self.length(nodes), True in gears)

    def blockers(self, passage, occupied):
        owners = {name for name, (cells, _) in occupied.items() if not passage.cells.isdisjoint(cells)}
        for key in passage.resources:
            users = {n for n, (_, resources) in occupied.items() if key in resources}
            if len(users) >= self.resources[key][0]:
                owners.update(users)
        return sorted(owners)
