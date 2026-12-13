"""Geometry for the dedicated AP13 Gazebo workcell in the existing warehouse world."""

import argparse
import json
import math
import os
from pathlib import Path

from warehouse_sim.route_graph import RouteGraph


LM7 = 'LM7'
LM8 = 'LM8'
AP13 = 'AP13'
EXIT = 'AP13_EXIT'
EXIT_TURN = 'AP13_EXIT_TURN'
WAIT = 'AP13_WAIT'


def selected_scene():
    path = os.environ.get('SIM_AP13_SCENE')
    return json.loads(Path(path).read_text(encoding='utf-8')) if path else None


def prepare(original, output, *, ordinary_transport=False, turns=False):
    if turns and not ordinary_transport:
        raise ValueError('Turning lanes require the ordinary transport scene')
    document = json.loads(original.read_text(encoding='utf-8-sig'))
    stations = {p['instanceName']: p.copy() for p in document['advancedPointList']
                if p['instanceName'] in (LM7, LM8, AP13)}
    prepoint = next((field.get('stringValue') for field in stations[AP13].get('property', ())
                     if field.get('key') == 'prepoint'), None)
    if prepoint != LM8:
        raise ValueError('原始 AP13 的前置点应为 LM8')
    for station in stations.values():
        station['dir'] = -math.pi
    for name, x, y, yaw in ((EXIT_TURN, 2.8, 8.35, math.pi / 2), (EXIT, 2.8, 11.7, math.pi / 2),
                            (WAIT, 11.0, 11.1, -math.pi / 2)):
        stations[name] = dict(instanceName=name, pos={'x': x, 'y': y}, dir=yaw)
    inwards = {(LM7, LM8), (LM8, AP13)}
    required = inwards | {(LM8, LM7), (AP13, LM8)}
    curves = {}
    for data in document['advancedCurveList']:
        edge = data['startPos']['instanceName'], data['endPos']['instanceName']
        if edge in required:
            curves[edge] = {**data, 'drive_reverse': edge in inwards}
    if set(curves) != required:
        raise ValueError('原图缺少 AP13 进出站路线')
    for a, b, c1, c2 in (
            (LM7, EXIT_TURN, (3.9, 5.16), (2.8, 6.85)),
            (EXIT_TURN, EXIT, (2.8, 9.45), (2.8, 10.6)),
            (WAIT, LM7, (11.0, 8.0), (8.5, 5.16))):
        curves[a, b] = dict(startPos=stations[a], endPos=stations[b], drive_reverse=False,
                            controlPos1=dict(zip(('x', 'y'), c1)),
                            controlPos2=dict(zip(('x', 'y'), c2)))
    if ordinary_transport:
        add_transport_workcells(stations, curves)
    if turns:
        add_turning_lanes(stations, curves)
    graph_path = output / 'ap13-routing.smap'
    derived = {'header': {**document['header'], 'mapName': 'default-AP13-Gazebo'},
               'advancedPointList': list(stations.values()), 'advancedCurveList': list(curves.values())}
    RouteGraph(document=derived)
    output.mkdir(parents=True, exist_ok=True)
    graph_path.write_text(json.dumps(derived, ensure_ascii=False), encoding='utf-8')
    spawns = [[stations[name]['pos']['x'], stations[name]['pos']['y'], stations[name]['dir']]
              for name in (('AP_START',) if turns else (LM7, WAIT))]
    fixture = output / 'scene.json'
    fixture.write_text(json.dumps({'spawns': spawns, 'dispatch_smap': str(graph_path.resolve()),
                                   'ordinary_transport': ordinary_transport, 'turns': turns}), encoding='utf-8')
    return fixture


