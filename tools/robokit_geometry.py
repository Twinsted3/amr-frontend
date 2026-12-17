"""Independent continuous closest-approach check on the fixture's measured pose samples.
No import from route generation, server, protocol codec or controller code.
"""
from collections import defaultdict
import argparse
import json
import math
from pathlib import Path


def pose_at(a, b, stamp):
    dt = b[0] - a[0]
    u = (stamp - a[0]) / dt if dt else 0.0
    return (a[1] + u * (b[1] - a[1]), a[2] + u * (b[2] - a[2]))


def closest(a, b):
    """Two ordered series of (ns,x,y), interpolated over actual shared time."""
    i = j = 0
    minimum = math.inf
    first = None
    checks = 0
    while i < len(a) - 1 and j < len(b) - 1:
        left = max(a[i][0], b[j][0])
        right = min(a[i + 1][0], b[j + 1][0])
        if left <= right:
            x, y = pose_at(a[i], a[i + 1], left)
            u, v = pose_at(b[j], b[j + 1], left)
            rx, ry = x - u, y - v
            x, y = pose_at(a[i], a[i + 1], right)
            u, v = pose_at(b[j], b[j + 1], right)
            dx, dy = x - u - rx, y - v - ry
            divisor = dx * dx + dy * dy
            t = min(1, max(0, -(rx * dx + ry * dy) / divisor)) if divisor else 0.0
            distance = math.hypot(rx + t * dx, ry + t * dy)
            checks += 1
            if distance < minimum:
                minimum = distance
                first = left + round(t * (right - left))
        one, two = a[i + 1][0], b[j + 1][0]
        if one <= two:
            i += 1
        if two <= one:
            j += 1
    return minimum, first, checks


def review(folder, required=4.8, *, resumed=()):
    observed = defaultdict(list)
    localized = {}
    first = None
    last = None
    axes = {}
    measurements = 0
    roster = json.loads((folder / 'config.json').read_text(encoding='utf8'))['vehicles']
    if any(json.loads((d / 'config.json').read_text(encoding='utf8'))['vehicles'] != roster for d in resumed):
        raise ValueError('changed vehicles after restart')
    for file in (p for d in (folder, *resumed) for p in sorted(d.glob('motion*.jsonl'))):
        with file.open(encoding='utf8') as fp:
            for raw in fp:
                r = json.loads(raw)
                event = r['event']
                name = r['vehicle']
                stamp = r['ns']
                if event == 'rpc-2002' and r['station']:
                    localized[name] = stamp
                if event == 'accepted':
                    first = stamp if first is None else min(first, stamp)
                if event == 'completed':
                    last = max(last or stamp, stamp)
                x, y = r['position'][:2]
                if not all(math.isfinite(q) for q in (x, y)):
                    raise ValueError('invalid pose sample')
                observed[name].append((stamp, x, y))
                measurements += 1
    count = len(roster)
    if not first or not last or first >= last or len(observed) != count or set(localized) != set(observed):
        raise ValueError('need complete controller poses, localization and a completed motion')
    if max(localized.values()) > first:
        raise ValueError('location was changed while the workload was active')
    traces = {}
    max_distance = max_seconds = 0.0
    for name, rows in observed.items():
        ordered = sorted(r for r in rows if r[0] >= localized[name])
        trace = []
        for r in ordered:
            if trace and r[0] == trace[-1][0]:
                if r != trace[-1]:
                    raise ValueError('pose jump with no time separation')
                continue
            if trace:
                displacement = math.dist(trace[-1][1:], r[1:])
                if displacement > 1e-5:
                    max_distance = max(max_distance, displacement)
                    max_seconds = max(max_seconds, (r[0] - trace[-1][0]) / 1e9)
            trace.append(r)
        if trace[-1][0] < last:
            trace.append((last, *trace[-1][1:]))
        traces[name] = trace
        axes[name] = [
            min(row[1] for row in trace),
            max(row[1] for row in trace),
            min(row[2] for row in trace),
            max(row[2] for row in trace),
        ]
    minimum = math.inf
    pair = []
    first_ns = None
    checks = skipped = 0
    violations = []
    for a, one in traces.items():
        for b, two in traces.items():
            if b <= a:
                continue
            p, q = axes[a], axes[b]
            gap = math.hypot(max(p[0] - q[1], q[0] - p[1], 0), max(p[2] - q[3], q[2] - p[3], 0))
            if gap >= max(required, minimum):
                skipped += 1
                continue
            distance, stamp, n = closest(one, two)
            checks += n
            if distance < minimum:
                minimum = distance
                pair = [a, b]
                first_ns = stamp
            if distance < required:
                violations.append(dict(vehicles=[a, b], distance_m=distance, at_ns=stamp))
    return dict(
        vehicles=count,
        measured_rows=measurements,
        begin_ns=first,
        end_ns=last,
        radius_m=required / 2,
        minimum_m=minimum if pair else None,
        nearest_pair=pair,
        closest_ns=first_ns,
        tested_intervals=checks,
        pruned_pairs=skipped,
        violations=violations,
        largest_increment_m=max_distance,
        longest_moving_gap_s=max_seconds,
        model='linearly interpolated centers and conservative discs, stationary extension after last sample',
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    result = review(args.folder)
    print(json.dumps(result, indent=2))
    if result['violations']:
        raise SystemExit(1)
