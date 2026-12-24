"""Start the regular field server with isolated, independently listening loopback controllers."""
import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
from contextlib import closing
import sys
import threading
import time
from robokit_trial import ROOT, Trial, roster, layout
from robokit_database import snapshot
from robokit_cargo_trial import warehouse
from robokit_scenarios import Plan, commission

sys.path.insert(0, str(ROOT / 'console'))
from field.site_execution import lock_site_database

SCENARIOS = ('blank', 'plant', 'fleet', 'coil', 'pair')


def create(path, record):
    with path.open('x', encoding='utf8') as output:
        json.dump(record, output, ensure_ascii=False, indent=2)


def revision():
    """Record the local candidate without needing Git in a standalone installation."""
    def git(*args):
        return subprocess.check_output(['git','-c','core.quotepath=false',*args],cwd=ROOT,
            encoding='utf8',stderr=subprocess.DEVNULL,timeout=5).strip()
    try:
        return dict(head=git('rev-parse','HEAD'),branch=git('branch','--show-current'),
                    changes=git('status','--short','--untracked-files=all').splitlines())
    except (OSError,subprocess.SubprocessError,UnicodeError):
        return None


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def demo_map():
    # P/Q and X/D are independent accessible pallet positions. V3+V4 share a narrow aisle.
    site = warehouse()
    plan = Plan('workshop')
    plan.points = {p['instanceName']: p for p in site['advancedPointList']}
    plan.edges = site['advancedCurveList']
    for i, x in ((1, -28), (2, 28)):
        cp = plan.point(f'CP{i}', x, -9, 'ChargePoint')
        plan.link(f'B{i}', cp)
    for k, x, y in [
        ('A3', -15, 34),
        ('S', -5, 39),
        ('T', 5, 39),
        ('B3', 15, 34),
        ('A4', 15, 44),
        ('B4', -15, 44),
    ]:
        plan.point(k, x, y)
    plan.chain('A3', 'S', 'T', 'B3')
    plan.link('A4', 'T')
    plan.link('S', 'B4')
    for i, x, y in ((3, -23, 34), (4, 23, 44)):
        cp = plan.point(f'CP{i}', x, y, 'ChargePoint')
        plan.link(f'A{i}', cp)
    return plan.document()


def configuration(scenario, base, root=None):
    cfg = roster({'coil': 100, 'fleet': 4}.get(scenario, 2), base)
    if scenario in ('coil', 'pair'):
        cfg['append_routes'] = True
        for row in cfg['vehicles']:
            row['performance'] = dict(empty_speed_mps=1.8, loaded_speed_mps=1.5, handling_s=2.)
    if scenario == 'coil':
        policy = read(root / 'zoning.json')
        if policy.get('kinematics'):
            for row in cfg['vehicles']:
                row['performance'].update(loaded_soc_per_m=.0006,empty_soc_per_m=.0005)
        cfg.update(zoning=policy, warehouse='COIL', idle_forecast=True, business_orders=True,
                   yield_stations=[k for k, (_, r) in policy['stations'].items() if r == 'wait'],
                   holding_stations=[k for k, (_, r) in policy['stations'].items() if r == 'stop'])
    for v in cfg['vehicles']:
        v.update(interfaces=['bin', 'io', 'routes', 'diagnostics', 'alerts', 'debug_route', 'resources'])
    if scenario not in ('fleet', 'coil', 'pair'):
        cfg['reserve'] = [cfg['vehicles'].pop()]
        cfg['vehicles'][0]['reach_limit_m'] = 0.18
    cfg['auto_charge'] = True
    return cfg


