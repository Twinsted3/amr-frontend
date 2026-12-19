"""Exercise the isolated controller through the public API. No server or appliance imports."""
import argparse
import base64
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct

from robokit_protocol_trial import Scenario, reject


TEMPLATE = 'pallet/local.pallet'
SHELF = 'shelf/standard.shelf'
POLYGON = [dict(x=-2, y=0), dict(x=2, y=0), dict(x=0, y=3)]
STEPS = [
    (1675, 'projection', dict(type='setPoints', fileName=TEMPLATE, points=POLYGON)),
    (1901, 'start_battery', {}),
    (1902, 'stop_battery', {}),
    (1903, 'start_indicator', {}),
    (1904, 'stop_indicator', {}),
    (4357, 'shelf', dict(object_path=SHELF)),
    (6910, 'replay', dict(api_type='record_start')),
    (6910, 'replay', dict(api_type='record_end')),
    (6910, 'replay', dict(api_type='replay', filename='fixture', timestamp='')),
    (6910, 'replay', dict(api_type='replay_end')),
]


def content(f):
    return json.loads(f.read_text(encoding='utf8'))


def records(f):
    with f.open(encoding='utf8') as src:
        for line in src:
            yield json.loads(line)


def save(f, obj):
    with f.open('x', encoding='utf8') as out:
        json.dump(obj, out, ensure_ascii=False, indent=2)


def action(t, ticket, name, params):
    return t.command('device', ticket=ticket, action=name, parameters=params, map_id=t.mid,
                     revision=1, confirm=True, reason='isolated device check')


def view(t):
    return t.command('device_history')['records']


def verify_current(t, target):
    t.provision()
    old = t.operation(1675, 'projection', dict(type='getImage', fileName=TEMPLATE))
    run = []
    for i, (api, op, params) in enumerate(STEPS + [(4356, 'clear_shape', dict(object=target))]):
        ticket = 'confirm-' + str(i)
        row = action(t, ticket, op, params)
        t.record(dict(request=dict(ticket=ticket, action=op, parameters=params), response=row))
        assert row['api'] == api and row['state'] == 'verified' and row['confirmed'] is True, row
        a, b = row['feedback']['first'], row['feedback']['after']
        assert a['vehicle'] == b['vehicle'] == 'V1' and a['device'] == b['device'] == 'DEV-1'
        assert a['applied_sample'] < a['sample'] < b['sample'] and a['generation'] == b['generation'] == i + 1
        assert a['sequence'] == b['sequence'] == row['sequence']
        if api == 1675:
            assert old['imageBase64'] != row['result']['imageBase64']
            assert b['projection'] == [{k: str(v) for k, v in p.items()} for p in POLYGON]
        if api == 4356:
            assert not b[target]
            assert b['shelf'] == (SHELF if target == 'goods' else '')
            assert row['feedback']['region']['point'] == []
        run.append(dict(action=op, api=api, ticket=ticket, sequence=row['sequence'], detail=row['feedback']['detail']))
    assert len(view(t)) == 11 and all(r['state'] == 'verified' for r in view(t))
    assert '已使用' in reject(lambda: action(t, 'confirm-1', 'start_battery', {}))
    # Page 77 and 145 together with 1100 and the Message_Map schema from page 228.
    t.operation(4353, 'map_tags', dict(start=True))
    pages = [t.command('device', action='tags', parameters=dict(index=i, num=1)) for i in range(3)]
    assert [r['tag_page']['count'] for r in pages] == [1, 1, 0]
    assert [r['result']['tagPosList'][0]['tagValue'] for r in pages[:2]] == [101, 102]
    t.operation(4353, 'map_tags', dict(start=False))
    assert t.command('device', action='tags', parameters=dict(index=0, num=2))['tag_page']['count'] == 2
    t.operation(1676, 'recognize_file', dict(type='getRecoFilesName', fileExtension='pcd'))
    t.operation(1676, 'recognize_file', dict(type='recoFromFile', filesName=['bin.pcd'], recoModelPath=TEMPLATE))
    forbidden = ('audio_status','sounds','play_audio','pause_audio','resume_audio','stop_audio',
                 'upload_audio','download_audio','localized_audio')
    assert not set(forbidden).intersection(t.state()['vehicle']['operations'])
    for name in forbidden:
        assert '未授权' in reject(lambda: action(t, 'no-' + name, name, {}))
    # A writable user signal is not allowed to stand in for device observations.
    assert '字段' in reject(lambda: t.operation(6900, 'write_passthrough', dict(equipment_v1=dict(battery=True))))
    t.operation(6900, 'write_passthrough', dict(signal=dict(equipment_v1=dict(battery=True))))
    result = t.operation(1900, 'passthrough', {})
    assert result['equipment_v1']['battery'] is False and result['signal']['equipment_v1']['battery'] is True
    save(t.folder / 'tag-pages.json', pages)
    return run


