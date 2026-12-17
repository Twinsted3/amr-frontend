"""Time-bounded loopback workload. Keep admission open for real elapsed time, then drain."""
import argparse
from collections import Counter
import json
import time
from robokit_trial import Trial, process_sample, roster, holding_stations
from robokit_trial_audit import audit


def read_state(t):
    """Pause admissions on a transport error. Retry only the read, on the original server."""
    try:
        return t.state()
    except OSError as exc:
        record = dict(error=repr(exc), failed_ns=time.perf_counter_ns(), pid=t.child.pid)
        try:
            if t.child.poll() is not None:
                raise
            time.sleep(0.25)
            health = t.api('health')
            if health.get('pid') != t.child.pid or not health.get('ready') or t.child.poll() is not None:
                raise RuntimeError('original server could not be confirmed') from exc
            state = t.state()
            record['restored_ns'] = time.perf_counter_ns()
            return state
        finally:
            with (t.folder / 'read_errors.jsonl').open('a', encoding='utf8') as log:
                print(json.dumps(record), file=log)


def run(t, seconds):
    with t:
        t.provision('network')
        groups = [g for i in range(1, t.n + 1, 4) for g in ((i, i + 1), (i + 2,), (i + 3,))]
        sent = {g: 0 for g in groups}
        active = {g: set() for g in groups}
        batches = []
        last_sample = 0
        begin = time.perf_counter_ns()
        cutoff = begin + int(seconds * 1e9)
        window = dict(begin_ns=begin, cutoff_ns=cutoff)

        def store_window():
            (t.folder / 'window.json').write_text(json.dumps(window), encoding='utf8')

        store_window()
        state = None
        with (t.folder / 'samples.jsonl').open('x', encoding='utf8') as log, (
            t.folder / 'batches.jsonl'
        ).open('x', encoding='utf8') as requests:
            try:
                while True:
                    state = read_state(t)
                    stamp = time.perf_counter_ns()
                    if state.get('error') or any(c.poll() is not None for c in t.children):
                        raise RuntimeError(state.get('error') or 'trial process stopped')
                    pending = {
                        j['id']: j
                        for j in state['tasks']
                        if j['state'] not in ('succeeded', 'cancelled', 'failed', 'rejected')
                    }
                    longest = max(((stamp - j['received_ns']) / 1e9 for j in pending.values()), default=0)
                    if stamp - last_sample >= 2e9:
                        sample = process_sample(t.child) or {}
                        sample.update(
                            elapsed=(stamp - begin) / 1e9,
                            online=sum(bool(v['online']) for v in state['vehicles'].values()),
                            jobs=sum(len(g) * sent[g] for g in groups),
                            batches=len(batches),
                            open=len(pending),
                            oldest=longest,
                            states=Counter(j['state'] for j in pending.values()),
                            hold=state.get('hold'),
                            cycles=state['cycles'],
                            energy_wait=state.get('energy_wait'),
                            energy=sum(bool(j.get('energy')) for j in pending.values()),
                        )
                        print(json.dumps(sample, ensure_ascii=False), file=log, flush=True)
                        last_sample = stamp
                    if longest > 180 or stamp > cutoff + 240e9:
                        raise TimeoutError('stalled or undrained order')
                    if stamp >= cutoff:
                        if 'closed_ns' not in window:
                            window['closed_ns'] = stamp
                            store_window()
                        if not pending:
                            break
                    else:
                        batch = []
                        for group in groups:
                            if active[group] & pending.keys():
                                continue
                            r = sent[group]
                            active[group] = set()
                            for i in group:
                                order = dict(id=f'o{r}-{i}', target=('A' if r % 2 else 'B') + str(i))
                                if not r % 2 and i % 4 == 3:
                                    order.update(
                                        type='transport', pickup=f'P{i}', target=f'D{i}', exit=f'B{i}'
                                    )
                                if not r % 2 and i % 4 == 0:
                                    order.update(type='charge', target=f'CP{i}', exit=f'B{i}')
                                batch.append(order)
                                active[group].add(order['id'])
                            sent[group] += 1
                        if batch:
                            entry = dict(
                                ns=time.perf_counter_ns(),
                                prior_open=len(pending),
                                orders=[o['id'] for o in batch],
                            )
                            batches.append(entry)
                            print(json.dumps(entry), file=requests, flush=True)
                            t.orders(batch)
                    time.sleep(0.15)
                window.update(
                    drained_ns=time.perf_counter_ns(),
                    rounds_by_vehicle={i: sent[g] for g in groups for i in g},
                )
                store_window()
            except BaseException as exc:
                # Never depend on another request to an unavailable service for failure evidence.
                failure = dict(
                    error=repr(exc),
                    elapsed_s=(time.perf_counter_ns() - begin) / 1e9,
                    processes=[
                        dict(pid=p.pid, role='server' if p is t.child else 'controller', exit_code=p.poll())
                        for p in t.children
                    ],
                    last_good_state=state,
                )
                (t.folder / 'failure.json').write_text(
                    json.dumps(failure, ensure_ascii=False), encoding='utf8'
                )
                raise
            finally:
                (t.folder / 'arrivals.json').write_text(json.dumps(batches), encoding='utf8')
                t.report()
    result = audit(t.folder)
    (t.folder / 'independent.json').write_text(json.dumps(result, indent=2), encoding='utf8')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('folder')
    p.add_argument('--count', type=int, default=100)
    p.add_argument('--seconds', type=int, default=3600)
    p.add_argument('--speed', type=float, default=1.5)
    p.add_argument('--base', type=int, default=20004)
    p.add_argument('--http', type=int, default=18671)
    p.add_argument('--drain', type=float, default=0.003)
    args = p.parse_args()
    if (
        not 4 <= args.count <= 100
        or args.count % 4
        or args.seconds < 1
        or not 0 < args.speed <= 20
        or not 0 < args.drain <= 0.004
    ):
        p.error('invalid loopback workload')
    t = Trial(args.folder, args.count, args.base, args.http, True, args.speed)
    t.drain = args.drain
    t.start_low = True
    config = roster(args.count, args.base)
    config.update(auto_charge=True, holding_stations=holding_stations(args.count, 'network'))
    t.config.write_text(json.dumps(config), encoding='utf8')
    opts = dict(vars(args), traffic='network', stream=True, drop=True, auto=True, start_low=True)
    (t.folder / 'options.json').write_text(json.dumps(opts), encoding='utf8')
    run(t, args.seconds)
