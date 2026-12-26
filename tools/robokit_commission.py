"""Prepare local RoboKit deployment files offline. No network calls or control commands."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))

from field.robokit_alignment import overlay
from field.robokit_deployment import SCOPES, SURVEY, WORKSHOP, draft, validate_installation
from field.robokit_evidence import require
from field.robokit_site import configuration, read_config
from field.robokit_workshop import validate_workshop


def write(path, value):
    with path.open('x', encoding='utf8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write('\n')


def form(scope):
    # Blanks are deliberate. Every physical ID and measured value comes from the installer.
    vehicle = dict(id='', device='', model='', host='', version=2, base=19204, firmware='',
                   min_height=None, max_height=None, capacity_kg=None, interfaces=['diagnostics', 'sensors'],
                   features=sorted(SURVEY))
    request = dict(scope=scope, warehouse='', vehicles=[vehicle], write=False, allow_motion=False)
    if scope == 'workshop':
        vehicle.update(home='', features=sorted(WORKSHOP),
                       performance=dict.fromkeys(('empty_speed_mps', 'loaded_speed_mps',
                                                  'empty_soc_per_m', 'loaded_soc_per_m', 'handling_s')),
                       interfaces=['diagnostics', 'sensors', 'bin', 'resources', 'routes', 'io'])
        request.update(business_orders=False, auto_charge=False, idle_forecast=False,
                       energy_limits=dict.fromkeys(('work_reserve', 'charge_reserve', 'target')),
                       initial_stock={}, kinematics=dict.fromkeys((
                           'empty', 'loaded', 'reverse', 'dock', 'acceleration', 'braking',
                           'pivot', 'bend', 'radius', 'empty_soc_per_m', 'loaded_soc_per_m')))
    else:
        request.update(scan_preview=False)
    return request


def observation(request):
    """Produce a basic profile before firmware/feature sign-off. No command opt-in."""
    fields = ('id', 'device', 'host', 'model', 'version', 'base')
    rows = [{k: row[k] for k in fields} for row in request['vehicles']]
    return dict(mode='field', warehouse=request['warehouse'], vehicles=rows,
                write=False, allow_motion=False)


def reviewed_policy(routes, original, homes, stock, kinematics):
    """Bind measured edits without deriving area permissions from a user-uploaded SMAP."""
    policy = deepcopy(original)
    stations = policy['stations']
    pts = {p['instanceName']: p for p in routes['advancedPointList']}
    require(set(pts) == set(stations), '请保留原分色站名、角色和入口')
    require(all(stations.get(h, [None, None])[1] == 'home' for h in homes.values())
            and len(set(homes.values())) == len(homes), '每台车须有单独的已核准车位')
    # The trusted topology, lane widths, directions, roles and colour boundaries
    # are not copied back from the candidate. Different geometry is a new deployment.
    cells = {}
    for n, old in policy['cells'].items():
        cell = pts[n]['workcell']
        for key in ('kind', 'ingress', 'egress', 'recognition'):
            require(cell[key] == old[key], '禁止改变工位类型、取放入口或识别条件')
        cells[n] = {k: v for k, v in cell.items() if k != 'map_version'}
    policy.update(homes=homes, initial_stock=stock, kinematics=kinematics, cells=cells,
                  coordinates={n: [p['pos']['x'], p['pos']['y']] for n, p in pts.items()},
                  headings={n: [p['dir'], p['ignoreDir']] for n, p in pts.items()})
    validate_workshop(routes, policy)
    return policy


def prepare(request, route=None, zoning=None):
    spec = deepcopy(request)
    scope = spec.pop('scope')
    require(scope in SCOPES and set(request) == set(form(scope)), '请按安装表完整填写用车参数')
    spec['mode'] = 'field'
    require(all(r.get('host') and r.get('device') and r.get('firmware') for r in spec['vehicles']),
            '须填写实装地址、设备号和固件版本')
    if scope == 'workshop':
        require(route and zoning, '请提供配准后的车间图和独立分色清单')
        homes = {r['id']: r.pop('home') for r in spec['vehicles']}
        policy = reviewed_policy(route, zoning, homes, spec.pop('initial_stock'), spec.pop('kinematics'))
        spec.update(zoning=policy, yield_stations=[k for k, (_, r) in policy['stations'].items() if r == 'wait'],
                    holding_stations=[k for k, (_, r) in policy['stations'].items() if r == 'stop'])
        from field.robokit_deployment import SocLimits
        SocLimits.read(spec['energy_limits'])
        validate_installation(route, spec, 'field')
    else:
        require(not route and not zoning, '单车建图不载入分色车队路网')
    return spec, draft(spec, scope, [route] if route else [])


def check(config, record):
    site = configuration(config, record)
    print('本地文件核对通过', site['warehouse'], site.purpose, site.scope,
          len(site['vehicles']), '台', '核准图名', ', '.join(site.maps) or '无')
    print('本命令未建立连接。实际操作仍须核对车辆身份、控制权及当前状态。')
    return site


def revise(site, proposed):
    require(site.scope == 'workshop', '单车建图档案不能发布车间图')
    validate_installation(proposed, site, site.purpose)
    require(proposed['header']['mapName'] not in site.maps, '新版本须使用新图名')
    return draft(dict(site), site.scope, [*site.maps.values(), proposed])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    template = commands.add_parser('template', help='生成空白现场安装表')
    template.add_argument('scope', choices=SCOPES)
    template.add_argument('output', type=Path)
    read_only = commands.add_parser('observe', help='用地址和铭牌生成无写入权限的首次接入配置')
    read_only.add_argument('request', type=Path)
    read_only.add_argument('output', type=Path)
    align = commands.add_parser('align', help='按不共线同名点刚体配准二维扫描和分色路网')
    for key in ('scan', 'routes', 'anchors', 'output'):
        align.add_argument(key, type=Path)
    for key in ('name', 'version', 'reference'):
        align.add_argument('--' + key, required=True)
    build = commands.add_parser('prepare', help='生成配置和待核准文件')
    build.add_argument('request', type=Path)
    build.add_argument('directory', type=Path)
    build.add_argument('--map', type=Path)
    build.add_argument('--zoning', type=Path)
    for key in ('check', 'revise'):
        item = commands.add_parser(key, help='离线核对' if key == 'check' else '增补同一分色权限下的新地图版本')
        item.add_argument('configuration', type=Path)
        item.add_argument('acceptance', type=Path)
        if key == 'revise':
            item.add_argument('candidate', type=Path)
            item.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'template':
            write(args.output, form(args.scope))
        elif args.action == 'observe':
            from field.robokit_site import validate_config
            cfg = validate_config(observation(read_config(args.request)))
            write(args.output, cfg)
            print('只读清单已生成，未连接现场设备。')
        elif args.action == 'align':
            doc = overlay(read_config(args.scan), read_config(args.routes), read_config(args.anchors),
                          name=args.name, version=args.version, purpose='field', reference=args.reference)
            write(args.output, doc)
            print('已生成待核准底图', doc['header']['mapName'], '配准结果', doc['survey']['fit'])
        elif args.action == 'prepare':
            cfg, record = prepare(read_config(args.request), read_config(args.map) if args.map else None,
                                  read_config(args.zoning) if args.zoning else None)
            args.directory.mkdir(parents=True, exist_ok=False)
            write(args.directory/'config.json', cfg)
            write(args.directory/'acceptance.json', record)
            print('请逐项实测并填写核准记录。当前草稿不能启用现场控制。')
        else:
            site = check(args.configuration, args.acceptance)
            if args.action == 'revise':
                write(args.output, revise(site, read_config(args.candidate)))
                print('已另存新版核准草稿，原图和当前生效版本未改变')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
