"""Closed-loop authority conflicts with independent trajectory observations."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import time
from robokit_order_trial import Orders
from robokit_scenarios import Plan, commission
from robokit_trial import roster, wait
from robokit_geometry import review
from robokit_incident_trial import channel


def rings(groups, sealed=False, *, checkpoint=False):
    layout = Plan('rings')
    jobs = []
    bays = []
    start = 1
    for group, n in enumerate(groups):

        def polar(angle, radius):
            return round(110 * group + radius * math.cos(angle), 5), round(radius * math.sin(angle), 5)

        radius = max(9, n * 2.6)
        stations = []
        for k in range(n):
            station = 'A' + str(start + k)
            layout.point(station, *polar(math.tau * k / n, radius))
            stations.append(station)
        for k, node in enumerate(stations):
            target = stations[(k + 1) % n]
            layout.link(node, target, one_way=True)
            jobs.append(dict(id='ring-' + str(start + k), robot='V' + str(start + k), target=target))
        if not sealed:
            bay = 'Y' + str(group)
            layout.point(bay, *polar(math.pi / n, radius + 13))
            if checkpoint:
                assert groups == [3]
                layout.point('K', 10, 9.5)
                layout.chain(stations[0], 'K', bay, stations[1], one_way=True)
            else:
                layout.chain(stations[0], bay, stations[1], one_way=True)
            bays.append(bay)
        start += n
    return layout.document(), jobs, bays


def rotation(t, group_sizes, mode):
    checkpoint = mode == 'checkpoint'
    doc, jobs, bays = rings(group_sizes, mode == 'sealed', checkpoint=checkpoint)
    cfg = roster(t.n, t.base)
    if mode not in ('manual', 'sealed'):
        cfg.update(yield_stations=bays)
    if checkpoint:
        cfg.update(holding_stations=['K'], clearance_stations=['K'])
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    with t:
        commission(t, doc)
        t.orders(jobs)
        if mode in ('sealed', 'manual'):
            wait(lambda: t.state()['cycles'])
            time.sleep(0.8)
            state = t.state()
            assert all(j['state'] == 'queued' for j in state['tasks'])
            assert not any(r['event'] == 'accepted' for r in t.motion())
            assert state['traffic']['cases'][0]['phase'] == 'protected'
            if mode == 'sealed':
                t.restart()
                wait(lambda: t.state()['cycles'])
                assert not any(r['event'] == 'accepted' for r in t.motion())
                cases = t.api('field/fleet/traffic')['cases']
                assert len(cases) == 1 and cases[0]['phase'] == 'protected'
                return dict(result='held', cases=cases, operator_releases=0, unresolved=1, audit=t.verify())
            t.action(t.task('ring-1', 'queued'), 'cancel')
            t.orders([dict(id='manual-yield', robot='V1', target=bays[0])])
            t.task('manual-yield', 'succeeded')
            t.orders([dict(jobs[0], id='replacement')])
        elif mode == 'restart':

            def underway():
                return next(
                    (
                        row
                        for row in t.state()['tasks']
                        if row.get('yield_order') and row['state'] == 'executing'
                    ),
                    None,
                )

            j = wait(underway)
            t.action(j, 'pause')
            t.task(j['id'], 'paused')
            t.restart()
            restored = t.task(j['id'], 'paused')
            assert restored['grant'] == j['grant']
            t.action(restored, 'resume')

        def complete():
            data = t.state()
            return (
                data
                if not data['traffic']['cases']
                and all(
                    j['state'] == 'succeeded'
                    or mode == 'manual'
                    and j['id'] == 'ring-1'
                    and j['state'] == 'cancelled'
                    for j in data['tasks']
                )
                else None
            )

        state = wait(complete, 75)
        for j in jobs:
            assert state['vehicles'][j['robot']]['station'] == j['target']
        history = t.api('field/fleet/traffic')
        cases = history['cases']
        assert len(cases) == len(group_sizes)
        assert all(c['phase'] == ('interrupted' if mode == 'manual' else 'resolved') for c in cases)
        report = t.verify()
        assert (
            report['completed'] == report['accepted'] == sum(group_sizes) + len(group_sizes) + int(checkpoint)
        )
        samples = review(t.folder)
        assert not samples['violations']
        latencies = []
        for c in cases:
            if not c.get('yield_job'):
                continue
            first = t.api('field/fleet/history?id=' + c['yield_job'])['jobs'][0]
            if checkpoint:
                assert first['clearance'] == 'K' and first['goals'] == ['K', 'Y0']
                front, back = first['wire_sends']
                assert front['grant'] == back['grant'] == first['grant']
                stopped, parked = [
                    e for e in t.motion() if e['event'] == 'completed' and e['station'] in ('K', 'Y0')
                ]
                assert stopped['vehicle'] == parked['vehicle'] == first['vehicle']
                assert stopped['task_id'] == front['task_id'] and parked['task_id'] == back['task_id']
                assert stopped['station'] == 'K' and stopped['vx'] == 0 and stopped['status'] == 4
                assert (
                    front['output_ns']
                    <= stopped['ns']
                    < back['commit_ns']
                    <= back['output_ns']
                    <= parked['ns']
                )
            latencies.append(
                dict(
                    id=c['id'],
                    effective_ms=(first['output_ns'] - c['first_ns']) / 1e6,
                    from_cycle_ms=(first['output_ns'] - c['detected_ns']) / 1e6,
                )
            )
        return dict(
            result='manual' if mode == 'manual' else 'auto',
            cases=cases,
            geometry=samples,
            control=latencies,
            operator_releases=int(mode == 'manual'),
            unresolved=0,
            audit=report,
        )


def change(t, op, **args):
    rev = t.state()['traffic']['revision']
    return t.api('field/fleet/tasks', dict(map_id=t.mid, confirm=True, operation=op, revision=rev, **args))


def capacity(t):
    doc = Plan('limits')
    for i in range(1, 4):
        for title, x in [('A', 0), ('X', 11), ('B', 24)]:
            doc.point(title + str(i), x, 12 * i)
        doc.chain('A' + str(i), 'X' + str(i), 'B' + str(i))
    with t:
        commission(t, doc.document())
        setup = dict(zone='corridor', capacity=2, stations=['X1', 'X2', 'X3'])
        change(t, 'set_traffic_zone', **setup)
        t.restart()
        assert t.state()['traffic']['zones']['corridor']['capacity'] == 2
        t.orders([dict(id='task' + str(i), robot='V' + str(i), target='B' + str(i)) for i in range(1, 4)])
        t.task('task1', 'executing')
        try:
            change(t, 'set_traffic_zone', zone='corridor', stations=[])
        except ValueError as exc:
            assert exc.args[0] == 409
        else:
            raise AssertionError('changed occupied zone')
        done = [t.task('task' + str(i), 'succeeded') for i in range(1, 4)]
        assert done[2]['output_ns'] >= min(r['complete_ns'] for r in done[:2])
        live = 0
        peak = 0
        for r in sorted(t.motion(), key=lambda s: s['ns']):
            if r['event'] == 'accepted':
                live += 1
            if r['event'] == 'completed' and r['station'].startswith('B'):
                live -= 1
            peak = max(peak, live)
        assert peak == 2 and live == 0
        change(t, 'set_traffic_zone', zone='corridor', stations=[])
        samples = review(t.folder)
        assert not samples['violations']
        return dict(result='limited', peak=peak, geometry=samples, audit=t.verify())


def chargers(t):
    doc = Plan('plugtest')
    doc.point('A1', 0, 0)
    doc.point('B', 30, 0)
    doc.link('A1', 'B')
    doc.station('CP1', 'A1', 0, 7, 'ChargePoint')
    doc.station('CP2', 'A1', 0, -11, 'ChargePoint')
    t.controller_args += ['--initial-soc', 'V1=0.21']
    cfg = roster(1, t.base)
    cfg['auto_charge'] = True
    t.config.write_text(json.dumps(cfg), encoding='utf8')
    with t:
        commission(t, doc.document())
        for cp in ('CP1', 'CP2'):
            change(t, 'set_charger', charger=cp, available=False, reason='模拟检修')
        t.restart()
        assert len(t.state()['traffic']['chargers']) == 2
        t.orders([dict(id='work', target='B')])
        wait(lambda: t.state()['energy_wait'].get('V1'))
        assert len(t.state()['tasks']) == 1 and not any(e['event'] == 'accepted' for e in t.motion())
        change(t, 'set_charger', charger='CP2', available=True, reason='确认恢复')

        def charging():
            return next((j for j in t.state()['tasks'] if j['state'] == 'charging'), None)

        j = wait(charging, 15)
        assert j['goals'][0] == 'CP2'
        try:
            change(t, 'set_charger', charger='CP2', available=False, reason='禁止覆盖已接桩授权')
        except ValueError as exc:
            assert exc.args[0] == 409
        else:
            raise AssertionError('changed active charger')
        charged = t.task(j['id'], 'succeeded')
        done = t.task('work', 'succeeded')
        assert (
            charged['contact_ns']
            < charged['power_rise_ns']
            <= charged['power_stop_ns']
            < charged['power_off_ns']
            < charged['complete_ns']
            <= done['output_ns']
        )
        assert charged['charged_soc'] >= 0.9 and charged['initial_soc'] < charged['rise_soc']
        assert len(t.state()['tasks']) == 2
        change(t, 'set_charger', charger='CP1', available=True, reason='确认恢复')
        return dict(result='switched', charge=charged, audit=t.verify())


def dock_plan():
    plan = Plan('ChargeEntry')
    for key, x, y in [('A1', -10, 0), ('A2', -10, 12), ('K', 6, 0), ('E', 16, 10)]:
        plan.point(key, x, y)
    plan.point('CP', 16, 0, 'ChargePoint')
    plan.chain('A2', 'A1', 'K', 'CP', 'E')
    return plan.document()


def dock_entry(t):
    t.controller_args += ['--initial-soc', 'V1=0.33']
    t.drop = True
    t.charge_rate = 0.02
    t.speed = 6
    with t:
        commission(t, dock_plan())
        t.orders([dict(id='power', robot='V1', type='charge', target='CP', exit='E')])
        incoming = t.task('power', 'executing')
        t.orders([dict(id='visit', robot='V2', target='A1')])
        blocked = t.task('visit', 'queued', lambda j: 'V1' in j['detail'])
        assert not blocked.get('grant')
        parked = t.task('power', 'charging')
        entry = parked['charge_entry']
        assert entry['grant'] == incoming['grant'] and entry['last_edge'] == ['K', 'CP']
        assert entry['exit_route'] == [['CP', 'E']]
        visit = t.task('visit', 'succeeded')
        assert parked['power_rise_ns'] <= entry['verified_ns'] <= visit['commit_ns']
        t.orders([dict(id='near', robot='V2', target='K')])
        assert not t.task('near', 'queued', lambda j: 'V1' in j['detail']).get('grant')
        t.restart()
        restored = t.task('power', 'charging')
        assert restored['charge_entry'] == entry
        assert not t.task('near', 'queued', lambda j: 'V1' in j['detail']).get('grant')
        t.action(restored, 'stop_charge')
        power = t.task('power', 'cancelled')
        near = t.task('near', 'succeeded')
        assert power['charge_exit_ns'] < near['commit_ns'] and 'complete_ns' not in power
        trace = t.api('field/fleet/history?id=power')
        assert len(trace['intents']) == 2 and trace['jobs'][0]['charge_entry'] == entry
        observed = t.motion()
        on, off = [r for r in observed if r['event'] == 'rpc-6005']
        assert on['contact'] and on['charging'] and not off['charging'] and off['soc'] > on['soc']
        increase = next(
            r
            for r in observed
            if r['vehicle'] == 'V1' and r['charging'] and r['contact'] and r['soc'] > on['soc']
        )
        replies = [
            (raw['time_ns'], json.loads(payload))
            for op, payload, raw in channel(t.folder)
            if op == 11007 and raw['vehicle'] == 'V1' and raw['direction'] == 'tx'
        ]
        reading = next(
            ns
            for ns, status in replies
            if status.get('auto_charge')
            and status.get('charging')
            and status['battery_level'] == parked['rise_soc']
            and status['battery_level'] > parked['initial_soc']
        )
        clear = next(r for r in observed if r['event'] == 'completed' and r['station'] == 'E')
        released = next(
            r for r in observed if r['event'] == 'completed' and r['vehicle'] == 'V2' and r['station'] == 'A1'
        )
        assert on['ns'] <= reading <= visit['output_ns'] < released['ns'] < off['ns']
        assert on['ns'] < increase['ns'] < released['ns']
        assert off['ns'] < clear['ns'] <= power['charge_exit_ns'] < near['output_ns']
        geometry = review(t.folder)
        audit = t.verify()
        assert not geometry['violations'] and audit['accepted'] == audit['completed'] == 5
        return dict(
            result='cleared',
            audit=audit,
            geometry=geometry,
            entry=entry,
            increase_ns=increase['ns'],
            power_read_ns=reading,
            upstream_ns=visit['output_ns'],
            power_off_ns=off['ns'],
            driver_clear_ns=clear['ns'],
            near_ns=near['output_ns'],
        )


if __name__ == '__main__':
    scenarios = {
        'triangle': [3],
        'double': [3, 4],
        'six': [6],
        'restart': [3],
        'sealed': [3],
        'manual': [3],
        'capacity': [3],
        'chargers': [1],
        'dock-entry': [2],
        'checkpoint': [3],
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=scenarios, default=list(scenarios))
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    report = {}
    for i, case in enumerate(args.cases):
        groups = scenarios[case]
        t = Orders(args.folder / case, sum(groups), 21404 + 1000 * i, 18360 + i)
        t.speed = 14 if case != 'restart' else 5
        try:
            result = (
                capacity(t)
                if case == 'capacity'
                else chargers(t)
                if case == 'chargers'
                else dock_entry(t)
                if case == 'dock-entry'
                else rotation(t, groups, case)
            )
        except Exception as exc:
            import traceback

            traceback.print_exc()
            result = dict(error=repr(exc))
        print(case, result.get('error') or result['result'], flush=True)
        report[case] = result
        (args.folder / 'summary.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8'
        )
    if any('error' in row for row in report.values()):
        raise SystemExit(1)
