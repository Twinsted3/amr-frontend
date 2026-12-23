"""Order-independent vacancy planning on the approved directed road graph."""
from heapq import heappop, heappush
from itertools import count
import time

from field.robokit_orders import EMPTY


def vacancy_search(site, case, by_id, idle, areas, budget=0.048):
    """Find a safe serial completion, including multiple blockers or all bays full.

    Each state retains a real, stationary position for every participant. Only a
    verified vacant pause bay or that vehicle's own home is a temporary goal.
    """
    names = tuple(case['members'])
    if not all(n in idle and site.supports('yield', n) and n not in site.cycle_next for n in names):
        return None, '必须先确认环内车辆均已停稳、空载且有路权'
    jobs = {n: by_id[case['jobs'][n]] for n in names}
    if not all(
        j['state'] == 'queued'
        and j['kind'] in EMPTY
        and not j.get('yield_order')
        and j['spec'].get('robot') == n
        and len(j['goals']) == 1
        for n, j in jobs.items()
    ):
        return None, '等待环含在车段或未核实业务，保留原授权'
    initial = tuple(idle[n]['current_station'] for n in names)
    goals = tuple(jobs[n]['goals'][0] for n in names)
    if len(set(goals)) < len(goals) or any(s not in site.roads().transit for s in initial):
        return None, '目的车位重复或不是普通核准站，禁止占位'
    policy = site.cfg.get('zoning') or {}
    stable = {k: v for k, v in areas.items() if k not in names}
    park = {k: site.park_area(k) for k in set(initial + goals)}
    bays = []
    for n in names:
        options = [
            p
            for p in site.cfg.get('yield_stations', ())
            if p in site.roads().transit and p not in goals and site.workshop_match(n, p)
        ]
        home = policy.get('homes', {}).get(n)
        if home and home not in goals:
            options.append(home)
        valid = []
        for p in options:
            if p not in park:
                park[p] = site.park_area(p)
            if not site.blocking(n, park[p], stable):
                valid.append(p)
        bays.append(valid)
    if not any(bays):
        return None, '暂停位及本车初始位均不可用，未授权进入'
    tick = time.perf_counter()
    serial = count()
    q = [(0, 0, next(serial), initial, tuple(0.0 for n in names), ())]
    visited = {}
    best = None
    while q and len(visited) < 220:
        if time.perf_counter() - tick >= budget:
            break
        _, elapsed, _, positions, spent, actions = heappop(q)
        if positions == goals:
            best = actions
            break
        if visited.get(positions, float('inf')) <= elapsed:
            continue
        visited[positions] = elapsed
        current = {**stable, **{n: park[s] for n, s in zip(names, positions)}}
        for i, n in enumerate(names):
            s = positions[i]
            if s == goals[i]:
                continue
            options = [goals[i]]
            if s == initial[i]:
                options.extend(bays[i])
            for target in options:
                if target in positions or site.blocking(n, park[target], current):
                    continue
                try:
                    legs, mask, length = site.route(s, [target])
                except ValueError:
                    continue
                if site.blocking(n, mask, current):
                    if not site.supports('detour', n) or not site.cfg.get('reroute', True):
                        continue
                    alt = site.roads().alternative(s, target, site.routing_exclusions(n, current), n)
                    if not alt or site.blocking(n, alt[1], current):
                        continue
                    legs, mask, length = alt
                charge = spent[i] + length * max(0.0005, site.performance[n].get('empty_soc_per_m', 0.0005))
                if idle[n]['battery_level'] < 0.2 + charge:
                    continue
                following = positions[:i] + (target,) + positions[i + 1 :]
                cost = elapsed + length / site.performance[n]['empty_speed_mps']
                # Goal-first expansion obtains a full safe plan before improving it.
                left = sum(a != b for a, b in zip(following, goals))
                score = (left, cost, -jobs[n]['priority'])
                step = dict(
                    vehicle=n,
                    start=s,
                    target=target,
                    edges=legs[0],
                    total_debit=charge,
                    temporary=target != goals[i],
                    elapsed_s=round(cost, 4),
                )
                heappush(
                    q,
                    (
                        score,
                        cost,
                        next(serial),
                        following,
                        spent[:i] + (charge,) + spent[i + 1 :],
                        actions + (step,),
                    ),
                )
    if best:
        return list(best), '已核起终车位、逐步腾位、绕行、能量和全部原任务的恢复顺序'
    return None, '当前未找到可复核的完整清场方案，保留原车位和任务'
