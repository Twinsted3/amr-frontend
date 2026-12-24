"""Read-only cross-check of durable intents, independent controller evidence and browser clocks."""
from collections import Counter, defaultdict
from contextlib import closing
import argparse
import base64
import json
import math
from pathlib import Path
import sqlite3
import statistics
import struct
import zlib

if __package__:
    from .robokit_business_audit import business_receipts
else:
    from robokit_business_audit import business_receipts


def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))


def records(paths):
    for path in sorted(paths):
        with path.open(encoding='utf8') as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)


def stats(values):
    x = sorted(v for v in values if v is not None)
    if not x:
        return dict(n=0)
    return dict(
        n=len(x),
        mean=round(statistics.fmean(x), 4),
        maximum=x[-1],
        **{f'p{q}': x[math.ceil(len(x) * q / 100) - 1] for q in (50, 95, 99)},
    )


def duration(end, start):
    return round((end - start) / 1e6, 4) if end and start else None


def control_in_time(detected_ns, output_ns, confirmation_ns):
    """Only a verified control can pass. Compare the publication clock before display rounding."""
    return bool(
        detected_ns and output_ns and confirmation_ns
        and confirmation_ns >= detected_ns
        and 0 <= output_ns - detected_ns <= 100_000_000
    )


def release_for_obstruction(risk, case, first, issued):
    """A later occupant of the same stall cannot resolve an earlier conflict.

    Two stopped applicants can be delayed by the *same* idle owner. Accept
    that departure for both only when its location matches and the owner
    has received no other instructions since the risk was detected.
    """
    owner = risk.get('owner')
    station = risk.get('store') or risk.get('target')
    if (
        risk.get('phase') != 'held_destination'
        or not owner
        or not station
        or risk.get('blockers') != [owner]
        or case.get('kind') != 'idle_release'
        or case.get('map_id') != risk.get('map_id')
        or case.get('current_blocker') != owner
        or case.get('yield_job') != first.get('job')
        or first.get('vehicle') != owner
        or not first.get('feedback_ns')
        or not first.get('motion_ns')
        or first.get('source') != station
        or not first.get('output_ns')
        or first['output_ns'] < risk['detected_ns']
    ):
        return False
    return not any(risk['detected_ns'] <= t < first['output_ns'] for t in issued.get(owner, ()))


def calibrated_submission(ms, clocks, remote, lo, hi):
    """Timestamp at submission, retaining the full observed drift for the 1 s test.

    Use only the Edge and two-host monotonic samples. Do not fit against any
    HTTP, queue or wire event. The local display interval stays in Edge time.
    """
    midpoint = (lo + hi) // 2
    if not remote:
        return midpoint, math.ceil((hi - lo) / 2), None
    browser = min(clocks, key=lambda c: abs(c['samples'][0][1] - ms))['samples']
    a = max(t0 - stamp * 1e6 for t0, stamp, t1 in browser)
    b = min(t1 - stamp * 1e6 for t0, stamp, t1 in browser)
    local = round((a + b) / 2)
    sample_ns = round(ms * 1e6) + local
    before = [r for r in remote if r['times'][-1][2] <= sample_ns]
    after = [r for r in remote if r['times'][0][0] >= sample_ns]
    if not before or not after:
        raise ValueError('前端提交未被跨机采样包围')
    bounds = []
    for row in [before[-1], after[0]]:
        times = row['times']
        if not times or any(t1 < t0 for t0, server, t1 in times):
            raise ValueError('跨机时钟样本倒序')
        low = max(server - t1 for t0, server, t1 in times)
        high = min(server - t0 for t0, server, t1 in times)
        if high < low:
            # No common intersection. Keep the outer hull, never a fitted latency.
            low = min(server - t1 for t0, server, t1 in times)
            high = max(server - t0 for t0, server, t1 in times)
        bounds.append((low, high))
    left = round(min(a, b)) + min(x[0] for x in bounds) - 300000
    right = round(max(a, b)) + max(x[1] for x in bounds) + 300000
    center = (left + right) // 2
    return (
        center,
        max(center - lo, hi - center, right - center),
        dict(
            sample_ns=sample_ns,
            offset_ns=center,
            bracket_ns=[left, right],
            before_ns=before[-1]['times'][-1][2],
            after_ns=after[0]['times'][0][0],
        ),
    )


