"""Delivery of real business orders to a verified waiting queue on a vehicle.

A 16900, a cached copy of a submission and a server reservation are never
receipts. Only a controller-created, persisted order returned in 11900 can
bind the first motion ID. The ordinary 3066 grant is still required.
"""
import json
import re
import time
import uuid

from field.robokit_deployment import soc_limits, workshop_enabled
from field.robokit_evidence import require
from field.robokit_site import now
from field.robokit_tcp import Rejected
from vehicle_orders import ADDITIONAL, DEPTH, FEATURE, POWER_CONDITIONS, QUEUE, RECEIPT, SUBMISSION


def capable(info):
    features = info.get('features') if isinstance(info, dict) else None
    if not isinstance(features, list):
        return False
    matches = [r for r in features if isinstance(r, dict) and r.get('name') == FEATURE]
    return len(matches) == 1 and matches[0].get('active') is True and len(matches[0]) == 2


def checked_receipt(data, ticket, state='waiting'):
    extra = data.get(ADDITIONAL, []) if isinstance(data, dict) else None
    require(isinstance(extra, list) and len(extra) <= 2*DEPTH, '车端业务队列格式异常')
    records = [data.get(RECEIPT), *extra]
    matches = [r for r in records if isinstance(r, dict) and isinstance(r.get('order'), dict)
               and r['order'].get('request') == ticket['order']['request']]
    result = matches[0] if len(matches)==1 else None
    require(
        isinstance(result, dict)
        and result.get('state') == state
        and json.dumps(result.get('order'), sort_keys=True) == json.dumps(ticket['order'], sort_keys=True)
        and type(result.get('sequence')) is int and 0 <= result['sequence'] <= 65535
        and type(result.get('stored_ns')) is int and result['stored_ns'] > 0
        and isinstance(result.get('task_id'), str) and re.fullmatch('q[0-9a-f]{31}', result['task_id'])
        and (not ticket.get('receipt') or all(result[k] == ticket['receipt'][k]
                                               for k in ('sequence', 'stored_ns', 'task_id'))),
        '未读到本车该业务的持久化受理回证，禁止发车或换车',
    )
    return result


def check_waiting_inventory(data, name, jobs):
    """Refuse to control a controller with a waiting order missing from our durable ledger."""
    proof = data.get(QUEUE) if isinstance(data, dict) else None
    require(isinstance(proof, dict) and proof.get('vehicle') == name and set(proof) == {'vehicle', 'waiting'},
            '缺少本车明确的业务队列清单，不能推断为空')
    ids = proof['waiting']
    require(isinstance(ids, list) and len(ids) <= DEPTH
            and all(isinstance(x, str) and re.fullmatch('q[0-9a-f]{31}', x) for x in ids)
            and len(ids) == len(set(ids)), '车端业务清单缺失、重复或越界')
    others = data.get(ADDITIONAL, [])
    require(isinstance(others, list) and len(others) <= DEPTH*2
            and (not others or RECEIPT in data), '车端附加受理记录不完整')
    records = ([data[RECEIPT]] if RECEIPT in data else []) + others
    require(all(isinstance(r, dict) and isinstance(r.get('task_id'), str)
                and isinstance(r.get('order'), dict) and r['order'].get('vehicle') == name
                and r.get('state') in ('waiting', 'released', 'withdrawn') for r in records)
            and len({r['task_id'] for r in records}) == len(records)
            and set(ids) == {r['task_id'] for r in records if r['state'] == 'waiting'},
            '车端待执行清单与受理记录不一致')
    by_id = {j['id']: j for j in jobs}
    for row in records:
        if row['state'] == 'waiting':
            key = row['order'].get('job')
            ticket = by_id.get(key, {}).get('onboard') if isinstance(key, str) else None
            require(ticket, '车端存在当前运行库未登记的待执行订单，请先核对原库与车端受理号')
            checked_receipt(data, ticket)


def pending_ticket(j):
    ticket = j.get('onboard')
    return ticket if ticket and not ticket.get('grant') else None


