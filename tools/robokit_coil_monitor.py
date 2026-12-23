"""Collect host, server and controller usage plus online and per-colour work windows on one machine."""
import argparse
import json
import os
import platform
from pathlib import Path
import sqlite3
import time
from urllib.request import ProxyHandler, build_opener

import psutil
from robokit_local import latest, read, check_settings
from robokit_coil_audit import stats


def usage(p, cores):
    with p.oneshot():
        return dict(
            cpu=round(p.cpu_percent(None) / cores, 4),
            rss=p.memory_info().rss,
            threads=p.num_threads(),
            handles=p.num_handles() if os.name == 'nt' else p.num_fds(),
        )


def monitor(root, interval, seconds, name):
    root = root.resolve()
    settings = check_settings(read(root / 'demo.json'))
    run = latest(root)
    ready = read(run / 'ready.json')
    if (run / 'stopped.json').exists() or ready['port'] != settings['http']:
        raise ValueError('当前运行目录未就绪')
    folder = run / name
    folder.mkdir(exist_ok=False)
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{ready['port']}/api/"

    def fetch(resource):
        with opener.open(url + resource, timeout=6) as reply:
            return json.load(reply)

    assert fetch('health')['pid'] == ready['server'] and fetch('field/state')['simulated']
    cores = psutil.cpu_count()
    vmem = psutil.virtual_memory()
    procs = [psutil.Process(n) for n in [ready['server']] + ready['controllers']]
    info = dict(
        system=platform.platform(),
        processor=platform.processor(),
        cores=cores,
        ram=vmem.total,
        python=platform.python_version(),
        start_ns=time.time_ns(),
        interval=interval,
        requested_s=seconds,
        ready=ready,
        settings=settings,
    )
    (folder / 'environment.json').write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding='utf8')
    psutil.cpu_percent()
    for p in procs:
        usage(p, cores)
    db = sqlite3.connect((root / 'runtime.db').as_uri() + '?mode=ro', uri=True)
    policy = read(root / 'zoning.json') if (root / 'zoning.json').exists() else None
    groups = {v: policy['stations'][k][0] for v, k in policy['homes'].items()} if policy else {}

    def kib(path):
        return path.stat().st_size // 1024 if path.exists() else 0

    samples = []
    begin = time.perf_counter()
    misses = 0
    network = {}
    with (folder / 'host.jsonl').open('x', encoding='utf8') as f:
        idx = 0
        while not (run / 'stop').exists() and not (run / 'stopped.json').exists():
            idx += 1
            if seconds and idx * interval > seconds:
                break
            delay = begin + idx * interval - time.perf_counter()
            if delay < 0:
                misses += 1
            else:
                time.sleep(delay)
            if (run / 'stop').exists() or (run / 'stopped.json').exists():
                break
            stamp = time.perf_counter_ns()
            try:
                host = psutil.cpu_percent(None)
                mem = psutil.virtual_memory()
                workload = [usage(p, cores) for p in procs]
                h = fetch('health')
                if ready['server'] != h['pid']:
                    raise ValueError('服务实例已变化')
                active = {
                    v: state
                    for v, state in db.execute(
                        "select json_extract(body,'$.vehicle'),state from rk_jobs where state not in ('succeeded','cancelled','rejected','failed')"
                    )
                }
                count, pending, finished = db.execute(
                    "select count(*),sum(state='queued'),sum(state='succeeded') from rk_jobs"
                ).fetchone()
                if idx % 10 == 1:
                    try:
                        conns = (
                            procs[0].net_connections('tcp')
                            if hasattr(procs[0], 'net_connections')
                            else procs[0].connections(kind='tcp')
                        )
                        network = dict(
                            sample=idx,
                            established=sum(c.status == 'ESTABLISHED' for c in conns),
                            tcp=len(conns),
                        )
                    except (psutil.Error, OSError):
                        network = dict(sample=idx, established=None)
                net = psutil.net_io_counters()
                record = dict(
                    sample=idx,
                    ns=stamp,
                    wall_ns=time.time_ns(),
                    host_cpu=host,
                    ram=mem.percent,
                    available=mem.available,
                    server=workload[0],
                    controllers=workload[1:],
                    online=h['online'],
                    total=h['total'],
                    health_error=h.get('error'),
                    db_kib=sum(kib(p) for p in root.glob('runtime.db*')),
                    logs_kib=sum(kib(p) for p in run.glob('*.jsonl')) + kib(run / 'process.log'),
                    executing={
                        z: sum(groups.get(n) == z and state == 'executing' for n, state in active.items())
                        for z in ('B', 'Y', 'G')
                    },
                    db_jobs=count,
                    queued=pending or 0,
                    succeeded=finished or 0,
                    connections=network,
                    rx_bytes=net.bytes_recv,
                    tx_bytes=net.bytes_sent,
                    read_ms=round((time.perf_counter_ns() - stamp) / 1e6, 3),
                )
                samples.append(record)
                print(json.dumps(record, separators=(',', ':')), file=f, flush=True)
            except (OSError, psutil.Error, ValueError, sqlite3.Error) as exc:
                misses += 1
                print(json.dumps(dict(sample=idx, ns=stamp, collection_error=str(exc))), file=f, flush=True)
                if not procs[0].is_running():
                    break
    db.close()
    result = summarize(samples, info, misses)
    (folder / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps(result, ensure_ascii=False))


