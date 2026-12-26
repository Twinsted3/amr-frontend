"""Installation records, read only at server startup. Never accept these via HTTP."""
from dataclasses import dataclass
import json
import math
import re

from field.robokit_evidence import require

SCOPES = ('survey', 'workshop')
BASIC = {'controller_identity', 'emergency_stop', 'loss_of_link_stop', 'isolated_work_area'}
CHECKS = {
    'survey': BASIC | {'manual_deadman', 'fork_limits', 'scan_2d'},
    'workshop': BASIC | {
        'localization', 'vehicle_envelope', 'braking_clearance', 'motion_queue',
        'fork_feedback', 'pallet_detection', 'charger_interlock', 'stock_and_homes',
        'colored_routes', 'map_roundtrip',
    },
}
SURVEY = {'manual_motion', 'height'}
WORKSHOP = {
    'multi', 'height', 'transport', 'pallet_recognition', 'charge', 'automatic_charge',
    'human_work', 'holding', 'detour', 'yield', 'transfer', 'redispatch', 'handover',
    'truncation', 'closures', 'priority_change', 'parking',
}
INTERFACES = {
    'diagnostics', 'sensors', 'bin', 'tools', 'geo', 'routes', 'alerts', 'resources', 'io',
}
# This policy cannot authorize arbitrary writes, test reply variants, maintenance
# commands, a 3D archive, a raw 3066 append or a browser-supplied controller.
LIMITS = {'min_height', 'max_height', 'capacity_kg', 'firmware', 'interfaces', 'features'}


@dataclass(frozen=True)
class SocLimits:
    work_reserve: float = 0.20
    charge_reserve: float = 0.02
    target: float = 0.90

    def reserve(self, kind):
        return self.charge_reserve if kind == 'charge' else self.work_reserve

    @classmethod
    def read(cls, data):
        require(isinstance(data, dict) and set(data) == {'work_reserve', 'charge_reserve', 'target'}
                and all(type(v) in (float, int) and math.isfinite(v) for v in data.values()),
                '请核对业务余量、去桩余量和充电目标')
        result = cls(**data)
        require(0.20 <= result.work_reserve < result.target <= 1.0
                and 0.02 <= result.charge_reserve < result.work_reserve and 0.90 <= result.target,
                '电量范围不符，业务余量不低于 20%，去桩余量不低于 2%，充电目标不低于 90%')
        return result


DEFAULT_SOC = SocLimits()


def soc_limits(site):
    return getattr(site, 'energy_limits', DEFAULT_SOC)


def workshop_enabled(site):
    return site.lab or getattr(site, 'scope', None) == 'workshop'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False, ensure_ascii=False)


def text_value(value):
    return isinstance(value, str) and value.strip() == value and 0 < len(value) <= 120 and value.isprintable()


def checklist(scope, cfg):
    return CHECKS[scope] | ({'waiting_order_v1'} if cfg.get('business_orders') else set())


def draft(cfg, scope, maps):
    require(scope in SCOPES, '部署用途无效')
    return dict(schema=1, purpose='rehearsal' if cfg['mode'] == 'loopback' else 'field',
                scope=scope, reference='', checks={k: False for k in sorted(checklist(scope, cfg))},
                configuration=cfg, maps=maps)


def validate_site_device(row, scope):
    require(scope in SCOPES and row.keys() >= LIMITS and text_value(row['firmware']),
            '现场车辆须明确固件、功能、接口、载荷和叉高')
    require(row['version'] == 2 and row.get('map_transfer', 'separate') == 'separate'
            and row.get('push_id', 19301) == 19301 and not row.get('legacy_location'),
            '本档只核准标准 V2、19301 推送和分步切图')
    features, interfaces = set(row['features']), set(row['interfaces'])
    require(interfaces <= INTERFACES, '接口超出已核准范围')
    if scope == 'survey':
        require(features <= SURVEY, '单车调试仅允许点动、定高和建图')
    else:
        from field.robokit_policy import validate_vehicle_performance
        from dispatch_core.scheduling_policy import VEHICLE_PERFORMANCE_BOUNDS
        require(set(validate_vehicle_performance(row.get('performance', {}))) == set(VEHICLE_PERFORMANCE_BOUNDS),
                '请填写空载、载货速度和耗电及作业时间')
        require({'multi', 'height', 'transport', 'pallet_recognition', 'charge', 'parking'} <= features
                and features <= WORKSHOP and {'bin', 'routes', 'resources'} <= interfaces
                and 'performance' in row, '分色车队须核准车辆性能、搬运、识别、停靠与充电能力')


