"""Guarded 3051 fork attributes carried on the normal 3066 route. No raw device commands."""
from field.robokit_evidence import require, load_matches
from field.site_operations import finite

SELF = 'SELF_POSITION'
HEIGHTS = ('start_height', 'fork_mid_height', 'end_height')


def fork_attributes(step):
    op = step.get('operation', 'Wait')
    require(op in ('Wait', 'ForkHeight', 'ForkForward'), '载货动作请使用搬运工单，其他附加动作未开放')
    result = {key: step[key] for key in (*HEIGHTS, 'fork_dist', 'operation') if key in step}
    heights = [k for k in HEIGHTS if k in result]
    require(all(finite(step[k]) and 0.085 <= step[k] <= 1.6 for k in heights), '任务链叉高须在 0.085–1.6 m')
    require(
        (op == 'ForkHeight') == bool(heights)
        and (op != 'ForkHeight' or 'fork_mid_height' in step or 'end_height' in step),
        '定高需要 ForkHeight 以及途中或到站高度',
    )
    require((op == 'ForkForward') == ('fork_dist' in step), '前移需要 ForkForward 和前移目标距离')
    if op == 'ForkForward':
        require(finite(step['fork_dist']) and 0 <= step['fork_dist'] <= 0.3, '隔离前移轴目标超限')
    return result


def chain_steps(fleet, steps):
    types = {p['instanceName']: p['className'] for p in fleet.doc['advancedPointList']}
    nodes = [steps[0]['source_id']]
    options = []
    extended = False
    for step in steps:
        a, b = step['source_id'], step['id']
        if extended:
            require(
                a == b == SELF
                and set(step) == {'id', 'source_id', 'operation', 'fork_dist'}
                and step['operation'] == 'ForkForward'
                and finite(step['fork_dist'])
                and step['fork_dist'] == 0,
                '前移后须原地收回，禁止伸叉行车',
            )
            nodes.append(nodes[-1])
            options.append(fork_attributes(step))
            extended = False
            continue
        require(SELF not in (a, b) and types.get(a) == types.get(b) == 'LocationMark', '任务链只能经过普通站点')
        require(a == nodes[-1] and len(fleet.path(a, b)[0]) == 1, '任务链断开、跳点或路线有歧义')
        opts = fleet.chain_options(step)
        if opts.get('operation') == 'ForkForward':
            require(opts['fork_dist'] >= 0.01, '前移动作需至少 0.01 m，零位仅用于原地收回')
            extended = True
        nodes.append(b)
        options.append(opts)
    require(not extended, '前移后须有原地收回段')
    return nodes, options


def options(job):
    return job['spec'].get('work', {}).get('options', []) if job['kind'] == 'chain' else []


def retract_at(job, k):
    ops = options(job)
    return (
        k > 0
        and k < len(ops)
        and ops[k].get('operation') == 'ForkForward'
        and ops[k].get('fork_dist') == 0
        and ops[k - 1].get('operation') == 'ForkForward'
        and ops[k - 1].get('fork_dist', 0) > 0
        and job['goals'][k] == job['goals'][k - 1]
    )


def distance_before(job):
    k = job['leg']
    if not retract_at(job, k):
        return 0.0
    target = options(job)[k - 1]['fork_dist']
    prev = job.get('extension_proof', {})
    require(
        prev.get('leg') == k - 1
        and prev.get('grant') == job['grant']
        and prev.get('target') == target
        and prev.get('vehicle') == job['vehicle']
        and prev.get('segment') == job['completed_legs'][-1][-1]['task_id'],
        '前移段缺少原授权到位证据',
    )
    return target


def verify_stopped(caps, pushed, actual, *, loaded=False):
    """Neither a good push nor a subsequent empty reading cancels a conflicting 1028."""
    for sample in (pushed, actual):
        require(
            load_matches(sample, loaded)
            and sample['fork_pressure_actual'] <= caps.capacity
            and sample.get('fork_auto_flag') is True,
            '未核实带货载荷及自动许可' if loaded else '未核实空载及货叉自动许可',
        )
        require(caps.height(sample.get('fork_height')), '叉高缺失或超出车型范围')
    if abs(actual['fork_height'] - pushed['fork_height']) >= 0.005:
        raise ValueError(
            f"叉高回读与推送不一致，推送 {pushed['fork_height']:.3f} m，主动回读 {actual['fork_height']:.3f} m"
        )


