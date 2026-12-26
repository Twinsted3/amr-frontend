"""Generate a restricted workshop SMAP from the local 1.06 CAD extraction (never committed)."""
import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path

from robokit_scenarios import Plan
from robokit_trial import ROOT

SOURCE = ROOT / 'site-input' / 'source.json'
if not SOURCE.is_file():
    SOURCE = ROOT / 'runtime' / 'coil-1223' / 'source.json'
COLORS = {'B': 40, 'Y': 30, 'G': 30}
INK = {'B': '#217ac9', 'Y': '#bf8300', 'G': '#00896e'}


def load_lines(path):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    lines = data['agv']
    if len(lines) != 38 or [r[0] for r in lines] != [
        3,
        3,
        3,
        3,
        5,
        3,
        3,
        5,
        5,
        3,
        3,
        3,
        3,
        5,
        5,
        5,
        2,
        5,
        5,
        5,
        2,
        5,
        5,
        5,
        5,
        5,
        40,
        40,
        40,
        40,
        40,
        40,
        40,
        40,
        40,
        40,
        5,
        5,
    ]:
        raise ValueError('须使用线圈车间一楼 1.06 的 38 条原始模型线，不能对其他图套用修正')
    origin = lines[37][1:3]

    def metres(x, y):
        return round((x - origin[0]) / 1000, 4), round((y - origin[1]) / 1000, 4)

    xy = [(metres(x, y), metres(u, v)) for _, x, y, u, v in lines]
    if not (
        3.40 < xy[16][1][1] - xy[17][0][1] < 3.42
        and 4.27 < math.dist(*xy[7]) < 4.29
        and 0.67 < xy[24][0][1] - xy[26][0][1] < 0.69
    ):
        raise ValueError('CAD 原点、借道或孤线有变，请重新复核')
    return origin, xy, {r[5].replace('\n', ''): metres(*r[:2]) for r in data['tx']}


