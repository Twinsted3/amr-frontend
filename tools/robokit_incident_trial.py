"""Opposing traffic, lock loss, sensor faults and an old-session push, over HTTP and independent TCP."""
import argparse
import base64
import json
import time
from pathlib import Path

from robokit_order_trial import Orders
from robokit_geometry import review
from robokit_scenarios import Plan, commission
from robokit_trial import wait
from robokit_fault_trial import stop_test_process

CASES = [
    'opposite',
    'bypass',
    'empty-lock',
    'loaded-lock',
    'loaded-pressure',
    'location',
    'wrong-token',
    'combined',
    'late-stream',
]


def channel(folder, filename='wire.jsonl'):
    with (folder / filename).open(encoding='utf8') as wire:
        for line in wire:
            frame = json.loads(line)
            packet = base64.b64decode(frame.pop('frame'))
            assert packet[0] == 90 and len(packet) == int.from_bytes(packet[4:8], 'big') + 16
            yield int.from_bytes(packet[8:10], 'big'), packet[16:], frame


def snapshot(t, key):
    state = t.state()
    t.record('field/state', {'observation': key}, state)
    return state


def save(folder, name, obj):
    (folder / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf8')


def meet(t, case):
    layout = Plan('opposite')
    for name, x, y in [
        ('A1', -15, -5),
        ('S', -5, 0),
        ('T', 5, 0),
        ('B1', 15, -5),
        ('A2', 15, 5),
        ('B2', -15, 5),
    ]:
        layout.point(name, x, y)
    layout.chain('A1', 'S', 'T', 'B1')
    layout.link('A2', 'T')
    layout.link('S', 'B2')
    if case == 'bypass':
        layout.point('G1', 15, 14)
        layout.point('G2', -15, 14)
        layout.chain('A2', 'G1', 'G2', 'B2')
    save(t.folder, 'layout.smap', layout.document())
    commission(t, layout.document())
    snapshot(t, 'commissioned')
    t.orders([dict(id='east', target='B1', robot='V1')])
    t.task('east', 'executing')
    t.orders([dict(id='west', target='B2', robot='V2')])
    if case == 'empty-lock':
        resolve(t, case, 'east')
    if case != 'bypass':
        blocked = t.task('west', 'queued', lambda j: 'V1' in j.get('detail', ''))
        assert not blocked.get('grant') and not blocked.get('output_ns')
        assert all(x['event'] != 'accepted' or x['vehicle'] != 'V2' for x in t.motion())
    else:
        west = t.task('west', 'executing')
        assert any(s['id'] == 'G2' for s in west['segments'])
    snapshot(t, 'approach')
    a = t.task('east', 'succeeded')
    b = t.task('west', 'succeeded')
    snapshot(t, 'cleared')
    trace = t.motion()
    enter = min(m['ns'] for m in trace if m['event'] == 'accepted' and m['vehicle'] == 'V2')
    clear = max(m['ns'] for m in trace if m['event'] == 'completed' and m['vehicle'] == 'V1')
    assert a['vehicle'] == 'V1' and b['vehicle'] == 'V2'
    if case == 'bypass':
        assert enter < clear
    else:
        assert clear <= a['complete_ns'] <= b['output_ns'] and clear < enter
        assert ('T', 'S') in [
            (m['source'], m['target']) for m in trace if m['event'] == 'completed' and m['vehicle'] == 'V2'
        ]
    geometry = review(t.folder)
    save(t.folder, 'geometry.json', geometry)
    assert not geometry['violations']
    return dict(second_entry_after_first_clear_s=(enter - clear) / 1e9, minimum_m=geometry['minimum_m'])


def resolve(t, case, key):
    loaded = case.startswith('loaded-') or case == 'combined'
    wait(lambda: any(e['event'] == 'stop-' + case for e in t.motion()), 12)
    problem = case in ('empty-lock', 'loaded-lock', 'wrong-token', 'location', 'combined')
    j = t.task(key, 'unknown' if problem else 'paused')
    assert j['grant'] and j['segments']
    if loaded:
        assert j['custody']['holder'] == 'V1'
        t.reject(j, 'cancel')
    state = snapshot(t, 'protect')
    car = state['vehicles']['V1']
    assert car['stopped'] and not car.get('station')
    if t.n == 2:
        assert next(w for w in state['tasks'] if w['id'] == 'west')['state'] == 'queued'
    if case == 'late-stream':
        # Keep the original push session running long enough to make its captured sample stale.
        time.sleep(1.1)
        stop_test_process(t.child)
        t.server()
        assert not t.state()['vehicles']['V1']['owned']
        t.reject(j, 'resume')
        t.command('acquire')
    else:
        t.reject(j, 'resume')
        if case.endswith('-lock') or case == 'combined':
            assert not car['owned'] and not car.get('owner')
            t.command('acquire')
            if case == 'combined':
                t.reject(j, 'resume')
        if case == 'loaded-pressure':
            assert car['fork']['fork_pressure_actual'] == 0
    if case in ('wrong-token', 'location', 'combined', 'loaded-pressure'):
        wait(lambda: any(e['event'] == 'sensor-restored' for e in t.motion()))
    wait(lambda: t.state()['vehicles']['V1'].get('owned'))
    paused = t.task(key, 'paused')
    if loaded:
        wait(lambda: t.state()['vehicles']['V1']['fork'].get('fork_pressure_actual') == 250)
    assert paused['grant'] == j['grant'] and paused['segments'] == j['segments']
    snapshot(t, 'before-resume')
    assert not any(op in (3002, 3067) for op, _, _ in channel(t.folder))
    if t.n == 2:
        assert all(m['event'] != 'accepted' or m['vehicle'] != 'V2' for m in t.motion())
    t.action(paused, 'resume')


def disrupt(t, case):
    t.provision()
    loaded = case.startswith('loaded-') or case == 'combined'
    snapshot(t, 'commissioned')
    spec = dict(type='transport', pickup='P', target='D', exit='B1') if loaded else dict(target='B1')
    t.orders([dict(id='route', robot='V1', **spec)])
    resolve(t, case, 'route')
    end = t.task('route', 'succeeded')
    snapshot(t, 'cleared')
    if loaded:
        assert end['custody']['holder'] == 'D' and end['custody']['cleared'] == 'B1'
        trace = t.api('field/fleet/history?id=route')
        assert [s['stage'] for s in trace['cargo']] == ['pickup', 'dropoff', 'exit']
        assert [m['operation'] for m in t.motion() if m['event'] == 'completed' and m['operation']] == [
            'ForkLoad',
            'ForkUnload',
        ]
    return dict(custody=end.get('custody'))


def verify(t, case):
    audit = t.verify()
    assert all(s == 'succeeded' for s in audit['jobs'].values()) and audit['accepted'] == audit['completed']
    frames = list(channel(t.folder))
    stopped = case not in ('opposite', 'bypass')
    assert sum(op == 3002 for op, _, _ in frames) == int(stopped)
    assert not any(op == 3067 for op, _, _ in frames)
    if stopped:
        rows = t.motion()
        start = next(i for i, e in enumerate(rows) if e['event'] == 'stop-' + case)
        finish = next(i for i, e in enumerate(rows) if e['event'] == 'rpc-3002')
        assert finish > start
        assert all(
            m['position'] == rows[start]['position'] and m['task_id'] == rows[start]['task_id']
            for m in rows[start:finish]
            if m['vehicle'] == 'V1'
        )
        audit['retained_s'] = (rows[finish]['ns'] - rows[start]['ns']) / 1e9
        if case == 'late-stream':
            events = {e['event']: e['ns'] for e in rows}
            begin, until = events['replay-begin'], events['replay-ended']
            pushes = [
                (raw, head['client']) for op, raw, head in frames if op == 19301 and head['time_ns'] < begin
            ]
            old = [
                (raw, h['client']) for op, raw, h in frames if op == 19301 and begin < h['time_ns'] < until
            ]
            assert len(old) >= 5 and all(raw == old[0][0] for raw, _ in old)
            assert any(b == old[0][0] and port != old[0][1] for b, port in pushes)
            assert json.loads(old[0][0])['task_status'] == 2
            assert not any(op in (3002, 4005, 3066) and begin < h['time_ns'] < until for op, _, h in frames)
            audit['replayed_pushes'] = len(old)
    return audit


def run(folder, cases, base, http):
    folder.mkdir(parents=True)
    results = {}
    for i, case in enumerate(cases):
        opposing = case in ('opposite', 'bypass', 'empty-lock')
        t = Orders(folder / case, 2 if opposing else 1, base + 200 * i, http + i)
        t.speed = 5
        if case not in ('opposite', 'bypass'):
            t.controller_args += ['--disturb', 'V1=' + case]
        with t:
            result = (meet if opposing else disrupt)(t, case)
        results[case] = {**result, **verify(t, case)}
        save(folder, 'summary.json', results)
        print(case, result, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--cases', nargs='+', choices=CASES, default=CASES)
    parser.add_argument('--base', type=int, default=38404)
    parser.add_argument('--http', type=int, default=18803)
    a = parser.parse_args()
    run(a.folder, a.cases, a.base, a.http)
