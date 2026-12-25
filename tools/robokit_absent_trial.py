"""The local deployment permits the named operation. The independent appliance lacks it.
Run from a complete source tree. Keep both HTTP evidence and matched controller rejection frames.
"""
from pathlib import Path
from contextlib import closing
import argparse
import base64
import json
import sqlite3
import time
import traceback
from robokit_protocol_trial import Scenario, frame_start
from robokit_permission_trial import inputs, save


def lines(p):
    with p.open(encoding='utf8') as s:
        for l in s:
            yield json.loads(l)


def inspect(root, expected):
    observed = []
    for n, r in enumerate(lines(root / 'packets.jsonl'), 1):
        packet = base64.b64decode(r['frame'], validate=True)
        assert packet[0] == 90 and len(packet) == int.from_bytes(packet[4:8], 'big') + 16
        observed.append((n, r, packet))
    ops = {}
    with closing(sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        for ticket, api, state, seq in db.execute('select ticket,api,state,sequence from rk_device_ops'):
            assert state == 'rejected' and ticket not in ops
            ops[ticket] = (api, seq)
        assert db.execute('select count(*) from rk_intents').fetchone()[0] == 0
        assert db.execute('select count(*) from rk_jobs').fetchone()[0] == 0
    seen = []
    for item in lines(root / 'unavailable.jsonl'):
        sample = item['sample']
        api = item['api']
        assert item['status'] == 409 and f'{api} 返回错误 40000' in item['reason'], item
        requests = [
            (n, r, p)
            for n, r, p in observed
            if r['direction'] == 'rx'
            and int.from_bytes(p[8:10], 'big') == api
            and item['entry_ns'] <= r['time_ns'] <= item['returned_ns']
        ]
        assert len(requests) == 1, (sample, len(requests))
        req_line, request, body = requests[0]
        replies = [
            (n, r, p)
            for n, r, p in observed
            if r['direction'] == 'tx'
            and r['client'] == request['client']
            and r['port'] == request['port']
            and p[:4] == body[:4]
            and int.from_bytes(p[10:12], 'big') == api
            and request['time_ns'] <= frame_start(r) <= item['returned_ns']
        ]
        assert len(replies) == 1, (sample, api, len(replies))
        resp_line, reply, data = replies[0]
        code = json.loads(data[16:])['ret_code']
        assert code == 40000
        seq = int.from_bytes(body[2:4], 'big')
        if item['write']:
            assert ops.pop(item['ticket']) == (api, seq)
        seen.append(
            dict(
                sample=sample,
                api=api,
                action=item['action'],
                write=item['write'],
                ticket=item['ticket'],
                request_row=req_line,
                response_row=resp_line,
                sequence=seq,
                reply=int.from_bytes(data[8:10], 'big'),
                status=item['status'],
                code=code,
                tx_begin_ns=reply.get('tx_begin_ns'),
                tx_logged_ns=reply['time_ns'],
                http_returned_ns=item['returned_ns'],
            )
        )
    assert not ops and [v['sample'] for v in seen] == expected
    assert not (root / 'effects.jsonl').stat().st_size and not (root / 'accepted-0.jsonl').stat().st_size
    save(root / 'checks.json', seen)
    return seen


def run_one(folder, group, base, http):
    chosen = [
        (n, row)
        for n, row in enumerate(inputs(), 1)
        if (
            'legacy' if row[0] == 4356 and row[2].get('object') == 'goods' else 'write' if row[-1] else 'read'
        )
        == group
    ]
    assert chosen
    t = Scenario(folder, base, http, group == 'legacy')
    t.controller_args += ['--without', *sorted(set(row[0] for n, row in chosen))]
    t.controller_args += ['--motion-log', folder / 'motion.jsonl']
    if group == 'write':
        # 4357 is also absent. Start with a real selected shelf so the 4356 clear has a valid precondition.
        t.controller_args += ['--initial-shelf']
        # The case removing an inactive copy must not target the commissioned map.
        old = {
            'header': {'mapName': 'standby_copy', 'version': '1.0.6'},
            'advancedPointList': [],
            'advancedCurveList': [],
        }
        save(folder / 'inactive.smap', old)
        t.controller_args += ['--stored-map', 'V1=' + str(folder / 'inactive.smap')]
    with t:
        t.provision()
        save(folder / 'initial.json', t.state())
        with (folder / 'unavailable.jsonl').open('x', encoding='utf8') as out:
            for sample, (api, action, param, raw, write) in chosen:
                if api == 4012:
                    param = {'map_name': 'standby_copy'}
                ticket = 'missing-' + str(sample)
                request = dict(
                    reason='isolated fixture',
                    revision=1,
                    ticket=ticket,
                    action=action,
                    parameters=param,
                    confirm=True,
                    map_id=t.mid,
                )
                if raw:
                    request['attachment'] = base64.b64encode(raw).decode('ascii')
                when = time.perf_counter_ns()
                try:
                    result = t.command('device', **request)
                except ValueError as exc:
                    code, detail = exc.args
                    message = json.loads(detail)['error']
                    entry = dict(
                        sample=sample,
                        api=api,
                        action=action,
                        write=write,
                        entry_ns=when,
                        returned_ns=time.perf_counter_ns(),
                        ticket=ticket,
                        status=code,
                        reason=message,
                        request=request,
                    )
                    print(json.dumps(entry, ensure_ascii=False), file=out, flush=True)
                    if code != 409 or f'{api} 返回错误 40000' not in message:
                        print('unexpected', sample, api, code, message[:120])
                else:
                    raise AssertionError((sample, api, 'should be refused'))
        assert t.command('status')['identity_matches']
        end = t.state()
        save(folder / 'final.json', end)
        assert not end['error'] and not end['tasks'] and end['vehicle']['owned']
    return inspect(folder, [n for n, _ in chosen])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dest', type=Path)
    parser.add_argument('--base', type=int, default=47204)
    parser.add_argument('--http', type=int, default=18753)
    args = parser.parse_args()
    if not __debug__:
        parser.error('audit assertions require Python without -O')
    root = args.dest.resolve()
    root.mkdir(parents=True)
    totals = {}
    for i, name in enumerate(('read', 'write', 'legacy')):
        try:
            checked = run_one(root / name, name, args.base + 100 * i, args.http + i)
            totals[name] = dict(checked=len(checked), api_ids=sorted(set(row['api'] for row in checked)))
            print(name, totals[name]['checked'], 'controlled refusals')
        except Exception as exc:
            totals[name] = dict(error=repr(exc))
            traceback.print_exc()
        save(root / 'summary.json', totals)
    assert sum(d.get('checked', 0) for d in totals.values()) == len(list(inputs()))