def summarize(samples, info, misses=0):
    t = [x for x in samples if x['online'] == x['total'] == 100]
    return dict(
        samples=len(samples),
        whole_cpu=stats(x['host_cpu'] for x in samples),
        whole_ram=stats(x['ram'] for x in samples),
        observed_s=round((samples[-1]['ns'] - samples[0]['ns']) / 1e9, 4) if samples else 0.0,
        max_gap_s=max(
            (round((b['ns'] - a['ns']) / 1e9, 4) for a, b in zip(samples, samples[1:])), default=None
        ),
        incomplete=[
            dict(ns=x['ns'], online=x['online'], total=x['total'], error=x['health_error'])
            for x in samples
            if not x['online'] == x['total'] == 100
        ],
        queue_peak=max((x['queued'] for x in samples), default=None),
        peak_service={k: max((x['executing'][k] for x in samples), default=0) for k in ('B', 'Y', 'G')},
        first_ns=samples[0]['ns'] if samples else None,
        last_ns=samples[-1]['ns'] if samples else None,
        late_or_missing=misses,
        full=len(t),
        all_work=sum(min(x['executing'].values()) > 0 for x in t),
        duration_s=round((time.time_ns() - info['start_ns']) / 1e9, 2),
        count_errors=sum(bool(x['health_error']) for x in samples),
        cpu=stats(x['host_cpu'] for x in t),
        ram=stats(x['ram'] for x in t),
        server_cpu=stats(x['server']['cpu'] for x in t),
        server_rss_MiB=stats(round(x['server']['rss'] / 2**20, 2) for x in t),
        controllers_cpu=stats(sum(c['cpu'] for c in x['controllers']) for x in t),
        controllers_rss_MiB=stats(round(sum(c['rss'] for c in x['controllers']) / 2**20, 2) for x in t),
        threads=stats(x['server']['threads'] for x in t),
        established=stats(x['connections']['established'] for x in t),
        db_kib=stats(x['db_kib'] for x in t),
        logs_kib=stats(x['logs_kib'] for x in t),
    )


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('directory', type=Path)
    p.add_argument('--interval', type=float, default=2.0)
    p.add_argument('--seconds', type=float, default=0.0)
    p.add_argument('--name', default='measure')
    args = p.parse_args()
    if not 0.4 <= args.interval <= 30 or not 0 <= args.seconds <= 86400:
        p.error('采样间隔 0.4–30 秒，时长不超过一天，0 表示直到停止')
    monitor(args.directory, args.interval, args.seconds, args.name)
