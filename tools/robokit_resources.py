"""Sidecar sampler for the PID of our own Linux loopback workload, including its child processes."""
import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import sys
import time


def process(pid):
    base = Path('/proc') / str(pid)
    fields = (base / 'stat').read_text().split(') ', 1)[1].split()
    role = 'client'
    # Read only our own workload, and store neither paths nor process arguments.
    args = (base / 'cmdline').read_bytes().split(b'\0')
    if any(a.endswith(b'console/app.py') for a in args):
        role = 'server'
    if any(a.endswith(b'robokit_controller.py') for a in args):
        role = 'controllers'
    if fields[0] == 'Z':
        raise ProcessLookupError()
    io = {k: int(v) for k, v in (line.split(':') for line in (base / 'io').read_text().splitlines())}
    return role, dict(
        pid=pid,
        cpu_s=(int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK'),
        rss_bytes=int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
        threads=int(fields[17]),
        fd=len(list((base / 'fd').iterdir())),
        written_bytes=io.get('write_bytes', 0),
    )


def sample(root, folder):
    start = time.monotonic_ns()
    proc = Path('/proc')
    cpu = list(map(int, (proc / 'stat').read_text().splitlines()[0].split()[1:9]))
    mem = {
        k: int(v.strip().split()[0]) * 1024
        for k, v in (line.split(':') for line in (proc / 'meminfo').read_text().splitlines())
    }
    nic = next(line for line in (proc / 'net/dev').read_text().splitlines() if line.strip().startswith('lo:'))
    link = list(map(int, nic.split(':')[1].split()))
    children = (proc / str(root) / 'task' / str(root) / 'children').read_text().split()
    groups = defaultdict(Counter)
    pids = defaultdict(list)
    for pid in [root, *map(int, children)]:
        try:
            role, stats = process(pid)
            pids[role].append(stats.pop('pid'))
            groups[role].update(stats)
        except (FileNotFoundError, ProcessLookupError):
            if pid == root:
                raise
    files = {p.name: p.stat().st_size for p in folder.glob('runtime.db*') if p.is_file()}
    return dict(
        ns=start,
        taken_ns=time.monotonic_ns() - start,
        pids=pids,
        usage=groups,
        db=files,
        cores=os.cpu_count(),
        mem_total=mem['MemTotal'],
        mem_available=mem['MemAvailable'],
        cpu_ticks=sum(cpu),
        cpu_idle=cpu[3] + cpu[4],
        loopback_rx=link[0],
        loopback_tx=link[8],
        packets_tx=link[9],
        drops_tx=link[11],
        errors_tx=link[10],
        at_ns=time.time_ns(),
    )


def observe(pid, folder, output, period):
    record = (Path('/proc') / str(pid) / 'cmdline').read_bytes().split(b'\0')
    if not any(
        a.endswith((b'robokit_trial.py', b'robokit_endurance.py', b'robokit_load.py', b'robokit_shift.py'))
        for a in record
    ):
        raise RuntimeError('expected an isolated RoboKit workload driver')
    identity = (Path('/proc') / str(pid) / 'stat').read_text().split(') ', 1)[1].split()[19]
    with output.open('x', encoding='utf8') as stream:
        while True:
            try:
                if (Path('/proc') / str(pid) / 'stat').read_text().split(') ', 1)[1].split()[19] != identity:
                    break
                print(json.dumps(sample(pid, folder), separators=(',', ':')), file=stream, flush=True)
            except (FileNotFoundError, ProcessLookupError):
                break
            time.sleep(period)


def dist(values):
    if not values:
        return dict(n=0)
    v = sorted(values)
    return dict(
        n=len(v),
        mean=sum(v) / len(v),
        minimum=v[0],
        maximum=v[-1],
        **{f'p{p}': v[(p * len(v) - 1) // 100] for p in (50, 95, 99)},
    )


def review(log):
    rows = list(map(json.loads, log.read_text(encoding='utf8').splitlines()))
    groups = Counter(
        str(tuple(sorted((key, len(group)) for key, group in row['pids'].items()))) for row in rows
    )
    active = [row for row in rows if row['pids'].get('server') and row['pids'].get('controllers')]
    if len(active) < 2:
        raise ValueError('at least two complete samples required')
    values = defaultdict(list)
    begin = active[0]['ns']
    for a, b in zip(active, active[1:]):
        dt = (b['ns'] - a['ns']) / 1e9
        values['interval_s'].append(dt)
        total = b['cpu_ticks'] - a['cpu_ticks']
        if total > 0:
            values['host_cpu_pct'].append(100 * (1 - (b['cpu_idle'] - a['cpu_idle']) / total))
        values['host_mem_pct'].append(100 * (1 - b['mem_available'] / b['mem_total']))
        values['loopback_tx_Mbit_s'].append((b['loopback_tx'] - a['loopback_tx']) * 8e-6 / dt)
        values['db_bytes'].append(sum(b['db'].values()))
        for key in ('server', 'controllers', 'client'):
            left, right = a['usage'].get(key), b['usage'].get(key)
            if not left or not right or a['pids'].get(key) != b['pids'].get(key):
                continue
            values[key + '_cpu_pct'].append((right['cpu_s'] - left['cpu_s']) * 100 / (dt * b['cores']))
            values[key + '_mem_pct'].append(right['rss_bytes'] * 100 / b['mem_total'])
            for n in ('rss_bytes', 'threads', 'fd'):
                values[key + '_' + n].append(right[n])
    return dict(
        samples=len(rows),
        complete=len(active),
        measured_s=(active[-1]['ns'] - begin) / 1e9,
        cores=active[0]['cores'],
        mem_total=active[0]['mem_total'],
        groups=groups,
        drops_tx=active[-1]['drops_tx'] - active[0]['drops_tx'],
        errors_tx=active[-1]['errors_tx'] - active[0]['errors_tx'],
        statistics={k: dist(v) for k, v in values.items()},
        trend=[
            dict(elapsed_s=(row['ns'] - begin) / 1e9, usage=row['usage'], db_bytes=sum(row['db'].values()))
            for row in (active[0], active[len(active) // 2], active[-1])
        ],
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', type=Path)
    parser.add_argument('--pid', type=int)
    parser.add_argument('--folder', type=Path)
    parser.add_argument('--period', type=float, default=2.0)
    args = parser.parse_args()
    if args.pid:
        if not args.folder or not sys.platform.startswith('linux') or not 0.1 <= args.period <= 60:
            parser.error('observation requires a Linux driver PID, its folder and a 0.1–60 s period')
        observe(args.pid, args.folder, args.log, args.period)
    else:
        print(json.dumps(review(args.log), indent=2))
