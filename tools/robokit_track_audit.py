"""Streaming witness for the straight-link shift fixtures. No imports from the controller or route planner."""
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import argparse
import json
import math
from pathlib import Path
import sqlite3
import struct

from robokit_geometry import closest, pose_at


def check(value, reason):
    if not value:
        raise ValueError(reason)


def read_json(path):
    return json.loads(path.read_text(encoding='utf8'))


def journal(folder, names, points):
    # Each vehicle has one emitter. Other vehicles on the same host can interleave records.
    home = {}
    last = {}
    tokens = {}
    start = {}
    movements = defaultdict(list)
    completed = {}
    charges = {}
    connections = defaultdict(list)
    loads = {}
    carried = {}
    contact = {}
    counters = Counter()
    for path in sorted(folder.glob('motion-*.jsonl')):
        with path.open(encoding='utf8') as f:
            for line in f:
                r = json.loads(line)
                car, stamp, event, uid = r['vehicle'], r['ns'], r['event'], r['task_id']
                check(car in names and stamp > last.get(car, 0), 'unknown vehicle or event order')
                last[car] = stamp
                counters[event] += 1
                station = r['station']
                xy = tuple(r['position'][:2])
                if event == 'rpc-2002':
                    check(
                        car not in home and station in points and math.dist(xy, points[station]) <= 1e-4,
                        'localization',
                    )
                    home[car] = (stamp, station)
                    tokens[car] = r['map']
                if car not in home:
                    check(not uid, 'unlocalized movement')
                    continue
                check(tokens[car] and r['map'] == tokens[car], 'map changed during shift')
                if event in ('forward', 'reverse'):
                    check(car not in start and uid and uid not in completed, 'duplicate or concurrent motion')
                    check(math.dist(xy, points[r['source']]) <= 1e-4, 'unexpected start position')
                    start[car] = (stamp, uid, event)
                if event in ('loaded', 'unloaded'):
                    check(
                        uid and uid not in loads and r['target'] == station and r['vx'] == 0,
                        'fork action in motion',
                    )
                    if event == 'loaded':
                        check(r['cargo'] and r['kg'] > 0 and car not in carried, 'missing or repeated pickup')
                        carried[car] = (uid, r['cargo'])
                    else:
                        check(not r['cargo'] and r['kg'] == 0 and car in carried, 'drop without custody')
                        carried.pop(car)
                    loads[uid] = (event, station, r['height'])
                if event == 'completed':
                    began, identity, direction = start.pop(car)
                    check(
                        identity == uid
                        and r['status'] == 4
                        and station == r['target']
                        and uid not in completed,
                        'completion mismatch',
                    )
                    check(math.dist(xy, points[station]) <= 1e-4, 'incorrect final position')
                    movements[car].append((began, stamp, r['source'], r['target']))
                    completed[uid] = (car, r['source'], station, direction, stamp, r['operation'])
                    if r['contact']:
                        check(car not in contact and not r['charging'], 'duplicate contact')
                        contact[car] = [uid, station, stamp, r['soc']]
                if event in ('rpc-6005', 'charge-increase', 'undocked'):
                    session = contact.get(car)
                    check(
                        session and (event == 'undocked' or r['contact'] and station == session[1]),
                        'charge away from plug',
                    )
                    if event == 'rpc-6005' and r['charging']:
                        check(len(session) == 4 and not r['vx'], 'unexpected start of supply')
                        session.append(stamp)
                    elif event == 'charge-increase':
                        check(
                            len(session) == 5 and r['charging'] and r['soc'] > session[3],
                            'no measured increase',
                        )
                        session.append(stamp)
                    elif event == 'rpc-6005':
                        check(len(session) == 6 and not r['charging'] and r['soc'] >= 0.9, 'unconfirmed stop')
                        session.extend([stamp, r['soc']])
                    else:
                        check(
                            len(session) == 8 and not r['charging'] and not r['contact'] and uid,
                            'premature departure',
                        )
                        session.extend([stamp, uid])
                        charges[session[0]] = contact.pop(car)
                        connections[session[1]].append((session[2], stamp))
    check(not start and not contact and not carried, 'operation pending')
    check(set(home) == set(movements) == names, 'missing position history')
    check(len(set(tokens.values())) == 1, 'mixed map versions')
    for sessions in connections.values():
        sessions.sort()
        check(all(x[1] <= y[0] for x, y in zip(sessions, sessions[1:])), 'shared occupied plug')
    return home, movements, completed, charges, loads, counters


