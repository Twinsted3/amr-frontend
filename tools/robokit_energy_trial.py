"""Paired two-vehicle, three-charger comparison. Loopback only. No hardware addresses."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import statistics
import sys
import time

from robokit_trial import ROOT, Trial, roster, wait

sys.path.insert(0, str(ROOT / 'console'))
from sim.robokit_controller import Station


def chargers():
    # Both vehicles prefer the centre plug by distance. Two longer, independent alternatives.
    xy = {'A1': -8, 'A2': 8, 'CP0': 0, 'CP1': -18, 'CP2': 18}

    def point(key):
        return dict(instanceName=key, pos=dict(x=xy[key], y=0))

    nodes = [
        dict(
            **point(k),
            className='ChargePoint' if k.startswith('CP') else 'LocationMark',
            ignoreDir=True,
            dir=0,
        )
        for k in xy
    ]
    edges = []
    for i in (1, 2):
        for cp in ('CP0', f'CP{i}'):
            a = f'A{i}'
            for u, v in ((a, cp), (cp, a)):
                gear = int(u == cp)
                edges.append(
                    dict(
                        instanceName=u + '-' + v,
                        className='DegenerateBezier',
                        startPos=point(u),
                        endPos=point(v),
                        property=[
                            dict(key='direction', type='int', int32Value=gear, value=('MA==', 'MQ==')[gear])
                        ],
                    )
                )
    return dict(
        header=dict(mapName='plug', version='1.0.6'), advancedPointList=nodes, advancedCurveList=edges
    )


def run(folder, managed, base, http):
    trial = Trial(folder, 2, base, http, True, 1.5)
    cfg = roster(2, base)
    cfg['auto_charge'] = managed
    trial.config.write_text(json.dumps(cfg), encoding='utf8')
    events = []
    peers = []
    with ExitStack() as cleanup:
        cleanup.callback(trial.__exit__)
        for i in (1, 2):
            robot = cleanup.enter_context(
                closing(Station(base + 100 * (i - 1), i, speed=trial.speed, drop_reply=True))
            ).peer
            robot.audit = cleanup.enter_context(
                (trial.folder / f'accepted-{i}.jsonl').open('x', encoding='utf8')
            )
            peers.append(robot)
        trial.peers = []
        trial.server()
        for i in (1, 2):
            trial.command('acquire', f'V{i}')
        wait(lambda: all(v['owned'] for v in trial.state()['vehicles'].values()))
        mid = trial.api('maps', dict(document=chargers()))['id']
        trial.api('field/map-application', dict(id=mid))
        trial.mid = mid
        for i in (1, 2):
            trial.command('locate', f'V{i}', station=f'A{i}', map_id=mid)
        wait(lambda: trial.api('health')['eligible'] == 2)
        with peers[0].lock, peers[1].lock:
            origin = time.perf_counter_ns()
            for r in peers:
                r.soc = 0.18
        if not managed:
            # Give the nearest-only control its best case: dispatch both immediately at the low signal.
            trial.orders(
                [
                    dict(
                        id=f'charge-{i}',
                        robot=f'V{i}',
                        type='charge',
                        target='CP0',
                        exit=f'A{i}',
                        priority=100,
                    )
                    for i in (1, 2)
                ]
            )
        begun = {}
        ended = set()
        while len(ended) != 2:
            if time.perf_counter_ns() - origin > 70e9:
                raise TimeoutError(trial.state())
            for i, r in enumerate(peers, 1):
                with r.lock:
                    elapsed = (time.perf_counter_ns() - origin) / 1e9
                    if i not in begun and r.charging and r.attached and r.soc > 0.18:
                        begun[i] = elapsed
                        events.append(dict(car=i, plug=r.station, soc=r.soc, start_s=elapsed))
                    if i in begun and i not in ended and not r.charging:
                        ended.add(i)
                        events.append(dict(car=i, plug=r.station, soc=r.soc, stop_s=elapsed))
            time.sleep(0.02)
        wait(lambda: sum(j['state'] == 'succeeded' for j in trial.state()['tasks']) == 2, 25)
        report = trial.report()
        if (
            report['completed'] != 2
            or report['leg_mismatch']
            or report['duplicate_ids']
            or any(
                r.soc < 0.89 or r.station != f'A{i}' or r.charging or r.attached or r.calls[6005] != 2
                for i, r in enumerate(peers, 1)
            )
        ):
            raise RuntimeError('incomplete plug or exit evidence')
        result = dict(
            managed=managed,
            elapsed_s=(time.perf_counter_ns() - origin) / 1e9,
            mean_wait_s=statistics.mean(begun.values()),
            events=events,
        )
        (trial.folder / 'energy.json').write_text(json.dumps(result, indent=2), encoding='utf8')
        return result


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('folder', type=Path)
    p.add_argument('--pairs', type=int, default=3)
    p.add_argument('--base', type=int, default=33104)
    p.add_argument('--http', type=int, default=18695)
    args = p.parse_args()
    if args.pairs < 1:
        p.error('positive pair count required')
    args.folder.mkdir(parents=True, exist_ok=False)
    result = []
    for n in range(args.pairs):
        for managed in (False, True) if n % 2 == 0 else (True, False):
            result.append(
                run(
                    args.folder / (str(n + 1) + ('-managed' if managed else '-nearest')),
                    managed,
                    args.base,
                    args.http,
                )
            )
    means = [statistics.mean(r['mean_wait_s'] for r in result if r['managed'] == m) for m in (False, True)]
    summary = dict(
        pairs=args.pairs,
        nearest_s=means[0],
        managed_s=means[1],
        reduction=1 - means[1] / means[0],
        runs=result,
    )
    (args.folder / 'paired.json').write_text(json.dumps(summary, indent=2), encoding='utf8')
    print(means, summary['reduction'])
