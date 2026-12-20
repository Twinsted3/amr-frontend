"""Map-defined forklift stops shared by the scheduler and execution adapters."""

from dataclasses import dataclass
import math

POSITION_TOLERANCE_M = .35
HEADING_TOLERANCE_RAD = .35
CLEARANCE_DISTANCE_M = 2.3
MAX_DOCK_SPEED_MPS = .28
FORK_TOLERANCE_M = .015


def yaw_error(first, second):
    return abs(math.remainder(first - second, math.tau))


@dataclass(frozen=True)
class WorkcellProfile:
    station: str
    ingress: tuple
    egress: tuple
    pickup_height_m: float
    dropoff_height_m: float
    map_version: str
    kind: str = 'transfer'
    maneuver: tuple = ()
    models: tuple = ('SFL-CDD20-Y',)
    pallet: str = '1000x1200'
    payload_kg: float = 2000.
    reference: str = 'longitudinal_center'
    recognition: bool = True
    precise_dock: bool = True
    load_confirmation: bool = True
    position_m: float = POSITION_TOLERANCE_M
    heading_rad: float = HEADING_TOLERANCE_RAD
    fork_tolerance_m: float = FORK_TOLERANCE_M
    fork_zero_m: float = 0.
    timeout_s: float = 180.
    service_s: float = 8.
    clearance_m: float = CLEARANCE_DISTANCE_M
    failure: str = 'hold'
    adapter: str = 'staged'

    @property
    def paths(self):
        return tuple(path for path in (self.maneuver, self.ingress, self.egress) if path)

    def matches(self, graph, station, pose):
        if not isinstance(pose, (tuple, list)) or len(pose) != 3 or not all(
                type(v) in (int, float) and math.isfinite(v) for v in pose):
            return False
        point = graph.stations[station]
        return (math.hypot(pose[0]-point['pos']['x'], pose[1]-point['pos']['y']) <= self.position_m
                and yaw_error(pose[2], point['dir']) <= self.heading_rad)

    def cleared(self, graph, pose):
        if not self.matches(graph, self.clearance, pose):
            return False
        from warehouse_sim.route_graph import forklift_footprint, occupied_cells
        shape = forklift_footprint(self.models[0], loaded=True, pallet=self.pallet)
        dock = graph.stations[self.station]
        x, y = dock['pos']['x'], dock['pos']['y']
        return (math.hypot(pose[0]-x, pose[1]-y) >= self.clearance_m
                and occupied_cells([pose], footprint=shape).isdisjoint(
                    occupied_cells([(x, y, dock['dir'])], footprint=shape)))

    def confirmed(self, event, action):
        height = event.get('joint_position')
        return (type(height) in (int, float) and abs(height-self.fork_height(action)) < self.fork_tolerance_m
                and (not self.recognition or event.get('recognized') is True) and event.get('docked') is True)


    @property
    def approach(self):
        return (self.maneuver or self.ingress)[0]

    @property
    def clearance(self):
        return self.egress[-1]

    def nodes(self, phase):
        return {'maneuver': self.maneuver, 'ingress': self.ingress, 'egress': self.egress}[phase]

    def goal(self, phase):
        return {
            'approach': self.approach, 'maneuver': self.ingress[0], 'ingress': self.station,
            'handling': self.station, 'egress': self.clearance,
        }[phase]

    def fork_height(self, action):
        return self.fork_zero_m + (self.pickup_height_m if action == 'pickup' else self.dropoff_height_m)


def station_pose_matches(graph, station, pose):
    target = graph.stations[station]
    pos = target['pos']
    return (math.hypot(pose[0] - pos['x'], pose[1] - pos['y']) <= POSITION_TOLERANCE_M
            and yaw_error(pose[2], target['dir']) <= HEADING_TOLERANCE_RAD)