def verify_reach(caps, sample, expected=0.0, *, paused=False):
    value = sample.get('forward_val') if isinstance(sample, dict) else None
    if not caps.reach:
        require(not expected and (value is None or finite(value) and abs(value) < 0.002), '未核准前移机构或尚未收回')
        return
    require(
        finite(value) and 0 <= value <= caps.reach and type(sample.get('forward_in_place')) is bool,
        '前移轴距离或到位反馈缺失',
    )
    if paused and expected:
        require(value <= expected + 0.002, '暂停后前移轴超过原许可范围')
    else:
        require(sample['forward_in_place'] and abs(value - expected) < 0.002, '前移轴尚未到位或未核实收回')


def feedback(job, unit, p):
    seg = job['segments'][-1]
    if job['kind'] != 'chain' or seg.get('operation') not in ('ForkHeight', 'ForkForward'):
        return
    actual = unit.wire.call(1028)
    for f in (actual, p.get('fork', {})):
        require(
            load_matches(f) and f.get('fork_auto_flag') is True and unit.caps.height(f.get('fork_height')),
            '任务链货叉模式、空载或叉高未核对',
        )
        verify_reach(unit.caps, f, seg.get('fork_dist', 0))
        if seg['operation'] == 'ForkHeight':
            target = seg.get('end_height', seg.get('fork_mid_height'))
            require(abs(f['fork_height'] - target) < 0.005, '等待空载任务链叉高核对')
    if seg['operation'] == 'ForkForward':
        job['extension_proof'] = dict(
            grant=job['grant'],
            leg=job['leg'],
            segment=seg['task_id'],
            vehicle=unit.name,
            target=seg['fork_dist'],
            observed=actual['forward_val'],
            at=p['create_on'],
        )
        job.setdefault('extension_records', []).append(job['extension_proof'])


def margins(job, first, stations):
    # A measured or planned extension adds to the normal swept disc until retraction is verified.
    from warehouse_sim.route_graph import occupied_cells
    from field.robokit_roads import CellMask

    for k, op in enumerate(options(job)):
        dist = op.get('fork_dist', 0)
        if dist and k + 1 >= first:
            yield CellMask(occupied_cells([stations[job['goals'][k]]], radius=2.4 + dist))


def actuated_route(fleet, start, job):
    from field.robokit_roads import CellMask

    legs = []
    cells = list(margins(job, 0, fleet.geometry['stations']))
    meters = 0.0
    for k, end in enumerate(job['goals']):
        if retract_at(job, k):
            require(start == end, '原地收回站点不一致')
            legs.append([(SELF, SELF)])
        else:
            edges, area, cost = fleet.path(start, end)
            require(len(edges) == 1, '前移链要求直连')
            legs.append([(start, end)])
            cells.append(area)
            meters += cost
            start = end
    return legs, CellMask.combine(cells), meters, {}


def pause_limit(job):
    if job['kind'] != 'chain' or job['segments'][-1].get('operation') != 'ForkForward':
        return 0.0
    return job['segments'][-1]['fork_dist'] or distance_before(job)


def verify_pause(fleet, job, unit, p):
    limit = pause_limit(job)
    if limit:
        value = p['fork']['forward_val']
        verify_reach(unit.caps, p['fork'], limit, paused=True)
        if value or not p['fork']['forward_in_place'] or retract_at(job, job['leg']):
            target = job['goals'][job['leg']]
            require(fleet.at(p, target) and fleet.at(unit.wire.call(1004), target), '前移机构已动作，须先核实停车位置')
    return p['fork'].get('forward_val', 0.0) if unit.caps.reach else 0.0
