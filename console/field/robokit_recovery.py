"""Explicit, evidence-gated recovery according to the task ID rules in §3.2."""
import json
import time

from field.robokit_deployment import soc_limits
from field.robokit_evidence import require, statuses, load_matches, stationary, matching_position
from field.robokit_forks import verify_stopped, verify_reach
from field.robokit_tcp import Rejected
from field.robokit_upgrade import PreviousCargo
from field.site_operations import finite


def missing_suffix(segments, observed):
    ids = [s['task_id'] for s in segments]
    require(set(ids) == set(observed) and len(ids) == len(observed), '1110 未完整返回指定段，保留原占用')
    codes = [observed[x] for x in ids]
    if 404 not in codes:
        return None
    first = codes.index(404)
    require(
        codes[:first] == [4] * first and codes[first:] == [404] * (len(ids) - first), '404 并非连续的未找到后段，保持冻结'
    )
    return first


class Recovery(PreviousCargo):
    def resume_evidence(self, j, u, p, states):
        """Resuming a paused queue is a motion command. Revalidate the original grant and physical load."""
        from field.robokit_cargo import needs_load, phases, require_dropoff

        if j['kind'] == 'transport' and phases(j)[j['leg']] == 'exit':
            require_dropoff(j)
        if needs_load(j):
            custody = j.get('custody') or {}
            require(
                custody.get('state') in ('aboard', 'dropoff_pending')
                and j.get('grant')
                and custody.get('grant') == j['grant']
                and custody.get('holder') == custody.get('vehicle') == u.name,
                '保留原授权，带货归属不符',
            )
        return self.stopped_readings(j, u, p, states)['fork_height']

    def stopped_readings(self, j, u, p, states, *, completed=False):
        from field.robokit_cargo import needs_load, phases
        from field.robokit_docks import dock_step

        require(
            self.can_run()
            and j['map_id'] == self.mid
            and j['vehicle'] == u.name
            and self.roster[u.name]['enabled']
            and not self.qualified(u.name, j['spec'])
            and self.dock_capable(u.name, j),
            '继续前须核实车辆、能力与地图版本',
        )
        require(
            (bool(states) and all(v == 4 for v in states) if completed else 3 in states)
            and stationary(p)
            and stationary(u.wire.call(1005)),
            '未确认原段停稳',
        )
        self.verify_active(u)
        self.verify_roads(u)
        self.verify_obstacles(j)
        position = u.wire.call(1004)
        require(
            finite(position.get('confidence'))
            and 0.8 <= position['confidence'] <= 1.0
            and all(finite(position.get(k)) and abs(position[k] - p[k]) < 0.05 for k in ('x', 'y', 'angle'))
            and position.get('current_station') == p.get('current_station'),
            '继续前主动定位与推送不一致',
        )
        loaded = phases(j)[j['leg']] == 'travel' if completed else needs_load(j)
        actual = u.wire.call(1028)
        for sample in (p.get('fork'), actual):
            require(
                load_matches(sample, loaded)
                and sample['fork_pressure_actual']
                <= min(u.caps.capacity, dock_step(j).get('payload', u.caps.capacity))
                and sample.get('fork_auto_flag') is True
                and u.caps.height(sample.get('fork_height')),
                '继续前载荷、货叉高度或自动许可未核实',
            )
        require(abs(actual['fork_height'] - p['fork']['fork_height']) < 0.005, '继续前货叉仍在运动')
        self.cargo_before(j, u)
        jobs = self.open_jobs()
        if completed:
            # The caller just matched this stopped segment against 1110. Keep its full grant
            # for geometry and reject any other unresolved vehicle. No ledger change here.
            require(j.get('legacy_stopped') and j['state'] == 'unknown', '尚未核实旧单停稳')
            jobs = [
                dict(row, state='checking')
                if row['id'] == j['id']
                and row.get('grant') == j['grant']
                and row['revision'] == j['revision']
                else row
                for row in jobs
            ]
        self.occupancy(jobs)
        return actual

    def recovery_context(self, j, body, *, unsent=False):
        require(
            body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == self.mid == j['map_id']
            and body.get('grant') == j.get('grant')
            and j.get('grant')
            and j.get('vehicle')
            and j['vehicle'] == body.get('robot'),
            '请按原车、图版与授权确认',
        )
        require(
            self.can_run()
            and not self.busy
            and self.supports('redispatch', j['vehicle'])
            and self.roster[j['vehicle']]['enabled'],
            '未授权恢复、仍在发送或系统冻结',
        )
        require(
            (unsent and j['kind'] in ('transport', 'charge'))
            or (
                j['kind'] == 'move'
                and not any(j.get(k) for k in ('cut', 'gate', 'clearance', 'change', 'power'))
                and j['leg'] == 0
                and len(j['legs']) == 1
                and all(not s.get('operation') for s in j['segments'])
            ),
            '仅支持普通空载移动，带作业、交接或截停的任务须单独核实',
        )
        if not unsent:
            self.check_intent(j, j['leg'], j['segments'])
        u = self.units[j['vehicle']]
        require(not self.qualified(u.name, j['spec']), '车型或能力已变化')
        return u

    def check_intent(self, j, leg, segments):
        with self.dispatch.lock:
            row = self.db.execute(
                'SELECT segments FROM rk_intents WHERE grant_id=? AND leg=? AND job=? AND vehicle=? AND map_id=?',
                (j['grant'], leg, j['id'], j['vehicle'], self.mid),
            ).fetchone()
        require(segments and row and json.loads(row[0]) == segments, '原发送意图、授权或段号不一致')

    def check_undock_history(self, j):
        require(
            j['leg'] == 1
            and len(j['legs']) == 2
            and j['goals'] == [j['spec']['target'], j['spec']['exit']]
            and not j.get('power')
            and not any(s.get('operation') for s in j['segments'])
            and all(type(j.get(k)) is int for k in ('contact_ns', 'power_stop_ns', 'power_off_ns'))
            and 0 < j['contact_ns'] <= j['power_stop_ns'] <= j['power_off_ns']
            and finite(j.get('initial_soc'))
            and 0 < j['initial_soc'] < 1,
            '缺少原桩位、进桩或停供凭证',
        )
        if j.get('interrupted'):
            require(
                j['interrupted'] is True and finite(j.get('interrupted_soc')) and 0 < j['interrupted_soc'] <= 1,
                '未核实中止补能记录',
            )
        else:
            require(
                type(j.get('power_rise_ns')) is int
                and j['contact_ns'] <= j['power_rise_ns'] <= j['power_stop_ns']
                and finite(j.get('rise_soc'))
                and finite(j.get('charged_soc'))
                and j['initial_soc'] < j['rise_soc'] <= j['charged_soc'] <= 1
                and j['charged_soc'] >= soc_limits(self).target,
                '缺少原充电增量或达标凭证',
            )

    def check_unsent(self, j):
        """Prove the outstanding intent wasn't sent, independently of any 1110 NotFound."""
        blocked = j.get('blocked_send')
        unit = self.units[j['vehicle']]
        require(
            j['state'] == 'unknown'
            and j.get('grant')
            and j['map_id'] == self.mid
            and isinstance(blocked, dict)
            and isinstance(j.get('segments'), list) and j['segments']
            and j['segments'][0].get('task_id')
            and j['kind'] in ('transport', 'charge')
            and j['spec'].get('type') == j['kind']
            and self.supports(j['kind'], unit.name)
            and self.supports('redispatch', unit.name)
            and self.roster[unit.name]['enabled']
            and not any(j.get(k) for k in ('missing', 'cancel', 'rejected_api', 'replayed', 'progress'))
            and j['grant'] == blocked.get('grant')
            and j['leg'] == blocked.get('leg')
            and blocked.get('task_id') == j['segments'][0]['task_id']
            and not any(
                r['task_id'] == blocked['task_id']
                or (r.get('grant') == j['grant'] and r.get('leg') == j['leg'])
                for r in j.get('wire_sends', [])
            ),
            '仅可核对原授权下明确未发出的搬运段或离桩段',
        )
        self.check_intent(j, j['leg'], j['segments'])
        unit.identify()
        require(unit.owned(unit.wire.call(1060)), '未确认本连接持有控制权')
        if j['kind'] == 'charge':
            self.check_undock_history(j)
        if j['leg']:
            require(len(j.get('completed_legs', [])) == j['leg'], '前段记录不完整')
            prior = j['completed_legs'][-1]
            self.check_intent(j, j['leg'] - 1, prior)
            require(prior[-1]['id'] == j['segments'][0]['source_id'], '前一段终点与本次起点不符')
            ids = [step['task_id'] for step in prior]
            require(
                statuses(unit.wire.call(1110, {'task_ids': ids})) == dict.fromkeys(ids, 4),
                '前一批在车终态不符',
            )
            if j['kind'] == 'transport':
                from field.robokit_cargo import phases, needs_load, require_dropoff

                with self.dispatch.lock:
                    proof = self.db.execute(
                        'SELECT evidence FROM rk_cargo WHERE grant_id=? AND leg=? AND job=? AND vehicle=?',
                        (j['grant'], j['leg'] - 1, j['id'], unit.name),
                    ).fetchone()
                evidence = json.loads(proof[0]) if proof else {}
                require(
                    evidence.get('segment') == ids[-1]
                    and evidence.get('station') == prior[-1]['id']
                    and evidence.get('grant') == j['grant']
                    and evidence.get('vehicle') == unit.name
                    and evidence.get('leg') == j['leg'] - 1
                    and evidence.get('job') == j['id']
                    and evidence.get('stage') == phases(j)[j['leg'] - 1],
                    '前一作业段的货物凭证不符',
                )
                if needs_load(j):
                    custody = j.get('custody') or {}
                    require(
                        custody.get('holder') == custody.get('vehicle') == unit.name
                        and custody.get('state') in ('aboard', 'dropoff_pending')
                        and custody.get('grant') == j['grant']
                        and custody.get('segment') == ids[-1],
                        '待发带货段缺少原车货物凭证',
                    )
                if phases(j)[j['leg']] == 'exit':
                    require_dropoff(j)
        else:
            require(j.get('exchange', {}).get('released_ns'), '未证实交接工位已清场')
        ids = [s['task_id'] for s in j['segments']]
        require(
            missing_suffix(j['segments'], statuses(unit.wire.call(1110, {'task_ids': ids}))) == 0,
            '车端已有本段记录，禁止重复发送',
        )
        # Same controller, load, power, queue, pose, obstacles and fleet checks as a first send.
        # This check does not itself grant motion. The sender must repeat it after the commit.
        self.preflight(j, unit, self.roads().held(j))

    def retry_leg(self, j, body):
        """Reconcile a proven preflight failure. Never infer non-execution from a timeout."""
        require(
            j.get('blocked_send') and body.get('task_id') == j['blocked_send']['task_id'],
            '请确认明确未发出的原段号',
        )
        unit = self.recovery_context(j, body, unsent=True)
        jobs = self.open_jobs()
        assigned = [r['vehicle'] for r in jobs if r.get('vehicle')]
        require(len(assigned) == len(set(assigned)) and unit.name in assigned, '原车授权冲突')
        others = [r for r in jobs if r['id'] != j['id'] and r['state'] == 'unknown']
        if others or j['kind'] == 'charge':
            self.require_current(j, body)
        # Several stopped departures can otherwise block each other indefinitely.
        # Inspect every such vehicle, but never send or change any peer's authorization.
        inspected = set()
        claim = self.roads().held(j)
        self.verify_fleet_control(unit.name, claim)
        for row in others:
            require(
                row.get('blocked_send') and row.get('vehicle') and not row.get('exchange'),
                '其他车辆原授权仍待核对',
            )
            with self.units[row['vehicle']].serial:
                self.check_unsent(row)
                inspected.add(row['id'])
        with unit.serial:
            self.check_unsent(j)
            inspected.add(j['id'])
            # Only this local view uses the confirmed stops. It retains every claimed cell.
            self.occupancy([dict(r, state='checking') if r['id'] in inspected else r for r in jobs])
            j.setdefault('preflight_history', []).append(j.pop('blocked_send'))
            self.save(j, 'checking', '复核通过，准备首次发送原意图')
            self.busy.add(unit.name)
            self.pool.submit(self.transmit, j, unit, claim)
        return dict(id=j['id'], grant=j['grant'], task_id=body['task_id'])

    def recovery_pose(self, u, at, *, reserve_soc=0.0):
        p = u.guard(loaded=False, reserve_soc=reserve_soc)
        self.verify_map(u, p)
        self.verify_active(u)
        self.verify_roads(u)
        pose = u.wire.call(1004)
        require(
            at in self.roads().transit
            and self.at(p, at)
            and self.at(pose, at)
            and matching_position(p, pose),
            '尚未核实原车当前所处停车点',
        )
        actual = u.wire.call(1028)
        verify_stopped(u.caps, p.get('fork'), actual)
        verify_reach(u.caps, actual)
        return p

    def retryable(self, u, j, idx):
        ids = [s['task_id'] for s in j['segments']]
        p = self.recovery_pose(u, j['segments'][idx]['source_id'], reserve_soc=j.get('reserve_soc'))
        require(self.roads().held(j), '原路权不可用')
        self.verify_obstacles(j)
        others = self.open_jobs()
        require(sum(other.get('vehicle') == u.name for other in others) == 1, '原车授权冲突')
        # Only for exclusion revalidation. The stored status remains unknown until the replay is durably recorded.
        self.occupancy([dict(row, state='checking') if row['id'] == j['id'] else row for row in others])
        summary = statuses(u.wire.call(1110))
        queried = statuses(u.wire.call(1110, {'task_ids': ids}))
        require(missing_suffix(j['segments'], queried) == idx, '未返回明确的连续 404，禁止重发')
        for visible in (summary, statuses(p)):
            require(
                all(v in (4, 5, 6) for v in visible.values())
                and not set(ids[idx:]).intersection(visible)
                and (not idx or visible.get(ids[idx - 1]) == 4),
                '推送、当前队列及指定段历史不一致',
            )
        require(
            all(code not in (3, 4, 5, 6, 7) for code in j.get('progress', [])[idx:]), '后段曾暂停、结束或超时，禁止原号重发'
        )
        return p['create_on']

    def resend(self, j, body):
        u = self.recovery_context(j, body)
        require(
            j['state'] == 'unknown'
            and j.get('missing')
            and not j.get('cancel')
            and not j.get('rejected_api')
            and not j.get('replayed'),
            '没有可核对的 404 后段或存在撤单、已拒绝、已重发记录',
        )
        idx = j['missing']['index']
        suffix = j['segments'][idx:]
        require(suffix and suffix[0]['task_id'] == body.get('task_id'), '首个未找到段已变化')
        with u.serial:
            first = self.retryable(u, j, idx)
            count = u.wire.count
            require(u.wire.wait_sample(count, time.monotonic() + 0.6), '等待另一帧停车证据')
            second = self.retryable(u, j, idx)
            require(first != second, '没有更新的停车证据')
            attempt = dict(
                at_ns=time.perf_counter_ns(),
                ids=[s['task_id'] for s in suffix],
                index=idx,
                first=first,
                second=second,
                prior_output=j.get('output_ns'),
            )
            self.save(j, 'checking', '原意图未找到，已登记同号后段重发', replayed=attempt, missing=None)
            u.wire.last_motion_ns = None
            try:
                # The database commit can block. Check all conditions again before touching the wire.
                self.retryable(u, j, idx)
                u.wire.call(3066, {'move_task_list': suffix})
                result, detail = 'checking', '同号后段已应答，等待逐段回读'
            except (ValueError, OSError) as exc:
                result, detail = 'unknown', str(exc)
                if isinstance(exc, Rejected):
                    j['rejected_api'] = exc.code
            attempt.update(output_ns=u.wire.last_motion_ns, detail=detail)
            if u.wire.last_motion_ns is not None:
                attempt['sequence'] = u.wire.motion_sequence
                if not j.get('output_ns'):
                    j['output_ns'] = u.wire.last_motion_ns
            self.save(j, result, detail, replayed=attempt)
            return j

    def redo(self, body, received_ns):
        key = body.get('id')
        with self.dispatch.lock:
            original = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (key,)).fetchone()
            prior = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (body.get('new_id'),)).fetchone()
        require(original, '原任务不存在')
        j = json.loads(original[0])
        require(
            j['state'] in ('failed', 'cancelled')
            and j.get('grant')
            and body.get('new_id')
            and body['new_id'] != key,
            '只可使用新单号重做失败或已取消的原授权',
        )
        u = self.recovery_context(j, body)
        link = dict(
            id=j['id'], grant=j['grant'], state=j['state'], segments=[s['task_id'] for s in j['segments']]
        )
        if prior:
            require(json.loads(prior[0]).get('redo_of') == link, '新单号已被占用')
            return {'id': body['new_id'], 'duplicate': True}
        require(not any(row.get('vehicle') == u.name for row in self.open_jobs()), '原车已有其他授权')
        with u.serial:
            point = u.observe().get('current_station')
            require(point != j['spec']['target'], '已在目标站，无需重做')
            self.recovery_pose(u, point)
            observed = statuses(u.wire.call(1110, {'task_ids': link['segments']}))
            require(
                set(observed) == set(link['segments'])
                and [observed[k] for k in link['segments']] == j.get('progress')
                and all(s in (4, 5, 6) for s in observed.values())
                and any(s in (5, 6) for s in observed.values()),
                '原失败或取消终态未核实，禁止重做',
            )
        self.occupancy(self.open_jobs())
        self.submit([dict(j['spec'], id=body['new_id'])], self.mid, received_ns, redo=link)
        return {'id': body['new_id'], 'redo_of': link}

    def reset_paused(self, j, body):
        from field import robokit_forks as forks
        from field.robokit_evidence import check_permits
        from field.robokit_cargo import needs_load

        self.require_current(j, body)
        u = self.units.get(j.get('vehicle'))
        reason = body.get('reason')
        require(
            j['state'] == 'paused'
            and u
            and self.supports('reset', u.name)
            and self.supports('redispatch', u.name)
            and not j.get('cancel')
            and isinstance(reason, str)
            and 0 < len(reason.strip()) <= 160,
            '仅可核对本授权已暂停的软急停，须记录人工检查结果',
        )
        with u.serial:

            def inspect():
                p = u.guard(idle=False, permit=False)
                self.verify_map(u, p)
                self.verify_active(u)
                self.verify_roads(u)
                live = u.live_permits(p, reset=True, reach=forks.pause_limit(j), paused=True)
                forks.verify_pause(self, j, u, p)
                check_permits(dict(p, soft_emc=False))
                require(
                    stationary(p) and stationary(u.wire.call(1005)) and 3 in self.read_segments(u, j, p),
                    '尚未核实暂停、停车和任务段',
                )
                for sample in (p['fork'], live['fork']):
                    require(
                        load_matches(sample, needs_load(j))
                        and sample['fork_pressure_actual'] <= u.caps.capacity
                        and finite(sample.get('fork_height')),
                        '复位前载荷或叉高无法核实',
                    )
                require(abs(live['fork']['fork_height'] - p['fork']['fork_height']) < 0.005, '复位前货叉仍在动作')
                self.cargo_before(j, u)
                self.occupancy(self.open_jobs())
                return p

            first = inspect()
            require(u.wire.wait_sample(u.wire.count, time.monotonic() + 0.6), '等待下一帧停稳反馈')
            fresh = inspect()
            require(
                first['create_on'] != fresh['create_on']
                and abs(forks.verify_pause(self, j, u, first) - forks.verify_pause(self, j, u, fresh)) < 0.002
                and abs(first['fork']['fork_height'] - fresh['fork']['fork_height']) < 0.005,
                '未取得两次独立的停稳反馈',
            )
            entry = dict(
                reason=reason.strip(), at_ns=time.perf_counter_ns(), grant=j['grant'], vehicle=u.name
            )
            j.setdefault('reset_history', []).append(entry)
            self.save(j, 'checking', '已登记暂停状态下的软急停复位请求')
            inspect()
            u.wire.call(6004, {'status': False})
            feedback = self.stop_feedback(u, 'soft_reset')
            require(feedback.get('confirmed'), '软急停复位未核实，保留原授权')
            p = u.guard(idle=False)
            self.verify_map(u, p)
            require(stationary(p) and 3 in self.read_segments(u, j, p), '复位后暂停状态未确认')
            entry.update(confirmed_ns=time.perf_counter_ns())
            self.save(j, 'paused', '软急停已复位，原任务仍处于暂停，须另行确认继续')
            return j

    def confirm_clear(self, body):
        """An acknowledgement cannot move, re-localize or retire a vehicle by itself."""
        from field.robokit_orders import timestamp

        name = body.get('robot')
        held = self.road_holds.get(name)
        note = body.get('reason')
        station = body.get('station')
        require(
            self.can_run()
            and held
            and self.supports('redispatch', name)
            and name in self.units
            and name not in self.busy
            and body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == self.mid == held['map_id']
            and held['grant'] == body.get('grant')
            and held['job'] == body.get('id')
            and isinstance(note, str)
            and 0 < len(note.strip()) <= 160
            and station in held['anchors']
            and station in self.roads().transit,
            '清场须确认原单、授权、车号、版本、原段普通站和检查结果',
        )
        u = self.units[name]
        with self.dispatch.lock:
            row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (held['job'],)).fetchone()
            require(row, '原始授权记录缺失')
            j = json.loads(row[0])
        require(
            j['state'] in ('cancelled', 'failed')
            and j['grant'] == held['grant']
            and j['vehicle'] == name
            and j.get('road_hold') == held,
            '终态或占用记录不一致',
        )
        with u.serial:
            ids = [s['task_id'] for s in j['segments']]

            def verify():
                p = self.recovery_pose(u, station)
                states = statuses(u.wire.call(1110, {'task_ids': ids}))
                require(
                    set(states) == set(ids)
                    and [states[k] for k in ids] == j['progress']
                    and all(v in (4, 5, 6) for v in states.values())
                    and any(v in (5, 6) for v in states.values()),
                    '原终态无法核实，禁止清场',
                )
                self.occupancy(self.open_jobs(), inspecting_stops=True)
                return p['create_on']

            first = verify()
            require(u.wire.wait_sample(u.wire.count, time.monotonic() + 0.6), '等待下一帧清场证据')
            second = verify()
            require(first != second, '停车证据未更新')
            resolved = dict(
                held,
                station=station,
                active=False,
                cleared_at=timestamp(),
                reason=note.strip(),
                first=first,
                second=second,
            )
            with self.dispatch.lock, self.db:
                row = self.db.execute(
                    'UPDATE rk_road_holds SET body=?,active=0 WHERE job=? AND active=1',
                    (json.dumps(resolved), held['job']),
                )
                require(row.rowcount == 1, '原保护状态已变化')
                self.db.execute(
                    'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
                    (
                        timestamp(),
                        name,
                        j['id'],
                        'road-cleared',
                        json.dumps(resolved, ensure_ascii=False)[:512],
                    ),
                )
            del self.road_holds[name]
            self.arrival.set()
            return dict(confirmed=True, station=station, detail='原终态保持不变，已复核原车空载停靠并清场')
