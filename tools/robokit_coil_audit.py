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
        for event in data.get('events') or []:
            stamp = round(event['ms'] * 1e6) + offset
            if event['event'] in ('form', 'submitted', 'execute'):
                for key in event['ids']:
                    if key:
                        submits.setdefault(key, (stamp, uncertainty))
            elif event['event'] == 'shown' and event.get('received'):
                shown.setdefault(event['id'], round((event.get('afterPaint') or event['ms']) * 1e6) + offset)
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
    accepted, ack, other = {}, {}, {}
    for event in records(root.glob('run-*/accepted-*.jsonl')):
        key = event['ids'][0]
        if key in accepted:
            errors.append([key, '重复入队'])
        accepted[key] = event
    for event in records(root.glob('run-*/replies-*.jsonl')):
        if event.get('ret_code'):
            continue
        if event['op'] == 3066 and event['reply'] == 13066:
            ack.setdefault(event['ids'][0], event)
        if event['op'] == 1110 and event['reply'] == 11110:
            for k, v in zip(event['ids'], event['states']):
                if v in (1, 2, 3, 4):
                    other.setdefault(k, event)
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
        send = next((s for s in by_id[key].get('wire_sends', []) if s['task_id'] == k), {})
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
                issued=send.get('output_ns'),
                before_send=send.get('begin_send_ns'),
                enter=admission['accepted_ns'],
                reply_ns=send.get('reply_ns'),
                feedback_ns=send.get('feedback_ns'),
                ack=confirm and confirm['sent_ns'],
                kind='13066' if response else '1110' if confirm else 'missing',
                before=admission.get('before', []),
                depth=admission.get('depth', 0),
                states=admission.get('positions'),
            )
        )
    for k in accepted.keys() - by_task.keys():
        errors.append([k, '控制器收到无授权指令'])
    for row in records(root.glob('run-*/motion*.jsonl')):
        event = row['event']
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
            'charge-increase',
            'undocked',
            'rpc-6005',
        ):
            effects.append(dict(job=job, **row))
        motions[key].setdefault(event, row['ns'])
    dispatch, loads, done = [], Counter(), Counter()
    seen = set()
    for j in jobs:
        k = j['id']
        records_for_job = batches[k]
        start, error = submits.get(k, (None, None))
        a = next((r for r in records_for_job if r['ack']), {})
        if not a and records_for_job:
            a = records_for_job[0]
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
            if batch['before'] and starts:
                prior = [motions[q].get('completed') for q in batch['before']]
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
                assigned_ms=duration(j.get('planned_ns'), start),
                accepted_ms=duration(a.get('enter'), start),
                confirmation=a.get('kind'),
                ms=ts,
                within=ts is not None and ts >= 0 and ts + error / 1e6 <= 1000,
                server_ack_ms=duration(a.get('reply_ns') or a.get('feedback_ns'), start),
                displayed_ms=duration(shown.get(k), start),
                first_movement_ms=duration(first_move, start),
                complete_ms=duration(
                    j.get('complete_ns') or (max(completions) if completions else None), start
                ),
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
    for c in conflicts:
        job = by_id[c['job']]
        s = next((x for x in job.get('wire_sends', []) if x['output_ns'] >= c['detected_ns']), {})
        confirmed = s.get('task_id') in accepted
        c['output_ns'] = s.get('output_ns') if confirmed else None
        c['confirmed_ns_tcp'] = ack.get(s.get('task_id'), {}).get('sent_ns')
        c['ms'] = duration(c['output_ns'], c['detected_ns'])
    stock = {}
    vehicle_stock = {}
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
        conflict_timely=sum(c['ms'] is not None and 0 <= c['ms'] <= 100 for c in conflicts),
        locks=Counter(c['phase'] for c in cases),
        intent_batches=len(intents),
        unaccepted=len(outstanding),
        accepted_batches=len(accepted),
        confirmed_by_13066=len(ack),
        wire_rx=len(request),
        segments=len(seen),
        effect_counts=operations,
        errors=len(errors),
    )
    return dict(
        summary=summary,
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