class OnboardOrders:
    def check_business_channel(self, u):
        require(workshop_enabled(self) and self.cfg.get('business_orders') and self.cfg.get('zoning'),
                '当前部署未核准车端业务队列')
        self.verify_active(u)
        p = u.observe()
        self.verify_map(u, p)
        require(u.owned(p.get('current_lock')) and capable(u.info) and self.roster[u.name]['enabled'],
                '未核准该车的接单能力或控制权')
        return p

    def business_offer(self, j, head, condition):
        name = head['vehicle'] if head else j['spec']['robot']
        if (
            j['map_id'] != self.mid or name in self.busy or not self.roster[name]['enabled']
            or any(old.get('vehicle') == name for old in j.get('retired', ()))
            or self.qualified(name, j['spec']) or not self.dock_capable(name, j)
            or not capable(self.units[name].info)
        ):
            return
        if head:
            if (
                head.get('state') not in ('executing', 'checking', 'awaiting_road', 'paused', 'charging')
                or head.get('map_id') != self.mid or not head.get('grant') or not head.get('wire_sends')
                or any(head.get(x) for x in ('retired','cut','change','cancel','next_job','dependency','rotation_id'))
            ):
                return
            prior = self.acknowledged_parent(head, name)
            if not prior:
                return
            parking = head['goals'][-1]
        else:
            # A pinned low vehicle can be at its home before a plug or
            # passage becomes available. There is no navigation ID yet.
            if condition != 'charge' or name not in self.energy_wait or not self.cfg.get('auto_charge'):
                return
            parking = self.cfg['zoning']['homes'][name]
            prior = {}
        origin = parking
        if condition == 'delivery':
            if (
                not head.get('auto_park') or head.get('bay_pair') or head.get('exchange')
                or not head.get('dock_steps') or head['dock_steps'][-2].get('motion') != 'egress'
                or head['leg'] >= len(head['legs']) - 1 or not j.get('auto_park')
                or not head.get('stock_moves') or len(head['stock_moves']) != 1
                or j.get('stock_after') != [head['id']]
            ):
                return
            src, dst, tag = head['stock_moves'][0]
            if j.get('stock_moves') != [[dst, src, tag]]:
                return
            origin = head['goals'][-2]
        if condition in ('previous', 'previous_charge') and (
            head.get('gate') or head.get('windows') or head.get('bay_pair')
        ):
            return
        if condition == 'previous_charge':
            if (j['spec'].get('robot') != name or head['kind'] not in ('move', 'return', 'transport')
                    or not self.cfg.get('auto_charge') or not self.supports('automatic_charge', name)
                    or not self.supports('charge', name)):
                return
            # A subsequent energy job returns to this vehicle's own home.
            # Plan the business route from there, not from the current order's end.
            origin = parking = self.cfg['zoning']['homes'][name]
        bound = self.workshop_job(j, name, parking, previous=head['id'] if head else None)
        legs, _, distance, plan = self.planned_route(origin, bound)
        if not legs or not legs[0]:
            return
        candidate = dict(bound, **plan) if plan else bound
        floor = soc_limits(self).work_reserve
        minimum = floor + self.projected(name, candidate, legs, distance)[2]
        if minimum > 1 or condition == 'delivery' and legs[0][-1][1] != j['spec']['pickup']:
            return
        spec = j['spec']
        u = self.units[name]
        observed = u.observe()
        level = observed['battery_level']
        if not head and (level >= minimum or observed.get('current_station') != origin):
            return
        remaining = max(0, head.get('reserve_soc', floor) - floor) if head else 0
        if condition not in POWER_CONDITIONS and level < minimum + remaining:
            if condition == 'previous' and spec.get('robot') == name:
                return self.business_offer(j, head, 'previous_charge')
            return
        # A stricter site target does not raise the v1 waiting-order ceiling.
        if condition in POWER_CONDITIONS and (spec.get('robot') != name or minimum > .90):
            return
        order = dict(
            job=j['id'], request=uuid.uuid4().hex, vehicle=name, map=self.tokens[name], map_id=self.mid,
            kind=j['kind'], priority=j['priority'], pickup=spec.get('pickup'), target=spec['target'],
            exit=candidate['spec'].get('exit'), tag=j['stock_moves'][0][2] if j.get('stock_moves') else None,
            predecessor=head['id'] if head else None, anchor=prior.get('task_id'), condition=condition, origin=origin,
            first_goal=legs[0][-1][1], soc=minimum, pinned=bool(spec.get('robot')),
        )
        return dict(order=order, predecessor_grant=head['grant'] if head else None,
                    prior_observed_ns=prior.get('reply_ns') or prior.get('feedback_ns'),
                    level=level, required=minimum+remaining)

    @staticmethod
    def acknowledged_parent(head, name):
        return next((w for w in head.get('wire_sends', ()) if w['grant'] == head['grant']
                     and w['vehicle'] == name and (w.get('reply_ns') or w.get('feedback_ns'))), None)

    def business_parent(self, key, by_id=None):
        if by_id and key in by_id:
            return by_id[key]
        with self.dispatch.lock:
            row = self.db.execute('SELECT body FROM rk_jobs WHERE id=?', (key,)).fetchone()
        require(row is not None, '待执行单的原前单缺失')
        return json.loads(row[0])

    def needs_charge_after_work(self, j, name, start):
        ticket = pending_ticket(j)
        if (not ticket or not ticket.get('receipt') or ticket.get('session') != self.run_id
                or ticket.get('withdrawing') or ticket.get('charging_parent')):
            return False
        order = ticket['order']
        if (order['condition'] != 'previous_charge' or order['vehicle'] != name
                or not order['pinned'] or order['map_id'] != self.mid):
            return False
        before = self.business_parent(order['predecessor'])
        return bool(
            before['state'] == 'succeeded' and before.get('complete_ns')
            and before.get('vehicle') == name and before.get('map_id') == self.mid
            and before.get('grant') == ticket['predecessor_grant'] and start == before['goals'][-1]
        )

    @staticmethod
    def follows_work(order, before, charge):
        return (
            order['pinned'] and before['id'] == order['predecessor']
            and before['kind'] in ('move', 'return', 'transport') and before['state'] == 'succeeded'
            and before.get('complete_ns') and before.get('grant') != charge.get('grant')
            and before.get('vehicle') == charge.get('vehicle') == order['vehicle']
            and before.get('map_id') == charge.get('map_id') == order['map_id']
            and charge['kind'] == 'charge' and charge.get('energy') and charge.get('grant')
            and charge['received_ns'] >= before['complete_ns']
            and charge['start'] == before['goals'][-1] and charge['goals'][-1] == order['origin']
        )

    def link_charge(self, j, active, before=None):
        ticket = j['onboard']
        order = ticket['order']
        name = order['vehicle']
        head = active.get(name)
        if (not head or head['kind'] != 'charge' or head.get('map_id') != order['map_id']
                or not head.get('grant') or not head.get('energy')
                or head['goals'][-1] != order['origin'] or head['received_ns'] < ticket['received_ns']):
            return
        if before:
            if order['condition'] != 'previous_charge' or not self.follows_work(order, before, head):
                return
        elif order['condition'] != 'charge' or head['start'] != order['origin']:
            return
        prior = self.acknowledged_parent(head, name)
        if not prior:
            return
        observed = prior.get('reply_ns') or prior.get('feedback_ns')
        ticket.update(charging_parent=head['id'], charge_anchor=prior['task_id'])
        if before:
            ticket.update(charge_grant=head['grant'], charge_observed_ns=observed)
        else:
            ticket.update(predecessor_grant=head['grant'], prior_observed_ns=observed)
        self.save(j, 'queued', '等待已核实的补能任务完成并驶离')
        return head['id']

    def charge_after_work(self, j, before, active, by_id):
        ticket = j['onboard']
        key = ticket.get('charging_parent') or self.link_charge(j, active, before)
        if not key:
            return 'waiting'
        charge = self.business_parent(key, by_id)
        if (charge.get('grant') != ticket.get('charge_grant')
                or charge['state'] in ('failed', 'cancelled', 'rejected')
                or not self.follows_work(ticket['order'], before, charge)):
            return 'retired'
        return 'linked' if charge['state'] == 'succeeded' else 'waiting'

    def chain_offer(self, j, tail):
        """Extend a pinned empty chain only from the previous durable receipt."""
        prior = pending_ticket(tail)
        if not prior or prior.get('withdrawing') or not prior.get('receipt') or prior.get('session') != self.run_id:
            return
        first = prior['order']
        name = first['vehicle']
        spec = j['spec']
        if (not first['pinned'] or not spec.get('robot') == name or first['condition'] != 'previous'
                or first['kind'] not in ('move','return') or j['kind'] not in ('move','return')
                or self.mid != first['map_id'] or j['map_id'] != self.mid or self.tokens[name] != first['map']
                or self.qualified(name, spec) or not self.dock_capable(name, j)
                or tail['received_ns'] > j['received_ns'] or name in self.busy):
            return
        origin = first['target']
        legs, _, distance, plan = self.planned_route(origin, j)
        if not legs or not legs[0] or legs[0][-1][1] != spec['target']:
            return
        cost = self.projected(name, dict(j, **plan) if plan else j, legs, distance)[2]
        # The independent v1 controller subtracts its own 20% floor only once.
        required = prior['required'] + cost + (soc_limits(self).work_reserve - 0.20)
        level = self.units[name].observe()['battery_level']
        if level < required:
            return
        order = dict(job=j['id'], request=uuid.uuid4().hex, vehicle=name, map=first['map'], map_id=self.mid,
                     kind=j['kind'], priority=j['priority'], pickup=None, target=spec['target'], exit=None,
                     tag=None, predecessor=tail['id'], anchor=prior['receipt']['task_id'], condition='previous',
                     origin=origin, first_goal=spec['target'], soc=soc_limits(self).work_reserve+cost, pinned=True)
        return dict(order=order, predecessor_grant=None, queued_after=first['request'],
                    chain_index=prior.get('chain_index', 0) + 1, prior_observed_ns=prior['received_ns'],
                    level=level, required=required)

    def chain_status(self, j, head):
        ticket = j['onboard']
        predecessor = ticket.get('queued_after')
        if not predecessor:
            return 'linked'
        if any(t['order']['request']==predecessor and t.get('withdrawn_ns')
               for t in head.get('prior_onboard', ())):
            return 'retired'
        prior = head.get('onboard')
        if (not prior or prior['order']['request'] != predecessor or not prior.get('receipt')
                or prior['receipt']['task_id'] != ticket['order']['anchor']):
            return 'unknown'
        if not prior.get('grant'):
            return 'waiting'
        if prior['grant'] != head.get('grant') or head.get('vehicle') != ticket['order']['vehicle']:
            return 'retired'
        if not ticket.get('predecessor_grant'):
            sent = self.acknowledged_parent(head, head['vehicle'])
            if not sent or sent['task_id'] != ticket['order']['anchor']:
                return 'unknown'
            ticket.update(predecessor_grant=prior['grant'], parent_wire_ns=sent.get('reply_ns') or sent['feedback_ns'])
            self.save(j, 'queued', '前单已按原车受理号获得路权，等待执行结束')
        return 'linked'

    def read_onboard(self, j, *, new=False):
        ticket = j['onboard']
        order = ticket['order']
        u = self.units[order['vehicle']]
        with u.serial:
            current = self.check_business_channel(u)
            require(order['map_id'] == self.mid and order['map'] == self.tokens[u.name], '待执行订单图版不符')
            if new:
                if order['condition'] not in POWER_CONDITIONS:
                    require(min(current['battery_level'], u.wire.call(1007)['battery_level']) >= ticket['required'],
                            '接续电量不足')
                # Commit identity before any write. A restart reconciles this
                # exact request via 1900. It never allocates a second request.
                ticket['intent_ns'] = time.perf_counter_ns()
                self.save(j, 'queued', '已准备车端业务单，等待独立接收回证')
                ticket['send_ns'] = time.perf_counter_ns()
                try:
                    u.wire.call(6900, {SUBMISSION: order})
                except Rejected:
                    j.pop('onboard')
                    j['business_refused'] = True
                    self.save(j, 'queued', '车端未接收，等待原调度路径')
                    return
                except (OSError, ValueError) as exc:
                    # Even a broken socket does not prove that the controller
                    # missed the order. Only read back this same request.
                    ticket['write_uncertain'] = str(exc)
                if u.wire.exchange and u.wire.exchange[:2] == (6900, u.wire.sequence):
                    _, ticket['sent_sequence'], ticket['output_ns'] = u.wire.exchange
            data = u.wire.call(1900)
            receipt = checked_receipt(data, ticket)
            require('sent_sequence' not in ticket or receipt['sequence'] == ticket['sent_sequence'],
                    '车端订单请求序号不符')
            if not ticket.get('receipt'):
                ticket.update(receipt=receipt, received_ns=time.perf_counter_ns(), reply_sequence=u.wire.sequence)
            ticket.update(session=self.run_id, verified_ns=time.perf_counter_ns())
            self.save(j, 'queued', '车辆已接单，等待执行条件')

    def amend_waiting(self, j, edit):
        """Retire the exact waiting document before making a validated edit visible."""
        if not pending_ticket(j):
            return False
        name = j['onboard']['order']['vehicle']
        self.withdraw_onboard(j, '排队变更，先撤回原业务内容', edit=edit)
        self.order_owners.pop(name, None)
        self.finish_waiting_edit(j, edit)
        return True

    def finish_waiting_edit(self, j, edit):
        # This edit had already passed the normal map, revision, permission
        # and operation checks before its intent was saved. After a crash
        # either this transaction is visible, or the intent is still pending.
        if 'change' in edit:
            self.apply_change(j, edit['change'])
        else:
            self.save(j, 'queued', '已核实原车撤回，按变更后优先级重新排队',
                      priority=edit['priority'], urgent=edit['urgent'])
        self.arrival.set()

    def withdraw_onboard(self, j, reason, *, cancel=False, edit=None):
        ticket = j['onboard']
        u = self.units[ticket['order']['vehicle']]
        with u.serial:
            self.check_business_channel(u)
            require(ticket.get('receipt') and not ticket.get('grant'), '未核清原车业务状态，禁止撤回')
            if not ticket.get('withdrawing'):
                ticket['withdrawing'] = dict(reason=reason, cancel=cancel, ns=time.perf_counter_ns(),
                                             edit=edit, before_spec=dict(j['spec']), before_priority=j['priority'])
                self.save(j, 'queued', '等待原车撤单回证，禁止发车')
            info = u.wire.call(1900)
            try:
                checked_receipt(info, ticket, 'withdrawn')
            except ValueError:
                proof = checked_receipt(info, ticket)
                request = dict(ticket['order'], withdrawn=True, task_id=proof['task_id'])
                try:
                    u.wire.call(6900, {SUBMISSION: request})
                except (OSError, ValueError):
                    # A positive 11900 for this withdrawal is still required.
                    pass
                info = u.wire.call(1900)
            checked_receipt(info, ticket, 'withdrawn')
        ticket.update(withdrawn_ns=time.perf_counter_ns(), reason=reason)
        j.setdefault('prior_onboard', []).append(j.pop('onboard'))

    def reconcile_onboard(self, jobs):
        """Freeze unknown admissions. Do not move, reselect or infer a lost receipt."""
        self.order_owners = {}
        for j in jobs:
            ticket = pending_ticket(j)
            if not ticket:
                continue
            name = ticket['order']['vehicle']
            self.order_owners.setdefault(name, j['id'])
            try:
                if ticket.get('withdrawing'):
                    action = ticket['withdrawing']
                    self.withdraw_onboard(j, action['reason'], cancel=action['cancel'])
                    self.order_owners.pop(name, None)
                    if action.get('edit'):
                        self.finish_waiting_edit(j, action['edit'])
                    elif action['cancel']:
                        self.save(j, 'cancelled', '原车确认撤回，未发运动许可', end=now())
                    else:
                        self.save(j, 'queued', '已核实原车撤单，重新比较可用车辆')
                elif not ticket.get('receipt') or ticket.get('session') != self.run_id:
                    self.read_onboard(j)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                # Quarantine only this business and vehicle. Do not let a
                # broken read stall independent vehicles or roll back power.
                self.waiting[j['id']] = '等待原车核对 ' + str(exc)

    def deliver_waiting(self, pending, available, jobs):
        if not workshop_enabled(self) or not self.cfg.get('business_orders'):
            return available
        by_id = {x['id']: x for x in jobs}
        active = {x['vehicle']: x for x in jobs if x.get('vehicle')}
        ready = {x['id'] for x in available}
        queues = {}
        # Preserve every committed order. For concurrent new submissions
        # to one busy vehicle, take explicit priority first, then CSV order.
        # The ordinary ready list still uses the full fleet policy.
        if sum(bool(pending_ticket(r) or r['spec'].get('robot') in active) for r in pending) > 1:
            pending = sorted(pending, key=lambda r: (
                (0, r['onboard'].get('chain_index', 0), 0) if pending_ticket(r)
                else (1, r['received_ns'], -r['priority'])
            ))
        indices = {r['id']: k for k, r in enumerate(pending)}
        for r in pending:
            if pending_ticket(r):
                queues.setdefault(r['onboard']['order']['vehicle'], []).append(r)
        self.order_owners = {n: q[0]['id'] for n, q in queues.items()}
        for j in pending:
            ticket = pending_ticket(j)
            if ticket:
                if ticket.get('withdrawing') or not ticket.get('receipt') or ticket.get('session') != self.run_id:
                    ready.discard(j['id'])
                    continue
                previous = ticket['order']['predecessor'] or ticket.get('charging_parent')
                if not previous:
                    previous = self.link_charge(j, active)
                    if not previous:
                        ready.discard(j['id'])
                        continue
                head = self.business_parent(previous, by_id)
                link = self.chain_status(j, head)
                if (ticket['order']['condition'] == 'previous_charge' and head['state'] == 'succeeded'
                        and head.get('grant') == ticket['predecessor_grant']):
                    link = self.charge_after_work(j, head, active, by_id)
                if link in ('unknown', 'waiting'):
                    ready.discard(j['id'])
                    continue
                # A rerouted, safely stopped or transferred parent may have
                # retired its original grant without becoming terminal.
                retired = link == 'retired' or head.get('grant') != ticket['predecessor_grant']
                if retired or head['state'] in ('failed','cancelled','rejected','succeeded'):
                    if head['state'] != 'succeeded' or retired or (
                        ticket['order']['condition'] == 'delivery' and head.get('successor') != j['id']
                    ):
                        try:
                            self.withdraw_onboard(j, '前序已终止或直接接续条件变化')
                        except (OSError, ValueError) as exc:
                            self.waiting[j['id']] = '等待原车撤单回证 ' + str(exc)
                            ready.discard(j['id'])
                            continue
                        self.save(j, 'queued', '已核实原车撤单，重新比较可用车辆')
                        name = ticket['order']['vehicle']
                        queues[name].remove(j)
                        if queues[name]:
                            self.order_owners[name] = queues[name][0]['id']
                        else:
                            self.order_owners.pop(name, None)
                    elif ticket.get('receipt') and ticket.get('session') == self.run_id:
                        continue
                ready.discard(j['id'])
                continue
            if (
                j['kind'] not in ('move', 'return', 'transport') or j.get('vehicle') or j.get('wire_sends')
                or any(j.get(k) for k in ('energy','yield_order','waiting_for','rotation_id','exchange',
                                          'retired','cycle_pallet','refill_for','business_refused','prior_onboard'))
                or j['spec'].get('additional') or j['spec'].get('work', {}).get('repeats', 1) != 1
                or j['id'] in self.material_holds or j.get('urgent')
            ):
                continue
            pinned = j['spec'].get('robot')
            parents = j.get('stock_after', [])
            if len(parents) == 1 and j['id'] not in ready:
                head = by_id.get(parents[0])
                condition = 'delivery'
                if not head or not head.get('vehicle') or pinned not in (None, head['vehicle']):
                    continue
            elif pinned in active:
                head = active[pinned]
                condition = 'charge' if head['kind'] == 'charge' and not head.get('power_off_ns') else 'previous'
                if head['kind'] not in ('move', 'return', 'transport', 'charge'):
                    continue
            elif pinned and pinned in self.energy_wait and j['id'] in ready:
                head, condition = None, 'charge'
            else:
                continue
            name = head['vehicle'] if head else pinned
            chain = queues.get(name, [])
            if (condition != 'charge' and head['received_ns'] > j['received_ns']) or len(chain) >= DEPTH:
                continue
            if chain and (condition != 'previous' or indices[chain[-1]['id']] >= indices[j['id']]):
                continue
            try:
                ticket = self.chain_offer(j, chain[-1]) if chain else self.business_offer(j, head, condition)
                if not ticket:
                    continue
                j['onboard'] = ticket
                self.read_onboard(j, new=True)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                if j.get('onboard', {}).get('intent_ns'):
                    self.waiting[j['id']] = '请核对原车接单结果 ' + str(exc)
                    self.save(j, 'queued', '接单结果未核实，仅按原号查询')
                else:
                    j.pop('onboard', None)
                    continue
            if j.get('onboard'):
                queues.setdefault(name, []).append(j)
                self.order_owners.setdefault(name, j['id'])
                ready.discard(j['id'])
        return [j for j in available if j['id'] in ready]

    def bind_business_motion(self, j, segments):
        ticket = pending_ticket(j)
        if not ticket:
            return
        order = ticket['order']
        require(
            ticket.get('receipt') and ticket.get('session') == self.run_id and not ticket.get('withdrawing')
            and j['id'] == order['job'] and j['vehicle'] == order['vehicle']
            and j['map_id'] == order['map_id'] == self.mid
            and j['kind'] == order['kind'] and j['priority'] == order['priority']
            and order['map'] == self.tokens[j['vehicle']]
            and j['spec'].get('pickup') == order['pickup'] and j['spec']['target'] == order['target']
            and j['spec'].get('exit') == order['exit']
            and (not order['tag'] or j.get('stock_moves') == [[order['pickup'], order['target'], order['tag']]])
            and j['leg'] == 0 and segments[0]['source_id'] == order['origin']
            and segments[-1]['id'] == order['first_goal'],
            '车端接收的业务、起点、首段或当前许可不一致',
        )
        predecessor = order['predecessor'] or ticket.get('charging_parent')
        require(predecessor and ticket.get('predecessor_grant'), '尚未核实本车实际前序任务')
        before = j.get('_cleared') or self.business_parent(predecessor)
        require(before.get('id') == predecessor and before.get('grant') == ticket['predecessor_grant']
                and before.get('complete_ns') and before.get('vehicle') == j['vehicle']
                and before.get('map_id') == self.mid and (before.get('state') == 'succeeded' or j.get('_cleared')),
                '前单未确认完成，禁止发出待执行业务')
        completed = before['complete_ns']
        if order['condition'] == 'previous_charge':
            require(order['pinned'] and ticket.get('charging_parent') and ticket.get('charge_grant'),
                    '前单结束后尚无本车补能许可')
            charge = self.business_parent(ticket['charging_parent'])
            sent = self.acknowledged_parent(charge, j['vehicle'])
            require(charge.get('grant') == ticket['charge_grant'] and charge['state'] == 'succeeded'
                    and self.follows_work(order, before, charge)
                    and sent and sent['task_id'] == ticket.get('charge_anchor')
                    and completed <= ticket['charge_observed_ns'] <= charge['complete_ns'],
                    '前单后的本车补能未核实')
            ticket['completed_charge_ns'] = charge['complete_ns']
            before = charge
        if before.get('kind') == 'charge':
            require(before.get('power_rise_ns') and before.get('power_off_ns') and before.get('charge_exit_ns')
                    and before['charged_soc'] >= soc_limits(self).target and before['power_rise_ns'] < before['power_off_ns']
                    <= before['charge_exit_ns'] <= before['complete_ns'], '插充尚未完成停供、脱桩和回位')
        if order['condition'] == 'delivery':
            require(j.get('from_clearance', {}).get('grant') == before['grant']
                    and before.get('custody', {}).get('tag') == order['tag']
                    and before['custody'].get('cleared_ns') and before['custody']['holder'] == order['pickup'],
                    '未核清原托盘与卸货出口')
        ticket.update(grant=j['grant'], completed_prior_ns=completed,
                      bound_ns=time.perf_counter_ns())
        segments[0]['task_id'] = ticket['receipt']['task_id']

    def check_business_release(self, j, u):
        ticket = j.get('onboard')
        if not ticket or ticket.get('grant') != j['grant'] or j['leg'] != 0:
            return
        require(workshop_enabled(self) and self.cfg.get('business_orders') and capable(u.info)
                and ticket['order']['vehicle'] == u.name and ticket['order']['job'] == j['id']
                and ticket['receipt']['task_id'] == j['segments'][0]['task_id'],
                '当前车辆的业务受理记录或任务段号不符')
        checked_receipt(u.wire.call(1900), ticket)
