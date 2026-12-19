"""Isolated black-box operator and byte audit. No imports from the server or controller implementation."""
import argparse
import base64
from collections import Counter
from contextlib import closing
import io
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import wave

from robokit_trial import Trial, layout, roster, wait, ROOT

OPTIONS = (
    'diagnostics sensors robot_calibration calibration_inventory camera_images io bin tools localization '
    'routes debug_route saved_chain shelf containers '
    'obstacles push_config alerts sounds resources recognition signals geo trace draft_recognition '
    'draft_shape draft_tag draft_sound'
).split()
# Request ID, operator action, optional arguments, one required fixture response key.
# Each record is checked independently of the service's operation registry.
QUERIES = [
    (1001, 'clients', {}, '19204'),
    (1002, 'runtime', {}, 'odo'),
    (1008, 'brake', {}, 'brake'),
    (1009, 'lasers', {'return_beams3D': True}, 'lasers'),
    (1011, 'areas', {}, 'area_ids'),
    (1013, 'io', {}, 'DI'),
    (1014, 'imu', {}, 'yaw'),
    (1015, 'rfid', {}, 'rfids'),
    (1016, 'ultrasonic', {}, 'ultrasonic_nodes'),
    (1017, 'pgv', {}, 'pgvs'),
    (1018, 'encoders', {}, 'motor_encoder'),
    (1019, 'obstacles', {}, 'user_objects'),
    (1023, 'calibration', {}, 'calib2_status'),
    (1024, 'tracking', {}, 'tracking_status'),
    (1026, 'task_list', {}, 'tasklist_status'),
    (1031, 'hook', {}, 'hook_enable'),
    (1040, 'motors', dict(motor_names=['lift']), 'motor_info'),
    (1061, 'ownership_history', {}, 'lock_history'),
    (1071, 'registers', {'4x': [110, 111]}, '4x'),
    (1100, 'summary', dict(keys=['is_stop', 'x', 'fork']), 'fork'),
    (1101, 'motion_summary', {}, 'vx'),
    (1102, 'power_summary', {}, 'battery_level'),
    (1105, 'depth', dict(sensors=dict(depth_cameras=['camera'])), 'base64'),
    (1303, 'path_between', dict(source_id='A1', target_id='B1'), 'list'),
    (1310, 'station_bins', dict(stations=['P', 'D']), 'stations'),
    (1400, 'parameters', dict(plugin='MoveFactory', param='MaxAcc'), 'MoveFactory'),
    (1500, 'model', {}, 'model'),
    (1509, 'calibration_devices', {}, 'calib_list'),
    (1510, 'robot_calibration_status', {}, 'calib_status'),
    (1506, 'scripts', dict(type='module'), 'list'),
    (1507, 'script_details', dict(type='module'), 'list'),
    (1508, 'script_args', dict(type='module', relative_path='fixture/inspect.py'), 'default_args'),
    (1513, 'cost_map', {}, 'base64'),
    (1665, 'tags', dict(index=0, num=2), 'header'),
    (1668, 'camera_image', dict(type='2D_image'), 'base64'),
    (1668, 'camera_image', dict(type='2D_recognition', tag='pallet/local.pallet'), 'base64'),
    (1668, 'camera_image', dict(type='recognize_all', tag='chargerspot/fork.chargerspot'), 'base64'),
    (1676, 'recognize_file', dict(type='getRecoFilesName', fileExtension='pcd'), 'filesName'),
    (
        1676,
        'recognize_file',
        dict(type='recoFromFile', filesName=['bin.pcd'], recoModelPath='pallet/local.pallet'),
        'results',
    ),
    (1760, 'gnss', {'id': 'gps'}, 'alive'),
    (1761, 'gnss_list', {}, 'list'),
    (1798, 'resources', dict(path='shelf'), 'entries'),
    (1800, 'download_resource', dict(file_path='shelf/standard.shelf'), 'base64'),
    (1803, 'observed_bins', {}, 'bins'),
    (1850, 'audio_status', {}, 'sound_name'),
    (1900, 'passthrough', {}, None),
    (3053, 'path_to', dict(id='B1', return_stations=True), 'path'),
    (3101, 'saved_status', dict(with_robot_status=True), 'robot_status'),
    (3115, 'saved_chains', {}, 'tasklists'),
    (6031, 'download_audio', dict(name='arrival'), 'bytes'),
    (6033, 'sounds', {}, 'audios'),
]