def check_settings(s):
    if (
        not isinstance(s, dict)
        or set(s) - {'equipment', 'source', 'order_faults', 'pair_fault', 'pair_distance', 'corrections', 'disturb', 'soc', 'charging_strategy', 'charge_rate', 'navigation_error_mm', 'alignment_error_mm'} != {'version', 'scenario', 'base', 'http', 'speed', 'exercise_faults'}
        or ('equipment' in s and s['equipment'] not in ('goods', 'shelf'))
        or ('pair_distance' in s and (s['scenario']!='pair' or s['pair_distance'] not in (3.,6.6)))
        or ('order_faults' in s and (s['scenario'] != 'coil' or not isinstance(s['order_faults'], list)
                or any(k not in ('drop-order-write','drop-order-read') for k in s['order_faults'])))
        or ('pair_fault' in s and (s['scenario'] != 'pair' or s['pair_fault'] not in ('drop-append', 'fail-parent')))
        or any(k in s and (s['scenario'] not in ('pair','coil') or not isinstance(s[k],list)
                or any(not isinstance(x,str) or not x.startswith('V') or len(x)>40 or '=' not in x for x in s[k]))
               for k in ('disturb','soc','navigation_error_mm','alignment_error_mm'))
        or ('charging_strategy' in s and (s['scenario']!='coil' or s['charging_strategy'] not in ('fixed','adaptive')))
        or ('charge_rate' in s and (type(s['charge_rate']) not in (int,float) or not 0<s['charge_rate']<=1))
        or type(s['version']) is not int
        or s['version'] != 1
        or s['scenario'] not in SCENARIOS
        or type(s['base']) is not int
        or not 20000 <= s['base'] <= (55538 if s['scenario'] == 'coil' else 65138)
        or type(s['http']) is not int
        or not 1024 <= s['http'] < 20000
        or type(s['speed']) not in (int, float)
        or not 0.1 <= s['speed'] <= 15
        or type(s['exercise_faults']) is not bool
    ):
        raise ValueError('本地场景参数无效。仅可使用已定义的回环拓扑')
    for field in ('navigation_error_mm', 'alignment_error_mm'):
        if field in s:
            if s['scenario'] != 'coil' or s['speed'] > 1.8:
                raise ValueError('工位偏差需要车间标速控制器')
            from sim.robokit_alignment import deviations
            deviations(s[field])
    return s


def latest(path):
    sessions = sorted(d for d in path.glob('run-[0-9][0-9][0-9][0-9]') if d.is_dir())
    return sessions[-1] if sessions else None


def request_stop(path):
    check_settings(read(path / 'demo.json'))
    run = latest(path)
    if not run or not (run / 'ready.json').exists() or (run / 'stopped.json').exists():
        raise ValueError('当前目录没有已就绪的本地联验进程')
    # The launcher only observes its own fresh run folder. No PID from disk is signalled.
    (run / 'stop').touch(exist_ok=True)
    for _ in range(120):
        if (run / 'stopped.json').exists():
            print('已停止本次独立回环进程', run)
            return
        time.sleep(0.25)
    raise TimeoutError('未收到退出确认，请核实原进程和日志')


