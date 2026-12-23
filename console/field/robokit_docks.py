"""Apply validated SMAP docking constraints to the actual TCP fleet and its durable grants."""

import time
from field.robokit_evidence import require, stationary
from field.site_operations import finite


def dock_step(j):
    if j.get('dock_steps'):
        return j['dock_steps'][j['leg']]
    return {}


def heights(stage, profile, work, carry):
    if profile:
        lift = profile.fork_height('pickup')
        down = profile.fork_height('dropoff')
    else:
        lift = work.get('lift', 0.22)
        down = work.get('down', 0.085)
    travel = work.get('travel', carry if stage == 'dropoff' else lift)
    require(0.085 <= down < lift <= 1.6 and down < travel <= 1.6, '工位取卸高度与货叉行驶高度冲突')
    return lift, down, travel


class ProfiledDocks:
    def dock_graph(self):
        if getattr(self, '_dock_version', None) != self.mid:
            graph = None
            if any('workcell' in p for p in self.doc['advancedPointList']):
                from warehouse_sim.route_graph import RouteGraph

                graph = RouteGraph(document=self.doc, clearance=lambda x, y: True)
            self._dock_graph = graph
            self._dock_version = self.mid
        return getattr(self, '_dock_graph', None)

    def dock_defaults(self, pickup, target):
        graph = self.dock_graph()
        cells = graph.workcells if graph else {}
        a, b = cells.get(pickup), cells.get(target)
        return (a.fork_height('pickup') if a else 0.22, b.fork_height('dropoff') if b else 0.085)

    def validate_docks(self, j):
        # Validate both halves before the first vehicle touches a pallet.
        spec = j['spec']
        graph = self.dock_graph()
        if not graph:
            require('pallet' not in spec, '地图未登记工位托盘规格')
            return
        actions = list(zip(j['goals'], j['phases']))
        if j.get('exchange'):
            actions.extend([(j['exchange']['station'], 'pickup'), (spec['target'], 'dropoff')])
        cells = graph.workcells
        if not any(node in cells for node, _ in actions):
            require('pallet' not in spec, '工位未登记托盘规格')
            return
        work = spec.get('work', {})
        carry = 0.22
        pallet = None
        limits = []
        for node, stage in actions:
            profile = cells.get(node)
            require(not profile or stage in ('pickup', 'dropoff'), '不能把工位当作途经点或退出站')
            if stage not in ('pickup', 'dropoff'):
                continue
            lift, down, travel = heights(stage, profile, work, carry)
            carry = travel
            limits.extend([lift, down, travel])
            if not profile:
                require('pallet' not in spec, '指定托盘时取卸双方必须登记工位')
                continue
            require(profile.kind in ('transfer', stage), '工位工艺方向不允许该操作')
            if stage == 'pickup' and spec.get('recfile'):
                require(profile.recognition, '指定识别文件与当前工位识别配置冲突')
            if profile.recognition and stage == 'pickup':
                j['needs_recognition'] = True
            for path in profile.paths:
                require(all(n == node or n in self.roads().transit for n in path), '工位进退通道只能经过 LM')
            before = [
                p.get('stringValue')
                for p in graph.stations[node].get('property', [])
                if p.get('key') == 'prepoint'
            ]
            require(not before or before == [profile.ingress[0]], '工位前置站与倒入路线冲突')
            require(spec.get('weight_kg', 0) <= profile.payload_kg, '工位载荷上限不足')
            if stage == 'pickup' and not j.get('exchange'):
                pallet = None
            require(
                spec.get('pallet', profile.pallet) == profile.pallet and pallet in (None, profile.pallet),
                '工位托盘规格不匹配',
            )
            pallet = profile.pallet
            value = 'lift' if stage == 'pickup' else 'down'
            require(value not in work or abs(work[value] - profile.fork_height(stage)) < 1e-6, '任务与工位标定叉高冲突')
        j['dock_heights'] = sorted(set(limits))
        selected = [spec['robot']] if spec.get('robot') else self.units
        require(
            any(
                self.roster[n]['enabled'] and not self.qualified(n, spec) and self.dock_capable(n, j)
                for n in selected
            ),
            '无符合工位车型、叉高及载重的车辆',
        )
        if j.get('exchange'):
            require(self.dock_capable(j['exchange']['receiver'], j), '接续车与工位不匹配')

    def dock_capable(self, name, j):
        return not j.get('dock_heights') or (
            self.catalog[name]['model'] == 'SFL-CDD20-Y'
            and all(self.profiles[name].height(h) for h in j['dock_heights'])
            and (not j.get('needs_recognition') or 'pallet_recognition' in self.profiles[name].enabled)
        )

    def planned_route(self, start, j, *, pieces=False):
        if j['kind'] == 'chain' and any(
            'fork_dist' in opt for opt in j['spec'].get('work', {}).get('options', [])
        ):
            from field.robokit_forks import actuated_route

            return actuated_route(self, start, j)
        if not j.get('dock_heights'):
            legs, cells, cost = self.route(start, j['goals'])
            self.workcell_entry(j, legs)
            return legs, cells, cost, {}
        from warehouse_sim.workcell import MAX_DOCK_SPEED_MPS

        cells = self.dock_graph().workcells
        work = j['spec'].get('work', {})
        from field.robokit_roads import CellMask
        steps, legs, area = [], [], []
        at, meters = start, 0.0
        carry = 0.22
        empty_height = None
        payload = 2000.0
        # The very first post-lift check covers the downstream dock too. A
        # compliant pickup alone is not permission to transport an overweight pallet.
        pair_limit = 2000.0
        per_pickup = {}
        for index in reversed(range(len(j['phases']))):
            profile = cells.get(j['goals'][index])
            limit = profile.payload_kg if profile else 2000.0
            if j['phases'][index] == 'dropoff':
                pair_limit = limit
                if j.get('exchange') and not j['exchange'].get('released_ns'):
                    final = cells.get(j['spec']['target'])
                    if final:
                        pair_limit = min(pair_limit, final.payload_kg)
            if j['phases'][index] == 'pickup':
                per_pickup[index] = min(limit, pair_limit)

        def add(node, stage, *, path=None, **detail):
            nonlocal at, meters
            if not path and node == at:
                return
            if path:
                require(path[0] == at and path[-1] == node and len(path) <= 65, '工位授权起止点或长度异常')
                leg = list(zip(path, path[1:]))
                detail.update(
                    max_speed=MAX_DOCK_SPEED_MPS,
                    method='backward' if detail['motion'] == 'ingress' else 'forward',
                )
            else:
                selected = self.route_edges(at,node) if pieces else self.path(at,node)[0]
                leg = [(e['from'], e['to']) for e in selected]
            for a, b in leg:
                require((a, b) in self.roads().edges, '工位线路封闭或不存在')
                area.append(self.roads().cells(a, b))
                meters += self.roads().edges[a, b]['length']
            legs.append(leg)
            steps.append(dict(goal=node, stage=stage, payload=payload, **detail))
            at = node

        for index, (node, stage) in enumerate(zip(j['goals'], j['phases'])):
            if stage not in ('pickup', 'dropoff'):
                add(node, stage, expected=carry if stage == 'travel' else empty_height, travel=carry)
                continue
            profile = cells.get(node)
            lift, down, travel = heights(stage, profile, work, carry)
            pickup = stage == 'pickup'
            if pickup:
                payload = per_pickup[index]
            if profile:
                payload = min(payload, profile.payload_kg)
                before = 'approach' if pickup else 'travel'
                before_values = dict(dock=node, travel=carry, expected=empty_height if pickup else carry)
                add(profile.approach, before, motion='approach', **before_values)
                if profile.maneuver:
                    add(profile.ingress[0], before, path=profile.maneuver, motion='maneuver', **before_values)
            add(
                node,
                stage,
                path=profile.ingress if profile else None,
                dock=node if profile else None,
                motion='ingress',
                expected=lift if pickup else down,
                lift=lift,
                down=down,
                travel=travel,
                recognize=bool(profile and pickup and profile.recognition),
                service_s=profile.service_s if profile else None,
            )
            if pickup:
                carry = travel
            else:
                empty_height = down
            if profile:
                add(
                    profile.clearance,
                    'travel' if pickup else 'exit',
                    path=profile.egress,
                    motion='egress',
                    dock=node,
                    travel=carry,
                    expected=carry if pickup else down,
                )
        plan = dict(
            dock_steps=steps,
            goals=[v['goal'] for v in steps],
            phases=[v['stage'] for v in steps],
            dock_order=dict(goals=j['goals'], phases=j['phases']),
        )
        self.workcell_entry(dict(j, **plan), legs)
        return legs, (tuple(area) if pieces else CellMask.combine(area)), meters, plan

    def check_dock_pose(self, j, p, position, *, before=False):
        step = dock_step(j)
        if not step.get('dock') or (before and step['motion'] == 'approach'):
            return
        graph = self.dock_graph()
        profile = graph.workcells[step['dock']]
        node = j['segments'][0]['source_id'] if before else step['goal']
        for sample in (p, position):
            pose = [sample.get(k) for k in ('x', 'y', 'angle')]
            require(
                self.at(sample, node)
                and stationary(p)
                and finite(sample.get('confidence'))
                and 0.8 <= sample['confidence'] <= 1
                and profile.matches(graph, node, pose),
                '工位方向、定位精度或停车位置不符',
            )
            if not before and step['motion'] == 'egress':
                require(profile.cleared(graph, pose), '工位外廓或清场距离不符')

    def dock_limit(self, j):
        step = dock_step(j)
        return self.dock_graph().workcells[step['dock']] if step.get('dock') else None

    def dock_timeout(self, j):
        step = dock_step(j)
        if step.get('motion') not in ('ingress', 'egress', 'maneuver') or not step.get('dock'):
            return False
        if j.get('dock_review', {}).get('task_id') == j['segments'][-1]['task_id']:
            return False
        elapsed = (time.perf_counter_ns() - j['intent_ns']) / 1e9
        return elapsed < 0 or elapsed > self.dock_limit(j).timeout_s

    def review_dock(self, j, body):
        self.require_current(j, body)
        require(
            j['state'] == 'unknown'
            and self.dock_timeout(j)
            and j.get('dock_stopped')
            and body.get('task_id') == j['segments'][-1]['task_id']
            and body.get('confirm') is True
            and self.supports('transport', j['vehicle']),
            '仅允许复核已停稳且具有完整反馈的工位超时段',
        )
        note = body.get('note')
        require(isinstance(note, str) and 1 <= len(note.strip()) <= 256, '请记录工位人工核对情况')
        proof = dict(
            task_id=body['task_id'],
            grant=j['grant'],
            vehicle=j['vehicle'],
            leg=j['leg'],
            note=note.strip(),
            time=time.time(),
        )
        j.setdefault('dock_reviews', []).append(proof)
        self.save(j, 'checking', '已记录工位核实，等待复查原授权与终态', dock_review=proof)
        self.arrival.set()
        return j