def add_transport_workcells(stations, curves):
    # Same Gazebo and localization maps. The second dock is a simulation
    # fixture so a standard two-stop transport can exercise both mechanisms.
    dock = 'AP_WORKCELL_DROP'
    charging_point = 'CP_WORKCELL_ESCAPE'
    stations[AP13]['workcell'] = dict(ingress=[LM8, AP13], egress=[AP13, LM8, LM7],
                                     pickup_height_m=.22, dropoff_height_m=0.)
    stations[dock] = dict(instanceName=dock, pos={'x': 2.8, 'y': 5.55}, dir=math.pi / 2,
                          workcell=dict(ingress=[EXIT_TURN, dock], egress=[dock, EXIT_TURN, charging_point],
                                        pickup_height_m=.23, dropoff_height_m=.02))
    stations[charging_point] = {**stations.pop(EXIT), 'instanceName': charging_point}
    previous = curves.pop((EXIT_TURN, EXIT))
    curves[EXIT_TURN, charging_point] = {**previous, 'endPos': stations[charging_point]}
    for start, end, reverse in ((EXIT_TURN, dock, True), (dock, EXIT_TURN, False)):
        a, b = stations[start], stations[end]
        start_y, end_y = a['pos']['y'], b['pos']['y']
        curves[start, end] = dict(startPos=a, endPos=b, drive_reverse=reverse,
                                  controlPos1={'x': 2.8, 'y': (2 * start_y + end_y) / 3},
                                  controlPos2={'x': 2.8, 'y': (start_y + 2 * end_y) / 3})


def add_turning_lanes(stations, curves):
    """Two tangent quarter circles followed by a straight settling lane at each dock."""
    dock, clear = 'AP_WORKCELL_DROP', 'CP_WORKCELL_ESCAPE'
    for edge in list(curves):
        if dock in edge or clear in edge or WAIT in edge:
            del curves[edge]
    del stations[WAIT]

    def point(name, x, y, yaw):
        stations[name] = dict(instanceName=name, pos=dict(x=x, y=y), dir=yaw)

    def lane(start, end, handle=None, reverse=False):
        a, b = stations[start], stations[end]
        if handle is None:
            handle = math.dist(tuple(a['pos'][k] for k in 'xy'), tuple(b['pos'][k] for k in 'xy')) / 3
        if reverse:
            handle = -handle

        def control(node, d):
            return dict(x=node['pos']['x'] + d * math.cos(node['dir']),
                        y=node['pos']['y'] + d * math.sin(node['dir']))
        curves[start, end] = dict(startPos=a, endPos=b, drive_reverse=reverse,
                                  controlPos1=control(a, handle), controlPos2=control(b, -handle))

    radius = 2.6
    handle = 4 / 3 * math.tan(math.pi / 8) * radius
    x, y = (stations[LM8]['pos'][k] for k in 'xy')
    point('AP_START', 5.3, y + 2 * radius, 0.)
    point('PICK_PRE', x + .8, y + 2 * radius, 0.)
    point('PICK_ARC', x + .8 + radius, y + radius, -math.pi / 2)
    point('PICK_OUT', x + .8, y, -math.pi)
    lane('AP_START', 'PICK_PRE')
    lane('PICK_PRE', 'PICK_ARC', handle)
    lane('PICK_ARC', 'PICK_OUT', handle)
    lane('PICK_OUT', LM8)
    stations[AP13]['workcell'].update(maneuver=['PICK_PRE', 'PICK_ARC', 'PICK_OUT', LM8])

    x, y = (stations[EXIT_TURN]['pos'][k] for k in 'xy')
    point('DROP_ARC', x + radius, y + radius, 0.)
    point('DROP_OUT', x + 2 * radius, y, -math.pi / 2)
    point('DROP_PRE', x + 2 * radius, y - .8, -math.pi / 2)
    point(dock, x + 2 * radius, y + 2., -math.pi / 2)
    point(clear, x + 2 * radius, y - 3., -math.pi / 2)
    lane(EXIT_TURN, 'DROP_ARC', handle)
    lane('DROP_ARC', 'DROP_OUT', handle)
    lane('DROP_OUT', 'DROP_PRE')
    lane('DROP_PRE', dock, reverse=True)
    lane(dock, 'DROP_PRE')
    lane('DROP_PRE', clear)
    stations[dock]['workcell'] = dict(maneuver=[EXIT_TURN, 'DROP_ARC', 'DROP_OUT', 'DROP_PRE'],
                                       ingress=['DROP_PRE', dock], egress=[dock, 'DROP_PRE', clear],
                                       pickup_height_m=.23, dropoff_height_m=.02)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('original', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--ordinary-transport', action='store_true')
    parser.add_argument('--turns', action='store_true')
    args = parser.parse_args()
    print(prepare(args.original, args.output, ordinary_transport=args.ordinary_transport, turns=args.turns).resolve())


if __name__ == '__main__':
    main()
