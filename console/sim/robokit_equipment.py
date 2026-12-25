"""Independent optional controller devices. All resources are synthetic and kept in memory."""
import base64
from collections import deque
from decimal import Decimal
import hashlib
import json
import math
import os
import re
import struct
import time
import zlib

if __package__:
    from .robokit_wire import push_options
else:
    from robokit_wire import push_options


def check(test):
    if not test:
        raise ValueError('invalid device parameters')


def number(x):
    return type(x) in (float, int) and math.isfinite(x)


def identifier(value):
    return isinstance(value, str) and bool(re.fullmatch('[a-zA-Z0-9_.-]{1,96}', value)) and '..' not in value


def map_token(doc):
    return hashlib.md5(json.dumps(doc, sort_keys=True).encode(), usedforsecurity=False).hexdigest()


def resource_key(data):
    name = data['file_path']
    check(data['type'] == 'users' and isinstance(name, str) and '..' not in name)
    check(re.fullmatch(r'(?:maps|shelf|pallet|rawmaps)/[A-Za-z0-9_-]{1,64}\.(?:smap|shelf|pallet|zip)', name))
    return name


def grayscale_png(rows):
    """The scanner preview and camera fixture use different sources and the same PNG format."""
    w, h = len(rows[0]), len(rows)

    def chunk(key, payload):
        return struct.pack('>I', len(payload)) + key + payload + struct.pack('>I', zlib.crc32(key + payload))

    return (
        bytes.fromhex('89504e470d0a1a0a')
        + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 0, 0, 0, 0))
        + chunk(b'IDAT', zlib.compress(b''.join(bytes(1) + bytes(row) for row in rows)))
        + chunk(b'IEND', b'')
    )


def camera_sample(request):
    # No filesystem or real camera. Distinguish a raw exposure, a tagged crop and a full overlay.
    mode = request['type']
    if mode == '2D_image':
        check(set(request) == {'type'})
    else:
        check(mode in ('2D_recognition', 'recognize_all') and set(request) == {'type', 'tag'})
        check(request['tag'] in ('pallet/local.pallet', 'chargerspot/fork.chargerspot', 'shelf/standard.shelf'))
    rows = [bytearray([36 + y] * 80) for y in range(48)]
    for y in range(16, 32):
        rows[y][24:56] = bytes([182]) * 32
        rows[y][30:36] = rows[y][44:50] = bytes([60]) * 6
    if mode == '2D_recognition':
        rows = [row[20:60] for row in rows[12:36]]
    elif mode == 'recognize_all':
        for y in range(13, 35):
            rows[y][21] = rows[y][58] = 255
        rows[13][21:59] = rows[34][21:59] = bytes([255]) * 38
    return grayscale_png(rows)


def device_alarm(code, message):
    return {
        str(code): int(time.time()),
        'desc': message,
        'times': 1,
        'describe': message,
        'reason': 'external',
        'method': 'review source',
    }


READS = frozenset(
    {
        1001,
        1002,
        1008,
        1009,
        1011,
        1013,
        1014,
        1015,
        1016,
        1017,
        1018,
        1019,
        1023,
        1024,
        1026,
        1031,
        1040,
        1061,
        1071,
        1100,
        1101,
        1102,
        1105,
        1302,
        1303,
        1310,
        1400,
        1500,
        1506,
        1507,
        1508,
        1509,
        1510,
        1513,
        1665,
        1668,
        1676,
        1760,
        1761,
        1798,
        1800,
        1803,
        1850,
        1900,
        3053,
        3101,
        3115,
        6031,
        6033,
    }
)
WRITES = frozenset(
    {
        1675,
        1799,
        1901,
        1902,
        1903,
        1904,
        2003,
        3059,
        3068,
        3106,
        4009,
        4012,
        4091,
        4151,
        4350,
        4351,
        4352,
        4353,
        4356,
        4357,
        4800,
        4801,
        4802,
        4803,
        6000,
        6001,
        6002,
        6003,
        6010,
        6011,
        6012,
        6020,
        6030,
        6034,
        6049,
        6080,
        6086,
        6801,
        6802,
        6803,
        6804,
        6900,
        6901,
        6910,
    }
)
# Never silently opt into schemes whose body/number is contested.
DRAFT = frozenset({1665, 1676, 4353, 4356, 6034})


