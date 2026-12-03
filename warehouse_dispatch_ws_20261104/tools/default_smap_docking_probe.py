"""Exercise the LM7/AP13 docking case with the real lightweight dispatch stack."""
import argparse
import copy
import json
import math
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src/warehouse_sim'))
sys.path.insert(0, str(ROOT.parent))

from warehouse_sim.charge_benchmark import configure_charge_benchmark
from warehouse_sim.cross_warehouse import configure_forklift_profiles
from warehouse_sim.durable_dispatch import DurableDispatch
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.lightweight_execution import LightweightExecution
from warehouse_sim.route_graph import RouteGraph
from warehouse_sim.traffic_policy import TrafficStops

ROBOT = 'SIM-001'
TASK = 'AP13-docking'
START = 'LM7'
APPROACH = 'LM8'
PICKUP = 'AP13'
TEST_CHARGER = 'CP_TEST'
TICK_SECONDS = .2


def build_graph(document, variant):
    document = copy.deepcopy(document)
    stations = {point['instanceName']: point for point in document['advancedPointList']}
    declared = next((field.get('stringValue') for field in stations[PICKUP].get('property', ())
                     if field.get('key') == 'prepoint'), None)
    if declared != APPROACH:
        raise ValueError(f'{PICKUP} 的原图前置点应为 {APPROACH}，当前为 {declared!r}')
    if variant != 'original':
        inbound = {(START, APPROACH), (APPROACH, PICKUP)}
        for curve in document['advancedCurveList']:
            edge = (curve['startPos']['instanceName'], curve['endPos']['instanceName'])
            if edge in inbound:
                curve['drive_reverse'] = True
                inbound.remove(edge)
        if inbound:
            raise ValueError(f'原图缺少倒车专项所需的边 {sorted(inbound)}')
        stations[PICKUP]['dir'] = stations[START]['dir']
        point = stations[START]['pos']
        berth = {'instanceName': TEST_CHARGER, 'pos': {'x': point['x'] - 3.0, 'y': point['y']}}
        document['advancedPointList'].append(berth)
        for start, end, reverse in ((stations[START], berth, False), (berth, stations[START], True)):
            a, b = start['pos'], end['pos']
            document['advancedCurveList'].append(dict(
                startPos=start, endPos=end, drive_reverse=reverse,
                controlPos1=dict(x=(2 * a['x'] + b['x']) / 3, y=a['y']),
                controlPos2=dict(x=(a['x'] + 2 * b['x']) / 3, y=a['y'])))
    # This lane test has no measured physical obstacle layer.
    graph = RouteGraph(document=document, clearance=lambda x, y: True)
    stops = frozenset({APPROACH}) if variant == 'prepoint' else frozenset()
    return graph, TrafficStops(stops, frozenset(), frozenset())


def run_case(document, variant, database):
    graph, stops = build_graph(document, variant)
    fleet = Fleet(graph, [ROBOT], feedback_handling=True)
    configure_forklift_profiles(fleet)
    service = DurableDispatch(fleet, database, f'default-smap-{variant}')
    try:
        execution = LightweightExecution(service, {ROBOT: START}, stops)
        configure_charge_benchmark(
            execution, optimized=False, initial_soc={ROBOT: .85}, station_groups={}, tick_seconds=TICK_SECONDS)
        job, _ = service.request(dict(
            id=TASK, type='transport', pickup=PICKUP, dropoff=START,
            requirements={'payload_kg': 1200, 'pallet': '1000x1200'}), 0)
        stops_at = []
        routes = []
        release_stations = []
        prior_segment = None
        prior_position = execution.poses()[ROBOT]
        prior_handling = None
        reverse_m = forward_m = 0.0
        observed_events = 0
        for _ in range(3 if variant == 'original' else 1200):
            execution.step()
            active = execution.active.get(ROBOT)
            pose = execution.poses()[ROBOT]
            if prior_segment is not None:
                dx, dy = pose[0] - prior_position[0], pose[1] - prior_position[1]
                displacement = dx * math.cos(prior_position[2]) + dy * math.sin(prior_position[2])
                if prior_segment.drive_reverse:
                    if displacement > 1e-6:
                        raise RuntimeError('倒车授权期间观测到正向位移')
                    reverse_m -= displacement
                else:
                    if displacement < -1e-6:
                        raise RuntimeError('正出授权期间观测到反向位移')
                    forward_m += displacement
            if active is not None and active is not prior_segment:
                routes.append(dict(nodes=active.nodes, drive_reverse=active.drive_reverse))
            handling = execution.positions[ROBOT] if job.state == 'HANDLING' else None
            if handling:
                if active is not None or (prior_handling == handling and pose != prior_position):
                    raise RuntimeError('装卸期间仿真车辆未保持静止')
                if handling != prior_handling:
                    stops_at.append(handling)
            for event in fleet.events[observed_events:]:
                if event['event'] == 'workstation_released':
                    release_stations.append(event['station'])
            observed_events = len(fleet.events)
            prior_segment, prior_position, prior_handling = active, pose, handling
            if job.state in ('DONE', 'FAILED', 'CANCELLED'):
                break

        escape_distance, _ = fleet.charger_escape(START, robot=fleet.robots[ROBOT])
        cargo_at = execution.cargo.get(TASK, {}).get('location')
        if variant == 'original':
            passed = job.state == 'QUEUED' and not routes and not math.isfinite(escape_distance)
        else:
            expected_routes = (
                [(START, APPROACH), (APPROACH, PICKUP), (PICKUP, APPROACH), (APPROACH, START)]
                if variant == 'prepoint' else [(START, APPROACH, PICKUP), (PICKUP, APPROACH, START)])
            expected_directions = [True, True, False, False] if variant == 'prepoint' else [True, False]
            distances = graph.distance(START, PICKUP), graph.distance(PICKUP, START)
            passed = (job.state == 'DONE' and cargo_at == START and stops_at == [PICKUP, START]
                      and [route['nodes'] for route in routes] == expected_routes
                      and [route['drive_reverse'] for route in routes] == expected_directions
                      and release_stations == [PICKUP] and execution.overlap_cells == 0
                      and math.isclose(reverse_m, distances[0]) and math.isclose(forward_m, distances[1]))
        return dict(passed=passed, state=job.state, exclusions=job.exclusions, routes=routes,
                    stopped_for_handling_at=stops_at, released_workstations=release_stations,
                    reverse_m=round(reverse_m, 3), forward_m=round(forward_m, 3),
                    charger_escape_m=escape_distance if math.isfinite(escape_distance) else None,
                    cargo_at=cargo_at, modeled_seconds=round(execution.tick * TICK_SECONDS, 1),
                    final_soc=round(execution.soc[ROBOT], 6), occupancy_overlaps=execution.overlap_cells)
    finally:
        service.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('map', type=Path, help='Original client default.smap')
    arguments = parser.parse_args()
    document = json.loads(arguments.map.read_text(encoding='utf-8-sig'))
    with tempfile.TemporaryDirectory() as directory:
        results = {variant: run_case(document, variant, Path(directory) / f'{variant}.sqlite3')
                   for variant in ('original', 'prepoint', 'continuous')}
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(case['passed'] for case in results.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
