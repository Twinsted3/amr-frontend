"""Version barrier for dispatch-only SMAP changes in one Gazebo session."""

import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
import uuid

from warehouse_sim.route_graph import RouteGraph
from warehouse_sim.traffic_policy import TrafficStops


ACK_FIELDS = ('request_id', 'target', 'phase')


def acknowledges_map_request(ack, state):
    """Accept only an explicit response to this cutover and phase."""
    return (isinstance(ack, dict) and type(ack.get('ok')) is bool
            and all(ack.get(field) == state[field] for field in ACK_FIELDS))


def write_json(path, value):
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class GazeboMapSwitch:
    """The scheduler is the sole barrier writer. Each peer opens its own graph."""

    def __init__(self, base, root=None):
        self.base = Path(base)
        self.root = Path(root) if root else None

    @classmethod
    def from_environment(cls, base):
        return cls(base, os.environ.get('SIM_MAP_SWITCH_DIR'))

    def state(self):
        if self.root:
            try:
                return json.loads((self.root / 'active.json').read_text(encoding='utf-8'))
            except FileNotFoundError:
                pass
        return {'active': 'warehouse', 'phase': 'stable'}

    def set_state(self, state):
        write_json(self.root / 'active.json', state)

    def document_path(self, version):
        if version == 'warehouse':
            return self.base
        if not self.root or not isinstance(version, str) or not re.fullmatch(r'smap-[a-f0-9]{32}', version):
            raise ValueError('地图版本编号无效')
        return self.root / f'{version}.smap'

    def stage(self, document):
        version = 'smap-' + uuid.uuid4().hex
        write_json(self.document_path(version), document)
        return version

    def graph(self, version):
        return RouteGraph(self.document_path(version))

    def validate(self, active, target):
        old = json.loads(self.document_path(active).read_text(encoding='utf-8'))
        candidate = json.loads(self.document_path(target).read_text(encoding='utf-8'))
        # Gazebo scenery, the Nav2 map and physical stations stay fixed.
        # Compare the non-routing parts with the running version and allow a display name.
        for doc in (old, candidate):
            doc['header'].pop('mapName', None)
            doc['advancedPointList'].sort(key=lambda point: point['instanceName'])
        fields = (set(old) | set(candidate)) - {'advancedCurveList'}
        if any(old.get(key) != candidate.get(key) for key in fields):
            raise ValueError('本场景在线换图只允许修改有向路线，站点及物理地图必须一致')
        graph = self.graph(target)
        stops = TrafficStops.load(graph.stations, os.environ.get('SIM_TRAFFIC_POLICY'))
        stops.validate_closures(graph)
        # Do not disconnect a station pair that could be reached before the edit.
        previous = self.graph(active)
        for start in graph.stations:
            if self.reachable(previous.adj, start, stops.closed_edges) - self.reachable(graph.adj, start, stops.closed_edges):
                raise ValueError(f'新版有向路线使 {start} 无法到达原有站点')
        return graph, stops

    @staticmethod
    def reachable(adjacency, start, closed):
        visited = {start}
        queue = [start]
        for source in queue:
            for target, _ in adjacency[source]:
                if target not in visited and (source, target) not in closed:
                    visited.add(target)
                    queue.append(target)
        return visited

    def starter(self, candidate, request_id, expected):
        current = self.state()
        if not self.root or current['phase'] != 'stable' or current['active'] != expected:
            raise ValueError('运行地图已变化或仍在切换，请刷新后重试')
        self.validate(expected, candidate)
        state = {'active': expected, 'target': candidate, 'phase': 'prepare',
                 'request_id': request_id, 'deadline': time.time() + 6}
        self.set_state(state)
        return state


class MapSwitchPeer:
    def __init__(self, switch):
        self.switch = switch
        self.version = switch.state()['active']
        self.ack = None
        self.prepared = None

    def update(self, idle, install):
        if not self.switch.root:
            return False
        state = self.switch.state()
        phase = state['phase']
        if phase == 'stable':
            self.ack = self.prepared = None
            # A peer that missed activation must not permit motion.
            return self.version != state['active']
        if (acknowledges_map_request(self.ack, state)
                and (self.ack['ok'] or phase != 'rollback')):
            return True
        ack = {field: state[field] for field in ACK_FIELDS}
        ack['ok'] = False
        try:
            idle()
            if phase == 'prepare':
                self.prepared = self.switch.validate(state['active'], state['target'])
            elif phase == 'activate':
                graph, stops = self.prepared or self.switch.validate(state['active'], state['target'])
                install(graph, stops)
                self.version = state['target']
            elif phase == 'rollback':
                if self.version != state['active']:
                    graph = self.switch.graph(state['active'])
                    stops = TrafficStops.load(graph.stations, os.environ.get('SIM_TRAFFIC_POLICY'))
                    stops.validate_closures(graph)
                    install(graph, stops)
                    self.version = state['active']
            else:
                raise ValueError('未知换图阶段')
            ack['ok'] = True
        except (OSError, ValueError, TypeError, KeyError) as error:
            ack['reason'] = str(error)
        self.ack = ack
        return True
