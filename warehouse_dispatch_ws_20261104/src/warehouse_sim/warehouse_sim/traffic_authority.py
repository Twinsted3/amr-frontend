"""Stop-to-stop planning for an isolated fleet. Physical claims outlive all estimates."""
from dataclasses import dataclass
from functools import lru_cache
import math


from warehouse_sim.route_graph import (FORKLIFT_MODEL, RouteError, forklift_footprint, heading_change,
                                       occupied_cells)
from warehouse_sim.traffic_policy import TrafficStops, passage_blockers

VIRTUAL_RADIUS_M = 2.3


@dataclass
class Passage:
    nodes: tuple
    points: list
    cells: set
    resources: frozenset
    motion_cells: set
    distance: float
    reverse: bool


def certified_curve(curve, radius):
    """Bound curvature on each cubic interval using convex hulls of both derivatives."""
    def midpoint(a, b):
        return tuple((x + y) / 2 for x, y in zip(a, b))
    def safe(points, depth):
        velocity = [(3*(b[0]-a[0]), 3*(b[1]-a[1])) for a,b in zip(points, points[1:])]
        accel = [(2*(b[0]-a[0]), 2*(b[1]-a[1])) for a,b in zip(velocity, velocity[1:])]
        chord = tuple(b-a for a,b in zip(points[0], points[-1]))
        length = math.hypot(*chord)
        if length < 1e-9:
            return False
        lower = min((x*chord[0] + y*chord[1])/length for x,y in velocity)
        upper = max(abs(x*b-y*a) for x,y in velocity for a,b in accel)
        if lower > 0 and radius * upper <= lower**3:
            return True
        if depth == 8:
            return False
        a,b,c = [midpoint(p,q) for p,q in zip(points,points[1:])]
        d,e = midpoint(a,b), midpoint(b,c)
        m = midpoint(d,e)
        return safe((points[0],a,d,m), depth+1) and safe((m,e,c,points[-1]), depth+1)
    control = (curve['startPos']['pos'], curve['controlPos1'], curve['controlPos2'], curve['endPos']['pos'])
    return safe([(p['x'],p['y']) for p in control], 0)


