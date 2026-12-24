"""Offline, read-only review of a stopped 100-car workshop run. Keep the original dispatch denominator."""
import argparse
import csv
import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from robokit_coil_audit import audit, read, records, stats, duration
from robokit_coil_safety import audit as geometry
from robokit_coil_timeline import alignment, control_timeline, return_clearance


def save(name, value):
    with name.open('x', encoding='utf8') as out:
        json.dump(value, out, indent=2, ensure_ascii=False, allow_nan=False)


def table(name, fields, rows):
    def excel(value):
        # Never turn an order identifier into a spreadsheet formula.
        if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value

    with name.open('x', encoding='utf-8-sig', newline='') as out:
        w = csv.writer(out)
        w.writerow(list(fields.values()))
        for r in rows:
            w.writerow([excel(r.get(k)) for k in fields])


def components(conflicts, cases, tasks):
    """Group the same physical contention once, with natural and forced groups reported separately.

    Use the common map, an overlapping time interval and a shared party
    (applicant / blocker) or a common approach edge. Explicit case identity
    takes precedence. Preserve the input membership so this is reproducible.
    """
    members = {}
    groups = {}
    for c in cases:
        ids = set(c['jobs'].values())
        if c.get('demand'):
            ids.add(c['demand'])
        for k in ids:
            members[k] = c['id']
        groups[c['id']] = dict(
            case=c['id'],
            kind=c.get('kind', 'rotation'),
            phase=c['phase'],
            jobs=sorted(ids),
            raw=[],
            start=c['first_ns'],
            end=c.get('last_ns'),
        )
    natural = []
    for c in sorted(conflicts, key=lambda x: x['detected_ns']):
        key = c['job']
        cid = c.get('case_id') or members.get(key)
        if cid in groups:
            groups[cid]['raw'].append(c['id'])
            if key not in groups[cid]['jobs']:
                groups[cid]['jobs'].append(key)
            continue
        start = c['detected_ns']
        item = dict(
            map_id=c['map_id'],
            start=start,
            end=tasks[key]['complete_ns'],
            parties=set(c['blockers']) | {c['candidate']},
            edges={tuple(sorted(e)) for e in c.get('via', [])},
            jobs={key},
            raw=[c['id']],
        )
        keep = []
        for prev in natural:
            if (
                prev['map_id'] != item['map_id']
                or (prev['end'] and prev['end'] < start)
                or (prev['parties'].isdisjoint(item['parties']) and prev['edges'].isdisjoint(item['edges']))
            ):
                keep.append(prev)
                continue
            item['start'] = min(item['start'], prev['start'])
            item['end'] = max(item['end'], prev['end']) if item['end'] and prev['end'] else None
            for k in ('parties', 'edges', 'jobs'):
                item[k].update(prev[k])
            item['raw'].extend(prev['raw'])
        natural = keep + [item]
    return dict(
        recorded=list(groups.values()),
        natural=[
            dict(x, parties=sorted(x['parties']), edges=sorted(x['edges']), jobs=sorted(x['jobs']))
            for x in natural
        ],
    )


def runs(root):
    return sorted(root.glob('run-[0-9][0-9][0-9][0-9]'))


def motion_evidence(root, names, by_task):
    last = {}
    travel = defaultdict(Counter)
    terminal = {}
    begin = {}
    motion_at = defaultdict(list)
    for item in records(root.glob('run-*/motion-*.jsonl')):
        n = item['vehicle']
        p = item['position']
        prior = last.get(n)
        last[n] = p
        step = by_task.get(item.get('task_id'))
        if not step:
            continue
        if item['event'] == 'completed':
            terminal[item['task_id']] = item['ns']
        if item['event'] in ('forward', 'reverse'):
            begin.setdefault(item['task_id'], item['ns'])
        if prior and item['event'] not in ('boot-restored', 'rpc-2002'):
            dist = math.dist(prior[:2], p[:2])
            travel[step]['loaded_m' if item['cargo'] is not None else 'empty_m'] += dist
            if dist > 1e-5:
                motion_at[n].append(item['ns'])
    return travel, terminal, begin, motion_at