def browser_times(root, errors):
    submits, shown, sources = {}, {}, []
    for path in sorted(root.glob('run-*/**/browser.json')):
        data = read(path)
        clocks = data['calibrations']
        if not clocks:
            errors.append([str(path), '页面无时钟记录'])
            continue
        lo = min(c['offset_ns'] - c['uncertainty_ns'] for c in clocks)
        hi = max(c['offset_ns'] + c['uncertainty_ns'] for c in clocks)
        offset, uncertainty = (lo + hi) // 2, math.ceil((hi - lo) / 2)
        sources.append(
            dict(
                path=str(path.relative_to(root)),
                offset=offset,
                uncertainty_ns=uncertainty,
                errors=data.get('errors'),
                samples=len(clocks),
            )
        )
        if data.get('events') is None:
            sources[-1]['skipped'] = '页面未完成初始化，无提交事件'
            if data.get('requests'):
                errors.append([str(path), '页面未计时但已有写请求'])
        anchors = {}
        series = path.with_name('ssh-clock.json')
        remote = read(series) if series.is_file() else None
        if remote:
            sources[-1]['brackets'] = []
        for event in data.get('events') or []:
            if event['event'] in ('form', 'submitted', 'execute'):
                local, radius, pair = calibrated_submission(event['ms'], clocks, remote, lo, hi)
                stamp = round(event['ms'] * 1e6) + local
                if pair:
                    sources[-1]['brackets'].append(dict(pair, ids=event['ids'], uncertainty_ns=radius))
                for key in event['ids']:
                    if key and key not in submits:
                        submits[key] = stamp, radius
                        anchors[key] = local
            elif event['event'] == 'shown' and event.get('received'):
                origin = anchors.get(event['id'], offset)
                shown.setdefault(event['id'], round((event.get('afterPaint') or event['ms']) * 1e6) + origin)
    return submits, shown, sources


def packets(root, errors):
    # Independent binary decoder. No field client, scheduler or simulator import.
    received, sent = {}, {}
    for item in records(root.glob('run-*/wire.jsonl')):
        if item['port'] != 19206:
            continue
        frame = base64.b64decode(item['frame'], validate=True)
        magic, version, seq, size, op, request, zero, codec, spare = struct.unpack('>BBHIHHHBB', frame[:16])
        if magic != 90 or version not in (1, 2) or size != len(frame) - 16 or zero or spare:
            errors.append(['invalid frame', op, seq])
            continue
        if op not in (3066, 13066):
            continue
        raw = frame[16:]
        body = json.loads(zlib.decompress(raw, 31 if codec == 1 else 15) if codec else raw)
        k = (item['vehicle'], item['client'], seq)
        if item['direction'] == 'rx' and op == 3066:
            received[k] = body['move_task_list']
        elif item['direction'] == 'tx' and op == 13066 and request == 3066 and not body.get('ret_code'):
            if k not in received:
                errors.append(['unmatched reply', k])
                continue
            sent[received[k][0]['task_id']] = (seq, item['time_ns'])
    return {v[0]['task_id']: v for v in received.values()}, sent


def controller_receipts(admissions, replies, errors):
    """Join each 13066 to one fresh admission, keeping full 1110 replies for lost answers."""
    accepted, ack, other = {}, {}, {}
    seen = set()
    for event in admissions:
        ids = event['ids']
        if not ids or len(set(ids)) != len(ids) or not seen.isdisjoint(ids):
            errors.append([event['vehicle'], '空批或段号重复入队', ids])
            continue
        seen.update(ids)
        accepted[ids[0]] = event
    for event in replies:
        if type(event.get('ret_code')) is not int:
            errors.append([event['vehicle'], '应答缺少有效返回码'])
            continue
        if event['ret_code']:
            continue
        ids = event['ids']
        if event['op'] == 3066 and event['reply'] == 13066:
            key = ids[0] if ids else None
            item = accepted.get(key)
            if (
                not item or item['ids'] != ids or item['vehicle'] != event['vehicle']
                or not event['received_ns'] <= item['accepted_ns'] <= event['start_ns'] <= event['sent_ns']
            ):
                errors.append([event['vehicle'], '13066 无本次完整入队', ids])
            elif key in ack:
                errors.append([event['vehicle'], '同一入队重复成功应答', ids])
            else:
                ack[key] = event
        if event['op'] == 1110 and event['reply'] == 11110:
            states = dict(zip(ids, event['states']))
            if len(states) != len(ids) or len(ids) != len(event['states']):
                errors.append([event['vehicle'], '1110 段号重复或状态缺失', ids])
                continue
            for key in ids:
                item = accepted.get(key)
                if (
                    item and event['vehicle'] == item['vehicle']
                    and item['accepted_ns'] <= event['start_ns'] <= event['sent_ns']
                    and all(type(states.get(k)) is int and states[k] in (1, 2, 3, 4) for k in item['ids'])
                    and (key not in other or event['sent_ns'] < other[key]['sent_ns'])
                ):
                    other[key] = event
    return accepted, ack, other