def unsuccessful(t, case):
    t.provision()
    if case == 'wrong-ids':
        errors = [
            reject(lambda: t.operation(1676, 'recognize_file', dict(type='getRecoFilesName', fileExtension='jpg'))),
            reject(lambda: t.operation(1675, 'projection', dict(type='getImage', fileName=TEMPLATE))),
        ]
        assert all('响应序号或类型不匹配' in v for v in errors), errors
        return errors
    if case == 'not-installed':
        reason = reject(lambda: action(t, 'absent', 'start_battery', {}))
        assert '观测' in reason and not view(t)
        return [reason]
    if case == 'lost':
        initial = reject(lambda: action(t, 'lost', 'start_battery', {}))
        prior, = view(t)
        assert prior['state'] == 'unknown'
        checked = t.command('review_effect', ticket='lost')
        assert checked['state'] == 'verified' and checked['sequence'] == prior['sequence']
        assert checked['feedback']['after']['battery'] is True
        reject(lambda: t.command('review_effect', ticket='lost'))
        reject(lambda: action(t, 'lost', 'start_battery', {}))
        assert view(t)[0]['state'] == 'verified'
        return [initial, checked]
    checked = []
    for n, (_, action_name, params) in enumerate(STEPS + [(4356, 'clear_shape', dict(object='goods'))]):
        row = action(t, 'stuck-' + str(n), action_name, params)
        assert row['state'] == 'mismatch' and row['confirmed'] is False, row
        assert '执行记录' in row['feedback']['detail']
        checked.append(row)
    assert len(view(t)) == len(checked) and all(r['state'] == 'mismatch' for r in view(t))
    reject(lambda: t.command('review_effect', ticket='stuck-0'))
    return checked


