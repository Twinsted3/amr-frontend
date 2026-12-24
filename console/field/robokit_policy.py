"""Reuse the ROS-free scheduling policy while keeping motion permissions separate."""
from collections import Counter
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import time

# The CLI validates a profile before it imports the dispatcher.
ROOT = str(Path(__file__).resolve().parents[2])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from dispatch_core.scheduling_policy import (
    DEFAULT_POLICY,
    components,
    priority,
    update_weights,
    validate_policy,
    validate_vehicle_performance,
)
from field.robokit_deployment import soc_limits
from field.robokit_cargo import phases, selected_vehicle
from field.robokit_evidence import require
from field.robokit_orders import timestamp

SETTINGS = {'mode', 'weights', 'normal_wait_s'}
MODE_NAMES = {'classic': '原距离与电量', 'distance': '最短距离', 'balanced': '固定权重', 'adaptive': '动态权重'}


def checked_policy(settings):
    require(isinstance(settings, dict) and not settings.keys() - SETTINGS, '调度策略字段无效')
    cfg = {**DEFAULT_POLICY, **settings}
    mode = cfg['mode']
    checked = validate_policy({**cfg, 'mode': 'distance' if mode == 'classic' else mode})
    checked['mode'] = mode
    return checked


def scoring_profile(row):
    profile = validate_vehicle_performance(row.get('performance', {}))
    return {**DEFAULT_POLICY, **profile}


def business_rank(j, now, policy, soc=None):
    tier, why = priority(
        SimpleNamespace(kind=j['kind'], created=j['created'], priority=j['priority']), now, policy, soc
    )
    # Explicit returns are real orders, even if idle repositioning may be postponed.
    if tier == 5 and now - j['created'] >= 2 * policy['normal_wait_s']:
        tier, why = 1, '返程已超过等待上限'
    if j.get('energy') or j.get('yield_order'):
        return (0, soc if soc is not None else 1, j['created']), '低电或解锁任务'
    if j.get('urgent') and tier == 2:
        return (tier, 0, j['created']), '紧急插队'
    return (tier, 1, j['created']), why


def forced_plug_groups(routes):
    """Find independent sets of low-charge cars with exactly one way to use distinct plugs."""
    users = {}
    choices = {}
    for name, paths in routes.items():
        choices[name] = {p[2] for p in paths}
        for plug in choices[name]:
            users.setdefault(plug, set()).add(name)

    seen = set()
    for first in choices:
        if first in seen:
            continue
        group = {first}
        plugs = set()
        todo = [first]
        while todo:
            for plug in choices[todo.pop()] - plugs:
                plugs.add(plug)
                todo.extend(users[plug] - group)
                group.update(users[plug])
        seen.update(group)
        if len(group) < 3 or len(group) != len(plugs):
            continue

        # Every full matching has to give a car its only remaining plug.
        # Stop on a tie or shortage. Never use the partial result.
        pending = {name: choices[name].copy() for name in group}
        forced = [name for name in group if len(pending[name]) == 1]
        owners = {}
        while forced:
            car = forced.pop()
            left = pending.pop(car)
            if not left:
                break
            plug, = left
            owners[plug] = car
            for other in users[plug]:
                if other not in pending:
                    continue
                pending[other].discard(plug)
                if len(pending[other]) == 1:
                    forced.append(other)
        if len(owners) == len(group):
            yield owners


