"""Bounded assignment for a same-priority window without a ROS or numerical runtime."""
from math import isfinite


def _feasible(rows, cap):
    owners = {}

    def take(index, seen):
        for vehicle, cost in rows[index]:
            if cost > cap:
                break
            if vehicle in seen:
                continue
            seen.add(vehicle)
            if vehicle not in owners or take(owners[vehicle], seen):
                owners[vehicle] = index
                return True
        return False

    for i in range(len(rows)):
        take(i, set())
    return sorted(owners.values())


def assign_finish(rows):
    """Prefer older assignable rows, minimize latest finish, then sum for that set.

    Keys are caller-owned task/vehicle IDs. Absence of a bid forbids the pairing.
    Never a motion grant. The caller still arbitrates each route and resource.
    """
    if len(rows) > 32:
        raise ValueError('assignment window exceeds 32')
    tasks = list(rows)
    bids = [sorted(rows[j].items(), key=lambda x: (x[1], x[0])) for j in tasks]
    if any(
        type(x) not in (int, float) or x < 0 or not isfinite(x) for row in rows.values() for x in row.values()
    ):
        raise ValueError('finish estimates must be finite and nonnegative')
    subset = _feasible(bids, float('inf'))
    if not subset:
        return {}, {}
    work = [bids[i] for i in subset]
    values = sorted({x for row in work for _, x in row})
    lo, hi = 0, len(values) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if len(_feasible(work, values[mid])) == len(subset):
            hi = mid
        else:
            lo = mid + 1
    cap = values[lo]
    # Rectangular shortest augmenting path with dual prices. Forbidden
    # edges stay infinite, never use a penalty in place of a hard constraint.
    machines = sorted({name for line in work for name, x in line if x <= cap})
    n, m = len(work), len(machines)
    row_price = [0.0] * (n + 1)
    col_price = [0.0] * (m + 1)
    owner = [0] * (m + 1)
    source = [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0] = i
        column = 0
        best = [float('inf')] * (m + 1)
        used = set()
        while owner[column]:
            used.add(column)
            index = owner[column]
            row = rows[tasks[subset[index - 1]]]
            increment = float('inf')
            for j, vehicle in enumerate(machines, 1):
                if j in used:
                    continue
                value = row.get(vehicle, float('inf'))
                if value <= cap:
                    slack = value - row_price[index] - col_price[j]
                    if slack < best[j]:
                        best[j] = slack
                        source[j] = column
                if best[j] < increment:
                    increment = best[j]
                    upcoming = j
            if not isfinite(increment):
                raise ValueError('no feasible augmenting path')
            for j in range(m + 1):
                if j in used:
                    row_price[owner[j]] += increment
                    col_price[j] -= increment
                else:
                    best[j] -= increment
            column = upcoming
        while column:
            owner[column] = owner[source[column]]
            column = source[column]
    result = {tasks[subset[value - 1]]: machines[j - 1] for j, value in enumerate(owner) if j and value}
    seconds = [rows[k][v] for k, v in result.items()]
    return result, dict(
        size=len(result), max_s=round(max(seconds), 4), mean_s=round(sum(seconds) / len(result), 4)
    )
