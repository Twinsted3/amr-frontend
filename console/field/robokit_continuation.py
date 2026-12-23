"""One bounded 3066 successor, with two business IDs and an indivisible movement authority."""
import json
import math
import time

from dispatch_core.travel_time import duration
from field.robokit_cargo import require_dropoff, selected_vehicle
from field.robokit_evidence import (
    check_permits,
    check_route,
    load_matches,
    matching_position,
    require,
    stationary,
    statuses,
)
from field.robokit_roads import CellMask
from field.robokit_site import DelayedPush, idle_queue, now


def sequence_ok(values):
    n = values.count(4)
    tail = values[n:]
    return values[:n] == [4] * n and (
        not tail
        or tail[0] in (2, 3)
        and all(x == 1 for x in tail[1:])
        or tail[0] in (5, 6)
        and all(x == 6 for x in tail[1:])
    )


def supports_append(u):
    return any(
        f.get('name') == 'loopback.append-3066' and f.get('active') is True
        for f in u.info.get('features', [])
        if isinstance(f, dict)
    )


def live_prefix(dep):
    """An earlier 3068 may have cancelled a suffix. Its IDs remain in the original intent."""
    n = len(dep['segments'])
    cut = dep.get('cut')
    if not cut:
        return n
    index = cut['index']
    require(
        type(index) is int
        and 0 <= index < n - 1
        and dep['segments'][index]['task_id'] == cut['task_id']
        and dep['segments'][index]['id'] == cut['target'] == dep['end'],
        '插队截停点与授权不符',
    )
    return index + 1


def after_cut(dep, states):
    n = live_prefix(dep)
    require(len(states) >= len(dep['segments']), '旧单缺少段回读')
    require(all(s == 6 for s in states[n : len(dep['segments'])]), '未核清旧单截停点后的全部撤销段')
    return states[:n] + states[len(dep['segments']) :]