class TrafficAuthority:
    def __init__(self, graph, config):
        self.graph = graph
        self.model = config.get('geometry', 'virtual_disc')
        if self.model not in ('virtual_disc', FORKLIFT_MODEL):
            raise ValueError('unknown candidate geometry')
        self.pallet = config.get('pallet', '1000x1200')
        if self.pallet not in ('1000x1200','800x1200','1000x1000'):
            raise ValueError('unknown pallet geometry')
        self.stations = frozenset(config['stops'])
        bays = frozenset(config.get('yield_bays', ()))
        if not bays <= self.stations:
            raise ValueError('yield bays must be authorized holding points')
        self.stops = TrafficStops(self.stations, bays, frozenset(graph.stations) - self.stations)
        self.closed = self.edges(config.get('closed_edges', []))
        self.resources = {}
        self.interiors = {}
        self.directions = {}
        for name, rule in config.get('traffic_resources', {}).items():
            if set(rule) - {'stations', 'edges', 'capacity', 'clearance', 'interior_m', 'forward_edges'}:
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
            if 'interior_m' in rule:
                bounds = rule['interior_m']
                if (len(bounds) != 4 or not all(type(x) in (float,int) and math.isfinite(x) for x in bounds)
                        or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
                    raise ValueError('invalid traffic resource rectangle')
                self.interiors[name] = tuple(bounds)
            if 'forward_edges' in rule:
                forward = self.edges(rule['forward_edges'])
                if capacity != 1 or not forward or not forward < edges:
                    raise ValueError('direction lock requires exclusive forward and reverse edges')
                self.directions[name] = forward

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
        workcell_paths = []
        for dock, point in graph.stations.items():
            profile = point.get('workcell')
            if profile is None:
                continue
            if self.model == 'virtual_disc':
                raise ValueError('declared forklift workcell requires oriented geometry')
            ingress, egress = tuple(profile['ingress']), tuple(profile['egress'])
            if (min(len(ingress), len(egress)) < 2 or ingress[-1] != dock or egress[0] != dock
                    or not {dock, ingress[0], egress[-1]} <= self.stations):
                raise ValueError('workcell requires approach, dock and exit holding points')
            inside = set(ingress[1:]) | set(egress[:-1])
            if inside & {ingress[0], egress[-1]}:
                raise ValueError('workcell clearance point lies inside the operation')
            lanes = set()
            for path in (ingress, egress):
                if len(set(path)) != len(path) or any(n not in graph.stations for n in path):
                    raise ValueError('invalid workcell station sequence')
                if any('dir' not in graph.stations[n] for n in (path[0],path[-1])):
                    raise ValueError('workcell approach and clearance need explicit headings')
            for path, reverse in ((ingress, True), (egress, False)):
                for edge in zip(path, path[1:]):
                    if edge not in graph.edges or (edge in graph.reverse_edges) != reverse:
                        raise ValueError('workcell edge direction differs from profile')
                    lanes.add(edge)
                workcell_paths.append(path)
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
        for path in workcell_paths:
            pos = graph.stations[path[0]]
            self.passage(path, (pos['pos']['x'],pos['pos']['y'],pos['dir']), True)

    def edges(self, values):
        if not isinstance(values, list) or any(not isinstance(edge, list) or len(edge) != 2 or
                tuple(edge) not in self.graph.edges for edge in values):
            raise ValueError('expected directed SMAP edges')
        return frozenset(map(tuple, values))

    def shape(self, loaded):
        return forklift_footprint(self.model, loaded=loaded, pallet=self.pallet)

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

    def spatial_claims(self, cells):
        return {key for key, (x0,y0,x1,y1) in self.interiors.items()
                if any(x0-.25 <= x*.5 <= x1+.25 and y0-.25 <= y*.5 <= y1+.25 for x,y in cells)}

    def travel_directions(self, nodes):
        edges = set(zip(nodes, nodes[1:]))
        directions = {}
        for key, forward in self.directions.items():
            inside = self.resources[key][2] & edges
            if inside:
                if inside & forward and inside - forward:
                    raise RouteError('cannot reverse inside an exclusive aisle')
                directions[key] = 'forward' if inside <= forward else 'reverse'
        return directions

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
                    if (heading_change(graph.vehicle_edge_points(a)[-1][2], graph.vehicle_edge_points(b)[0][2]) > .01
                            or node not in self.stations and (a in graph.reverse_edges) != (b in graph.reverse_edges)):
                        turns.add((previous, node, following))
        inaccessible = set(edges) | (graph.edges.keys() - graph.lane_widths.keys())
        for edge, (curve, _) in graph.edges.items():
            points = graph.vehicle_edge_points(edge)
            curved = any(heading_change(points[0][2], p[2]) > 1e-6 for p in points)
            required_width = 2 * (math.hypot(max(shape.front_m, shape.rear_m), shape.half_width_m)
                                  + shape.clearance_m)
            end_yaw = graph.stations[edge[1]].get('dir') if edge[1] in self.stations else None
            if (not certified_curve(curve, shape.minimum_radius_m)
                    or curved and graph.lane_widths.get(edge, 0) < required_width
                    or end_yaw is not None and heading_change(end_yaw, points[-1][2]) > .01):
                inaccessible.add(edge)
        return frozenset(inaccessible), frozenset(turns)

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
            start = graph.stations[nodes[0]]['pos']
            if math.dist(pose[:2], (start['x'], start['y'])) > .0001:
                raise RouteError('off-centre forklift needs a verified connecting trajectory')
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
        resources = self.claims(nodes) | self.spatial_claims(cells)
        self.travel_directions(nodes)
        return Passage(nodes, points if edges else points * 2, self.guard(set(cells), resources), resources,
                       cells, self.length(nodes), True in gears)

    def blockers(self, passage, occupied):
        occupancy = ((name, cells) for name, (cells, _) in occupied.items())
        limits = (({n for n, (_, keys) in occupied.items() if key in keys}, self.resources[key][0])
                  for key in passage.resources)
        return sorted(passage_blockers(None, passage.cells, occupancy, limits))