class Workshop(Plan):
    def __init__(self, source, corrections=None):
        super().__init__('coil106')
        self.origin, self.xy, self.labels = load_lines(source)
        self.homes, self.inventory, self.points_by_role = {}, {}, {}
        self.edits = dict(corrections or {})
        self.cad()
        self.garages()
        if self.edits:
            raise ValueError(f'未知动作点 {sorted(self.edits)}')
        for c in self.edges:
            a, b = c['startPos']['pos'], c['endPos']['pos']
            for i in (1, 2):
                c[f'controlPos{i}'] = {k: a[k] + i * (b[k] - a[k]) / 3 for k in ('x', 'y')}
            c['drive_reverse'] = bool(c['property'][0]['int32Value'])
            c['clearance_width_m'] = 5.0

    def node(self, name, x, y, role='road', source='仿真假设', kind='LocationMark', pre=None):
        self.point(name, round(x, 4), round(y, 4), kind, pre)
        self.points[name].update(zone=name[0], role=role, origin=source)
        self.points_by_role.setdefault(role, []).append(name)
        return name

    def pos(self, name):
        p = self.points[name]['pos']
        return p['x'], p['y']

    def dock(self, name, entry, tip, index):
        # CAD stubs can be shorter than the fork-inclusive footprint. They
        # determine the station, side and bearing, not a surveyed pallet pose.
        # Keep the exact tip in evidence. Extend only the simulation bay,
        # leaving its alignment point on the surveyed aisle by default.
        x, y = self.pos(entry)
        tx, ty = tip
        sign = math.copysign(1, ty - y)
        gap = abs(ty - y)
        depth = max(3.8, gap)
        d = float(self.edits.pop(name, depth))
        if not math.isfinite(d) or not 3.6 <= d <= 6:
            raise ValueError(f'{name} 的动作点距离须在 3.6 至 6 米内')
        turn = name[0] + 'T' + name[2:]
        assert turn == entry or abs(d - depth) > 0.001
        if entry != turn:
            self.node(turn, tx, y + sign * (depth - d), 'turn', f'修正 #{index}，人工调姿距离 {d:.3f} m')
            self.link(entry, turn)
        yaw = -sign * math.pi / 2
        desc = f'仿真假设，原图 #{index} 端点 ({tx:.4f}, {ty:.4f})，沿支线外延 {depth-gap:.3f} m'
        self.node(name, tx, y + sign * depth, 'work', desc, 'ActionPoint', turn)
        self.points[name]['cad_tip'] = [tx, ty]
        for p in (turn, name):
            self.points[p].update(dir=yaw, ignoreDir=False)
        self.points[name]['workcell'] = dict(
            map_version='1.0.6',
            kind='transfer',
            ingress=[turn, name],
            egress=[name, turn],
            pickup_height_m=0.30,
            dropoff_height_m=0.10,
            pallet='1000x1200',
            position_m=0.04,
            heading_rad=0.05,
            recognition=True,
            timeout_s=90,
            service_s=1.0,
            payload_kg=1500,
        )
        self.link(turn, name)

    def cad(self):
        xy = self.xy
        bx, by = xy[37][0]
        yx, yy = xy[20][0]
        top, low = xy[24][0][1], xy[13][0][1]
        gx = xy[9][0][0]
        red = xy[17][0][1]
        self.node('B0', bx, by, source='原图 #37')
        self.node('Y0', yx, yy, source='原图 #20')
        self.node('BLOW', bx, low, source='修正 #13/37')
        self.node('BTOP', bx, top, source='原图 #24/37')
        self.node('BRED', yx, top, 'shared', '红框上口 #16/24')
        self.node('BBR', yx, red, 'shared', '红框下口 #16/17')
        self.chain('B0', 'BLOW', 'BTOP', 'BRED', 'BBR')
        self.node('YLOW', yx, xy[31][0][1], source='去重 #16/20，接 #31')
        self.node('YBR', yx, red, 'shared', '红框下口 #16')
        self.node('YTOP', yx, xy[26][0][1], 'shared', '红框支口 #16/26')
        self.node('YRED', yx, top, 'shared', '红框上口 #16')
        self.chain('Y0', 'YLOW', 'YBR', 'YTOP', 'YRED')
        self.node('GLOW', gx, low, source='修正 #1/5/9')
        self.node('GTOP', gx, top, source='修正 #3/9')
        self.link('GLOW', 'GTOP')
        self.node('G0', xy[1][0][0], low, source='原图 #1')
        self.link('GLOW', 'G0')
        for k, label, dx in [('GIN', '入库', 0), ('GOUT', '出库', 0)]:
            tx, ty = self.labels[label]
            # Keep the two markings separate, with a common exclusive approach.
            self.node(k, tx + dx, ty, 'store', '图中文字定位，待停用')
            self.link('G0', k, reverse=True)
        # CAD line numbers are zero-based in source.json. The isolated
        # electrical-cabinet fragment (#7/#8) has no substantiated junction.
        for start, indices, base in [
            ('BLOW', [23, 22, 21, 15, 14], 1),
            ('BTOP', [36, 25, 4], 6),
            ('BBR', [18, 19], 9),
            ('YLOW', [32, 33, 34, 35], 1),
            ('YTOP', [30, 27, 28, 29], 5),
            ('GLOW', [0, 12, 11, 6], 1),
            ('GTOP', [10, 2], 5),
        ]:
            prev = 'BRED' if start == 'BTOP' else start
            road_y = self.pos(start)[1]
            for i, index in enumerate(indices, base):
                stub = xy[index]
                tx, ty = max(stub, key=lambda p: abs(p[1] - road_y))
                name = f'{start[0]}P{i:02}'
                offset = float(self.edits.get(name, 3.8))
                manual = abs(offset - max(3.8, abs(ty - road_y))) > 0.001
                entry = f"{start[0]}{'J' if manual else 'T'}{i:02}"
                self.node(entry, tx, road_y, 'junction' if manual else 'turn', f'原图 #{index}，主路交点')
                self.link(prev, entry)
                self.dock(name, entry, (tx, ty), index)
                if i % 2:
                    self.inventory[name] = 1000 + len(self.inventory) + 1
                prev = entry
        # Blue approaches the red branch only by this cut edge. No waiting
        # station, charger, garage, or connector exists anywhere past BRED.
        self.node('BEND', xy[13][0][0], low, source='原图 #13，蓝绿分界')
        self.link('BJ05' if 'BJ05' in self.points else 'BT05', 'BEND')
        self.node('BENDT', xy[24][1][0], top, source='原图 #24，蓝绿分界')
        self.link('BJ08' if 'BJ08' in self.points else 'BT08', 'BENDT')

    def split_green(self, x, y, xx):
        """A purpose-built, two-way 5 m test aisle on the simulated green extension."""
        # Half-metre grid cell boundary through the centre, two guarded tapers
        # and a 2.50 m centre-to-centre spacing along the straight.
        mid = round((y - 3.5) * 2 - 0.5) * 0.5 + 0.25
        portal = []
        for name, edge, center in [('GE', y - 7, mid - 1.25), ('GW', y, mid + 1.25)]:
            route = [
                self.node(name + c, at, h, 'road', '仿真假设，车库分向直道及收口')
                for c, at, h in [
                    ('A', x + 6.6, edge),
                    ('B', x + 14.6, center),
                    ('C', xx - 14.6, center),
                    ('D', xx - 6.6, edge),
                ]
            ]
            portal.append(route if name == 'GE' else route[::-1])
        self.lanes = dict(width=5.0, axis=mid, paths=portal)
        self.node('GDROP', x, y - 7)
        self.chain('G0', 'GDROP', *portal[0], 'GL0', one_way=True)
        self.chain('GEXT', *portal[1], 'G0', one_way=True)
        self.service('G', 5, 'GEA', x + 6.6, y - 13.6, False)
        self.service('G', 6, 'GWA', x + 6.6, y + 6.6, False)

    def garages(self):
        vehicle = 0
        for color, count in COLORS.items():
            x0, y0 = self.pos(color + '0')
            direction = -1 if color == 'B' else 1
            xx = x0 + {'B': 0, 'Y': 10, 'G': 40}[color]
            prev = color + '0'
            if color == 'Y':
                # Set the six front bays back from the lower production entrances.
                # Keep the original supply line and its blue crossing unchanged.
                self.node('YTURN', xx, y0)
                y0 -= 8
                prev = self.node('YOUT', xx, y0)
                self.chain('Y0', 'YTURN', prev)
            elif color == 'G':
                prev = self.node('GEXT', xx, y0)
            far = None
            for row in range(count // 10):
                y = y0 - 7 - row * 14
                line = self.node(f'{color}L{row}', xx, y, 'gate')
                self.link(prev, line)
                prev = line
                for col in range(1, 13):
                    x = xx + direction * col * 6.6
                    slot = f'{color}S{row}{col:02}'
                    self.node(slot, x, y, 'stop')
                    self.link(line, slot)
                    line = slot
                    if col <= 10:
                        vehicle += 1
                        key = f'A{vehicle}'
                        self.homes[f'V{vehicle}'] = key
                        self.node(key, x, y - 6.6, 'home')
                        self.points[key].update(zone=color, dir=math.pi / 2, ignoreDir=False)
                        self.link(slot, key, reverse=True)
                    else:
                        self.service(color, row + 1, slot, x, y - 6.6, col == 12)
                end = self.node(f'{color}R{row}', xx + direction * 13 * 6.6, y, 'gate')
                self.link(line, end)
                if far:
                    self.link(far, end)
                far = end
            # A second set on the outer edge near the production approaches.
            prev = color + '0'
            if color == 'Y':
                prev = 'YOUT'
            elif color == 'G':
                prev = 'GEXT'
            for i in range(count // 5):
                x = xx + direction * (i + 1) * 6.6
                point = self.node(f'{color}F{i}', x, y0, 'stop')
                self.link(prev, point)
                prev = point
                if color != 'G' or i not in (2, 4):
                    self.service(color, count // 10 + i // 2 + 1, point, x, y0 + 6.6, i % 2 == 1)
                if i % 2:
                    self.link(point, f'{color}S0{i+1:02}')

            if color == 'G':
                self.split_green(x0, y0, xx)

    def service(self, color, index, entry, x, y, charge):
        key = f'{color}C{index:02}' if charge else f'{color}W{index:02}'
        self.node(key, x, y, 'plug' if charge else 'wait', kind='ChargePoint' if charge else 'LocationMark')
        self.link(entry, key)

    def document(self):
        doc = super().document()
        doc['coil'] = dict(
            schema=1,
            origin_mm=self.origin,
            lanes=self.lanes,
            axes='east,north',
            units='m',
            excluded=[7, 8],
            red=['BRED', 'BBR', 'YRED', 'YTOP', 'YBR'],
        )
        return doc

    def policy(self):
        return dict(
            homes=self.homes,
            kinematics=dict(
                empty=1.8,
                loaded=1.5,
                reverse=0.4,
                dock=0.28,
                acceleration=0.55,
                braking=0.75,
                pivot=0.55,
                bend=0.68,
                radius=1.30,
                empty_soc_per_m=0.0004,
                loaded_soc_per_m=0.00055,
            ),
            headings={k: [p['dir'], p['ignoreDir']] for k, p in self.points.items()},
            cells={
                k: {x: y for x, y in p['workcell'].items() if x != 'map_version'}
                for k, p in self.points.items()
                if 'workcell' in p
            },
            basis=self.document()['coil'],
            initial_stock=self.inventory,
            coordinates={k: list(self.pos(k)) for k in self.points},
            stations={k: [p['zone'], p['role']] for k, p in self.points.items()},
            directions={e['instanceName']: int(e['drive_reverse']) for e in self.edges},
            red=['BP09', 'BP10'],
        )

    def parking_clearance(self):
        def distance(p, a, b):
            u, v = b[0] - a[0], b[1] - a[1]
            t = min(1, max(0, ((p[0] - a[0]) * u + (p[1] - a[1]) * v) / (u * u + v * v)))
            return math.dist(p, (a[0] + t * u, a[1] + t * v))

        pairs = [(e['startPos']['instanceName'], e['endPos']['instanceName']) for e in self.edges]
        clearance = {}
        for n, p in self.points.items():
            if p['role'] in ('home', 'plug', 'wait'):
                gap, a, b = min(
                    (distance(self.pos(n), self.pos(a), self.pos(b)), a, b)
                    for a, b in pairs
                    if n not in (a, b)
                )
                clearance[n] = dict(nearest=[a, b], metres=round(gap, 4))
        return clearance

    def audit(self):
        from collections import defaultdict
        import sys

        sys.path.insert(0, str(ROOT / 'warehouse_dispatch_ws_20261104/src/warehouse_sim'))
        from warehouse_sim.route_graph import RouteGraph

        graph = RouteGraph(document=self.document(), clearance=lambda x, y: True)
        links = defaultdict(set)
        for a, b in graph.edges:
            assert self.points[a]['zone'] == self.points[b]['zone']
            links[a].add(b)

        def visit(start, avoid=None):
            todo = [start]
            seen = set(todo)
            while todo:
                a = todo.pop()
                for b in links[a] - seen:
                    if (a, b) == avoid:
                        continue
                    seen.add(b)
                    if self.points[b]['className'] == 'LocationMark':
                        todo.append(b)
            return seen

        rows = []
        for vehicle, home in self.homes.items():
            group = self.points[home]['zone']
            reached = visit(home)
            assert reached == {k for k, p in self.points.items() if p['zone'] == group}
            assert all(home in visit(s) for s in [next(iter(links[home]))])
            by_role = Counter(self.points[s]['role'] for s in sorted(reached))
            assert by_role['work'] >= 2 and by_role['plug'] == by_role['wait'] == COLORS[group] // 5
            assert all((a, b) in graph.reverse_edges for a in links[home] for b in [home])
            rows.append(dict(vehicle=vehicle, color=group, home=home, reachable=len(reached), roles=by_role))
        assert {k for k in (visit('B0') - visit('B0', ('BRED', 'BBR'))) if k in graph.workcells} == {
            'BP09',
            'BP10',
        }
        assert all('B0' in visit(k) for k in ('BP09', 'BP10'))
        assert len(graph.workcells) == 24 and len(rows) == 100
        gaps = self.parking_clearance()
        if min(row['metres'] for row in gaps.values()) < 6.1:
            raise ValueError('外围停车、暂停或充电位影响其他通道')
        return dict(
            points=len(self.points),
            edges=len(self.edges),
            vehicles=rows,
            parking_clearance=gaps,
            roles=Counter(p['role'] for p in self.points.values()),
            red_length=math.dist(self.pos('BRED'), self.pos('BBR')),
            excluded=[7, 8],
        )

    def write(self, root):
        root.mkdir(parents=True, exist_ok=False)
        report = self.audit()
        for k, v in [
            ('demo.smap', self.document()),
            ('inventory.json', self.inventory),
            ('zoning.json', self.policy()),
            ('audit.json', report),
        ]:
            (root / k).write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding='utf8')
        self.references(root)
        print({k: v for k, v in report.items() if k not in ('vehicles', 'parking_clearance')})

    def references(self, root):
        """Keep the operator's point list and first orders next to the local map."""
        with (root / 'stations.csv').open('x', encoding='utf-8-sig', newline='') as f:
            out = csv.writer(f)
            out.writerow(['站点', '区域', '角色', 'X/m', 'Y/m', '角度/弧度', '入口调姿', '初始标签', '依据'])
            for key, p in self.points.items():
                out.writerow(
                    [
                        key,
                        p['zone'],
                        p['role'],
                        *self.pos(key),
                        p['dir'],
                        p.get('workcell', {}).get('ingress', [''])[0],
                        self.inventory.get(key),
                        p['origin'],
                    ]
                )
        with (root / 'demo-orders.csv').open('x', encoding='utf-8-sig', newline='') as f:
            out = csv.writer(f)
            out.writerow(['单号', '任务类型', '车辆', '取货点', '目标点', '停靠点', '优先级', '待命秒数'])
            for code, start, end, rank in [
                ('blue', 'BP09', 'BP10', '高'),
                ('yellow', 'YP05', 'YP06', '中'),
                ('green', 'GP01', 'GP02', '中'),
            ]:
                out.writerow(['first-' + code, '搬运', '', start, end, '', rank, ''])


def pair_map(distance=None):
    p = Plan('continuation')
    spine = [
        ('A1', -69 if distance else -18),
        ('P0', -12),
        ('H', -5),
        ('Q0', 3),
        ('B', 12),
        ('X', 12 + (distance or 3)),
        ('D0', 24),
        ('E', 33),
        ('F', 42),
        ('A2', 48 + (distance or 3)),
    ]
    for k, x in spine:
        p.point(k, x, 0)
    p.chain(*(k for k, _ in spine))
    for k, start, x in [('P', 'P0', -12), ('Q', 'Q0', 3), ('C', 'X', 12 + (distance or 3)), ('D', 'D0', 24)]:
        p.station(k, start, x, 4)
        for mark in (start, k):
            p.points[mark].update(ignoreDir=False, dir=-math.pi / 2)
        p.points[k]['workcell'] = dict(
            kind='transfer',
            map_version='1.0.6',
            ingress=[start, k],
            egress=[k, start],
            pickup_height_m=0.30,
            dropoff_height_m=0.10,
            recognition=True,
            service_s=0.6,
            timeout_s=90,
        )
    p.point('ALT', 12, -9)
    p.point('SIDE', 33, -9)
    p.chain('B', 'ALT', 'SIDE', 'E')
    p.station('CP', 'F', 42, -7, 'ChargePoint')
    for curve in p.edges:
        a, b = (curve[k]['pos'] for k in ('startPos', 'endPos'))
        for i in (1, 2):
            curve[f'controlPos{i}'] = {k: a[k] + i * (b[k] - a[k]) / 3 for k in ('x', 'y')}
        curve['drive_reverse'] = bool(curve['property'][0]['int32Value'])
    return p.document()


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('directory', type=Path)
    cli.add_argument('--source', type=Path, default=SOURCE)
    cli.add_argument('--corrections', type=Path, help='按 AP 名逐项校正入口到库位的距离，单位米')
    options = cli.parse_args()
    corrections = (
        json.loads(options.corrections.read_text(encoding='utf-8-sig')) if options.corrections else {}
    )
    Workshop(options.source, corrections).write(options.directory)
