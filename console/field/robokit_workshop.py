"""Fail-closed workshop access control. The trusted roster is independent of uploaded SMAP metadata."""
import json

from field.robokit_evidence import require


def validate_workshop(doc, policy):
    require(isinstance(doc, dict), '须提交完整地图文档')
    require(bool(doc.get('coil')) == bool(policy), '车间图与受信分色清单必须同时使用')
    if not policy:
        return
    require(isinstance(doc['coil'], dict) and doc['coil'].get('schema') == 1, '车间图缺少版本')
    if 'basis' in policy:
        require(doc['coil'] == policy['basis'], '坐标基准或共享路段限制发生变化')
        require(
            len(doc['advancedPointList']) == len(policy['stations'])
            and len(doc['advancedCurveList']) == len(policy['directions']),
            '受信点或道路数发生变化',
        )
    points = {p['instanceName']: p for p in doc['advancedPointList']}
    stations = policy['stations']
    require(set(stations) == set(points), '站点清单与受信车间部署不符')
    types = {'work': 'ActionPoint', 'plug': 'ChargePoint'}
    for name, (zone, role) in stations.items():
        p = points[name]
        require(
            [p.get('zone'), p.get('role')] == [zone, role]
            and zone in ('B', 'Y', 'G')
            and types.get(role, 'LocationMark') == p['className'],
            name + ' 站型或分色限制丢失',
        )
        if 'coordinates' in policy:
            require(
                [p['pos']['x'], p['pos']['y']] == policy['coordinates'][name], '受限站点位置已变，请重新审核坐标及入口 ' + name
            )
        if 'headings' in policy:
            require([p.get('dir'), p.get('ignoreDir')] == policy['headings'][name], name + ' 停靠朝向有变')
        if role == 'work':
            if 'cells' in policy:
                cell = p.get('workcell')
                require(
                    isinstance(cell, dict)
                    and {k: v for k, v in cell.items() if k != 'map_version'} == policy['cells'][name]
                    and cell.get('map_version') == str(doc['header']['version']),
                    name + ' 工艺或图版未核准',
                )
            cell = p.get('workcell') or {}
            entry = cell.get('ingress', [None])[0]
            require(
                stations.get(entry) == [zone, 'turn']
                and cell.get('ingress') == [entry, name]
                and cell.get('egress') == [name, entry]
                and cell.get('recognition') is True,
                name + ' 缺少授权入口或识别条件',
            )
    seen = {}
    for edge in doc['advancedCurveList']:
        a, b = (edge[s]['instanceName'] for s in ('startPos', 'endPos'))
        require(stations[a][0] == stations[b][0] and edge['instanceName'] == a + '-' + b, '禁止跨色连接或改换线路端点')
        if 'coordinates' in policy:
            require(edge.get('className') == 'DegenerateBezier', '车间道路形状变更需重新核准')
            for i in (1, 2):
                for axis in ('x', 'y'):
                    x, y = points[a]['pos'][axis], points[b]['pos'][axis]
                    require(
                        abs(edge[f'controlPos{i}'][axis] - (x + i * (y - x) / 3)) < 1e-6, '禁止修改受限道路轨迹绕过车间分区'
                    )
        if 'basis' in policy:
            directions = [
                p.get('int32Value') for p in edge.get('property', []) if p.get('key') == 'direction'
            ]
            require(
                edge.get('clearance_width_m') == 5
                and type(edge.get('drive_reverse')) is bool
                and directions == [int(edge['drive_reverse'])],
                '通道或行驶方向配置不符',
            )
        seen[edge['instanceName']] = int(edge.get('drive_reverse', False))
    require(seen == policy['directions'], '有向道路、倒入或退出限制丢失，请核对车间图')
    for a, b in [('BRED', 'YRED'), ('BBR', 'YBR')]:
        require(points[a]['pos'] == points[b]['pos'], '蓝黄共用段两口须保持一致')