def window_info(root, names, group, events):
    health = [r for r in records(root.glob('run-*/measure/host.jsonl'))]
    complete = [x for x in health if x.get('online') == x.get('total') == len(names)]
    spans = defaultdict(set)
    for n, occ in events.items():
        for stamp in occ:
            spans[stamp // 1_000_000_000].add(group[n])
    overlap = sorted(k for k, v in spans.items() if v == {'B', 'Y', 'G'})
    host = [r for r in health if 'host_cpu' in r]
    return dict(
        total_samples=len(health),
        online=len(complete),
        incomplete=[r['ns'] for r in health if r.get("online") != len(names) or r.get("total") != len(names)],
        first_ns=health[0]['ns'] if health else None,
        last_ns=health[-1]['ns'] if health else None,
        longest_gap_s=max(
            (round((b['ns'] - a['ns']) / 1e9, 4) for a, b in zip(health, health[1:])), default=None
        ),
        moving_all_colors_one_second=len(overlap),
        first_overlap_second=overlap[0] if overlap else None,
        overlap_samples=sum(all(x['executing'][k] for k in 'BYG') for x in complete),
        queue_peak=max((x['queued'] for x in host), default=None),
        whole_cpu=stats(x['host_cpu'] for x in host),
        whole_ram=stats(x['ram'] for x in host),
        service_cpu=stats(x['server']['cpu'] for x in host),
        service_rss_mib=stats(round(x['server']['rss'] / 2**20, 3) for x in host),
        controller_cpu=stats(sum(c['cpu'] for c in x['controllers']) for x in host),
        controller_rss_mib=stats(round(sum(c['rss'] for c in x['controllers']) / 2**20, 3) for x in host),
        threads=stats(x['server']['threads'] for x in host),
        devices=stats(sum(c['threads'] for c in x['controllers']) for x in host),
        tcp=stats(x['connections']['established'] for x in host),
        db_kib=[host[0]['db_kib'], host[-1]['db_kib']] if host else [],
        event_log_kib=[host[0]['logs_kib'], host[-1]['logs_kib']] if host else [],
        missing_or_late=sum(read(f)['late_or_missing'] for f in root.glob('run-*/measure/summary.json')),
    )


def divided_edges(doc, points):
    """Independently certify both directed strips before refining a box intersection.

    Do not import the planner or its permissions. Each straight or taper
    must remain on its own side of the centre line. At slope <= .30 a
    1.75 m overhang plus .58 half width and .02 fillet allowance project
    to at most 1.125 m, below the 1.25 m offset. Turning at the portals
    stays subject to the full 4.8 m test.
    """
    data = (doc.get('coil') or {}).get('lanes') or {}
    paths = [['GEA', 'GEB', 'GEC', 'GED'], ['GWD', 'GWC', 'GWB', 'GWA']]
    if (
        data.get('width') != 5.0
        or data.get('paths') != paths
        or not isinstance(data.get('axis'), (float, int))
    ):
        return {}
    axis = data['axis']
    nodes = {p['instanceName']: p for p in doc['advancedPointList']}
    if not math.isfinite(axis):
        return {}
    links = {
        (r['startPos']['instanceName'], r['endPos']['instanceName']): r for r in doc['advancedCurveList']
    }
    sides = {}
    for line, sign in zip(paths, (-1, 1)):
        route = set(zip(line, line[1:]))
        for node in line:
            meta = nodes.get(node, {})
            if (
                node not in points
                or meta.get('role') != 'road'
                or meta.get('zone') != 'G'
                or not meta.get('ignoreDir')
            ):
                return {}
            offset = sign * (points[node][1] - axis)
            if node in line[1:-1]:
                if not math.isclose(offset, 1.25, abs_tol=1e-6) or any(
                    node in pair and pair not in route for pair in links
                ):
                    return {}
            elif not 3.4 < offset < 3.6:
                return {}
        for a, b in route:
            dx = points[b][0] - points[a][0]
            if (
                (b, a) in links
                or links.get((a, b), {}).get('drive_reverse') is not False
                or not -sign * dx >= 7.9
                or not abs(points[b][1] - points[a][1]) <= 0.30 * abs(dx)
            ):
                return {}
            sides[a, b] = sign
    return sides


def apart_at_lane(a, b, points, sides):
    """Require strictly separated directed streets or an exterior portal link.

    For an exterior approach the entire straight must be outside the
    mouth, and the nearest point on the opposite taper must exceed the
    original clearance distance. Shared nodes always remain conflicts.
    """
    if not sides or set(a).intersection(b):
        return False
    left, right = sides.get(tuple(a)), sides.get(tuple(b))
    if left and right:
        return left != right
    if not left and not right:
        return False
    path, external = (a, b) if left else (b, a)
    sign = left or right
    portals = {'GWD', 'GWA'} if sign < 0 else {'GEA', 'GED'}
    for node, other in (external, external[::-1]):
        if node not in portals:
            continue
        x, y = points[node]
        xx, yy = points[other]
        start, end = [points[n] for n in path]
        # The portal is on the far side of the mouth. The external edge
        # leads away both laterally and along the lane's horizontal axis.
        if (yy - y) * sign > 0 or any((xx - x) * (p[0] - x) > 0 for p in (start, end)):
            continue
        u, v = end[0] - start[0], end[1] - start[1]
        f = min(1, max(0, ((x - start[0]) * u + (y - start[1]) * v) / (u * u + v * v)))
        if math.hypot(x - start[0] - u * f, y - start[1] - v * f) > 4.8:
            return True
    return False


def return_windows(root, jobs, tasks, terminal, begin, issues):
    """Check actual departure grants and traversals without importing the planner or virtual vehicles."""
    groups = defaultdict(list)
    for item in jobs.values():
        permit = item.get('bay_pair')
        if permit:
            groups[permit['id']].append(item)
    if not groups:
        return []
    doc=read(root/'demo.smap')
    pts={p['instanceName']: (p['pos']['x'],p['pos']['y']) for p in doc['advancedPointList']}
    separated=divided_edges(doc,pts)

    def box(edge):
        return tuple((min(a, b), max(a, b)) for a, b in zip(pts[edge[0]], pts[edge[1]]))

    def common(a, b):
        # Reference envelopes use conservative axis bounds on each straight
        # workshop return. Count the entire edge if the bounds can meet.
        if math.hypot(*(max(0, lo - y, x - hi) for (lo, hi), (x, y) in zip(box(a), box(b)))) > 4.8:
            return False
        if apart_at_lane(a,b,pts,separated):
            pair['separate_lanes'].append([a,b])
            return False
        return True

    pairs = []
    for token, group in groups.items():
        if len(group) != 2:
            issues.append([token, '缺少共用出口的另一张原单'])
            continue
        a, b = group
        pair = dict(id=token, windows=[], separate_lanes=[])
        for j, other in ((a, b), (b, a)):
            k = j['id']
            p = j['bay_pair']
            if (
                p['other'] != other['id']
                or p['other_grant'] != other['grant']
                or p['other_car'] != other['vehicle']
                or p['grant'] != j['grant']
                or p['map_id'] != j['map_id']
                or p['path'] != j['legs'][-1]
            ):
                issues.append([token, k, '出口配对关系或路径变化'])
            batches = {x['leg']: x for x in tasks[k]['batches'] if x['grant'] == p['grant']}
            last = len(j['legs']) - 1
            drop = batches.get(last - 2, {})
            leave = batches.get(last - 1, {})
            run = batches.get(last, {})
            stop = j.get('bay_stop', {})
            if leave or run or j['state'] == 'succeeded':
                times = [
                    terminal.get((drop.get('ids') or [None])[-1]),
                    stop.get('ns'),
                    p.get('released_ns'),
                    leave.get('before_send'),
                    leave.get('enter'),
                    begin.get((leave.get('ids') or [None])[0]),
                ]
                if not all(times) or times != sorted(times) or stop.get('ids') != drop.get('ids'):
                    issues.append([k, '卸货、停稳、出口复核、驶离顺序不完整', times])
            shared = []
            for e, uid in zip(p['path'], run.get('ids', ())):
                if any(common(e, f) for f in other['bay_pair']['path']):
                    shared.append(dict(edge=e, id=uid, move=begin.get(uid), end=terminal.get(uid)))
            if j['state'] == 'succeeded' and not (shared and all(x['move'] and x['end'] for x in shared)):
                issues.append([k, '共享返回段缺独立运动或完成回证'])
            pair['windows'].append(
                dict(
                    job=k,
                    vehicle=j['vehicle'],
                    paired=p['paired_ns'],
                    station=p['station'],
                    stopped=stop.get('ns'),
                    release=p.get('released_ns'),
                    first_out=leave.get('enter'),
                    shared=shared,
                )
            )
        # A later entrant can use the first truck's protected return only
        # before it is issued. Check the actual inbound traversals as well
        # as the two return windows, without the scheduler's occupancy grid.
        entrant = a['bay_pair'].get('entry') or b['bay_pair'].get('entry')
        if entrant:
            incoming, prior = (a, b) if a['id'] == entrant else (b, a)
            own, original = incoming['bay_pair'], prior['bay_pair']
            if (
                entrant != incoming['id']
                or own.get('entry') != entrant
                or original.get('entry') != entrant
                or own['paired_ns'] != original['paired_ns']
            ):
                issues.append([token, '共用出口借用方身份不符'])
            entry = (
                next(
                    (
                        row
                        for row in tasks[entrant]['batches']
                        if row['grant'] == own['grant'] and row['leg'] == 1
                    ),
                    {},
                )
                if entrant in tasks
                else {}
            )
            ids = entry.get('ids', ())
            path = incoming['legs'][1]
            if (
                len(ids) != len(path)
                or not entry.get('ack')
                or not entry.get('before_send')
                or own['paired_ns'] > entry['before_send']
            ):
                issues.append([token, '进入作业通道前缺配对或逐段回证'])
            shared = []
            for edge, ident in zip(path, ids):
                if not any(common(edge, other) for other in original['path']):
                    continue
                start, end = begin.get(ident), terminal.get(ident)
                release = original.get('released_ns')
                shared.append(dict(edge=edge, id=ident, move=start, end=end))
                if release and (not start or not end or not own['paired_ns'] <= start <= end <= release):
                    issues.append([token, ident, '先车获准驶离前未核实后车通过重叠入口'])
            pair['entry'] = dict(
                job=entrant, other=prior['id'], shared=shared, release=original.get('released_ns')
            )
        windows = sorted(pair['windows'], key=lambda x: x['release'] or math.inf)
        if windows[1]['release']:
            first = max((s['end'] or 0 for s in windows[0]['shared']), default=0)
            if not first or first > windows[1]['release']:
                issues.append([token, '后车取得出口前未确认先车通过共享段'])
            pair['gap_ms'] = duration(windows[1]['release'], first)
        pairs.append(pair)
    return pairs


def pending_dropoff_receipt(stage, first, tasks, raw, terminal):
    """Confirm the loaded end of travel and the exact acknowledged unload.

    Both must predate the other vehicle's empty departure. The unloading
    command is not an unload result, which is checked later at work release.
    """
    identity = stage['job']
    unload_id = stage['unloading_segment']
    batches = [
        b
        for b in tasks[identity]['batches']
        if b.get('vehicle') == stage['vehicle'] and b.get('grant') == stage['grant']
    ]
    drops = [b for b in batches if b['ids'] and b['ids'][-1] == unload_id]
    if len(drops) != 1:
        return False
    drop = drops[0]
    seen = [
        r
        for r in raw['cargo']
        if r['job'] == identity
        and r.get('stage') == 'travel'
        and r.get('grant') == stage['grant']
        and r.get('leg') == drop['leg'] - 1
    ]
    if len(seen) != 1:
        return False
    load = seen[0]
    motion = next(
        (b for b in batches if b['leg'] == load['leg'] and b['ids'] and b['ids'][-1] == load['segment']), {}
    )
    times = [
        terminal.get(load['segment']),
        load.get('verified_ns'),
        drop.get('before_send'),
        drop.get('enter'),
        drop.get('ack'),
        first.get('commit_ns'),
    ]
    return bool(
        all(times)
        and times == sorted(times)
        and motion.get('captured_moves')
        and motion.get('ack')
        and drop.get('captured_moves')
        and load.get('map_id') == stage['map_id']
        and load.get('vehicle') == stage['vehicle']
        and load.get('dock') == stage['source']
        and load.get('tag') == stage['tag']
        and load.get('observed') == [stage['tag']]
        and type(load.get('mass')) in (int, float)
        and 0 < load['mass'] <= load.get('limit', 0)
        and any(
            r.get('task_id') == unload_id
            and r.get('vehicle') == stage['vehicle']
            and r.get('job') == identity
            and r.get('station') == stage['source']
            and r.get('event') == 'unloaded'
            and r.get('operation') == 'ForkUnload'
            for r in raw['effects']
        )
    )


def parent_observed(parent, stage):
    """Validate both clocks of a successful reply before a dependent permit.

    The receiver may read a response while the sender is still inside
    sendall. Both timestamps must precede the next commit, and a read
    cannot predate the actual write start. Keep the full send end for SLA.
    """
    start, end = parent.get('ack_start_ns'), parent.get('ack')
    observed = stage.get('observed_ns')
    receive = parent.get('reply_ns') or parent.get('feedback_ns')
    if (
        not all(type(v) is int and v > 0 for v in (start, end, observed, receive, parent.get('enter')))
        or observed != receive or not parent['enter'] <= start <= end or observed < start
    ):
        return None
    return max(observed, end)


def material_receipt(job, first, tasks, terminal, issues, stations):
    """Distinguish actual garage travel from control of a not-yet-delivered pallet."""
    k = job['id']
    stage = job['material_stage']
    batches = tasks[k]['batches']
    parent = next(
        (
            b
            for b in tasks[stage['job']]['batches']
            if stage['segment'] in b['ids'] and b['grant'] == stage['grant']
        ),
        {},
    )
    step = job.get('garage_pass')
    if step:
        old = step['receipt']
        commands = step['segments']
        delivery = step['delivery']
        current = batches[1] if len(batches) >= 2 else {}
        previous_done = terminal.get(first['ids'][-1])
        first_times = [
            parent_observed(parent, stage), first.get('commit_ns'), first.get('before_send'),
            first.get('enter'), first.get('ack'), previous_done, old.get('stopped_ns'),
            step.get('checked_ns'), current.get('commit_ns'), current.get('before_send'), current.get('enter'),
        ]
        if not (
            all(first_times) and first_times == sorted(first_times)
            and first.get('captured_moves') and not first.get('before') and first['leg'] == 0
            and old['vehicle'] == step['vehicle'] == first['vehicle'] == current['vehicle']
            and step['map_id'] == old['map_id'] == delivery['map_id'] == job['map_id']
            and first['grant'] == old['grant'] == step['grant'] != step['successor'] == current['grant']
            and current['grant'] == job['grant'] and not old.get('released_ns')
            and old['ids'] == first['ids'] == [c['task_id'] for c in commands]
            and commands[0]['source_id'] == step['start']
            and commands[-1]['id'] == old['station'] == step['station'] == job['start']
            and all(
                not c.get('operation') and not c.get('recognize')
                and (stations[c['id']][1] in ('stop', 'gate') or c['id'] == 'YOUT')
                for c in commands
            )
            and step['destination'] == job['approach_stop']
            and delivery.get('parked') and delivery['job'] == stage['job']
            and delivery['station'] == stage['source'] and delivery['tag'] == stage['tag']
            and delivery['vehicle'] == stage['vehicle'] and delivery['grant'] == stage['grant']
            and tasks[stage['job']]['complete_ns'] <= delivery['verified_ns'] <= step['checked_ns']
        ):
            issues.append([k, '车库前移前的实收、到位、交货或逐次授权缺证', first_times])
        if not current:
            return {}
        first = current
    second = next((b for b in batches if b['grant'] == first['grant'] and b['leg'] == 1), {})
    gate = job.get('approach_receipt', {})
    commands = (job.get('completed_legs') or [job.get('segments', [])])[0]
    stop = terminal.get(first['ids'][-1])
    release = stage.get('release') or {}
    times = [
        parent_observed(parent, stage),
        first.get('commit_ns'),
        first.get('before_send'),
        first.get('enter'),
        first.get('ack'),
        stop,
        gate.get('stopped_ns'),
        stage.get('rechecked_ns'),
        gate.get('released_ns'),
        second.get('commit_ns'),
        second.get('before_send'),
        second.get('enter'),
        second.get('ack'),
    ]
    if not (
        all(times)
        and times == sorted(times)
        and first['leg'] == 0
        and not first.get('before')
        and first.get('captured_moves')
        and first['vehicle'] == gate.get('vehicle') == stage.get('assigned') == job.get('vehicle')
        and stage.get('vehicle') == parent.get('vehicle') != first['vehicle']
        and first['grant'] == gate.get('grant') == stage.get('authority') == job['grant']
        and first['ids'] == [s['task_id'] for s in commands] == gate.get('ids')
        and all(
            not s.get('operation')
            and not s.get('recognize')
            and (stations.get(s['id'], [None, None])[1] in ('stop', 'gate') or s['id'] in ('GEXT', 'YOUT'))
            for s in commands
        )
        and commands[-1]['id'] == gate.get('station') == job.get('approach_stop')
        and job['stock_after'] == [stage['job']]
        and job['stock_moves'] == [[stage['source'], stage['target'], stage['tag']]]
        and release.get('job') == stage['job']
        and release.get('tag') == stage['tag']
        and release.get('station') == stage['source']
        and release.get('source') == stage['target']
        and release.get('map_id') == stage.get('map_id') == job['map_id']
        and release.get('verified_ns')
        and release['verified_ns'] <= stage['rechecked_ns']
        and len(stage.get('bins', ())) == 2
        and stage['bins'][0] < stage['bins'][1]
        and second['vehicle'] == first['vehicle']
        and second.get('captured_moves')
    ):
        issues.append([k, '待料停车、车端空驶段或取货放行顺序未证实', times])
    return second


def stock_timeline(job, first, jobs, tasks, raw, terminal, issues, stations=None):
    """Use actual unloading, completed egress, and the truck's next receipt.

    A last parking trip may still be under way. Never backdate a submitted
    business order or give an unverified release credit in the latency result.
    """
    entries = []
    if not first:
        return entries
    initial = first
    stage = job.get('material_stage')
    if stage:
        if 'unloading_segment' in stage and not pending_dropoff_receipt(stage, initial, tasks, raw, terminal):
            issues.append([job['id'], stage['job'], '出库前的带货段、承重、卸货指令与车端回证不符'])
        first = material_receipt(job, initial, tasks, terminal, issues, stations or {})
        if not first:
            return entries
    for identity in job.get('stock_after', []):
        parent = jobs.get(identity, {})
        entering = first['enter']
        done = parent.get('complete_ns')
        early = not done or entering < done
        links = [p for p in job.get('cleared_before_park', ()) if p['job'] == identity]
        observations = [
            x
            for x in raw['cargo']
            if x['job'] == identity
            and x['stage'] == 'exit'
            and x.get('motion') == 'egress'
            and x.get('clearance_checked')
        ]
        results = []
        for end in observations:
            authorized = [
                x for x in tasks[identity]['batches'] if x['grant'] == end['grant'] and x.get('ack')
            ]
            prior = next((b for b in authorized if b['leg'] == end['leg'] - 1), {})
            unload = next(
                (
                    e
                    for e in raw['effects']
                    if e['job'] == identity
                    and e['event'] == 'unloaded'
                    and e['task_id'] in prior.get('ids', ())
                ),
                {},
            )
            finish = terminal.get(end['segment'])
            path = next((b for b in authorized if b['leg'] == end['leg']), {})
            drop = next(
                (
                    x
                    for x in raw['cargo']
                    if x['job'] == identity
                    and x['stage'] == 'dropoff'
                    and x['grant'] == end['grant']
                    and x['leg'] == end['leg'] - 1
                ),
                {},
            )
            times = [
                unload.get('ns'),
                drop.get('verified_ns'),
                path.get('before_send'),
                path.get('enter'),
                finish,
                end.get('verified_ns'),
            ]
            if not (
                all(times)
                and times == sorted(times)
                and end['mass'] == 0
                and end.get('observed') == []
                and unload.get('cargo') is None
                and unload.get('kg') == 0
                and unload.get('station') == drop.get('station') == end.get('dock')
                and unload.get('task_id') == drop.get('segment')
                and end['segment'] == path['ids'][-1]
                and end.get('tag') == drop.get('tag')
                and end.get('tag')
                and end.get('vehicle') == unload.get('vehicle') == path.get('vehicle')
                and end.get('map_id') == job['map_id']
            ):
                continue
            results.append(end)
        verified = max(results, key=lambda x: x['verified_ns']) if results else {}
        stamp = verified.get('verified_ns')
        if early:
            proof = links[0] if len(links) == 1 else {}
            if not (
                proof
                and stamp
                and first.get('before_send')
                and stamp <= first['before_send'] <= entering
                and proof.get('grant') == verified.get('grant') == parent.get('grant')
                and proof.get('vehicle') == verified.get('vehicle')
                and proof.get('map_id') == job['map_id']
                and proof.get('station') == verified.get('dock')
                and proof.get('turn') == verified.get('station')
                and proof.get('segment') == verified.get('segment')
                and proof.get('tag') == verified.get('tag')
                and proof.get('verified_ns') == stamp
                and [proof.get('source'), proof.get('station'), proof.get('tag')]
                in parent.get('stock_moves', [])
            ):
                issues.append([job['id'], identity, '后单先于前单停车受理，缺少同号卸货、驶离和独立清场证明'])
        if not stamp or stamp > first.get('before_send', entering):
            issues.append([job['id'], identity, '作业通行授权缺少先前同货清场证据'])
        if stage:
            release = stage.get('release') or {}
            if not (
                stamp
                and release.get('grant') == verified.get('grant')
                and release.get('vehicle') == verified.get('vehicle')
                and stamp <= release.get('verified_ns', 0) <= stage.get('rechecked_ns', 0)
                and (
                    release['verified_ns'] == stamp
                    or release.get('parked')
                    and release['verified_ns'] == done
                )
            ):
                issues.append([job['id'], identity, '车库等待后缺少与独立读数一致的放行依据'])
        entries.append(
            dict(
                parent=identity,
                physical_exit_ns=stamp,
                parking_ns=done,
                next_receipt_ns=initial['enter'],
                before_parking=not done or initial['enter'] < done,
                staged=bool(stage),
                work_enter_ns=entering,
                work_ack_ns=first.get('ack'),
            )
        )
    return entries


def review(root, folder):
    root = root.resolve()
    sessions = runs(root)
    if not sessions or not all((r / 'stopped.json').is_file() for r in sessions):
        raise ValueError('先停止该目录的完整场景并保存车端末态')
    settings = read(root / 'demo.json')
    if settings['scenario'] != 'coil':
        raise ValueError('只复核同图百车')
    roster = read(root / 'zoning.json')
    names = roster['homes']
    color = {n: roster['stations'][home][0] for n, home in names.items()}
    folder.mkdir(parents=True, exist_ok=False)
    raw = audit(root)
    with closing(sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        jobs = {
            j['id']: j for j in (json.loads(x) for x, in db.execute('select body from rk_jobs order by seq'))
        }
        gaps = alignment(db.execute('select seq,at,job,vehicle,event,detail from rk_events order by seq'))
    save(folder / 'alignment.json', gaps)
    by_task = {uid: j['id'] for j in raw['jobs'] for b in j['batches'] for uid in b['ids']}
    travel, terminal, begin, events = motion_evidence(root, names, by_task)
    stages = control_timeline(raw, jobs, terminal, begin)
    save(folder / 'ledger.json', raw)
    original = [r for r in raw['jobs'] if not r['internal']]
    tasks = {r['id']: r for r in raw['jobs']}
    owners = Counter()
    dones = Counter()
    counts = Counter()
    checks = []
    releases = return_clearance(raw,jobs,terminal,checks)
    save(folder / 'vacancy-clearance.json', releases)
    for row in raw['jobs']:
        k = row['id']
        j = jobs[k]
        first = next((b for b in row['batches'] if b.get('ack')), {})
        n = row['vehicle']
        zone = color.get(n or row['confirmed_vehicle']) or roster['stations'][row['spec']['target']][0]
        row.update(
            color=zone,
            origin=row['spec'].get('pickup'),
            destination=row['spec']['target'],
            dependencies=','.join(j.get('stock_after', [])),
            retired=','.join(o['vehicle'] for o in j.get('retired', [])),
            permit=first.get('grant'),
            first_output_ns=first.get('issued'),
            enter_ns=first.get('enter'),
            navigation_ack_ns=first.get('ack'),
            first_withdrawn=bool((row.get('onboard_proof') or {}).get('withdrawn')),
            withdrawal_ns=(j.get('prior_onboard') or [{}])[0].get('withdrawn_ns'),
            business_enter_ns=(row.get('onboard_proof') or {}).get('enter'),
            business_sent_ns=(row.get('onboard_proof') or {}).get('issued'),
            predicted_s=(row['chosen'] or {}).get('finish_s'),
            detail=j.get('detail', ''),
            class_name='补能或主动让行' if row['internal'] else '原业务单',
            empty_m=round(travel[k]['empty_m'], 3),
            loaded_m=round(travel[k]['loaded_m'], 3),
        )
        row['execution_s'] = (
            round((row['complete_ns'] - first['issued']) / 1e9, 3)
            if first.get('issued') and row['complete_ns']
            else None
        )
        row['error_s'] = (
            round(row['execution_s'] - row['predicted_s'], 3)
            if (
                row['execution_s'] is not None
                and row['predicted_s'] is not None
                and not j.get('retired')
                and not j.get('interruptions')
                and not j.get('changes')
            )
            else None
        )
        if not row['internal']:
            counts[zone] += 1
            if n:
                owners[n] += 1
                if row['state'] == 'succeeded':
                    dones[n] += 1
        receipts = list(j.get('gate_receipts', ()))
        if j.get('gate_receipt'):
            receipts.append(j['gate_receipt'])
        for r in receipts:
            chain = {b['leg']: b for b in row['batches'] if b['grant'] == r['grant']}
            segment = chain.get(r['leg'], {})
            next_leg = chain.get(r['leg'] + 1)
            times = [terminal.get(t) for t in r['ids']]
            if not (
                segment.get('vehicle') == r['vehicle']
                and segment.get('ids') == r['ids']
                and segment.get('ack')
                and times
                and all(times)
                and max(times) <= r['ns']
                and (not next_leg or next_leg.get('before_send') and r['ns'] <= next_leg['before_send'])
                and r['map_id'] == j['map_id']
                and roster['stations'][r['station']][1] == 'stop'
            ):
                checks.append([k, r.get('leg'), '普通等待线释放早于实际停车，或车、段、图版不一致'])
        if receipts:
            row['verified_stops'] = len(receipts)
        gate = j.get('approach_receipt')
        if gate and row['batches']:
            done = terminal.get(gate['ids'][-1])
            second = next((b for b in row['batches'] if b['grant'] == gate['grant'] and b['leg'] == 1), None)
            if not done or gate['stopped_ns'] < done:
                checks.append([k, '入口停稳回证早于实物到位或到位缺证'])
            if second:
                release = gate.get('released_ns')
                move = begin.get(second['ids'][0])
                if (
                    not release
                    or not gate['stopped_ns'] <= release <= second['enter']
                    or (move and move < release)
                ):
                    checks.append([k, '二次放行次序不符'])
                row['at_gate_s'] = round((release - gate['stopped_ns']) / 1e9, 4) if release else None
        proof = stock_timeline(j, first, jobs, tasks, raw, terminal, checks, roster['stations'])
        if proof:
            row['stock_timeline'] = proof
            row['before_parking'] = any(leg['before_parking'] for leg in proof)
            if all(leg['physical_exit_ns'] for leg in proof):
                released = max(leg['physical_exit_ns'] for leg in proof)
                ready = max(released, row['received_ns'])
                row.update(
                    pallet_clear_ns=released,
                    material_wait_ms=duration(ready, row['received_ns']),
                    after_clear_ms=duration(proof[0]['work_ack_ns'], ready),
                    gate_before_material_ms=duration(released, first.get('ack'))
                    if proof[0]['staged']
                    else None,
                    work_ack_ms=duration(proof[0]['work_ack_ns'], row['submitted_ns']),
                )
        if j.get('stock_moves') and j['state'] == 'succeeded':
            expected = [(a, b, tag) for a, b, tag in j['stock_moves']]
            transfers = [
                (e['station'], e['cargo']) for e in raw['effects'] if e['job'] == k and e['event'] == 'loaded'
            ]
            dropoffs = [e['station'] for e in raw['effects'] if e['job'] == k and e['event'] == 'unloaded']
            if j.get('finish_cycle'):
                expected = expected[: j['rounds_done']]
            if transfers != [(a, tag) for a, b, tag in expected] or dropoffs != [b for a, b, tag in expected]:
                checks.append([k, '控制器实际搬运与预约标签不一致'])
    table(
        folder / '订单.csv',
        dict(
            id='原单号',
            class_name='类别',
            color='色区',
            origin='取货',
            destination='目标',
            priority='优先级',
            state='终态',
            confirmed_vehicle='首次应答车',
            vehicle='最终车辆',
            retired='已退役车',
            dependencies='实物前单',
            permit='首批授权',
            confirmed_segment='首个应答段号',
            submitted_ns='提交单调时钟 ns',
            received_ns='收单 ns',
            business_sent_ns='待执行业务写完 ns',
            business_enter_ns='车端业务落盘 ns',
            first_output_ns='首批导航写完 ns',
            enter_ns='首批导航入队 ns',
            navigation_ack_ns='首批导航回证 ns',
            navigation_sent_ms='提交至首批导航写完 ms',
            navigation_enter_ms='提交至首批导航入队 ms',
            navigation_ack_ms='提交至首批导航确认 ms',
            acknowledgement_ns='车端确认发出 ns',
            confirmation='依据',
            first_withdrawn='首个等待单后来撤回',
            withdrawal_ns='原车确认撤回 ns',
            uncertainty_ms='误差界 ms',
            queue_ms='收单至首次业务写完 ms',
            ms='提交至车端发确认 ms',
            within='含误差是否在 1 秒内',
            server_ack_ms='服务器收到 ms',
            displayed_ms='页面显示 ms',
            first_movement_ms='首次行动 ms',
            at_gate_s='等待线停留 s',
            pallet_clear_ns='前单工位清场 ns',
            before_parking='收到时前车尚未停妥',
            verified_stops='核实等候线停车次数',
            material_wait_ms='收单后等待前单实物 ms',
            after_clear_ms='实物可用后至作业通道确认 ms',
            gate_before_material_ms='车库段真实确认早于实物清场 ms',
            work_ack_ms='原提交至前单清场后通行确认 ms',
            complete_ms='整单含等待 ms',
            empty_m='估计空驶 m',
            loaded_m='估计带载 m',
            predicted_s='末次报价 s',
            execution_s='首次发令至完成 s',
            error_s='实耗减报价 s',
            detail='说明',
        ),
        raw['jobs'],
    )
    table(
        folder / '车辆.csv',
        dict(
            name='车辆',
            home='车位',
            color='色区',
            commands='独立受理批次',
            orig='原单最终分配',
            done='成功原单',
            moved='有位移',
            first='首位移 ns',
            last='末位移 ns',
        ),
        [
            dict(
                name=n,
                home=home,
                color=color[n],
                commands=sum(b['vehicle'] == n for r in raw['jobs'] for b in r['batches']),
                orig=owners[n],
                done=dones[n],
                moved=bool(events[n]),
                first=min(events[n], default=None),
                last=max(events[n], default=None),
            )
            for n, home in names.items()
        ],
    )
    table(
        folder / '冲突.csv',
        dict(
            id='冲突号',
            job='原单号',
            candidate='原候选',
            request_received_ns='原单收单 ns',
            owner_arrived_ns='占位车实际到位 ns',
            coexist_ns='两车均已到位 ns',
            coexist_to_detection_ms='同时到位至检测 ms',
            detected_ns='检测 ns',
            decided_ns='决策 ns',
            effective_action='实际动作',
            effective_job='对应指令原单',
            effective_segment='回证段号',
            control_vehicle='执行控制车辆',
            control_grant='控制授权',
            control_commit_ns='控制意图提交 ns',
            control_before_send_ns='开始发送 ns',
            output_ns='输出 ns',
            control_enter_ns='车辆入队 ns',
            confirmed_ns_tcp='车端回证 ns',
            control_reply_ns='服务器收到直接应答 ns',
            control_motion_ns='控制首个位移指令执行 ns',
            control_arrival_ns='本次下发末段完成 ns',
            original_motion_ns='检测后原单首次行驶 ns',
            original_done_ns='原单完成 ns',
            ms='输出耗时 ms',
            within='含真实回证且在 100 毫秒内发布',
            original_ms='本单真实输出 ms',
            vehicle_feedback_ms='回证耗时 ms',
            control_end_ns='控制单完成 ns',
        ),
        raw['conflicts'],
    )
    pairs = return_windows(root, jobs, tasks, terminal, begin, checks)
    episodes = components(raw['conflicts'], raw['cases'], tasks)
    save(folder / 'episodes.json', episodes)
    spatial = geometry(root)
    save(folder / 'replay.json', spatial)
    window = window_info(root, names, color, events)
    concluded = [r for r in original if r['state'] == 'succeeded']
    complete = lambda z: sum(r['color'] == z for r in concluded)
    save(
        folder / 'dependencies.json',
        {r['id']: r['stock_timeline'] for r in original if r.get('stock_timeline')},
    )
    relevant = [r for r in original if r.get('response_ns') is not None and r['response_ns'] > 1_000_000_000]
    summary = dict(
        source=[read(run / 'ready.json').get('source') for run in sessions if (run / 'ready.json').is_file()],
        settings=settings,
        summary=raw['summary'],
        service=raw['service'],
        window=window,
        by_color={
            z: dict(
                vehicles=sum(v == z for v in color.values()),
                assigned=counts[z],
                succeeded=complete(z),
                moved=sum(bool(events[n]) for n in names if color[n] == z),
            )
            for z in 'BYG'
        },
        original_completed_pct=round(100 * len(concluded) / len(original), 5) if original else None,
        estimate_error_s=stats(r.get('error_s') for r in original),
        observed_empty_m=round(sum(r['empty_m'] for r in original), 3),
        observed_laden_m=round(sum(r['loaded_m'] for r in original), 3),
        empty_including_support_m=round(sum(r['empty_m'] for r in raw['jobs']), 3),
        waiting_line_s=stats(r.get('at_gate_s') for r in original),
        material_wait_ms=stats(r.get('material_wait_ms') for r in original),
        after_clear_ms=stats(r.get('after_clear_ms') for r in original),
        before_parking=[r['id'] for r in original if r.get('before_parking')],
        late=[r['id'] for r in relevant],
        late_with_dependency=[r['id'] for r in relevant if r['dependencies']],
        paired_exits=pairs,
        alignment=gaps['summary'],
        vacancy_releases=len(releases),
        returns_with_releases=len({x['job'] for x in releases}),
        conflict_stages=stages,
        natural_episodes=len(episodes['natural']),
        recorded=Counter(c['kind'] for c in episodes['recorded']),
        issues=raw['errors'] + spatial['issues'] + checks,
        limits='同一图版的时间重叠且共享车辆或入口边合并为一个竞争场景，已登记环和腾位按编号独列。区分人为注入需核对脚本。距离按独立位姿采样折线近似。',
    )
    save(folder / 'review.json', summary)
    print(
        dict(
            original=len(original),
            completed=len(concluded),
            timely=raw['summary']['timely'],
            peak_queue=window['queue_peak'],
            online=window['online'],
            samples=window['total_samples'],
            issues=len(summary['issues']),
        )
    )
    return summary


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('root', type=Path)
    p.add_argument('output', type=Path)
    args = p.parse_args()
    report = review(args.root, args.output)
    if report['issues']:
        print(report['issues'][:3])
        raise SystemExit(1)
