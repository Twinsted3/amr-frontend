"""Separate deployment authorization, per-controller capabilities and protocol selection."""
from dataclasses import dataclass
from field.robokit_contract import GROUPS, SHAPE_PAGES, validate_variants
from field.robokit_evidence import require

# These are server functions, not advertised RoboKit model features. The installer
# selects a subset for a particular device. Unreviewed deployments retain their old ceiling.
FUNCTIONS = frozenset(
    {
        'multi',
        'manual_motion',
        'height',
        'reset',
        'chain_options',
        'transport',
        'pallet_recognition',
        'charge',
        'automatic_charge',
        'human_work',
        'holding',
        'detour',
        'yield',
        'transfer',
        'clear_errors',
        'redispatch',
        'handover',
        'truncation',
        'closures',
        'maintenance',
        'priority_change',
        'parking',
        'spatial_maps',
    }
)
OPTION_KEYS = {
    'interfaces',
    'features',
    'map_transfer',
    'shape_target',
    'push_id',
    'capacity_kg',
    'max_height',
    'reach_limit_m',
    'min_height',
    'firmware',
    'legacy_location',
    'performance',
    'legacy_scan_udp',
    'raw_index_reply',
    'recognition_reply',
    'projection_reply',
    'equipment_feedback',
    'map_suffix',
}


def checked_names(value, allowed, label):
    require(
        isinstance(value, list)
        and all(isinstance(x, str) and x in allowed for x in value)
        and len(value) == len(set(value)),
        label + '包含重复或未定义的能力',
    )
    return frozenset(value)


def validate_device(row, loopback, site=None):
    # A rehearsal on a loopback socket must have exactly the field restrictions.
    loopback = loopback and site is None
    if 'performance' in row:
        from field.robokit_policy import validate_vehicle_performance

        require(loopback or site is not None and site.scope == 'workshop', '现场车辆不能套用试验性能模型')
        validate_vehicle_performance(row['performance'])
    interfaces = checked_names(row.get('interfaces', []), GROUPS, '接口清单')
    features = checked_names(row.get('features', []), FUNCTIONS, '业务清单')
    require(
        type(row.get('legacy_scan_udp', False)) is bool
        and (not row.get('legacy_scan_udp') or loopback and row.get('version') == 1),
        'UDP 扫图仅限显式启用的旧版隔离配置',
    )
    if 'reach_limit_m' in row:
        require(
            loopback
            and type(row['reach_limit_m']) in (int, float)
            and 0.01 <= row['reach_limit_m'] <= 0.30
            and ('features' not in row or {'height', 'chain_options'} <= features),
            '前移叉须显式核准隔离机构、定高和任务链能力，行程 0.01–0.30 m',
        )
    if 'equipment_feedback' in row:
        require(loopback and row['equipment_feedback'] is True and 'io' in interfaces,
                '独立设备观测仅限启用 1900 的显式隔离车')
    for key in ('recognition_reply', 'projection_reply', 'raw_index_reply'):
        require(key not in row or row[key] is not None, '禁止空的试验应答编号')
    validate_variants(
        row.get('recognition_reply'), row.get('projection_reply'), row.get('raw_index_reply'),
        interfaces, loopback,
    )
    require(
        row.get('map_transfer', 'separate') in ('separate', 'combined')
        and (row.get('map_transfer') != 'combined' or 'localization' in interfaces),
        '合并上传切图需要定位扩展',
    )
    require(
        row.get('shape_target') in (None, *SHAPE_PAGES)
        and ('draft_shape' in interfaces) == bool(row.get('shape_target')),
        '4356 必须明确目标语义',
    )
    require(row.get('push_id', 19301) in (9301, 19301) and type(row.get('push_id', 19301)) is int, '推送编号无效')
    require(
        type(row.get('legacy_location', False)) is bool
        and (not row.get('legacy_location') or 'localization' in interfaces),
        '旧版确认定位需要显式配置',
    )
    require(row.get('map_suffix', '') in ('', '.smap'), '地图文件名后缀无效')
    if 'firmware' in row:
        require(isinstance(row['firmware'], str) and 0 < len(row['firmware']) <= 80, '固件版本无效')
    low, high, kg = row.get('min_height', 0.085), row.get('max_height', 1.6), row.get('capacity_kg', 2000)
    require(
        all(type(v) in (float, int) for v in (low, high, kg))
        and 0.085 <= low < high <= 1.6
        and 0 < kg <= 2000,
        '车型载荷或叉高范围无效',
    )
    if site is not None:
        from field.robokit_deployment import SiteConfig, validate_site_device
        require(isinstance(site, SiteConfig) and row in site['vehicles'], '未核准的设备档案')
        validate_site_device(row, site.scope)
    elif not loopback:
        require(
            not features
            and interfaces <= {'diagnostics', 'sensors', 'bin', 'tools', 'geo'}
            and row.get('push_id', 19301) == 19301
            and not row.get('legacy_location'),
            '现场部署不可扩展控制权限或启用试验协议',
        )


@dataclass(frozen=True)
class Capabilities:
    enabled: frozenset
    interfaces: frozenset
    minimum: float
    maximum: float
    capacity: float
    reach: float = 0.0

    def height(self, value):
        return type(value) in (float, int) and self.minimum <= value <= self.maximum


def capabilities(row, mode, site=None):
    validate_device(row, mode == 'loopback', site)
    require(site is None or site['mode'] == mode, '核准单的连接类型错误')
    # A field address can never opt into any loopback-only operation even if
    # this class is called from a test without going through the CLI parser.
    isolated = mode == 'loopback' and row['host'] == '127.0.0.1' and 20000 <= row['base'] <= 65438
    require(mode in ('loopback', 'field') and (mode == 'field' or isolated), '隔离车地址或端口无效')
    enabled = frozenset(row.get('features', FUNCTIONS)) if isolated or site is not None else frozenset()
    return Capabilities(
        enabled,
        frozenset(row.get('interfaces', ())),
        row.get('min_height', 0.085),
        row.get('max_height', 1.6),
        row.get('capacity_kg', 2000),
        row.get('reach_limit_m', 0.0),
    )