def audit_jobs(folder, completed, charges, loads, gears):
    seen = set()
    operations = Counter()
    with closing(sqlite3.connect((folder / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        for job, leg, car, payload in db.execute('SELECT job,leg,vehicle,segments FROM rk_intents'):
            segments = json.loads(payload)
            for seg in segments:
                uid = seg['task_id']
                check(uid not in seen and uid in completed, job + ' missing or repeated physical completion')
                seen.add(uid)
                name, a, b, gear, end, action = completed[uid]
                check(
                    (car, seg['source_id'], seg['id'], seg.get('operation')) == (name, a, b, action),
                    job + ' wrong executed segment',
                )
                check(gears[(a, b)] == (gear == 'reverse'), job + ' wrong gear')
                if action in ('ForkLoad', 'ForkUnload'):
                    wanted = 'loaded' if action == 'ForkLoad' else 'unloaded'
                    effect, station, height = loads[uid]
                    check(
                        effect == wanted and station == b and abs(height - seg['end_height']) < 0.005,
                        job + ' wrong fork effect',
                    )
                    operations[wanted] += 1
        check(seen == set(completed), 'unplanned segment completed')
        for (raw,) in db.execute('SELECT body FROM rk_jobs'):
            j = json.loads(raw)
            check(
                j['state'] == 'succeeded' and j['complete_ns'] >= completed[j['segments'][-1]['task_id']][4],
                j['id'] + ' premature completion',
            )
            if j['kind'] == 'charge':
                first = j['completed_legs'][0][-1]['task_id']
                grant = charges[first]
                check(
                    grant[1] == j['goals'][0]
                    and grant[-1] == j['segments'][0]['task_id']
                    and j['charged_soc'] >= 0.9
                    and j['initial_soc'] < j['charged_soc'],
                    j['id'] + ' charging proof incomplete',
                )
            if j['kind'] == 'transport':
                check(
                    j['custody']['holder'] == j['spec']['target']
                    and j['custody']['cleared'] == j['spec']['exit'],
                    j['id'] + ' cargo not cleared',
                )
            operations[j['kind']] += 1
    check(
        operations['charge'] == len(charges)
        and operations['loaded'] == operations['unloaded'] == operations['transport']
        and len(loads) == 2 * operations['transport'],
        'work counts mismatch',
    )
    return dict(operations=operations, completed_segments=len(completed))


def segment_deviation(x, y, start, end):
    dx, dy = end[0] - start[0], end[1] - start[1]
    denom = dx * dx + dy * dy
    t = max(0, min(1, ((x - start[0]) * dx + (y - start[1]) * dy) / denom)) if denom else 0
    return math.hypot(x - start[0] - t * dx, y - start[1] - t * dy)


class Reader:
    record = struct.Struct('<Qdd')

    def __init__(self, stream, number, localization, movements, points):
        self.file = stream
        check(stream.read(8) == struct.pack('<4sI', b'RKT1', number), 'invalid track header or vehicle')
        self.events = movements
        self.index = 0
        self.points = points
        self.origin = localization[1]
        self.previous = None
        self.boundary = None
        self.count = 0
        self.max_step = self.max_gap = self.maximum_deviation = 0.0
        self.next = self.pull()
        while self.next and self.next[0] < localization[0]:
            self.next = self.pull()
        check(self.next and self.next[0] == localization[0], 'missing location record')
        self.previous = self.next
        self.next = self.pull()

    def pull(self):
        packet = self.file.read(self.record.size)
        if not packet:
            return None
        check(len(packet) == self.record.size, 'partial position sample')
        ns, x, y = self.record.unpack(packet)
        check(math.isfinite(x) and math.isfinite(y), 'invalid track position')
        self.count += 1
        if self.previous:
            stamp, px, py = self.previous
            check(ns > stamp, 'unordered position samples')
            step = math.hypot(x - px, y - py)
            if step > 1e-7:
                self.max_step = max(self.max_step, step)
                self.max_gap = max(self.max_gap, (ns - stamp) / 1e9)
            while self.index < len(self.events) and self.events[self.index][1] < ns:
                self.origin = self.events[self.index][3]
                self.index += 1
            if self.index < len(self.events) and self.events[self.index][0] <= ns:
                _, _, a, b = self.events[self.index]
                check(self.origin == a, 'discontinuous source station')
                distance = segment_deviation(x, y, self.points[a], self.points[b])
            else:
                distance = math.dist((x, y), self.points[self.origin])
            check(distance <= 1e-4, 'movement outside accepted straight edge')
            self.maximum_deviation = max(self.maximum_deviation, distance)
        return ns, x, y

    def take(self, end):
        rows = [self.boundary or self.previous]
        while self.next and self.next[0] <= end:
            if self.next[0] > rows[-1][0]:
                rows.append(self.next)
            self.previous = self.next
            self.next = self.pull()
        if rows[-1][0] < end:
            xy = pose_at(self.previous, self.next, end) if self.next else self.previous[1:]
            rows.append((end, *xy))
        self.boundary = rows[-1]
        return rows


def review(folder, required=4.8, span_s=60):
    check(0 < span_s <= 600, 'window length')
    config = read_json(folder / 'config.json')
    names = {v['id'] for v in config['vehicles']}
    layout = read_json(folder / 'layout.smap')
    points = {p['instanceName']: (p['pos']['x'], p['pos']['y']) for p in layout['advancedPointList']}
    gears = {}
    for link in layout['advancedCurveList']:
        check('controlPos1' not in link and 'controlPos2' not in link, 'straight fixture required')
        gears[(link['startPos']['instanceName'], link['endPos']['instanceName'])] = bool(
            next(x['int32Value'] for x in link['property'] if x['key'] == 'direction')
        )
    home, moves, completed, charges, loads, counters = journal(folder, names, points)
    verified = audit_jobs(folder, completed, charges, loads, gears)
    del completed, charges, loads
    first = max(stamp for stamp, _ in home.values())
    check(first <= min(leg[0][0] for leg in moves.values()), 'early motion')
    last = max(leg[-1][1] for leg in moves.values())
    files = {file.stem: file for file in (folder / 'tracks').glob('*.bin')}
    check(set(files) == names, 'incomplete track set')
    minimum = math.inf
    closest_pair = stamp = None
    violations = []
    n = skipped = count = 0
    with ExitStack() as stack:
        readers = {
            name: Reader(
                stack.enter_context(files[name].open('rb')), int(name[1:]), home[name], moves[name], points
            )
            for name in sorted(names)
        }
        for obj in readers.values():
            obj.take(first)
        t = first
        while t < last:
            t = min(t + round(span_s * 1e9), last)
            count += 1
            traces = {name: r.take(t) for name, r in readers.items()}
            boxes = {}
            for name, rows in traces.items():
                _, xs, ys = zip(*rows)
                boxes[name] = (min(xs), max(xs), min(ys), max(ys))
            for car1, left in traces.items():
                a = boxes[car1]
                for car2, right in traces.items():
                    if car1 >= car2:
                        continue
                    b = boxes[car2]
                    gap = math.hypot(max(a[0] - b[1], b[0] - a[1], 0), max(a[2] - b[3], b[2] - a[3], 0))
                    if gap >= max(required, minimum):
                        skipped += 1
                        continue
                    dist, at, num = closest(left, right)
                    n += num
                    if dist < minimum:
                        minimum = dist
                        stamp = at
                        closest_pair = [car1, car2]
                    if dist < required:
                        violations.append(dict(vehicles=[car1, car2], distance_m=dist, at_ns=at))
        for name, r in readers.items():
            check(r.previous[0] >= moves[name][-1][1], 'truncated trace for ' + name)
            check(math.dist(r.previous[1:], points[moves[name][-1][3]]) < 1e-4, 'missing final position')
            if r.next:
                r.take(2**63 - 1)
    return dict(
        **verified,
        vehicles=len(names),
        event_counts=counters,
        begin_ns=first,
        end_ns=last,
        measured_rows=sum(r.count for r in readers.values()),
        window_count=count,
        window_s=span_s,
        radius_m=required / 2,
        minimum_m=minimum if closest_pair else None,
        nearest_pair=closest_pair,
        closest_ns=stamp,
        tested_intervals=n,
        pruned_pairs=skipped,
        violations=violations,
        longest_moving_gap_s=max(r.max_gap for r in readers.values()),
        largest_increment_m=max(r.max_step for r in readers.values()),
        max_edge_deviation_m=max(r.maximum_deviation for r in readers.values()),
        model='Straight accepted links, timestamped XY, linear interpolation across window boundaries; stationary extension after completion.'
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--window', type=int, default=60)
    a = parser.parse_args()
    result = review(a.folder, span_s=a.window)
    print(json.dumps(result, indent=2))
    if result['violations']:
        raise SystemExit(1)
