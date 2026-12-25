"""Pre-send UTC regression on an independent controller. Never adjust the system clock."""
import argparse
from datetime import datetime
import json
from pathlib import Path
from robokit_incident_trial import channel, save
from robokit_order_trial import Orders
from robokit_trial import wait


def run(t, case):
    t.provision()
    save(t.folder, 'initial.json', t.state())
    order = dict(id='wall', target='B1', robot='V1')
    t.orders([order])
    terminal = 'succeeded' if case == 'clock-back' else 'rejected'
    job = wait(
        lambda: next((j for j in t.state()['tasks'] if j['state'] in ('succeeded', 'rejected')), None), 12
    )
    save(t.folder, 'result.json', job)
    assert job['state'] == terminal, (job['state'], job.get('detail'))
    wait(lambda: any(r['event'] == 'clock-restored' for r in t.motion()))
    wait(lambda: t.state()['vehicle']['online'])
    t.orders([order])
    events = t.motion()
    (start,) = [e['ns'] for e in events if e['event'] == 'clock-shift']
    (restored,) = [e['ns'] for e in events if e['event'] == 'clock-restored']
    assert start < restored
    frames = list(channel(t.folder))
    pushes = [
        (row['time_ns'], datetime.fromisoformat(json.loads(data)['create_on']))
        for op, data, row in frames
        if op == 19301
    ]
    reversals = [(b[0], (b[1] - a[1]).total_seconds()) for a, b in zip(pushes, pushes[1:]) if b[1] < a[1]]
    assert any(start <= t < restored and delta < -0.2 for t, delta in reversals)
    sent = [row['time_ns'] for op, _, row in frames if op == 3066]
    accepted = [s for s in events if s['event'] == 'accepted']
    completed = [s for s in events if s['event'] == 'completed']
    if case == 'clock-back':
        assert len(sent) == len(accepted) == len(completed) == 1
        assert restored <= sent[0] and job['preflight_waits'][0]['vehicle'] == 'V1'
        assert job['preflight_waits'][0]['task_id'] == job['command'] == completed[0]['task_id']
        assert job['received_ns'] < start < restored < job['output_ns']
        assert sum(op == 1004 for op, _, _ in frames) >= 3
        assert t.state()['vehicle']['station'] == 'B1'
    else:
        assert not sent and not accepted and not completed and job.get('blocked_send')
        assert not job.get('output_ns') and not job.get('wire_sends')
        assert ('控制权' if case == 'clock-lock' else '推送') in job['detail']
        assert t.state()['vehicle']['station'] == 'A1'
    assert not any(op in (3002, 3067) for op, _, _ in frames)
    save(t.folder, 'final.json', t.state())
    return dict(
        state=job['state'],
        detail=job['detail'],
        backward=reversals,
        shift_ns=start,
        restored_ns=restored,
        accepted=len(accepted),
        completed=len(completed),
        requests_3066=sent,
        preflight_waits=job.get('preflight_waits', []),
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--base', type=int, default=26104)
    parser.add_argument('--http', type=int, default=18932)
    args = parser.parse_args()
    args.folder.mkdir(parents=True)
    report = {}
    for i, case in enumerate(['clock-back', 'clock-frozen', 'clock-lock']):
        trial = Orders(args.folder / case, 1, args.base + i * 100, args.http + i)
        trial.controller_args += ['--disturb', 'V1=' + case]
        with trial as t:
            report[case] = run(t, case)
        print(case, report[case], flush=True)
        save(args.folder, 'summary.json', report)