def wav():
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as output:
        output.setparams((1, 2, 8000, 0, 'NONE', 'test'))
        output.writeframes(bytes(1600))
    return buffer.getvalue()


def writes(shape):
    rect = dict(x1=2, y1=10, x2=3, y2=10, x3=3, y3=12, x4=2, y4=12)
    return [
        (1675, 'projection', dict(type='getImage', fileName='pallet/local.pallet')),
        (
            1675,
            'projection',
            dict(
                type='setPoints',
                fileName='pallet/local.pallet',
                points=[dict(x=0, y=0), dict(x=1, y=1), dict(x=0, y=1)],
            ),
        ),
        (1799, 'upload_resource', dict(file_path='shelf/extra.shelf'), b'{"className":"shelf","size":1}'),
        (1901, 'start_battery', {}),
        (1902, 'stop_battery', {}),
        (1903, 'start_indicator', {}),
        (1904, 'stop_indicator', {}),
        (3106, 'run_saved', dict(name='station_check')),
        (4091, 'global_push', dict(interval=150, persistent=False, excluded_fields=['slowed'])),
        (9300, 'session_push', dict(interval=75, excluded_fields=['maps'])),
        (4151, 'clear_motor', dict(motor_name='drive')),
        (4350, 'body_obstacles', dict(rect, name='local')),
        (4351, 'world_obstacles', [dict(rect, name='world'), dict(rect, name='extra')]),
        (4352, 'remove_obstacles', [dict(name='extra'), dict(name='world'), dict(name='local')]),
        (4353, 'map_tags', dict(start=True)),
        (4353, 'map_tags', dict(start=False)),
        (4357, 'shelf', dict(object_path='shelf/standard.shelf')),
        (4356, 'clear_shape', dict(object=shape)),
        (4802, 'warning', dict(msg='Test warning')),
        (4803, 'clear_warning', {}),
        (4800, 'error', dict(msg='Test error')),
        (4801, 'clear_error', {}),
        (4800, 'error', dict(msg='Resolved test error')),
        (4009, 'clear_errors', dict(error_codes=[52900])),
        (6001, 'output', dict(id=1, status=True)),
        (6002, 'outputs', [dict(id=1, status=False), dict(id=2, status=True)]),
        (6003, 'relay', dict(status=True)),
        (6003, 'relay', dict(status=False)),
        (6020, 'virtual_input', dict(id=1, status=True)),
        (6030, 'upload_audio', dict(name='test'), wav()),
        (6034, 'localized_audio', dict(name='test', language='enUs'), wav()),
        (6000, 'play_audio', dict(name='test', loop=True)),
        (6010, 'pause_audio', {}),
        (6011, 'resume_audio', {}),
        (6012, 'stop_audio', {}),
        (6049, 'peripheral', dict(id=0, data=10)),
        (6049, 'peripheral', dict(peripheral_data=[dict(id=1, data=65535)])),
        (6080, 'reset_cargo', {}),
        (6086, 'write_registers', {'4x': {'110': 8, '112': 23}}),
        (6804, 'bind_goods', dict(goods_id='parcel', container_name='tray1', desc='lab')),
        (6801, 'unbind_goods', dict(goods_id='parcel')),
        (6804, 'bind_goods', dict(goods_id='parcel', container_name='tray1', desc='lab')),
        (6802, 'empty_container', dict(container_name='tray1')),
        (6804, 'bind_goods', dict(goods_id='parcel', container_name='tray2', desc='lab')),
        (6803, 'empty_containers', {}),
        (6900, 'write_passthrough', dict(signal={'example': 42})),
        (6901, 'detect_bins', dict(seq=200)),
        (6910, 'replay', dict(api_type='record_start')),
        (6910, 'replay', dict(api_type='record_end')),
        (6910, 'replay', dict(api_type='replay', filename='fixture', timestamp='')),
        (6910, 'replay', dict(api_type='replay_end')),
        (3051, 'single_test', {'id': 'B1'}),
    ]


def reject(test):
    try:
        test()
    except ValueError as exc:
        assert exc.args[0] in (403, 409), exc
        return exc.args[1]
    raise AssertionError('invalid request was accepted')