class EquipmentObserver:
    """Read-only contents of the optional 1900 user payload in the local commissioning fixture.

    No dependency on a dispatch plan or a server module. Script work, sensor samples and
    playback advance on the controller clock. A successful RPC is not a sensor update.
    """
    def __init__(self, stalled=(), lost=()):
        self.boot = os.urandom(12).hex()
        self.generation = self.sample_no = self.applied_sample = self.last_api = self.sequence = 0
        self.battery_updates = self.indicator_updates = 0
        self.charge = self.output = None
        self.next_sample = 0.0
        self.frames = deque(maxlen=512)
        self.cursor = 0
        self.last_frame = None
        self.stalled = set(stalled)
        self.lost = set(lost)

    @staticmethod
    def target(op, data):
        if op == 1675 and data.get('type') != 'setPoints':
            return ''
        if op == 6910:
            return data.get('api_type')
        return str(op) if op in (1675, 1901, 1902, 1903, 1904, 4356, 4357) else ''

    def applied(self, op, sequence, data):
        self.generation += 1
        self.applied_sample = self.sample_no
        self.last_api, self.sequence = op, sequence
        if op == 6910:
            if data['api_type'] == 'record_start':
                self.frames.clear()
                self.cursor = 0
                self.last_frame = None
            elif data['api_type'] == 'replay':
                self.cursor = 0
                self.last_frame = None

    def advance(self, peer, now):
        if now < self.next_sample:
            return
        self.next_sample = now + 0.035
        self.sample_no += 1
        eq = peer.equipment
        if eq.script_state['battery']:
            self.battery_updates += 1
            self.charge = peer.soc
        else:
            self.charge = None
        if eq.script_state['indicator']:
            self.indicator_updates += 1
            self.output = self.indicator_updates % 256
        else:
            self.output = None
        if eq.trace == 'replay':
            if self.cursor < len(self.frames):
                self.last_frame = self.frames[self.cursor]
                self.cursor += 1
        elif eq.trace:
            self.frames.append([self.sample_no, peer.x, peer.y, peer.soc])

    def read(self, peer):
        eq = peer.equipment
        trace = 'playing' if eq.trace == 'replay' else 'recording' if eq.trace else 'idle'
        window = eq.recordings.get('fixture') if trace != 'recording' else None
        return dict(
            boot=self.boot, vehicle=peer.identity['vehicle_id'], device=peer.identity['id'],
            generation=self.generation, sample=self.sample_no, applied_sample=self.applied_sample,
            api=self.last_api, sequence=self.sequence,
            battery=eq.script_state['battery'], battery_updates=self.battery_updates, battery_sample=self.charge,
            indicator=eq.script_state['indicator'], indicator_updates=self.indicator_updates,
            indicator_output=self.output, shelf=eq.shelf, goods=eq.goods_shape,
            projection=eq.projection.get('pallet/local.pallet', []), trace=trace,
            window=list(window) if window else [], frames=len(self.frames), played=self.cursor,
            first_frame=self.frames[0] if self.frames else None, last_played=self.last_frame,
        )


def projection_image(points):
    """Rasterize the applied template, under fixed local camera bounds, on every read."""
    rows = [bytearray([24 + i] * 64) for i in range(64)]
    if points:
        vertices = [
            tuple(max(0, min(63, round(31 + float(p[axis]) * 8))) for axis in ('x', 'y'))
            for p in points
        ]
        for (x, y), (xx, yy) in zip(vertices, vertices[1:] + vertices[:1]):
            count = max(1, abs(xx - x), abs(yy - y))
            for i in range(count + 1):
                rows[round(y + (yy - y) * i / count)][round(x + (xx - x) * i / count)] = 235
    return base64.b64encode(grayscale_png(rows)).decode('ascii')


