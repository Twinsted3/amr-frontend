"""Sidecar sampler for the PID of our own Linux loopback workload, including its child processes."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time


def _stat(base):
    # The command name inside parentheses can itself contain a closing parenthesis.
    return (base / 'stat').read_text().rsplit(') ', 1)[1].split()


@contextmanager
def _proc_access(base, started=None):
    """A process can lose access to io and fd before its stat record disappears."""
    try:
        yield
    except PermissionError as denied:
        # Only retry the identity check. A live process with restricted access must
        # still fail the measurement. Never turn an unreadable counter into zero.
        for attempt in range(4):
            if attempt:
                time.sleep(0.005)
            try:
                current = _stat(base)
            except (FileNotFoundError, ProcessLookupError):
                raise ProcessLookupError(base.name) from denied
            if current[0] in ('Z', 'X', 'x') or (started is not None and current[19] != started):
                raise ProcessLookupError(base.name) from denied
        raise


def process(pid):
    base = Path('/proc') / str(pid)
    fields = _stat(base)
    if fields[0] in ('Z', 'X', 'x'):
        raise ProcessLookupError(pid)
    role = 'client'
    # Read only our own workload, and store neither paths nor process arguments.
    with _proc_access(base, fields[19]):
        args = (base / 'cmdline').read_bytes().split(b'\0')
        if any(a.endswith(b'console/app.py') for a in args):
            role = 'server'
        if any(a.endswith(b'robokit_controller.py') for a in args):
            role = 'controllers'
        io = {k: int(v) for k, v in (line.split(':') for line in (base / 'io').read_text().splitlines())}
        fd_count = len(list((base / 'fd').iterdir()))
    return role, dict(
        pid=pid,
        cpu_s=(int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK'),
        rss_bytes=int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
        threads=int(fields[17]),
        fd=fd_count,
        written_bytes=io.get('write_bytes', 0),
    )


def connection_counts(groups, proc=Path('/proc')):
    """Count only IPv4 loopback sockets held by these processes. Never store the socket table."""
    owners = {}
    result = {role: dict(established=0, listening=0, other=0) for role in groups}
    for role, ids in groups.items():
        for pid in ids:
            base = proc / str(pid)
            sockets = []
            try:
                with _proc_access(base):
                    for fd in (base / 'fd').iterdir():
                        try:
                            link = os.readlink(fd)
                        except FileNotFoundError:
                            continue
                        if link.startswith('socket:['):
                            sockets.append(link[8:-1])
            except (FileNotFoundError, ProcessLookupError):
                continue
            owners.update(dict.fromkeys(sockets, role))
    with (proc / 'net/tcp').open(encoding='ascii') as table:
        for line in table:
            data = line.split()
            if len(data) < 10 or not data[1].startswith('0100007F:') or data[9] not in owners:
                continue
            result[owners[data[9]]][{'01': 'established', '0A': 'listening'}.get(data[3], 'other')] += 1
    return result


def sample(root, folder, *, connections=False):
    start = time.monotonic_ns()
    proc = Path('/proc')
    cpu = list(map(int, (proc / 'stat').read_text().splitlines()[0].split()[1:9]))
    mem = {
        k: int(v.strip().split()[0]) * 1024
        for k, v in (line.split(':') for line in (proc / 'meminfo').read_text().splitlines())
    }
    nic = next(line for line in (proc / 'net/dev').read_text().splitlines() if line.strip().startswith('lo:'))
    link = list(map(int, nic.split(':')[1].split()))
    base = proc / str(root)
    with _proc_access(base):
        children = (base / 'task' / str(root) / 'children').read_text().split()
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
    files = {}
    for path in folder.glob('runtime.db*'):
        try:
            if path.is_file():
                files[path.name] = path.stat().st_size
        except FileNotFoundError:
            # SQLite can remove WAL and shared-memory files between directory reads.
            if path.name not in ('runtime.db-wal', 'runtime.db-shm', 'runtime.db-journal'):
                raise
    sockets = connection_counts(pids) if connections else None
    wall = time.time_ns()
    end = time.monotonic_ns()
    return dict(
        ns=start,
        taken_ns=end - start,
        loopback_sockets=sockets,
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
        at_ns=wall,
    )


def observe(pid, folder, output, period):
    base = Path('/proc') / str(pid)
    identity = _stat(base)[19]

    def running():
        try:
            fields = _stat(base)
        except (FileNotFoundError, ProcessLookupError):
            return False
        return fields[19] == identity and fields[0] not in ('Z', 'X', 'x')

    record = (base / 'cmdline').read_bytes().split(b'\0')
    if not any(
        a.endswith((b'robokit_trial.py', b'robokit_endurance.py', b'robokit_load.py', b'robokit_shift.py'))
        for a in record
    ):
        raise RuntimeError('expected an isolated RoboKit workload driver')
    with output.open('x', encoding='utf8') as stream:
        next_sockets = 0
        while running():
            now = time.monotonic()
            connections = now >= next_sockets
            try:
                row = sample(pid, folder, connections=connections)
            except (FileNotFoundError, ProcessLookupError):
                if running():
                    raise
                break
            if not running():
                break
            print(json.dumps(row, separators=(',', ':')), file=stream, flush=True)
            if connections:
                next_sockets = now + 10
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


def clock_report(rows, folder=None):
    # The wall reading is taken at the end of sampling. Subtract the sampling
    # duration so that a single expensive /proc walk is not a clock adjustment.
    steps = []
    for a, b in zip(rows, rows[1:]):
        delta = (b['at_ns'] - a['at_ns']) - ((b['ns'] + b['taken_ns']) - (a['ns'] + a['taken_ns']))
        if abs(delta) >= 100_000_000:
            steps.append(
                dict(
                    begin_ns=a['ns'] + a['taken_ns'],
                    end_ns=b['ns'] + b['taken_ns'],
                    begin_utc=datetime.fromtimestamp(a['at_ns'] / 1e9, timezone.utc).isoformat(
                        timespec='milliseconds'
                    ),
                    end_utc=datetime.fromtimestamp(b['at_ns'] / 1e9, timezone.utc).isoformat(
                        timespec='milliseconds'
                    ),
                    wall_minus_monotonic_ms=round(delta / 1e6, 3),
                )
            )
    summary = dict(
        threshold_ms=100,
        steps=steps,
        backward=sum(s['wall_minus_monotonic_ms'] < 0 for s in steps),
        forward=sum(s['wall_minus_monotonic_ms'] > 0 for s in steps),
    )
    if folder is not None:
        # Group wall-clock labels only. A wall reading can recur during a rollback.
        # Do not infer a negative duration or a causal relationship from these labels.
        url = (folder / 'runtime.db').resolve().as_uri() + '?mode=ro'
        db = sqlite3.connect(url, uri=True)
        try:
            summary['unknown'] = dict(
                db.execute("SELECT detail,count(*) FROM rk_events WHERE event='unknown' GROUP BY detail")
            )
            summary['out_of_order_by_utc_second'] = [
                dict(second=t, records=n, vehicles=v)
                for t, n, v in db.execute(
                    "SELECT substr(at,1,19),count(*),count(distinct vehicle) FROM rk_events "
                    "WHERE event='unknown' AND detail='车辆推送乱序或重复' GROUP BY 1 ORDER BY 1"
                )
            ]
        finally:
            db.close()
    return summary


def review(log, folder=None):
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
        if dt <= 0:
            raise ValueError('non-monotonic sample times')
        values['interval_s'].append(dt)
        values['collection_ms'].append(b['taken_ns'] / 1e6)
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
            for state, value in (b.get('loopback_sockets') or {}).get(key, {}).items():
                values[key + '_tcp_' + state].append(value)
    return dict(
        samples=len(rows),
        complete=len(active),
        measured_s=(active[-1]['ns'] - begin) / 1e9,
        cores=active[0]['cores'],
        mem_total=active[0]['mem_total'],
        groups=groups,
        drops_tx=active[-1]['drops_tx'] - active[0]['drops_tx'],
        errors_tx=active[-1]['errors_tx'] - active[0]['errors_tx'],
        clocks=clock_report(active, folder),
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
        print(json.dumps(review(args.log, args.folder), indent=2, ensure_ascii=False))
