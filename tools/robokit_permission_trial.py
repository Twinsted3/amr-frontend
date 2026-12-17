"""Black-box HTTP coverage of absent capabilities, the read-only deployment switch and storage.
Invoke from the actual source root. Configurations are generated locally and restricted to loopback.
"""
from collections import Counter
from contextlib import closing
from pathlib import Path
import argparse
import base64
import json
import sqlite3
import time
from robokit_trial import Trial, roster
from robokit_protocol_trial import QUERIES, OPTIONS, writes
from robokit_incident_trial import channel


def inputs():
    for api, action, params, _ in QUERIES:
        yield api, action, params, None, False
    for api, action, params, *raw in writes('shelf'):
        yield api, action, params, (raw[0] if raw else None), True
    yield 4012, 'remove_map', dict(map_name='plant'), None, True
    yield 4356, 'clear_shape', dict(object='goods'), None, True


def save(path, d):
    path.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf8')


def trial(folder, base, http, mode):
    assert mode in ('no-capability', 'read-only')
    t = Trial(folder, 1, base, http)
    cfg = roster(1, base)
    cfg['vehicles'][0].update(features=[], interfaces=[])
    if mode == 'read-only':
        cfg.update(write=False, allow_motion=False)
        cfg['vehicles'][0].update(interfaces=OPTIONS, shape_target='shelf')
        cfg['vehicles'][0].pop('features')
        t.controller_args += ['--draft', 'shelf']
    t.controller_args.extend(
        [
            '--wire-log',
            t.folder / 'wire.jsonl',
            '--motion-log',
            t.folder / 'motion.jsonl',
            '--effect-log',
            t.folder / 'effects.jsonl',
        ]
    )
    save(t.config, cfg)
    examples = list(inputs())
    chosen = [(i, x) for i, x in enumerate(examples, 1) if mode == 'no-capability' or x[-1]]
    with t:
        initial = t.state()
        save(t.folder / 'initial.json', initial)
        assert not initial['active_map_id'] and not initial['tasks'] and not initial['vehicle']['owned']
        with (t.folder / 'http.jsonl').open('x', encoding='utf8') as log:
            for i, (api, action, parameters, attachment, write) in chosen:
                data = dict(
                    action=action,
                    parameters=parameters,
                    confirm=True,
                    ticket='denied-' + str(i),
                    reason='isolated fixture',
                    revision=1,
                    map_id=initial['active_map_id'],
                )
                if attachment:
                    data['attachment'] = base64.b64encode(attachment).decode('ascii')
                entered = time.perf_counter_ns()
                try:
                    result = t.command('device', **data)
                except ValueError as err:
                    assert err.args[0] in (403, 409), err
                    reason = json.loads(err.args[1])['error']
                    assert '未授权、能力不适用' in reason, (api, reason)
                    print(
                        json.dumps(
                            dict(
                                sample=i,
                                api=api,
                                entry_ns=entered,
                                returned_ns=time.perf_counter_ns(),
                                request=data,
                                status=err.args[0],
                                reason=reason,
                            ),
                            ensure_ascii=False,
                        ),
                        file=log,
                        flush=True,
                    )
                else:
                    raise AssertionError((api, action, 'restricted operation succeeded'))
        final = t.state()
        save(t.folder / 'final.json', final)
        assert not final['tasks'] and not final['vehicle']['owned'] and not final['active_map_id']
    with closing(sqlite3.connect(t.db.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('pragma quick_check').fetchone() == ('ok',)
        for table in ('rk_device_ops', 'rk_jobs', 'rk_intents'):
            assert db.execute('select count(*) from ' + table).fetchone() == (0,)
    raw = Counter(op for op, _, f in channel(t.folder) if f['direction'] == 'rx')
    selected = {x[0] for i, x in chosen}
    assert raw[1000] > 0 and not (set(raw) & selected), (mode, set(raw) & selected)
    assert not any(raw[k] for k in (4005, 4006, 3066, 6040, 6005, 6004, 3001, 3002, 3067))
    assert not (folder / 'effects.jsonl').stat().st_size and not (folder / 'accepted-0.jsonl').stat().st_size
    assert sum(1 for _ in (folder / 'http.jsonl').open(encoding='utf8')) == len(chosen)
    return dict(
        denied=len(chosen),
        unique_ids=len(selected),
        attempted=sorted(selected),
        controller_received=raw,
        job_intents=0,
        effects=0,
        device_ops=0,
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dest', type=Path)
    parser.add_argument('--base', type=int, default=46704)
    parser.add_argument('--http', type=int, default=18749)
    args = parser.parse_args()
    if not __debug__:
        parser.error('audit assertions require Python without -O')
    root = args.dest.resolve()
    root.mkdir(parents=True)
    summary = {}
    for i, k in enumerate(('no-capability', 'read-only')):
        summary[k] = trial(root / k, args.base + i * 100, args.http + i, k)
        print(k, summary[k]['denied'], summary[k]['unique_ids'], summary[k]['controller_received'])
        save(root / 'summary.json', summary)
