"""Named, deployment-scoped device operations. Never accept a port, raw RPC number or arbitrary file path."""
import base64
from decimal import Decimal, InvalidOperation
import json
import math
import re
import time

from field import robokit_observation as observation
from field.robokit_contract import BY_NAME, RPC
from field.robokit_evidence import alarm_codes, require, load_matches, scan_state, statuses
from field.robokit_tcp import Rejected, camera_payload
from field.robokit_obstacles import ObstacleRules, matches
from field.site_operations import finite

NAME = re.compile(r'[a-zA-Z0-9_-]{1,64}')
AUDIO = re.compile(r'[a-zA-Z0-9_()\[\]<> -]{1,20}')
RESOURCE = re.compile(r'(?:maps|shelf|pallet|rawmaps)/[A-Za-z0-9_-]{1,64}\.(?:smap|shelf|pallet|zip)')
SCRIPT = re.compile(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+\.py')
FILES = {'maps', 'shelf', 'pallet', 'rawmaps'}
# Keys are the actual data keys, * marks a required field. Extra keys are rejected.
FIELDS = {
    1009: 'return_beams3D',
    1040: 'motor_names',
    1071: '4x',
    1100: 'keys return_laser return_beams3D',
    1101: 'return_laser',
    1105: 'sensors*',
    1303: 'source_id* target_id*',
    1310: 'stations*',
    1400: 'plugin param',
    1506: 'type*',
    1507: 'type*',
    1508: 'type* relative_path*',
    1665: 'index* num*',
    1668: 'type* tag',
    1675: 'type* fileName* points',
    1676: 'type* fileExtension filesName recoModelPath',
    1760: 'id',
    1798: 'path*',
    1799: 'file_path*',
    1800: 'file_path*',
    3051: 'id*',
    3053: 'id* return_stations',
    3101: 'task_list_name with_robot_status',
    3106: 'name*',
    4009: 'error_codes',
    4012: 'map_name*',
    4091: 'interval* included_fields excluded_fields persistent',
    4151: 'motor_name*',
    4352: 'name*',
    4353: 'start*',
    4356: 'object*',
    4357: 'object_path*',
    4800: 'msg*',
    4802: 'msg*',
    6000: 'name* loop',
    6001: 'id* status*',
    6003: 'status*',
    6020: 'id* status*',
    6030: 'name*',
    6031: 'name*',
    6034: 'name* language',
    6049: 'id data peripheral_data',
    6086: '4x*',
    6801: 'goods_id*',
    6802: 'container_name*',
    6804: 'goods_id* container_name* desc*',
    6900: 'signal*',
    6901: 'seq*',
    6910: 'api_type* filename timestamp',
    9300: 'interval* included_fields excluded_fields',
}
RECT = 'name* x1* y1* x2* y2* x3* y3* x4* y4*'
FIELDS.update({4350: RECT, 4351: RECT})
SERVICE_OPS = {4009, 9300}
# These must be controlled by their owning business workflows, never through the
# maintenance entry point. This includes autonomous route selection for dispatch.
OWNED = {2003, 2025, 3059, 3068}
MIN_VERSION = {
    # The source specifies strict inequalities for these three operations.
    4353: (3, 4, 3, 1),
    1665: (3, 4, 4, 1),
    1903: (3, 4, 5, 1),
    1803: (3, 4, 6, 2),
    1310: (3, 4, 7, 1002),
    1303: (3, 4, 5, 26),
    3059: (3, 4, 6, 13),
    6086: (3, 4, 6, 14),
}
PROBE_KEYS = {
    'vehicle_id',
    'create_on',
    'x',
    'y',
    'angle',
    'confidence',
    'loc_state',
    'current_map',
    'current_map_md5',
    'current_station',
    'current_lock',
    'reloc_status',
    'loadmap_status',
    'is_stop',
    'vx',
    'vy',
    'w',
    'battery_level',
    'manual_charge',
    'auto_charge',
    'charging',
    'emergency',
    'driver_emc',
    'soft_emc',
    'blocked',
    'fatals',
    'errors',
    'warnings',
    'notices',
    'fork',
    'task_status_package',
    'slam_status',
}


def firmware(value):
    matched = re.match(r'^v?(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?', value)
    return tuple(int(n or 0) for n in matched.groups()) if matched else ()


def require_shape_profile(target, features):
    """The two draft 4356 operations have identical wire bytes. Never infer a target from a frame version."""
    reason = '4356 清除对象与控制器确认的试验配置不一致，未发送'
    require(target in ('goods', 'shelf') and isinstance(features, list), reason)
    profiles = []
    for item in features:
        require(isinstance(item, dict) and isinstance(item.get('name'), str), reason)
        if item['name'].strip().casefold().startswith('loopback.4356.'):
            profiles.append(item)
    # These fixture names have no vendor-defined meaning. No expiring profiles are defined here.
    require(
        len(profiles) == 1
        and set(profiles[0]) == {'name', 'active'}
        and profiles[0]['name'] == 'loopback.4356.' + target
        and profiles[0]['active'] is True,
        reason,
    )


def columns(params, schema):
    require(isinstance(params, dict), '参数应为对象')
    fields = schema.split()
    required = {name[:-1] for name in fields if name.endswith('*')}
    require(required <= set(params) <= {name.rstrip('*') for name in fields}, '字段必填项或范围不符')


def integer(n, lo, hi):
    return type(n) is int and lo <= n <= hi


def strings(value):
    return (
        isinstance(value, list)
        and 0 < len(value) <= 256
        and all(isinstance(x, str) and 1 <= len(x) <= 128 and x.isascii() for x in value)
    )


def projection_coordinate(value):
    """Page 71 transmits x/y as decimal strings. Keep the checked text on the wire."""
    if finite(value):
        return str(value)
    message = '投影坐标应为有效的十进制数'
    require(isinstance(value, str), message)
    text = value.strip()
    require(re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', text), message)
    try:
        exact = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(message) from exc
    require(exact.copy_abs() <= 10**9 and (not exact or float(text) != 0), message)
    return text


def validate_tag_page(document, start, limit, current_map):
    """API 1665 returns Message_Map. Page 228 defines tag_pos_list, not ordinary station points."""
    header = document.get('header', {})
    require(isinstance(header, dict), '二维码地图头无效')
    name = header.get('mapName', header.get('map_name', ''))
    require(
        isinstance(name, str) and header.get('map_name', name) == name
        and (not current_map or name == current_map), '二维码地图与本车当前地图不符',
    )
    require(('tagPosList' in document) != ('tag_pos_list' in document), '缺少或重复二维码列表')
    tags = document.get('tagPosList', document.get('tag_pos_list'))
    require(isinstance(tags, list) and len(tags) <= limit, '二维码条数越界')
    values = set()
    for tag in tags:
        require(isinstance(tag, dict), '二维码应为对象')
        kind = tag.get('className', tag.get('class_name'))
        value = tag.get('tagValue', tag.get('tag_value'))
        require(
            kind == '3DTAG' and tag.get('class_name', kind) == kind
            and integer(value, 0, 2**32 - 1)
            and type(tag.get('tag_value', value)) is int and tag.get('tag_value', value) == value
            and value not in values
            and all(finite(tag.get(k)) for k in ('x', 'y', 'z'))
            and all(finite(tag[k]) for k in ('angle', 'qx', 'qy', 'qz', 'qw', 'variance') if k in tag),
            '二维码类型、编号或三维坐标无效',
        )
        values.add(value)
    return dict(map=name, index=start, count=len(tags), next=start + len(tags))


def validate_recognition(data, result):
    """A 11675 can also be a projection reply. Never accept the other operation's payload."""
    require(result.get('type') == data['type'] and 'imageBase64' not in result, '离线识别应答类型不匹配')
    if data['type'] == 'getRecoFilesName':
        names = result.get('filesName')
        suffix = '.' + data['fileExtension']
        require(
            isinstance(names, list) and len(names) <= 4096 and 'results' not in result
            and all(isinstance(n, str) and n.endswith(suffix) and 0 < len(n) <= 1024 for n in names)
            and len(set(names)) == len(names), '识别文件清单格式或后缀不匹配',
        )
    else:
        # A proto3 list with no entries can serialize as an empty string. Neither
        # an empty payload nor an unknown opaque result establishes pallet presence.
        require(isinstance(result.get('results'), str) and 'filesName' not in result, '离线识别返回结构无效')


def validate_rectangle(p):
    columns(p, RECT)
    require(isinstance(p['name'], str) and NAME.fullmatch(p['name']), '障碍物名称不合法')
    coords = [(p['x' + str(i)], p['y' + str(i)]) for i in range(1, 5)]
    require(all(finite(v) and abs(v) < 1e5 for row in coords for v in row), '矩形坐标无效')
    sides = [(a - x, b - y) for (x, y), (a, b) in zip(coords, coords[1:] + coords[:1])]
    require(
        all(x * x + y * y > 1e-8 for x, y in sides)
        and all(
            abs(x * a + y * b) <= min(1e-7, 1e-6 * math.hypot(x, y) * math.hypot(a, b))
            for (x, y), (a, b) in zip(sides, sides[1:] + sides[:1])
        ),
        '障碍物须为按顺序排列的非退化矩形',
    )


def encode_device(op, args, attachment, unit):
    """Translate a typed business operation into the wire body. No wire passthrough."""
    if op in (4350, 4351, 4352, 6002) and isinstance(args, list):
        require(0 < len(args) <= 32 and attachment is None, '批量设备参数越界')
        records = [encode_device(6001 if op == 6002 else op, row, None, unit)[0] for row in args]
        key = 'id' if op == 6002 else 'name'
        require(len(set(x[key] for x in records)) == len(records), '同一设备批次不允许重复标识')
        return records, None
    require(op != 6002, '批量 DO 须为数组')
    columns(args, FIELDS.get(op, ''))
    d = args.copy()
    raw = None
    if op in (1799, 6030, 6034):
        require(isinstance(attachment, str) and len(attachment) <= 8_000_000, '缺少或超出资源大小限制')
        raw = base64.b64decode(attachment, validate=True)
        require(raw, '资源为空')
    else:
        require(attachment is None, '此操作不接受二进制附件')
    for k in (
        'return_beams3D',
        'return_laser',
        'return_stations',
        'with_robot_status',
        'loop',
        'start',
        'status',
        'persistent',
    ):
        if k in d:
            require(type(d[k]) is bool, k + ' 应为布尔值')
    for k in ('keys', 'stations', 'motor_names', 'included_fields', 'excluded_fields', 'filesName'):
        if k in d:
            require(strings(d[k]), k + ' 应为非空字符串列表')
    for k in ('motor_name', 'goods_id', 'container_name', 'map_name', 'task_list_name', 'plugin'):
        if k in d:
            require(NAME.fullmatch(d[k]), k + ' 标识无效')
    if op in (1009, 1100, 1101):
        if op != 1009:
            d.setdefault('return_laser', False)
    if op in (1071, 6086):
        regs = d.get('4x')
        if op == 6086:
            require(
                isinstance(regs, dict) and regs and all(integer(v, 0, 65535) for v in regs.values()), '写值越界'
            )
        else:
            require(isinstance(regs, list) and regs, '需显式选取寄存器')
        require(
            all(integer(x, 110, 199) or isinstance(x, str) and re.fullmatch(r'1[1-9][0-9]', x) for x in regs),
            '仅测试 110–199 的标准十进制地址',
        )
    if op == 1105:
        columns(d['sensors'], 'depth_cameras*')
        require(strings(d['sensors']['depth_cameras']), '深度相机列表无效')
    if op in (1303, 3051, 3053):
        require(all(NAME.fullmatch(d[k]) for k in d if k != 'return_stations'), '站点名称无效')
    if op == 1400:
        require(d.get('plugin') == 'MoveFactory' and d.get('param') in ('MaxAcc', ['MaxAcc']), '限已核定运行参数')
    if op in (1506, 1507, 1508):
        require(
            d['type'] in ('module', 'genetic') and (op != 1508 or SCRIPT.fullmatch(d['relative_path'])),
            '脚本类别或路径无效',
        )
    if op == 1665:
        require(integer(d['index'], 0, 100000) and integer(d['num'], 1, 256), '标签查询范围无效')
    if op == 1668:
        if d['type'] == '2D_image':
            require('tag' not in d, '原图查询不带识别文件')
        else:
            require(
                d['type'] in ('2D_recognition', 'recognize_all')
                and d.get('tag') in ('chargerspot/fork.chargerspot', 'pallet/local.pallet', 'shelf/standard.shelf'),
                '相机查询类型或识别文件未获准',
            )
    if op == 1675:
        require(
            d['type'] in ('getImage', 'setPoints') and d['fileName'] == 'pallet/local.pallet', '识别模板不在清单内'
        )
        if d['type'] == 'setPoints':
            pts = d.get('points')
            require(
                isinstance(pts, list)
                and 3 <= len(pts) <= 256
                and all(isinstance(pt, dict) and set(pt) == {'x', 'y'} for pt in pts),
                '投影多边形无效',
            )
            d['points'] = [{k: projection_coordinate(v) for k, v in pt.items()} for pt in pts]
        else:
            require('points' not in d, '查询不得改模板')
    if op == 1676:
        require(
            d['type'] == 'getRecoFilesName'
            and d.get('fileExtension') in ('pcd', 'jpg')
            and len(d) == 2
            or d['type'] == 'recoFromFile'
            and d.get('filesName') == ['bin.pcd']
            and d.get('recoModelPath') == 'pallet/local.pallet'
            and len(d) == 3,
            '未核准的离线识别样本',
        )
    if op in (1798, 1799, 1800):
        require(d.get('path') in FILES if op == 1798 else RESOURCE.fullmatch(d['file_path']), '限用户区地图或工位资源')
        d['type'] = 'users'
    if op == 3106:
        require(d['name'] == 'station_check', '仅允许已核定的原地检查链')
    if op == 4009 and d:
        codes = d['error_codes']
        require(isinstance(codes, list) and codes and all(integer(c, 50000, 59999) for c in codes), '错误码列表无效')
    if op in (4091, 9300):
        require(integer(d['interval'], 50, 300), '调度推送间隔限 50–300 ms')
        require('included_fields' not in d or 'excluded_fields' not in d, '推送字段不能同时包含及排除')
        require(
            PROBE_KEYS <= set(d.get('included_fields', PROBE_KEYS))
            and not PROBE_KEYS.intersection(d.get('excluded_fields', [])),
            '不得过滤调度凭据',
        )
    if op in (4350, 4351):
        validate_rectangle(d)
    if op == 4352:
        require(isinstance(d['name'], str) and NAME.fullmatch(d['name']), '只允许具名解除')
    if op == 4356:
        require(
            unit.row.get('shape_target') == d['object'] and d['object'] in ('shelf', 'goods'),
            '当前能力不适用此 4356 语义',
        )
        d = {}
    if op == 4357:
        require(
            isinstance(d['object_path'], str)
            and re.fullmatch(r'shelf/[a-zA-Z0-9_-]{1,64}\.shelf', d['object_path']),
            '货架资源路径无效',
        )
    if op in (4800, 4802):
        require(re.fullmatch('[ -~]{1,120}', d['msg']) and d['msg'].strip(), '告警需为可打印英文')
    if op in (6000, 6030, 6031, 6034):
        require(AUDIO.fullmatch(d['name']) and d['name'].strip(), '音频名不合法')
        if raw:
            require(raw.startswith(b'RIFF') and raw[8:12] == b'WAVE', '仅接受 WAV')
            if op == 6030:
                return raw + d['name'].encode('ascii').ljust(20, b'\0'), None
            require(
                d.get('language', 'zhCn')
                in 'zhCn enUs enUk koKr thTh viVn hiIn idId arSa frFr deDe itIt plPl esEs ptBr ruRu jaJp'.split(),
                '音频语言未知',
            )
    if op in (6001, 6020):
        require(integer(d['id'], 0, 7), '测试 I/O 端口越界')
    if op == 6049:
        rows = d.get('peripheral_data', [d])
        require(
            isinstance(rows, list)
            and 1 <= len(rows) <= 16
            and all(
                isinstance(v, dict)
                and set(v) == {'id', 'data'}
                and integer(v['id'], 0, 15)
                and integer(v['data'], 0, 65535)
                for v in rows
            )
            and len({v['id'] for v in rows}) == len(rows)
            and ('peripheral_data' not in d or len(d) == 1),
            '外设参数不符',
        )
    if op == 6804:
        require(isinstance(d['desc'], str) and len(d['desc']) <= 128, '料箱说明过长')
    if op == 6900:
        require(isinstance(d['signal'], dict) and len(json.dumps(d)) <= 4096, '透传仅限小型工位信号')
    if op == 6901:
        require(integer(d['seq'], 0, 2**53 - 1), '检测序号无效')
    if op == 6910:
        require(
            d['api_type'] in ('record_start', 'record_end', 'replay', 'replay_end')
            and (d['api_type'] != 'replay' or d.get('filename') == 'fixture')
            and ('timestamp' not in d or isinstance(d['timestamp'], str)),
            '限本机采集的复盘样本',
        )
    return d or None, raw


def check_calibration_devices(result):
    """Read the per-device list. An omitted calibration result is never treated as a passing check."""
    entries = result.get('calib_list') if isinstance(result, dict) else None
    require(isinstance(entries, list), '1509 未收到标定设备列表')
    for item in entries:
        require(
            isinstance(item, dict)
            and ('calib_type' in item or (isinstance(item.get('device_name'), str) and item['device_name'].strip()))
            and all(type(item[k]) is int for k in ('calib_type', 'priority_type') if k in item)
            and all(type(item[k]) is bool for k in ('is_auto', 'is_calibrated', 'available', 'hasPlot') if k in item)
            and all(isinstance(item[k], str) for k in ('device_name', 'text', 'desc', 'layout') if k in item),
            '1509 标定设备条目无效',
        )


def calibration_status(op, result):
    """Select the documented status record without mutating the raw reply or changing permissions."""
    require(op in (1510, 1023) and isinstance(result, dict), '标定状态响应无效')
    field = 'calib2_status' if op == 1023 and 'calib2_status' in result else 'calib_status'
    value = result.get(field)
    require(
        isinstance(value, dict)
        and type(value.get('status')) is int
        and (op != 1510 or value['status'] in (0, 1, 2, 3))
        and ('desc' not in value or isinstance(value['desc'], str)),
        f'{op} 的 {field} 标定状态缺失或无效',
    )
    return dict(field=field, status=value['status'], desc=value.get('desc'))


def relay_feedback(unit, target):
    """Check the general relay after 6003. Never use a charging or emergency flag in its place."""
    active = unit.wire.call(1012)
    proof = dict(api=1012, reported='electric' in active)
    if not proof['reported']:
        # This is an optional signal. Absence cannot confirm even a request to turn it off.
        return None, proof
    proof['electric'] = active['electric']
    if active['electric'] is not target:
        return False, dict(proof, reason='1012 继电器状态类型或取值不符')

    # A pre-write push can still be in flight at acknowledgement time.
    unit.identify()
    if not unit.owned(unit.wire.call(1060)):
        return False, dict(proof, reason='继电器回读期间控制权变化')
    stamp = unit.observe()['create_on']
    deadline = time.monotonic() + 0.75
    while time.monotonic() < deadline:
        current = unit.observe()
        if current['create_on'] != stamp:
            if not unit.owned(current.get('current_lock')):
                return False, dict(proof, reason='继电器回读期间推送控制权不符')
            proof['push_reported'] = 'electric' in current
            if proof['push_reported']:
                proof['push_electric'] = current['electric']
                if current['electric'] is not target:
                    return False, dict(proof, reason='继电器主动回查与新推送不符')
            return True, proof
        time.sleep(0.025)
    return None, dict(proof, reason='尚无新推送用于复核继电器状态')


def port_feedback(ports, expected, virtual):
    if not isinstance(ports, list) or not all(isinstance(row, dict) for row in ports):
        return False
    for item in expected:
        matches = [
            r for r in ports
            if type(r.get('id')) is int and r['id'] == item['id']
            and (not virtual or r.get('source') == 'virtual')
        ]
        if len(matches) != 1 or matches[0].get('status') is not item['status']:
            return False
        if virtual and matches[0].get('valid') is not True:
            return False
    return True


def bin_feedback(actual, seq):
    header, rows = actual.get('header'), actual.get('bins')
    return (
        isinstance(header, dict)
        and type(header.get('seq')) is int
        and header['seq'] == seq
        and isinstance(rows, list)
        and all(
            isinstance(row, dict)
            and isinstance(row.get('binId'), str)
            and row['binId'].strip()
            and type(row.get('filled')) is bool
            and type(row.get('status')) is int
            and row['status'] == 0
            for row in rows
        )
        and len({row['binId'] for row in rows}) == len(rows)
    )


def expected_feedback(op, d, unit):
    """Only compare channels that actually provide a matching device observation."""
    call = unit.wire.call
    if op in (4800, 4801, 4802, 4803, 4009):
        key = 'warnings' if op in (4802, 4803) else 'errors'
        alarms = call(1050).get(key)
        try:
            codes = alarm_codes(alarms)
        except ValueError:
            return False, alarms
        if op == 4009:
            return (not codes if not d else codes.isdisjoint(d['error_codes'])), alarms
        code = 54900 if key == 'warnings' else 52900
        return (code in codes) == (op in (4800, 4802)), alarms
    if op == 6003:
        return relay_feedback(unit, d['status'])
    if op in (6001, 6002, 6020):
        rows = d if op == 6002 else [d]
        ports = call(1013).get('DI' if op == 6020 else 'DO')
        return port_feedback(ports, rows, op == 6020), ports
    if op == 6086:
        actual = call(1071, {'4x': list(d['4x'])}).get('4x')
        ok = isinstance(actual, dict) and all(type(v) is int for v in actual.values()) and actual == d['4x']
        return ok, actual
    if op == 6049:
        registers = call(1100, {'keys': ['peripheral_data'], 'return_laser': False}).get('peripheral_data')
        ok = isinstance(registers, list) and all(
            v['id'] < len(registers)
            and type(registers[v['id']]) is int
            and registers[v['id']] == v['data']
            for v in d.get('peripheral_data', [d])
        )
        return ok, registers
    if op == 6900:
        actual = call(1900)
        # Structural equality in Python also treats nested True and 1 as equal.
        return json.dumps(actual.get('signal'), sort_keys=True) == json.dumps(d['signal'], sort_keys=True), actual
    if op == 6901:
        actual = call(1803)
        return bin_feedback(actual, d['seq']), actual
    if op in (6801, 6802, 6803, 6804):
        containers = call(1020)['containers']
        check_slots = {c['container_name']: c for c in containers}
        require(check_slots and len(containers) == len(check_slots), '料箱反馈不完整')
        if op == 6804:
            slot = check_slots[d['container_name']]
            ok = slot['goods_id'] == d['goods_id'] and slot['has_goods'] is True
        elif op == 6802:
            ok = check_slots[d['container_name']]['has_goods'] is False
        elif op == 6801:
            ok = all(c['goods_id'] != d['goods_id'] for c in containers)
        else:
            ok = all(c['has_goods'] is False for c in containers)
        return ok, containers
    if op == 4012:
        names = call(1300)['maps']
        return d['map_name'] not in names, names
    if op in (6000, 6010, 6011, 6012):
        result = call(1850)
        status = result.get('status')
        ok = type(status) is int and status == {6000: 1, 6010: 2, 6011: 1, 6012: 0}[op]
        if op == 6000:
            ok = ok and result.get('sound_name') == d['name'] and (
                'loop' not in d or result.get('loop') is d['loop']
            )
        return ok, result
    if op == 4151:
        motors = call(1040, {'motor_names': [d['motor_name']]}).get('motor_info')
        item = motors[0] if isinstance(motors, list) and len(motors) == 1 else None
        ok = (
            isinstance(item, dict)
            and item.get('motor_name') == d['motor_name']
            and finite(item.get('error_code'))
            and item['error_code'] == 0
            and ('err' not in item or item['err'] is False or finite(item['err']) and item['err'] == 0)
        )
        return ok, motors
    if op == 4353:
        actual = call(1100, {'keys': ['3DTAG_slam_status'], 'return_laser': False})
        return actual.get('3DTAG_slam_status') is d['start'], actual
    if op == 6080:
        sample = call(1028)
        return load_matches(sample), sample
    return None, None


def extension_names(u):
    return [
        RPC[op].name
        for op in sorted(u.wire.ports)
        if op not in OWNED
        and (RPC[op].group != 'core' or op in SERVICE_OPS)
        and (
            not RPC[op].writes
            or u.wire.writable
            and ('clear_errors' if op == 4009 else 'maintenance') in u.caps.enabled
        )
    ]


def as_json(value):
    if isinstance(value, bytes):
        return dict(bytes=len(value), base64=base64.b64encode(value).decode('ascii'))
    return value


class DeviceOperations(ObstacleRules):
    def device_result(self, ticket, phase, sequence=None, *, released=False):
        with self.dispatch.lock, self.db:
            row = self.db.execute(
                'UPDATE rk_device_ops SET state=?,sequence=COALESCE(?,sequence) WHERE ticket=?',
                (phase, sequence, ticket),
            )
            require(row.rowcount == 1, '未找到原设备操作记录')
            if released:
                state = self.dispatch.state()
                require(state.get('rk_device', {}).get('ticket') == ticket, '设备操作授权已变化')
                state['rk_device'] = {}
                self.dispatch.store_state(state)
        if released:
            self.device_intent = {}

    def observation_result(self, ticket, sequence, confirmed, feedback):
        phase = 'verified' if confirmed else 'mismatch'
        with self.dispatch.lock, self.db:
            updated = self.db.execute(
                'UPDATE rk_device_ops SET state=?, sequence=? WHERE ticket=? '
                "AND state IN ('awaiting_feedback','unknown','mismatch')",
                (phase, sequence, ticket),
            )
            require(updated.rowcount == 1, '原设备操作状态已经变化')
            row = self.db.execute(
                'UPDATE rk_device_feedback SET observed=? WHERE ticket=?',
                (json.dumps(feedback, ensure_ascii=False, allow_nan=False), ticket),
            )
            require(row.rowcount == 1, '缺少设备操作观测记录')
        return phase

    def device_history(self, unit, ticket=None):
        require(unit.row.get('equipment_feedback') is True, '未启用独立设备观测')
        query = (
            'SELECT o.ticket, o.action, o.api, o.sequence, o.state, f.observed '
            'FROM rk_device_ops o JOIN rk_device_feedback f ON o.ticket=f.ticket WHERE o.vehicle=?'
        )
        args = [unit.name]
        if ticket is not None:
            require(isinstance(ticket, str) and NAME.fullmatch(ticket), '设备操作票无效')
            query += ' AND o.ticket=?'
            args.append(ticket)
        with self.dispatch.lock:
            rows = self.db.execute(query + ' ORDER BY o.rowid DESC LIMIT 12', args).fetchall()
        return [
            dict(ticket=t, action=action, api=op, sequence=seq, state=phase,
                 feedback=json.loads(value) if value else {})
            for t, action, op, seq, phase, value in rows
        ]

    def review_effect(self, unit, ticket):
        """Re-read the original execution after a lost reply. No state-changing retry."""
        require(self.writable and 'maintenance' in unit.caps.enabled
                and isinstance(ticket, str) and NAME.fullmatch(ticket), '请核对设备操作票及权限')
        with self.dispatch.lock:
            row = self.db.execute(
                'SELECT o.sequence,o.state,f.intent,f.reply FROM rk_device_ops o '
                'JOIN rk_device_feedback f ON o.ticket=f.ticket WHERE o.vehicle=? AND o.ticket=?',
                (unit.name, ticket),
            ).fetchone()
        require(row and row[1] in ('unknown', 'mismatch', 'awaiting_feedback'), '没有可核对的未决设备操作')
        sequence, _, raw, response = row
        intent = json.loads(raw)
        require(intent['vehicle'] == unit.name and intent['map_id'] == self.mid
                and intent['revision'] == self.revision, '原车辆、地图或清单修订已变化')
        # A read-only recheck must not cause a new write even when the response was lost.
        unit.guard()
        if intent['op'] == 4356:
            require_shape_profile(intent['target'], unit.info.get('features'))
        reply = json.loads(response) if response else None
        feedback = observation.confirm(unit, intent, sequence, reply)
        self.observation_result(ticket, sequence, True, feedback)
        self.event(unit.name, 'device-reconciled', ticket)
        return dict(ticket=ticket, confirmed=True, state='verified', sequence=sequence, feedback=feedback)

    def verify_device(self, unit, ticket):
        """Reconcile a previous movement without reissuing it, also after restart."""
        item = self.device_intent
        require(
            item and item['ticket'] == ticket and unit.name == item['vehicle'] and self.mid == item['map_id'],
            '调试会话已变化',
        )
        if item['action'] == 'single_test':
            deadline = time.monotonic() + 0.7
            while True:
                count = unit.wire.count
                current = unit.observe()
                if current.get('current_station') != item['target'] or statuses(current).get(ticket) == 4:
                    break
                if time.monotonic() >= deadline or not unit.wire.wait_sample(count, deadline):
                    break
        p = unit.guard()
        self.verify_map(unit, p)
        self.verify_active(unit)
        require(
            self.at(p, item['target'])
            and self.at(unit.wire.call(1004), item['target'])
            and load_matches(p['fork'])
            and load_matches(unit.wire.call(1028)),
            '调试停车或载态未核实',
        )
        if item['action'] == 'single_test':
            live = unit.wire.call(1110, {'task_ids': [ticket]})
            require(statuses(live) == {ticket: 4} and statuses(p).get(ticket) == 4, '调试段未确认结束')
        else:
            live = unit.wire.call(3101, {'task_list_name': item['name']})['tasklist_status']
            require(
                live['taskListName'] == item['name'] and live['taskListStatus'] == 4 and item.get('accepted'),
                '未核实本次预存任务链的受理和完成',
            )
        self.device_result(ticket, 'verified', released=True)
        self.event(unit.name, 'device-confirmed', ticket)
        return dict(confirmed=True, ticket=ticket, feedback=live)

    def device(self, u, body):
        action = body.get('action')
        require(isinstance(action, str) and action in extension_names(u), '未授权、能力不适用或需从业务入口执行')
        op = BY_NAME[action]
        rpc = RPC[op]
        if op in MIN_VERSION:
            require(firmware(u.info['version']) >= MIN_VERSION[op], '此版本未支持该接口')
        data, binary = encode_device(op, body.get('parameters', {}), body.get('attachment'), u)
        call = u.wire.call
        if not rpc.writes:
            result = call(op, data)
            if op == 1676:
                validate_recognition(data, result)
            if op == 1509:
                check_calibration_devices(result)
            if op == 1668:
                camera_payload(result)
            if op == 1008:
                require(
                    type(result.get('brake', result.get('barke'))) is bool
                    and (
                        'brake' not in result or 'barke' not in result or result['brake'] is result['barke']
                    ),
                    '抱闸字段缺失或冲突',
                )
            response = dict(action=action, api=op, sequence=u.wire.exchange[1], result=as_json(result))
            if op == 1665:
                response['tag_page'] = validate_tag_page(
                    result, data['index'], data['num'], u.info.get('current_map')
                )
            if op == 1676:
                response['response_id'] = u.wire.variants.get(op, rpc.reply)
            if op in (1023, 1510):
                response['calibration'] = calibration_status(op, result)
            return response
        ticket = body.get('ticket')
        require(
            self.writable
            and body.get('confirm') is True
            and isinstance(ticket, str)
            and NAME.fullmatch(ticket)
            and type(body.get('map_id')) is type(self.mid)
            and body.get('map_id') == self.mid
            and type(body.get('revision')) is int
            and body.get('revision') == self.revision,
            '写操作须确认车号、图版、清单修订和单次编号',
        )
        require(
            not self.pending and not self.scan and not self.fork_request and not self.device_intent,
            '存在未核对的设备或地图操作',
        )
        clearing = op in (4009, 4801, 4803, 4151)
        if not clearing:
            self.fence()
        else:
            require(
                not self.busy
                and all(
                    not j.get('vehicle') or j['vehicle'] == u.name and j['state'] == 'unknown'
                    for j in self.open_jobs()
                ),
                '当前授权未核实，禁止清错',
            )
        p = u.guard(permit=not clearing)
        if op == 4353:
            require(1100 in u.wire.ports, '二维码建图需要启用批量状态回读')
        if op == 4356:
            # guard() has just fetched 1000 for this vehicle. Validate before reserving a write ticket.
            require(self.cfg['mode'] == 'loopback', '4356 候选仅允许回环试验')
            require_shape_profile(u.row.get('shape_target'), u.info.get('features'))
        require(
            scan_state(p) == 0
            and p.get('charging') is False
            and p.get('manual_charge') is False
            and p.get('auto_charge') is False,
            '请核实扫描或接桩状态',
        )
        if not clearing:
            require(load_matches(p['fork']) and load_matches(call(1028)), '设备维护仅在确认空载后进行')
        if op == 4012:
            maps = call(1300)
            require(
                data['map_name'] in maps['maps']
                and maps['current_map'] != data['map_name']
                and p.get('current_map') != data['map_name'],
                '不得删除当前地图',
            )
        if op == 4151:
            require(1040 in u.wire.ports, '清错须同时启用电机回读')
        if op == 4009:
            require(
                self.supports('clear_errors', u.name)
                and isinstance(body.get('reason'), str)
                and 0 < len(body['reason'].strip()) <= 160,
                '人工复核故障后填写处理记录',
            )
        watched = observation.observed_action(op, data)
        proof = None
        if watched:
            require(self.cfg['mode'] == 'loopback', '设备观测仅在隔离环境启用')
            proof = observation.prepare(u, op, data, self.mid, self.revision)
        movement = op in (3051, 3106)
        barrier = self.prepare_obstacles(u, op, data, ticket, p) if op in (4350, 4351, 4352) else None
        if movement:
            require(
                self.motion
                and len(self.roster) == 1
                and self.supports('manual_motion', u.name)
                and self.mid
                and self.at(p, p['current_station']),
                '仅允许单车独占调试',
            )
            self.verify_map(u, p)
            self.verify_active(u)
            self.verify_obstacles(manual=True)
            start = p['current_station']
            target = data['id'] if op == 3051 else start
            if op == 3051:
                require(
                    start in self.roads().transit
                    and target in self.roads().transit
                    and (start, target) in self.roads().edges
                    and not getattr(self, 'closures', {}),
                    '自主调试限单一直接相连的普通站点',
                )
                data.update(source_id=start, task_id=ticket)
            else:
                require(data['name'] in call(3115)['tasklists'], '预存检查链不存在')
            intent = dict(
                ticket=ticket,
                vehicle=u.name,
                map_id=self.mid,
                action=action,
                target=target,
                name=data.get('name'),
                start=start,
            )
        with self.dispatch.lock, self.db:
            require(
                not self.db.execute('SELECT 1 FROM rk_device_ops WHERE ticket=?', (ticket,)).fetchone(),
                '设备操作编号已使用，请核对原结果',
            )
            self.db.execute(
                'INSERT INTO rk_device_ops(ticket,vehicle,action,api,at,detail) VALUES(?,?,?,?,?,?)',
                (ticket, u.name, action, op, time.time(), str(body.get('reason', ''))[:160]),
            )
            if proof:
                self.db.execute(
                    'INSERT INTO rk_device_feedback(ticket,intent) VALUES(?,?)',
                    (ticket, json.dumps(proof, ensure_ascii=False, allow_nan=False)),
                )
            if movement:
                state = self.dispatch.state()
                state['rk_device'] = intent
                self.dispatch.store_state(state)
            if barrier:
                state = self.dispatch.state()
                state['rk_barrier_pending'] = barrier
                self.dispatch.store_state(state)
        if movement:
            self.device_intent = intent
        if barrier:
            self.barrier_pending = barrier
            self.barrier_check = 0
        self.event(u.name, 'device-intent', f'{ticket} {action} {op}')
        previous = u.wire.exchange
        try:
            if op == 9300:
                u.wire.configure_push(
                    data['interval'],
                    included=data.get('included_fields'),
                    excluded=data.get('excluded_fields'),
                )
                require(u.wire.configured.wait(1.6), '本连接推送配置未核实')
                if u.wire.push_failure:
                    raise u.wire.push_failure
                result = u.wire.push_reply
                sequence = u.wire.push_sequence
            else:
                result = call(op, data, binary=binary) if binary is not None else call(op, data)
                sequence = u.wire.exchange[1]
        except Rejected as exc:
            self.event(u.name, 'device-rejected', f'{ticket} {exc.code}')
            if barrier:
                self.complete_obstacles(u, ticket, 'rejected', sequence=u.wire.exchange[1])
                raise
            self.device_result(
                ticket,
                'rejected',
                u.wire.push_sequence if op == 9300 else u.wire.exchange[1] if u.wire.exchange else None,
                released=movement and exc.code in (40000, 40001, 40002, 40003, 40101, 40202),
            )
            raise
        except (ValueError, OSError):
            sent = u.wire.exchange
            number = sent[1] if proof and sent and sent is not previous and sent[0] == op else None
            self.device_result(ticket, 'unknown', number)
            raise
        if proof:
            with self.dispatch.lock, self.db:
                self.db.execute('UPDATE rk_device_feedback SET reply=? WHERE ticket=?',
                                (json.dumps(result, allow_nan=False), ticket))
                self.db.execute("UPDATE rk_device_ops SET state='awaiting_feedback',sequence=? WHERE ticket=?",
                                (sequence, ticket))
        else:
            self.device_result(ticket, 'awaiting_feedback', sequence)
        confirmed, feedback = None, None
        if movement:
            if op == 3106:
                status = call(3101, {'task_list_name': data['name']})['tasklist_status']
                require(
                    status['taskListName'] == data['name'] and status['taskListStatus'] == 2,
                    '尚未核实本次预存任务链正在执行',
                )
                intent['accepted'] = True
                self.persist(rk_device=intent)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                time.sleep(0.1)
                try:
                    feedback = self.verify_device(u, ticket)
                    confirmed = True
                    break
                except ValueError:
                    continue
            require(confirmed, '调试动作未决，请按原编号核对')
        elif barrier:
            feedback = call(1019).get('user_objects')
            self.verify_map(u, u.guard())
            self.verify_active(u)
            confirmed = matches(feedback, self.expected_objects(u, barrier['target']))
        elif op == 1799:
            confirmed = call(1800, data) == binary
        elif op in (6030, 6034):
            name = (data.get('language', '') + '/' if op == 6034 and data.get('language') else '') + body[
                'parameters'
            ]['name']
            confirmed = call(6031, dict(name=name)) == (binary if op == 6034 else data[:-20])
        elif op in (4091, 9300):
            confirmed, feedback = u.wire.verify_push(u.name, data, fresh_connection=op == 4091)
        elif proof:
            try:
                feedback = observation.confirm(u, proof, sequence, result)
                confirmed = True
            except (ValueError, OSError) as exc:
                confirmed, feedback = False, dict(detail=str(exc)[:240])
        elif op == 1675:
            image = observation.projection_bytes(result, data)
            feedback = dict(bytes=len(image), template=data['fileName'], request=data['type'])
            confirmed = True
        else:
            confirmed, feedback = expected_feedback(op, data, u)
        if confirmed and op in (4800, 4801, 4802, 4803, 4009):
            # Reconcile the post-command stream as well as 1050. A pre-clear
            # packet can still be in flight when the acknowledgement arrives.
            key = 'warnings' if op in (4802, 4803) else 'errors'

            expected_codes = alarm_codes(feedback)
            end = time.monotonic() + 1.5
            confirmed = False
            while time.monotonic() < end:
                observed = u.observe()
                if observed['create_on'] != p['create_on'] and u.owned(observed.get('current_lock')):
                    try:
                        current_codes = alarm_codes(observed.get(key))
                    except ValueError:
                        break
                    if current_codes == expected_codes:
                        confirmed = True
                        break
                time.sleep(0.035)
        status = 'verified' if confirmed else 'mismatch' if confirmed is False else 'acknowledged'
        if proof:
            self.observation_result(ticket, sequence, confirmed, feedback)
        elif barrier and confirmed:
            self.complete_obstacles(u, ticket, status, sequence=sequence)
        else:
            self.device_result(ticket, status, sequence)
        self.event(u.name, 'device-' + status, ticket)
        return dict(
            ticket=ticket,
            action=action,
            api=op,
            sequence=sequence,
            result=as_json(result),
            confirmed=confirmed,
            feedback=feedback,
            state=status,
        )