class Equipment:
    def __init__(self):
        self.started = time.monotonic()
        self.distance = 0.0
        self.history = deque(maxlen=32)
        self.lock_at = 0
        self.disabled = set()
        self.obstacles = {}
        self.inputs = {i: False for i in range(8)}
        self.outputs = {i: False for i in range(8)}
        self.relay = False
        self.registers = {str(i): 0 for i in range(110, 200)}
        self.peripheral = [0] * 16
        self.transmitted = {}
        self.observer = None
        self.last_detection = 0
        self.loaded_probe = False
        self.projection = {}
        self.containers = {'tray1': '', 'tray2': ''}
        self.shelf = ''
        self.goods_shape = ''
        self.script_state = {'battery': False, 'indicator': False}
        self.sounds = {'arrival': b'RIFF\x04\0\0\0WAVE'}
        self.playback = dict(status=0, sound_name='', loop=False, count=0)
        self.resources = {'shelf/standard.shelf': b'{"className":"shelf"}'}
        self.mapping_tags = False
        self.tags = []
        self.recordings = {}
        self.trace = None
        self.chain = ''
        self.chain_end = 0.0
        self.motor_error = 0
        self.sticky_error = None
        self.persistent_push = {}

    def save_optional(self, target):
        # Active jobs and script outputs are transient. Persist only applied configuration and
        # the last closed recording. A new boot cannot settle an old controller's unobserved write.
        recording = self.recordings.get('fixture') if self.trace in (None, 'replay') else None
        return dict(
            target=target, goods=self.goods_shape, shelf=self.shelf,
            description=base64.b64encode(self.resources[self.shelf]).decode() if self.shelf else '',
            projection=self.projection, tags=self.tags,
            window=recording, frames=list(self.observer.frames) if recording else [],
        )

    def restore_optional(self, peer, saved):
        check(saved['target'] == peer.shape_target and saved['goods'] in ('', 'fixture'))
        self.goods_shape = saved['goods']
        if saved['shelf']:
            self.resources[saved['shelf']] = base64.b64decode(saved['description'], validate=True)
            self.write(peer, 4357, dict(object_path=saved['shelf']))
        for name, pts in saved['projection'].items():
            self.write(peer, 1675, dict(type='setPoints', fileName=name, points=pts))
        self.tags = saved['tags']
        if saved['window']:
            check(len(saved['window']) == 2 and 0 < len(saved['frames']) <= self.observer.frames.maxlen)
            self.recordings['fixture'] = tuple(saved['window'])
            self.observer.frames.extend(saved['frames'])

    def loaded_bins(self):
        return [dict(container_name=k, goods_id=v, has_goods=bool(v)) for k, v in self.containers.items()]

    def task_list(self, name=None):
        recent = self.chain and (not name or name == self.chain)
        status = (2 if time.monotonic() < self.chain_end else 4) if recent else (404 if name else 0)
        return dict(
            taskListName=self.chain if recent else '',
            taskListStatus=status,
            actionGroupId=0,
            taskId=0,
            loop=False,
            actionIds=[0] if status == 2 else [],
        )

    def station_bins(self, p, stations):
        check(isinstance(stations, list) and stations and all(x in p.points for x in stations))
        return {
            s: dict(
                bin_locations=[
                    dict(
                        class_name='GeneralLocation',
                        instance_name='BIN-' + s,
                        point_name=s,
                        pos=dict(zip('xyz', (*p.points[s], 0))),
                        desc='',
                        group_name='',
                        property=[],
                    )
                ]
            )
            for s in stations
        }

    def route(self, p, start, target):
        check(start in p.points and target in p.points)
        queue, parent = deque([start]), {start: None}
        while queue:
            node = queue.popleft()
            if node == target:
                route = []
                while node != start:
                    route.append(node)
                    node = parent[node]
                return route[::-1]
            for a, b in sorted(p.edges):
                if a == node and b not in parent and p.edge_names[(a, b)] not in self.disabled:
                    parent[b] = a
                    queue.append(b)
        return []

    def summary(self, p, op, d):
        status = p.status()
        base = self.read(p, 1002, {})
        if op == 1102:
            for k in (1007, 1021, 1022, 1025):
                base.update(status[k])
            return base
        if op == 1101:
            base = {'mode': 0}
        else:
            base.update(
                p.identity,
                current_lock=status[1060],
                fork=p.fork,
                task_status_package=p.tasks(),
                peripheral_data=list(self.peripheral),
                goods_region=dict(
                    name=self.goods_shape,
                    point=[[0.6, 0.4], [-0.6, 0.4], [-0.6, -0.4], [0.6, -0.4]] if self.goods_shape else [],
                ),
                loc_state=0,
                **{'3DTAG_slam_status': self.mapping_tags},
            )
        for k in (1004, 1005, 1006, 1007, 1012, 1020, 1021, 1022, 1025, 1050):
            base.update(status[k])
        base.update(self.read(p, 1013, {}))
        if d.get('return_laser', True):
            base.update(self.read(p, 1009, d))
        keys = d.get('keys', list(base))
        check(isinstance(keys, list))
        return {k: base[k] for k in keys if k in base}

    def read(self, p, op, d):
        if op == 1001:
            result = {}
            for port in (19204, 19205, 19206, 19207, 19210, 19301):
                actual = sorted(f'{host}:{number}' for host, number in p.clients[port])
                result[str(port)] = len(actual)
                result[f'{port}_ip'] = actual
            return result
        if op == 1002:
            ms = int((time.monotonic() - self.started) * 1000)
            return dict(
                odo=self.distance,
                today_odo=self.distance,
                time=ms,
                total_time=ms,
                controller_temp=30,
                controller_humi=40,
                controller_voltage=24,
            )
        if op == 1008:
            return dict(brake=p.status()[1005]['is_stop'])
        if op == 1009:
            beam = dict(angle=0.0, dist=1.5, valid=True, rssi=103, is_obstacle=p.blocked, is_virtual=False)
            laser = dict(beams=[beam], device_info=dict(device_name='lidar'), header={'frame_id': 'laser'})
            if d.get('return_beams3D'):
                laser['beams3D'] = []
            return dict(lasers=[laser])
        if op == 1011:
            return dict(area_ids=[p.station] if p.station else [])
        if op == 1013:
            return dict(
                DI=[dict(id=i, source='virtual', valid=True, status=v) for i, v in self.inputs.items()],
                DO=[dict(id=i, source='normal', status=v) for i, v in self.outputs.items()],
            )
        if op == 1014:
            return dict(
                yaw=p.angle, roll=0, pitch=0, qx=0, qy=0, qz=math.sin(p.angle / 2), qw=math.cos(p.angle / 2)
            )
        if op == 1015:
            return dict(rfids=[p.cargo if p.rack else 471] if p.load else [])
        if op == 1016:
            return dict(ultrasonic_nodes=[dict(id=0, dist=1.5)])
        if op == 1017:
            return dict(pgvs=[dict(device_address=1, tag_value=1)] if p.station else [])
        if op == 1018:
            return dict(motor_encoder=[dict(motor_name='drive', encoder=int(self.distance * 1000))])
        if op == 1019:
            return dict(user_objects=[dict(name=k, objects=v) for k, v in self.obstacles.items()])
        if op == 1023:
            return dict(calib_status={'status': 0, 'desc': ''}, calib2_status={'status': 0, 'desc': ''})
        if op == 1509:
            return dict(
                calib_list=[
                    dict(calib_type=1, device_name='laser1', is_auto=True, is_calibrated=True, available=True),
                    dict(calib_type=3, device_name='locCamera', is_auto=False, is_calibrated=False, available=True),
                ]
            )
        if op == 1510:
            return dict(calib_status={'status': 0, 'desc': ''})
        if op == 1024:
            return dict(target_x=p.x, target_y=p.y, tracking_status=0)
        if op == 1026:
            return dict(tasklist_status=self.task_list())
        if op == 1031:
            return dict(
                hook_mode=False,
                hook_state=0,
                hook_enable=False,
                hook_error_code=0,
                hook_angle=0,
                hook_height=0,
                hook_emc=False,
                hook_isFull=False,
                hook_clamping_state=False,
                peripheral_data=[],
            )
        if op == 1040:
            names = d.get('motor_names', ['drive', 'lift'])
            check(isinstance(names, list) and all(n in ('drive', 'lift') for n in names))
            return dict(
                motor_info=[
                    dict(
                        motor_name=n,
                        stop=p.status()[1005]['is_stop'],
                        error_code=self.motor_error,
                        err=bool(self.motor_error),
                        position=self.distance if n == 'drive' else p.fork['fork_height'],
                    )
                    for n in names
                ]
            )
        if op == 1061:
            return dict(lock_history=list(self.history))
        if op == 1071:
            indexes = d.get('4x', list(self.registers))
            check(isinstance(indexes, list) and all(str(i) in self.registers for i in indexes))
            return {'4x': {str(i): self.registers[str(i)] for i in indexes}}
        if op in (1100, 1101, 1102):
            return self.summary(p, op, d)
        if op == 1105:
            check(d['sensors']['depth_cameras'] == ['camera'])
            return b'\x0a\x06camera'
        if op == 1302:
            names = d['map_names']
            check(isinstance(names, list) and names)
            keys = [k.removesuffix('.smap') for k in names]
            if any(x not in p.maps for x in keys):
                return {'ret_code': 40051}
            return dict(map_info=[dict(name=x, md5=map_token(p.maps[k])) for x, k in zip(names, keys)])
        if op == 1303:
            return dict(list=[d['source_id']] + self.route(p, d['source_id'], d['target_id']))
        if op == 1310:
            return dict(stations=self.station_bins(p, d['stations']))
        if op == 1400:
            check(d.get('plugin', 'MoveFactory') == 'MoveFactory')
            check(d.get('param', 'MaxAcc') in ('MaxAcc', ['MaxAcc'], ''))
            return {'MoveFactory': {'MaxAcc': dict(value=0.5, defaultValue=0.5, minValue=0, maxValue=10)}}
        if op == 1500:
            return dict(model=p.identity['model'], deviceTypes=[{'name': 'fork'}])
        if op in (1506, 1507, 1508):
            check(d['type'] in ('module', 'genetic'))
            name = 'fixture/inspect.py'
            if op == 1508:
                check(d['relative_path'] == name)
                return dict(default_args={'station': ''})
            info = dict(
                type=d['type'],
                relative_path=name,
                md5=hashlib.md5(b'fixture', usedforsecurity=False).hexdigest(),
            )
            if op == 1507:
                info.update(name=name, default_args={'station': ''}, description='fixture')
            return dict(list=[info] if d['type'] == 'module' else [])
        if op == 1513:
            return b'\x08\x01\x10\x01'
        if op == 1665:
            check(type(d['index']) is int and type(d['num']) is int and d['index'] >= 0 and d['num'] > 0)
            check(d['num'] <= 256 and set(d) == {'index', 'num'})
            page = self.tags[d['index']:d['index'] + d['num']]
            return dict(header={'mapName': p.identity['current_map']}, tagPosList=page)
        if op == 1668:
            return camera_sample(d)
        if op == 1676:
            if d['type'] == 'getRecoFilesName':
                check(d['fileExtension'] in ('pcd', 'jpg'))
                return dict(type=d['type'], filesName=['bin.' + d['fileExtension']])
            check(
                d['type'] == 'recoFromFile'
                and d['filesName'] == ['bin.pcd']
                and d['recoModelPath'] == 'pallet/local.pallet'
            )
            return dict(type=d['type'], results='')
        if op == 1760:
            check(d.get('id', 'gps') == 'gps')
            return dict(alive=True)
        if op == 1761:
            return dict(list=['gps'])
        if op == 1798:
            folder = d['path']
            check(d['type'] == 'users' and folder in ('maps', 'shelf', 'pallet', 'rawmaps'))
            return dict(
                type='users',
                path=folder,
                entries=[
                    dict(name=x.split('/')[1], is_directory=False)
                    for x in self.resources
                    if x.startswith(folder + '/')
                ],
            )
        if op == 1800:
            return self.resources.get(resource_key(d), {'ret_code': 40055})
        if op == 1803:
            now = time.time_ns()
            offline = (
                'bin-offline' in p.faults
                and p.load
                and self.loaded_probe
                and p.identity['vehicle_id'] == 'V1'
            )
            self.loaded_probe = p.load
            if offline:
                p.faults.discard('bin-offline')
            return dict(
                header=dict(seq=self.last_detection, pub_nsec=now, data_nsec=now, frame_id='bins'),
                bins=[
                    dict(
                        binId='BIN-' + s,
                        filled=p.rack.contains(s) if p.rack else s in p.stock,
                        status=1 if offline else 0,
                    )
                    for s in sorted(p.points)
                ],
            )
        if op == 1850:
            return self.playback.copy()
        if op == 1900:
            state = self.transmitted.copy()
            if self.observer:
                state['equipment_v1'] = self.observer.read(p)
            return state
        if op == 3053:
            route = self.route(p, p.station, d['id'])
            result = dict(path=route)
            if d.get('return_stations') and route:
                result.update(stations=self.station_bins(p, route))
            return result
        if op == 3101:
            result = dict(tasklist_status=self.task_list(d.get('task_list_name')))
            if d.get('with_robot_status'):
                result.update(robot_status=dict(battery_level=p.soc))
            return result
        if op == 3115:
            return dict(tasklists=['station_check'])
        if op == 6031:
            return self.sounds.get(d['name'], {'ret_code': 40060})
        if op == 6033:
            return dict(audios=sorted(self.sounds))
        raise ValueError('not a query')

    def obstructed(self, points, extension=0):
        """Measure SMAP chords against closed boxes with a circular forklift envelope, without a grid."""
        radius = 2.4
        for edges in self.obstacles.values():
            xs, ys = zip(*((e['start_x'], e['start_y']) for e in edges))
            bounds = [(min(axis), max(axis)) for axis in (xs, ys)]
            # A commanded reach extends the forklift at the station, after the drive.
            for i, point in enumerate(points):
                gap = [max(low - x, 0, x - high) for x, (low, high) in zip(point, bounds)]
                if math.hypot(*gap) <= radius + (extension if i == len(points) - 1 else 0):
                    return True
            for start, end in zip(points, points[1:]):
                # Segment intersects the interior (including a parallel tangent).
                enter, leave = 0.0, 1.0
                for a, b, (low, high) in zip(start, end, bounds):
                    if a == b:
                        if not low <= a <= high:
                            break
                        continue
                    near, far = sorted(((low - a) / (b - a), (high - a) / (b - a)))
                    enter, leave = max(enter, near), min(leave, far)
                    if enter > leave:
                        break
                else:
                    return True
                # For disjoint convex segments the minimum is attained at an endpoint
                # of one of them. Check the remaining four vertex projections.
                dx, dy = end[0] - start[0], end[1] - start[1]
                norm = dx * dx + dy * dy
                if not norm:
                    continue
                for x in bounds[0]:
                    for y in bounds[1]:
                        t = max(0, min(1, ((x - start[0]) * dx + (y - start[1]) * dy) / norm))
                        if math.hypot(x - start[0] - t * dx, y - start[1] - t * dy) <= radius:
                            return True
        return False

    def obstacle(self, p, op, d):
        records = d if isinstance(d, list) else [d]
        check(0 < len(records) <= 32 and p.station)
        changed = dict(self.obstacles)
        for row in records:
            if not row and op == 4352:
                changed.clear()
                continue
            name = row['name']
            check(identifier(name))
            if op == 4352:
                check(name in changed)
                del changed[name]
                continue
            check(name not in changed)
            coords = [(row['x' + str(i)], row['y' + str(i)]) for i in range(1, 5)]
            check(all(number(k) and abs(k) < 1e5 for point in coords for k in point))
            sides = [(a - x, b - y) for (x, y), (a, b) in zip(coords, coords[1:] + coords[:1])]
            check(all(math.hypot(*v) > 1e-4 for v in sides))
            check(
                all(
                    abs(x * a + y * b) <= 1e-6 * math.hypot(x, y) * math.hypot(a, b)
                    for (x, y), (a, b) in zip(sides, sides[1:] + sides[:1])
                )
            )
            if op == 4350:
                c, s = math.cos(p.angle), math.sin(p.angle)
                coords = [(p.x + c * x - s * y, p.y + s * x + c * y) for x, y in coords]
            changed[name] = [
                dict(start_x=x, start_y=y, end_x=a, end_y=b)
                for (x, y), (a, b) in zip(coords, coords[1:] + coords[:1])
            ]
        self.obstacles = changed

    def alarm(self, p, op, d):
        if op == 4151:
            check(d['motor_name'] in ('drive', 'lift'))
            self.motor_error = 0
            return
        key = 'warnings' if op in (4802, 4803) else 'errors'
        code = 54900 if key == 'warnings' else 52900
        if op == 4009:
            codes = d.get('error_codes')
            check(codes is None or isinstance(codes, list) and all(type(i) is int for i in codes))
            p.alarms[key] = [a for a in p.alarms[key] if codes and not set(a).intersection(map(str, codes))]
            if self.sticky_error and self.sticky_error not in p.alarms[key]:
                p.alarms[key].append(self.sticky_error)
            return
        if op in (4800, 4802):
            check(isinstance(d['msg'], str) and d['msg'].isascii() and d['msg'].strip())
        p.alarms[key] = [a for a in p.alarms[key] if str(code) not in a]
        if op in (4800, 4802):
            p.alarms[key].append(device_alarm(code, d['msg']))

    def sound(self, op, d):
        if op in (6030, 6034):
            if op == 6030:
                check(isinstance(d, bytes) and len(d) > 20)
                name = d[-20:].rstrip(b'\0').decode('ascii')
                content = d[:-20]
            else:
                meta, content = d
                name = meta['name']
                if 'language' in meta:
                    check(re.fullmatch('[a-z]{2}[A-Z][a-z]', meta['language']))
                    name = meta['language'] + '/' + name
            check(content.startswith(b'RIFF') and content[8:12] == b'WAVE')
            check(re.fullmatch(r'(?:[a-zA-Z]{4}/)?[a-zA-Z0-9_()\[\]<> -]+', name))
            self.sounds[name] = content
        elif op == 6000:
            if d.get('name') not in self.sounds:
                return {'ret_code': 40060}
            check(type(d.get('loop', False)) is bool)
            self.playback.update(sound_name=d['name'], status=1, loop=d.get('loop', False), count=1)
        elif op == 6012:
            self.playback.update(status=0, sound_name='', loop=False, count=0)
        else:
            check(self.playback['status'] == (1 if op == 6010 else 2))
            self.playback['status'] = 2 if op == 6010 else 1
        return {'ret_code': 0} if op == 6034 else {}

    def output(self, op, d):
        if op == 6086:
            regs = d['4x']
            check(
                isinstance(regs, dict)
                and regs
                and all(k in self.registers and type(v) is int and 0 <= v <= 65535 for k, v in regs.items())
            )
            self.registers.update(regs)
        elif op == 6049:
            rows = d.get('peripheral_data', [d])
            check(
                isinstance(rows, list)
                and 1 <= len(rows) <= 16
                and all(
                    isinstance(r, dict)
                    and set(r) == {'id', 'data'}
                    and type(r['id']) is int
                    and 0 <= r['id'] < 16
                    and type(r['data']) is int
                    and 0 <= r['data'] <= 65535
                    for r in rows
                )
                and len({r['id'] for r in rows}) == len(rows)
                and ('peripheral_data' not in d or len(d) == 1)
            )
            for r in rows:
                self.peripheral[r['id']] = r['data']
        elif op == 6900:
            check(isinstance(d, dict) and d and 'equipment_v1' not in d)
            self.transmitted.update(d)
        elif op == 6003:
            check(type(d['status']) is bool)
            self.relay = d['status']
        else:
            rows = d if op == 6002 else [d]
            destination = self.inputs if op == 6020 else self.outputs
            check(
                isinstance(rows, list)
                and rows
                and all(
                    type(r['id']) is int and r['id'] in destination and type(r['status']) is bool
                    for r in rows
                )
            )
            check(len({r['id'] for r in rows}) == len(rows))
            destination.update({r['id']: r['status'] for r in rows})

    def write(self, p, op, d):
        if op in (4800, 4801, 4802, 4803, 4009, 4151):
            self.alarm(p, op, d)
        elif op == 1675:
            name = d['fileName']
            check(name == 'pallet/local.pallet' and d['type'] in ('getImage', 'setPoints'))
            if d['type'] == 'setPoints':
                points = d['points']
                check(isinstance(points, list) and 3 <= len(points) <= 256)
                for point in points:
                    check(isinstance(point, dict) and set(point) == {'x', 'y'})
                    for value in point.values():
                        check(isinstance(value, str) and value.isascii() and '_' not in value)
                        check(value == value.strip() and math.isfinite(float(value)))
                        coordinate = Decimal(value)
                        check(coordinate.copy_abs() <= 10**9 and (coordinate.is_zero() or float(value) != 0))
                self.projection[name] = d['points']
            return dict(
                type=d['type'],
                fileName=name,
                imageBase64=projection_image(self.projection.get(name, [])),
            )
        elif op == 1799:
            meta, raw = d
            path = resource_key(meta)
            check(path not in self.resources and isinstance(raw, bytes) and raw)
            self.resources[path] = raw
        elif op in (1901, 1902, 1903, 1904):
            self.script_state['battery' if op < 1903 else 'indicator'] = op in (1901, 1903)
        elif op == 2003:
            check(p.reloc_status in (1, 2) and p.station)
            p.reloc_status = 1
        elif op == 3059:
            if d == ['getDisablePath']:
                return sorted(self.disabled) if self.disabled else b'No disabled path.'
            check(isinstance(d, dict) and set(d) in ({'disablePath'}, {'enablePath'}))
            name = next(iter(d.values()))['id']
            check(name in p.edge_names.values())
            if 'enablePath' in d:
                self.disabled.discard(name)
            else:
                self.disabled.add(name)
            return b'True'
        elif op == 3068:
            for i, m in enumerate(p.queue):
                if m['task_id'] != d['task_id']:
                    continue
                if not i and (p.phase or {}).get('rolling'):
                    return dict(ret_code=40202)
                # Withdraw through permission for a future cut. Never cut inside a committed bend.
                if getattr(p, 'through', None):
                    p.through.difference_update(s['task_id'] for s in p.queue[i:])
                for row in p.queue[i + 1 :]:
                    p.history[row['task_id']] = 6
                p.queue = p.queue[: i + 1]
                p.queue[-1] = {
                    k: v for k, v in m.items() if k in ('source_id', 'id', 'task_id', 'method', 'max_speed')
                }
                break
        elif op == 3106:
            if d['name'] != 'station_check':
                return dict(ret_code=40202)
            check(
                p.station
                and not self.obstacles
                and not p.load
                and not any(p.emergency.values())
                and self.chain_end < time.monotonic()
            )
            self.chain = d['name']
            self.chain_end = time.monotonic() + 0.45
        elif op == 4012:
            name = d['map_name']
            if name not in p.maps:
                return dict(ret_code=40051)
            check(name != p.identity['current_map'])
            del p.maps[name]
        elif op == 4091:
            check(push_options(d))
            p.push_options = {k: v for k, v in d.items() if k != 'persistent'}
            if d.get('persistent'):
                self.persistent_push = p.push_options.copy()
        elif op in (4350, 4351, 4352):
            self.obstacle(p, op, d)
        elif op == 4353:
            check(type(d['start']) is bool)
            self.mapping_tags = d['start']
            if self.mapping_tags:
                # A pair of observed tags in the virtual aisle, in the format from the 3D map definition.
                self.tags = [
                    dict(className='3DTAG', tagValue=101 + i, x=p.x + 0.5, y=p.y + i, z=1.2, qw=1.0)
                    for i in (0, 1)
                ]
        elif op == 4356:
            check(p.shape_target in ('shelf', 'goods'))
            if p.shape_target == 'shelf':
                self.shelf = ''
            else:
                self.goods_shape = ''
        elif op == 4357:
            check(re.fullmatch(r'shelf/[A-Za-z0-9_-]+\.shelf', d['object_path']))
            check(d['object_path'] in self.resources)
            description = json.loads(self.resources[d['object_path']])
            check(isinstance(description, dict) and description.get('className') == 'shelf')
            self.shelf = d['object_path']
        elif op in (6000, 6010, 6011, 6012, 6030, 6034):
            return self.sound(op, d)
        elif op in (6001, 6002, 6003, 6020, 6049, 6086, 6900):
            self.output(op, d)
        elif op == 6080:
            check(p.fork['fork_pressure_actual'] == 0 and not p.load)
            self.goods_shape = ''
        elif op == 6804:
            slot, item = d['container_name'], d['goods_id']
            check(
                not self.containers[slot]
                and identifier(item)
                and item not in self.containers.values()
                and isinstance(d['desc'], str)
            )
            self.containers[slot] = item
        elif op in (6801, 6802, 6803):
            if op == 6801:
                slots = [s for s, v in self.containers.items() if v and v == d['goods_id']]
                check(len(slots) == 1)
            elif op == 6802:
                check(d['container_name'] in self.containers)
                slots = [d['container_name']]
            else:
                slots = list(self.containers)
            for name in slots:
                self.containers[name] = ''
        elif op == 6901:
            check(type(d['seq']) is int and d['seq'] >= 0)
            self.last_detection = d['seq']
        elif op == 6910:
            action = d['api_type']
            result = {'api_type': action}
            if action == 'record_start':
                check(not self.trace)
                self.trace = str(time.time_ns())
            elif action == 'record_end':
                check(self.trace and self.trace != 'replay' and (not self.observer or self.observer.frames))
                self.recordings['fixture'] = (self.trace, str(time.time_ns()))
                self.trace = None
            elif action == 'replay':
                check(not self.trace)
                check(d.get('filename') == 'fixture')
                check(not self.observer or self.observer.frames)
                a, b = self.recordings[d['filename']]
                result.update(start=a, end=b)
                self.trace = 'replay'
            elif action == 'replay_end':
                check(self.trace == 'replay')
                self.trace = None
            else:
                raise ValueError('trace operation')
            return result
        else:
            raise ValueError('not a write')
        return {'ret_code': 0}