class WorkshopAccess:
    def workshop_stock(self):
        inventory = dict(self.cfg.get('zoning', {}).get('initial_stock', {}))
        if inventory:
            with self.dispatch.lock:
                for (raw,) in self.db.execute("SELECT evidence FROM rk_cargo ORDER BY rowid"):
                    item = json.loads(raw)
                    if item['stage'] == 'pickup':
                        inventory.pop(item['station'], None)
                    if item['stage'] == 'dropoff':
                        inventory[item['station']] = item.get('tag')
        return inventory

    def workshop_role(self, node):
        return self.cfg['zoning']['stations'][node][1]

    def workshop_match(self, name, node):
        policy = self.cfg.get('zoning')
        if not policy:
            return True
        home = policy['homes'][name]
        group, role = policy['stations'].get(node, (None, None))
        return policy['stations'][home][0] == group and (role != 'home' or home == node)

    def validate_workshop_order(self, spec, *, internal=False):
        policy = self.cfg.get('zoning')
        if not policy:
            return
        stations = policy['stations']
        kind = spec.get('type', 'move')
        hand = spec.get('handover') or {}
        robots = [r for r in (spec.get('robot'), hand.get('robot')) if r]
        points = [
            spec.get('target'),
            spec.get('pickup'),
            spec.get('exit'),
            hand.get('station'),
            hand.get('exit'),
        ]
        via = spec.get('work', {}).get('via', [])
        points += via + spec.get('chain', [])
        for row in spec.get('additional', []):
            points.extend((row['pickup'], row['target']))
        points = [x for x in points if x is not None]
        require(points and all(s in stations for s in points), '请核实当前车间站点')
        require(len({stations[s][0] for s in points}) == 1, '取卸、途经和停车必须属于同一颜色')
        require(all(self.workshop_match(r, s) for r in robots for s in points), '车辆与工位颜色或固定车位不符')
        parks = ('wait', 'home', 'store')
        for s in (spec.get('exit'), hand.get('exit')):
            if s and not internal:
                require(self.workshop_role(s) in parks, '停车请选择同色暂停位、本车位或允许待停的入出库位')
        if kind in ('move', 'standby', 'return', 'chain') and not internal:
            require(self.workshop_role(spec['target']) in parks, '禁止在主路、共用段或转向点停车')
        if kind in ('maintenance', 'inspection'):
            require(self.workshop_role(spec['target']) in ('wait', 'store'), '工序须在安全待停位执行')
        require(
            all(
                self.workshop_role(s) in ('road', 'gate', 'stop', 'wait') and s not in ('BEND', 'BENDT')
                for s in via + spec.get('chain', [])[:-1]
            ),
            '必经点不能占用工位入口或借道',
        )
        if not internal:
            require(all(s not in ('BRED', 'BBR', 'YRED', 'YBR', 'YTOP') for s in points), '共用段只能按作业目标穿越')

    def auto_park(self, spec, jobs):
        target = spec['target']
        stations = self.cfg['zoning']['stations']
        reserved = {j['spec'].get('exit', j['spec'].get('target')) for j in jobs}
        occupied = {u.observe().get('current_station') for u in self.units.values()}
        candidates = []
        for k, (zone, role) in stations.items():
            if role != 'wait' or zone != stations[target][0] or k in reserved or k in occupied:
                continue
            try:
                candidates.append((self.path(target, k)[2], k))
            except ValueError:
                continue
        if candidates:
            return min(candidates)[1]
        homes = self.cfg['zoning']['homes']
        if spec.get('robot'):
            return homes[spec['robot']]
        # Placeholder for route validation only. Bind to the winning car before granting any leg.
        return next(h for h in homes.values() if stations[h][0] == stations[target][0])

    def workshop_job(self, job, name):
        if (
            not self.cfg.get('zoning')
            or not job.get('auto_park')
            or self.workshop_role(job['spec']['exit']) != 'home'
        ):
            return job
        home = self.cfg['zoning']['homes'][name]
        return dict(job, spec=dict(job['spec'], exit=home), goals=job['goals'][:-1] + [home])

    def check_workshop_grant(self, j, name):
        policy = self.cfg.get('zoning')
        if not policy:
            return
        work = {j['spec'].get('pickup'), j['spec']['target']}
        work.update(j.get('goals', []))
        for leg in j['legs']:
            for a, b in leg:
                require(
                    self.workshop_match(name, a)
                    and self.workshop_match(name, b)
                    and a + '-' + b in policy['directions'],
                    '授权路线不属于本车颜色或车位',
                )
                if {a, b} == {'BRED', 'BBR'}:
                    require(set(policy['red']).intersection(work), '无对应蓝色支路作业，不得借道')