def check_zones(cfg):
    z = cfg.get('zoning')
    require(isinstance(z, dict) and all(isinstance(z.get(k), dict) and z[k] for k in (
        'basis', 'homes', 'coordinates', 'stations', 'directions', 'headings', 'cells', 'kinematics',
    )), '缺少实测站点、车型参数或分色基准')
    points = z['stations']
    require(set(points) == set(z['headings']) == set(z['coordinates'])
            and set(z['cells']) == {n for n, (_, role) in points.items() if role == 'work'}
            and {zone for zone, _ in points.values()} == set('BYG')
            and z.get('red') == ['BP09', 'BP10'], '分色、工位、坐标或共用通道未完整审核')
    for kind, role in [('holding_stations', 'stop'), ('yield_stations', 'wait')]:
        require(set(cfg.get(kind, ())) == {k for k, (_, r) in points.items() if r == role},
                '等待或让行站清单不完整')
    stock = z.get('initial_stock')
    require(isinstance(stock, dict) and stock and set(stock) <= set(z['cells'])
            and all(type(v) is int and 0 < v <= 2147483647 for v in stock.values()) and len(stock) == len(set(stock.values())),
            '须核对实际在库托盘编号及工位，不允许空缺或重复')
    limits = z['kinematics']
    require(set(limits) == {'empty', 'loaded', 'reverse', 'dock', 'acceleration', 'braking',
                            'pivot', 'bend', 'radius', 'empty_soc_per_m', 'loaded_soc_per_m'}
            and all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in limits.values()),
            '车队运动或耗电参数不完整')
    for row in cfg['vehicles']:
        require(not cfg.get('auto_charge') or 'automatic_charge' in row['features'],
                '自动补能须逐车核准')
        if cfg.get('business_orders'):
            require('io' in row['interfaces'], '提前接单须逐车核准等待队列')


class SiteConfig(dict):
    """A validated local record bound to the complete parsed config and approved map versions."""

    def __init__(self, cfg, record):
        super().__init__(cfg)
        require(isinstance(record, dict) and set(record) == {
            'schema', 'purpose', 'scope', 'reference', 'checks', 'configuration', 'maps',
        } and type(record['schema']) is int and record['schema'] == 1
            and record['scope'] in SCOPES and text_value(record['reference']),
            '现场核准单缺少用途、记录编号或版本无效')
        self.scope = record['scope']
        self.purpose = record['purpose']
        self.reference = record['reference']
        self.snapshot = canonical(record['configuration'])
        self.check(cfg)
        checks = record['checks']
        require(isinstance(checks, dict) and set(checks) == checklist(self.scope, cfg)
                and all(x is True for x in checks.values()), '现场核准项目缺失或未全部核实')
        require(not ({'reserve', 'append_routes'} & cfg.keys()), '现场档案禁止备用清单和普通追加')
        require('charging_strategy' not in cfg or (
            self.purpose == 'rehearsal' and self.scope == 'workshop'
            and cfg['charging_strategy'] in ('fixed', 'adaptive')
        ), '桩位策略对照仅限回环车间')
        maps = record['maps']
        require(isinstance(maps, list), '核准地图清单无效')
        self.maps = {}
        if self.scope == 'survey':
            require(not maps and len(cfg['vehicles']) == 1
                    and set(cfg) <= {'vehicles', 'warehouse', 'write', 'allow_motion', 'mode', 'scan_preview'},
                    '调试建图须单车隔离，不能启用业务调度')
        else:
            require(self.purpose != 'field' or 'energy_limits' in cfg, '请按现场电池和桩位配置电量参数')
            self.energy_limits = SocLimits.read(cfg['energy_limits']) if 'energy_limits' in cfg else DEFAULT_SOC
            check_zones(cfg)
            require(maps, '须提供完整的已核准分色地图')
            for doc in maps:
                validate_installation(doc, cfg, self.purpose)
                name = doc['header']['mapName']
                require(name not in self.maps, '不同版本请使用独立图名')
                self.maps[name] = doc

    def check(self, cfg):
        require(self.purpose == ('rehearsal' if cfg['mode'] == 'loopback' else 'field')
                and self.snapshot == canonical(cfg), '核准单用途、车队、站场或参数与部署配置不匹配')

    def approved_map(self, doc):
        from field.robokit_site import same_map
        require(self.scope == 'workshop' and isinstance(doc, dict)
                and same_map(self.maps.get(doc.get('header', {}).get('mapName')), doc),
                '未核准该分色地图。请核对图名、版本、测绘底图及路网后重新审核')