class Scenario(Trial):
    def __init__(self, folder, base, http, legacy=False):
        super().__init__(folder, 1, base, http, speed=5)
        self.legacy = legacy
        self.shape = 'goods' if legacy else 'shelf'
        config = roster(1, base)
        config['vehicles'][0].update(interfaces=OPTIONS, shape_target=self.shape, equipment_feedback=True)
        self.controller_args = [
            '--wire-log',
            self.folder / 'packets.jsonl',
            '--draft',
            self.shape,
            '--equipment-observer',
            '--effect-log',
            self.folder / 'effects.jsonl',
        ]
        if legacy:
            config['vehicles'][0].update(
                version=1, push_id=9301, map_transfer='combined', legacy_location=True, map_suffix='.smap'
            )
            self.controller_args += ['--version', '1', '--legacy-location', '--push-id', '9301']
        self.config.write_text(json.dumps(config, indent=2), encoding='utf8')
        self.serial = 0

    def record(self, row):
        with (self.folder / 'http.jsonl').open('a', encoding='utf8') as output:
            print(json.dumps(row, ensure_ascii=False), file=output)

    def operation(self, op, name, params, raw=None):
        self.serial += 1
        data = dict(
            action=name,
            parameters=params,
            map_id=self.mid,
            revision=1,
            confirm=True,
            reason='isolated fixture',
            ticket=f'probe-{self.serial}',
        )
        if raw:
            data['attachment'] = base64.b64encode(raw).decode('ascii')
        try:
            response = self.command('device', **data)
        except Exception as exc:
            self.record(dict(request=data, error=str(exc)))
            raise
        self.record(dict(request=data, response=response))
        assert response['api'] == op and response.get('confirmed') is not False, (name, response)
        if op in (1675, 1901, 1902, 1903, 1904, 4356, 4357, 6910):
            assert response['state'] == 'verified' and response['confirmed'] is True, response
            if op != 1675 or params.get('type') == 'setPoints':
                assert response['feedback']['after']['sequence'] == response['sequence']
                assert response['feedback']['after']['api'] == op
        if op == 1509:
            devices = response['result']['calib_list']
            assert len(devices) == 2 and devices[0]['is_calibrated'] is True
            assert devices[1]['is_calibrated'] is False and 'confirmed' not in response
        if op == 1668:
            content = base64.b64decode(response['result']['base64'], validate=True)
            assert content.startswith(b'\x89PNG\r\n\x1a\n') and len(content) == response['result']['bytes']
            assert 'confirmed' not in response
        if op in (1510, 1023):
            field = 'calib_status' if op == 1510 else 'calib2_status'
            assert response['calibration'] == dict(field=field, status=0, desc='')
            assert response['result'][field] == dict(status=0, desc='')
        return response['result']

    def current(self, key, state):
        return wait(
            lambda: next((j for j in self.state()['tasks'] if j['id'] == key and j['state'] == state), None),
            25,
        )

    def fleet(self, operation, **options):
        return self.api('field/fleet/tasks', dict(map_id=self.mid, operation=operation, **options))

    def position(self, at='A1'):
        assert self.command('locate', station=at, angle=0.1, map_id=self.mid)['readback']
        wait(lambda: self.state()['vehicle']['station'] == at and self.api('health')['dispatch_ready'])

    def exercise(self):
        self.provision()
        if self.legacy:
            self.operation(4356, 'clear_shape', dict(object=self.shape))
            self.command('release')
            return
        for op, name, args, field in QUERIES:
            response = self.operation(op, name, args)
            if field:
                assert field in response, (op, response)
        for example in writes(self.shape):
            self.operation(*example)
        self.record({'rejections': self.negative()})
        assert self.state()['vehicle']['station'] == 'B1'
        self.fleet('close_path', path='A1-P', confirm=True)
        self.fleet('open_path', path='A1-P', confirm=True)
        self.command('status')
        self.command('verify')
        self.command('soft_stop')
        self.command('soft_reset', confirm=True)
        self.command('fork', height=0.42)
        self.command('fork_stop')
        wait(lambda: not self.state()['fork_request'])
        self.command('jog', direction='forward')
        self.command('stop')
        self.command('cancel_loc', map_id=self.mid)
        self.position()
        for mode, amt in (('translate', 0.25), ('rotate', 25), ('arc', 12)):
            self.command(mode, amount=amt, radius=2)
            self.command('cancel_debug')
            self.position()
        self.orders([dict(id='power', target='CP', exit='B1', type='charge')])
        self.current('power', 'succeeded')
        # Switch to another map with an intermediate stop and remove only the inactive old copy.
        doc = layout(1, True)
        doc['header']['mapName'] = 'next'
        self.mid = self.api('maps/' + str(self.mid) + '/edit', dict(map=doc, use=True))['id']
        self.api('field/map-application', dict(id=self.mid))
        self.position()
        self.operation(4012, 'remove_map', dict(map_name='plant'))
        self.orders([dict(id='cut', target='B1')])
        self.current('cut', 'executing')
        self.fleet('pause', id='cut')
        j = self.current('cut', 'paused')
        self.fleet('stop_after', id='cut', grant=j['grant'], task_id=j['segments'][0]['task_id'])
        self.current('cut', 'paused')
        self.fleet('resume', id='cut')
        assert self.current('cut', 'cancelled')['progress'] == [4, 6, 6]
        self.command('release')
        wait(lambda: not self.state()['vehicle']['owned'])
        self.command('acquire')
        wait(lambda: self.state()['vehicle']['owned'])
        # A roadway stop must be the final scenario here. The separate safety
        # exercise demonstrates independent parking and clearance after restart.
        self.orders([dict(id='stop', target='B1')])
        self.current('stop', 'executing')
        self.fleet('pause', id='stop')
        self.current('stop', 'paused')
        self.fleet('resume', id='stop')
        self.current('stop', 'executing')
        wait(lambda: not self.state()['vehicle']['station'])
        self.fleet('cancel', id='stop')
        job = self.current('stop', 'cancelled')
        assert self.state()['road_holds']['V1']['grant'] == job['grant']
        self.record(dict(road_hold=reject(lambda: self.position())))

    def negative(self):
        cases = [
            ('output', dict(id=1, status=True)),
            ('outputs', [dict(id=1, status=True), dict(id=2, status=1)]),
            ('upload_resource', dict(file_path='../x')),
            ('clear_shape', dict(object='goods')),
            ('global_push', dict(interval=100, excluded_fields=['current_lock'])),
            ('session_push', dict(interval=1)),
            ('write_registers', {'4x': {'10': 3}}),
            ('clear_errors', dict(error_codes=[1])),
            ('remove_map', dict(map_name='plant')),
            ('move_list', {}),
            ('single_test', {'id': 'P'}),
        ]
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as db:
            ticket = db.execute('SELECT ticket FROM rk_device_ops WHERE action="output"').fetchone()[0]
        failures = []
        for n, (op, args) in enumerate(cases):
            error = reject(
                lambda: self.command(
                    'device',
                    action=op,
                    parameters=args,
                    confirm=True,
                    revision=1,
                    map_id=self.mid,
                    ticket=ticket if n == 0 else f'reject-{n}',
                )
            )
            failures.append([op, args, error])
        return failures


