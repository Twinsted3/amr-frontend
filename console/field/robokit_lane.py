"""Certified parallel tapers on the loopback workshop extension only."""
import math
from field.robokit_evidence import require


def certified_lanes(doc):
    """Check the two rails and both approaches against the trusted SMAP, not just a colour."""
    cfg = (doc.get('coil') or {}).get('lanes')
    if not cfg:
        return {}
    required = [['GEA', 'GEB', 'GEC', 'GED'], ['GWD', 'GWC', 'GWB', 'GWA']]
    paths = cfg.get('paths')
    axis = cfg['axis']
    require(
        paths == required
        and cfg['width'] == 5.0
        and math.isfinite(axis)
        and abs(axis * 2 - math.floor(axis * 2) - 0.5) < 1e-5,
        '未核准的会车通道或中心线',
    )
    pts = {p['instanceName']: p for p in doc['advancedPointList']}
    edges = {
        (e['startPos']['instanceName'], e['endPos']['instanceName']): e for e in doc['advancedCurveList']
    }
    allowed = {}
    for route, side in zip(paths, (-1, 1)):
        ends = (route[0], route[-1])
        for node in route:
            p = pts[node]
            offset = (p['pos']['y'] - axis) * side
            require(
                p['zone'] == 'G'
                and p['role'] == 'road'
                and p['className'] == 'LocationMark'
                and p['ignoreDir']
                and (3.4 < offset < 3.6 if node in ends else abs(offset - 1.25) < 1e-5),
                '会车段车道中心、口部或方向有变',
            )
            if node not in ends:
                incident = {pair for pair in edges if node in pair}
                require(incident == {e for e in zip(route, route[1:]) if node in e}, '通道内部出现支路或逆行边')
        for a, b in zip(route, route[1:]):
            p, q = pts[a]['pos'], pts[b]['pos']
            dx = q['x'] - p['x']
            require(
                -side * dx >= 7.9
                and abs(q['y'] - p['y']) / abs(dx) < 0.30
                and edges[a, b]['drive_reverse'] is False
                and (b, a) not in edges,
                '分向收口斜率或行驶方向不合法',
            )
            allowed[a, b] = set(ends).intersection([a, b])
    return allowed


def corridor(a, b):
    """Half-metre cells covering the full projected box, including longitudinal headway.

    The 1.75 m rear and .58 m half-width at slope <=0.30 occupy <=1.06 m laterally.
    A <=1.30 m radius fillet at this shallow change adds <0.02 m. Reserve
    1.15 m each side, 3.20 m longitudinally and retain full pivot discs at portals.
    """
    left, right = sorted([a[0], b[0]])
    bottom, top = sorted([a[1], b[1]])
    for i in range(math.floor(2 * (left - 3.20) - 0.5) + 1, math.ceil(2 * (right + 3.20) + 0.5)):
        for j in range(math.floor(2 * (bottom - 1.15) - 0.5) + 1, math.ceil(2 * (top + 1.15) + 0.5)):
            yield i, j
