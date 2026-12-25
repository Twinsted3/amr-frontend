"""Read-only comparison of CAS tests on a local deployment with its actual SQLite, raw wire and fixture files."""
import argparse
import base64
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct

from robokit_database import snapshot
from robokit_geometry import review


def require(value, message):
    if not value:
        raise ValueError(message)


def read(p):
    return json.loads(p.read_text(encoding='utf8'))


def lines(p):
    with p.open(encoding='utf8') as f:
        yield from map(json.loads, f)


def line_check(sessions, jobs, events, ops, cargo, completed):
    """The fixture moves the same RFID back between two cycles. No replenishment hook."""
    empty = read(sessions[0] / "empty.json")
    require(
        not empty["tasks"]
        and not empty.get("active_map_id")
        and all(not v["owned"] for v in empty["vehicles"].values()),
        "not an uncommissioned start",
    )
    require(ops[6100] == ops[6101] == 1 and ops[2002] == 4, "scan or location mismatch")
    require(ops[3001] == 1 and len(events["boot-restored"]) == 4, "missing pause or controller restart")
    checkpoint = read(sessions[0] / "end-state.json")
    earlier = {j["id"]: j for j in checkpoint["tasks"]}
    require(earlier.keys() == jobs.keys(), "order list changed across restart")
    (chain,) = [r for r in jobs.values() if r["kind"] == "chain"]
    paused = earlier[chain["id"]]
    require(
        paused["state"] == "paused"
        and len(chain["wire_sends"]) == 1
        and all(paused[k] == chain[k] for k in ("vehicle", "command", "segments", "grant", "map_id")),
        "changed paused authorization",
    )
    for kind in ("inspection", "maintenance"):
        (job,) = [j for j in jobs.values() if j["kind"] == kind]
        require(
            job["receipt"]["grant"] == job["grant"]
            and job["receipt"]["source"] == "operator-simulation"
            and job["receipt"]["note"]
            and len(job["wire_sends"]) == 2,
            "operator receipt",
        )
    require(jobs["outbound"]["goals"] == ["B1"] and jobs["return"]["goals"] == ["A1"], "first trip")
    locations = {"P": 1001, "Q": 1002}
    carried = {}
    transfers = []
    sequence = sorted(
        events["loaded"] + events["unloaded"] + list(completed.values()), key=lambda row: row["ns"]
    )
    for item in sequence:
        vehicle, station = item["vehicle"], item["station"]
        if item["event"] == "completed":
            require(
                item["cargo"] == carried.get(vehicle) and item["kg"] == (250 if vehicle in carried else 0),
                "lost or duplicate cargo on a completed segment",
            )
            continue
        require(item["vx"] == 0 and station == item["target"], "fork operation while moving or off station")
        if item["event"] == "loaded":
            require(vehicle not in carried and station in locations, "pickup without a pallet")
            tag = locations.pop(station)
            require(item["cargo"] == tag and item["kg"] == 250, "wrong payload")
            carried[vehicle] = tag
        else:
            require(
                vehicle in carried
                and station not in locations
                and item["cargo"] is None
                and item["kg"] == 0,
                "dropoff without a free position",
            )
            tag = carried.pop(vehicle)
            locations[station] = tag
        require(sorted([*locations.values(), *carried.values()]) == [1001, 1002], "pallet conservation")
        transfers.append((station, tag))
    require(
        transfers
        == [
            ("P", 1001),
            ("X", 1001),
            ("X", 1001),
            ("D", 1001),
            ("Q", 1002),
            ("X", 1002),
            ("D", 1001),
            ("P", 1001),
            ("P", 1001),
            ("D", 1001),
            ("D", 1001),
            ("P", 1001),
            ("P", 1001),
            ("D", 1001),
            ("D", 1001),
            ("Q", 1001),
        ],
        "pallet journey",
    )
    require(not carried and locations == {"X": 1002, "Q": 1001}, "final pallet locations")
    require(
        {r["task_id"] for r in events["loaded"] + events["unloaded"]}
        == {r["segment"] for r in cargo if r["stage"] in ("pickup", "dropoff")},
        "cargo receipts",
    )
    (cycle,) = [j for j in jobs.values() if j["spec"].get("work", {}).get("repeats") == 2]
    legs = [r for r in cargo if r["job"] == cycle["id"]]
    require(cycle["rounds_done"] == 2 and not cycle.get("finish_cycle"), "incomplete repetition")
    require(
        [r["stage"] for r in legs] == ["pickup", "dropoff", "exit"] * 2
        and [r["round"] for r in legs] == [1] * 3 + [2] * 3,
        "incorrect round receipts",
    )
    grants = [r["grant"] for r in cycle["wire_sends"]]
    require(
        grants == [legs[0]["grant"]] * 3 + [legs[3]["grant"]] * 3 and grants[0] != grants[3],
        "reused a previous cycle grant",
    )
    refill = jobs["restock"]
    require(
        refill["priority"] == 100
        and refill["vehicle"] == "V2"
        and cycle["commit_ns"] < refill["received_ns"] < legs[2]["at_ns"] <= refill["commit_ns"]
        and refill["complete_ns"] <= cycle["wire_sends"][3]["commit_ns"] <= legs[3]["at_ns"],
        "unverified clearance between rounds",
    )
    return dict(
        cycle=cycle["id"],
        rounds=2,
        inventory=locations,
        paused=chain["id"],
        after_first_exit_ms=(refill["commit_ns"] - legs[2]["at_ns"]) / 1e6,
        after_refill_ms=(cycle["wire_sends"][3]["commit_ns"] - refill["complete_ns"]) / 1e6,
    )


