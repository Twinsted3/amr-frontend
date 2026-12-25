"""Reconstruct physical occupancy solely from the independent TCP appliances and input SMAP.

Run on a stopped workshop instance. No scheduler, server library or SQLite data is consulted.
"""
import argparse
from collections import Counter, defaultdict
from bisect import bisect_right
import math
from pathlib import Path
import json
from robokit_coil_audit import read, records, stats


STEP_NS = 50_000_000
WIDTH = 0.58
FRONT = 0.28


def point(row):
    return row['pos']['x'], row['pos']['y']


def sample(a, b, t):
    x, y, w = a['position']
    f = (t - a['ns']) / (b['ns'] - a['ns']) if b and b['ns'] > a['ns'] else 0
    if f:
        xx, yy, ww = b['position']
        x += f * (xx - x)
        y += f * (yy - y)
        w += f * math.remainder(ww - w, math.tau)
    return x, y, w, a.get('vx', 0), 1.75 if a.get('cargo') else 1.62


def envelope(p):
    x, y, yaw, v, rear = p
    cs, sn = math.cos(yaw), math.sin(yaw)
    half = (rear + FRONT) / 2
    offset = FRONT - half
    return x + cs * offset, y + sn * offset, cs, sn, half


def separation(p, q):
    # Separating axis test for oriented fork/load-inclusive bodies.
    x, y, c, s, h = envelope(p)
    u, v, a, b, k = envelope(q)
    dx, dy = u - x, v - y
    dot, det = abs(a * c + b * s), abs(a * s - b * c)
    return max(
        abs(dx * c + dy * s) - h - k * dot - WIDTH * det,
        abs(dx * a + dy * b) - k - h * dot - WIDTH * det,
        abs(dx * s - dy * c) - WIDTH * (1 + dot) - k * det,
        abs(dx * b - dy * a) - WIDTH * (1 + dot) - h * det,
    )


def spacing(p, q):
    """Gap on a common straight in the travel direction. Parallel lanes are lateral clearance."""
    x, y, yaw, v, rear = p
    u, w, other, speed, back = q
    if v <= 0.01 or speed <= 0.01:
        return
    delta = abs(math.remainder(other - yaw, math.tau))
    along = (u - x) * math.cos(yaw) + (w - y) * math.sin(yaw)
    across = abs((u - x) * math.sin(yaw) - (w - y) * math.cos(yaw))
    if across <= 1.3 and delta < 0.055:
        ahead = back if along >= 0 else rear
        # Include projection of lateral corners onto the reference axis.
        return 'follow', abs(along) - FRONT - ahead - WIDTH * abs(math.sin(delta))
    if delta > math.pi - 0.055:
        if across <= 1.3 and along >= 0:
            return 'opposed', along - 2 * FRONT - WIDTH * abs(math.sin(delta))
        if 1.3 < across <= 3.1 and abs(along) < 2.0:
            return 'pass', across - 2 * WIDTH - max(rear, back) * abs(math.sin(delta))


def traces(root):
    series = defaultdict(list)
    types = Counter()
    for r in records(root.glob('run-*/motion-*.jsonl')):
        if not r['map'] or r['event'] in ('rpc-2022', 'rpc-4010'):
            continue
        seq = series[r['vehicle']]
        if not seq and r['event'] not in ('rpc-2002', 'boot-restored'):
            continue
        seq.append(r)
        types[r['event']] += 1
    for seq in series.values():
        seq.sort(key=lambda x: x['ns'])
    return series, types


