"""Workcell side effects, including station-to-station forwarding with an observed RFID."""
import time
from field.robokit_deployment import workshop_enabled
from field.robokit_evidence import require, load_matches
from field.robokit_docks import ProfiledDocks, dock_step
from field.site_operations import finite


def phases(j):
    if j.get('phases'):
        return j['phases']
    # Upgrade older active transport jobs without recomputing their route.
    return ['pickup'] + ['travel'] * (len(j['goals']) - 3) + ['dropoff', 'exit']


def needs_load(j):
    return j['kind'] == 'transport' and phases(j)[j['leg']] in ('travel', 'dropoff')


def require_dropoff(j):
    """The last dropoff can be a transfer or an intermediate workcell, not the final destination."""
    sequence = phases(j)[: j['leg']]
    last = next((i for i in reversed(range(len(sequence))) if sequence[i] == 'dropoff'), None)
    custody = j.get('custody', {})
    require(
        last is not None
        and custody.get('holder') == j['goals'][last]
        and custody.get('state') == 'at_station'
        and custody.get('grant') == j['grant'],
        '须先核实本次卸货归属和授权',
    )


def selected_vehicle(j):
    if j.get('exchange', {}).get('released_ns'):
        return j['exchange']['receiver']
    receipt = j.get('onboard')
    if receipt and not receipt.get('grant'):
        return receipt['order']['vehicle']
    return j['spec'].get('robot')


def tag_matches(tags, expected):
    return isinstance(tags, list) and all(type(tag) is int for tag in tags) and tags == expected


def cargo_leg(j, segments):
    work = j['spec'].get('work', {})
    stage = phases(j)[j['leg']]
    lift, down = work.get('lift', 0.22), work.get('down', 0.085)
    travel = work.get('travel', lift)
    dock = dock_step(j)
    if dock:
        lift, down, travel = dock.get('lift', lift), dock.get('down', down), dock['travel']
        if 'method' in dock:
            for segment in segments:
                segment.update(method=dock['method'], max_speed=dock['max_speed'])
    if stage == 'pickup':
        segments[-1].update(operation='ForkLoad', start_height=down, end_height=lift)
        if dock.get('recognize'):
            segments[-1]['recognize'] = True
        if j['spec'].get('recfile'):
            segments[-1].update(recognize=True, recfile=j['spec']['recfile'])
        j['custody'] = dict(
            state='pickup_pending',
            station=j['goals'][j['leg']],
            vehicle=j['vehicle'],
            # The pickup address is a reservation, not evidence of a pallet.
            holder=None,
            round=j.get('rounds_done', 0) + 1,
            tag=j.get('exchange', {}).get('tag'),
            grant=j['grant'],
        )
    elif stage in ('travel', 'dropoff'):
        for segment in segments:
            segment.update(fork_mid_height=travel)
        if stage == 'dropoff':
            segments[-1].update(operation='ForkUnload', start_height=travel, end_height=down)
            j['custody'] = dict(
                j.get('custody', {}),
                state='dropoff_pending',
                vehicle=j['vehicle'],
                grant=j['grant'],
                station=j['goals'][j['leg']],
            )