class Continuations:
    def appendable(self, j):
        cut = j.get('cut')
        urgent = (
            cut
            and self.cfg.get('zoning')
            and j.get('interruption', {}).get('operation') == 'interpose'
            and j['kind'] in ('move', 'return')
            and j['leg'] == 0
            and cut['index'] < len(j['segments']) - 1
            and len(j['progress']) == len(j['segments'])
            and all(s == 6 for s in j['progress'][cut['index'] + 1 :])
            and 2 in j['progress'][: cut['index'] + 1]
        )
        if (
            not self.cfg.get('append_routes')
            or not self.lab
            or (cut and not urgent)
            or j['state'] != 'executing'
            or j['vehicle'] in self.busy
            or j['vehicle'] in self.cycle_next
            or not supports_append(self.units[j['vehicle']])
            or j['kind'] not in ('move', 'return', 'transport')
            or j['leg'] + 1 != len(j['legs'])
            or j['spec'].get('work', {}).get('repeats', 1) != 1
            or any(
                j.get(k)
                for k in (
                    'exchange',
                    'linked_cut',
                    'bay_pair',
                    'gate',
                    'change',
                    'cancel',
                    'next_job',
                    'dependency',
                    'yield_order',
                    'clearance',
                    'blocked_send',
                )
            )
            or not j.get('wire_sends')
            or not j['wire_sends'][-1].get('reply_ns')
            or any(s.get('operation') for s in j['segments'])
            or 2 not in j['progress']
        ):
            return False
        if j['kind'] == 'transport':
            if not j.get('dock_steps') or j['dock_steps'][-1].get('motion') == 'egress':
                return False
            require_dropoff(j)
            if not j['custody'].get('cleared_ns'):
                return False
        return True

    def time_left(self, parent, p):
        segs = parent['segments']
        if parent.get('cut'):
            segs = segs[: parent['cut']['index'] + 1]
        cursor = parent['progress'].index(2)
        seg = segs[cursor]
        endpoint = self.geometry['stations'][seg['id']]
        meters = math.dist((p['x'], p['y']), endpoint)
        # Only empty, operation-free suffixes are eligible for this estimate.
        # The route and velocity are feedback, not virtual-controller memory.
        zone = self.cfg.get('zoning', {})
        profile = zone.get('kinematics')
        if profile:
            parts = []
            for index, part in enumerate(segs[cursor:]):
                a, b = part['source_id'], part['id']
                x, y = self.geometry['stations'][a]
                xx, yy = self.geometry['stations'][b]
                backwards = bool(zone['directions'][a + '-' + b])
                yaw = math.atan2(yy - y, xx - x) + (math.pi if backwards else 0)
                length = self.roads().edges[a, b]['length'] if index else meters
                limit = profile['reverse' if backwards else 'empty']
                speed = min(limit, part.get('max_speed', limit))
                parts.append(
                    (
                        yaw,
                        length,
                        speed,
                        backwards,
                        zone['stations'][b][1] in ('road', 'turn', 'gate', 'stop', 'junction'),
                    )
                )
            costs, yaw = duration(parts, p.get('angle'), profile, entry=math.hypot(p['vx'], p['vy']))
            heading = zone.get('headings', {}).get(segs[-1]['id'])
            alignment = (
                0
                if not heading or heading[1]
                else abs(math.remainder(heading[0] - yaw, math.tau)) / profile['pivot']
            )
            return sum(costs.values()) + alignment + 0.15
        meters += sum(self.roads().edges[s['source_id'], s['id']]['length'] for s in segs[cursor + 1 :])
        return meters / 1.8

    def estimated_seconds(self, job, legs, metrics):
        empty, loaded, _, work = metrics
        total = empty / 1.8 + loaded / 1.5 + 2.0 * work
        for leg, step in zip(legs, job.get('dock_steps', ())):
            if step.get('max_speed'):
                m = sum(self.roads().edges[a, b]['length'] for a, b in leg)
                total += m * (
                    1 / step['max_speed'] - 1 / (1.5 if step['stage'] in ('travel', 'dropoff') else 1.8)
                )
            total += step.get('service_s') or 0
        return total

    def offer_append(self, job, areas, bids, refusals, best):
        if (
            not self.cfg.get('append_routes')
            or job['kind'] not in ('move', 'return', 'transport')
            or job.get('yield_order')
            or job.get('exchange')
            or job.get('retired')
            or self.policy['mode'] in ('classic', 'distance')
            or self.barrier_cells
        ):
            return None
        offers = []
        for name, head in self.busy_heads.items():
            if (
                selected_vehicle(job) not in (None, name)
                or name in self.busy
                or not self.roster[name]['enabled']
            ):
                continue
            if (
                self.qualified(name, job['spec'])
                or not self.dock_capable(name, job)
                or head['received_ns'] >= job['received_ns']
            ):
                continue
            cut = head.get('cut')
            if cut:
                if (
                    head['interruption']['ticket'] != job['id']
                    or job['priority'] != 100
                    or selected_vehicle(job) != name
                ):
                    continue
            elif job['priority'] == 100 and selected_vehicle(job) and self.cfg.get('zoning'):
                # Wait for an explicit operator decision to interpose a pinned urgent job.
                continue
            start = cut['target'] if cut else head['goals'][-1]
            u = self.units[name]
            try:
                p = u.observe()
                check_permits(p)
                require(load_matches(p['fork']), '忙车尚未空载')
                remaining = self.time_left(head, p)
                require(remaining >= 0.45, '前序即将结束，等停稳后再发')
                bound = self.workshop_job(job, name, start, previous=head['id'])
                if bound['spec'].get('exit'):
                    require(self.workshop_match(name, bound['spec']['exit']), '后单退出车位不符')
                legs, claim, meters, plan = self.planned_route(start, bound)
                if bound is not job:
                    plan.setdefault('goals', bound['goals'])
                    plan['spec'] = bound['spec']
                    if 'parking_reuse' in bound:
                        plan['parking_reuse'] = bound['parking_reuse']
                if job['kind'] == 'transport':
                    require(
                        plan.get('dock_steps') and plan['dock_steps'][0].get('motion') == 'approach',
                        '续排只准先到入口，取卸另核',
                    )
                planned = dict(job, **plan)
                metrics = self.projected(name, planned, legs, meters)
                require(p['battery_level'] >= head['reserve_soc'] + metrics[2], '续排电量不足')
                # Continuations keep the original envelope until a verified stop.
                # A following vehicle might already have occupied a retired edge.
                origin = self.route_area([head['legs'][head['leg']]]) if head.get('rearmost') else areas[name]
                combined = CellMask.combine((areas[name], origin, claim))
                require(not self.blocking(name, combined, areas), '续排道路或停靠位未获准')
                if self.cfg.get('zoning'):
                    earlier = self.earlier_at_gate(job, claim)
                    if earlier:
                        refusals['入口已停稳的同级或更早任务优先'] += 1
                        continue
                proposal = self.bid(planned, name, meters, metrics, p['battery_level'], False)
                self.price_quote(planned, legs, metrics, proposal, remaining=remaining)
                proposal['after'] = head['id']
                bids.append(proposal)
                offers.append((proposal['score'], name, start, legs, combined, plan, head, p))
            except (ValueError, KeyError) as e:
                refusals[str(e)] += 1
        if not offers:
            return None
        offer = min(offers, key=lambda x: (x[0], x[1]))
        return offer if not best or offer[0] < best[0] else None

    def attach(self, job, award, areas, bids, refusals, grant):
        score, name, start, legs, cells, plan, head, p = award
        self.record_selection(job, name, bids, refusals)
        job['selection']['reason'] += f" · 接续 {head['id']}，预计 {score:.2f} s 完工"
        job.update(plan)
        job.update(
            vehicle=name,
            legs=legs,
            leg=0,
            grant=grant,
            start=start,
            start_soc=p['battery_level'],
            planned_ns=time.perf_counter_ns(),
        )
        job['dependency'] = dict(
            id=head['id'],
            grant=head['grant'],
            leg=head['leg'],
            map_id=self.mid,
            vehicle=name,
            segments=head['segments'],
            end=start,
            reserve=head['reserve_soc'],
            position=1,
            parent_revision=head['revision'],
        )
        if head.get('cut'):
            job['dependency']['cut'] = dict(head['cut'])
            job['dependency']['withdrawn'] = head['progress'][live_prefix(job['dependency']) :]
        job['_link'] = head
        areas[name] = cells
        del self.busy_heads[name]
        self.dispatch_leg(job, self.units[name])

    def combined_hold(self, job):
        area = self.roads().held(job)
        dep = job.get('dependency')
        if dep and job['leg'] == 0:
            require(
                dep['map_id'] == job['map_id']
                and dep['vehicle'] == job['vehicle']
                and dep['end']
                == job['segments'][0]['source_id']
                == dep['segments'][live_prefix(dep) - 1]['id'],
                '前后单绑定与移动路径不符',
            )
            area = CellMask.combine(
                [area] + [self.roads().cells(s['source_id'], s['id']) for s in dep['segments']]
            )
        return area

    def append_preflight(self, j, u, area):
        dep = j['dependency']
        require(
            self.cfg.get('append_routes')
            and self.lab
            and j['leg'] == 0
            and not self.barrier_cells
            and not any(s.get('operation') for s in dep['segments'] + j['segments']),
            '未核准的续排动作',
        )
        p = u.guard(idle=False, loaded=False, reserve_soc=dep['reserve'] + j['reserve_soc'] - 0.2)
        require(supports_append(u), '控制器无续排能力')
        self.verify_map(u, p)
        self.verify_active(u)
        self.verify_roads(u)
        self.verify_obstacles(j, u)
        self.verify_fleet_control(u.name, area)
        ids = [s['task_id'] for s in dep['segments']]
        report = u.wire.call(1110)
        statuses_by_id = statuses(u.wire.call(1110, {'task_ids': ids}))
        require(set(statuses_by_id) == set(ids), '前序段回证不全')
        states = [statuses_by_id[i] for i in ids]
        fresh = u.observe()
        check_permits(fresh)
        self.verify_map(u, fresh)
        require(
            u.owned(fresh['current_lock'])
            and load_matches(fresh['fork'])
            and 2 in states
            and sequence_ok(after_cut(dep, states))
            and (round(fresh['x'] * 2), round(fresh['y'] * 2)) in area
            and not self.stop.is_set()
            and not self.error,
            '前序执行、载荷或队列已变，禁止续排',
        )
        if not all(check_route(sample, dep['segments'], states) for sample in (p, fresh, report)):
            # A segment boundary can fall between the two 1110 replies. Wait for a
            # new push, then re-run all guards under the same unsent grant.
            with u.wire.sample_lock:
                again = DelayedPush(u, u.wire.count)
            again.args = ('前序执行切段，等待推送和 1110 一致',)
            raise again
        dep.update(checked_ns=time.perf_counter_ns(), verified=states, push=fresh['create_on'])
        j['checked_ns'] = dep['checked_ns']

    def linked_pair(self, head):
        row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (head['next_job'],)).fetchone()
        require(row, '续单档案缺失')
        child = json.loads(row[0])
        dep = child['dependency']
        require(
            head['id'] == dep['id']
            and dep['grant'] == head['grant']
            and dep['leg'] == head['leg']
            and dep['segments'] == head['segments']
            and dep.get('cut') == head.get('cut')
            and (not dep.get('cut') or head['interruption']['ticket'] == child['id'])
            and dep['end'] == (head['cut']['target'] if head.get('cut') else head['goals'][-1])
            and child['vehicle'] == head['vehicle']
            and child['map_id'] == head['map_id'] == self.mid
            and child['leg'] == 0
            and not dep.get('released_ns'),
            '续单授权链不一致',
        )
        self.check_intent(head, head['leg'], head['segments'])
        self.check_intent(child, 0, child['segments'])
        return child

    def joint_feedback(self, head, child, u, p):
        seq = head['segments'] + child['segments']
        ids = [s['task_id'] for s in seq]
        report = u.wire.call(1110)
        raw = statuses(u.wire.call(1110, {'task_ids': ids}))
        require(len(set(ids)) == len(ids) and set(raw) == set(ids), '续单回读 ID 不完整或重复')
        values = [raw[k] for k in ids]
        valid = sequence_ok(after_cut(child['dependency'], values))
        if head.get('linked_cut'):
            stop = ids.index(head['linked_cut']['task_id']) + 1
            valid = sequence_ok(values[:stop]) and all(c == 6 for c in values[stop:])
        require(valid and all(check_route(v, seq, values) for v in (p, report)), '前后队列不一致，等待 1110 和推送核实')
        n = len(head['segments'])
        for j, codes in ((head, values[:n]), (child, values[n:])):
            require(
                all(
                    (x not in (4, 5, 6) or x == y) and not (x in (2, 3) and y == 1)
                    for x, y in zip(j['progress'], codes)
                ),
                '续排状态倒退',
            )
        return values[:n], values[n:]

    def reset_tail(self, child, why):
        child.setdefault('withdrawn', []).append(
            dict(
                dependency=child['dependency'],
                grant=child['grant'],
                segments=child['segments'],
                progress=child['progress'],
                vehicle=child['vehicle'],
                reason=why,
                ns=time.perf_counter_ns(),
            )
        )
        if child.get('dock_order'):
            child.update(child.pop('dock_order'))
        for key in (
            'vehicle',
            'segments',
            'legs',
            'leg',
            'progress',
            'dependency',
            'grant',
            'start',
            'blocked_send',
            'rejected_api',
            'dock_steps',
            'reserve_soc',
            'conflict',
        ):
            child.pop(key, None)
        self.write_job(child, 'queued', why)

    def unstarted_append(self, child, reason):
        head_id = child['dependency']['id']
        with self.dispatch.lock, self.db:
            head = json.loads(
                self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (head_id,)).fetchone()[0]
            )
            require(head.pop('next_job') == child['id'], '续排撤回单号不符')
            self.write_job(head, 'checking', '前序继续，后单未发送')
            self.reset_tail(child, '续排未发送，保留原单 ' + reason)

    def linked_cancel(self, head, u, p):
        # 3068 skips the selected point operation. Only stop at a plain
        # intermediate point, never a dock, a junction, or an action segment.
        require(
            head['kind'] in ('move', 'return')
            and not head.get('cut')
            and 'routes' in u.caps.interfaces
            and head['state'] == 'executing',
            '请在空载前序执行中选择安全截停点',
        )
        child = self.linked_pair(head)
        states, follower = self.joint_feedback(head, child, u, p)
        require(all(x == 1 for x in follower), '后单已开始，须重查本车状态')
        stops = [
            s
            for s, code in zip(head['segments'][:-1], states[:-1])
            if code in (1, 2)
            and not s.get('operation')
            and s['id'] in self.roads().transit
            and (not self.cfg.get('zoning') or self.workshop_role(s['id']) in ('stop', 'wait'))
        ]
        require(stops, '前单已过最后安全截停点，等待原段驶离')
        cut = stops[-1]
        self.save(
            head,
            'cancelling',
            '已申请连带截停，等待逐段核清',
            cancel=True,
            linked_cut={'task_id': cut['task_id'], 'target': cut['id']},
        )
        u.wire.call(3068, {'task_id': cut['task_id']})
        return head

    def reconcile_link(self, head, u, p):
        with self.dispatch.lock:
            child = self.linked_pair(head)
        area = self.combined_hold(child)
        require((round(p['x'] * 2), round(p['y'] * 2)) in area, '偏离接续授权')
        self.check_workshop_grant(child, u.name)
        states, after = self.joint_feedback(head, child, u, p)
        stamp = time.perf_counter_ns()
        dep = child['dependency']
        dep.setdefault('confirmed_ns', stamp)
        if child.get('wire_sends'):
            child['wire_sends'][-1].setdefault('feedback_ns', stamp)
            child['wire_sends'][-1].setdefault('feedback_states', after)
        if any(s in (1, 2, 3) for s in states):
            require(all(x == (6 if head.get('linked_cut') else 1) for x in after), '前单执行中后单越序')
            state = 'cancelling' if head.get('cancel') else 'paused' if 3 in states else 'executing'
            tail_state = 'cancelling' if head.get('linked_cut') else 'accepted'
            if (head['state'], head['progress'], child['state'], child['progress']) != (
                state,
                states,
                tail_state,
                after,
            ):
                with self.dispatch.lock, self.db:
                    self.write_job(head, state, '已核实后续队列', progress=states)
                    self.write_job(
                        child,
                        tail_state,
                        '后段已取消，等待前单停稳' if head.get('linked_cut') else '车端已受理，等待前序完成',
                        progress=after,
                    )
            return
        self.verify_active(u)
        require(load_matches(p['fork']) and load_matches(u.wire.call(1028)), '接续点必须为空载')
        if head.get('cut') and all(s == 4 for s in after_cut(dep, states)):
            require(
                not head.get('cancel')
                and not head.get('linked_cut')
                and all(s in (1, 2, 3, 4) for s in after),
                '急单接续回读异常，保留原授权',
            )
            dep.update(released_ns=stamp, head_states=states)
            # No stop is inferred from a queue query. Retain the *whole* old
            # grant in the new task until it reaches a verified safe stop.
            meta = head['interruption']
            meta.update(
                prefix_verified_ns=stamp,
                old_grant=head['grant'],
                segments=head['segments'],
                states=states,
                map_id=self.mid,
                continuation=child['grant'],
            )
            head.pop('next_job')
            with self.dispatch.lock, self.db:
                self.suspend_interrupted(head, u, meta)
                self.write_job(child, 'checking', '断点及撤销后缀已核实，保持联合路权至停稳', progress=after)
            return
        if all(s == 4 for s in states):
            require(not head.get('cancel') and not head.get('linked_cut'), '截停结果与队列矛盾，待复核')
            if head['kind'] == 'transport':
                require_dropoff(head)
            # Do not infer a stop at the junction: a continuous 3066 may already
            # have moved on. Retain both envelopes until the child's first stop.
            require(all(x in (1, 2, 3, 4) for x in after), '接续段未正常执行，请保留授权')
            dep.update(released_ns=stamp, head_states=states)
            with self.dispatch.lock, self.db:
                head.pop('next_job')
                self.write_job(
                    head,
                    'succeeded',
                    '前序已完，车端按许可连续通行',
                    progress=states,
                    end=now(),
                    complete_ns=stamp,
                    end_soc=p.get('battery_level'),
                    successor=child['id'],
                )
                self.write_job(child, 'checking', '前序已完成，保持至首停点的联合路权', progress=after)
            return
        require(
            all(x == 6 for x in after)
            and idle_queue(p)
            and idle_queue(u.wire.call(1110))
            and stationary(p)
            and stationary(u.wire.call(1005)),
            '连带取消未清场',
        )
        point = p.get('current_station')
        require(
            point in self.roads().transit
            and self.at(p, point)
            and matching_position(p, u.wire.call(1004))
            and (not head.get('linked_cut') or point == head['linked_cut']['target']),
            '未在原核准点停稳，禁止双派',
        )
        if self.stops.setdefault(head['id'], p['create_on']) == p['create_on']:
            return
        self.stops.pop(head['id'], None)
        u.guard(loaded=False)
        self.verify_fleet_control(u.name, area)
        require(head['kind'] in ('move', 'return'), '上游工艺须另行核实')
        with self.dispatch.lock, self.db:
            child['progress'] = after
            head.pop('next_job')
            self.write_job(
                head,
                'failed' if 5 in states else 'cancelled',
                '已核清原车及连带取消队列',
                progress=states,
                end=now(),
                stopped=point,
                cancelled_tail=child['id'],
            )
            self.reset_tail(child, '前单中止，车端后段已全部取消，恢复原订单')
        self.arrival.set()