def audit(root):
    root = Path(root).resolve()
    errors = []
    with closing(sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        jobs = [json.loads(row[0]) for row in db.execute('select body from rk_jobs order by seq')]
        intents = list(
            db.execute('select job,vehicle,map_id,grant_id,leg,segments from rk_intents order by rowid')
        )
        conflicts = [json.loads(row[0]) for row in db.execute('select body from rk_conflicts order by rowid')]
        cases = [json.loads(row[0]) for row in db.execute('select body from rk_wait_cases')]
        cargo = [json.loads(row[0]) for row in db.execute('select evidence from rk_cargo')]
        state = json.loads(db.execute('select body from state where id=1').fetchone()[0])
    policy = state.get('rk_zoning')
    submits, shown, sources = browser_times(root, errors)
    by_id = {j['id']: j for j in jobs}
    for k in set(submits) - by_id.keys():
        errors.append([k, '页面已提交但无服务记录'])
    request, transmitted = packets(root, errors)
    accepted, ack, other = controller_receipts(
        records(root.glob('run-*/accepted-*.jsonl')), records(root.glob('run-*/replies-*.jsonl')), errors
    )
    by_task, outstanding, motions, effects = {}, set(), defaultdict(dict), []
    batches = defaultdict(list)
    for key, vehicle, mid, grant, leg, body in intents:
        commands = json.loads(body)
        ids = [s['task_id'] for s in commands]
        if by_id[key]['map_id'] != mid:
            errors.append([key, '图版不符'])
        for i, s in enumerate(commands):
            if s['task_id'] in by_task:
                errors.append([key, '段号重复'])
            if i and s['source_id'] != commands[i - 1]['id']:
                errors.append([key, '授权段不连续'])
            by_task[s['task_id']] = (key, vehicle, s)
            if policy:
                zone = policy['stations'][policy['homes'][vehicle]][0]
                if any(policy['stations'][s[a]][0] != zone for a in ['id', 'source_id']):
                    errors.append([key, '越色'])
                if s['source_id'] + '-' + s['id'] not in policy['directions']:
                    errors.append([key, '未核准方向'])
        k = ids[0]
        if k in request and request[k] != commands:
            errors.append([key, '报文偏离授权', k])
        if k not in accepted:
            outstanding.add(k)
            continue
        admission = accepted[k]
        if admission['ids'] != ids or admission['vehicle'] != vehicle:
            errors.append([key, '实收顺序或车辆错误'])
        if (
            admission.get('moves', commands) != commands
            or admission.get('source') != commands[0]['source_id']
            or admission.get('target') != commands[-1]['id']
        ):
            errors.append([key, '实收动作或首末站偏离授权', k])
        prior = admission.get('before', [])
        if len(prior) != admission.get('depth', 0) or len(set(prior)) != len(prior):
            errors.append([key, '入队前深度或序号重复', k])
        expected = [1] * len(ids)
        if not prior:
            expected[0] = 2
        if admission.get('positions') != expected:
            errors.append([key, '首段与后缀未按序入队', k])
        if prior:
            previous = [by_task.get(t) for t in prior]
            if (
                any(not v or v[1] != vehicle for v in previous)
                or any(a[2]['id'] != b[2]['source_id'] for a, b in zip(previous, previous[1:]))
                or previous[-1][2]['id'] != commands[0]['source_id']
                or admission.get('before_states', [2] + [1] * (len(prior) - 1))
                != [2] + [1] * (len(prior) - 1)
            ):
                errors.append([key, '已受理前序不一致、不连续或已暂停', k])
        send = next((s for s in by_id[key].get('wire_sends', []) if s['task_id'] == k), {})
        if send and (send.get('grant') != grant or send.get('vehicle') != vehicle or send.get('leg') != leg):
            errors.append([key, '服务器发出记录与本次持久授权不符', k])
        response = ack.get(k)
        if response and (
            response['ids'] != ids
            or response['vehicle'] != vehicle
            or response['seq'] != send.get('sequence')
            or response['sent_ns'] < admission['accepted_ns']
            or response['received_ns'] > admission['accepted_ns']
        ):
            errors.append([key, '13066 关联不符', k])
            response = None
        if response and request and (k not in transmitted or transmitted[k][0] != response['seq']):
            errors.append([key, '字节帧未核对到确认', k])
        confirm = response or other.get(k)
        if confirm and not response:
            confirmed = {t: v for t, v in zip(confirm['ids'], confirm['states'])}
            if any(confirmed.get(q) not in (1, 2, 3, 4) for q in ids):
                errors.append([key, '1110 未覆盖全部实收段', k])
                confirm = None
        if confirm and (confirm['vehicle'] != vehicle or confirm['sent_ns'] < admission['accepted_ns']):
            errors.append([key, '反馈车辆或时间不符', k])
            confirm = None
        batches[key].append(
            dict(
                vehicle=vehicle,
                grant=grant,
                leg=leg,
                ids=ids,
                sequence=send.get('sequence'),
                confirmed_seq=confirm and confirm['seq'],
                accepted_map=admission.get('map'),
                captured_moves='moves' in admission or k in request,
                captured_predecessor_states=admission.get('before_states'),
                commit_ns=send.get('commit_ns'),
                issued=send.get('output_ns'),
                before_send=send.get('begin_send_ns'),
                enter=admission['accepted_ns'],
                reply_ns=send.get('reply_ns'),
                feedback_ns=send.get('feedback_ns'),
                ack_start_ns=confirm and confirm['start_ns'],
                ack=confirm and confirm['sent_ns'],
                kind='13066' if response else '1110' if confirm else 'missing',
                before=admission.get('before', []),
                depth=admission.get('depth', 0),
                states=admission.get('positions'),
            )
        )
    for k in accepted.keys() - by_task.keys():
        errors.append([k, '控制器收到无授权指令'])
    physical = defaultdict(list)
    for row in records(root.glob('run-*/motion*.jsonl')):
        event = row['event']
        if event in ('loaded', 'unloaded', 'rpc-6005', 'undocked'):
            physical[row['vehicle']].append(row)
        key = row['task_id']
        if not key or event in ('sample', 'accepted'):
            continue
        if key not in by_task:
            if event in ('forward', 'reverse', 'completed', 'loaded', 'unloaded'):
                errors.append([key, '运动未关联授权'])
            continue
        job, vehicle, cmd = by_task[key]
        if vehicle != row['vehicle'] or cmd['id'] != row['target'] or cmd['source_id'] != row['source']:
            errors.append([job, key, '执行路线或车辆不符'])
        if event in ('completed', 'loaded', 'unloaded') and event in motions[key]:
            errors.append([job, key, '重复副作用', event])
        if event in (
            'loaded',
            'unloaded',
            'recognized',
            'aligned',
            'navigation-measured',
            'alignment-measured',
            'navigation-out-of-range',
            'alignment-out-of-range',
            'charge-increase',
            'undocked',
            'rpc-6005',
        ):
            effects.append(dict(job=job, **row))
        motions[key].setdefault(event, row['ns'])
    business = business_receipts(records(root.glob('run-*/business-*.jsonl')),
                                 by_id, batches, accepted, motions, physical, errors)
    dispatch, loads, done = [], Counter(), Counter()
    seen = set()
    for j in jobs:
        k = j['id']
        records_for_job = batches[k]
        start, error = submits.get(k, (None, None))
        a = next((r for r in records_for_job if r['ack']), {})
        if not a and records_for_job:
            a = records_for_job[0]
        # Preserve every motion timestamp. Only independent on-vehicle proof
        # can establish receipt before the first motion authorization.
        nav = a
        early = business.get(k)
        if early and (not nav.get('ack') or early['ack'] < nav['ack']):
            a = early
        ts = duration(a.get('ack'), start)
        arrival = duration(j['received_ns'], start)
        if arrival is not None and arrival < -error / 1e6:
            errors.append([k, 'HTTP 早于页面事件，时钟未校准'])
        first_move = None
        completions = []
        for batch in records_for_job:
            ids = batch['ids']
            if seen.intersection(ids):
                errors.append([k, '多次入队相同段'])
            seen.update(ids)
            starts = [
                motions[q][action] for q in ids for action in ('forward', 'reverse') if action in motions[q]
            ]
            if starts and first_move is None:
                first_move = min(starts)
            completions.extend(motions[q]['completed'] for q in ids if 'completed' in motions[q])
            if starts and min(starts) < batch['enter']:
                errors.append([k, '未入队即运动', ids[0]])
            if batch['commit_ns'] and batch['commit_ns'] > batch['enter']:
                errors.append([k, '入队早于授权持久化', ids[0]])
            if batch['before']:
                prior = [motions[q].get('completed') for q in batch['before']]
                batch['predecessor_done_ns'] = max(prior) if all(prior) else None
                batch['first_motion_ns'] = min(starts, default=None)
                if any(end and end < batch['enter'] for end in prior):
                    errors.append([k, '入队前序存在已完成段', ids[0]])
            if batch['before'] and starts:
                if not all(prior) or min(starts) < max(prior):
                    errors.append([k, '前序未完成即开始后段'])
            if batch['before'] and batch['states'] != [1] * len(ids):
                errors.append([k, '后单未按顺序入队'])
            if batch['before_send'] and batch['enter'] < batch['before_send']:
                errors.append([k, '接收早于开始发送'])
            if batch['issued'] and batch['enter'] < batch['issued']:
                batch['controller_before_sendall_return_ms'] = duration(batch['issued'], batch['enter'])
                batch['missing_send_start'] = not batch['before_send']
        if j['state'] == 'succeeded' and not j.get('local_standby'):
            if (
                not completions
                or not j['segments']
                or 'completed' not in motions[j['segments'][-1]['task_id']]
            ):
                errors.append([k, '缺独立末段完成证据'])
            if j['kind'] == 'transport':
                moves = Counter(e['event'] for e in effects if e['job'] == k)
                expected = (len(j['spec'].get('additional', [])) + 1 + bool(j.get('exchange'))) * j.get(
                    'rounds_done', 1
                )
                if moves['loaded'] != expected or moves['unloaded'] != expected:
                    errors.append([k, '实际取卸次数不符', moves, expected])
        for previous in j.get('retired', ()):
            before = previous.get('before_pickup')
            if not before:
                continue
            old = previous['segments']
            retired_ids = [s['task_id'] for s in old]
            states = previous['statuses']
            fault = before['failed']
            pos = retired_ids.index(fault) if fault in retired_ids else -1
            vehicle = previous['vehicle']
            first_stop = motions[fault].get('fault-at-stop')
            failure = motions[fault].get('injected-failure')
            later = [b for b in records_for_job if b['enter'] > before['verified_ns']]
            if not (
                pos >= 0
                and states == [4] * pos + [5] + [6] * (len(states) - pos - 1)
                and previous['parked'] == old[pos]['source_id']
                and first_stop
                and failure
                and first_stop <= failure <= before['verified_ns']
                and all('completed' in motions[uid] for uid in retired_ids[:pos])
                and all('cancel-tail' in motions[uid] for uid in retired_ids[pos + 1 :])
                and not any(m.get('operation') for m in old)
                and all(
                    not {'loaded', 'unloaded', 'recognized'}.intersection(motions[uid]) for uid in retired_ids
                )
                and all(
                    b['vehicle'] != vehicle
                    and b.get('before_send', 0)
                    and b['before_send'] >= before['verified_ns']
                    for b in later
                )
                and ([before['source'], before['target'], before['tag']] in j['stock_moves'])
                and (j['state'] != 'succeeded' or later and before['tag'] == j.get('cargo_tag'))
            ):
                errors.append([k, vehicle, '取货前故障退役、后段取消或原单换车证据不符'])
        if j.get('vehicle'):
            loads[j['vehicle']] += 1
            if j['state'] == 'succeeded':
                done[j['vehicle']] += 1
        dispatch.append(
            dict(
                id=k,
                spec=j['spec'],
                state=j['state'],
                vehicle=j.get('vehicle'),
                internal=bool(j.get('yield_order') or j.get('energy') or j.get('relocation')),
                submitted_ns=start,
                uncertainty_ms=error / 1e6 if error else None,
                received_ns=j['received_ns'],
                server_ms=arrival,
                onboard_proof=early,
                acknowledgement_ns=a.get('ack'),
                navigation_ack_ms=duration(nav.get('ack'), start),
                navigation_sent_ms=duration(nav.get('issued'), start),
                navigation_enter_ms=duration(nav.get('enter'), start),
                confirmed_vehicle=a.get('vehicle'),
                confirmed_segment=(a.get('ids') or [None])[0],
                assigned_ms=duration(j.get('planned_ns'), start),
                accepted_ms=duration(a.get('enter'), start),
                confirmation=a.get('kind'),
                ms=ts,
                response_ns=(a['ack'] - start) if ts is not None else None,
                within=(
                    ts is not None
                    and j['received_ns'] >= start - error
                    and start <= a['ack']
                    and a['ack'] - start + error <= 1_000_000_000
                ),
                server_ack_ms=duration(a.get('reply_ns') or a.get('feedback_ns'), start),
                displayed_ms=duration(shown.get(k), start),
                first_movement_ms=duration(first_move, start),
                last_completed_segment_ns=max(completions, default=None),
                complete_ns=j.get('complete_ns') if j['state'] == 'succeeded' else None,
                complete_ms=duration(j.get('complete_ns'), start) if j['state'] == 'succeeded' else None,
                queue_ms=duration(a.get('issued'), j['received_ns']),
                attempts=len(records_for_job),
                priority=j['priority'],
                chosen=j.get('selection', {}).get('chosen'),
                batches=records_for_job,
            )
        )

    tests = [x for x in dispatch if not x['internal']]
    timings = [x for x in tests if x['submitted_ns'] is not None]
    counts = Counter(row['state'] for row in tests)
    operations = Counter(row['event'] for row in effects)
    # Preserve the time of the waiting order's own first navigation as
    # well as the first real control that broke a documented wait cycle.
    # A plan or database transition without independent enqueue/feedback is not an output.
    evidence = {x['id']: x for x in dispatch}
    controls = defaultdict(list)
    departures, issued = defaultdict(list), defaultdict(list)
    for group in batches.values():
        for batch in group:
            if batch.get('issued'):
                issued[batch['vehicle']].append(batch['issued'])
    for case in cases:
        identity = case['id']
        members = [case['cause']] if case.get('kind') == 'idle_release' else list(case['jobs'].values())
        order = case.get('sequence') or members
        timeline = []
        for k in order:
            row = by_id.get(k, {})
            chosen = next(
                (
                    b
                    for b in batches.get(k, [])
                    if b['ack'] and b.get('issued') and b['issued'] >= case['first_ns']
                ),
                {},
            )
            if not chosen:
                timeline.append(dict(job=k, missing=True))
                continue
            stamps = [
                motions[x]['completed'] for b in batches[k] for x in b['ids'] if 'completed' in motions[x]
            ]
            begins = [
                motions[x][z]
                for b in batches[k]
                if b.get('issued') and b['issued'] >= case['first_ns']
                for x in b['ids']
                for z in ('forward', 'reverse')
                if z in motions[x]
            ]
            timeline.append(
                dict(
                    job=k,
                    vehicle=chosen['vehicle'],
                    grant=chosen['grant'],
                    segment=chosen['ids'][0],
                    source=by_task[chosen['ids'][0]][2]['source_id'],
                    yield_job=row.get('yield_order') == identity,
                    output_ns=chosen['issued'],
                    accepted_ns=chosen['enter'],
                    feedback_ns=chosen['ack'],
                    motion_ns=min(begins, default=None),
                    clearance_ns=row.get('complete_ns'),
                    physical_end_ns=max(stamps, default=None),
                    state=row.get('state'),
                )
            )
        case['timeline'] = timeline
        if case['phase'] == 'resolved' and any(
            t.get('state') != 'succeeded' or not t.get('physical_end_ns') for t in timeline
        ):
            errors.append([identity, '解锁计划缺少逐车独立终态'])
        first = timeline[0]
        if case.get('kind') == 'gate_detour':
            step = case['plan'][0]
            original = by_id[step['job']]
            data = original.get('gate_detour', {})
            out = next(
                (b for b in batches[step['job']] if b['leg'] == step['leg'] and b['grant'] == step['grant']),
                {},
            )
            ids = out.get('ids', ())
            route = [[by_task[q][2]['source_id'], by_task[q][2]['id']] for q in ids]
            prior = [motions[x].get('completed') for x in data.get('old_ids', ())]
            if not (
                data.get('case') == identity
                and first.get('job') == step['job']
                and ids
                and route == step['edges']
                and first.get('segment') == ids[0]
                and first.get('motion_ns')
                and all(not by_task[q][2].get('operation') for q in ids)
                and prior
                and all(prior)
                and step['grant'] == data.get('grant') == original.get('grant') == first.get('grant')
                and step['vehicle'] == original.get('vehicle') == first.get('vehicle')
                and step['target'] == original['spec']['target']
                and step['start'] == data.get('station')
                and max(prior) <= data['approved_ns'] <= out['commit_ns'] <= out['before_send']
                and out['enter'] <= first['motion_ns']
                and out.get('ack')
            ):
                errors.append([identity, '等待线改道车号、段序、停稳时间或新指令不符'])
            else:
                first['action'] = 'gate_detour'
                case['first_control_ms'] = duration(first['output_ns'], case['first_ns'])
                case['first_clearance_ms'] = duration(first['clearance_ns'], case['first_ns'])
                case['resume_ms'] = duration(first['motion_ns'], case['first_ns'])
                case['all_clear_ms'] = (
                    duration(case.get('last_ns'), case['first_ns']) if case['phase'] == 'resolved' else None
                )
                for k in members:
                    controls[k].append((identity, first))
        if case.get('kind') == 'split_cycle':
            held = []
            resume = []
            for step in case['plan']:
                original = by_id.get(step['job'], {})
                batch = batches[step['job']]
                if not batch:
                    continue
                work = case.get('workcells', False)
                expected = step['legs'] if work else [step['prefix'], step['tail']]
                actual_spec = original['spec']
                if (
                    batch[0]['vehicle'] != step['vehicle']
                    or step['prefix'][0][0] != step['start']
                    or expected[-1][-1][1] != actual_spec['exit' if work else 'target']
                ):
                    errors.append([identity, '分段订单或目标站变化', step['job']])
                operations = []
                for i, b in enumerate(batch):
                    route = [[by_task[x][2]['source_id'], by_task[x][2]['id']] for x in b['ids']]
                    if i >= len(expected) or route != expected[i]:
                        errors.append([identity, step['job'], '实际指令与共同腾位计划不一致'])
                    for uid in b['ids']:
                        cmd = by_task[uid][2]
                        if cmd.get('operation'):
                            operations.append((cmd['operation'], cmd['id']))
                            if not i:
                                errors.append([identity, step['job'], '首段不允许取卸'])
                if (
                    work
                    and original['state'] == 'succeeded'
                    and (
                        operations
                        != [('ForkLoad', actual_spec['pickup']), ('ForkUnload', actual_spec['target'])]
                        or step['cargo']
                        != [actual_spec['pickup'], actual_spec['target'], original.get('cargo_tag')]
                        or original.get('custody', {}).get('holder') != actual_spec['target']
                        or step.get('grant') != original.get('grant')
                    )
                ):
                    errors.append([identity, step['job'], '取卸顺序、货物或原授权不符'])
                stop = original.get('approach_receipt' if work else 'gate_stop')
                if stop:
                    held.append(stop['stopped_ns' if work else 'ns'])
                    physical = [motions[x].get('completed') for x in batch[0]['ids']]
                    if not all(physical) or max(physical) > held[-1]:
                        errors.append([identity, step['job'], '首段停稳证据早于车端完成或缺失'])
                if len(batch) > 1:
                    resume.append(batch[1]['issued'])
                if original['state'] == 'succeeded' and (not stop or len(batch) != len(expected)):
                    errors.append([identity, '未核准环内交接', step['job']])
            published = [r['output_ns'] for r in timeline if r.get('output_ns')]
            case['first_control_ms'] = duration(min(published, default=None), case['first_ns'])
            case['first_clearance_ms'] = duration(min(held, default=None), case['first_ns'])
            case['resume_ms'] = duration(min(resume, default=None), case['first_ns'])
            case['all_clear_ms'] = (
                duration(case.get('last_ns'), case['first_ns']) if case['phase'] == 'resolved' else None
            )
            if resume and (len(held) != len(case['members']) or min(resume) < max(held)):
                errors.append([identity, '未核实所有车辆停稳就发出了接续段'])
        if (
            first.get('yield_job')
            and first.get('motion_ns')
            and first['job'] == case.get('yield_job')
            and first['vehicle'] in case['members']
        ):
            case['first_control_ms'] = duration(first['output_ns'], case['first_ns'])
            case['first_clearance_ms'] = duration(first['clearance_ns'], case['first_ns'])
            case['resume_ms'] = duration(
                min(
                    (x['motion_ns'] for x in timeline if x.get('motion_ns') and not x.get('yield_job')),
                    default=None,
                ),
                case['first_ns'],
            )
            case['all_clear_ms'] = (
                duration(case.get('last_ns'), case['first_ns']) if case['phase'] == 'resolved' else None
            )
            if case.get('kind') == 'idle_release':
                departures[first['vehicle']].append((case, first))
            for k in members:
                controls[k].append((identity, first))
    for c in conflicts:
        key = c['job']
        t0 = c['detected_ns']
        b = next((b for b in batches.get(key, []) if b.get('issued') and b['issued'] >= t0 and b['ack']), {})
        c['original_output_ns'] = b.get('issued')
        c['original_ms'] = duration(b.get('issued'), t0)
        c['output_ns'] = b.get('issued')
        c['confirmed_ns_tcp'] = b.get('ack')
        c['effective_job'] = key if b else None
        c['effective_action'] = c.get('action')
        c['effective_segment'] = b['ids'][0] if b else None
        matches = controls.get(key, [])
        if c.get('phase') == 'held_destination':
            matches = [
                (case['id'], departure)
                for case, departure in departures.get(c.get('owner'), ())
                if release_for_obstruction(c, case, departure, issued)
            ]
        for identity, control in matches:
            if t0 <= control['output_ns'] < (c['output_ns'] or math.inf):
                c.update(
                    case_id=identity,
                    effective_action=control.get('action', 'yield'),
                    effective_job=control['job'],
                    effective_segment=control['segment'],
                    output_ns=control['output_ns'],
                    confirmed_ns_tcp=control['feedback_ns'],
                )
        c['ms'] = duration(c['output_ns'], t0)
        c['within'] = control_in_time(t0, c['output_ns'], c.get('confirmed_ns_tcp'))
        c['vehicle_feedback_ms'] = duration(c.get('confirmed_ns_tcp'), t0)
        if c['effective_job']:
            command = evidence[c['effective_job']]
            c['control_end_ns'] = command['complete_ns']
            c['control_end_ms'] = duration(c['control_end_ns'], t0)
    last_input = max((r['submitted_ns'] for r in timings), default=0)
    first_input = min((r['submitted_ns'] for r in timings), default=0)
    last_done = max(
        (r['complete_ns'] for r in timings if r['complete_ns'] and r['state'] == 'succeeded'), default=None
    )
    all_done = bool(timings) and all(r['state'] == 'succeeded' and r['complete_ns'] for r in timings)
    active_duration = duration(last_done, first_input) if all_done else None
    service = dict(
        first_input_ns=first_input,
        last_input_ns=last_input,
        final_ns=last_done if all_done else None,
        last_success_ns=last_done,
        completed_without_timestamp=sum(r['state'] == 'succeeded' and not r['complete_ns'] for r in timings),
        unfinished=[
            r['id'] for r in timings if r['state'] not in ('succeeded', 'cancelled', 'failed', 'rejected')
        ],
        submitted=len(timings),
        completed_at_cut=sum(
            r['state'] == 'succeeded' and bool(r['complete_ns']) and r['complete_ns'] <= last_input
            for r in timings
        ),
        completed_after_drain=sum(r['state'] == 'succeeded' for r in timings),
        drain_ms=duration(last_done, last_input) if all_done else None,
        elapsed_ms=active_duration,
        completed_per_hour=round(
            sum(r['state'] == 'succeeded' for r in timings) * 3600000 / active_duration, 3
        )
        if active_duration and active_duration > 0
        else None,
        missing_display=sum(r['displayed_ms'] is None for r in timings),
        missing_server_ack=sum(r['server_ack_ms'] is None for r in timings),
        above_1000=sum(r['response_ns'] is not None and r['response_ns'] > 1_000_000_000 for r in timings),
        uncertain=sum(
            r['response_ns'] is not None and r['response_ns'] <= 1_000_000_000 and not r['within']
            for r in timings
        ),
        **{
            metric: stats(r[metric] for r in timings)
            for metric in ('queue_ms', 'server_ack_ms', 'displayed_ms', 'first_movement_ms', 'complete_ms')
        },
    )
    stock = {}
    vehicle_stock = {}
    closed_orders = {k: v['ids'][0] for k, v in business.items()
                     if v['withdrawn'] or v.get('bound_ns')}
    if closed_orders and all((d/'stopped.json').is_file() for d in root.glob('run-*') if d.is_dir()):
        for key, token in closed_orders.items():
            receipt = business[key]
            path = root/'appliances'/(receipt['vehicle']+'.json')
            if (not path.is_file()
                    or read(path).get('business_orders', {}).get('closed', {}).get(receipt['request']) != token):
                errors.append([key, '车端重启存档缺少原受理号的终结标记'])
    for path in sorted((root / 'appliances').glob('V*.json')):
        s = read(path)
        group = s.get('zone') or 'shared'
        if s['inventory'] and (group not in stock or s['inventory']['revision'] > stock[group]['revision']):
            stock[group] = s['inventory']
        if s['state'].get('cargo') is not None:
            vehicle_stock[path.stem] = s['state']['cargo']
    initial = {k: v for row in stock.values() for k, v in row['initial'].items()}
    final = {k: v for row in stock.values() for k, v in row['contents'].items()}
    if stock and sorted(initial.values()) != sorted([*vehicle_stock.values(), *final.values()]):
        errors.append(['库存标签不守恒'])
    if stock:
        model, forks = dict(initial), {}
        for ev in sorted(effects, key=lambda x: x['ns']):
            v, s = ev['vehicle'], ev['station']
            if ev['event'] == 'loaded':
                if v in forks or s not in model or model.get(s) != ev['cargo'] or ev['kg'] <= 0:
                    errors.append([v, s, '取货证据冲突'])
                forks[v] = model.pop(s, None)
            if ev['event'] == 'unloaded':
                if s in model or v not in forks or ev['cargo'] is not None or ev['kg'] != 0:
                    errors.append([v, s, '卸货证据冲突'])
                model[s] = forks.pop(v, None)
        if model != final or forks != vehicle_stock:
            errors.append(['执行日志与车端库存不一致'])
    summary = dict(
        total=len(tests),
        states=counts,
        completed=counts['succeeded'],
        extra=len(dispatch) - len(tests),
        browser=len(timings),
        no_browser=len(tests) - len(timings),
        missing_ack=sum(r['ms'] is None for r in timings),
        timely=sum(r['within'] for r in timings),
        response_ms=stats(r['ms'] for r in timings),
        worst=next((r['id'] for r in sorted(timings, key=lambda r: r['ms'] or 0, reverse=True)), None),
        conflict_count=len(conflicts),
        conflict_ms=stats(c['ms'] for c in conflicts),
        conflict_timely=sum(c['within'] for c in conflicts),
        locks=Counter(c['phase'] for c in cases if c.get('kind') != 'idle_release'),
        relocations=Counter(c['phase'] for c in cases if c.get('kind') == 'idle_release'),
        original_control_ms=stats(c['original_ms'] for c in conflicts),
        missing_control=sum(c['ms'] is None for c in conflicts),
        intent_batches=len(intents),
        accepted_payloads=sum(x['captured_moves'] for group in batches.values() for x in group),
        appended_batches=sum(bool(x['before']) for group in batches.values() for x in group),
        unaccepted=len(outstanding),
        accepted_batches=len(accepted),
        confirmed_by_13066=len(ack),
        confirmed_by_11900=sum(r['confirmation'] == '11900' for r in tests),
        wire_rx=len(request),
        segments=len(seen),
        effect_counts=operations,
        errors=len(errors),
    )
    return dict(
        summary=summary,
        service=service,
        errors=errors,
        missing_intents=sorted(outstanding),
        sources=sources,
        jobs=dispatch,
        workload=loads,
        finished=done,
        conflicts=conflicts,
        cases=cases,
        stock=dict(initial=initial, final=final, aboard=vehicle_stock),
        cargo=cargo,
        effects=effects,
    )


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    cli.add_argument('--output', type=Path)
    args = cli.parse_args()
    result = audit(args.root)
    if args.output:
        with args.output.open('x', encoding='utf8') as dest:
            json.dump(result, dest, ensure_ascii=False, indent=2)
    print(json.dumps(result['summary'], ensure_ascii=False))
    if result['errors']:
        print(result['errors'][:5])
        raise SystemExit(1)
