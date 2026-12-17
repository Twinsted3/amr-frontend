"""Supplementary channels from the scan/map appendices. All samples are locally generated."""
import argparse
import base64
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import struct
import time
from urllib.request import urlopen, Request
from urllib.error import HTTPError
import zipfile

from robokit_order_trial import Orders
from robokit_trial import roster, wait, layout

# A local test contract only. The 3D attachment never assigns an official 1780 response ID.
PRIVATE_REPLY = 50178


def model(name='spatial', *, header=None, invalid=False):
    doc = layout(1)
    doc['header']['mapName'] = name
    doc['local_fixture'] = {'unknown': [3, 4]}
    header = (header or name).encode('utf8')
    head = b'\x0a\x063D-Map\x12' + bytes([len(header)]) + header
    point = b'\x09' + struct.pack('<d', float('nan') if invalid else 1.25) + b'\x11' + struct.pack('<d', 0.5)
    protobuf = b'\x12' + bytes([len(head)]) + head + b'\x1a' + bytes([len(point)]) + point + b'\x88\x01\x07'
    return {
        'info.json': json.dumps(dict(zipName=name, origin='independent-map')).encode(),
        '0.smap': json.dumps(doc).encode(),
        '0.3dsmap': protobuf,
    }


def bundle(files):
    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as target:
        for filename, payload in files.items():
            target.writestr(filename, payload)
    return buf.getvalue()


def upload(t, raw, *, allow=True):
    req = Request(t.url + '/api/field/maps/spatial', raw, {'Content-Type': 'application/octet-stream'})
    try:
        with urlopen(req, timeout=20) as r:
            value = json.load(r)
        assert allow, 'unsupported map accepted'
        return value
    except HTTPError as exc:
        if allow:
            raise ValueError(exc.code, exc.read().decode()) from exc
        assert exc.code == 409
        note = json.load(exc)['error']
        t.record('rejected archive', len(raw), note)
        return note


def export(t, path):
    with urlopen(t.url + path, timeout=20) as r:
        return r.read()


def prohibited(fn):
    try:
        fn()
    except ValueError as exc:
        assert exc.args[0] == 409
        return str(exc)
    raise AssertionError('unverified operation succeeded')


def instance(folder, case, num):
    t = Orders(folder / case, 1, 30304 + num * 100, 18313 + num)
    cfg = roster(1, t.base)
    row = cfg['vehicles'][0]
    if case == 'legacy':
        row.update(version=1, legacy_scan_udp=True)
        t.controller_args += ['--version', 1, '--legacy-scan-udp']
    elif case not in ('current', 'unsupported'):
        row.update(interfaces=['localization', 'resources', 'diagnostics'], raw_index_reply=PRIVATE_REPLY)
        t.controller_args += [
            '--spatial-maps',
            '--raw-index-reply',
            PRIVATE_REPLY + 1 if case == 'wrong-reply' else PRIVATE_REPLY,
        ]
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    return t


