"""Fail-closed workshop access control. The trusted roster is independent of uploaded SMAP metadata."""
import json

from field.robokit_deployment import workshop_enabled
from field.robokit_evidence import require


def validate_workshop(doc, policy):
    require(isinstance(doc, dict), '须提交完整地图文档')
    require(bool(doc.get('coil')) == bool(policy), '车间图与受信分色清单必须同时使用')
    if not policy:
        return
    require(isinstance(doc['coil'], dict) and doc['coil'].get('schema') == 1, '车间图缺少版本')
    if 'basis' in policy:
        from field.robokit_lane import certified_lanes

        certified_lanes(doc)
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

    def released_pallet(self, job):
        """An empty trip to parking may outlive the actual release of an AP.

        Require both persisted records under the same grant. This only removes
        an inventory dependency. The truck's route remains in occupancy, even
        when the next order can already reach a separate stop line.
        """
        moves = job.get('stock_moves', ())
        steps = job.get('dock_steps', ())
        held = job.get('custody', {})
        completed = job.get('completed_legs', ())
        if (
            job.get('kind') != 'transport'
            or len(moves) != 1
            or len(steps) < 4
            or not job.get('grant')
            or job.get('exchange')
            or job.get('cycle_pallet')
            or job.get('retired')
            or job.get('interruption')
            or job.get('cancel')
            or job.get('change')
            or job.get('leg') != len(steps) - 1
            or len(completed) != len(steps) - 1
            or not completed[-1]
            or not completed[-2]
            or not job.get('segments')
            or any(m.get('operation') for m in job['segments'])
            or steps[-1]['stage'] != 'exit'
            or steps[-2].get('motion') != 'egress'
            or steps[-2]['stage'] != 'exit'
            or steps[-3]['stage'] != 'dropoff'
            or not held.get('cleared_ns')
        ):
            return
        src, dst, tag = moves[0]
        turn = steps[-2]['goal']
        if not (
            workshop_enabled(self)
            and self.mid == job['map_id'] == held.get('map_id')
            and held.get('state') == 'at_station'
            and held.get('holder') == dst == steps[-3]['goal'] == steps[-2]['dock']
            and held.get('cleared') == turn == job['segments'][0]['source_id']
            and held.get('tag') == job.get('cargo_tag') == tag
            and tag
            and held.get('grant') == job['grant']
            and held.get('vehicle') == job.get('vehicle')
            and held.get('observed') == []
            and held.get('detection') is not None
        ):
            return
        with self.dispatch.lock:
            rows = self.db.execute(
                'SELECT evidence FROM rk_cargo WHERE grant_id=? AND job=? AND vehicle=? '
                'AND leg IN (?,?) ORDER BY leg',
                (job['grant'], job['id'], job['vehicle'], job['leg'] - 2, job['leg'] - 1),
            ).fetchall()
        if len(rows) != 2:
            return
        drop, exit = [json.loads(row[0]) for row in rows]
        if not (
            drop.get('stage') == 'dropoff'
            and drop.get('station') == dst
            and drop.get('segment') == held.get('segment') == completed[-2][-1]['task_id']
            and drop.get('verified_ns') == held.get('verified_ns')
            and drop.get('detection') == held.get('detection')
            and exit.get('stage') == 'exit'
            and exit.get('motion') == 'egress'
            and exit.get('clearance_checked') is True
            and exit.get('station') == turn
            and exit.get('dock') == dst
            and exit.get('segment') == completed[-1][-1]['task_id']
            and exit.get('verified_ns') == held['cleared_ns']
            and all(
                r.get('tag') == tag
                and r.get('grant') == job['grant']
                and r.get('observed') == []
                and r.get('job') == job['id']
                and r.get('vehicle') == job['vehicle']
                and r.get('map_id') == self.mid
                for r in (drop, exit)
            )
        ):
            return
        return dict(
            job=job['id'],
            grant=job['grant'],
            vehicle=job['vehicle'],
            map_id=self.mid,
            source=src,
            station=dst,
            tag=tag,
            turn=turn,
            segment=exit['segment'],
            verified_ns=held['cleared_ns'],
        )

    def running_dock_leg(self, row):
        """Tie a forecast to the real active leg, including its original TCP receipt."""
        leg = row.get('leg')
        segments = row.get('segments') or []
        sent = (row.get('wire_sends') or [{}])[-1]
        return bool(
            row.get('state') == 'executing'
            and row.get('kind') == 'transport'
            and row.get('map_id') == self.mid
            and row.get('vehicle') == sent.get('vehicle')
            and row.get('grant')
            and row['grant'] == sent.get('grant')
            and isinstance(leg, int)
            and 0 < leg < len(row.get('dock_steps', ()))
            and leg == sent.get('leg')
            and segments
            and segments[0].get('task_id')
            and segments[0]['task_id'] == sent.get('task_id')
            and sent.get('output_ns')
            and (sent.get('reply_ns') or sent.get('feedback_ns'))
            and not any(
                row.get(k) for k in ('cancel', 'change', 'cut', 'blocked_send', 'missing', 'interruption')
            )
        )

    def confirmed_dropoff_approach(self, parent, src, tag):
        """While ForkUnload is in flight, keep stock locked to the original truck.

        The preceding laden segment and the current unload must both match.
        This evidence only prices an empty drive inside the garage.
        """
        if not self.running_dock_leg(parent):
            return False
        seen = parent['custody']
        name = parent['vehicle']
        k = parent['leg']
        step = parent['dock_steps'][k]
        completed = parent.get('completed_legs') or []
        segment = parent['segments'][-1]
        mass = seen.get('mass')
        return bool(
            seen.get('state') == 'dropoff_pending'
            and seen.get('stage') == 'travel'
            and seen.get('job') == parent['id']
            and seen.get('leg') == k - 1
            and seen.get('vehicle') == seen.get('holder') == name
            and seen.get('map_id') == self.mid
            and seen.get('grant') == parent['grant']
            and seen.get('station') == step.get('goal') == step.get('dock') == src
            and seen.get('tag') == parent.get('cargo_tag') == tag
            and seen.get('observed') == [tag]
            and type(mass) in (int, float)
            and 0 < mass <= step.get('payload', 0)
            and len(completed) == k
            and completed[-1]
            and seen.get('segment')
            and seen['segment'] == completed[-1][-1].get('task_id')
            and seen.get('verified_ns')
            and seen['verified_ns'] <= parent['wire_sends'][-1]['output_ns']
            and step.get('stage') == 'dropoff'
            and segment.get('operation') == 'ForkUnload'
            and segment.get('id') == src
        )

    def projected_gate_order(self, parent, job, by_id, now, areas=None):
        """Estimate whether the parent can still turn straight back after unloading.

        Use stopped followers and verified users still on the same corridor.
        A forecast never grants a driving permit or changes the actual queue.
        """
        name = parent.get('vehicle')
        proof = parent.get('approach_receipt') or {}
        grant = parent.get('selection', {}).get('chosen', {})
        if (
            parent['state'] != 'awaiting_road'
            or parent.get('leg') != 0
            or not parent.get('approach_stop')
            or proof.get('released_ns')
            or not proof.get('stopped_ns')
            or proof.get('grant') != parent['grant']
            or proof.get('vehicle') != name
            or proof.get('station') != parent['approach_stop']
            or proof.get('map_id') != self.mid
            or grant.get('robot') != name
            or not grant.get('approach_s')
            or grant.get('unloaded_clear_s', 0) <= grant['approach_s']
            or name not in self.work_exits
        ):
            return
        parked = self.roads().stop_cells(parent['approach_stop'])
        ahead, behind, parallel = [], [], []
        for row in by_id.values():
            peer = row.get('vehicle')
            stop = row.get('approach_receipt') or {}
            # The vehicle immediately ahead may already be on the
            # corridor. Use its actual remaining authority and the time
            # from its confirmed gate release, never an expired stop.
            if (
                areas
                and peer
                and peer != name
                and peer in areas
                and stop.get('released_ns')
                and stop.get('stopped_ns')
                and stop['stopped_ns'] <= stop['released_ns']
                and stop.get('map_id') == self.mid
                and stop.get('vehicle') == peer
                and stop.get('grant') == row.get('grant')
                and stop.get('station') == row.get('approach_stop')
                and row.get('approach_stop')
                and not row.get('rotation_id')
                and not row.get('bay_stop')
                and self.workshop_match(peer, job['spec']['pickup'])
                and self.running_dock_leg(row)
                and row['wire_sends'][-1]['output_ns'] >= stop['released_ns']
                and not areas[peer].isdisjoint(self.work_exits[name])
            ):
                ahead.append(peer)
                continue
            if (
                not peer
                or peer == name
                or peer not in self.work_exits
                or row.get('state') != 'awaiting_road'
                or row.get('leg') != 0
                or row['kind'] != 'transport'
                or row.get('material_stage')
                or row.get('rotation_id')
                or row.get('bay_stop')
                or not row.get('approach_stop')
                or not row.get('grant')
                or not self.workshop_match(peer, job['spec']['pickup'])
                or row.get('map_id') != self.mid
                or not stop.get('stopped_ns')
                or stop.get('map_id') != self.mid
                or stop.get('vehicle') != peer
                or stop.get('grant') != row.get('grant')
                or stop.get('released_ns')
                or stop.get('station') != row.get('approach_stop')
            ):
                continue
            if not self.roads().stop_cells(row['approach_stop']).isdisjoint(self.work_exits[name]):
                ahead.append(peer)
            elif not self.work_exits[peer].isdisjoint(parked):
                behind.append(row)
            elif areas and peer in areas and not self.work_exits[peer].isdisjoint(self.work_exits[name]):
                # A separate line can be waiting at the same blocked exit.
                # Count it only if we can name the same *present* blocker
                # upstream of both approaches and the return also intersects.
                parallel.append(row)
        common = {}
        for row in parallel:
            occupied = [
                car
                for car in ahead
                if car in areas and not areas[car].isdisjoint(self.work_exits[row['vehicle']])
            ]
            if occupied:
                common[row['id']] = occupied
                behind.append(row)
        if not behind:
            return
        # Waiting for another vehicle may overlap a drive to the stop line.
        # Here that drive has already ended. Use only the remaining time up
        # to verified egress, never the parent's final trip to its parking bay.
        wait_s = self.conflict_delay(ahead)
        due_s = wait_s + grant['unloaded_clear_s'] - grant['approach_s']
        try:
            candidate = self.workshop_job(job, name, parent['spec']['exit'], previous=parent['id'])
            _, mask, _, _ = self.planned_route(parent['goals'][-2], candidate)
        except ValueError:
            return
        order = self.earlier_at_gate(job, mask, behind, now + due_s)
        if order:
            if order['waiting'] in common:
                order['shared_blockers'] = common[order['waiting']]
            return dict(order, ahead=ahead, wait_s=round(wait_s, 3), check_after_s=round(due_s, 3))

    def projected_bay_pair(self, parent, by_id, areas):
        """Predict a shared exit while both empty approaches are still in progress.

        Only an independent garage approach can result. Pair admission and
        material release still require their separate live checks.
        """
        from field.robokit_bays import pairable

        if (
            not areas or parent.get('leg') != 0 or parent.get('state') != 'executing'
            or self.controls['zones'] or self.barrier_cells or self.reservations or self.deferred_path
            or not pairable(parent)
        ):
            return
        groups = self.cfg['zoning']['stations']
        color = groups[parent['spec']['target']][0]
        if color not in ('B', 'Y'):
            return
        matches = []
        for other in by_id.values():
            if (
                other is parent or other.get('state') != 'executing' or other.get('leg') != 0
                or bool(parent.get('approach_stop')) == bool(other.get('approach_stop'))
                or not pairable(other) or {color, groups[other['spec']['target']][0]} != {'B', 'Y'}
            ):
                continue
            a, b = (other, parent) if parent.get('approach_stop') else (parent, other)
            if (
                a['dock_steps'][1]['stage'] != 'pickup' or b['dock_steps'][2]['stage'] != 'pickup'
                or b['dock_steps'][1].get('motion') != 'approach'
                or b.get('vehicle') not in self.work_exits
                or any(
                    not row.get('vehicle') or row['vehicle'] not in areas or row['vehicle'] in self.busy
                    or row.get('map_id') != self.mid or not row.get('grant') or row.get('stock_after')
                    or row.get('custody') or row.get('rotation_id') or row.get('approach_receipt')
                    or not any(
                        tx.get('leg') == 0 and tx.get('vehicle') == row['vehicle']
                        and tx.get('grant') == row['grant'] and (tx.get('reply_ns') or tx.get('feedback_ns'))
                        for tx in row.get('wire_sends', ())
                    )
                    for row in (a, b)
                )
            ):
                continue
            claim = self.work_exits[b['vehicle']]
            if self.blocking(b['vehicle'], claim, areas) != [a['vehicle']]:
                continue
            # Compare the first truck's remaining work AFTER its approach
            # with the other's full route. The shared part must be the exit.
            if self.compatible_exits(a, b, 1, claim, areas[a['vehicle']]):
                matches.append(dict(waiting=other['id'], joint_exit=True, leading=a['id'], following=b['id']))
        return matches[0] if len(matches) == 1 else None

    def pending_pallet(self, job, by_id, areas=None):
        """A real empty approach may overlap another truck's delivery.

        Only a single, already assigned, matching pallet transfer qualifies.
        Never let a queued promise, a chain of promises or an unverified receipt
        authorize movement. The child's first grant ends in the garage.
        """
        parents = job.get('stock_after', ())
        if (
            not workshop_enabled(self)
            or not self.cfg.get('zoning', {}).get('initial_stock')
            or len(parents) != 1
            or len(job.get('stock_moves', ())) != 1
            or job['kind'] != 'transport'
            or not job.get('dock_heights')
            or job.get('spec', {}).get('robot')
            or not job.get('auto_park')
            or job['state'] != 'queued'
            or job.get('vehicle')
            or job.get('grant')
            or self.policy['mode'] not in ('adaptive', 'balanced')
        ):
            return
        parent = by_id.get(parents[0])
        if not parent or (
            parent.get('state') not in ('executing', 'awaiting_road')
            or not parent.get('grant')
            or not parent.get('vehicle')
            or not parent.get('dock_steps')
            or parent['kind'] != 'transport'
            or parent.get('stock_after')
            or parent.get('vehicle') in self.busy
            or parent['map_id'] != self.mid
            or job['map_id'] != self.mid
            or parent['leg'] >= len(parent['dock_steps']) - 1
            or parent.get('bay_stop')
            or parent['leg']
            and parent['state'] == 'awaiting_road'
            or any(
                row.get(key)
                for row in (parent, job)
                for key in (
                    'cycle_pallet',
                    'refill_for',
                    'waiting_for',
                    'retired',
                    'dependency',
                    'next_job',
                    'exchange',
                    'interruption',
                    'interruptions',
                    'cancel',
                    'change',
                    'changes',
                    'cut',
                    'blocked_send',
                    'missing',
                    'rotation_id',
                    'material_stage',
                    'yield_order',
                )
            )
        ):
            return
        src, dst, tag = job['stock_moves'][0]
        if not tag or parent.get('stock_moves') != [[dst, src, tag]]:
            return
        # An uncongested automatic truck can take the return at its clearance
        # point without a second empty trip. Leave that choice to direct_job.
        # An explicit parking destination, interlocked exit or an earlier truck
        # already at the same production entrance takes that shortcut away.
        competing = []
        forecast = None
        if parent.get('auto_park') and not parent.get('bay_pair'):
            import time
            from field.robokit_policy import business_rank

            now = time.time()
            rank = business_rank(job, now, self.policy)[0][:2]
            competing = [
                row['id']
                for row in by_id.values()
                if row['id'] not in (parent['id'], job['id'])
                and row.get('approach_stop')
                and not row.get('leg')
                and row.get('state') in ('executing', 'awaiting_road')
                and row.get('vehicle')
                and self.workshop_match(row['vehicle'], src)
                and not row.get('material_stage')
                and business_rank(row, now, self.policy)[0][:2] <= rank
            ]
            if not competing:
                forecast = self.projected_gate_order(parent, job, by_id, now, areas)
                if not forecast:
                    forecast = self.projected_bay_pair(parent, by_id, areas)
                if not forecast:
                    return
                competing = [forecast['waiting']]
        seen = parent.get('custody') or {}
        unloading = seen.get('state') == 'dropoff_pending'
        if unloading:
            if not self.confirmed_dropoff_approach(parent, src, tag):
                return
        elif seen and (seen.get('tag') != tag or seen.get('state') not in ('aboard', 'at_station')):
            return
        first = next(
            (
                e
                for e in parent.get('wire_sends', ())
                if e['leg'] == 0
                and e['grant'] == parent['grant']
                and e['vehicle'] == parent['vehicle']
                and (e.get('reply_ns') or e.get('feedback_ns'))
            ),
            None,
        )
        if first is None:
            return
        return dict(
            job=parent['id'],
            vehicle=parent['vehicle'],
            grant=parent['grant'],
            map_id=self.mid,
            source=src,
            target=dst,
            tag=tag,
            segment=first['task_id'],
            observed_ns=first.get('reply_ns') or first['feedback_ns'],
            competing=competing,
            **({'unloading_segment': parent['segments'][-1]['task_id']} if unloading else {}),
            **({'forecast': forecast} if forecast else {}),
        )

    def material_release(self, job, by_id):
        stage = job['material_stage']
        identity = stage['job']
        parent = by_id.get(identity)
        if not parent:
            with self.dispatch.lock:
                raw = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (identity,)).fetchone()
            parent = json.loads(raw[0]) if raw else None
        src, dst, tag = stage['source'], stage['target'], stage['tag']
        if (
            not parent
            or not workshop_enabled(self)
            or not self.cfg.get('zoning', {}).get('initial_stock')
            or not tag
            or job.get('stock_after') != [identity]
            or job.get('stock_moves') != [[src, dst, tag]]
            or parent.get('stock_moves') != [[dst, src, tag]]
            or stage.get('map_id') != job['map_id']
            or job['map_id'] != self.mid
            or parent.get('map_id') != self.mid
            or parent.get('vehicle') == job['vehicle']
        ):
            return
        if parent['state'] == 'executing':
            proof = self.released_pallet(parent)
            if not proof:
                return
        elif parent['state'] == 'succeeded' and parent.get('complete_ns'):
            held = parent.get('custody') or {}
            if not (
                parent.get('grant') == held.get('grant')
                and parent.get('vehicle') == held.get('vehicle')
                and held.get('state') == 'at_station'
                and held.get('holder') == src
                and held.get('observed') == []
                and held.get('tag') == tag
                and held.get('cleared_ns')
                and held['cleared_ns'] <= parent['complete_ns']
                and held.get('map_id') == self.mid
            ):
                return
            proof = dict(
                job=identity,
                vehicle=parent['vehicle'],
                grant=parent['grant'],
                map_id=self.mid,
                source=dst,
                station=src,
                tag=tag,
                verified_ns=parent['complete_ns'],
                parked=True,
            )
        else:
            return
        if self.stock_available(job, set(by_id) - {identity}):
            return proof

    def check_material_stage(self, job, name):
        stage = job.get('material_stage')
        if not stage:
            return
        require(
            workshop_enabled(self)
            and self.cfg.get('zoning', {}).get('initial_stock')
            and job['kind'] == 'transport'
            and job.get('approach_stop')
            and job['dock_steps'][0].get('motion') == 'staging'
            and job.get('stock_after') == [stage['job']]
            and stage['vehicle'] != name
            and stage.get('assigned') == name == job['vehicle']
            and stage.get('authority') == job['grant']
            and stage.get('segment')
            and stage.get('observed_ns')
            and job['map_id'] == stage['map_id'] == self.mid
            and job['stock_moves'] == [[stage['source'], stage['target'], stage['tag']]]
            and job['spec']['pickup'] == stage['source']
            and job['spec']['target'] == stage['target']
            and job['dock_steps'][1]['motion'] == 'approach'
            and not job.get('dependency')
            and job['goals'][0] == job['legs'][0][-1][1] == job['approach_stop']
            and job['legs'][1][0][0] == job['approach_stop']
            and all(
                self.workshop_role(b) in ('stop', 'gate') or b in ('YOUT', 'GEXT') for a, b in job['legs'][0]
            ),
            '待料空驶超出车库或绑定信息不符',
        )
        step = job.get('garage_pass')
        if step:
            prior = step['receipt']
            delivery = step['delivery']
            commands = step['segments']
            require(
                step['grant'] != step['successor'] == job['grant']
                and prior['grant'] == step['grant']
                and prior['map_id'] == step['map_id'] == delivery['map_id'] == self.mid
                and prior['vehicle'] == step['vehicle'] == name
                and prior['station'] == step['station'] == job['start'] == job['legs'][0][0][0]
                and step['destination'] == job['approach_stop']
                and not prior.get('released_ns') and commands
                and prior['ids'] == [c['task_id'] for c in commands]
                and commands[0]['source_id'] == step['start'] and commands[-1]['id'] == step['station']
                and all(not c.get('operation') and not c.get('recognize') for c in commands)
                and delivery.get('parked') and delivery['job'] == stage['job']
                and delivery['vehicle'] == stage['vehicle'] and delivery['grant'] == stage['grant']
                and delivery['tag'] == stage['tag'] and delivery['station'] == stage['source']
                and 0 < prior['stopped_ns'] <= step['checked_ns']
                and 0 < delivery['verified_ns'] <= step['checked_ns'],
                '上次车库停稳、前车交货或两次许可衔接不符',
            )
            self.check_intent(dict(job, grant=step['grant']), 0, commands)
        if job['leg'] == 0:
            require(not stage.get('release') and not job.get('cargo_tag'), '取货条件未核清前只允许首段空驶')
            return
        release = stage.get('release') or {}
        receipt = job.get('approach_receipt') or {}
        require(
            release.get('job') == stage['job']
            and release.get('tag') == stage['tag']
            and release.get('vehicle') != name
            and release.get('map_id') == self.mid
            and release.get('station') == stage['source']
            and release.get('source') == stage['target']
            and release.get('grant')
            and release.get('verified_ns')
            and release['verified_ns'] <= stage.get('rechecked_ns', 0) <= receipt.get('released_ns', 0)
            and receipt.get('grant') == job['grant']
            and receipt.get('vehicle') == name
            and receipt.get('station') == job['approach_stop']
            and len(stage.get('bins', ())) == 2
            and all(type(x) is int and x > 0 for x in stage['bins'])
            and stage['bins'][0] < stage['bins'][1],
            '前单卸货、驶离和新车取卸口复核未通过，禁止进入生产通道',
        )

    def available_orders(self, pending, jobs):
        waiting = [j for j in pending if not j.get('waiting_for')]
        active = {j['id'] for j in jobs}
        needed = {k for j in waiting for k in j.get('stock_after', ())}
        released = {}
        if needed and self.cfg.get('zoning') and workshop_enabled(self):
            for prior in jobs:
                if prior['id'] in needed and prior['state'] == 'executing':
                    proof = self.released_pallet(prior)
                    if proof:
                        released[prior['id']] = proof
        ready = []
        for j in waiting:
            parents = [released[k] for k in j.get('stock_after', ()) if k in released]
            if self.stock_available(j, active - released.keys() if parents else active):
                if parents:
                    j['cleared_before_park'] = parents
                ready.append(j)
        return ready

    def bind_stock(self, job, open_transports):
        """Reserve a sequence of real pallet moves without counting them as receipts."""
        if not self.cfg.get('zoning', {}).get('initial_stock'):
            return
        stock = self.workshop_stock()
        spec = job['spec']
        used = {}
        unbound = set()
        repeats = spec.get('work', {}).get('repeats', 1)
        involved = {spec['pickup'], spec['target']}
        for row in spec.get('additional', []):
            involved.update((row['pickup'], row['target']))
        if spec.get('handover'):
            involved.add(spec['handover']['station'])
        for previous in open_transports:
            if previous.get('cycle_pallet'):
                source, target, tag = previous['stock_moves'][0]
                if involved.isdisjoint((source, target)):
                    continue
                round_no = previous.get('rounds_done', 0)
                require(
                    previous['state'] == 'queued' and round_no and not previous.get('finish_cycle'),
                    '循环工位须在当前轮退出后才能回补',
                )
                require(
                    repeats == 1
                    and not spec.get('handover')
                    and not spec.get('additional')
                    and (spec['pickup'], spec['target']) == (target, source)
                    and stock.get(target) == tag
                    and source not in stock
                    and not any(x.get('refill_for') == previous['id'] for x in open_transports),
                    f'循环作业 {previous["id"]} 等待原托盘 {target}→{source} 单独回补',
                )
                job.update(refill_for=previous['id'], refill_round=round_no)
                continue
            if 'stock_moves' not in previous:
                unbound.update(previous['goals'])
                continue
            released = self.released_pallet(previous)
            for src, dst, tag in previous['stock_moves']:
                if not released:
                    stock.pop(src, None)
                    stock[dst] = tag
                used[src] = used[dst] = previous['id']
        changes = []
        parents = set()
        exchange = spec.get('handover')
        moves = [(spec['pickup'], spec['target'])]
        if exchange:
            moves = [(spec['pickup'], exchange['station']), (exchange['station'], spec['target'])]
        for extra in spec.get('additional', []):
            moves.append((extra['pickup'], extra['target']))
        if repeats > 1:
            require(len(moves) == 1 and not exchange, '车间循环只接受单对工位，轮间必须实际回补')
        for src, dst in moves:
            require(src not in unbound and dst not in unbound, '旧单尚未核清工位，不可提前占用')
            require(stock.get(src), f'{src} 没有可用货物，可能已被前单预定')
            require(dst not in stock, f'{dst} 现有货物或已被前单预定')
            if exchange:
                require(stock[src] == exchange['rfid'], '交接标签与可用托盘不符')
            parents.update(used[n] for n in (src, dst) if n in used)
            tag = stock.pop(src)
            stock[dst] = tag
            changes.append([src, dst, tag])
        if repeats > 1:
            job['cycle_pallet'] = changes[0][2]
            changes = [list(changes[0]) for _ in range(repeats)]
        job.update(stock_moves=changes, stock_after=sorted(parents))

    def stock_available(self, j, active):
        if not j.get('stock_moves'):
            return True
        parents = sorted(set(j['stock_after']) & active)
        if parents:
            self.waiting[j['id']] = '等待前单实物清场 ' + ','.join(parents)
            return False
        inventory = self.workshop_stock()
        index = j.get('rounds_done', 0) * (1 + len(j['spec'].get('additional', [])))
        if j.get('exchange', {}).get('released_ns'):
            index = 1
        if j.get('cycle_pallet') and index:
            src, dst, tag = j['stock_moves'][index]
            if (
                inventory.get(src) != tag
                or dst in inventory
                or any(
                    other.get('refill_for') == j['id'] and other['id'] in active for other in self.open_jobs()
                )
            ):
                self.waiting[j['id']] = f'第 {index+1} 轮等待托盘 {tag} 从 {dst} 回补 {src} 并驶离'
                return False
        moves = j['stock_moves'][index : index + 1] if j.get('cycle_pallet') else j['stock_moves'][index:]
        for src, dst, tag in moves:
            if inventory.get(src) != tag or dst in inventory:
                self.waiting[j['id']] = f'核实 {src}→{dst} 的实物和前单结果，不改配托盘'
                return False
            inventory[dst] = inventory.pop(src)
        return True

    def workshop_role(self, node):
        return self.cfg['zoning']['stations'][node][1]

    def workshop_match(self, name, node):
        policy = self.cfg.get('zoning')
        if not policy:
            return True
        if not isinstance(name, str) or name not in policy['homes']:
            return False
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
            require(isinstance(row, dict) and set(row) == {'pickup', 'target'}, '附加工位格式无效')
            points.extend((row['pickup'], row['target']))
        points = [x for x in points if x is not None]
        require(points and all(isinstance(s, str) and s in stations for s in points), '请核实当前车间站点')
        require(len({stations[s][0] for s in points}) == 1, '取卸、途经和停车必须属于同一颜色')
        if hand:
            require(len(robots) == 2 and len(set(r for r in robots if isinstance(r, str))) == 2, '须指定两台交接车')
            require(hand.get('exit') != spec.get('exit'), '首车和接续车须选择不同的停靠位')
            require(
                all(self.workshop_match(r, spec['target']) for r in robots)
                and self.workshop_match(robots[0], hand.get('exit'))
                and self.workshop_match(robots[1], spec.get('exit')),
                '首车或接续车的颜色、固定停车位不符',
            )
        else:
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
        extra = spec.get('additional', [])
        require(isinstance(extra, list) and all(isinstance(row, dict) for row in extra), '附加工位须按取卸成对给出')
        if extra:
            target = extra[-1].get('target')
            require(isinstance(target, str) and target in stations, '最后的卸货站无效')
        hand = spec.get('handover', {})
        reserved = set(self.parking_requests(jobs))
        if hand:
            require(isinstance(hand.get('exit'), str), '请指定首车清场站')
            reserved.add(hand['exit'])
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
            last = hand.get('robot') if hand else spec['robot']
            require(isinstance(last, str) and last in homes, '请指定已登记的接续车')
            return homes[last]
        # Placeholder for route validation only. Bind to the winning car before granting any leg.
        return next(h for h in homes.values() if stations[h][0] == stations[target][0])

    @staticmethod
    def parking_requests(jobs):
        owners = {}
        for item in jobs:
            spec = item['spec']
            owners.setdefault(spec.get('exit') or spec.get('target'), set()).add(item['id'])
            if spec.get('handover') and not item.get('exchange', {}).get('released_ns'):
                owners.setdefault(spec['handover']['exit'], set()).add(item['id'])
        return owners

    def workshop_job(self, job, name, start=None, *, previous=None, owners=None):
        if not self.cfg.get('zoning') or not job.get('auto_park') or job.get('exchange'):
            return job
        spec = job['spec']
        original = spec['exit']
        chosen = self.cfg['zoning']['homes'][name] if self.workshop_role(original) == 'home' else original
        data = {}
        if (
            start
            and job.get('stock_after')
            and job['kind'] == 'transport'
            and not job.get('exchange')
            and not job.get('cycle_pallet')
            and self.workshop_match(name, start)
            and self.workshop_role(start) == 'wait'
            and start != chosen
        ):
            # This car can clear and later re-use its own vacated wait bay.
            # Do not displace a different customer or a manual destination.
            owners = getattr(self, 'requested_stops', {}) if owners is None else owners
            if not (owners.get(start, set()) - {job['id'], previous}):
                try:
                    before = self.path(spec['target'], chosen)[2]
                    after = self.path(spec['target'], start)[2]
                    if after + 1e-4 < before:
                        data['parking_reuse'] = dict(
                            original=chosen,
                            chosen=start,
                            saved_m=round(before - after, 3),
                            released_by=previous,
                        )
                        chosen = start
                except ValueError:
                    pass
        if chosen == original:
            return job
        return dict(job, spec=dict(spec, exit=chosen), goals=job['goals'][:-1] + [chosen], **data)

    def check_workshop_grant(self, j, name):
        self.check_material_stage(j, name)
        policy = self.cfg.get('zoning')
        if not policy:
            return
        if j.get('approach_stop'):
            node = j['approach_stop']
            from field.robokit_roads import WORK_APPROACH

            if node not in WORK_APPROACH:
                require(
                    workshop_enabled(self)
                    and node in self.cfg.get('holding_stations', ())
                    and self.workshop_role(node) == 'stop'
                    and (j.get('rotation_id') or self.roads().stall_exit(j['legs'][0])),
                    '未核准的车库等候位置',
                )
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
                    prior = j.get('from_clearance', {})
                    leaving = (
                        a == 'BBR'
                        and prior.get('bay') in policy['red']
                        and prior.get('vehicle') == name
                        and prior.get('station') == j.get('start')
                        and prior.get('map_id') == j.get('map_id')
                        and prior.get('verified_ns')
                        and prior.get('grant')
                    )
                    require(set(policy['red']).intersection(work) or leaving, '无对应蓝色支路作业，不得借道')