class CargoOperations(ProfiledDocks):
    def prepare_cargo(self, spec, kinds, goals, others):
        work = spec.get('work', {})
        plan = ['pickup'] + ['travel'] * len(work.get('via', [])) + ['dropoff', 'exit']
        exchange = spec.get('handover')
        reserved = {
            station
            for job in others
            if job.get('exchange')
            for station in (job['exchange']['station'], job['spec']['target'])
        }
        if exchange is not None:
            require(
                isinstance(exchange, dict)
                and set(exchange) == {'station', 'exit', 'robot', 'rfid'}
                and not work
                and 'additional' not in spec,
                '交接点、清场点、接续车与 RFID 须一并指定',
            )
            first, second = spec.get('robot'), exchange['robot']
            at = exchange['station']
            tag = exchange['rfid']
            require(
                first
                and second
                and first != second
                and second in self.units
                and self.roster[second]['enabled']
                and type(tag) is int
                and 1 <= tag < 2**31,
                '交接车辆或 RFID 不合法',
            )
            require(
                at not in (spec['pickup'], spec['target'])
                and kinds.get(at) == 'ActionPoint'
                and kinds.get(exchange['exit']) == 'LocationMark',
                '请指定独立的交接 AP 与首车驶离 LM',
            )
            for n in (first, second):
                require(
                    self.supports('handover', n)
                    and {'bin', 'io'} <= self.profiles[n].interfaces
                    and not self.qualified(n, spec),
                    '交接双方须支持搬运、库位和 RFID 核验',
                )
            for job in others:
                other = job.get('exchange', {})
                require(
                    other.get('tag') != tag and {at, spec['target']}.isdisjoint(job['goals']), '货物或交接工位已有未结任务'
                )
            require(reserved.isdisjoint([*goals, at]), '该工位处于货物交接中')
            first_goals = [spec['pickup'], at, exchange['exit']]
            for a, b in zip(first_goals, first_goals[1:]):
                self.path(a, b)
            for a, b in ((at, spec['target']), (spec['target'], spec['exit'])):
                self.path(a, b)
            return dict(
                goals=first_goals,
                phases=plan,
                exchange=dict(station=at, tag=tag, source=first, receiver=second, phase='source'),
            )
        if 'additional' in spec:
            pairs = spec['additional']
            require(not work and isinstance(pairs, list) and 1 <= len(pairs) <= 15, '附加工位应为 1–15 对独立取卸点')
            for pair in pairs:
                require(
                    isinstance(pair, dict)
                    and set(pair) == {'pickup', 'target'}
                    and pair['pickup'] != pair['target']
                    and all(kinds.get(s) == 'ActionPoint' for s in pair.values()),
                    '附加取卸工位须为不同 AP',
                )
                goals[-1:-1] = [pair['pickup'], pair['target']]
                plan[-1:-1] = ['pickup', 'dropoff']
            for a, b in zip(goals, goals[1:]):
                self.path(a, b)
        require(reserved.isdisjoint(goals), '该工位处于货物交接中')
        return dict(goals=goals, phases=plan)

    def workcell_entry(self, j, legs):
        if j['kind'] != 'transport':
            return
        points = {point['instanceName']: point for point in self.doc['advancedPointList']}
        for i, stage in enumerate(phases(j)):
            if stage not in ('pickup', 'dropoff'):
                continue
            node = j['goals'][i]
            p = points[node]
            if p.get('workcell'):
                require(j.get('dock_steps') and j['dock_steps'][i]['dock'] == node, '工位缺少进退授权')
                continue
            entry = legs[i][-1][0]
            exit_to = legs[i + 1][0][1]
            before = [a.get('stringValue') for a in p.get('property', []) if a.get('key') == 'prepoint']
            require(
                entry == exit_to and entry in self.roads().transit and (not before or before == [entry]),
                '工位前置站或倒入正出路径不一致',
            )
            task_kind = p.get('workcell', {}).get('kind')
            require(task_kind in (None, 'transfer', stage), '工位工艺方向不允许该操作')

    def failed_empty_approach(self, j, states):
        """Narrow recovery for a real failure on a first, operation-free pickup approach."""
        if j['kind'] != 'transport' or not workshop_enabled(self) or not self.cfg.get('zoning', {}).get('initial_stock'):
            return False
        ready = j.get('dock_order', {})
        steps = j.get('dock_steps', ())
        moves = j.get('stock_moves', ())
        if (
            j['leg'] != 0 or not steps or not states or 5 not in states
            or len(moves) != 1 or not moves[0][2]
            or j['spec'].get('robot') or j.get('original_spec',{}).get('robot')
            or j.get('custody') or j.get('cargo_tag') or j.get('completed_legs')
            or j.get('approach_receipt') or j.get('waiting_for')
            or j.get('change') or j.get('cut') or j.get('cancel') or j.get('interruption')
            or j.get('exchange') or j.get('cycle_pallet') or j.get('bay_pair') or j.get('rotation_id')
            or j.get('from_clearance') or j.get('next_job') or j.get('dependency')
            or j.get('blocked_send') or j.get('missing') or j.get('material_stage')
            or steps[0]['stage'] != 'approach' or steps[0].get('motion') not in ('approach','staging')
            or any(m.get('operation') or m.get('recognize') for m in j['segments'])
            or len(j['segments']) != len(states)
            or ready.get('phases') != ['pickup','dropoff','exit']
            or ready.get('goals') != [j['spec']['pickup'], j['spec']['target'], j['spec']['exit']]
            or moves[0][:2] != ready['goals'][:2]
        ):
            return False
        pos=states.index(5)
        return states==[4]*pos+[5]+[6]*(len(states)-pos-1)

    def retire_approach(self, j, u, p, states, parked):
        """Do not infer pallet ownership from an empty route or a single fork reading."""
        pending = j['segments'][states.index(5)]
        src, dest, tag = j['stock_moves'][0]
        require(
            parked == pending['source_id'] and self.workshop_role(parked) in ('home','wait','stop','gate')
            and self.workshop_match(u.name,parked)
            and j['map_id'] == self.mid and j['vehicle'] == u.name,
            '未确认取货前停在已授权的同色安全位置',
        )
        self.check_intent(j,0,j['segments'])
        self.verify_map(u,p)
        self.verify_roads(u)
        inventory = self.workshop_stock()
        require(inventory.get(src)==tag and dest not in inventory, '原托盘或目标站库存已变，保留取货前授权')
        full = self.bin_state(u,src,True)
        vacant = self.bin_state(u,dest,False)
        recent = u.observe()
        require(
            recent['current_station']==parked and self.at(recent,parked) and self.at(u.wire.call(1004),parked)
            and load_matches(recent.get('fork')) and load_matches(u.wire.call(1028))
            and tag_matches(u.wire.call(1015).get('rfids'),[])
            and self.read_segments(u,j,recent)==states,
            '原车队列、标签、定位或货态发生变化，不可转移',
        )
        u.guard(loaded=False)
        proof = dict(source=src,target=dest,tag=tag,source_bin=full,target_bin=vacant,
                     failed=pending['task_id'],map_id=self.mid,verified_ns=time.perf_counter_ns())
        # Keep the initial wire/accounting evidence. Re-expand the business
        # goals only after retiring every old segment, with the new vehicle.
        j.update(j.pop('dock_order'))
        for key in ('dock_steps','approach_stop','approach_receipt','rearmost','reserve_soc',
                    'conflict'):
            j.pop(key,None)
        return proof

    def bin_state(self, u, station, filled):
        seq = time.perf_counter_ns() // 1000
        binding = u.wire.call(1310, {'stations': [station]}).get('stations')
        selected = binding.get(station) if isinstance(binding, dict) else None
        info = selected.get('bin_locations') if isinstance(selected, dict) else None
        require(
            isinstance(info, list)
            and len(info) == 1
            and isinstance(info[0], dict)
            and info[0].get('point_name') == station
            and isinstance(info[0].get('instance_name'), str)
            and info[0]['instance_name'].strip(),
            '交接站未唯一绑定库位',
        )
        key = info[0]['instance_name']
        u.wire.call(6901, {'seq': seq})
        observed = u.wire.call(1803)
        header, rows = observed.get('header'), observed.get('bins')
        require(
            isinstance(header, dict)
            and type(header.get('seq')) is int
            and header['seq'] == seq
            and isinstance(rows, list)
            and all(isinstance(r, dict) for r in rows),
            '交接库位检测序号或列表无效',
        )
        matches = [row for row in rows if row.get('binId') == key]
        require(
            len(matches) == 1
            and matches[0].get('filled') is filled
            and type(matches[0].get('status')) is int
            and matches[0]['status'] == 0,
            '交接点检测超时、断连或占用不符',
        )
        return seq

    def cargo_before(self, j, u):
        resource = j['spec'].get('recfile')
        if resource and (j['leg'] == 0 or phases(j)[j['leg']] == 'pickup'):
            data = u.wire.call(1798, {'type': 'users', 'path': 'shelf'})
            entries = data.get('entries')
            require(
                data.get('type') == 'users'
                and data.get('path') == 'shelf'
                and isinstance(entries, list)
                and sum(
                    isinstance(e, dict) and e.get('name') == resource[6:] and e.get('is_directory') is False
                    for e in entries
                )
                == 1,
                '车端货架识别文件不存在或未唯一确认',
            )
        if j.get('dock_steps') and needs_load(j):
            mass = u.wire.call(1028).get('fork_pressure_actual')
            require(finite(mass) and 0 < mass <= dock_step(j)['payload'], '实测载荷不符合工位限制')
        if j['kind']=='transport' and not j.get('exchange') and self.cfg.get('zoning', {}).get('initial_stock'):
            stage = phases(j)[j['leg']]
            expected = j.get('cargo_tag')
            observed = u.wire.call(1015).get('rfids')
            require(tag_matches(observed, [expected] if needs_load(j) else []), '货物标签与原单不符')
            if stage in ('pickup', 'dropoff'):
                node = j['goals'][j['leg']]
                self.bin_state(u, node, stage=='pickup')
                if stage=='pickup':
                    target = phases(j).index('dropoff', j['leg']+1)
                    self.bin_state(u, j['goals'][target], False)
        if not j.get('exchange'):
            return
        stage = phases(j)[j['leg']]
        transfer = j['exchange']
        require(not transfer.get('released_ns') or u.name == transfer['receiver'], '交接车号不符')
        expected = [transfer['tag']] if needs_load(j) else []
        require(tag_matches(u.wire.call(1015).get('rfids'), expected), '发车前货物标签不一致')
        if stage in ('pickup', 'dropoff'):
            self.bin_state(u, j['goals'][j['leg']], stage == 'pickup')
        if stage == 'pickup':
            target = phases(j).index('dropoff', j['leg'] + 1)
            self.bin_state(u, j['goals'][target], False)

    def cargo_after(self, j, u, p):
        k = j['leg']
        stage = phases(j)[k]
        station = j['goals'][k]
        work = j['spec'].get('work', {})
        loaded = stage in ('pickup', 'travel')
        lift = work.get('lift', 0.22)
        expected = (
            lift if stage == 'pickup' else work.get('travel', lift) if loaded else work.get('down', 0.085)
        )
        dock = dock_step(j)
        profile = self.dock_limit(j)
        if dock:
            expected = dock['expected']
        tolerance = min(0.005, profile.fork_tolerance_m) if profile else 0.005
        actual = u.wire.call(1028)
        for sample in (actual, p.get('fork')):
            require(
                load_matches(sample, loaded)
                and sample['fork_pressure_actual']
                <= min(u.caps.capacity, dock.get('payload', u.caps.capacity))
                and sample.get('fork_auto_flag') is True
                and u.caps.height(sample.get('fork_height'))
                and (expected is None or abs(sample['fork_height'] - expected) < tolerance),
                '等待货叉高度和载荷核对，检查工位限制' if dock else '等待货叉高度和载荷核对',
            )
        evidence = dict(
            grant=j['grant'],
            leg=k,
            job=j['id'],
            vehicle=u.name,
            stage=stage,
            station=station,
            round=j.get('rounds_done', 0) + 1,
            segment=j['segments'][-1]['task_id'],
            mass=actual['fork_pressure_actual'],
            height=actual['fork_height'],
            at_ns=time.perf_counter_ns(),
        )
        if profile:
            evidence.update(
                dock=dock['dock'],
                motion=dock['motion'],
                pallet=profile.pallet,
                expected=expected,
                limit=dock['payload'],
                recognition_requested=dock.get('recognize', False),
                map_id=j['map_id'],
                map_version=profile.map_version,
                clearance_checked=dock['motion'] == 'egress',
            )
        transfer = j.get('exchange')
        if stage == 'pickup' and j['spec'].get('recfile'):
            evidence.update(recognition_requested=True, recfile=j['spec']['recfile'])
        if not transfer and self.cfg.get('zoning', {}).get('initial_stock'):
            tags = u.wire.call(1015).get('rfids')
            if stage=='pickup':
                expected_tag = self.workshop_stock().get(station)
                require(expected_tag and tag_matches(tags, [expected_tag]), '取货标签不符，保留原授权')
                if j.get('stock_moves'):
                    index=j.get('rounds_done',0)*(1+len(j['spec'].get('additional',[])))+phases(j)[:k].count('pickup')
                    require(index<len(j['stock_moves']) and j['stock_moves'][index][0]==station
                            and j['stock_moves'][index][2]==expected_tag, '预约托盘已变化，禁止交给其他业务')
                j['cargo_tag'] = expected_tag
            require(tag_matches(tags, [j.get('cargo_tag')] if loaded else []), '车端货物归属或卸货空载不符')
            evidence.update(tag=j.get('cargo_tag'), observed=tags)
            if stage in ('pickup','dropoff'):
                evidence['detection'] = self.bin_state(u, station, stage=='dropoff')
        if transfer:
            tags = u.wire.call(1015).get('rfids')
            evidence.update(tag=transfer['tag'], observed=tags)
            if not tag_matches(tags, [transfer['tag']] if loaded else []):
                j['custody'] = dict(evidence, state='mismatch', holder=None)
                raise ValueError('交接货物标签不一致，禁止放行')
            if stage in ('pickup', 'dropoff'):
                evidence['detection'] = self.bin_state(u, station, not loaded)
        if stage == 'exit':
            require_dropoff(j)
        # at_ns captures the verified fork sample. RFID and the bin response may follow it.
        evidence['verified_ns'] = time.perf_counter_ns()
        if loaded:
            j['custody'] = dict(evidence, state='aboard', holder=u.name)
        elif stage == 'dropoff':
            j['custody'] = dict(evidence, state='at_station', holder=station)
        elif stage == 'exit':
            j['custody'] = dict(j.get('custody', {}), cleared=station, cleared_ns=evidence['verified_ns'])
        j['_cargo_record'] = evidence

    def advance_exchange(self, j, u):
        hand = j.get('exchange')
        if not hand:
            return False
        require(
            j['custody'].get('cleared') == j['goals'][-1]
            and j['custody'].get('holder')
            == (j['spec']['target'] if hand.get('released_ns') else hand['station']),
            '工位未确认移交',
        )
        if hand.get('released_ns'):
            hand.update(phase='delivered', completed_ns=time.perf_counter_ns())
            return False
        require(hand['source'] == u.name and j['custody']['holder'] == hand['station'], '货物归属不符')
        self.bin_state(u, hand['station'], True)
        hand.update(
            phase='at_station',
            source_grant=j['grant'],
            released_ns=time.perf_counter_ns(),
            source_legs=j.get('completed_legs', []) + [j['segments']],
            first_exit=j['goals'][-1],
        )
        j['goals'] = [hand['station'], j['spec']['target'], j['spec']['exit']]
        j['phases'] = ['pickup', 'dropoff', 'exit']
        j.pop('dock_steps', None)
        j.pop('dock_order', None)
        for key in ('vehicle', 'grant', 'segments', 'progress', 'legs', 'leg', 'start', 'completed_legs'):
            j.pop(key, None)
        self.save(j, 'queued', '已复核交接工位、空载及首车清场，等待接续车')
        return True