def replay(series, issues):
    """Synchronize poses on a 50 ms grid using independently recorded moving samples."""
    first = min(row[0]['ns'] for row in series.values())
    last = max(row[-1]['ns'] for row in series.values())
    samples = Counter()
    minima = {}
    alerts = {}
    events = defaultdict(dict)
    ticks = {n: [r['ns'] for r in seq] for n, seq in series.items()}
    moving = {}
    # Broad phase: 12 m cells on a common grid, interpolating only between consecutive poses.
    poses = {}
    cells = defaultdict(set)
    previous = {}

    def note(kind, value, n, m, t):
        samples[kind] += 1
        if kind not in minima or value < minima[kind]['gap']:
            minima[kind] = dict(gap=value, vehicles=[n, m], ns=t, poses=[poses[n], poses[m]])
        if kind != 'center':
            events[kind].setdefault(tuple(sorted((n, m))), [t, t])[1] = t
        if (
            value <= 0
            and kind in ('clearance', 'pass')
            or value < 3
            and kind == 'follow'
            or value < 2.5
            and kind == 'opposed'
        ):
            key = kind, *sorted([n, m])
            if key not in alerts or value < alerts[key]['gap']:
                alerts[key] = dict(metric=kind, gap=value, vehicles=[n, m], ns=t, poses=[poses[n], poses[m]])

    gaps = []
    for n, seq in series.items():
        for a, b in zip(seq, seq[1:]):
            if a['position'] != b['position']:
                gaps.append(round((b['ns'] - a['ns']) / 1e6, 3))
    for t in range(first, last + STEP_NS, STEP_NS):
        changed = set()
        for n, seq in series.items():
            times = ticks[n]
            i = bisect_right(times, t) - 1
            if i < 0:
                continue
            if previous.get(n) == i and n not in moving:
                continue
            previous[n] = i
            a = seq[i]
            b = seq[i + 1] if i + 1 < len(seq) else None
            if b and a['position'] != b['position']:
                moving[n] = True
            else:
                moving.pop(n, None)
            pos = sample(a, b, t)
            x, y = pos[:2]
            cell = (int(x // 12), int(y // 12))
            if n in poses:
                old = poses[n]
                if pos == old:
                    continue
                cells[int(old[0] // 12), int(old[1] // 12)].discard(n)
            poses[n] = pos
            cells[cell].add(n)
            changed.add(n)
        # Following may be safe precisely because separation exceeds the
        # collision grid radius. Keep those samples in the spacing report.
        travelling = sorted(n for n in moving if poses[n][3] > 0.01)
        for pos, n in enumerate(travelling):
            for m in travelling[pos + 1 :]:
                p, q = poses[n], poses[m]
                if math.hypot(q[0] - p[0], q[1] - p[1]) <= 12:
                    continue
                result = spacing(p, q)
                if result and result[0] == 'follow':
                    note(*result, n, m, t)
        for n in sorted(changed):
            p = poses[n]
            x, y = p[:2]
            i, j = int(x // 12), int(y // 12)
            for a in range(i - 1, i + 2):
                for b in range(j - 1, j + 2):
                    for m in cells.get((a, b), ()):
                        if n == m or (m in changed and n > m):
                            continue
                        q = poses[m]
                        d = math.hypot(q[0] - x, q[1] - y)
                        if d > 12:
                            continue
                        note('center', d, n, m, t)
                        note('clearance', separation(p, q), n, m, t)
                        result = spacing(p, q)
                        if result:
                            note(*result, n, m, t)
    issues.extend(alerts.values())
    return dict(
        frame_ms=STEP_NS / 1e6,
        first_ns=first,
        last_ns=last,
        pose_intervals_ms=stats(gaps),
        gaps_over_300_ms=sum(x > 300 for x in gaps),
        checks=samples,
        minima=minima,
        examples={
            k: [dict(vehicles=list(key), first_ns=v[0], last_ns=v[1]) for key, v in sorted(rows.items())]
            for k, rows in events.items()
            if k != 'clearance'
        },
    )


def audit(root):
    root = Path(root).resolve()
    assert (sorted(root.glob('run-*'))[-1] / 'stopped.json').exists(), '请先停止本次实例并落盘'
    series, kinds = traces(root)
    doc = read(root / 'demo.smap')
    pts = {p['instanceName']: p for p in doc['advancedPointList']}
    directions = {
        (e['startPos']['instanceName'], e['endPos']['instanceName']): e['drive_reverse']
        for e in doc['advancedCurveList']
    }
    settings = read(root / 'demo.json')
    homes = read(root / 'zoning.json')['homes']
    issues = []
    stock = read(root / 'inventory.json')
    initial = Counter(stock.values())
    inventory = []
    if set(homes) != set(series):
        issues.append(['missing-locations', sorted(set(homes) - set(series))])
    speed = defaultdict(list)
    distances = Counter()
    active = {}
    errors = []
    measured = []
    for n, rows in series.items():
        if not rows:
            continue
        if rows[0]['station'] != homes[n]:
            issues.append([n, 'initial', rows[0]['station'], homes[n]])
        zone = pts[homes[n]]['zone']
        started = finished = None
        previous = rows[0]
        contact = None
        for r in rows:
            event = r['event']
            task = r['task_id']
            a, b = r['source'], r['target']
            if event in ('forward', 'reverse'):
                started = started or r['ns']
                if (a, b) not in directions or directions.get((a, b)) != (event == 'reverse'):
                    issues.append([n, task, 'direction', a, b])
                if pts[a]['zone'] != zone or pts[b]['zone'] != zone:
                    issues.append([n, task, 'zone', a, b])
                if event == 'reverse' and not (
                    pts[b]['role'] in ('work', 'home', 'store') or pts[a]['role'] == 'plug'
                ):
                    issues.append([n, task, 'unexpected-reverse', a, b])
                if pts[b]['role'] == 'work':
                    if pts[b]['workcell']['ingress'] != [a, b] or r['station'] != a:
                        issues.append([n, task, 'approach', a, b])
                    err = abs(math.remainder(r['position'][2] - pts[b]['dir'], math.tau))
                    if err > pts[b]['workcell']['heading_rad']:
                        issues.append([n, task, 'heading', err])
            if event in ('completed', 'injected-failure', 'cancel-tail'):
                finished = r['ns']
            if event == 'rpc-6005' and r['charging']:
                contact = r['ns'], r['soc']
            if event == 'undocked' and contact:
                if r['soc'] <= contact[1] or r['charging']:
                    issues.append([n, task, 'charge', contact, r['soc']])
                contact = None
            if event in (
                'navigation-measured',
                'alignment-measured',
                'alignment-out-of-range',
                'navigation-out-of-range',
            ):
                dx, dy = [u - v for u, v in zip(r['position'][:2], point(pts[b]))]
                desired = pts[b]['dir']
                longitudinal = dx * math.cos(desired) + dy * math.sin(desired)
                lateral = dy * math.cos(desired) - dx * math.sin(desired)
                field = event.split('-')[0] + '_error_mm'
                configured = float(dict(s.split('=') for s in settings.get(field, [])).get(n, 0))
                measured.append(
                    dict(
                        vehicle=n,
                        station=b,
                        task=task,
                        event=event,
                        ns=r['ns'],
                        configured_mm=configured,
                        along_mm=round(longitudinal * 1000, 3),
                        across_mm=round(lateral * 1000, 3),
                    )
                )
                if abs(longitudinal * 1000 - configured) > 0.02 or abs(lateral) > 0.00002 or r['vx']:
                    issues.append([n, task, 'fixture', event, configured, longitudinal, lateral, r['vx']])
            if event in ('loaded', 'unloaded'):
                inventory.append((r['ns'], n, b, r['cargo'], r['kg'], task, r['height']))
                err = math.dist(r['position'][:2], point(pts[b]))
                yaw = abs(math.remainder(r['position'][2] - pts[b]['dir'], math.tau))
                errors.append(dict(vehicle=n, station=b, task=task, position=err, heading=yaw))
                if (
                    err > pts[b]['workcell']['position_m']
                    or yaw > pts[b]['workcell']['heading_rad']
                    or r['vx']
                ):
                    issues.append([n, task, 'dock', err, yaw])
            if event == 'sample' and r['vx']:
                k = (
                    'dock'
                    if a in pts and b in pts and 'work' in (pts[a]['role'], pts[b]['role'])
                    else 'reverse'
                    if r['vx'] < 0
                    else 'loaded'
                    if r['cargo']
                    else 'empty'
                )
                speed[k].append(abs(r['vx']))
            if r['event'] not in ('rpc-2002', 'boot-restored'):
                distances[n] += math.dist(previous['position'][:2], r['position'][:2])
            previous = r
        if started:
            active[n] = dict(zone=zone, first_ns=started, last_ns=finished, distance_m=round(distances[n], 4))
    for key, values in speed.items():
        limit = dict(loaded=1.5, empty=1.8, dock=0.28, reverse=0.4)[key]
        if settings['speed'] <= 1.8 and max(values) > limit + 0.00001:
            issues.append([key, 'velocity', max(values), limit])
    held = {}
    for stamp, n, node, tag, kg, task, h in sorted(inventory):
        if tag is not None:
            if n in held or stock.pop(node, None) != tag or kg <= 0 or h < 0.22:
                issues.append([n, node, tag, task, 'pickup-identity-or-load'])
            held[n] = tag
        else:
            if n not in held or node in stock or kg > 0 or h > 0.12:
                issues.append([n, node, task, 'drop-identity-or-release'])
            stock[node] = held.pop(n, None)
    if initial != Counter([*stock.values(), *held.values()]):
        issues.append(['conservation', stock, held])
    latest = {}
    for file in (root / 'appliances').glob('V*.json'):
        raw = read(file)
        k = raw['zone']
        inv = raw['inventory']
        saved = latest.get(k)
        if saved and saved['revision'] == inv['revision'] and saved != inv:
            issues.append([file.name, 'rack-split-brain'])
        if not saved or saved['revision'] < inv['revision']:
            latest[k] = inv
        if raw['state']['cargo'] != held.get(file.stem):
            issues.append([file.name, 'cargo-checkpoint'])
    actual = {n: tag for inv in latest.values() for n, tag in inv['contents'].items()}
    if actual != stock:
        issues.append(['rack-checkpoint', stock, actual])
    spatial = replay(series, issues)
    return dict(
        speed=settings['speed'],
        records=kinds,
        vehicles=len(series),
        active=len(active),
        counts=Counter(v['zone'] for v in active.values()),
        motion=active,
        spatial=spatial,
        velocity={k: stats(v) for k, v in speed.items()},
        transfers=inventory,
        inventory=actual,
        held=held,
        dock_errors=errors,
        measured=measured,
        issues=issues,
    )


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    cli.add_argument('--output', type=Path)
    args = cli.parse_args()
    value = audit(args.root)
    with (args.output or args.root / 'safety.json').open('x', encoding='utf8') as dest:
        json.dump(value, dest, ensure_ascii=False, indent=2)
    print(value['counts'], value['spatial']['checks'], 'issues', len(value['issues']))
    for issue in value['issues'][:4]:
        print(issue)
    if value['issues']:
        raise SystemExit(1)