class Deployment(Trial):
    def __init__(self, root, settings, resume, *, manual_setup=False):
        self.scenario = settings['scenario']
        self.resume = resume
        old = latest(root)
        index = 1 + int(old.name[4:]) if old else 1
        if index > 9999:
            raise ValueError('本机试验目录已满')
        if resume and manual_setup:
            raise ValueError('重新接续时不能改变原部署')
        self.prepared = self.scenario != 'blank' and not manual_setup
        self.manual_setup = manual_setup
        self.root = root
        self.settings = settings
        self.initial_count = {'coil': 100, 'fleet': 4, 'pair': 2}.get(self.scenario, 1)
        self.expected_online = self.initial_count
        cfg = configuration(self.scenario, settings['base'], root)
        if settings.get('charging_strategy'):
            cfg['charging_strategy']=settings['charging_strategy']
        if settings.get('equipment'):
            for row in cfg['vehicles'] + cfg.get('reserve', []):
                row.update(equipment_feedback=True, shape_target=settings['equipment'])
                row['interfaces'] += [
                    'recognition', 'signals', 'shelf', 'trace', 'draft_shape', 'draft_recognition',
                    'draft_tag',
                ]
        if resume:
            with closing(sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)) as conn:
                state = json.loads(conn.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
            if state.get('rk_profile') != [cfg['warehouse'], cfg['vehicles']]:
                raise ValueError('启动记录与原库设备档案不符')
            self.expected_online = sum(bool(v['connected']) for v in state['rk_roster'].values())
        super().__init__(
            root / f'run-{index:04d}',
            max(self.initial_count, 2),
            settings['base'],
            settings['http'],
            settings['exercise_faults'] and not resume,
            settings['speed'],
        )
        self.charge_rate=settings.get('charge_rate',self.charge_rate)
        self.db = root / 'runtime.db'
        self.config.write_text(json.dumps(cfg, indent=2), encoding='utf8')
        if self.scenario == 'coil':
            self.motion_audit = True
            self.controller_groups = [
                (i, n, ['--zone', z, '--reply-log', self.folder / f'replies-{i}.jsonl',
                        '--business-log', self.folder / f'business-{i}.jsonl'])
                for i, n, z in [(0, 40, 'B'), (40, 30, 'Y'), (70, 30, 'G')]
            ]
            if settings['speed'] <= 1.8:
                self.controller_args += ['--kinematic']
                for key in ('navigation_error_mm', 'alignment_error_mm'):
                    for value in settings.get(key, []):
                        self.controller_args += ['--' + key.replace('_', '-'), value]
        else:
            self.with_witness()
            self.controller_args += ['--reply-log', self.folder / 'replies-0.jsonl']
        if not resume:
            for option,value in [('--disturb','disturb'),('--initial-soc','soc')]:
                for entry in settings.get(value, []):
                    if entry.split('=',1)[0] not in {r['id'] for r in cfg['vehicles']}:
                        raise ValueError('未登记的模拟设备')
                    self.controller_args += [option,entry]
        if not resume:
            for fault in settings.get('order_faults', []):
                self.controller_args += ['--fault', fault]
        if settings.get('pair_fault') and not resume:
            self.controller_args += ['--fault', settings['pair_fault']]
        if cfg.get('append_routes'):
            self.controller_args += ['--append-routes']
        self.controller_args += ['--state-dir', root / 'appliances']
        if settings.get('equipment'):
            self.controller_args += ['--equipment-observer', '--draft', settings['equipment']]
        if self.scenario in ('fleet', 'coil', 'pair'):
            self.controller_args += ['--inventory', root / 'inventory.json']
            if settings['exercise_faults'] and not resume and self.scenario == 'fleet':
                self.controller_args += ['--disturb', 'V3=empty-lock']
        else:
            self.controller_args += ['--reach-limit', 0.18]

    def deployment_ready(self, status):
        return bool(status.get('ready') and status.get('online') == self.expected_online)

    def spawn(self, *args):
        return super().spawn(*args, '--exit-on-stdin-close')

    def start(self, *, reacquire=False):
        state = self.state()
        if state.get('profile') != 'rk' or not state.get('simulated') or not state.get('writable'):
            raise RuntimeError('只可用于本机回环控制器')
        if reacquire:
            if not self.resume or self.scenario not in ('coil','pair'):
                raise ValueError('仅允许对原车间或双车隔离实例重新申请控制权')
            create(self.folder/'before-reacquire.json',state)
            for key,vehicle in state['vehicles'].items():
                if vehicle.get('online') and not vehicle.get('owned'):
                    self.command('acquire',key)
            from robokit_trial import wait

            wait(lambda: all(not v['online'] or v['owned'] for v in self.state()['vehicles'].values()))
            create(self.folder/'reacquired.json',self.state())
        if self.manual_setup:
            create(self.folder / 'empty.json', state)
        if self.prepared and not self.resume:
            # Preparation follows the regular APIs and obtains the controller map and localization receipts.
            count = self.n
            try:
                self.n = self.initial_count
                commission(self, read(self.root / 'demo.smap'))
            finally:
                self.n = count
        info = dict(
            source=revision(),
            pid=os.getpid(),
            server=self.child.pid,
            controllers=[p.pid for p in self.peers],
            port=self.http,
            scenario=self.scenario,
            resumed=self.resume,
            manual_setup=self.manual_setup,
            stamp_ns=time.time_ns(),
        )
        create(self.folder / 'ready.json', info)
        print(f'CAS 已就绪    {self.url}/vehicles')
        print('运行目录', self.folder)
        print('数据库', self.db)
        print(
            '本机隔离场景',
            self.scenario,
            '已按原库逐车核权，暂停单仍须核实后继续' if reacquire else '已保留原库，须重新核实控制权' if self.resume else '已完成载图和定位' if self.prepared else '从申请控制权和扫描新地图开始',
        )
        print('仅操作独立回环控制器。结束时按 Ctrl+C，或在原目录执行 --stop。', flush=True)

    def __exit__(self, *args):
        for child in reversed(self.children):
            if child.stdin:
                child.stdin.close()
            if child.poll() is None:
                try:
                    child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    print('退出超时，结束本次试验子进程', child.pid, file=sys.stderr)
        super().__exit__(*args)


def run(root, settings, resume, *, manual_setup=False, reacquire=False):
    check_settings(settings)
    if not resume:
        root.mkdir(parents=True, exist_ok=False)
    # Lock before creating a session or letting a second fixture restore over active state files.
    with lock_site_database(root / 'demo'):
        serve(root, settings, resume, manual_setup=manual_setup, reacquire=reacquire)


def serve(root, settings, resume, *, manual_setup=False, reacquire=False):
    if resume:
        if not (root / 'runtime.db').is_file():
            raise ValueError('原库缺失，拒绝使用空库接管旧任务')
        if snapshot(root / 'runtime.db')['profile'] != 'loopback':
            raise ValueError('只可重开本机隔离运行库')
        for n in range(1, {'fleet': 5, 'coil': 101}.get(settings['scenario'], 3)):
            if not (root / 'appliances' / f'V{n}.json').is_file():
                raise ValueError('缺少虚拟车原状态，禁止与原库混用')
    else:
        create(root / 'demo.json', settings)
        if settings['scenario'] == 'fleet':
            create(root / 'demo.smap', demo_map())
            create(root / 'inventory.json', {'P': 1001, 'Q': 1002})
        elif settings['scenario'] == 'coil':
            from robokit_coil import Workshop, SOURCE
            shop = Workshop(settings.get('source', SOURCE), read(Path(settings['corrections']))
                            if settings.get('corrections') else None)
            create(root / 'demo.smap', shop.document())
            create(root / 'inventory.json', shop.inventory)
            create(root / 'zoning.json', shop.policy())
            create(root / 'topology.json', shop.audit())
            shop.references(root)
        elif settings['scenario'] == 'pair':
            from robokit_coil import pair_map
            create(root / 'demo.smap', pair_map(settings.get('pair_distance')))
            create(root / 'inventory.json', {'P': 1001, 'C': 1002})
        elif settings['scenario'] == 'plant':
            create(root / 'demo.smap', layout(1))
    done = threading.Event()

    def end(*_):
        done.set()

    signal.signal(signal.SIGINT, end)
    signal.signal(signal.SIGTERM, end)
    demo = Deployment(root, settings, resume, manual_setup=manual_setup)
    try:
        with demo:
            demo.start(reacquire=reacquire)
            while not done.wait(0.25) and not (demo.folder / 'stop').exists():
                if any(p.poll() is not None for p in demo.children):
                    raise RuntimeError('子进程提前退出，见本次 process.log')
            try:
                create(demo.folder / 'end-state.json', demo.state())
            except (OSError, ValueError) as exc:
                print('退出前状态未读到，保留日志和数据库', str(exc), file=sys.stderr)
    finally:
        create(
            demo.folder / 'stopped.json',
            dict(stamp_ns=time.time_ns(), exit_codes=[p.poll() for p in demo.children]),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--resume', action='store_true', help='沿用本次运行库及虚拟控制器状态，重新核实控制权')
    mode.add_argument('--stop', action='store_true', help='仅通知此目录的本机联验进程退出')
    mode.add_argument('--manual-setup', action='store_true', help='首次启动不自动取权、建图、下图或定位')
    parser.add_argument('--charging-strategy',choices=('fixed','adaptive'),help='仅供同图固定最近桩与动态选桩对照')
    parser.add_argument('--charge-rate',type=float,help='每秒模拟电量增量，0 到 1 之间')
    parser.add_argument('--disturb',action='append',help='首次启动注入单次仿真扰动，例如 V10=empty-failure')
    parser.add_argument('--navigation-error-mm',action='append',help='车间标速工位纵向到位偏差，例如 V1=24（毫米）')
    parser.add_argument('--alignment-error-mm',action='append',help='车间标速托盘微调后纵向残差，例如 V1=-4（毫米）')
    parser.add_argument('--soc',action='append',help='隔离控制器初始电量，例如 V41=0.19')
    parser.add_argument('--reacquire',action='store_true',help='配合 --resume，原回环百车或两车重启后逐一申请控制权')
    parser.add_argument('--scenario', choices=SCENARIOS)
    parser.add_argument('--source', type=Path, help='首次建立车间图时使用本地 CAD 提取文件')
    parser.add_argument('--corrections', type=Path, help='工作站编号到入口距离（米）的 JSON 校正表')
    parser.add_argument('--pair-distance',type=float,choices=[3.0,6.6],help='双车比较，距接续点米数，另一台始终距 36 m')
    parser.add_argument('--order-fault', action='append', choices=('drop-order-write', 'drop-order-read'),
                        help='仅车间回环，每辆车首次受理后丢一次写应答或持久化回证')
    parser.add_argument('--pair-fault', choices=('drop-append','fail-parent'))
    parser.add_argument('--equipment', choices=('shelf', 'goods'), help='启用本机独立设备回读并限定 4356 清除对象')
    parser.add_argument('--base', type=int)
    parser.add_argument('--http', type=int)
    parser.add_argument('--speed', type=float)
    parser.add_argument('--exercise-faults', action='store_true', help='首次启动时每车丢一次 3066 应答，fleet 另含 V3 途中失权')
    args = parser.parse_args()
    root = args.directory.resolve()
    if args.reacquire and not args.resume:
        parser.error('--reacquire 仅与 --resume 同时使用')
    if args.resume or args.stop:
        if (
            any(v is not None for v in (args.http, args.scenario, args.base, args.speed, args.equipment, args.source, args.order_fault, args.pair_fault, args.pair_distance,args.corrections, args.disturb, args.soc, args.charging_strategy, args.charge_rate, args.navigation_error_mm, args.alignment_error_mm))
            or args.exercise_faults
        ):
            parser.error('重启和停止只接受原目录')
        if args.stop:
            request_stop(root)
            return
        settings = read(root / 'demo.json')
    else:
        settings = dict(
            version=1,
            scenario=args.scenario or 'blank',
            exercise_faults=args.exercise_faults,
            base=args.base if args.base is not None else 24004,
            http=args.http if args.http is not None else 18461,
            speed=args.speed if args.speed is not None else (1.8 if args.scenario in ('coil', 'pair') else 1.5),
        )
        if args.order_fault:
            settings['order_faults'] = args.order_fault
        if args.charging_strategy:
            settings['charging_strategy']=args.charging_strategy
        if args.charge_rate is not None:
            settings['charge_rate']=args.charge_rate
        if args.disturb:
            settings['disturb']=args.disturb
        if args.soc:
            settings['soc']=args.soc
        for key in ('navigation_error_mm', 'alignment_error_mm'):
            if getattr(args, key):
                settings[key] = getattr(args, key)
        if args.corrections:
            if args.scenario != 'coil':
                parser.error('仅车间场景可校正转向点')
            settings['corrections'] = str(args.corrections.resolve())
        if args.pair_distance is not None:
            settings['pair_distance']=args.pair_distance
        if args.pair_fault:
            settings['pair_fault'] = args.pair_fault
        if args.source:
            if args.scenario != 'coil':
                parser.error('仅车间场景使用 --source')
            settings['source'] = str(args.source.resolve())
        if args.equipment:
            settings['equipment'] = args.equipment
    run(root, settings, args.resume, manual_setup=args.manual_setup, reacquire=args.reacquire)


if __name__ == '__main__':
    main()