def check_wire(path, case):
    # Read the independent receiver's raw frames, state log, and the stopped server's own ledger.
    packets = []
    for r in records(path / 'packets.jsonl'):
        b = base64.b64decode(r['frame'], validate=True)
        mark, version, seq, size, kind, source = struct.unpack('>BBHIHH', b[:12])
        assert mark == 90 and version == 2 and len(b) == size + 16 and r['vehicle'] == 'V1'
        packets.append((r['direction'], seq, kind, source, b[16:]))
    effects = list(records(path / 'effects.jsonl'))
    rx = Counter(op for direction, _, op, _, _ in packets if direction == 'rx')
    with closing(sqlite3.connect((path / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT o.ticket,o.state,o.api,o.sequence,f.intent,f.observed FROM rk_device_ops o '
                          'JOIN rk_device_feedback f ON f.ticket=o.ticket ORDER BY o.rowid').fetchall()
        assert not db.execute('SELECT 1 FROM rk_intents').fetchone()
    checked = []
    for ticket, status, op, sequence, raw, observed in rows:
        index, = [i for i, (direction, seq, api, _, _) in enumerate(packets)
                  if direction == 'rx' and api == op and seq == sequence]
        if op == 4356:
            assert not packets[index][4]
        before = json.loads(raw)['before']
        sample, = [r for r in effects if r['sequence'] == sequence and r['op'] == op]
        reports = [(i, json.loads(payload)['equipment_v1'])
                   for i, (direction, _, api, src, payload) in enumerate(packets)
                   if direction == 'tx' and api == 11900 and src == 1900]
        assert any(i < index and value == before for i, value in reports)
        if case == 'stalled':
            assert status == 'mismatch' and sample['observer']['generation'] == 0
            assert any(s == sequence and src == op and json.loads(body).get('ret_code', 0) == 0
                       for d, s, _, src, body in packets if d == 'tx')
        else:
            assert status == 'verified'
            after = json.loads(observed)['after']
            assert sample['observer']['generation'] == before['generation'] + 1 == after['generation']
            assert any(i > index and value == after for i, value in reports)
            for k in ('shelf', 'goods', 'battery', 'indicator'):
                assert sample[k] == after[k]
            if op == 1675:
                assert sample['projection'][TEMPLATE] == after['projection']
            if op == 6910:
                assert after['trace'] == ('playing' if sample['trace'] == 'replay'
                                          else 'recording' if sample['trace'] else 'idle')
        checked.append(dict(ticket=ticket, state=status, api=op, seq=sequence, request_line=index + 1))
    if case in ('shelf', 'goods', 'stalled'):
        assert len(checked) == 11
    if case in ('shelf', 'goods'):
        assert rx[4356] == 1 and rx[1901] == 1 and rx[6910] == 4 and rx[1675] == 3
        assert not set(rx).intersection({1850, 6000, 6010, 6011, 6012, 6030, 6031, 6033, 6034})
        assert rx[4353] == 2 and rx[1665] == 4
        if case == 'goods':
            assert any(k == 9301 for d, _, k, _, _ in packets if d == 'tx')
            assert all(k == (11676 if src == 1676 else 11672) for d, _, k, src, _ in packets
                       if d == 'tx' and src in (1675, 1676))
    elif case == 'lost':
        assert rx[1901] == 1 and len(checked) == 1
        assert not any(src == 1901 for d, _, _, src, _ in packets if d == 'tx')
    elif case == 'not-installed':
        assert rx[1901] == 0 and not checked
    elif case == 'wrong-ids':
        assert rx[1676] == rx[1675] == 1 and not checked
    return dict(orders=checked, reads=rx[1900], packets=len(packets))


def exercise(folder, case, base, http):
    t = Scenario(folder, base, http)
    cfg = content(t.config)
    row = cfg['vehicles'][0]
    # Voice is managed by the vehicle. The dispatch acceptance profile never requests an audio service.
    row['interfaces'] = [g for g in row['interfaces'] if g not in ('sounds', 'draft_sound')]
    if case in ('goods', 'stalled'):
        row['shape_target'] = 'goods'
        t.controller_args[t.controller_args.index('--draft') + 1] = 'goods'
    if case in ('goods', 'wrong-ids'):
        t.controller_args += ['--projection-reply', '11672', '--recognition-reply', '11676']
    if case == 'goods':
        row.update(recognition_reply=11676, projection_reply=11672, push_id=9301)
        t.controller_args += ['--push-id', '9301']
    if case == 'stalled':
        for item in '1675 1901 1902 1903 1904 4356 4357 record_start record_end replay replay_end'.split():
            t.controller_args += ['--stalled-effect', item]
    if case == 'lost':
        t.controller_args += ['--lost-effect', '1901']
    if case == 'not-installed':
        t.controller_args.remove('--equipment-observer')
    t.config.write_text(json.dumps(cfg, indent=2), encoding='utf8')
    with t:
        outcome = verify_current(t, case) if case in ('shelf', 'goods') else unsuccessful(t, case)
        save(folder / 'observed.json', outcome)
    return check_wire(folder, case)


if __name__ == '__main__':
    cases = ['shelf', 'goods', 'stalled', 'lost', 'not-installed', 'wrong-ids']
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--base', type=int, default=43204)
    parser.add_argument('--http', type=int, default=18832)
    parser.add_argument('--cases', nargs='+', choices=cases, default=cases)
    parser.add_argument('--review', action='store_true')
    args = parser.parse_args()
    if not __debug__ or len(set(args.cases)) != len(args.cases):
        parser.error('需开启 Python 断言，场景不可重复')
    root = args.folder.resolve()
    if not args.review:
        root.mkdir(parents=True)
    summary = {}
    for offset, case in enumerate(args.cases):
        folder = root / case
        result = check_wire(folder, case) if args.review else exercise(
            folder, case, args.base + 100 * offset, args.http + offset
        )
        summary[case] = result
        print(case, len(result['orders']), 'observed writes,', result['reads'], 'observer reads')
    if args.review:
        assert all(content(root / 'summary.json')[case] == v for case, v in summary.items())
    else:
        save(root / 'summary.json', summary)
