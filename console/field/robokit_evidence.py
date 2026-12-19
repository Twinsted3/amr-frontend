"""Checks shared by both legacy probes and the commissioned TCP fleet."""
import math

from field.site_operations import finite, valid_pose


def measured_position(data):
    """A missing optional field is not evidence for motion or arrival."""
    return (
        isinstance(data, dict)
        and valid_pose([data.get(k) for k in ('x', 'y', 'angle')])
        and finite(data.get('confidence'))
        and 0.8 <= data['confidence'] <= 1
    )


def matching_position(push, live):
    """Confirm a stopped pose against an independent 1004 read, accounting for wraparound."""
    return (
        measured_position(push)
        and measured_position(live)
        and isinstance(push.get('current_station'), str)
        and push['current_station'] == live.get('current_station')
        and math.hypot(push['x'] - live['x'], push['y'] - live['y']) < 0.08
        and abs(math.remainder(push['angle'] - live['angle'], math.tau)) < 0.1
    )


def load_matches(fork, loaded=False):
    # 1028 uses kg. In Python, False == 0 and True > 0, neither is a measurement.
    mass = fork.get('fork_pressure_actual') if isinstance(fork, dict) else None
    return finite(mass) and (mass > 0 if loaded else mass == 0)


def scan_state(data):
    value = data.get('slam_status')
    require(type(value) is int and 0 <= value <= 4, '扫图状态缺失或无效')
    return value


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def statuses(data):
    package = data.get('task_status_package', data)
    require(isinstance(package, dict), '任务包无效')
    rows = package.get('task_status_list')
    require(isinstance(rows, list) and data.get('task_status_list', rows) == rows, '任务列表缺失或冲突')
    result = {}
    for row in rows:
        require(isinstance(row, dict), '任务条目无效')
        uid, status = row.get('task_id'), row.get('status')
        require(isinstance(uid, str) and uid and uid not in result and type(status) is int
                and status in (0, 1, 2, 3, 4, 5, 6, 7, 404), '任务 ID 或状态无效')
        result[uid] = status
    return result


def check_route(data, segments, states):
    """Preserve the reported execution order. Only compare current endpoints on active reports."""
    if len(segments) != len(states) or not segments:
        return False
    view = statuses(data)
    if any(code in (0, 7, 404) for code in view.values()):
        return False
    active = [(s['task_id'], code) for s, code in zip(segments, states) if code in (1, 2, 3)]
    for segment, code in zip(segments,states):
        observed=view.get(segment['task_id'])
        if observed is not None and observed!=code:
            return False
    actual = [(key, value) for key, value in view.items() if value in (1, 2, 3)]
    if actual != active:
        return False
    package = data.get('task_status_package', data)
    for segment, code in zip(segments, states):
        if code in (2, 3):
            for key, field in [('source_name', 'source_id'), ('target_name', 'id')]:
                if package.get(key) not in (None, '', segment[field]):
                    raise ValueError('车端当前执行路径与已发授权不符')
    return True


def alarm_codes(rows):
    """1050/226: the timestamp key identifies the code. New explicit fields must agree."""
    require(isinstance(rows, list), '报警列表未上报或格式无效')
    codes = set()
    for row in rows:
        require(isinstance(row, dict), '报警记录格式无效')
        labels = [k for k in row if isinstance(k, str) and k.strip().isdecimal()]
        require(len(labels) == 1, '报警码时间戳键缺失或不唯一')
        label = labels[0]
        require(
            len(label) == 5 and label.isascii() and label.isdecimal() and label.startswith('5'),
            '报警码格式无效',
        )
        code = int(label)
        stamp = row[label]
        require(type(stamp) is int and stamp >= 0, '报警时间戳无效')
        for field, expected in (('code', code), ('timestamp', stamp)):
            if field in row:
                require(type(row[field]) in (int, float) and row[field] == expected, f'报警 {field} 与原记录不符')
        require(
            isinstance(row.get('desc'), str) and type(row.get('times')) is int and row['times'] > 0,
            '报警描述或次数无效',
        )
        require(code not in codes, '报警码重复')
        codes.add(code)
    return codes


def check_alarms(values):
    for key in ('fatals', 'errors', 'warnings', 'notices'):
        rows = values.get(key)
        require(isinstance(rows, list), f'{key} 报警列表缺失或无效')
        if not rows:
            continue
        for code in sorted(alarm_codes(rows)):
            # A controller reporting an Error or Fatal in a lower severity list cannot grant motion.
            require(
                key not in ('fatals', 'errors') and code // 1000 not in (50, 52, 53)
                and code not in (54004, 54025, 54013),
                f'禁止派单的报警 {code}',
            )


def check_permits(values):
    for key in ('emergency', 'driver_emc', 'soft_emc', 'blocked', 'charging', 'auto_charge', 'manual_charge'):
        require(values.get(key) is False, f'{key} 异常或缺失')
    check_alarms(values)
    fork = values.get('fork')
    require(isinstance(fork, dict) and fork.get('fork_auto_flag') is True, '货叉不在自动模式')
    soc = values.get('battery_level')
    require(finite(soc) and 0 < soc <= 1, '电量无效或耗尽')


def stationary(values):
    speeds = [values.get(key) for key in ('vx', 'vy', 'w')]
    require(all(map(finite, speeds)) and type(values.get('is_stop')) is bool, '速度或停稳标志无效')
    return values['is_stop'] and max(map(abs, speeds)) <= .01