def frame_start(row):
    """RX observation or start of a successful TX. Old recordings only have the later timestamp."""
    at = row['time_ns']
    if row['direction'] == 'tx':
        begin = row.get('tx_begin_ns', at)
        assert type(begin) is int and 0 <= begin <= at
        return begin
    return at


def wire_frames(folder):
    # Deliberately parse the header with offsets (not HEADER, struct, or the simulator's parser).
    requests, examples, pushes = {}, {}, Counter()
    count = 0
    for row in map(json.loads, (folder / 'packets.jsonl').open(encoding='utf8')):
        packet = base64.b64decode(row['frame'], validate=True)
        assert len(packet) >= 16 and packet[0] == 90 and packet[1] in (1, 2)
        number = int.from_bytes(packet[2:4], 'big')
        size = int.from_bytes(packet[4:8], 'big')
        message = int.from_bytes(packet[8:10], 'big')
        assert len(packet) == size + 16
        port = row['port']
        key = port, row['client'], number
        if row['direction'] == 'rx':
            assert key not in requests
            requests[key] = (message, packet, row['time_ns'])
        elif message in (19301, 9301, 17002):
            pushes[message] += 1
            if message in (19301, 9301):
                assert port == 19301 and json.loads(packet[16:])['vehicle_id'] == 'V1'
            else:
                assert port == 19210 and size
        else:
            op, request, ns = requests.pop(key)
            assert ns <= frame_start(row)
            assert int.from_bytes(packet[10:12], 'big') == op
            if op == 1509:
                assert port == 19204 and len(request) == 16 and message == 11509
                assert [x['device_name'] for x in json.loads(packet[16:])['calib_list']] == ['laser1', 'locCamera']
            if op == 1668:
                assert port == 19204 and message == 11668 and request[10:16] == bytes(6)
                assert json.loads(request[16:]) in [params for code, _, params, _ in QUERIES if code == 1668]
                assert packet[16:24] == b'\x89PNG\r\n\x1a\n'
            if op in (1510, 1023):
                assert port == 19204 and len(request) == 16 and request[10:] == bytes(6)
                assert message == {1510: 11510, 1023: 11023}[op]
                assert json.loads(packet[16:])['calib_status'] == dict(status=0, desc='')
            examples.setdefault(
                op,
                dict(
                    op=op,
                    channel=port,
                    reply=message,
                    version=packet[1],
                    request=base64.b64encode(request).decode('ascii'),
                    response=row['frame'],
                ),
            )
            count += 1
    assert not requests, requests.keys()
    return examples, dict(pushes), count


