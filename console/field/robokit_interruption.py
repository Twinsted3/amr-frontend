"""Safe, evidence-gated interruption of plain empty travel. Never cut a workcell action."""
import json
import time
import uuid

from field.robokit_deployment import workshop_enabled
from field.robokit_evidence import require, load_matches, matching_position, stationary, statuses
from field.robokit_site import idle_queue, now
from field.robokit_cargo import selected_vehicle, phases


class Interruptions:
    def break_request(self, j, body):
        self.require_current(j, body)
        require(
            self.cfg.get('zoning')
            and workshop_enabled(self)
            and j['state'] in ('executing', 'awaiting_road')
            and j['leg'] == 0
            and not any(
                j.get(k)
                for k in (
                    'exchange',
                    'cut',
                    'change',
                    'yield_order',
                    'energy',
                    'next_job',
                    'dependency',
                    'cancel',
                    'waiting_for',
                )
            )
            and (j['kind'] in ('move', 'return') or j['kind'] == 'transport' and phases(j)[0] == 'approach')
            and not any(m.get('operation') for m in j['segments']),
            '只允许在空载接近阶段中断。取卸、带货、交接及未清场任务须先完成当前动作并核实驶离',
        )
        op = body['operation']
        name = j['vehicle']
        u = self.units[name]
        require('routes' in u.caps.interfaces and self.supports('truncation', name), '控制器未核准按段截停')
        p = u.guard(idle=False, loaded=False)
        self.verify_map(u, p)
        self.verify_active(u)
        self.verify_roads(u)
        self.verify_obstacles(j, u)
        self.check_intent(j, 0, j['segments'])
        states = self.read_segments(u, j, p)
        if j['state'] == 'awaiting_road':
            self.recheck_approach(j, u, p, active=True)
            cut = len(states) - 1
        else:
            stops = [
                i
                for i, (m, status) in enumerate(zip(j['segments'][:-1], states[:-1]))
                if status == 1 and self.workshop_role(m['id']) in ('stop', 'gate')
            ]
            require(stops and 2 in states, '已过本段可中断点，请在下一个合法停车点再操作')
            cut = stops[0]
        stop = j['segments'][cut]
        meta = dict(operation=op, station=stop['id'], issued_ns=time.perf_counter_ns(), vehicle=name)
        if op == 'insert_charge':
            require(
                self.cfg.get('auto_charge')
                and self.supports('automatic_charge', name)
                and self.supports('charge', name)
                and p['battery_level'] < 0.89,
                '当前电量或能力不允许插充',
            )
            require(
                any(
                    stop['id'] in self.reachable_sources(cp) and cp not in self.controls['chargers']
                    for cp, _ in self.roads().chargers
                ),
                '没有同色可达充电位',
            )
            meta['ticket'] = 'energy-' + uuid.uuid4().hex
        elif op == 'interpose':
            urgent = next((row for row in self.open_jobs() if row['id'] == body.get('urgent_id')), None)
            require(
                urgent
                and urgent['state'] == 'queued'
                and urgent['priority'] == 100
                and urgent['received_ns'] > j['received_ns']
                and urgent['kind'] in ('transport', 'move', 'return')
                and selected_vehicle(urgent) == name
                and not urgent.get('waiting_for')
                and not self.qualified(name, urgent['spec']),
                '请选择前单之后提交、指定本车且尚未派发的急单',
            )
            self.planned_route(stop['id'], urgent)
            if urgent.get('onboard'):
                # The dispatch point is changing. Verify retirement of the
                # original waiting record before granting any different path.
                self.withdraw_onboard(urgent, '改为中途插队，撤回原终点等待单')
                self.save(urgent, 'queued', '已撤回原等待单，等待截停并重新授权')
                self.order_owners.pop(name, None)
            meta['ticket'] = urgent['id']
        else:
            require(op == 'cancel_at_stop', '未知截停方式')
        if j['state'] == 'awaiting_road':
            self.park_interruption(j, u, p, meta, states)
            return j
        self.save(
            j,
            'checking',
            '保留原路权，等待指定中间站及后缀取消回证',
            cut=dict(index=cut, target=stop['id'], task_id=stop['task_id']),
            interruption=meta,
        )
        u.wire.call(3068, {'task_id': stop['task_id']})
        return j

    def park_interruption(self, j, u, p, meta, states):
        u.guard(loaded=False)
        self.verify_map(u, p)
        self.verify_active(u)
        node = meta['station']
        require(
            self.at(p, node)
            and matching_position(p, u.wire.call(1004))
            and stationary(p)
            and idle_queue(p)
            and load_matches(p['fork'])
            and load_matches(u.wire.call(1028))
            and all(x == 4 for x in states[: states.count(4)])
            and all(x == 6 for x in states[states.count(4) :]),
            '截停后位置、货态或旧队列未核实',
        )
        self.verify_fleet_control(u.name, self.combined_hold(j))
        meta.update(
            parked_ns=time.perf_counter_ns(),
            old_grant=j['grant'],
            segments=j['segments'],
            states=states,
            soc=p['battery_level'],
            map_id=self.mid,
        )
        if meta['operation'] == 'cancel_at_stop':
            j.setdefault('interruptions', []).append(meta)
            self.save(j, 'cancelled', '空载、原段及停车已核实', end=now(), progress=states)
            return
        with self.dispatch.lock, self.db:
            self.suspend_interrupted(j, u, meta)

    def suspend_interrupted(self, j, u, meta):
        if j.get('material_stage'):
            meta['material_stage'] = j.pop('material_stage')
        j.setdefault('interruptions', []).append(meta)
        if j.get('dock_order'):
            j.update(j.pop('dock_order'))
        j.setdefault('original_spec', dict(j['spec']))
        j['spec'] = dict(j['spec'], robot=u.name)
        for k in (
            'vehicle',
            'leg',
            'legs',
            'segments',
            'progress',
            'grant',
            'start',
            'approach_stop',
            'approach_receipt',
            'cut',
            'completed_legs',
            'dock_steps',
            'interruption',
            'gate',
            'windows',
            'cleared_windows',
            'clearance',
            'blocked_send',
            'reserve_soc',
            'conflict',
        ):
            j.pop(k, None)
        if j['kind'] in ('move', 'return'):
            j['goals'] = [j['spec']['target']]
        self.write_job(j, 'queued', '等待插入任务完成，保留原业务', waiting_for=meta['ticket'])
        self.arrival.set()

    def release_preempted(self, pending):
        self.charge_tickets = {}
        for j in pending:
            ticket = j.get('waiting_for')
            if not ticket:
                continue
            with self.dispatch.lock:
                row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (ticket,)).fetchone()
            prior = json.loads(row[0]) if row else {}
            history = j['interruptions'][-1]
            if prior.get('state') == 'succeeded' and prior['vehicle'] == history['vehicle']:
                require(prior['map_id'] == j['map_id'] == self.mid, '插入任务图版变化')
                if history['operation'] == 'insert_charge':
                    require(
                        prior.get('charge_exit_ns')
                        and prior.get('power_off_ns')
                        and prior['charged_soc'] > prior['initial_soc']
                        and prior.get('power_rise_ns'),
                        '插充增电、断电或离桩未确认',
                    )
                history.update(release_ns=time.perf_counter_ns(), completed_grant=prior['grant'])
                self.save(j, 'queued', '插入任务已完成，恢复原业务', waiting_for=None)
                continue
            if not prior and history['operation'] == 'insert_charge':
                self.charge_tickets[history['vehicle']] = (ticket, j['id'])
            self.waiting[j['id']] = '保留原业务，等待插入任务 ' + ticket + ' 完成'