def load_workcell_profiles(graph, error_type, forklift_shape, *, legacy_traffic=False):
    profiles = {}
    for station, point in graph.stations.items():
        if 'workcell' not in point:
            continue
        raw = point['workcell']
        # G2 candidate-only traffic declarations are validated in TrafficAuthority.
        # They reserve the lane, but never select a fork height or run a profile.
        if legacy_traffic and isinstance(raw,dict) and raw.keys() == {'ingress','egress'}:
            continue
        fields = {'ingress', 'egress', 'pickup_height_m', 'dropoff_height_m'}
        if (not isinstance(raw, dict) or not fields <= raw.keys()
                or raw.keys() - WorkcellProfile.__dataclass_fields__.keys() or 'station' in raw):
            raise error_type(f'{station}: workcell must define ingress, egress, pickup_height_m and dropoff_height_m')
        options = {k: v for k, v in raw.items() if k not in fields}
        options.setdefault('map_version', graph.map_version)
        routes = (raw['ingress'], raw['egress'])
        if 'maneuver' in options:
            routes += (options['maneuver'],)
        for nodes in routes:
            if (not isinstance(nodes, list) or len(nodes) < 2
                    or any(not isinstance(node, str) or node not in graph.stations for node in nodes)
                    or len(set(nodes)) != len(nodes)):
                raise error_type(f'{station}: workcell paths must list distinct known stations')
        ingress, egress = (tuple(nodes) for nodes in routes[:2])
        if ingress[-1] != station or egress[0] != station:
            raise error_type(f'{station}: workcell ingress must end and egress must start at the station')
        pickup, dropoff = raw['pickup_height_m'], raw['dropoff_height_m']
        if (not all(type(height) in (float, int) and math.isfinite(height) for height in (pickup, dropoff))
                or not 0 <= dropoff < pickup <= 1.6 or pickup - dropoff < .04):
            raise error_type(f'{station}: invalid fork heights')
        if 'maneuver' in options:
            options['maneuver'] = tuple(options['maneuver'])
            if options['maneuver'][-1] != ingress[0]:
                raise error_type(f'{station}: maneuver does not join reverse lane')
        profile = WorkcellProfile(station, ingress, egress, pickup, dropoff, **options)
        if (profile.map_version != graph.map_version or profile.kind not in ('transfer', 'pickup', 'dropoff')
                or profile.reference != 'longitudinal_center' or profile.failure != 'hold'
                or profile.adapter not in ('staged', 'action') or type(profile.recognition) is not bool
                or profile.precise_dock is not True or profile.load_confirmation is not True
                or profile.pallet not in ('1000x1200','800x1200','1000x1000')
                or not isinstance(profile.models, (list, tuple)) or not profile.models
                or any(m != 'SFL-CDD20-Y' for m in profile.models)):
            raise error_type(f'{station}: invalid map binding, model, pallet or handling policy')
        for key, low, high in (('payload_kg', 1, 2000), ('position_m', .001, POSITION_TOLERANCE_M),
                ('heading_rad', .001, HEADING_TOLERANCE_RAD), ('fork_tolerance_m', .0001, FORK_TOLERANCE_M),
                ('fork_zero_m', 0, 1.6-pickup), ('timeout_s', 1, 3600), ('service_s', .1, 3600),
                ('clearance_m', CLEARANCE_DISTANCE_M, 100)):
            value = getattr(profile, key)
            if type(value) not in (int, float) or not low <= value <= high:
                raise error_type(f'{station}: invalid {key}')
        if profile.service_s >= profile.timeout_s:
            raise error_type(f'{station}: service must fit timeout')
        for nodes in profile.paths:
            reverse = nodes == ingress
            edges = tuple(zip(nodes, nodes[1:]))
            if any(edge not in graph.edges or (edge in graph.reverse_edges) != reverse for edge in edges):
                raise error_type(f'{station}: workcell requires directed reverse ingress and forward egress')
            for node in (nodes[0], nodes[-1]):
                yaw = graph.stations[node].get('dir')
                if type(yaw) not in (int, float) or not math.isfinite(yaw):
                    raise error_type(f'{station}: workcell endpoint {node} needs an explicit heading')
            points = [graph.vehicle_edge_points(edge) for edge in edges]
            joins = [(first[-1][2], second[0][2]) for first, second in zip(points, points[1:])]
            joins.extend(((graph.stations[nodes[0]]['dir'], points[0][0][2]),
                          (points[-1][-1][2], graph.stations[nodes[-1]]['dir'])))
            if any(yaw_error(first, second) > .25 for first, second in joins):
                raise error_type(f'{station}: workcell path would require turning in place')
            graph.vehicle_path(nodes, forklift_shape, start_yaw=graph.stations[nodes[0]]['dir'],
                               end_yaw=graph.stations[nodes[-1]]['dir'])
        exit_pos, station_pos = graph.stations[egress[-1]]['pos'], point['pos']
        if not profile.cleared(graph, (exit_pos['x'], exit_pos['y'], graph.stations[profile.clearance]['dir'])):
            raise error_type(f'{station}: workcell clearance point is too close to the dock')
        profiles[station] = profile
    for profile in profiles.values():
        if profiles.keys() & (set(profile.maneuver) | set(profile.ingress[:-1]) | set(profile.egress[1:])):
            raise error_type(f'{profile.station}: a workcell path cannot pass through another dock')
    return profiles