def read_exact(conn, n):
    result = bytearray()
    while len(result) < n:
        part = conn.recv(n - len(result))
        if not part:
            raise EOFError
        result.extend(part)
    return result


def unavailable(folder, examples, version, base):
    """Send successful fixture vectors to a controller with those RPCs physically absent."""
    folder.mkdir()
    log = folder / 'peer.log'
    output = folder / 'rejections.jsonl'
    with log.open('wb') as console:
        child = subprocess.Popen(
            [
                sys.executable,
                '-B',
                '-u',
                'console/sim/robokit_controller.py',
                '--base',
                str(base),
                '--version',
                str(version),
                '--without',
                *map(str, examples),
            ],
            cwd=ROOT,
            stdout=console,
            stderr=subprocess.STDOUT,
        )
        try:

            def ready():
                if child.poll() is not None:
                    raise RuntimeError(log.read_text(encoding='utf8', errors='replace'))
                return b'ready on loopback' in log.read_bytes()

            wait(ready, 12)
            with output.open('x', encoding='utf8') as stream:
                for op, example in sorted(examples.items()):
                    wire = base64.b64decode(example['request'])
                    assert wire[1] == version and int.from_bytes(wire[8:10], 'big') == op
                    assert child.poll() is None
                    with socket.create_connection(
                        ('127.0.0.1', base + example['channel'] - 19204), timeout=2
                    ) as conn:
                        conn.sendall(wire)
                        while True:
                            header = read_exact(conn, 16)
                            size = int.from_bytes(header[4:8], 'big')
                            assert size <= 16_000_000
                            body = read_exact(conn, size)
                            actual = int.from_bytes(header[8:10], 'big')
                            if actual != 19301:
                                break
                        assert header[:4] == wire[:4] and actual == example['reply'], (op, actual)
                        error = json.loads(body)
                        assert error['ret_code'] == 40000, (op, error)
                        print(
                            json.dumps(
                                dict(op=op, error=error, response=base64.b64encode(header + body).decode())
                            ),
                            file=stream,
                        )
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)


def verify_effects(folder, legacy):
    rows = list(map(json.loads, (folder / 'effects.jsonl').read_text().splitlines()))

    def values(op, field):
        return [r[field] for r in rows if r['op'] == op]

    assert all(r['vehicle'] == 'V1' for r in rows)
    if legacy:
        assert values(4356, 'goods') == ['']
        return len(rows)
    assert values(1901, 'battery') == [True] and values(1902, 'battery') == [False]
    assert values(1903, 'indicator') == [True] and values(1904, 'indicator') == [False]
    assert values(6003, 'relay') == [True, False]
    assert values(4357, 'shelf') == ['shelf/standard.shelf'] and values(4356, 'shelf') == ['']
    assert values(4091, 'push') == [dict(interval=150, excluded_fields=['slowed'])]
    recording = values(6910, 'trace')
    assert recording[0].isdecimal() and recording[1:] == [None, 'replay', None]
    assert values(6910, 'recordings')[-1] == ['fixture']
    regions = values(1675, 'projection')
    assert regions[0] == {} and len(regions[1]['pallet/local.pallet']) == 3
    return len(rows)


