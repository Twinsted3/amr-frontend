"""Independent read-back of local optional equipment, never a movement permit.

1900 allows a user JSON payload. equipment_v1 is a deployment contract for the
isolated controller only. It is not part of the vendor's documented fields.
"""
import base64
import math
import re
import time

from field.robokit_evidence import require


def observed_action(op, data):
    return op in (1901, 1902, 1903, 1904, 4356, 4357, 6910) or op == 1675 and data['type'] == 'setPoints'


def valid_count(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def number(v):
    return type(v) in (int, float) and abs(v) <= 10**9 and math.isfinite(v)


def valid_frame(row):
    return (
        isinstance(row, list) and len(row) == 4 and valid_count(row[0])
        and all(number(x) for x in row[1:]) and 0 <= row[-1] <= 1
    )


def read_observer(unit):
    require(
        unit.row.get('equipment_feedback') is True and 1900 in unit.wire.ports,
        '设备操作需要已配置的独立执行反馈通道',
    )
    result = unit.wire.call(1900)
    r = result.get('equipment_v1')
    require(
        isinstance(r, dict) and r.get('vehicle') == unit.name and r.get('device') == unit.row['device']
        and isinstance(r.get('boot'), str) and re.fullmatch('[a-f0-9]{24}', r['boot'])
        and all(valid_count(r.get(k)) for k in (
            'generation', 'api', 'sequence', 'sample', 'applied_sample', 'battery_updates', 'indicator_updates', 'frames', 'played'
        ))
        and r['applied_sample'] <= r['sample'] and r['sequence'] <= 65535 and r['api'] <= 65535
        and type(r.get('battery')) is bool and type(r.get('indicator')) is bool
        and isinstance(r.get('goods'), str) and isinstance(r.get('shelf'), str)
        and isinstance(r.get('projection'), list) and len(r['projection']) <= 256
        and r.get('trace') in ('idle', 'recording', 'playing')
        and isinstance(r.get('window'), list)
        and (not r['window'] or len(r['window']) == 2
             and all(isinstance(x, str) and re.fullmatch('[0-9]{1,20}', x) for x in r['window'])
             and int(r['window'][0]) <= int(r['window'][1]))
        and r['played'] <= r['frames'] <= 512
        and (not r['frames'] or valid_frame(r.get('first_frame')))
        and (not r['played'] or valid_frame(r.get('last_played'))),
        '设备观测缺失、类型无效或车号不符',
    )
    return r


def check_region(unit, expected):
    """1100 goods_region is the current contour. Never mistake a missing field for a verified clear."""
    actual = unit.wire.call(1100, dict(keys=['goods_region'], return_laser=False)).get('goods_region')
    require(isinstance(actual, dict) and actual.get('name') == expected, '货物轮廓名称未核实')
    points = actual.get('point')
    require(
        isinstance(points, list) and len(points) == (4 if expected else 0)
        and all(isinstance(v, list) and len(v) == 2 and all(number(x) for x in v) for v in points),
        '货物轮廓状态未核实',
    )
    return actual


def prepare(unit, op, data, map_id, revision):
    prior = read_observer(unit)
    target = unit.row.get('shape_target') if op == 4356 else None
    if op == 4356:
        require(1100 in unit.wire.ports, '清除前需启用轮廓回读')
        check_region(unit, prior['goods'])
        require(target in ('shelf', 'goods') and prior[target], '清除对象原本为空，不下发重复清除')
    return dict(vehicle=unit.name, map_id=map_id, revision=revision, op=op,
                parameters=data or {}, target=target, before=prior)


def projection_bytes(result, data):
    if isinstance(result, str) and data['type'] == 'setPoints':
        encoded = result
    else:
        require(
            isinstance(result, dict) and result.get('type') == data['type']
            and result.get('fileName') == data['fileName'] and 'filesName' not in result
            and 'results' not in result and isinstance(result.get('imageBase64'), str),
            '相机返回类型、模板或图像不匹配',
        )
        encoded = result['imageBase64']
    image = base64.b64decode(encoded, validate=True)
    require(image, '相机图像为空')
    return image


def check_reply_content(op, data, result):
    if op == 1675:
        return projection_bytes(result, data)
    if op == 6910:
        require(result.get('api_type') == data['api_type'], '复盘动作返回不一致')
        if data['api_type'] == 'replay':
            require(all(isinstance(result.get(k), str) for k in ('start', 'end') if k in result),
                    '复盘起止时间格式错误')


def sample_pair(unit, before, op, sequence):
    deadline = time.monotonic() + 0.9
    first = None
    while time.monotonic() < deadline:
        row = read_observer(unit)
        require(row['boot'] == before['boot'], '控制器已重启，旧操作不能用新会话确证')
        require(
            row['generation'] == before['generation'] + 1
            and row['api'] == op and row['sequence'] == sequence,
            '执行记录不是本次操作，不能凭应答确认',
        )
        # The controller may have sampled the previous output immediately before processing the command.
        require(row['applied_sample'] >= before['sample']
                and (not first or row['applied_sample'] == first['applied_sample']), '设备执行采样点倒退或变化')
        if row['sample'] > row['applied_sample']:
            if first is None:
                first = row
            elif row['sample'] > first['sample']:
                return first, row
        time.sleep(0.025)
    raise ValueError('尚未获得两次新的设备采样')


def verify_scripts(key, running, before, first, after):
    updates = key + '_updates'
    value = 'battery_sample' if key == 'battery' else 'indicator_output'
    require(all(row[key] is running for row in (first, after)), '脚本启停状态未生效')
    if running:
        require(before[updates] < first[updates] < after[updates], '脚本输出未持续更新')
        for row in (first, after):
            if key == 'battery':
                require(number(row.get(value)) and 0 <= row[value] <= 1, '电池脚本采样无效')
            else:
                require(valid_count(row.get(value)) and row[value] == row[updates] % 256, '灯光输出帧无效')
    else:
        require(
            before[key] and first[updates] == after[updates] and first[updates] >= before[updates]
            and value in first and value in after and first[value] is None and after[value] is None,
            '未确认原脚本停止输出',
        )
    other = 'battery' if key == 'indicator' else 'indicator'
    require(all(row[other] is before[other] for row in (first, after)), '另一脚本状态发生变化')
    return ('电池' if key == 'battery' else '氛围灯') + (
        f'脚本运行，输出计数 {first[updates]} → {after[updates]}' if running else '脚本已停止，两次采样均无新输出'
    )


def verify_trace(action, before, a, b, reply):
    if action == 'record_start':
        require(before['trace'] == 'idle' and a['trace'] == b['trace'] == 'recording'
                and 0 < a['frames'] < b['frames'] and not b['window'], '未确认连续采集')
        return f"采集中，已采集 {b['frames']} 帧"
    if action == 'record_end':
        require(before['trace'] == 'recording' and a['trace'] == b['trace'] == 'idle'
                and a['frames'] == b['frames'] >= before['frames'] > 0
                and a['window'] == b['window'] and b['window'], '未确认采集结束及记录区间')
        return f"采集结束，已保留 {b['frames']} 帧"
    require(
        before['frames'] == a['frames'] == b['frames'] > 0 and before['window']
        and before['window'] == a['window'] == b['window'] and before['first_frame'] == b['first_frame'],
        '复盘样本或起止区间不符',
    )
    if action == 'replay':
        require(before['trace'] == 'idle' and a['trace'] == b['trace'] == 'playing'
                and (0 < a['played'] < b['played'] or a['played'] == b['played'] == b['frames'])
                and (a['played'] != 1 or a['last_played'] == before['first_frame'])
                and (a['played'] == b['played'] or a['last_played'][0] < b['last_played'][0]),
                '未确认车端读取录制样本')
        require(all(reply[k] == b['window'][i] for i, k in enumerate(('start', 'end')) if k in reply),
                '复盘回复与实际采集区间不一致')
        return f"正在回放，已读 {b['played']} 帧"
    require(before['trace'] == 'playing' and a['trace'] == b['trace'] == 'idle'
            and a['played'] == b['played'] >= before['played'] > 0
            and a['last_played'] == b['last_played'], '复盘尚未停止')
    return '已停止回放，读取位置保持不变'


def confirm(unit, intent, sequence, reply=None):
    op = intent['op']
    before, data = intent['before'], intent['parameters']
    require(type(sequence) is int and 0 <= sequence <= 65535, '未取得原始发送序号')
    image = check_reply_content(op, data, reply) if reply is not None else None
    a, b = sample_pair(unit, before, op, sequence)
    extra = {}
    if op in (1901, 1902, 1903, 1904):
        text = verify_scripts('battery' if op < 1903 else 'indicator', op in (1901, 1903), before, a, b)
    elif op == 6910:
        text = verify_trace(data['api_type'], before, a, b, reply or {})
    elif op == 1675:
        require(a['projection'] == b['projection'] == data['points'], '回读的投影点与本次模板不符')
        query = dict(type='getImage', fileName=data['fileName'])
        actual = projection_bytes(unit.wire.call(1675, query), query)
        require(image is None or image == actual, '车端重新读取的投影图与设置结果不符')
        extra.update(template=data['fileName'], bytes=len(actual), points=len(data['points']))
        text = f"已核对 {len(data['points'])} 个投影点及回读图像"
    elif op in (4356, 4357):
        key = intent['target'] if op == 4356 else 'shelf'
        other = 'goods' if key == 'shelf' else 'shelf'
        expected = '' if op == 4356 else data['object_path']
        require(a[key] == b[key] == expected and a[other] == b[other] == before[other],
                '目标状态不符或其他对象也被修改')
        if op == 4356:
            extra['region'] = check_region(unit, b['goods'])
        text = ('货架描述' if key == 'shelf' else '货物形状') + ('已清除' if not expected else '已加载 ' + expected)
    else:
        raise ValueError('该动作无独立观测方法')
    unit.identify()
    require(unit.owned(unit.wire.call(1060)), '核对期间控制权已变化')
    return dict(detail=text, via=1900, first=a, after=b, **extra)
