"""Register a 2D laser survey to the approved route frame without changing the road geometry."""
from copy import deepcopy
import math

from common.maps import parse_map, point
from field.robokit_evidence import require


def fit(anchors):
    """Rigid least-squares fit in metres, forbidding reflection, shear and scale."""
    require(isinstance(anchors, list) and 3 <= len(anchors) <= 128
            and all(isinstance(a, dict) and set(a) == {'scan', 'route'} for a in anchors),
            '请提供至少三个不共线且分布在车间不同位置的同名控制点')
    src, dst = [[tuple(point(a[k])) for a in anchors] for k in ('scan', 'route')]
    for frame in (src, dst):
        require(len(set(frame)) == len(frame), '配准控制点重复')
        x, y = frame[0]
        u, v = max(frame, key=lambda q: math.dist(q, frame[0]))
        span = math.hypot(u-x, v-y)
        height = max(abs((u-x)*(b-y) - (v-y)*(a-x)) / span for a, b in frame)
        require(height >= 1, '控制点近乎共线或间距不足，请扩大测量范围')
    centres = [tuple(sum(values)/len(frame) for values in zip(*frame)) for frame in (src, dst)]
    (x, y), (u, v) = centres
    dot = cross = 0
    for (a, b), (c, d) in zip(src, dst):
        dot += (a-x)*(c-u) + (b-y)*(d-v)
        cross += (a-x)*(d-v) - (b-y)*(c-u)
    angle = math.atan2(cross, dot)
    co, si = math.cos(angle), math.sin(angle)
    dx, dy = u - co*x + si*y, v - si*x - co*y

    def convert(a, b):
        return (round(a*co-b*si+dx, 7), round(a*si+b*co+dy, 7))

    residual = max(math.dist(convert(*p), q) for p, q in zip(src, dst))
    require(residual <= 0.02, f'配准最大残差 {residual:.4f} m 超过 0.02 m，请核实坐标系、单位与控制点')
    return convert, dict(angle_rad=angle, translation_m=[dx, dy], max_error_m=residual)


def overlay(scan, routes, anchors, *, name, version, purpose, reference):
    from field.robokit_deployment import validate_background
    parse_map(scan, allow_empty=True)
    parse_map(routes)
    require(purpose in ('field', 'rehearsal') and scan.get('normalPosList') and routes.get('coil'),
            '须提供二维扫描和分色路网')
    require(purpose != 'field' or not scan.get('simulation'), '仿真扫描不能用于现场')
    require(all(k in ('header', 'normalPosList', 'simulation') or v in ([], {}, None)
                for k, v in scan.items()), '扫描图含附加图层，请先逐层核对，禁止丢弃围栏或路网')
    require(not routes.get('normalPosList') and not routes.get('survey'),
            '请使用独立路网与原始扫描，不能覆盖已有配准结果')
    header = scan['header']
    require(set(header) <= {'mapName', 'version', 'resolution', 'mapType', 'minPos', 'maxPos'},
            '扫描头含未核准的坐标或图层字段')
    convert, metrics = fit(anchors)
    doc = deepcopy(routes)
    cloud = doc['normalPosList'] = []
    for p in scan['normalPosList']:
        require(set(p) <= {'x', 'y', 'intensity'}, '含无法安全转换的附加点云数据')
        x, y = convert(*point(p))
        cloud.append(dict(p, x=x, y=y))
    doc['header'].update(mapName=name, version=version, resolution=header.get('resolution'))
    for key, op in (('minPos', min), ('maxPos', max)):
        doc['header'][key] = {k: op(p[k] for p in cloud) for k in ('x', 'y')}
    if 'mapType' in header:
        doc['header']['mapType'] = header['mapType']
    for p in doc['advancedPointList']:
        if 'workcell' in p:
            p['workcell']['map_version'] = version
    doc['survey'] = dict(purpose=purpose, source=header['mapName'], reference=reference,
                         anchors=anchors, fit=metrics, count=len(cloud))
    validate_background(doc, purpose)
    parse_map(doc)
    return doc