def shape_profiles(root, base, http):
    """Check both interpretations of the empty 4356 request, including mismatched configurations."""
    root.mkdir()
    results = {}
    for declared in ('goods', 'shelf'):
        for actual in ('goods', 'shelf', None):
            case = declared + '-' + (actual or 'absent')
            folder = root / case
            trial = Scenario(folder, base, http, legacy=declared == 'goods')
            pos = trial.controller_args.index('--draft')
            trial.controller_args[pos : pos + 2] = ['--draft', actual] if actual else []
            expected = declared == actual
            with trial:
                trial.provision()
                trial.operation(4357, 'shelf', dict(object_path='shelf/standard.shelf'))
                # A separate observation before and after the operation, without adding a wire field.
                projection = dict(type='getImage', fileName='pallet/local.pallet')
                trial.operation(1675, 'projection', projection)
                other = 'shelf' if declared == 'goods' else 'goods'
                wrong_object = reject(lambda: trial.operation(4356, 'clear_shape', dict(object=other)))
                assert '4356' in wrong_object
                if expected:
                    trial.operation(4356, 'clear_shape', dict(object=declared))
                else:
                    error = reject(lambda: trial.operation(4356, 'clear_shape', dict(object=declared)))
                    assert '4356' in error and '未发送' in error
                trial.operation(1675, 'projection', projection)
                trial.command('release')

            frames = []
            identities = []
            for n, row in enumerate(map(json.loads, (folder / 'packets.jsonl').read_text().splitlines()), 1):
                packet = base64.b64decode(row['frame'], validate=True)
                assert len(packet) == 16 + int.from_bytes(packet[4:8], 'big')
                api = int.from_bytes(packet[8:10], 'big')
                if api == 11000:
                    identities.append(json.loads(packet[16:]).get('features'))
                if api in (4356, 14356):
                    assert row['port'] == 19207 and row['vehicle'] == 'V1'
                    frames.append((n, row['direction'], packet))
            module = [dict(name='loopback.4356.' + actual, active=True)] if actual else None
            assert identities and all(v == module for v in identities)
            assert len(frames) == (2 if expected else 0)
            if expected:
                (_, rx, request), (_, tx, reply) = frames
                assert (rx, tx) == ('rx', 'tx') and request[:4] == reply[:4] and len(request) == 16
                assert int.from_bytes(reply[10:12], 'big') == 4356 and json.loads(reply[16:])['ret_code'] == 0
            records = list(map(json.loads, (folder / 'effects.jsonl').read_text().splitlines()))
            assert [r['op'] for r in records] == [4357, 1675] + ([4356] if expected else []) + [1675]
            before = ('fixture' if actual == 'goods' else '', 'shelf/standard.shelf')
            after = before
            if expected:
                after = ('', before[1]) if declared == 'goods' else (before[0], '')
            assert [(r['goods'], r['shelf']) for r in records] == [before, before] + [after] * (1 + expected)
            with closing(sqlite3.connect(trial.db.as_uri() + '?mode=ro', uri=True)) as db:
                entries = db.execute('SELECT ticket, state FROM rk_device_ops WHERE api=4356').fetchall()
                assert entries == ([('probe-4', 'verified')] if expected else [])
                assert not db.execute('SELECT 1 FROM rk_jobs').fetchone()
            results[case] = dict(
                declared=declared, observed=module, clear_frame_lines=[n for n, _, _ in frames],
                before=before, after=after, status='verified' if expected else 'blocked',
            )
    (root / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf8')


def relay_profiles(root, base, http):
    """One write per ticket. A missing 1012 field can never establish a de-energised relay."""
    results = {}
    for case, flags, expected in [
        ('reported', ['--relay-feedback', 'reported'], 'verified'),
        ('query-only', ['--relay-feedback', 'reported', '--omit', 'electric'], 'verified'),
        ('omitted', [], 'acknowledged'),
        ('stuck', ['--relay-feedback', 'stuck'], 'mismatch'),
        ('number', ['--relay-feedback', 'number'], 'mismatch'),
        ('conflict', ['--relay-feedback', 'conflict'], 'mismatch'),
    ]:
        folder = root / case
        trial = Scenario(folder, base, http)
        trial.controller_args += flags
        records = []
        with trial:
            trial.provision()
            for target in (True, False) if expected != 'mismatch' else (True,):
                ticket = 'relay-on' if target else 'relay-off'
                offer = dict(
                    action='relay', parameters=dict(status=target), confirm=True, ticket=ticket,
                    map_id=trial.mid, revision=1,
                )
                start = time.perf_counter_ns()
                response = trial.command('device', **offer)
                end = time.perf_counter_ns()
                trial.record(dict(request=offer, response=response, start_ns=start, end_ns=end))
                assert response['state'] == expected
                assert response['confirmed'] is {'verified': True, 'mismatch': False, 'acknowledged': None}[expected]
                proof = response['feedback']
                assert proof['api'] == 1012 and proof['reported'] is (case != 'omitted')
                if expected == 'verified':
                    assert proof['electric'] is target and proof['push_reported'] is (case == 'reported')
                if case == 'stuck':
                    assert proof['electric'] is False
                if case == 'number':
                    assert type(proof['electric']) is int and proof['electric'] == 1
                if case == 'conflict':
                    assert proof['electric'] is True and proof['push_electric'] is False
                records.append((ticket, expected))
                reject(lambda: trial.command('device', **offer))
            trial.command('release')
        with closing(sqlite3.connect(trial.db.as_uri() + '?mode=ro', uri=True)) as db:
            entries = db.execute('SELECT ticket, state FROM rk_device_ops WHERE api=6003 ORDER BY rowid').fetchall()
            assert records == entries and not db.execute('SELECT 1 FROM rk_jobs').fetchone()
        effects = list(map(json.loads, (folder / 'effects.jsonl').read_text().splitlines()))
        assert all(row['op'] == 6003 for row in effects)
        assert [row['relay'] for row in effects] == ([case != 'stuck', False] if len(records) == 2 else [case != 'stuck'])
        frames = []
        for line in (folder / 'packets.jsonl').read_text().splitlines():
            row = json.loads(line)
            packet = base64.b64decode(row['frame'], validate=True)
            assert len(packet) == int.from_bytes(packet[4:8], 'big') + 16
            op = int.from_bytes(packet[8:10], 'big')
            if op in (6003, 16003, 1012, 11012):
                frames.append((frame_start(row), op))
        assert sum(op == 6003 for _, op in frames) == len(records)
        for line in (folder / 'http.jsonl').read_text(encoding='utf8').splitlines():
            row = json.loads(line)
            seen = [op for ns, op in frames if row['start_ns'] <= ns <= row['end_ns']]
            assert seen[seen.index(6003):] == [6003, 16003, 1012, 11012]
        results[case] = dict(tickets=records, effects=[r['relay'] for r in effects])
    (root / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf8')


def run(folder, base, http):
    folder.mkdir(parents=True)
    results = {}
    for index, key in enumerate(('current', 'legacy')):
        site = Scenario(folder / key, base + index * 100, http + index, legacy=bool(index))
        if not index:
            site.controller_args += ['--relay-feedback', 'reported']
        with site as trial:
            trial.exercise()
        examples, pushes, count = wire_frames(folder / key)
        (folder / key / 'vectors.json').write_text(json.dumps(examples, indent=2), encoding='utf8')
        effects = verify_effects(folder / key, index == 1)
        results[key] = dict(
            exchanges=count, pushes=pushes, supported=sorted(examples), observed_effects=effects
        )
        unavailable(folder / (key + '-unsupported'), examples, 1 if index else 2, base + 200 + index * 100)
        results[key]['unavailable'] = sorted(examples)
    shape_profiles(folder / 'shape-profiles', base, http)
    relay_profiles(folder / 'relay-profiles', base, http)
    ids = set(results['current']['supported']) | set(results['legacy']['supported'])
    results['rpc_ids'] = sorted(ids)
    (folder / 'summary.json').write_text(json.dumps(results, indent=2), encoding='utf8')
    print('Observed RPC IDs:', len(ids), 'with explicit negative responses')
    assert len(ids) == 135 and {1023, 1509, 1510, 1668, 2003, 2025, 4009, 4356, 3068, 9300} <= ids
    assert all(
        results[key]['pushes'].get(push)
        for key, push in [('current', 19301), ('legacy', 9301), ('current', 17002)]
    )


if __name__ == '__main__':
    p = argparse.ArgumentParser(description='隔离协议、能力和端到端字节证据')
    if not __debug__:
        p.error('协议复核需要开启 Python 断言')
    p.add_argument('folder', type=Path)
    p.add_argument('--base', type=int, default=32404)
    p.add_argument('--http', type=int, default=18592)
    args = p.parse_args()
    run(args.folder.resolve(), args.base, args.http)