class Selection:
    def load_policy(self, cfg, dispatch):
        self.performance = {r['id']: scoring_profile(r) for r in cfg['vehicles'] + cfg.get('reserve', [])}
        initial = cfg.get('dispatch_policy', {} if cfg['mode'] == 'loopback' or getattr(cfg, 'scope', None) == 'workshop' else {'mode': 'classic'})
        checked_policy(initial)
        with dispatch.lock:
            saved = dispatch.state().get('rk_policy', {})
        self.policy = checked_policy(saved.get('settings', initial))
        self.policy_revision = saved.get('revision', 1)
        require(type(self.policy_revision) is int and self.policy_revision >= 1, '策略修订无效')
        self.weights, self.basis = update_weights(self.policy, None, 0, 0)
        self.last_weights = 0.0
        self.reasons = {}
        self.claims = Counter()
        self.priority_text = {}
        self.energy_booking = {}

    def policy_view(self):
        return dict(
            revision=self.policy_revision,
            settings={k: self.policy[k] for k in SETTINGS},
            effective=self.weights,
            basis=self.basis,
            editable=not getattr(self, 'scope', None) and all(self.supports('priority_change', n) for n in self.roster) and self.motion,
        )

    def change_policy(self, body):
        require(
            self.can_run()
            and self.policy_view()['editable']
            and body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == self.mid
            and type(body.get('revision')) is int
            and body['revision'] == self.policy_revision,
            '策略修订、权限或地图已变化',
        )
        updates = body.get('settings')
        require(isinstance(updates, dict) and updates and updates.keys() <= SETTINGS, '策略参数无效')
        next_policy = checked_policy({**{k: self.policy[k] for k in SETTINGS}, **updates})
        new = dict(revision=self.policy_revision + 1, settings={k: next_policy[k] for k in SETTINGS})
        with self.dispatch.lock, self.db:
            state = self.dispatch.state()
            state['rk_policy'] = new
            self.dispatch.store_state(state)
            self.db.execute(
                'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
                (timestamp(), '*', '', 'policy', json.dumps(new, ensure_ascii=False)),
            )
        self.policy = next_policy
        self.policy_revision = new['revision']
        self.weights, self.basis = update_weights(self.policy, None, 0, 0)
        self.last_weights = 0.0
        self.arrival.set()
        return dict(policy=self.policy_view(), detail='已更新待派任务的调度策略，既有授权保持不变')

    def prepare_selection(self, pending, jobs, idle):
        self.claims = Counter(selected_vehicle(j) for j in pending if selected_vehicle(j))
        self.priority_text = {}
        self.reasons = {}
        if time.monotonic() - self.last_weights >= 1.0:
            waiting = len(self.conflicts) + sum(j['state'] == 'holding' for j in jobs)
            low = sum(p['battery_level'] < self.policy['target_soc'] for p in idle.values())
            self.weights, self.basis = update_weights(
                self.policy,
                self.weights,
                low / max(1, len(idle)),
                min(1.0, waiting / max(1, len(self.units))),
            )
            if self.policy['mode'] == 'classic':
                self.basis = ['原距离与电量代价，使用现行硬约束']
            self.last_weights = time.monotonic()
        self.rank_pending(pending, idle)

    def rank_pending(self, pending, idle):
        now = time.time()

        def key(j):
            selected = self.energy_booking.get(j['id']) or selected_vehicle(j)
            soc = idle.get(selected, {}).get('battery_level')
            rank, why = business_rank(j, now, self.policy, soc)
            if j['id'] in self.energy_booking:
                rank, why = (0, soc, j['created']), '低电车承接可达的补能任务'
            self.priority_text[j['id']] = why
            return rank

        pending.sort(key=key)

    def projected(self, name, j, legs, distance, offset=0):
        profile = self.performance[name]
        loaded = 0.0
        work = 0
        if j['kind'] == 'transport':
            stages = phases(j)
            for k, leg in enumerate(legs, offset):
                if stages[k] in ('travel', 'dropoff'):
                    loaded += sum(self.roads().edges[a, b]['length'] for a, b in leg)
                if stages[k] in ('pickup', 'dropoff'):
                    work += 1
        empty = max(0.0, distance - loaded)
        # Never use a tuned value to lower the existing hard departure requirement.
        use = empty * max(0.0005, profile.get('empty_soc_per_m', 0.0005)) + loaded * max(
            0.0005, profile.get('loaded_soc_per_m', 0.0005)
        )
        return empty, loaded, use, work

    def bid(self, j, name, distance, metrics, soc, gate):
        mode = self.policy['mode']
        empty, loaded, debit, work = metrics
        queue = 0 if selected_vehicle(j) else self.claims[name]
        estimate = self.performance[name]
        cost = components(
            estimate, empty, loaded, (int(gate) + min(queue, 3)) * estimate['occupied_wait_s'], soc - debit
        )
        cost['travel'] += work * estimate['handling_s']
        for step in j.get('dock_steps', ()):
            if step.get('service_s') is not None:
                cost['travel'] += step['service_s'] - estimate['handling_s']
        if mode == 'classic':
            score = distance + 10 * (1 - soc)
        elif mode == 'distance':
            score = distance
        else:
            score = sum(value * self.weights[key] for key, value in cost.items())
        if j['kind'] == 'charge' and mode != 'classic':
            # A charging destination supplies energy. Avoid penalising an empty battery twice.
            score = distance + soc * estimate['battery_penalty_s']
        return dict(
            robot=name,
            score=round(score, 6),
            cost_s={k: round(x, 4) for k, x in cost.items()},
            distance_m=round(distance, 3),
            empty_m=round(empty, 3),
            loaded_m=round(loaded, 3),
            predicted_soc=round(soc - debit, 5),
            waiting_line=gate,
            queue=queue,
        )

    def paired_costs(self, second, best, option, parallel, metrics, idle):
        """Quote both trucks. A serial estimate is a comparison, never a road grant."""
        other = option[1]
        start = idle[other]['current_station']
        try:
            later, _, distance = self.route(start, second['goals'])
        except ValueError:
            return None
        base = self.projected(other, second, later, distance)
        soc = idle[other]['battery_level']
        if soc < soc_limits(self).work_reserve + base[2]:
            return None
        # The first choice already failed to leave a parallel path. Price one queue wait
        # plus the shortest route after clearance. Energy is charged to each vehicle once.
        serial = best[0] + self.bid(second, other, distance, base, soc, True)['score']
        paired = (
            option[0]
            + self.bid(second, best[1], parallel[2], metrics, idle[best[1]]['battery_level'], False)['score']
        )
        if paired >= serial:
            return None
        return dict(serial_score=round(serial, 6), parallel_score=round(paired, 6))

    def protect_next_move(self, current, best, offers, following, idle, areas):
        # This is a tie-break, not a second grant. The next job still goes through full arbitration.
        if best[5] or any(o[3][-1][-1][1] != best[3][-1][-1][1] for o in offers):
            return best, None
        others = {o[1] for o in offers}
        for second in following:
            if second['kind'] != 'move' or second.get('retired'):
                continue
            goal = second['goals'][0]
            possible = self.reachable_sources(goal)
            selected = selected_vehicle(second)
            peers = [
                n
                for n in idle
                if idle[n]['current_station'] in possible
                and idle[n]['current_station'] != goal
                and (not selected or n == selected)
                and n not in self.cycle_next
                and not self.qualified(n, second['spec'])
            ]
            if not others.intersection(peers) or len(peers) > 8:
                continue
            started = time.perf_counter_ns()
            for option in sorted(offers, key=lambda row: row[0]):
                score, owner, _, _, claim, _, _ = option
                extended = score > best[0] + self.performance[owner]['occupied_wait_s']
                if extended and not (
                    len(offers) == 2
                    and set(peers) == others
                    and owner != best[1]
                    and not current.get('urgent')
                    and current['priority'] == second['priority']
                ):
                    break
                trial = {**areas, owner: claim}
                for name in peers:
                    if name == owner:
                        continue
                    start = idle[name]['current_station']
                    if self.supports('detour', name) and self.cfg.get('reroute', True):
                        route = self.roads().alternative(
                            start, goal, self.routing_exclusions(name, trial), name
                        )
                    else:
                        try:
                            route = self.route(start, [goal])
                        except ValueError:
                            continue
                    if not route:
                        continue
                    legs, cells, cost = route
                    metrics = self.projected(name, second, legs, cost)
                    if self.blocking(name, cells, trial) or idle[name]['battery_level'] < soc_limits(self).work_reserve + metrics[2]:
                        continue
                    comparison = {}
                    if extended:
                        comparison = self.paired_costs(second, best, option, route, metrics, idle)
                        if not comparison:
                            continue
                    self.projected_pairs.setdefault(second['id'], started)
                    if owner == best[1]:
                        return best, None
                    return option, dict(
                        job=second['id'],
                        possible_vehicle=name,
                        previous=best[1],
                        preview_ns=started,
                        **comparison
                    )
            return best, None
        return best, None

    def joint_plug_choices(self, candidates, claims, limited):
        """Keep the original low-SOC assignments unless a full trial also serves more vehicles."""
        preview = self.preview_plug_groups(candidates, claims)
        if not preview:
            return {}

        def assign(picks):
            # Only the low-charge prefix can participate. Manual bookings disable this preview.
            trial = dict(claims)
            used = set()
            result = {}
            for _, _, name, _, need, _, initial in candidates:
                if need != 'low':
                    continue
                choices = [
                    opt for opt in initial
                    if opt[2] not in used and not self.blocking(name, opt[4], trial)
                ]
                if not choices:
                    continue
                if name in picks:
                    selected, _ = picks[name]
                    if selected not in choices:
                        return {}
                else:
                    selected, _ = self.select_plug(name, choices, trial, limited)
                trial[name] = selected[4]
                result[name] = selected[2]
                used.add(selected[2])
            return result

        # Independent plug groups can still intersect in a traffic zone or on an approach.
        proposed = assign(preview)
        if not preview.keys() <= proposed.keys():
            return {}
        baseline = assign({})
        if not baseline.keys() < proposed.keys():
            return {}
        if any(proposed[n] != plug for n, plug in baseline.items() if n not in preview):
            return {}
        return preview

    def preview_plug_groups(self, candidates, claims):
        """Suggest a joint choice only if every member can return within one shared wait budget."""
        routes = {name: paths for _, _, name, _, need, _, paths in candidates if need == 'low' and paths}
        result = {}
        for owners in forced_plug_groups(routes):
            proposed = {name: plug for plug, name in owners.items()}
            preview = {}
            trial = dict(claims)
            extra_s = 0.0
            # Visit in the same SOC order as dispatch. A preview does not reserve space.
            for name, choices in routes.items():
                if name not in proposed:
                    continue
                best = min(choices)
                option = min(c for c in choices if c[2] == proposed[name])
                cost, displaced, _, out, area = option
                profile = self.performance[name]
                extra_s += (cost - best[0]) / profile['empty_speed_mps']
                if (
                    displaced
                    or best[1]
                    or out != best[3]
                    or extra_s > profile['occupied_wait_s']
                    or self.blocking(name, area, trial)
                ):
                    break
                trial[name] = area
                alternative = None
                if option[2] != best[2]:
                    alternative = dict(
                        plug=best[2], vehicle=owners[best[2]], extra_m=cost - best[0],
                        allowance_m=profile['empty_speed_mps'] * profile['occupied_wait_s'],
                        group_size=len(owners),
                    )
                preview[name] = option, alternative
            else:
                result.update(preview)
        return result

    def select_plug(self, name, choices, claims, limited):
        """Keep low-SOC precedence. Preview a second car, never grant it a route here."""
        best = min(choices)
        cost, displaced, shared, start, _ = best
        waiting = limited.get(shared)
        if not waiting or displaced:
            return best, None
        profile = self.performance[name]
        budget = profile['empty_speed_mps'] * profile['occupied_wait_s']
        for option in sorted(choices):
            distance, _, plug, out, area = option
            if distance - cost > budget:
                break
            # Do not take someone else's sole plug or move the idle return station.
            if plug in limited or out != start:
                continue
            trial = {**claims, name: area}
            for other, routes in waiting:
                if other == name:
                    continue
                if any(not self.blocking(other, route[4], trial) for route in routes):
                    return option, dict(
                        plug=shared, vehicle=other, extra_m=distance - cost, allowance_m=budget
                    )
        return best, None

    def record_selection(self, j, name, bids, refusals):
        mode = self.policy['mode']
        ordered = sorted(bids, key=lambda x: x['score'])
        chosen = next(b for b in ordered if b['robot'] == name)
        rank = self.priority_text[j['id']]
        reason = rank + ' · ' + MODE_NAMES[mode] + ' · ' + name + ' 预计 ' + str(chosen['distance_m']) + ' m'
        if 'finish_s' in chosen:
            reason+=f" · 预计 {chosen['finish_s']:.1f} 秒完工"
        alternative = j.get('energy', {}).get('alternative')
        if alternative:
            reason += f" · 选 {j['goals'][0]}，往返多 {alternative['extra_m']:.2f} m，"
            if 'group_size' in alternative:
                reason += (
                    f"{alternative['group_size']} 车协同选桩，为 {alternative['vehicle']} 留出 {alternative['plug']}"
                )
            else:
                reason += f"避开 {alternative['vehicle']} 唯一可用桩 {alternative['plug']}"
        proposal = dict(
            revision=self.policy_revision,
            mode=mode,
            reason=reason,
            weights=self.weights,
            basis=self.basis,
            rank=rank,
            at_ns=time.perf_counter_ns(),
            eligible=len(bids),
            chosen=chosen,
            alternatives=[b for b in ordered if b['robot'] != name][:4],
            excluded=dict(refusals),
        )
        if j.get('selection'):
            j.setdefault('earlier_selections', []).append(j['selection'])
        j['selection'] = proposal