def exercise(t, case):
    t.command('acquire')
    wait(lambda: t.state()['vehicle']['owned'])
    if case == 'unsupported':
        rejected = [
            prohibited(lambda: t.command('scan', slam_type=4)),
            upload(t, bundle(model()), allow=False),
        ]
        assert not t.state()['scan']
        return dict(rejected=rejected)
    if case == 'archive':
        original = bundle(model())
        (t.folder / 'original.smap').write_bytes(original)
        negative = [
            upload(t, bundle(data), allow=False)
            for data in (
                {**model(), '../unsafe': b'forbidden'},
                model(header='mismatch'),
                model(invalid=True),
                {**model(), '0.3dsmap': b'\x1a\x10\x08'},
                {**model(), 'info.json': b'{}'},
            )
        ]
        item = upload(t, original)
        assert item['spatial']['points'] == 1
        a = item['id']
        assert export(t, f'/api/maps/{a}/file') == original
        doc = t.api(f'maps/{a}/edit')['map']
        assert doc['local_fixture'] == {'unknown': [3, 4]}
        doc['header']['mapName'] = 'spatial_b'
        doc['advancedPointList'][0]['dir'] = 0.2
        b = t.api(f'maps/{a}/edit', dict(map=doc, use=True))['id']
        revised = export(t, f'/api/maps/{b}/file')
        (t.folder / 'revised.smap').write_bytes(revised)
        with zipfile.ZipFile(BytesIO(revised)) as z:
            assert json.loads(z.read('0.smap')) == doc
            assert z.read('0.3dsmap') == model('spatial_b')['0.3dsmap']
            assert json.loads(z.read('info.json')) == dict(zipName='spatial_b', origin='independent-map')
        assert export(t, f'/api/maps/{a}/file') == original
        for mid in (a, b, b):
            t.api('field/map-application', dict(id=mid))
            t.command('locate', station='A1', map_id=mid)
            wait(lambda: t.api('health')['eligible'] == 1)
        t.mid = b
        t.orders([dict(id='return', target='B1')])
        job = t.task('return', 'succeeded')
        assert job['map_id'] == b
        with sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True) as db:
            assert db.execute('SELECT count(*) FROM rk_spatial_receipts').fetchone()[0] == 2
        return dict(rejected=negative, maps=[a, b], audit=t.verify())
    mode = 2 if case in ('legacy', 'current') else 3 if case == 'offline' else 4
    state = t.command('scan', slam_type=mode, real_time=mode == 2 or case in ('realtime', 'wrong-reply'))
    if mode in (2, 4):

        def sample():
            row = t.state()['vehicle']['map_log']['session']
            return row if row['received'] >= 4 and (row['points3d'] if mode == 4 else row['beams']) else None

        stream = wait(sample, 6)
        assert stream['invalid'] == 0
        assert stream['protocol'] == ('UDP' if case == 'legacy' else 'TCP 17002')
    else:
        stream = t.state()['vehicle']['map_log']['session']
        assert not stream['received']
    files = []
    if mode == 4:
        if case == 'wrong-reply':
            note = prohibited(lambda: t.command('rawmaps', ticket=state['ticket']))
            assert t.state()['scan']['next'] == 0
        else:
            prohibited(lambda: t.command('rawmaps', ticket='old'))
            info = t.command('rawmaps', ticket=state['ticket'])
            assert info['next'] == 2 and len(info['files']) == 2
            for index, entry in enumerate(info['files']):
                blob = export(t, f"/api/field/scan-files/{state['ticket']}/{index}")
                with zipfile.ZipFile(BytesIO(blob)) as raw:
                    data = raw.read(raw.namelist()[0])
                # Independently check the named lidar and the first packed x coordinate.
                assert data[:7] == b'\x3a\x05lidar' and data[7] == 82
                assert data[18:20] == b'\x12\x0c' and struct.unpack('<3f', data[20:32]) == (1.0, 2.0, 3.0)
                assert entry['points3d'] == 3
                (t.folder / entry['name']).write_bytes(blob)
                files.append(entry)
            assert t.command('rawmaps', ticket=state['ticket'])['files'] == []
    t.command('finish')
    end = t.command('result')
    count = t.state()['vehicle']['map_log']['session']['received']
    time.sleep(0.25)
    assert count == t.state()['vehicle']['map_log']['session']['received']
    assert not t.state()['scan']
    return dict(
        mode=mode,
        samples=stream,
        files=files,
        result=end,
        error_sample=note if case == 'wrong-reply' else None,
    )


def inspect(t, case):
    history = []
    for raw in (t.folder / 'wire.jsonl').read_text(encoding='utf8').splitlines():
        row = json.loads(raw)
        packet = base64.b64decode(row['frame'])
        if row['direction'] == 'udp':
            assert row['port'] == 19210 and packet[:1] in (b'\x32', b'\x3a')
            history.append(('udp', 0, packet))
            continue
        assert packet[0] == 0x5A and len(packet) == 16 + int.from_bytes(packet[4:8], 'big')
        history.append((row['direction'], int.from_bytes(packet[8:10], 'big'), packet[16:]))
    sent = [k for direction, k, _ in history if direction == 'rx']
    if case == 'archive':
        assert sent.count(2025) == 2 and sent.count(2022) == 1 and 4010 not in sent
        assert [payload for d, k, payload in history if d == 'rx' and k == 2025] == [
            (t.folder / name).read_bytes() for name in ('original.smap', 'revised.smap')
        ]
    if case in ('current', 'legacy', 'realtime', 'attachment', 'wrong-reply'):
        assert sent.count(6100) == sent.count(6101) == 1
        records = [p for d, k, p in history if d == 'udp' or k == 17002]
        assert len(records) >= 4
        assert any(d == 'udp' for d, _, _ in history) == (case == 'legacy')
        assert any(k == 17002 for d, k, _ in history) == (case != 'legacy')
    if case == 'unsupported':
        assert 6100 not in sent and 2025 not in sent
    if case in ('realtime', 'attachment', 'wrong-reply'):
        assert [json.loads(p)['index'] for d, k, p in history if d == 'rx' and k == 1780] == (
            [0] if case == 'wrong-reply' else [0, 2]
        )
    return len(history)


if __name__ == '__main__':
    cases = [
        'current',
        'legacy',
        'realtime',
        'attachment',
        'offline',
        'wrong-reply',
        'unsupported',
        'archive',
    ]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=cases, default=cases)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    results = {}
    for n, case in enumerate(args.cases):
        try:
            with instance(args.folder, case, n) as t:
                data = exercise(t, case)
            data['observations'] = inspect(t, case)
            results[case] = data
            print(case, 'OK', flush=True)
        except Exception as exc:
            import traceback

            traceback.print_exc()
            results[case] = dict(error=str(exc))
        (args.folder / 'summary.json').write_text(
            json.dumps(results, indent=2, ensure_ascii=False), encoding='utf8'
        )
    if any('error' in row for row in results.values()):
        raise SystemExit(1)