def audit(root, *, line=False):
    settings = read(root / 'demo.json')
    scenario = settings['scenario']
    sessions = sorted(root.glob('run-[0-9][0-9][0-9][0-9]'))
    require(
        scenario in ('plant', 'blank', 'fleet')
        and len(sessions) == (2 if scenario == 'plant' or line else 1),
        'unexpected scenario or restart count',
    )
    if line:
        require(
            scenario == 'fleet' and read(sessions[0] / 'ready.json').get('manual_setup'),
            'expected an empty fleet',
        )
    ledger = snapshot(root / 'runtime.db')
    require(
        ledger['profile'] == 'loopback' and not ledger['pending_map'] and not ledger['scan'],
        'database profile, map or scan',
    )
    with closing(sqlite3.connect((root / 'runtime.db').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        jobs = {k: json.loads(body) for k, body in db.execute('SELECT id,body FROM rk_jobs')}
        state = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
        intents = [
            (job, grant, leg, name, mid, json.loads(body))
            for job, grant, leg, name, mid, body in db.execute(
                'SELECT job,grant_id,leg,vehicle,map_id,segments FROM rk_intents ORDER BY rowid'
            )
        ]
        cargo = [json.loads(item) for item, in db.execute('select evidence from rk_cargo order by rowid')]
        require(
            not db.execute('SELECT 1 FROM rk_road_holds WHERE active=1').fetchone(), 'unreleased road hold'
        )
    tokens = state['rk_tokens']
    count = 13 if line else 2 if scenario == 'blank' else 5
    require(len(jobs) == count and all(x['state'] == 'succeeded' for x in jobs.values()), 'unsettled work')
    require(len(set(tokens.values())) == 1 and all(tokens.values()), 'mixed versions')
    frames, accepted, completed = {}, {}, {}
    op_counts = Counter()
    events = defaultdict(list)
    direct_replies = 0
    starts = []
    for session in sessions:
        stopped = read(session / 'stopped.json')
        require(stopped['exit_codes'] == [0, 0], 'unconfirmed controller or server shutdown')
        ready = read(session / 'ready.json')
        require(ready['scenario'] == scenario and ready['resumed'] == bool(starts), 'incorrect deployment')
        starts.append(ready['server'])
        for row in lines(session / 'wire.jsonl'):
            packet = base64.b64decode(row['frame'], validate=True)
            magic, version, seq, size, op, request, route, codec, tail = struct.unpack(
                '>BBHIHHHBB', packet[:16]
            )
            require(magic == 90 and version == 2 and size == len(packet) - 16, 'invalid captured frame')
            if row['direction'] == 'rx':
                op_counts[op] += 1
            if op != 3066:
                continue
            require(
                row['direction'] == 'rx'
                and row['port'] == 19206
                and not request
                and not codec
                and not route
                and not tail,
                'unexpected dispatch frame',
            )
            commands = json.loads(packet[16:])['move_task_list']
            first = commands[0]['task_id']
            require(first not in frames, 'duplicate transmission')
            frames[first] = (row['vehicle'], seq, commands, row['time_ns'])
        for row in lines(session / 'accepted-0.jsonl'):
            uid = row['ids'][0]
            require(uid not in accepted, 'repeated acceptance')
            accepted[uid] = row
        for e in lines(session / 'motion.jsonl'):
            if e['event'] == 'sample':
                continue
            events[e['event']].append(e)
            if e['event'] == 'completed':
                uid = e['task_id']
                require(
                    uid not in completed and e['status'] == 4 and e['station'] == e['target'],
                    'missing or duplicate completion',
                )
                completed[uid] = e
    used = set()
    sends = {s['task_id']: s for j in jobs.values() for s in j['wire_sends']}
    require(
        set(accepted) == set(frames) == set(sends)
        and len(frames) == len(intents) == sum(len(j['wire_sends']) for j in jobs.values()),
        'missing or extra command',
    )
    for job, grant, leg, vehicle, mid, segments in intents:
        row = jobs[job]
        ids = [s['task_id'] for s in segments]
        first = ids[0]
        peer = accepted[first]
        frame = frames[first]
        sent = sends[first]
        require(
            ledger['map_id'] == mid == row['map_id'] and sent in row['wire_sends'], 'map or job mismatch'
        )
        require((vehicle, grant, leg) == (sent['vehicle'], sent['grant'], sent['leg']), 'grant mismatch')
        require(
            (vehicle, sent['sequence'], segments) == frame[:3]
            and peer['vehicle'] == vehicle
            and peer['ids'] == ids,
            'wire or recipient mismatch',
        )
        require(
            sent['commit_ns']
            <= frame[3]
            <= peer['accepted_ns']
            <= sent['feedback_ns']
            <= row['complete_ns'],
            'inconsistent causal times',
        )
        require(sent['commit_ns'] <= sent['output_ns'] <= sent['feedback_ns'], 'unconfirmed publication')
        if sent['reply_ns']:
            direct_replies += 1
        last = peer['accepted_ns']
        for uid, seg in zip(ids, segments):
            step = completed[uid]
            require(
                uid not in used and step['vehicle'] == vehicle and step['map'] == tokens[vehicle],
                'controller identity or map',
            )
            require(
                last <= step['ns'] <= row['complete_ns']
                and seg['source_id'] == step['source']
                and seg['id'] == step['target']
                and seg.get('operation') == step['operation'],
                'wrong completed movement',
            )
            last = step['ns']
            used.add(uid)
    require(
        used == completed.keys() and not op_counts[3051] and not op_counts[3067],
        'extra movement or wrong dispatch API',
    )
    expected = {
        'blank': {'V1': 'LM1'},
        'plant': {'V1': 'A1'},
        'fleet': {'V1': 'B1', 'V2': 'B2', 'V3': 'B3', 'V4': 'B4'},
    }[scenario]
    if line:
        expected['V1'] = 'A1'
    final = read(sessions[-1] / 'end-state.json')
    require(not final['error'] and not final['hold'] and set(tokens) == set(expected), 'unresolved hold')
    for vehicle, station in expected.items():
        a = read(root / 'appliances' / (vehicle + '.json'))
        actual = a['state']
        require(
            a['identity']['vehicle_id'] == vehicle and a['identity']['current_map_md5'] == tokens[vehicle],
            'map token mismatch',
        )
        require(
            actual['station'] == station == final['vehicles'][vehicle]['station']
            and not actual['queue']
            and not actual['load']
            and not actual['attached']
            and not actual['charging']
            and not actual['cargo'],
            'uncleared station or cargo',
        )
        require(
            all(a['state']['history'].get(i) == 4 for i, s in completed.items() if s['vehicle'] == vehicle),
            'missing or partial vehicle history',
        )
        if scenario == 'fleet':
            require(
                a['inventory']['contents'] == {('Q' if line else 'P'): 1001, 'X': 1002}
                and a['inventory']['revision'] == (16 if line else 8),
                'missing pallet transfer',
            )
    for event in cargo:
        body = completed[event['segment']]
        require(
            body['vehicle'] == event['vehicle']
            and body['station'] == event['station']
            and abs(body['height'] - event['height']) < 0.005
            and abs(body['kg'] - event['mass']) < 0.01,
            'workcell evidence not confirmed by controller',
        )
    geometry = None
    additional = {}
    if scenario == 'blank':
        require(
            {j['kind'] for j in jobs.values()} == {'move', 'chain'}
            and op_counts[6100] == op_counts[6101] == 1
            and len(completed) == 2
            and not cargo,
            'blank scan or return',
        )
    elif scenario == 'plant':
        groups = {j['kind']: j for j in jobs.values()}
        prior = read(sessions[0] / 'end-state.json')
        saved = next(j for j in prior['tasks'] if j['kind'] == 'chain')
        require(
            saved['state'] == 'paused'
            and saved['grant'] == groups['chain']['grant']
            and saved['segments'] == groups['chain']['segments'],
            'active grant changed',
        )
        require(
            groups['transport']['rounds_done'] == 2
            and groups['inspection']['receipt']
            and groups['maintenance']['receipt'],
            'cycle or manual receipt missing',
        )
        require(
            len(events['loaded']) == len(events['unloaded']) == 2 and len(cargo) == 8, 'cycle action count'
        )
        require(
            op_counts[3001] == op_counts[3002] == 1 and len(events['boot-restored']) >= 1,
            'queue not restored',
        )
    else:
        require(
            jobs['west']['output_ns'] >= jobs['east']['complete_ns'], 'opposing release before clearance'
        )
        require(
            len(events['stop-empty-lock']) == 1 and op_counts[3002] == (2 if line else 1),
            'loss and recovery not observed',
        )
        hand = jobs['pallet']['exchange']
        first_receive = min(
            accepted[s['task_id']]['accepted_ns']
            for s in jobs['pallet']['wire_sends']
            if s['vehicle'] == hand['receiver']
        )
        require(
            hand['phase'] == 'delivered'
            and jobs['pallet']['custody']['holder'] == 'D'
            and jobs['pallet']['custody']['cleared'] == 'B2'
            and hand['released_ns']
            <= first_receive
            <= hand['completed_ns']
            <= jobs['pallet']['complete_ns'],
            'handover not cleared',
        )
        loads = [('V1', 1001), ('V2', 1001), ('V1', 1002), ('V1', 1001)]
        if line:
            loads.extend([('V1', 1001), ('V2', 1001), ('V1', 1001), ('V1', 1001)])
            additional['continuous'] = line_check(sessions, jobs, events, op_counts, cargo, completed)
        require(
            [(e['vehicle'], e['cargo']) for e in events['loaded']] == loads,
            'pallet identity changed',
        )
        require(
            len(events['recognized']) == (6 if line else 4)
            and all(e['recognition_file'] == 'shelf/standard.shelf' for e in events['recognized']),
            'recognition missing',
        )
        geometry = review(sessions[0], resumed=sessions[1:])
        require(not geometry['violations'], 'overlapping vehicles')
    if scenario != 'blank':
        charge = next(j for j in jobs.values() if j['kind'] == 'charge')
        require(
            charge['charged_soc'] >= 0.9 and charge['charged_soc'] > charge['initial_soc'],
            'missing increase',
        )
        require(
            [x['charging'] for x in events['rpc-6005']] == [True, False]
            and len(events['undocked']) == 1
            and events['undocked'][0]['ns'] > events['rpc-6005'][-1]['ns'],
            'unverified disconnection',
        )
    return dict(
        **additional,
        scenario=scenario,
        sessions=len(starts),
        server_pids=starts,
        ledger=ledger,
        vehicle_stations=expected,
        intents=len(intents),
        accepted=len(accepted),
        completed_segments=len(used),
        direct_replies=direct_replies,
        missing_rpc_replies=len(intents) - direct_replies,
        matched_feedback=len(sends),
        cargo_events=len(cargo),
        loaded=len(events['loaded']),
        unloaded=len(events['unloaded']),
        submissions_by_op=op_counts,
        geometry=geometry,
    )


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('root', type=Path)
    p.add_argument('--line', action='store_true', help='四车同库联合用例，含缺应答、失权、两轮回送和暂停后重启')
    args = p.parse_args()
    print(json.dumps(audit(args.root.resolve(), line=args.line), ensure_ascii=False, indent=2))
