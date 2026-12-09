"""Run two independent candidate ROS 2 peers and the field HTTP server on localhost.

Use --prepare-only to create the same profile for interactive use.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import copy
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'warehouse_dispatch_ws_20261104/src/warehouse_sim'
sys.path[:0] = [str(SOURCE), str(ROOT)]

from warehouse_sim.shared_warehouse import shared_warehouse
from warehouse_sim.route_graph import occupied_cells
from warehouse_sim.fleet_execution import VIRTUAL_RADIUS_M, candidate_graph, pose_at


def prepare(path, count=2):
    path.mkdir(parents=True, exist_ok=False)
    doc, _, _, _ = shared_warehouse(10)
    names = {f'v_{i+1}': f'HOME_{i}' for i in range(count)}
    profile = dict(vehicles=names, smap='candidate.smap', map_version=1, virtual_free_space_m=[-10, -10, 160, 100],
                   stops=sorted(p['instanceName'] for p in doc['advancedPointList']
                                if p['instanceName'].startswith(('HOME_', 'DROP_', 'CP_'))))
    (path / profile['smap']).write_text(json.dumps(doc), encoding='utf-8')
    dest = path / 'profile.json'
    dest.write_text(json.dumps(profile, indent=2), encoding='utf-8')
    return dest


def prepare_traffic(path):
    path.mkdir(parents=True, exist_ok=False)
    xy = dict(A=(0, 0), B=(28, 0), Y=(14, 12), C=(0, -15), D=(0, 15),
              P=(-12, -10), Q=(-12, 10), E=(45, -15), F=(45, 15), CP_TEST=(29, 30))
    points = {n: dict(instanceName=n, pos=dict(x=x, y=y)) for n, (x,y) in xy.items()}
    curves = []
    for a, b in [('A','B'), ('B','A'), ('A','Y'), ('Y','B'), ('Y','A'), ('C','A'), ('A','D'),
                 ('C','P'), ('P','Q'), ('Q','D'), ('E','F'), ('D','CP_TEST'), ('F','CP_TEST'), ('B','CP_TEST')]:
        p, q = points[a]['pos'], points[b]['pos']
        controls = [{k: p[k]+(q[k]-p[k])*t for k in p} for t in (1/3, 2/3)]
        curves.append(dict(startPos=points[a], endPos=points[b], controlPos1=controls[0], controlPos2=controls[1],
                           clearance_width_m=4.))
    document = dict(header=dict(mapName='g2-traffic', mapType='2D-Map', resolution=.1),
                    advancedPointList=list(points.values()), advancedCurveList=curves)
    profile = dict(vehicles=dict(v_1='A', v_2='B', v_3='C', v_4='E'), smap='candidate.smap', map_version=1,
                   stops=['A','B','Y','C','D','E','F','CP_TEST'], yield_bays=['Y'],
                   virtual_free_space_m=[-20,-20,53,37], traffic_resources={
                       'aisle': dict(edges=[['A','B'],['B','A']], capacity=1),
                       'cross-zone': dict(edges=[['E','F'],['C','P'],['C','A']], capacity=1)})
    (path/profile['smap']).write_text(json.dumps(document))
    target = path/'profile.json'
    target.write_text(json.dumps(profile, indent=2))
    return target


def verify_ledger(path):
    profile = json.loads((path/'profile.json').read_text())
    graph = candidate_graph(profile, json.loads((path/profile['smap']).read_text()))
    parked = {name: occupied_cells([pose_at(graph, station)[:2]], radius=VIRTUAL_RADIUS_M)
              for name, station in profile['vehicles'].items()}
    active, checks = {}, []
    with sqlite3.connect(f'file:{path}/console.db.ledger?mode=ro', uri=True) as db:
        commands = {key: (status, json.loads(raw)) for key, status, raw in db.execute('SELECT id,status,body FROM commands')}
        for seq, raw in db.execute('SELECT seq,body FROM audit ORDER BY seq'):
            e = json.loads(raw)
            robot = e.get('robot')
            if e['event'] == 'grant_committed':
                command = commands[e['command_id']][1]
                cells = occupied_cells([p[:2] for p in command['points']], radius=VIRTUAL_RADIUS_M)
                conflicts = sum(len(cells & (active[n][1] if n in active else parked[n]))
                                for n in parked if n != robot)
                assert conflicts == 0 and robot not in active and len(cells) == e['cells'], (seq, e)
                active[robot] = command['grant_id'], cells
                checks.append(dict(seq=seq, robot=robot, grant=e['grant_id'], cells=len(cells), overlaps=conflicts))
            elif e['event'] == 'grant_cleared':
                grant_id, cells = active.pop(robot)
                assert e['grant_id'] == grant_id and e['stopped'] is True
                parked[robot] = occupied_cells([e['pose'][:2]], radius=VIRTUAL_RADIUS_M)
                assert parked[robot] <= cells
    assert not active and checks
    for key, (status, command) in commands.items():
        robot = command['robot']
        with sqlite3.connect(f'file:{path}/{robot}.db?mode=ro', uri=True) as peer:
            rows = peer.execute('SELECT body,state FROM inbox WHERE id=?', (key,)).fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0]) == command and rows[0][1] == 'SUCCEEDED'
        assert status == 'ACKNOWLEDGED', (key, status)
    return dict(grants=checks, matched_outbox_inbox=len(commands), open_grants=len(active))


def exercise(path, profile, *, roster_smoke=False, traffic=False):
    from warehouse_sim.candidate_ros import isolated_domain, publish, qos, unpack
    import rclpy
    from rclpy.node import Node
    from std_msgs.msg import String
    isolated_domain()
    roster = list(json.loads(profile.read_text())['vehicles'])
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}/api/field/fleet'
    children = {}
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(SOURCE), str(ROOT), os.environ.get('PYTHONPATH','')])}
    rclpy.init()
    observer = Node('probe_observer', namespace='/amr_candidate')
    transitions = []
    wire = (path / 'wire.jsonl').open('x', encoding='utf-8')
    request_topic = '/amr_candidate/v_1/request'
    state_topic = '/amr_candidate/v_1/state'
    repeat_command = observer.create_publisher(String, request_topic, qos())
    inject_state = observer.create_publisher(String, state_topic, qos())
    repeated = set()
    latest = {}
    injection = {}
    def record(topic, message):
        body = unpack(message)
        if body.get('op') != 'state_changed':
            latest[topic] = body
        command = body.get('command', {})
        if command.get('job') == 'warmup' and command['command_id'] not in repeated:
            repeated.add(command['command_id'])
            publish(repeat_command, body)
        if topic == request_topic and body.get('op') == 'query' and injection:
            outgoing = {**injection['sample'], 'server':body['server'], 'nonce':body['nonce'], **injection['edits']}
            publish(inject_state, outgoing)
        wire.write(json.dumps(dict(topic=topic, receive_mono_ns=time.monotonic_ns(), body=body)) + '\n')

    for name in roster:
        for suffix in ('request','state'):
            topic = f'/amr_candidate/{name}/{suffix}'
            observer.create_subscription(String, topic, lambda msg, t=topic: record(t, msg), qos())

    def api(body=None):
        req = (Request(base + '/tasks', data=json.dumps(body).encode(), headers={'Content-Type':'application/json'})
               if body else base)
        with urlopen(req, timeout=2) as response:
            return json.load(response)

    def wait(label, condition, timeout=18):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            rclpy.spin_once(observer, timeout_sec=.025)
            try:
                state = api()
            except (URLError, OSError):
                continue
            if condition(state):
                transitions.append(dict(label=label, time_ns=time.monotonic_ns(), state=state))
                return state
        raise AssertionError(label)

    def launch(name):
        args = ([str(ROOT/'console/app.py'), '--mode','field','--candidate-fleet',str(profile),
                 '--db',str(path/'console.db'),'--port',str(port)] if name == 'server' else
                ['-m','warehouse_sim.virtual_peer',str(profile),name,str(path/(name+'.db')),
                 *([] if traffic else ['--virtual-clear-file',str(path/(name+'.place'))])])
        log = (path/(name+'.log')).open('a')
        try:
            children[name] = subprocess.Popen([sys.executable,'-u',*args], cwd=ROOT, env=env, stdout=log, stderr=log)
        finally:
            log.close()

    def crash(name):
        p = children.pop(name)
        p.kill()
        p.wait(timeout=5)

    def state_is(key, expected):
        return lambda state: state['jobs'].get(key, {}).get('state') == expected

    def order(key, robot, goal):
        return dict(id=key, type='move', robot=robot, goal=goal)

    try:
        for name in ['server', *roster]:
            launch(name)
        wait('roster_registered', lambda s: all(v['feedback_ready'] for v in s['vehicles'].values()))
        expected_nodes = {('executor','/amr_candidate/' + name) for name in roster}
        expected_nodes.add(('coordinator','/amr_candidate'))
        wait('graph_discovered', lambda _: expected_nodes <= set(observer.get_node_names_and_namespaces()))
        nodes = observer.get_node_names_and_namespaces()
        if traffic:
            api(order('region-first','v_4','F'))
            wait('region_claimed', lambda s: s['vehicles']['v_4']['grant'])
            api(order('detour','v_3','D'))
            wait('region_wait', lambda s: 'v_4' in s['vehicles']['v_3'].get('blockers', []))
            wait('detour_committed', lambda s: 'P' in (s['vehicles']['v_3']['grant'] or {}).get('nodes', []))
            wait('detour_complete', state_is('detour', 'DONE'))
            api(order('swap-a','v_1','B'))
            api(order('swap-b','v_2','A'))
            wait('joint_recovery_committed', lambda s: s.get('recovery'))
            final = wait('original_tasks_completed', lambda s: all(j['state']=='DONE' for j in s['jobs'].values()))
            assert final['vehicles']['v_1']['station']=='B' and final['vehicles']['v_2']['station']=='A'
            assert any(e['event']=='traffic_recovery_clear' and not e['remaining'] for e in final['audit'])
            return dict(passed=True, nodes=nodes, port=port, transitions=transitions)
        if roster_smoke:
            for index in range(len(roster)):
                api(dict(id=f'roster-{index}', type='move', goal=f'DROP_{index}'))
            final = wait('roster_jobs_complete', lambda s: len(s['jobs']) == len(roster)
                         and all(j['state'] == 'DONE' for j in s['jobs'].values()))
            assert {j['robot'] for j in final['jobs'].values()} == set(roster)
            return dict(passed=True, nodes=nodes, port=port, transitions=transitions)
        api(order('warmup','v_1','DROP_0'))
        wait('first_peer_completed', state_is('warmup','DONE'))
        api(order('return','v_1','HOME_0'))
        wait('first_peer_back', state_is('return','DONE'))
        task = order('corridor-a','v_1','DROP_1')
        api(task)
        api(task)
        wait('first_corridor_grant', lambda s: s['vehicles']['v_1']['grant'] is not None)
        api(order('corridor-b','v_2','DROP_0'))
        occupied = wait('corridor_occupied', lambda s: s['vehicles']['v_1'].get('phase') == 'executing'
                        and s['vehicles']['v_2'].get('waiting_for') == 'v_1')
        grant = occupied['vehicles']['v_1']['grant']
        crash('v_1')
        wait('peer_offline', lambda s: not s['vehicles']['v_1']['online'])
        api(dict(id='corridor-a', operation='cancel'))
        deadline = time.monotonic() + grant['lease_s'] + .3
        while time.monotonic() < deadline:
            rclpy.spin_once(observer, timeout_sec=.05)
            s = api()
            assert s['vehicles']['v_1']['grant']['cells'] == grant['cells']
            assert s['vehicles']['v_2']['grant'] is None
        wait('cancel_and_expiry_hold', state_is('corridor-a','CANCELING'))
        crash('server')
        launch('server')
        after = wait('server_restarted', lambda s: s['server'] != occupied['server'] and s['fenced'])
        assert after['vehicles']['v_1']['grant']['cells'] == grant['cells']
        launch('v_1')
        recovered = wait('new_boot_interrupted', lambda s: s['vehicles']['v_1'].get('phase') in ('interrupted','stopped')
                         and s['vehicles']['v_1']['boot'] == 2)
        assert recovered['vehicles']['v_2']['grant'] is None
        wait('second_boot_on_wire', lambda _: latest.get(state_topic, {}).get('boot') == 2)
        children['v_1'].send_signal(signal.SIGSTOP)
        wait('paused_peer_times_out', lambda s: not s['vehicles']['v_1']['online'])
        observed = copy.deepcopy(latest[state_topic])
        for label, edits, reason in [
            ('old_boot', {'boot':1}, 'old or invalid vehicle boot'),
            ('out_of_order', {'seq':0}, 'non-increasing or invalid vehicle sequence'),
            ('wrong_identity', {'robot':'v_2'}, 'vehicle identity differs from subscription'),
            ('expired_response', {'nonce':'old-query'}, 'expired or replayed query')]:
            count = api()['rejected'].get('v_1', {}).get('count', 0)
            injection.update(sample=observed, edits=edits)
            state = wait('wire_rejected_' + label, lambda s:
                         s['rejected'].get('v_1', {}).get('count', 0) > count
                         and s['rejected']['v_1']['reason'] == reason)
            assert state['vehicles']['v_1']['grant']['cells'] == grant['cells']
            assert state['vehicles']['v_2']['grant'] is None
            injection.clear()
        children['v_1'].send_signal(signal.SIGCONT)
        wait('stop_receipt_before_clearance', lambda s: latest.get(state_topic, {}).get('stop_command_id')
             and latest[state_topic]['stopped'] and s['vehicles']['v_1']['grant'] is not None)
        # Simulated independent operator recovery inside the retained envelope.
        (path/'v_1.place').write_text(grant['grant_id'])
        wait('trusted_clearance_after_restart', state_is('corridor-a','CANCELLED'))
        wait('second_peer_resumed', state_is('corridor-b','DONE'))
        api(dict(id='load', type='transport', pickup='DROP_0', dropoff='HOME_1'))
        wait('awaiting_stock_evidence', state_is('load','QUEUED'))
        api(dict(id='load', operation='confirm_stock', station='DROP_0'))
        final = wait('shared_assignment_and_cargo', state_is('load','DONE'))
        assert final['cargo']['load'] == 'HOME_1'
        assert final['jobs']['load']['robot'] == 'v_2'
        with sqlite3.connect(path/'v_1.db') as db:
            entries = [json.loads(row[0]) for row in db.execute('SELECT body FROM inbox')]
        assert repeated and sum(c.get('job') == 'warmup' for c in entries) == 1
        assert sum(c['command_id'] == grant['command_id'] for c in entries) == 1
        return dict(passed=True, nodes=nodes, port=port, transitions=transitions)
    finally:
        (path/'transitions.json').write_text(json.dumps(transitions, indent=2, ensure_ascii=False))
        wire.close()
        for p in children.values():
            if p.poll() is None:
                p.send_signal(signal.SIGINT)
        for p in children.values():
            try:
                p.wait(timeout=6)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        observer.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('new_directory', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--roster-smoke', type=int, choices=range(1, 5),
                        help='verify independent sessions and unpinned orders for the selected roster size')
    parser.add_argument('--traffic', action='store_true', help='four-peer zone, detour and cyclic swap')
    args = parser.parse_args()
    path = args.new_directory.resolve()
    profile = prepare_traffic(path) if args.traffic else prepare(path, count=args.roster_smoke or 2)
    if not args.prepare_only:
        result = exercise(path, profile, roster_smoke=args.roster_smoke is not None, traffic=args.traffic)
        result['ledger'] = verify_ledger(path)
        (path/'result.json').write_text(json.dumps({k:v for k,v in result.items() if k != 'transitions'}, indent=2))
        print('PASS', path, flush=True)