def validate_installation(doc, cfg, purpose):
    """Validate everything needed for a first map start before opening a single connection."""
    from common.maps import parse_map
    from field.robokit_fleet import RoboKitFleet, stopped_body
    from warehouse_sim.route_graph import RouteGraph, forklift_footprint
    validate_background(doc, purpose)
    geo = parse_map(doc)
    z = cfg['zoning']
    RoboKitFleet.validate_layout(doc, geo, z)
    require(all(forklift_footprint(r['model']) is not None for r in cfg['vehicles']),
            '未提供该车型的已核准车体轮廓')
    claimed = set()
    for name in z['homes'].values():
        cells = stopped_body(*geo['stations'][name])
        require(cells.isdisjoint(claimed), name + ' 车位与其他车位占用重叠')
        claimed.update(cells)
    require(not any(v for k, v in doc.items() if k not in {
        'header', 'advancedPointList', 'advancedCurveList', 'coil', 'survey', 'normalPosList', 'navigation',
    }), '存在未核准的附加图层')
    if 'navigation' in doc:
        options = doc['navigation']
        require(isinstance(options, dict) and set(options) == {'route_buffer'}
                and type(options['route_buffer']) in (int, float) and 2.4 <= options['route_buffer'] <= 3,
                '现场图不可用未核准的通行区域或缩小规划缓冲距离')
    for p in doc['advancedPointList']:
        cell = p.get('workcell')
        props = p.get('property', [])
        require(type(p.get('ignoreDir')) is bool and abs(p['dir']) <= math.pi
                and (props == [] if not cell else props == [
                    dict(key='prepoint', type='string', stringValue=cell['ingress'][0])
                ]), '站点朝向、转向入口或附加动作未核准')
    for e in doc['advancedCurveList']:
        require(all(p.get('key') in ('movestyle', 'direction') for p in e.get('property', [])),
                '道路包含未核准的附加动作')

    # Same 2.4 m body radius as zone(). RouteGraph samples at <= 0.20 m.
    # Account for half a sample interval, registration error and grid resolution.
    distance = math.hypot(2.4, 0.1) + doc['survey']['fit']['max_error_m'] + doc['header']['resolution']/2
    buckets = {}
    for point in doc['normalPosList']:
        x, y = point['x'], point['y']
        buckets.setdefault((math.floor(x/distance), math.floor(y/distance)), []).append((x, y))

    def clear(x, y):
        i, j = math.floor(x/distance), math.floor(y/distance)
        return all((u-x)**2 + (v-y)**2 >= distance**2
                   for k in (i-1, i, i+1) for l in (j-1, j, j+1)
                   for u, v in buckets.get((k, l), ()))

    graph = RouteGraph(document=doc, clearance=clear)
    require(set(graph.workcells) == set(z['cells']), '工位识别、工艺或进出路线异常')


def validate_background(doc, purpose):
    header = doc.get('header', {})
    scan = doc.get('survey', {})
    points = doc.get('normalPosList')
    require(isinstance(header, dict) and text_value(header.get('mapName'))
            and re.fullmatch('[A-Za-z0-9_-]{1,64}', header['mapName'])
            and text_value(header.get('version')) and type(header.get('resolution')) in (int, float)
            and 0 < header['resolution'] <= 0.1 and isinstance(scan, dict) and scan.get('purpose') == purpose
            and text_value(scan.get('source')) and text_value(scan.get('reference'))
            and isinstance(points, list) and len(points) >= 3 and not doc.get('advancedLineList'),
            '须核准实际测绘的二维点云、坐标配准记录和图版')
    from field.robokit_alignment import fit
    from common.maps import parse_map
    parse_map(doc)
    _, metadata = fit(scan.get('anchors'))
    require(scan.get('count') == len(points) and scan.get('fit') == metadata,
            '测绘点数、控制点或配准结果不一致')
    for p in points:
        require(isinstance(p, dict) and all(type(p.get(k)) in (int, float) and math.isfinite(p[k])
                                            for k in ('x', 'y')), '底图坐标无效')
    for axis in ('x', 'y'):
        low, high = min(p[axis] for p in points), max(p[axis] for p in points)
        require(low < high and all(low <= p['pos'][axis] <= high for p in doc['advancedPointList']),
                '分色站点超出测绘底图覆盖范围')
