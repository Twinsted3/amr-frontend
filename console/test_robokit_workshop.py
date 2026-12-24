"""Targeted contract tests for isolated map admission, real route continuation, and CAS CSV ingress."""
import copy
import json
import os
import unittest
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from robokit_coil import pair_map, Workshop, SOURCE
from robokit_local import configuration

if os.environ.get('AMR_COIL_INPUT'):
    SOURCE = Path(os.environ['AMR_COIL_INPUT'])
from field.robokit_continuation import sequence_ok
from field.robokit_intake import parse_row
from field.robokit_site import configuration as checked
from field.robokit_workshop import validate_workshop, WorkshopAccess
from sim.robokit_controller import Controller
from test_robokit_wire import WireRig


class DirectedRouteTests(WireRig):
    def test_one_way_and_replay_are_checked_at_the_controller(self):
        from common.maps import parse_map, shortest_edges
        from field.robokit_evidence import statuses
        from field.robokit_tcp import Rejected
        from robokit_scenarios import Plan
        from robokit_trial import wait

        p = Plan('oneway')
        for i, key in enumerate(['A1', 'S', 'T']):
            p.point(key, i * 3, 0)
        p.chain('A1', 'S', 'T', one_way=True)
        doc = p.document()
        graph = parse_map(doc)
        self.assertEqual([e['to'] for e in shortest_edges(graph, 'A1', 'T')], ['S', 'T'])
        self.assertRaisesRegex(ValueError, '有向路径', shortest_edges, graph, 'T', 'S')

        call = self.connect()
        u = self.peer
        with u.lock:
            u.maps['oneway'] = doc
            u.load_map('oneway')
            u.station, u.reloc_status = 'A1', 1
            u.x, u.y = u.points['A1']
            u.append_routes = True
        a = dict(task_id='lane-a', source_id='A1', id='S')
        b = dict(task_id='lane-b', source_id='S', id='T')
        backward = dict(task_id='lane-c', source_id='T', id='S')

        def rejected(moves, code):
            with self.assertRaises(Rejected) as result:
                call(3066, {'move_task_list': moves})
            self.assertEqual((result.exception.kind, result.exception.code), (3066, code))

        rejected([a, b], 40020)
        call(4005, {'nick_name': 'tester'})
        rejected([a, b, backward], 40001)
        rejected([a, dict(b, method='backward')], 40001)
        self.assertFalse(statuses(call(1110)))
        self.assertEqual(call(1004)['current_station'], 'A1')
        call(3066, {'move_task_list': [a, b]})
        finished = {'lane-a': 4, 'lane-b': 4}
        wait(lambda: statuses(call(1110, {'task_ids': list(finished)})) == finished, 6)
        rejected([backward], 40001)
        for batch in ([b, a], [b, b], [b], [a, b]):
            with self.subTest(ids=[item['task_id'] for item in batch]):
                rejected(batch, 40003)
        self.assertEqual(call(1004)['current_station'], 'T')
        self.assertEqual(statuses(call(1110, {'task_ids': list(finished)})), finished)
        with u.lock:
            self.assertFalse(u.queue)
            self.assertEqual(u.history, {'lane-a': 4, 'lane-b': 4})


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        u = self.u = Controller(1, 2, 1.8)
        u.maps['continuation'] = pair_map()
        u.load_map('continuation')
        u.reloc_status = 1
        u.station = 'A1'
        u.x, u.y = u.points['A1']
        self.first = [dict(task_id='a', source_id='A1', id='P0'), dict(task_id='b', source_id='P0', id='H')]
        self.next = [dict(task_id='c', source_id='H', id='Q0')]
        self.assertEqual(u.enqueue(self.first), {'ret_code': 0})
        u.advance(0.5)

    def test_append_preserves_actual_phase_and_head(self):
        u = self.u
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        saved = (list(u.queue), list(u.track), u.phase.copy(), u.x, u.y)
        u.append_routes = True
        for updates in [dict(source_id='B'), dict(id='E'), dict(task_id='b'), dict(operation='ForkHeight')]:
            self.assertNotEqual(u.enqueue([dict(self.next[0], **updates)])['ret_code'], 0)
            self.assertEqual((u.queue, list(u.track), u.phase, u.x, u.y), saved)
        self.assertEqual(u.enqueue(self.next), {'ret_code': 0})
        self.assertEqual(u.history, {'a': 2, 'b': 1, 'c': 1})
        self.assertEqual((u.queue[:-1], list(u.track), u.phase, u.x, u.y), saved)
        self.assertEqual(u.enqueue(self.next), {'ret_code': 40003})
        self.assertEqual(len(u.queue), 3)
        u.advance(12)
        self.assertEqual(u.phase['name'], 'aligning')
        self.assertEqual(u.history['c'], 2)
        u.advance(4)
        self.assertEqual(u.history, dict(a=4, b=4, c=4))
        self.assertEqual(u.station, 'Q0')

    def test_tail_cancelled_by_failure(self):
        self.u.append_routes = True
        self.u.enqueue(self.next)
        self.u.fail_segment('fault')
        self.assertEqual(self.u.history, dict(a=5, b=6, c=6))
        self.assertFalse(self.u.queue)
        self.assertNotEqual(self.u.enqueue(self.next)['ret_code'], 0)

    def test_no_append_to_paused_occupied_or_faulted(self):
        u = self.u
        u.append_routes = True
        u.history['a'] = 3
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        u.history['a'] = 2
        u.load = True
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        u.load = False
        u.blocked = True
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        self.assertEqual(u.queue, self.first)

    def test_status_order_and_csv(self):
        for x in ([2, 1], [4, 4, 3, 1], [4, 4], [4, 5, 6], [6, 6]):
            self.assertTrue(sequence_ok(x))
        for x in ([4, 2, 2], [1, 4], [2, 5], [6, 4], [3, 2], [4, 404]):
            self.assertFalse(sequence_ok(x))
        self.assertEqual(parse_row(['K', '待命', '', '', 'W', '', '高', '12'])['wait_s'], 12)
        for x in (['K'], ['K', '待命', '', 'D', 'W', '', '中', '2'], ['K', '返程', '', '', 'W', '', '高', '1']):
            with self.assertRaises(ValueError):
                parse_row(x)

    def test_append_config_never_field(self):
        with tempfile.TemporaryDirectory() as path:
            config = configuration('pair', 36404)
            filename = Path(path) / 'config.json'
            filename.write_text(json.dumps(config), encoding='utf8')
            self.assertTrue(checked(filename)['append_routes'])
            config.update(
                mode='field',
                vehicles=[
                    dict(id='V1', device='1', model='SFL-CDD20-Y', host='192.0.2.1', base=19204, version=2)
                ],
            )
            filename.write_text(json.dumps(config), encoding='utf8')
            with self.assertRaises(ValueError):
                checked(filename)


@unittest.skipUnless(SOURCE.is_file(), 'Local CAD extract is private')
class WorkshopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Workshop(SOURCE)
        cls.plan = cls.shop.policy()

    def test_green_lanes_refine_only_opposite_directed_straights_and_outer_links(self):
        import copy
        from robokit_coil_review import divided_edges, apart_at_lane

        doc = self.shop.document()
        pts = {p['instanceName']: (p['pos']['x'], p['pos']['y']) for p in doc['advancedPointList']}
        sides = divided_edges(doc, pts)
        self.assertEqual(len(sides), 6)
        east, west = doc['coil']['lanes']['paths']
        for e in zip(east, east[1:]):
            for w in zip(west, west[1:]):
                self.assertTrue(apart_at_lane(e, w, pts, sides))
            self.assertFalse(apart_at_lane(e, e, pts, sides))
            self.assertFalse(apart_at_lane(e, e[::-1], pts, sides))
        self.assertTrue(apart_at_lane(('GWA', 'GW06'), ('GEA', 'GEB'), pts, sides))
        self.assertFalse(apart_at_lane(('GWA', 'GEA'), ('GEA', 'GEB'), pts, sides))
        self.assertFalse(apart_at_lane(('GL0', 'GL1'), ('GL0', 'GEXT'), pts, sides))
        self.assertFalse(apart_at_lane(('GWD', 'GWC'), ('GEC', 'GED'), pts, {}))
        self.assertFalse(apart_at_lane(('GWA', 'GW06'), ('GEA', 'GEB'), dict(pts, GW06=pts['GEA']), sides))
        self.assertFalse(divided_edges(doc, dict(pts, GWB=pts['GEB'])))
        altered = copy.deepcopy(doc)
        altered['coil']['lanes']['width'] = 4.9
        self.assertFalse(divided_edges(altered, pts))
        altered = copy.deepcopy(doc)
        altered['advancedCurveList'].append(
            dict(startPos=dict(instanceName='GWC'), endPos=dict(instanceName='GEC'), drive_reverse=False)
        )
        self.assertFalse(divided_edges(altered, pts))

    def test_layout_access(self):
        counts = self.shop.audit()['roles']
        self.assertEqual((counts['work'], counts['home'], counts['wait'], counts['plug']), (24, 100, 20, 20))
        w = WorkshopAccess()
        w.cfg = dict(zoning=self.plan)
        w.validate_workshop_order(
            dict(robot='V1', pickup='BP09', target='BP10', type='transport', exit='BW05')
        )
        for spec in (
            dict(robot='V1', target='YW01'),
            dict(robot='V70', target='A41'),
            dict(target='BRED'),
            dict(type='transport', pickup='BP10', target='YP02'),
            dict(target='GT01'),
        ):
            with self.assertRaises(ValueError):
                w.validate_workshop_order(spec)
        self.assertFalse(w.workshop_match('V1', 'A2'))
        self.assertTrue(w.workshop_match('V1', 'A1'))
        self.assertEqual(self.shop.points['GIN']['role'], 'store')

    def test_reject_stripped_or_changed_authority(self):
        doc = self.shop.document()
        validate_workshop(doc, self.plan)
        for field in ('zone', 'role'):
            bad = copy.deepcopy(doc)
            bad['advancedPointList'][0].pop(field)
            with self.assertRaises(ValueError):
                validate_workshop(bad, self.plan)
        for bad in (dict(doc, coil=None), dict(doc, advancedCurveList=doc['advancedCurveList'][:-1])):
            with self.assertRaises(ValueError):
                validate_workshop(bad, self.plan)
        with self.assertRaises(ValueError):
            validate_workshop(doc, None)

    def test_turn_at_actual_mouth_and_no_ad_hoc_lane(self):
        from field.robokit_lane import certified_lanes, corridor

        doc = self.shop.document()
        for k, pt in self.shop.points.items():
            if pt['role'] == 'work':
                turn = pt['workcell']['ingress'][0]
                self.assertTrue(turn.startswith(k[0] + 'T'))
                self.assertEqual(self.shop.points[turn]['role'], 'turn')
        lanes = certified_lanes(doc)
        east, west = self.shop.lanes['paths']
        occupied = []
        for path in (east, west):
            cells = set()
            for a, b in zip(path, path[1:]):
                self.assertIn((a, b), lanes)
                self.assertNotIn(b + '-' + a, self.plan['directions'])
                cells.update(corridor(self.shop.pos(a), self.shop.pos(b)))
            occupied.append(cells)
        self.assertTrue(occupied[0].isdisjoint(occupied[1]))
        for key in ('recognition', 'heading', 'track', 'width', 'reverse', 'overlap'):
            bad = copy.deepcopy(doc)
            p = {s['instanceName']: s for s in bad['advancedPointList']}
            if key == 'recognition':
                p['GP01']['workcell']['recognition'] = False
            if key == 'heading':
                p['BT01']['dir'] = 0
            if key == 'track':
                bad['advancedCurveList'][0]['controlPos1']['x'] += 0.3
            if key == 'width':
                bad['coil']['lanes']['width'] = 6
            if key == 'reverse':
                bad['advancedCurveList'][0]['property'][0]['int32Value'] = 1
            if key == 'overlap':
                p['GWC']['pos']['y'] -= 1
            with self.assertRaises(ValueError, msg=key):
                validate_workshop(bad, self.plan)

    def test_handover_assigns_distinct_exits_and_preserves_source_home(self):
        w = WorkshopAccess()
        w.cfg = dict(zoning=self.plan)
        w.units = {}
        cost = {'BW05': 1, 'BW06': 2}
        w.path = lambda origin, bay: (None, None, cost.get(bay, 9))
        hand = dict(station='BP02', robot='V10', exit='BW05', rfid=1001)
        spec = dict(type='transport', robot='V1', pickup='BP01', target='BP04', handover=hand)
        self.assertEqual(w.auto_park(spec, []), 'BW06')
        job = dict(
            id='relay',
            spec=dict(spec, exit='BW06'),
            kind='transport',
            auto_park=True,
            goals=['BP01', 'BP02', 'BW05'],
            exchange=dict(receiver='V10', source='V1', phase='source'),
        )
        self.assertEqual(w.parking_requests([job]), {'BW05': {'relay'}, 'BW06': {'relay'}})
        self.assertNotIn(w.auto_park(dict(target='BP10'), [job]), ('BW05', 'BW06'))
        with self.assertRaisesRegex(ValueError, '不同'):
            w.validate_workshop_order(dict(spec, exit='BW05'))
        busy = [dict(id=k, spec=dict(target=k)) for k in self.plan['stations'] if k.startswith('BW')]
        exit2 = w.auto_park(spec, busy)
        self.assertEqual(exit2, 'A10')
        job['spec'] = dict(spec, exit=exit2)
        w.validate_workshop_order(job['spec'])
        self.assertIs(w.workshop_job(job, 'V1', 'A1'), job)
        w.validate_workshop_order(dict(job['spec'], handover=dict(hand, exit='A1')))
        for first, second, receiver in [
            ('A10', 'A1', 'V10'),
            ('A1', 'A11', 'V10'),
            ('A1', 'A41', 'V41'),
            ('A1', 'A10', 'V999'),
        ]:
            with self.assertRaises(ValueError):
                w.validate_workshop_order(
                    dict(spec, exit=second, handover=dict(hand, exit=first, robot=receiver))
                )
        with self.assertRaises(ValueError):
            w.auto_park(dict(spec, handover=dict(hand, robot='V999')), busy)

    def test_reassign_auto_home_only_updates_the_eligible_vehicle_exit(self):
        from field.robokit_fleet import RoboKitFleet
        from types import SimpleNamespace

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.cfg = dict(zoning=self.plan)
        s.units = {k: None for k in ('V1', 'V2', 'V41')}
        s.roster = {k: dict(enabled=True) for k in s.units}
        s.supports = s.dock_capable = lambda *args: True
        s.qualified = lambda *args: None
        s.require_current = s.save = lambda *args, **kwargs: None
        s.conflicts, s.arrival = {}, SimpleNamespace(set=lambda: None)
        spec = dict(type='transport', robot='V1', pickup='BP01', target='BP02', exit='A1')
        job = dict(
            id='replacement',
            state='queued',
            spec=spec,
            auto_park=True,
            goals=['BP01', 'BP02', 'A1'],
            kind='transport',
            original_spec={k: v for k, v in spec.items() if k != 'exit'},
        )
        command = dict(operation='reassign', new_robot='V2', revision=2)
        for row, op in [(dict(job, auto_park=False), command), (job, dict(command, new_robot='V41'))]:
            with self.assertRaises(ValueError):
                s.propose_change(row, op)
        self.assertEqual(job['goals'][-1], 'A1')
        s.propose_change(job, command)
        self.assertEqual(job['spec'], dict(spec, robot='V2', exit='A2'))
        self.assertEqual(job['goals'], ['BP01', 'BP02', 'A2'])
        self.assertNotIn('exit', job['original_spec'])
        self.assertEqual(job['changes'][0]['before'], spec)
        self.assertEqual(job['changes'][0]['after'], job['spec'])

    def test_last_dropoff_controls_multi_stop_parking(self):
        w = WorkshopAccess()
        w.cfg = dict(zoning=self.plan)
        w.units = {}
        w.path = lambda origin, bay: (None, None, 1 if (origin, bay) == ('BP04', 'BW08') else 5)
        spec = dict(target='BP02', additional=[dict(pickup='BP03', target='BP04')])
        self.assertEqual(w.auto_park(spec, []), 'BW08')

    def test_reciprocal_workcell_exits_preserve_every_loaded_leg(self):
        from types import SimpleNamespace
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_rotation import transferable, vacancy_search

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.reservations, s.cycle_next, s.barrier_cells, s.controls = {}, {}, set(), dict(zones={})
        bays = [k for k, v in self.plan['stations'].items() if v[1] == 'wait']
        s.cfg = dict(zoning=self.plan, yield_stations=bays)
        s.supports = lambda *args: True
        s.qualified = lambda *args: None
        s.dock_capable = lambda *args: True
        s.roads().prime()
        # Submission has already parsed and validated these workcells before
        # arbitration. Exercise the same sequence when testing the time limit.
        s.dock_graph()
        s.barrier_label = 'blocked'
        for rows in (
            [('V1', 'BW05', 'BP09', 'BP10', 'BW06'), ('V11', 'BW06', 'BP01', 'BP02', 'BW05')],
            [
                ('V71', 'GW01', 'GP01', 'GP02', 'GW02'),
                ('V81', 'GW02', 'GP03', 'GP04', 'GW03'),
                ('V91', 'GW03', 'GP05', 'GP06', 'GW01'),
            ],
        ):
            areas = {v: s.roads().stop_cells(h) for v, h in self.plan['homes'].items()}
            jobs, idle, s.units, s.performance = {}, {}, {}, {}
            for n, start, src, dst, end in rows:
                areas[n] = s.roads().stop_cells(start)
                idle[n] = dict(current_station=start, battery_level=0.85)
                s.units[n] = SimpleNamespace(name=n, observe=lambda n=n: idle[n])
                s.performance[n] = dict(empty_speed_mps=1.8)
                spec = dict(robot=n, pickup=src, target=dst, exit=end, type='transport')
                j = jobs[n] = dict(
                    id=n,
                    spec=spec,
                    state='queued',
                    kind='transport',
                    priority=0,
                    goals=[src, dst, end],
                    phases=['pickup', 'dropoff', 'exit'],
                    stock_moves=[[src, dst, self.plan['initial_stock'][src]]],
                    dock_heights=[0.1, 0.3],
                )
                self.assertTrue(transferable(j, n))
                for flag in (
                    'auto_park',
                    'vehicle',
                    'segments',
                    'grant',
                    'exchange',
                    'retired',
                    'custody',
                    'wire_sends',
                ):
                    self.assertFalse(transferable(dict(j, **{flag: True}), n))
            case = dict(members=list(jobs), jobs={k: k for k in jobs})
            plan, reason = vacancy_search(s, case, jobs, idle, areas, budget=0.25)
            self.assertIsNotNone(plan, reason)
            self.assertTrue(plan[0]['temporary'])
            self.assertTrue(all(not step['cargo'] for step in plan if step['temporary']))
            final = {step['vehicle']: step for step in plan if not step['temporary']}
            self.assertEqual(set(final), set(jobs))
            for name, job in jobs.items():
                step = final[name]
                self.assertEqual(step['cargo'], job['stock_moves'][0])
                path = [edge[1] for edge in step['edges']]
                self.assertLess(path.index(job['spec']['pickup']), path.index(job['spec']['target']))
                self.assertEqual(path[-1], job['spec']['exit'])
                self.assertEqual(step['edges'][0][0], step['start'])
                self.assertTrue(all(a[1] == b[0] for a, b in zip(step['edges'], step['edges'][1:])))
            # A closed load-bearing link must not be substituted by an empty shortcut.
            a = rows[0][2]
            ingress = self.shop.points[a]['workcell']['ingress']
            s.barrier_cells = s.anchors([a])
            self.assertTrue(s.barrier_cells <= s.roads().cells(*ingress))
            self.assertIsNone(vacancy_search(s, case, jobs, idle, areas, budget=0.25)[0])
            s.barrier_cells = set()
            idle[rows[0][0]]['battery_level'] = 0.201
            self.assertIsNone(vacancy_search(s, case, jobs, idle, areas, budget=0.25)[0])

            idle[rows[0][0]]['battery_level'] = 0.85
            self.assert_workcell_departures(s, jobs, idle, areas)

    def assert_workcell_departures(self, s, jobs, idle, areas):
        s.cases = {}
        s.cycle_next = {}
        s.reservations = {}
        s.busy = set()
        s.deferred_path = {}
        s.cfg['holding_stations'] = [k for k, v in self.plan['stations'].items() if v[1] == 'stop']
        s.conflicts = {k: dict(id=k) for k in jobs}
        s.deferred_conflicts = {}
        s.flush_conflicts = lambda: None
        s.bid = lambda *args: dict(robot=args[1], cost_s=dict(energy=0, congestion=0, travel=0))
        s.weights = dict(energy=1, congestion=1, travel=1)
        s.record_selection = lambda j, *args: j.update(selection=dict(reason=''))
        s.waiting = {}
        for j in jobs.values():
            j['map_id'] = s.mid
        case = dict(
            id='cycle',
            members=list(jobs),
            map_id=s.mid,
            jobs={k: k for k in jobs},
            specs={k: j['spec'] for k, j in jobs.items()},
        )

        def commit(batch):
            self.assertEqual(len(batch), len(jobs))
            self.assertEqual(batch.case['id'], case['id'])
            for job, unit, issue in batch:
                self.assertEqual(job['leg'], 0)
                self.assertTrue(all(not m.get('operation') for m in issue['segments']))
                job.update(state='sending', **issue)

        s.flush_grants = commit
        self.assertTrue(s.split_cycle(case, jobs, dict(idle), areas))
        self.assertTrue(case['workcells'])
        self.assertEqual(case['kind'], 'split_cycle')
        s.cases[case['id']] = json.loads(json.dumps(case))
        serialized = list(json.loads(json.dumps(jobs)).values())
        for j in serialized:
            name = j['vehicle']
            self.assertIs(s.match_dock_cycle(j), s.cases[case['id']])
            self.assertTrue(all(areas[name].isdisjoint(v) for k, v in areas.items() if name != k))
            self.assertFalse(s.ready_dock_cycle(j, serialized))
            with self.assertRaises(ValueError):
                s.match_dock_cycle(dict(j, grant='other'))
            with self.assertRaises(ValueError):
                s.roads().held(dict(j, state='awaiting_road'))
        # The next group must see all previous stalls and exits as occupied.
        outsider = next(k for k in s.units if k in jobs)
        self.assertTrue(s.blocking('outside', areas[outsider], {}))
        s.cases.clear()
        s.reservations.clear()
        s.cycle_next.clear()

    def test_stock_dependency_needs_verified_exit_but_not_final_empty_parking(self):
        from types import SimpleNamespace
        import sqlite3
        import threading

        w = WorkshopAccess()
        w.cfg = dict(zoning=self.plan)
        w.mid = 2
        w.lab = True
        w.waiting = {}
        w.dispatch = SimpleNamespace(lock=threading.RLock())
        w.db = sqlite3.connect(':memory:')
        self.addCleanup(w.db.close)
        w.db.execute('CREATE TABLE rk_cargo(grant_id,job,vehicle,leg,evidence)')
        base = dict(grant='allow', job='first', vehicle='V1', map_id=2, tag=1001, observed=[])
        drop = dict(base, stage='dropoff', station='BP02', segment='unload', verified_ns=200, detection=19)
        exit = dict(
            base,
            stage='exit',
            motion='egress',
            dock='BP02',
            station='BT02',
            segment='egress',
            verified_ns=300,
            clearance_checked=True,
        )
        parent = dict(
            id='first',
            grant='allow',
            vehicle='V1',
            map_id=2,
            leg=3,
            kind='transport',
            state='executing',
            spec=dict(pickup='BP01', target='BP02', exit='BW05'),
            stock_moves=[['BP01', 'BP02', 1001]],
            completed_legs=[[{'task_id': k}] for k in ('pickup', 'unload', 'egress')],
            segments=[dict(id='B0', source_id='BT02')],
            cargo_tag=1001,
            dock_steps=[
                {},
                dict(stage='dropoff', goal='BP02'),
                dict(stage='exit', goal='BT02', motion='egress', dock='BP02'),
                dict(stage='exit', goal='BW05'),
            ],
            custody=dict(drop, state='at_station', holder='BP02', cleared_ns=300, cleared='BT02'),
        )
        stock = {'BP02': 1001}
        w.workshop_stock = lambda: dict(stock)
        nxt = dict(
            id='back',
            spec=dict(target='BP01', pickup='BP02'),
            kind='transport',
            stock_after=['first'],
            stock_moves=[['BP02', 'BP01', 1001]],
        )
        ready = lambda j: w.available_orders([nxt], [j, nxt])
        for index, rec in enumerate((drop, exit), 1):
            self.assertEqual(ready(parent), [])
            w.db.execute("INSERT INTO rk_cargo VALUES('allow','first','V1',?,?)", (index, json.dumps(rec)))
        self.assertEqual(ready(parent), [nxt])
        self.assertEqual(nxt['cleared_before_park'][0]['segment'], 'egress')
        for change in (
            dict(state='paused'),
            dict(state='unknown'),
            dict(grant='other'),
            dict(cargo_tag=1004),
            dict(map_id=1),
            dict(leg=2),
            dict(custody=dict(parent['custody'], cleared_ns=0)),
            dict(segments=[dict(source_id='BT02', operation='ForkLoad')]),
        ):
            self.assertEqual(ready(dict(parent, **change)), [])
        stock['BP02'] = 2000
        self.assertEqual(ready(parent), [])
        # Do not re-invent a pallet by projecting an already cleared transfer again.
        stock.clear()
        with self.assertRaises(ValueError):
            w.bind_stock(dict(id='after', spec=nxt['spec']), [parent])
        stock['BP02'] = 1001
        for change in (
            dict(clearance_checked=False),
            dict(tag=999),
            dict(grant='other'),
            dict(observed=[1001]),
        ):
            w.db.execute('UPDATE rk_cargo SET evidence=? WHERE leg=2', (json.dumps(dict(exit, **change)),))
            self.assertEqual(ready(parent), [])

    def test_only_verified_unloading_can_prepare_a_return_in_the_garage(self):
        import copy
        from field.robokit_policy import checked_policy

        w = WorkshopAccess()
        w.cfg, w.lab, w.mid, w.busy = dict(zoning=self.plan), True, 2, set()
        w.policy = checked_policy({'mode': 'adaptive'})
        first = dict(vehicle='V72', grant='one', leg=0, task_id='start', reply_ns=5)
        now = dict(first, leg=2, task_id='lower', output_ns=16, reply_ns=17)
        held = dict(
            grant='one',
            vehicle='V72',
            job='out',
            leg=1,
            map_id=2,
            station='GP06',
            stage='travel',
            state='dropoff_pending',
            holder='V72',
            mass=250.0,
            tag=1012,
            observed=[1012],
            verified_ns=15,
            segment='loaded',
        )
        parent = dict(
            id='out',
            kind='transport',
            vehicle='V72',
            grant='one',
            map_id=2,
            state='executing',
            stock_moves=[['GP05', 'GP06', 1012]],
            dock_steps=[{}, {}, dict(stage='dropoff', goal='GP06', dock='GP06', payload=1500), {}],
            completed_legs=[[dict(task_id='start')], [dict(task_id='loaded')]],
            segments=[dict(task_id='lower', operation='ForkUnload', id='GP06')],
            wire_sends=[first, now],
            leg=2,
            custody=held,
            cargo_tag=1012,
        )
        job = dict(
            id='back',
            kind='transport',
            state='queued',
            stock_moves=[['GP06', 'GP05', 1012]],
            stock_after=['out'],
            spec=dict(pickup='GP06', target='GP05'),
            dock_heights=[1],
            auto_park=True,
            map_id=2,
        )
        saved = copy.deepcopy([parent, job])
        staged = w.pending_pallet(job, {'out': parent})
        self.assertEqual(staged['unloading_segment'], 'lower')
        self.assertNotIn('release', staged)
        self.assertEqual([parent, job], saved)
        for change in (
            dict(mass=0),
            dict(mass=1501),
            dict(observed=[]),
            dict(state='pickup_pending'),
            dict(verified_ns=20),
            dict(segment='other'),
            dict(leg=0),
            dict(map_id=3),
            dict(tag=9),
            dict(station='GP01'),
            dict(holder='V71'),
        ):
            self.assertIsNone(
                w.pending_pallet(job, {'out': dict(parent, custody=dict(held, **change))}), change
            )
        for change in (
            dict(cancel=True),
            dict(segments=[]),
            dict(completed_legs=[]),
            dict(cargo_tag=88),
            dict(state='unknown'),
            dict(wire_sends=[first]),
            dict(wire_sends=[first, dict(now, reply_ns=None)]),
            dict(wire_sends=[first, dict(now, vehicle='V71')]),
            dict(wire_sends=[first, dict(now, task_id='wrong')]),
        ):
            self.assertIsNone(w.pending_pallet(job, {'out': dict(parent, **change)}), change)

    def test_pending_pallet_only_licenses_independent_garage_travel(self):
        w = WorkshopAccess()
        w.cfg, w.lab, w.mid, w.busy, w.waiting = dict(zoning=self.plan), True, 2, set(), {}
        w.policy = dict(mode='adaptive')
        first = dict(vehicle='V1', grant='parent', leg=0, task_id='first', reply_ns=123)
        parent = dict(
            id='out',
            kind='transport',
            vehicle='V1',
            grant='parent',
            map_id=2,
            state='executing',
            stock_moves=[['BP01', 'BP02', 1001]],
            dock_steps=[{}, {}],
            wire_sends=[first],
            leg=0,
        )
        child = dict(
            id='back',
            kind='transport',
            state='queued',
            stock_moves=[['BP02', 'BP01', 1001]],
            stock_after=['out'],
            spec=dict(pickup='BP02', target='BP01'),
            dock_heights=[1],
            auto_park=True,
            map_id=2,
        )
        from field.robokit_policy import checked_policy

        w.policy = checked_policy({'mode': 'adaptive'})
        ordinary = dict(child, created=0, priority=0)
        unopposed = {'out': dict(parent, auto_park=True)}
        self.assertIsNone(w.pending_pallet(ordinary, unopposed))
        peer = dict(
            id='peer',
            state='awaiting_road',
            leg=0,
            approach_stop='BL0',
            kind='transport',
            vehicle='V11',
            created=0,
            priority=0,
        )
        self.assertEqual(w.pending_pallet(ordinary, dict(unopposed, peer=peer))['competing'], ['peer'])
        self.assertIsNone(w.pending_pallet(ordinary, dict(unopposed, peer=dict(peer, vehicle='V41'))))
        proposed = w.pending_pallet(child, {'out': parent})
        self.assertEqual((proposed['segment'], proposed['tag']), ('first', 1001))
        for delta in (
            dict(state='unknown'),
            dict(state='paused'),
            dict(leg=1),
            dict(vehicle='V2'),
            dict(wire_sends=[]),
            dict(wire_sends=[dict(first, reply_ns=None)]),
            dict(grant='stale'),
            dict(stock_after=['earlier']),
            dict(stock_moves=[['BP01', 'BP02', 1002]]),
            dict(map_id=3),
            dict(exchange={'robot': 'V10'}),
            dict(cancel=True),
            dict(custody=dict(tag=1002, state='aboard')),
        ):
            self.assertIsNone(w.pending_pallet(child, {'out': dict(parent, **delta)}), delta)
        for delta in (
            dict(auto_park=False),
            dict(stock_after=['out', 'other']),
            dict(spec=dict(robot='V2')),
            dict(vehicle='V2'),
            dict(interruptions=[{}]),
            dict(waiting_for='power'),
        ):
            self.assertIsNone(w.pending_pallet(dict(child, **delta), {'out': parent}), delta)
        w.lab = False
        self.assertIsNone(w.pending_pallet(child, {'out': parent}))
        w.lab = True
        proposed.update(assigned='V2', authority='child')
        child.update(
            leg=0,
            grant='child',
            vehicle='V2',
            state='awaiting_road',
            material_stage=proposed,
            approach_stop='BS002',
            goals=['BS002', 'BT02'],
            legs=[[('A2', 'BS002')], [('BS002', 'BS001')]],
            dock_steps=[dict(motion='staging'), dict(motion='approach')],
        )
        w.check_material_stage(child, 'V2')
        for delta in (
            dict(leg=1),
            dict(map_id=3),
            dict(dependency={'id': 'out'}),
            dict(cargo_tag=1001),
            dict(legs=[[('A2', 'BP01'), ('BP01', 'BS002')], [('BS002', 'BS001')]]),
        ):
            with self.assertRaises(ValueError):
                w.check_material_stage(dict(child, **delta), 'V2')
        w.workshop_stock = lambda: {'BP02': 1001}
        self.assertIsNone(w.material_release(child, {'out': parent}))
        held = dict(
            state='at_station',
            tag=1001,
            holder='BP02',
            vehicle='V1',
            observed=[],
            cleared_ns=200,
            grant='parent',
            map_id=2,
        )
        done = dict(parent, state='succeeded', complete_ns=202, custody=held)
        permit = w.material_release(child, {'out': done})
        self.assertEqual(permit['verified_ns'], 202)
        for delta in (
            dict(state='cancelled'),
            dict(complete_ns=199),
            dict(custody=dict(held, tag=1002)),
            dict(custody=dict(held, holder='V1')),
            dict(grant='stale'),
            dict(map_id=9),
        ):
            self.assertIsNone(w.material_release(child, {'out': dict(done, **delta)}), delta)
        w.workshop_stock = lambda: {'BP02': 1001, 'BP01': 999}
        self.assertIsNone(w.material_release(child, {'out': done}))
        proposed.update(release=permit, bins=[211, 212], rechecked_ns=214)
        child.update(
            leg=1, approach_receipt=dict(grant='child', vehicle='V2', station='BS002', released_ns=220)
        )
        w.check_material_stage(child, 'V2')
        for delta in (
            dict(bins=[]),
            dict(rechecked_ns=201),
            dict(rechecked_ns=221),
            dict(release=dict(permit, station='BP01')),
            dict(release=dict(permit, tag=999)),
        ):
            with self.assertRaises(ValueError):
                w.check_material_stage(dict(child, material_stage=dict(proposed, **delta)), 'V2')

    def test_pre_pickup_transfer_needs_real_failure_empty_queue_and_original_stock(self):
        from types import SimpleNamespace
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.lab, s.mid, s.cfg = True, 2, dict(zoning=self.plan)
        spec = dict(pickup='BP09', target='BP10', exit='BW05')
        j = dict(
            kind='transport',
            map_id=2,
            vehicle='V1',
            spec=spec,
            stock_moves=[['BP09', 'BP10', 1005]],
            leg=0,
            dock_order=dict(goals=['BP09', 'BP10', 'BW05'], phases=['pickup', 'dropoff', 'exit']),
            dock_steps=[dict(stage='approach', motion='approach')],
            segments=[
                dict(source_id=a, id=b, task_id=str(i))
                for i, (a, b) in enumerate([('A1', 'BS001'), ('BS001', 'BL0'), ('BL0', 'B0')])
            ],
        )
        failed = [4, 5, 6]
        self.assertTrue(s.failed_empty_approach(j, failed))
        for states in ([2, 1, 1], [4, 4, 4], [4, 6, 6], [4, 5, 1], [4, 5, 5], [], [5, 6]):
            self.assertFalse(s.failed_empty_approach(j, states))
        for changed in (
            dict(leg=1),
            dict(spec=dict(spec, robot='V1')),
            dict(stock_moves=[['BP03', 'BP10', 1002]]),
            dict(dock_steps=[dict(stage='pickup', motion='ingress')]),
            dict(approach_receipt={'station': 'B0'}),
            dict(custody={'state': 'aboard'}),
            dict(dependency={'grant': 'other'}),
            dict(rotation_id='cycle'),
            dict(segments=[j['segments'][0], dict(j['segments'][1], operation='ForkLoad'), j['segments'][2]]),
        ):
            self.assertFalse(s.failed_empty_approach(dict(j, **changed), failed))
        s.lab = False
        self.assertFalse(s.failed_empty_approach(j, failed))
        s.lab = True
        station = 'BS001'
        stock = {'BP09': 1005}
        reports = {
            1004: dict(current_station=station),
            1028: dict(fork_pressure_actual=0.0),
            1015: dict(rfids=[]),
        }
        p = dict(current_station=station, fork=reports[1028])
        u = SimpleNamespace(
            name='V1',
            guard=lambda **k: None,
            observe=lambda: p,
            wire=SimpleNamespace(call=reports.__getitem__),
        )
        s.verify_map = lambda *a: None
        s.verify_roads = lambda u: None
        s.at = lambda data, k: data['current_station'] == k
        s.check_intent = lambda *args: None
        s.workshop_stock = lambda: dict(stock)
        s.bin_state = lambda u, k, filled: 188 if filled else 199
        s.read_segments = lambda *a: failed
        for msg, key, bad in (
            (1015, 'rfids', [1005]),
            (1028, 'fork_pressure_actual', 8.0),
            (1004, 'current_station', 'BS002'),
            (1028, 'fork_pressure_actual', False),
        ):
            with self.subTest(msg=msg):
                old = reports[msg][key]
                reports[msg][key] = bad
                with self.assertRaises(ValueError):
                    s.retire_approach(j, u, p, failed, station)
                reports[msg][key] = old
                self.assertIn('dock_order', j)
        stock['BP10'] = 1006
        with self.assertRaises(ValueError):
            s.retire_approach(j, u, p, failed, station)
        del stock['BP10']
        proof = s.retire_approach(j, u, p, failed, station)
        self.assertEqual(
            (proof['failed'], proof['tag'], proof['source_bin'], proof['target_bin']), ('1', 1005, 188, 199)
        )
        self.assertEqual(j['goals'], ['BP09', 'BP10', 'BW05'])
        self.assertNotIn('dock_steps', j)

    def test_store_access_only_vacates_the_actual_idle_blocker(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=[])
        s.barrier_cells, s.busy, s.cases, s.cycle_next, s.reservations, s.controls = (
            set(),
            set(),
            {},
            {},
            {},
            dict(zones={}),
        )
        s.run_id = 'run'
        s.performance = {'V71': dict(empty_speed_mps=1.8), 'V72': dict(empty_speed_mps=1.8)}
        s.qualified = lambda *args: None
        s.dock_capable = lambda *args: True
        s.supports = lambda *args: True
        idle = {
            'V71': dict(current_station='GIN', battery_level=0.7),
            'V72': dict(current_station='A72', battery_level=0.7),
        }
        areas = {n: s.roads().stop_cells(d['current_station']) for n, d in idle.items()}
        request = dict(
            id='door', spec=dict(robot='V72', target='GOUT'), kind='move', state='queued', goals=['GOUT']
        )
        s.conflicts = {'door': dict(candidate='V72', blockers=['V77'], detected_ns=1)}
        s.latest_obstructions = {'door': ['V71']}
        issued = []
        s.submit = lambda requests, *args, **kw: issued.extend(requests)
        self.assertFalse(s.vacate_idle([request], {'V72': idle['V72']}, areas))
        self.assertFalse(
            s.vacate_idle(
                [request, dict(id='next', spec=dict(robot='V71', target='A71'), state='queued')], idle, areas
            )
        )
        self.assertFalse(
            s.vacate_idle([dict(request, spec=dict(robot='V72', target='GW01'), goals=['GW01'])], idle, areas)
        )
        idle['V72']['battery_level'] = 0.2
        self.assertFalse(s.vacate_idle([request], idle, areas))
        idle['V72']['battery_level'] = 0.7
        self.assertFalse(issued)
        self.assertEqual(len(s.vacate_idle([request], idle, areas)), 1)
        self.assertEqual((issued[0]['robot'], issued[0]['target']), ('V71', 'A71'))
        plan = next(iter(s.cases.values()))['plan'][0]
        self.assertEqual((plan['start'], plan['edges'][0]), ('GIN', ('GIN', 'G0')))

    def test_held_order_clears_only_its_confirmed_idle_destination(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['BW01'])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'trial'
        s.performance = {'V10': dict(empty_speed_mps=1.8)}
        s.conflicts, s.gate_conflicts, s.deferred_conflicts, s.latest_obstructions = {}, {}, {}, {}
        s.supports = lambda *args: True
        idle = {'V10': dict(current_station='BW01', battery_level=0.75)}
        areas = {'V10': s.roads().stop_cells('BW01'), 'V9': s.roads().stop_cells('BS009')}
        row = dict(
            id='peak-V9',
            spec=dict(robot='V9', target='BW01'),
            kind='move',
            state='holding',
            vehicle='V9',
            map_id=2,
            gate='BS009',
            grant='original',
            stopped_ns=6,
            leg=0,
            goals=['BS009'],
            progress=[4],
            segments=[dict(task_id='v9', id='BS009')],
        )
        edges = s.route('BS009', ['BW01'])[0][0]
        for other in (dict(state='executing'), dict(map_id=1), dict(rotation_id='ring'), dict(progress=[3])):
            self.assertIsNone(s.gate_idle_risk(dict(row, **other), ['V10'], edges, idle))
        self.assertIsNone(s.gate_idle_risk(row, ['V10', 'V8'], edges, idle))
        self.assertIsNone(s.gate_idle_risk(row, ['V10'], edges, {}))
        self.assertIsNone(s.gate_idle_risk(row, ['V10'], edges, {'V10': dict(current_station='BW02')}))
        risk = s.gate_idle_risk(row, ['V10'], edges, idle)
        self.assertEqual(risk, s.gate_idle_risk(row, ['V10'], edges, idle))
        self.assertEqual(len(s.deferred_conflicts), 1)
        issued = []
        s.submit = lambda orders, *args, **kwargs: issued.extend(orders)
        waits = {'V9': dict(blockers=['V10'], job=row['id'], gate_risk=risk)}
        self.assertFalse(s.vacate_idle([row], idle, areas))
        self.assertFalse(s.vacate_idle([dict(row, grant='stale')], idle, areas, waits))
        self.assertFalse(s.vacate_idle([dict(row, gate='BS008')], idle, areas, waits))
        self.assertFalse(s.vacate_idle([row], idle, dict(areas, V8=s.roads().stop_cells('BS011')), waits))
        booked = dict(id='pinned', state='queued', kind='move', spec=dict(robot='V10', target='BW02'))
        self.assertFalse(s.vacate_idle([row, booked], idle, areas, waits))
        self.assertFalse(issued)
        self.assertEqual(len(s.vacate_idle([row], idle, areas, waits)), 1)
        self.assertFalse(s.vacate_idle([row], idle, areas, waits))
        self.assertEqual([(o['robot'], o['target']) for o in issued], [('V10', 'A10')])
        case = next(iter(s.cases.values()))
        self.assertEqual([case['cause'], case['first_ns']], [row['id'], risk['detected_ns']])

    def test_driveway_advance_and_recovery_keep_the_original_grant(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['GW05'], holding_stations=['GS101', 'GS102'])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'test'
        s.performance = {'V81': dict(empty_speed_mps=1.8)}
        s.conflicts, s.gate_conflicts, s.deferred_conflicts = {}, {}, {}
        s.supports = lambda *args: True
        idle = {'V81': dict(current_station='GW05', battery_level=0.95)}
        row = dict(
            id='wait',
            kind='move',
            state='holding',
            vehicle='V82',
            spec=dict(target='GW05'),
            map_id=2,
            gate='GS101',
            grant='original',
            stopped_ns=4,
            leg=1,
            goals=['GS102', 'GS101'],
            segments=[dict(task_id='now', source_id='GS102', id='GS101')],
            progress=[4],
            completed_legs=[[dict(task_id='previous')]],
            advances=[dict(from_gate='GS102', gate='GS101', map_id=2, grant='original', ids=['previous'])],
        )
        stops = s.safe_approach_stops(row, ['V81'], ['GS101', 'GS102'])
        self.assertEqual(set(stops), {'GS102'})
        areas = {'V81': s.roads().stop_cells('GW05'), 'V82': s.roads().stop_cells('GS101')}
        seq = s.route('GS101', ['GW05'])[0][0]
        risk = s.gate_idle_risk(row, ['V81'], seq, idle)
        (legs, claim, node), cost = s.withdraw_gate(row, risk, areas, idle)
        self.assertEqual(legs, [[('GS101', 'GS102')]])
        self.assertEqual(node, 'GS102')
        self.assertGreater(cost, s.route('GS102', ['GW05'])[2])
        self.assertEqual(claim, s.roads().cells('GS101', 'GS102'))
        self.assertIsNone(s.withdraw_gate(row, risk, dict(areas, V83=s.roads().stop_cells(node)), idle))
        self.assertIsNone(s.withdraw_gate(row, risk, dict(areas, V83=s.roads().stop_cells('GL1')), idle))
        self.assertIsNone(
            s.withdraw_gate(row, risk, areas, {'V81': dict(current_station='GW05', battery_level=0.2)})
        )
        for delta in (
            dict(map_id=1),
            dict(progress=[3]),
            dict(kind='transport'),
            dict(grant='old'),
            dict(completed_legs=[[dict(task_id='wrong')]]),
            dict(dependency={'id': 'next'}),
            dict(advances=[dict(row['advances'][0], withdraw_for='V81')]),
            dict(segments=[dict(row['segments'][0], operation='ForkLoad')]),
        ):
            self.assertIsNone(s.withdraw_gate(dict(row, **delta), risk, areas, idle), delta)
        self.assertEqual(row['grant'], 'original')
        self.assertEqual(row['spec']['target'], 'GW05')

    def test_stationary_gate_release_requires_strictly_bound_sensor_proof(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['GW01'], holding_stations=['GS007', 'GS008', 'GS009'])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'run'
        s.supports = lambda *args: True
        s.performance = {'V78': {}}
        s.conflicts, s.gate_conflicts, s.deferred_conflicts = {}, {}, {}
        roads = s.roads()
        xy = list(roads.stations['GS009'])
        commands = [
            dict(source_id='GS007', id='GS008', task_id='a'),
            dict(source_id='GS008', id='GS009', task_id='b'),
        ]
        path = [(v['source_id'], v['id']) for v in commands]
        receipt = dict(
            vehicle='V77',
            station='GS009',
            grant='g1',
            map_id=2,
            leg=1,
            ids=['a', 'b'],
            ns=37,
            run='run',
            observed='pushed',
            position=xy,
            pushed=xy,
        )
        job = dict(
            id='peak-V77',
            kind='move',
            state='holding',
            spec=dict(target='GW01', robot='V77'),
            vehicle='V77',
            start='A77',
            leg=1,
            map_id=2,
            legs=[[('A77', 'GS007')], path],
            goals=['GS007', 'GS009'],
            gate='GS009',
            grant='g1',
            segments=commands,
            progress=[4, 4],
            stopped_ns=18,
            completed_legs=[[dict(task_id='original')]],
            advances=[dict(gate='GS009', from_gate='GS007', grant='g1', map_id=2, ids=['original'])],
        )
        self.assertTrue(s.ordinary_stop(job))
        owner = roads.stop_cells('GS007')
        self.assertFalse(owner.isdisjoint(roads.held(job)))
        job['gate_receipt'] = receipt
        self.assertEqual(roads.held(job), roads.stop_cells('GS009'))
        self.assertTrue(owner.isdisjoint(roads.held(job)))
        self.assertFalse(owner.isdisjoint(roads.held(dict(job, state='executing'))))
        for delta in (
            dict(grant='forged'),
            dict(station='GS008'),
            dict(leg=0),
            dict(map_id=9),
            dict(ids=['a']),
            dict(observed=None),
            dict(position=[xy[0] + 1, xy[1]]),
            dict(pushed=[float('nan'), xy[1]]),
        ):
            with self.assertRaises(ValueError):
                roads.held(dict(job, gate_receipt=dict(receipt, **delta)))
        with self.assertRaises(ValueError):
            roads.held(dict(job, progress=[4, 2]))
        allowed = s.safe_approach_stops(job, ['V78'], s.cfg['holding_stations'])
        self.assertEqual(set(allowed), {'GS007'})
        idle = {'V78': dict(current_station='GW01', battery_level=0.9)}
        seq = s.route('GS009', ['GW01'])[0][0]
        risk = s.gate_idle_risk(job, ['V78'], seq, idle)
        areas = {'V78': roads.stop_cells('GW01'), 'V77': roads.held(job)}
        plan, cost = s.withdraw_gate(job, risk, areas, idle)
        self.assertEqual(plan[0], [[('GS009', 'GS008'), ('GS008', 'GS007')]])
        self.assertGreater(cost, s.route('GS007', ['GW01'])[2])
        self.assertIsNone(s.withdraw_gate(job, risk, dict(areas, V80=roads.stop_cells('GS008')), idle))
        for change in (dict(progress=[4, 6]), dict(segments=[dict(commands[0], id='GS010'), commands[1]])):
            self.assertIsNone(s.withdraw_gate(dict(job, **change), risk, areas, idle))

    def test_active_store_preserves_exit_and_only_allows_own_stall_approach(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, holding_stations=['GS001', 'GS002', 'GS003'], yield_stations=[])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'door'
        s.performance = {'V71': {}}
        s.conflicts, s.gate_conflicts, s.deferred_conflicts = {}, {}, {}
        s.supports = lambda *args: True
        lead = dict(
            id='a',
            vehicle='V71',
            state='standby',
            kind='standby',
            map_id=2,
            parked_at=10,
            grant='prior',
            spec=dict(target='GIN'),
        )
        s.pending_release = {'V71': lead}
        req = dict(id='b', kind='move', state='queued', spec=dict(target='GOUT'))
        units = {'V71': s.roads().stop_cells('GIN'), 'V72': s.roads().stop_cells('A72')}
        route = s.route('A72', ['GOUT'])[0][0]
        path, mask, proof = s.approach_store(req, 'V72', route, ['V71'], units)
        self.assertEqual(path, [[('A72', 'GS002')]])
        self.assertTrue(mask.isdisjoint(s.route('GIN', ['A71'])[1]))
        self.assertFalse(s.approach_store(req, 'V73', route, ['V71'], units))
        self.assertFalse(s.approach_store(req, 'V72', route, ['V71', 'V31'], units))
        for station in ('GS001', 'GS002'):
            blocked = dict(units, V73=s.roads().stop_cells(station))
            self.assertFalse(s.approach_store(req, 'V72', route, ['V71'], blocked))
        for delta in (dict(state='unknown'), dict(grant=None), dict(map_id=1), dict(parked_at=None)):
            s.pending_release = {'V71': dict(lead, **delta)}
            self.assertFalse(s.approach_store(req, 'V72', route, ['V71'], units))
        s.pending_release = {'V71': lead}
        held = dict(
            req,
            vehicle='V72',
            state='holding',
            gate='GS002',
            stopped_ns=40,
            map_id=2,
            store_approach=proof,
            goals=['GS002'],
            grant='next',
            segments=[dict(task_id='a1', id='GS002')],
            progress=[4],
        )
        self.assertFalse(s.gate_idle_risk(held, ['V71'], route[1:], {}))
        still = {'V71': dict(current_station='GIN', battery_level=0.86)}
        self.assertFalse(s.gate_idle_risk(dict(held, store_approach=None), ['V71'], route[1:], still))
        risk = s.gate_idle_risk(held, ['V71'], route[1:], still)
        self.assertEqual(risk['store'], 'GIN')
        waits = {'V72': dict(job='b', blockers=['V71'], gate_risk=risk)}
        s.submit = lambda *args, **kw: None
        units['V72'] = s.roads().stop_cells('GS002')
        self.assertFalse(s.vacate_idle([held], {}, units, waits))
        self.assertEqual(len(s.vacate_idle([held], still, units, waits)), 1)
        self.assertEqual(next(iter(s.cases.values()))['plan'][0]['target'], 'A71')

    def test_equivalent_return_enables_independent_wait_and_ready_exit_wins(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_policy import checked_policy

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, holding_stations=['GS001', 'GS002', 'GF1'], yield_stations=['GW04'])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'turn'
        s.performance = {'V71': {}}
        s.policy = checked_policy({'mode': 'adaptive'})
        s.conflicts, s.gate_conflicts, s.deferred_conflicts = {}, {}, {}
        s.supports = lambda *args: True
        lead = dict(
            id='one',
            kind='move',
            vehicle='V71',
            grant='lead',
            map_id=2,
            spec=dict(target='GW04'),
            selection=dict(chosen=dict(predicted_soc=0.82)),
        )
        s.pending_release = {'V71': lead}
        job = dict(id='two', kind='move', state='queued', spec=dict(target='GW04'), priority=0, created=0)
        path = s.route('A72', ['GW04'])[0][0]
        areas = {'V71': s.route('A71', ['GW04'])[1], 'V72': s.roads().stop_cells('A72')}
        safe = s.safe_approach_stops(job, ['V71'], s.cfg['holding_stations'])
        self.assertNotIn('GS002', safe)
        # The unadjusted route uses GS002 and must still be rejected. The
        # admitted first car took the equal-length option through GEXT.
        self.assertFalse(s.alternate_return(job, 'V72', path, areas, ['V71']))
        legal = ['A71', 'GS001', 'GL0', 'GEXT', 'GF0', 'GW04']
        areas['V71'] = s.route_area([list(zip(legal, legal[1:]))])
        legs, mask, proof = s.alternate_return(job, 'V72', path, areas, ['V71'])
        self.assertEqual(legs, [[('A72', 'GS002')]])
        self.assertIn(('GF0', 'GEXT'), proof['edges'])
        self.assertTrue(s.route_area([proof['edges']]).isdisjoint(mask))
        self.assertFalse(
            s.alternate_return(job, 'V72', path, dict(areas, V79=s.roads().stop_cells('GEXT')), ['V71'])
        )
        lead['selection']['chosen']['predicted_soc'] = 0.20
        self.assertFalse(s.alternate_return(job, 'V72', path, areas, ['V71']))
        lead['selection']['chosen']['predicted_soc'] = 0.82
        row = dict(
            job,
            vehicle='V72',
            state='holding',
            gate='GS002',
            progress=[4],
            segments=[dict(task_id='g', id='GS002')],
            goals=['GS002'],
            grant='follow',
            map_id=2,
            gate_receipt=dict(run='turn'),
            stopped_ns=50,
            received_ns=1,
        )
        idle = {'V71': dict(current_station='GW04', battery_level=0.8)}
        settled = {'V71': s.roads().stop_cells('GW04'), 'V72': s.roads().stop_cells('GS002')}
        placed = []
        s.submit = lambda orders, *args, **kwargs: placed.extend(orders)
        self.assertFalse(s.prepare_gate_vacancies([dict(row, gate_receipt=dict(run='old'))], idle, settled))
        self.assertFalse(s.prepare_gate_vacancies([row], {}, settled))
        self.assertFalse(placed)
        self.assertEqual(len(s.prepare_gate_vacancies([row], idle, settled)), 1)
        self.assertEqual([(o['robot'], o['target']) for o in placed], [('V71', 'A71')])
        first = next(iter(s.cases.values()))
        self.assertTrue(s.blocking('V73', s.roads().stop_cells('GEXT'), settled))
        self.assertEqual(first['plan'][0]['edges'], proof['edges'])

    def test_vacate_bay_with_stopped_neighbour_still_in_approach(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['BW06'])
        s.busy, s.barrier_cells, s.cases, s.cycle_next, s.reservations = set(), set(), {}, {}, {}
        s.controls, s.run_id = dict(zones={}), 'turn'
        s.performance = {'V11': dict(empty_speed_mps=1.8)}
        s.conflicts, s.gate_conflicts, s.deferred_conflicts, s.latest_obstructions = {}, {}, {}, {}
        from field.robokit_policy import checked_policy
        s.policy = checked_policy({'mode': 'adaptive'})
        s.supports = lambda *args: True
        idle = {'V11': dict(current_station='BW06', battery_level=0.75)}
        where = {'V11': 'BW06', 'V3': 'BS002', 'V12': 'BS102', 'V4': 'BS004'}
        areas = {n: s.roads().stop_cells(z) for n, z in where.items()}
        request = dict(
            id='peak-V12', spec=dict(robot='V12', target='BW06'), kind='move', state='holding',
            vehicle='V12', map_id=2, gate='BS102', grant='original', stopped_ns=6, received_ns=1,
            created=1, priority=0, leg=0, goals=['BS102'], progress=[4],
            segments=[dict(task_id='v12', id='BS102')],
            gate_receipt=dict(run='turn'),
        )
        parked = dict(state='holding', map_id=2, vehicle='V3', gate_receipt=dict(run='turn'))
        s.pending_release = {'V3': parked, 'V12': request}
        orders = []
        s.submit = lambda items, *args, **kw: orders.extend(items)
        approach = s.route('BS102', ['BW06'])[1]
        self.assertEqual(s.blocking('V12', approach, areas), ['V11', 'V3'])
        for delta in [dict(state='unknown'), dict(gate_receipt=dict(run='old')), dict(map_id=1)]:
            s.pending_release['V3'] = dict(parked, **delta)
            self.assertFalse(s.prepare_gate_vacancies([request], idle, areas))
            self.assertEqual(len(s.deferred_conflicts), 1)
            self.assertFalse(orders)
        detected = next(iter(s.deferred_conflicts.values()))['detected_ns']
        s.pending_release['V3'] = parked
        blocked = dict(areas, V25=s.roads().stop_cells('BS101'))
        s.pending_release['V25'] = dict(parked, vehicle='V25')
        self.assertFalse(s.prepare_gate_vacancies([request], idle, blocked))
        self.assertFalse(orders)
        first = next(iter(s.deferred_conflicts.values()))
        self.assertEqual(first['blockers'], ['V11'])
        self.assertIn('V3', first['approach_blockers'])
        self.assertEqual(len(s.prepare_gate_vacancies([request], idle, areas)), 1)
        case = next(iter(s.cases.values()))
        self.assertEqual(case['first_ns'], first['detected_ns'])
        self.assertEqual(case['first_ns'], detected)
        self.assertEqual([(o['robot'], o['target']) for o in orders], [('V11', 'A11')])
        self.assertTrue(s.reservations[case['id']].isdisjoint(areas['V3']))
        self.assertIn('V3', s.blocking('V12', approach, areas))
        self.assertEqual(request['state'], 'holding')

        # V4 is still on BS003 to BS002 at the instant V11 parks.
        # No part of that in-flight grant can be retired for this move.
        s.cases.clear()
        s.cycle_next.clear()
        s.reservations.clear()
        s.gate_conflicts.clear()
        orders.clear()
        s.cfg['holding_stations'] = ['BS002']
        edge = ('BS003', 'BS002')
        frame = dict(vehicle='V4', grant='next', leg=0, task_id='move', reply_ns=100)
        inbound = dict(
            kind='move',
            state='executing',
            map_id=2,
            grant='next',
            vehicle='V4',
            leg=0,
            gate='BS002',
            goals=['BS002'],
            legs=[[edge]],
            progress=[2],
            wire_sends=[frame],
            segments=[dict(source_id='BS003', id='BS002', task_id='move')],
        )
        running = dict(areas, V4=s.roads().cells(*edge))
        running.pop('V3')
        for delta in (dict(reply_ns=None), dict(grant='old'), dict(leg=1), dict(task_id='other')):
            s.pending_release['V4'] = dict(inbound, wire_sends=[dict(frame, **delta)])
            self.assertFalse(s.prepare_gate_vacancies([request], idle, running))
        s.pending_release['V4'] = inbound
        self.assertFalse(s.verified_aisle_neighbour('V4', dict(running, V4=s.roads().stop_cells('BS002'))))
        self.assertTrue(s.verified_aisle_neighbour('V4', running))
        self.assertEqual(len(s.prepare_gate_vacancies([request], idle, running)), 1)
        self.assertEqual([o['robot'] for o in orders], ['V11'])
        self.assertTrue(next(iter(s.reservations.values())).isdisjoint(running['V4']))
        self.assertEqual(inbound['state'], 'executing')
        self.assertEqual(request['state'], 'holding')

    def test_secondary_advance_must_leave_adjacent_queue_a_return_window(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        stops = [k for k, (_, r) in self.plan['stations'].items() if r == 'stop']
        s.cfg = dict(zoning=self.plan, holding_stations=stops, yield_stations=['BW06'])
        s.barrier_cells, s.reservations, s.controls = set(), {}, dict(zones={})
        lead = dict(
            kind='move', vehicle='V12', state='executing', goals=['BS002', 'BW06'], spec=dict(target='BW06')
        )
        waiter = dict(
            kind='move',
            vehicle='V13',
            state='holding',
            leg=0,
            start='A13',
            gate='BS103',
            goals=['BS103'],
            spec=dict(target='BW06'),
        )
        s.pending_release = {'V12': lead}
        areas = {'V12': s.route('BS002', ['BW06'])[1], 'V13': s.roads().stop_cells('BS103')}
        edges = s.route('BS103', ['BW06'])[0][0]
        old = s.roads().approach(edges, s.safe_approach_stops(waiter, ['V12'], stops), areas, 'V13')
        self.assertIsNotNone(old)
        self.assertFalse(old[1].isdisjoint(s.route('BW06', ['A12'])[1]))
        self.assertIsNone(s.next_clear_window(waiter, edges, areas, ['V12'], {'V12'}))
        s.pending_release = {'V12': dict(lead, spec=dict(target='A12'), goals=['A12'], yield_order='turn')}
        self.assertIsNotNone(s.next_clear_window(waiter, edges, areas, ['V12'], {'V12'}))

    def test_do_not_advance_two_trucks_into_opposing_stops(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        stops = [k for k, (_, r) in self.plan['stations'].items() if r == 'stop']
        s.cfg = dict(zoning=self.plan, holding_stations=stops, yield_stations=['BW05', 'BW07'])
        s.barrier_cells, s.reservations, s.controls = set(), {}, dict(zones={})
        front = dict(
            kind='move',
            vehicle='V21',
            state='executing',
            grant='incoming',
            map_id=2,
            gate='BS003',
            goals=['BS201', 'BS001', 'BS003'],
            spec=dict(target='BW07'),
        )
        cross = dict(
            kind='move',
            vehicle='V5',
            state='holding',
            grant='next',
            map_id=2,
            leg=0,
            start='A5',
            gate='BS005',
            goals=['BS005'],
            spec=dict(target='BW05'),
        )
        s.pending_release = {'V21': front}
        areas = {'V21': s.path('BS001', 'BS003')[1], 'V5': s.roads().stop_cells('BS005')}
        edges = s.route('BS005', ['BW05'])[0][0]
        original = s.roads().approach(edges, stops, areas, 'V5')
        self.assertEqual(original[0][0][-1][1], 'BS004')
        self.assertTrue(s.meeting_at_stop(cross, 'BS004', edges[1:], ['V21']))
        self.assertIsNone(s.next_clear_window(cross, edges, areas, ['V21'], {'V21'}))
        # Both heads now run toward BW05. An optional advance no longer
        # occupies an opposing continuation.
        s.pending_release['V21'] = dict(front, spec=dict(target='BW05'))
        self.assertFalse(s.meeting_at_stop(cross, 'BS004', edges[1:], ['V21']))
        self.assertEqual(s.next_clear_window(cross, edges, areas, ['V21'], {'V21'})[2], 'BS004')
        self.assertEqual(areas['V21'], s.path('BS001', 'BS003')[1])

    def test_same_bay_predecessor_preserves_its_aisle_even_before_the_final_leg(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures, s.run_id = {}, [], 'trial'
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        stops = [k for k, (_, r) in self.plan['stations'].items() if r == 'stop']
        s.cfg = dict(zoning=self.plan, holding_stations=stops, yield_stations=['BW06', 'BW07'])
        s.barrier_cells, s.reservations, s.controls, s.cycle_next = set(), {}, dict(zones={}), {}
        front = dict(
            kind='move',
            vehicle='V21',
            state='executing',
            grant='first',
            map_id=2,
            gate='BS003',
            goals=['BS201', 'BS001', 'BS003'],
            spec=dict(target='BW07'),
        )
        second = dict(
            id='second',
            kind='move',
            vehicle='V22',
            state='holding',
            grant='next',
            map_id=2,
            leg=0,
            start='A22',
            gate='BS202',
            goals=['BS202'],
            spec=dict(target='BW07'),
            gate_receipt=dict(run='trial'),
        )
        crossing = dict(
            kind='move', vehicle='V12', state='executing', goals=['BS002'], spec=dict(target='BW06')
        )
        s.pending_release = {'V21': front, 'V12': crossing, 'V22': second}
        areas = {
            'V21': s.route('BS001', ['BS003'])[1],
            'V12': s.route('BS101', ['BS002'])[1],
            'V22': s.roads().stop_cells('BS202'),
        }
        # A different line can be the only physical blocker at this instant.
        # The permitted prefix must not strand the first user in BW07.
        edges = s.route('BS202', ['BW07'])[0][0]
        prev = s.bay_predecessors([front, second, crossing], [second])
        self.assertEqual(prev, {'V22': ('V21',)})
        self.assertNotIn('BS201', s.safe_approach_stops(second, prev['V22'], stops))
        self.assertIn('BS201', s.safe_approach_stops(second, ['V12'], stops))
        before = s.next_clear_window(second, edges, areas, ['V12'], {'V12'})
        self.assertEqual(before[2], 'BS201')
        self.assertFalse(before[1].isdisjoint(s.path('BW07', 'A21')[1]))
        self.assertIsNone(s.next_clear_window(second, edges, areas, ['V12'], {'V12'}, prev['V22']))
        prior = dict(front, state='holding', gate_receipt=dict(run='trial'))
        self.assertEqual(s.bay_predecessors([prior, second], [prior, second])['V22'], ('V21',))
        self.assertEqual(s.bay_predecessors([prior, second], [second, prior])['V21'], ('V22',))
        self.assertEqual(s.contested_bays([prior, second]), {'BW07'})
        self.assertFalse(s.contested_bays([second]))
        self.assertFalse(s.bay_predecessors([dict(front, map_id=1), second], [second])['V22'])
        self.assertEqual(second['gate'], 'BS202')

    def test_only_free_imminent_returns_have_precedence_over_gate(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['GW05', 'GW06'])
        s.barrier_cells, s.reservations, s.controls, s.cycle_next = set(), {}, dict(zones={}), {}
        s.supports = lambda *args: True
        s.performance = {'V84': {}}
        lead = dict(
            vehicle='V84',
            kind='move',
            state='executing',
            spec=dict(target='GW05'),
            goals=['GW05'],
            progress=[4, 4, 2, 1],
            selection=dict(chosen=dict(predicted_soc=0.76)),
        )
        wait = dict(kind='move', spec=dict(target='GW05'), state='holding')
        areas = {'V85': s.roads().stop_cells('GS105'), 'V94': s.roads().stop_cells('GS201')}
        prior = s.imminent_returns([lead, wait], [wait], areas)
        self.assertIn('V84', prior)
        self.assertFalse(prior['V84'].isdisjoint(s.route('GS201', ['GW06'])[1]))
        self.assertFalse(s.imminent_returns([lead], [], areas))
        self.assertFalse(s.imminent_returns([lead], [wait], dict(areas, V82=s.roads().stop_cells('GS102'))))
        # A longer active inbound segment must also have grant-bound wire evidence.
        current = dict(
            lead,
            leg=1,
            grant='live',
            map_id=2,
            progress=[2, 1, 1],
            segments=[
                dict(task_id='first', id='GF1'),
                dict(task_id='middle', id='GF2'),
                dict(task_id='bay', id='GW05'),
            ],
            wire_sends=[dict(vehicle='V84', grant='live', leg=1, task_id='first', reply_ns=10)],
        )
        self.assertIn('V84', s.imminent_returns([current], [wait], areas))
        early = dict(
            current,
            progress=[2, 1, 1, 1],
            segments=[
                dict(task_id='first', id='GF0'),
                dict(task_id='following', id='GF1'),
                *current['segments'][1:],
            ],
        )
        self.assertIn('V84', s.imminent_returns([early], [wait], areas))
        for change in (
            dict(wire_sends=[]),
            dict(grant='new'),
            dict(map_id=4),
            dict(next_job='carried'),
            dict(progress=[2, 4, 1]),
            dict(segments=[dict(task_id='first', id='GW05', operation='ForkLoad')]),
        ):
            self.assertFalse(s.imminent_returns([dict(current, **change)], [wait], areas), change)
        for delta in (
            dict(progress=[4, 2, 1, 1]),
            dict(state='paused'),
            dict(kind='standby'),
            dict(selection={}),
            dict(goals=['GS101']),
            dict(rotation_id='r'),
        ):
            self.assertFalse(s.imminent_returns([dict(lead, **delta)], [wait], areas), delta)

    def test_new_return_grant_protects_contested_exit_before_controller_feedback(self):
        """Reproduce the independent YW05 return and the YW06 final approach."""
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_policy import checked_policy

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['YW05','YW06'],
                     holding_stations=[k for k, (_, r) in self.plan['stations'].items() if r=='stop'])
        s.policy = checked_policy({'mode':'adaptive'})
        s.controls, s.cycle_next, s.barrier_cells = dict(zones={}), {'V53':'return'}, set()
        s.supports = lambda *args: True
        s.performance = {'V61':{},'V62':{}}
        s.run_id = 'live'
        lead = dict(id='in', vehicle='V61', kind='move', state='holding', leg=1, map_id=2, priority=0,
                    created=1, spec=dict(target='YW06'), grant='in-grant', start='A61',
                    gate='YS003', goals=['YS201','YS003'], gate_receipt=dict(run='live'), stopped_ns=1,
                    received_ns=1, selection=dict(chosen=dict(predicted_soc=.8)))
        next_one = dict(lead, id='next', vehicle='V62', leg=0, start='A62', gate='YS202',
                        goals=['YS202'], grant='next-grant', stopped_ns=2)
        legs, exit_53, _ = s.route('YW05',['A53'])
        clearing = dict(id='return', vehicle='V53', kind='move', spec=dict(target='A53'),
                        map_id=2, grant='return-grant', leg=0, goals=['A53'], legs=legs, yield_order='go-home',
                        segments=[dict(source_id=a,id=b,task_id=str(k)) for k,(a,b) in enumerate(legs[0])])
        s.cases = {'go-home':dict(members=['V53'],kind='idle_release',phase='rotating')}
        s.reservations = {'go-home':exit_53}
        areas = {'V53': exit_53, 'V61':s.roads().stop_cells('YS003'), 'V62':s.roads().stop_cells('YS202')}
        self.assertFalse(s.blocking('V61',s.path('YS003','YW06')[1],areas))
        self.assertEqual(s.blocking('V61',s.bay_exit(lead),areas),['V53'])
        s.confirm_gate = lambda *_: self.fail('the committed exit is not free yet')
        for state in ('sending','checking','executing'):
            with self.subTest(state=state):
                crossing = dict(clearing,state=state,progress=[])
                s.pending_release = {'V53':crossing,'V61':lead,'V62':next_one}
                s.waiting = {}
                s.admit_gates([crossing,lead,next_one],dict(areas),{}, {})
                self.assertIn('V53', s.waiting['in'])
                self.assertEqual(lead['gate'],'YS003')
        # No addition to moving or permission to approach through a pending send.
        self.assertFalse(s.next_clear_window(next_one,s.route('YS202',['YW06'])[0][0],areas,['V53'],set()))
        # Once V53 has actually returned, ordinary preflight is reachable.
        # No evidence from the pending send can authorize this by itself.
        checked = []
        class Recheck(Exception):
            pass
        def visit(row):
            checked.append(row['vehicle'])
            raise Recheck
        s.confirm_gate = visit
        s.cycle_next, s.reservations = {}, {}
        s.pending_release = {'V61':lead,'V62':next_one}
        areas['V53'] = s.roads().stop_cells('A53')
        with self.assertRaises(Recheck):
            s.admit_gates([lead,next_one],areas,{}, {})
        self.assertEqual(checked,['V61'])

    def test_final_clearance_precedes_even_short_crossing_advance(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_policy import checked_policy

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        stops = [k for k, (_, r) in self.plan['stations'].items() if r == 'stop']
        s.cfg = dict(zoning=self.plan, yield_stations=['BW05', 'BW06'], holding_stations=stops)
        s.policy = checked_policy({'mode': 'adaptive'})
        s.barrier_cells, s.reservations, s.controls, s.cycle_next = set(), {}, dict(zones={}), {}
        s.supports = lambda *args: True
        s.performance = {'V2': {}}
        s.run_id = 'live'
        lead = dict(
            id='lead',
            vehicle='V2',
            kind='move',
            state='executing',
            spec=dict(target='BW05'),
            goals=['BF1', 'BW05'],
            progress=[2, 1],
            selection=dict(chosen=dict(predicted_soc=0.8)),
        )
        crossing = dict(
            id='cross',
            vehicle='V11',
            kind='move',
            state='holding',
            leg=0,
            priority=0,
            created=1,
            spec=dict(target='BW06'),
            grant='w',
            start='A11',
            gate='BS101',
            goals=['BS101'],
            gate_receipt=dict(run='live'),
            stopped_ns=2,
            received_ns=1,
        )
        waiting = dict(
            crossing,
            id='next',
            vehicle='V3',
            start='A3',
            spec=dict(target='BW05'),
            gate='BS003',
            goals=['BS003'],
            grant='x',
            gate_receipt=dict(run='restore'),
        )
        s.pending_release = {'V2': lead}
        s.waiting = {}
        areas = {
            'V2': s.route('BF1', ['BW05'])[1],
            'V11': s.roads().stop_cells('BS101'),
            'V3': s.roads().stop_cells('BS003'),
        }
        route = s.route('BS101', ['BW06'])[0][0]
        ahead = s.next_clear_window(crossing, route, areas, ['V2'], {'V2'})
        self.assertIsNotNone(ahead)
        self.assertFalse(ahead[1].isdisjoint(s.route('BW05', ['A2'])[1]))
        s.confirm_gate = lambda *_: self.fail('the approach crosses the imminent exit')
        s.admit_gates([lead, crossing, waiting], areas, {}, {})
        self.assertIn('V2', s.waiting['cross'])
        self.assertEqual(crossing['gate'], 'BS101')

    def test_held_cycle_requires_a_complete_escape_and_signed_original_legs(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from types import SimpleNamespace

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        stops = [k for k, (_, r) in self.plan['stations'].items() if r == 'stop']
        s.cfg = dict(zoning=self.plan, yield_stations=['BW05', 'BW07'], holding_stations=stops)
        s.barrier_cells, s.reservations, s.controls, s.cycle_next = set(), {}, dict(zones={}), {}
        s.run_id = 'gate-cycle'
        s.busy, s.cases = set(), {}
        s.supports = lambda *args: True
        cars = {'V5': 'BS003', 'V22': 'BS002', 'V21': 'BW07'}
        areas = {k: s.roads().stop_cells(place) for k, place in cars.items()}
        idle = {'V21': dict(current_station='BW07', battery_level=0.8)}
        samples = {name: dict(current_station=place, battery_level=0.8) for name, place in cars.items()}
        s.units = {n: SimpleNamespace(observe=lambda n=n: samples[n]) for n in cars}
        s.performance = {n: {} for n in cars}
        rows = {}
        for name, goal in [('V5', 'BW05'), ('V22', 'BW07')]:
            place = cars[name]
            target = 'order-' + name
            rows[target] = dict(
                id=target,
                vehicle=name,
                state='holding',
                kind='move',
                grant='g-' + name,
                leg=0,
                gate=place,
                goals=[place],
                map_id=2,
                legs=[[('previous', place)]],
                progress=[4],
                segments=[dict(task_id='stopped-' + name, id=place)],
                gate_receipt=dict(run=s.run_id, ids=['stopped-' + name]),
                spec=dict(target=goal, robot=name),
            )
        case = dict(
            members=['V22', 'V5'],
            jobs={j['vehicle']: k for k, j in rows.items()},
            id='mutual',
            map_id=2,
            specs={k: dict(j['spec']) for k, j in rows.items()},
            first_ns=5,
        )
        # Match startup in the full fleet. Cold raster construction belongs to
        # map initialization, outside the live arbitration time limit.
        s.roads().prime()
        plan = s.gate_detour(case, rows, idle, areas)
        self.assertEqual(
            [(x['vehicle'], x['target']) for x in plan], [('V5', 'BW05'), ('V21', 'A21'), ('V22', 'BW07')]
        )
        self.assertAlmostEqual(plan[0]['distance'], 40.0)
        # A release in a separate aisle is not a global lock. The
        # reservation itself, even apart from the owner, cannot be crossed.
        s.cases['other'] = dict(
            id='other',
            kind='idle_release',
            map_id=2,
            members=['V52'],
            current_blocker='V52',
            jobs={'V52': 'return-52'},
            yield_job='return-52',
            phase='rotating',
        )
        s.cycle_next['V52'] = 'return-52'
        s.reservations['other'] = s.route('YW05', ['A52'])[1]
        peer = s.gate_detour(case, rows, idle, areas)
        self.assertEqual(peer, plan)
        self.assertTrue(s.route_area([q['edges'] for q in peer]).isdisjoint(s.reservations['other']))
        s.cases['other']['map_id'] = 1
        self.assertIsNone(s.gate_detour(case, rows, idle, areas))
        s.cases['other']['map_id'] = 2
        s.reservations['other'] = s.roads().stop_cells('BS004')
        self.assertFalse(s.gate_detour(case, rows, idle, areas))
        s.reservations['other'] = s.roads().stop_cells('BS201')
        self.assertFalse(s.gate_detour(case, rows, idle, areas))
        s.cases.clear()
        self.assertFalse(s.gate_detour(case, rows, idle, areas))
        s.reservations.clear()
        s.cycle_next.clear()
        self.assertFalse(s.gate_detour(case, rows, {}, areas))
        self.assertFalse(s.gate_detour(case, rows, idle, dict(areas, V4=s.roads().stop_cells('BS004'))))
        self.assertFalse(s.gate_detour(case, rows, idle, dict(areas, V2=s.roads().stop_cells('BS201'))))
        self.assertFalse(s.gate_detour(case, rows, {'V21': dict(idle['V21'], battery_level=0.2)}, areas))
        for delta in (
            dict(state='unknown'),
            dict(gate_receipt=dict(run='before')),
            dict(kind='transport'),
            dict(gate_detour={'case': 'before'}),
            dict(change=True),
            dict(map_id=1),
        ):
            changed = dict(rows)
            changed['order-V5'] = dict(rows['order-V5'], **delta)
            self.assertFalse(s.gate_detour(case, changed, idle, areas))
        verified = []
        s.check_intent = lambda row, k, commands: verified.append(row['id'])
        s.verify_fleet_control = lambda name, mask: self.assertFalse(s.blocking(name, mask, areas))
        s.confirm_gate = lambda row: samples[row['vehicle']]
        sent = []
        s.dispatch_leg = lambda row, unit: sent.append(
            (row['id'], row['grant'], row['leg'], row['goals'][-1])
        )
        self.assertTrue(s.dispatch_held_cycle(case, rows, idle, areas))
        self.assertEqual(set(verified), set(rows))
        self.assertEqual(sent, [('order-V5', 'g-V5', 1, 'BW05')])
        self.assertEqual(rows['order-V22']['leg'], 0)
        self.assertEqual(s.cases['mutual']['phase'], 'rotating')
        self.assertFalse(s.dispatch_held_cycle(case, rows, idle, areas))

    def test_projection_and_stock(self):
        w = WorkshopAccess()
        stock = dict(self.plan['initial_stock'])
        w.cfg = dict(zoning=self.plan)
        w.workshop_stock = lambda: dict(stock)
        w.waiting = {}
        first = dict(id='first', spec=dict(pickup='BP01', target='BP02'))
        second = dict(id='second', spec=dict(pickup='BP02', target='BP01'))
        w.bind_stock(first, [])
        with self.assertRaises(ValueError):
            w.bind_stock(dict(first, id='other'), [first])
        w.bind_stock(second, [first])
        self.assertEqual(second['stock_after'], ['first'])
        self.assertFalse(w.stock_available(second, {'first'}))
        self.assertFalse(w.stock_available(second, set()))
        stock['BP02'] = stock.pop('BP01')
        self.assertTrue(w.stock_available(second, set()))
        stock['BP02'] += 1
        self.assertFalse(w.stock_available(second, set()))

    def test_cycle_requires_actual_return_and_clearance(self):
        w = WorkshopAccess()
        stock = dict(self.plan['initial_stock'])
        w.cfg = dict(zoning=self.plan)
        w.workshop_stock = lambda: dict(stock)
        w.waiting = {}
        cycle = dict(id='loop', state='queued', spec=dict(pickup='BP01', target='BP02', work=dict(repeats=3)))
        back = dict(id='return', state='queued', spec=dict(pickup='BP02', target='BP01'))
        w.open_jobs = lambda: [cycle, back]
        w.bind_stock(cycle, [])
        self.assertTrue(w.stock_available(cycle, set()))
        with self.assertRaises(ValueError):
            w.bind_stock(back, [cycle])
        for n in (1, 2):
            cycle.update(rounds_done=n, state='executing')
            stock['BP02'] = stock.pop('BP01')
            self.assertFalse(w.stock_available(cycle, set()))
            with self.assertRaises(ValueError):
                w.bind_stock(back, [cycle])
            cycle.update(state='queued')
            with self.assertRaises(ValueError):
                w.bind_stock(dict(id='other', spec=dict(pickup='BP02', target='BP04')), [cycle])
            w.bind_stock(back, [cycle])
            self.assertEqual((back['refill_for'], back['refill_round']), ('loop', n))
            with self.assertRaises(ValueError):
                w.bind_stock(dict(back, id='duplicate'), [cycle, back])
            self.assertTrue(w.stock_available(back, {'loop'}))
            stock['BP01'] = stock.pop('BP02')
            self.assertFalse(w.stock_available(cycle, {'return'}))
            self.assertTrue(w.stock_available(cycle, set()))
            stock['BP01'] += 1
            self.assertFalse(w.stock_available(cycle, set()))
            stock['BP01'] -= 1

    def test_dock_bias_extremes_are_independent(self):
        import io
        import math
        from sim.robokit_alignment import deviations

        self.assertEqual(deviations(['V1=-2.5', 'V100=50']), {'V1': -0.0025, 'V100': 0.05})
        for bad in [['V1=1', 'V1=2'], ['V0=3'], ['V101=20'], ['V16=nan'], ['V2=150.01']]:
            with self.assertRaises(ValueError):
                deviations(bad)
        for nav, aligned, result in (
            (0.0, 0.0, 'loaded'),
            (0.040, -0.01, 'loaded'),
            (-0.041, 0.0, 'navigation-out-of-range'),
            (-0.016, 0.011, 'alignment-out-of-range'),
        ):
            with self.subTest(nav=nav, aligned=aligned):
                u = Controller(1, 2, 1.8)
                u.zone = 'B'
                u.kinematic = True
                u.maps['demo'] = self.shop.document()
                u.load_map('demo')
                u.navigation_error = nav
                u.alignment_error = aligned
                u.station = 'BT01'
                u.reloc_status = 1
                u.angle = u.angles[u.station]
                u.x, u.y = u.points[u.station]
                u.stock.add('BP01')
                u.motion_log = io.StringIO()
                move = dict(
                    id='BP01',
                    source_id='BT01',
                    task_id='step1',
                    operation='ForkLoad',
                    start_height=0.1,
                    end_height=0.3,
                    method='backward',
                    max_speed=0.28,
                    recognize=True,
                )
                self.assertEqual(u.enqueue([move]), {'ret_code': 0})
                for _ in range(1000):
                    u.advance(0.05)
                    if not u.queue:
                        break
                events = {x['event']: x for x in map(json.loads, u.motion_log.getvalue().splitlines())}
                self.assertIn(result, events)
                self.assertAlmostEqual(
                    math.dist(events['navigation-measured']['position'][:2], u.points['BP01']),
                    abs(nav),
                    places=4,
                )
                if result != 'navigation-out-of-range':
                    self.assertAlmostEqual(
                        math.dist(events['alignment-measured']['position'][:2], u.points['BP01']),
                        abs(aligned),
                        places=4,
                    )
                else:
                    self.assertNotIn('alignment-measured', events)
                success = result == 'loaded'
                self.assertEqual(len(u.operations), int(success))
                self.assertEqual(u.history, {'step1': 4 if success else 5})
                self.assertEqual(u.load, success)
                self.assertEqual('BP01' in u.stock, not success)
                if not success:
                    self.assertNotIn('lifting', events)
                    self.assertEqual(u.fork['fork_pressure_actual'], 0)

    def single_empty_return(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['BW07'])
        s.controls, s.barrier_cells = dict(zones={}), set()
        legs, entire, _ = s.route('BW07', ['A21'])
        edges = legs[0]
        parts = [dict(source_id=a, id=b, task_id=str(i)) for i, (a, b) in enumerate(edges)]
        req = dict(id='home', robot='V21', target='A21', priority=100)
        job = dict(
            id='home',
            kind='move',
            state='executing',
            start='BW07',
            vehicle='V21',
            spec=req,
            yield_order='turn',
            map_id=2,
            grant='go',
            legs=legs,
            leg=0,
            goals=['A21'],
            segments=parts,
            progress=[2] + [1] * (len(parts) - 1),
            wire_sends=[dict(leg=0, grant='go', vehicle='V21', task_id='0', reply_ns=3)],
        )
        case = dict(
            id='turn',
            kind='idle_release',
            map_id=2,
            phase='rotating',
            members=['V21'],
            current_blocker='V21',
            sequence=['home'],
            jobs={'V21': 'home'},
            specs={'home': req},
            yield_job='home',
            yield_jobs=['home'],
            plan=[dict(vehicle='V21', start='BW07', target='A21', edges=[list(e) for e in edges])],
        )
        s.cases = {'turn': case}
        s.check_intent = lambda *_: None
        s.check_cases([job])
        self.assertTrue(s.single_return(job))
        self.assertEqual(s.reservations['turn'], entire)
        state = [4] * 4 + [2] + [1] * (len(parts) - 5)
        x, y = s.roads().stations[edges[4][0]]
        pose = dict(
            x=x, y=y, angle=0.0, confidence=1.0, create_on='push', fork=dict(fork_pressure_actual=0.0)
        )
        return s, job, case, entire, state, pose

    def confirmed_departure(self):
        from types import SimpleNamespace

        s, job, case, entire, state, p = self.single_empty_return()
        s.run_id = 'run-a'
        s.stops = {}
        s.verify_map = lambda *_: None
        s.dock_timeout = lambda _: False
        s.save = lambda j, phase, **fields: j.update(state=phase, **fields)
        seen = []
        s.verify_active = lambda unit: seen.append('map')
        p.update(current_lock='mine', task_status_list=[
            dict(task_id=v['task_id'], status=k) for v, k in zip(job['segments'], state)
        ])
        def query(op, *_):
            seen.append(op)
            return {1110:p, 1060:'mine', 1028:p['fork'], 1004:p}[op]
        unit = SimpleNamespace(name='V21', observe=lambda: p, owned=lambda lock: lock=='mine',
                               wire=SimpleNamespace(call=query))
        job['state'] = 'unknown'
        s.reconcile(job, unit)
        self.assertEqual(job['state'], 'executing')
        self.assertEqual(job['progress'], state)
        self.assertEqual(seen, [1110, 1110])
        self.assertNotIn('rearmost',job)
        self.assertEqual(s.roads().held(job), entire)
        return s, job, case, unit, state, p, seen

    def test_recovered_single_return_needs_fresh_push_and_second_query_pair(self):
        s, job, _, unit, state, p, seen = self.confirmed_departure()
        self.assertIn('vacancy_probe', job)
        s.reconcile(job, unit)
        self.assertEqual(seen, [1110, 1110])
        self.assertNotIn('rearmost', job)
        p.update(create_on='new-push')
        s.reconcile(job, unit)
        self.assertEqual(seen, [1110, 1110, 1110, 1110, 1060, 'map', 1028, 1004])
        proof, = job['road_releases']
        self.assertEqual(proof['rechecked_from']['states'], state)
        self.assertEqual(proof['rechecked_from']['push'],'push')
        self.assertEqual((proof['push'],proof['count'],proof['buffer']),('new-push',3,'3'))
        self.assertNotIn('vacancy_probe',job)
        self.assertEqual(s.roads().held(job), s.route_area([job['legs'][0][3:]]))
        p.update(create_on='later')
        s.reconcile(job, unit)
        self.assertEqual(len(seen), 8)
        self.assertEqual(len(job['road_releases']), 1)

    def test_recheck_never_reuses_old_authority_or_shrinks_an_unverified_tail(self):
        import copy
        s, job, case, unit, state, p, seen = self.confirmed_departure()
        p.update(create_on='new-push')
        for key,value in [('grant','wrong'),('vehicle','V20'),('run','expired'),('map_id',1),('states',[])]:
            invalid = copy.deepcopy(job)
            invalid['vacancy_probe'][key] = value
            self.assertFalse(s.vacancy_probe_due(invalid,p))
        for extra in [dict(cancel=True),dict(next_job='next'),dict(state='unknown'),dict(cut={'index':1})]:
            self.assertFalse(s.vacancy_probe_due(dict(job,**extra),p))
        for extra in [dict(kind='split_cycle'),dict(phase='protected'),dict(members=['V21','V20'])]:
            s.cases['turn'] = dict(case,**extra)
            self.assertFalse(s.vacancy_probe_due(job,p))
        s.cases['turn'] = case
        query = unit.wire.call
        for code, bad in [(1060,'peer'),(1028,dict(fork_pressure_actual=250.))]:
            invalid = copy.deepcopy(job)
            unit.wire.call = lambda op,*a: bad if op==code else query(op,*a)
            with self.assertRaises(ValueError):
                s.reconcile(invalid,unit)
            self.assertNotIn('rearmost',invalid)
        for wrong in [dict(p,confidence=.1),dict(p,x=p['x']+.41)]:
            invalid = copy.deepcopy(job)
            unit.wire.call = lambda op,*a: wrong if op==1004 else query(op,*a)
            s.reconcile(invalid,unit)
            self.assertNotIn('rearmost',invalid)
            self.assertNotIn('vacancy_probe',invalid)
        mismatch = copy.deepcopy(p)
        mismatch['task_status_list'][0]['status'] = 1
        unit.wire.call = lambda op,*a: mismatch if op==1110 and a else query(op,*a)
        with self.assertRaises(ValueError):
            s.reconcile(job,unit)
        self.assertNotIn('rearmost',job)

    def test_a_single_empty_vacancy_retires_only_the_confirmed_prefix(self):
        import copy
        from types import SimpleNamespace

        s, job, case, entire, state, pose = self.single_empty_return()
        edges, parts, x, y = job['legs'][0], job['segments'], pose['x'], pose['y']
        u = SimpleNamespace(name='V21', wire=SimpleNamespace(call=lambda api: pose))
        for bad in (
            dict(state='unknown'),
            dict(map_id=1),
            dict(next_job='more'),
            dict(grant='new'),
            dict(wire_sends=[]),
            dict(vehicle='V22'),
            dict(segments=[dict(parts[0], operation='ForkLoad'), *parts[1:]]),
        ):
            self.assertFalse(s.single_return(dict(job, **bad)), bad)
        for changed in [
            dict(members=['V21', 'V22']),
            dict(kind='rotation'),
            dict(current_blocker='V2'),
            dict(phase='resolved'),
            dict(yield_job='other'),
            dict(plan=[dict(case['plan'][0], edges=edges[:-1])]),
        ]:
            s.cases['turn'] = dict(case, **changed)
            self.assertFalse(s.single_return(job), changed)
        s.cases['turn'] = case
        for sample in (
            dict(pose, fork=dict(fork_pressure_actual=100)),
            dict(pose, confidence=0.1),
            dict(pose, y=y + 1),
        ):
            s.retire_driven(job, u, sample, state)
            self.assertNotIn('rearmost', job)
        s.retire_driven(job, u, pose, state)
        job['progress'] = state
        self.assertEqual(job['rearmost']['count'], 3)
        s.check_cases([job])
        kept = s.route_area([edges[3:]])
        self.assertLess(kept, entire)
        self.assertEqual(s.reservations['turn'], kept)
        self.assertEqual(s.roads().held(job), kept)
        self.assertIn('V21', s.blocking('V22', s.roads().cells(*edges[3]), {}))
        self.assertNotIn('V21', s.blocking('V22', s.roads().cells(*edges[0]), {}))
        for changes in [dict(fork_kg=1), dict(vacancy='other'), dict(position=[x, y + 10]), dict(active='1')]:
            stale = copy.deepcopy(job)
            stale['rearmost'].update(changes)
            with self.assertRaises(ValueError):
                s.roads().held(stale)
        s.check_cases([dict(job, state='paused')])
        self.assertEqual(s.reservations['turn'], entire)

    def test_ready_vehicle_on_the_other_exit_clears_first(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.run_id = 'r'
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan, yield_stations=['BW06', 'BW07'], holding_stations=['BF1', 'BS001'])
        s.cycle_next, s.reservations, s.controls, s.barrier_cells = {}, {}, dict(zones={}), set()
        s.supports = lambda *_: True
        s.performance = {'V12': {}, 'V21': {}}
        row = dict(
            map_id=2,
            vehicle='V12',
            kind='move',
            state='holding',
            gate='BF1',
            spec=dict(target='BW06'),
            gate_receipt=dict(run='r'),
            selection=dict(chosen=dict(predicted_soc=0.78)),
        )
        s.pending_release = {'V12': row}
        areas = {'V12': s.roads().stop_cells('BF1'), 'V21': s.roads().stop_cells('BS001')}
        self.assertEqual(s.blocking('V21', s.path('BW07', 'A21')[1], areas), ['V12'])
        self.assertEqual(s.ready_exit_user(['V12'], areas), 'V12')
        self.assertIsNone(s.ready_exit_user(['V12'], dict(areas, V13=s.roads().stop_cells('BS101'))))
        for change in [dict(state='unknown'), dict(gate_receipt=dict(run='old')), dict(selection={})]:
            s.pending_release['V12'] = dict(row, **change)
            self.assertIsNone(s.ready_exit_user(['V12'], areas))
        self.assertEqual(row['state'], 'holding')

    def test_position_release_is_bound_to_one_report(self):
        from common.maps import parse_map
        from field.robokit_roads import Roads
        from field.robokit_fleet import sweep

        doc = self.shop.document()
        roads = Roads(parse_map(doc), doc, sweep)
        path = ['A1', 'BS001', 'BS002', 'BS003', 'BS004']
        edges = list(zip(path, path[1:]))
        segs = [dict(source_id=a, id=b, task_id=str(i)) for i, (a, b) in enumerate(edges)]
        j = dict(
            kind='move',
            legs=[edges],
            goals=[path[-1]],
            leg=0,
            segments=segs,
            vehicle='V1',
            start='A1',
            map_id=2,
            grant='g',
            state='executing',
            progress=[4, 4, 4, 2],
        )
        entire = roads.held(j)
        j['rearmost'] = dict(
            count=2,
            last='1',
            buffer='2',
            active='3',
            ns=1,
            push='ok',
            map_id=2,
            grant='g',
            vehicle='V1',
            leg=0,
        )
        self.assertLess(len(roads.held(j)), len(entire))
        for change in (dict(grant='x'), dict(count=3), dict(last='0'), dict(buffer='3'), dict(vehicle='V2')):
            with self.assertRaises(ValueError):
                roads.held(dict(j, rearmost=dict(j['rearmost'], **change)))
        with self.assertRaises(ValueError):
            roads.held(dict(j, progress=[4, 4, 2, 1]))

    def test_pallet_return_prices_the_queue_at_unload_not_current_priority(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_policy import checked_policy
        from unittest.mock import patch

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures, s.busy = {}, [], set()
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan)
        s.policy = checked_policy(dict(mode='adaptive', normal_wait_s=300))

        def waiting(name, gate, work, created, rank):
            route = s.route(gate, [work])[0][0]
            return dict(
                id=name,
                kind='transport',
                state='awaiting_road',
                vehicle=name,
                priority=rank,
                created=created,
                grant='g-' + name,
                map_id=2,
                leg=0,
                approach_stop=gate,
                spec=dict(target='YP02', exit='YW05'),
                legs=[[], route],
                approach_receipt=dict(
                    grant='g-' + name,
                    vehicle=name,
                    map_id=2,
                    station=gate,
                    stopped_ns=1,
                ),
            )

        head = waiting('V51', 'YL0', 'YT01', 80, 100)
        earlier = waiting('V41', 'YOUT', 'YT05', 0, 0)
        following = waiting('V61', 'YL1', 'YT07', 120, 0)
        head.update(
            stock_moves=[['YP01', 'YP02', 1006]],
            goals=['YT02', 'YW05'],
            dock_steps=[{}, {}],
            selection=dict(chosen=dict(robot='V51', approach_s=23.5, unloaded_clear_s=146.3)),
            wire_sends=[dict(vehicle='V51', grant='g-V51', leg=0, task_id='into-YL0', reply_ns=1)],
            auto_park=True,
        )
        earlier['selection'] = dict(chosen=dict(approach_s=20, cost_s=dict(travel=220)))
        child = dict(
            id='return',
            kind='transport',
            state='queued',
            created=210,
            priority=100,
            map_id=2,
            auto_park=True,
            dock_heights=[0.1, 0.3],
            stock_after=['V51'],
            spec=dict(pickup='YP02', target='YP01', exit='YW03'),
            stock_moves=[['YP02', 'YP01', 1006]],
            goals=['YP02', 'YP01', 'YW03'],
            phases=['pickup', 'dropoff', 'exit'],
        )
        orders = {r['id']: r for r in [head, earlier, following, child]}
        s.pending_release = {k: v for k, v in orders.items() if v.get('vehicle')}
        s.prepare_sections(list(orders.values()))
        saved = copy.deepcopy(orders)
        with patch('time.time', return_value=210):
            ticket = s.pending_pallet(child, orders)
            self.assertEqual(ticket['competing'], ['V61'])
            self.assertAlmostEqual(ticket['forecast']['check_after_s'], 322.8)
            self.assertEqual(ticket['forecast']['ahead'], ['V41'])
            self.assertEqual(orders, saved)
            # The same V41 has since received an acknowledged departure.
            # Its actual road still blocks V51. Never keep the old parking claim.
            moving = dict(
                earlier,
                state='executing',
                leg=1,
                dock_steps=[{}, {}],
                approach_receipt=dict(earlier['approach_receipt'], released_ns=20_000_000_000),
                segments=[dict(task_id='lane')],
                wire_sends=[
                    dict(
                        vehicle='V41',
                        grant=earlier['grant'],
                        leg=1,
                        task_id='lane',
                        output_ns=20_000_001_000,
                        reply_ns=20_000_002_000,
                    )
                ],
            )
            roads = {'V41': s.route('YOUT', ['YT05'])[1]}
            active = dict(orders, V41=moving)
            s.pending_release['V41'] = moving
            with patch('time.perf_counter_ns', return_value=45_000_000_000):
                result = s.pending_pallet(child, active, roads)
                self.assertEqual(result['forecast']['ahead'], ['V41'])
                self.assertAlmostEqual(result['forecast']['check_after_s'], 297.8)
                self.assertIsNone(s.pending_pallet(child, active, {'V41': s.roads().stop_cells('A41')}))
                for change in (
                    dict(map_id=7),
                    dict(wire_sends=[]),
                    dict(grant='other'),
                    dict(cancel=True),
                    dict(segments=[dict(task_id='earlier')]),
                    dict(state='paused'),
                ):
                    self.assertIsNone(
                        s.pending_pallet(child, dict(active, V41=dict(moving, **change)), roads)
                    )
            s.pending_release['V41'] = earlier
            # Without a truck ahead, V61 would not have reached the 300 s
            # protection by the direct return. A stale stage cannot be used.
            self.assertIsNone(s.pending_pallet(child, {'V51': head, 'V61': following}))
            self.assertIsNone(s.pending_pallet(child, {'V51': head, 'V41': earlier}))
            for change in (dict(map_id=1), dict(grant='wrong'), dict(released_ns=10)):
                changed = dict(following, approach_receipt=dict(following['approach_receipt'], **change))
                self.assertIsNone(s.pending_pallet(child, dict(orders, V61=changed)))
            s.policy = checked_policy(dict(mode='adaptive', normal_wait_s=900))
            self.assertIsNone(s.pending_pallet(child, orders))

        # Separate blue approaches do not touch each other's holding position,
        # but both are actually stopped by V11 at BL0.
        s.policy = checked_policy(dict(mode='adaptive', normal_wait_s=300))
        first = waiting('V21', 'BL1', 'BT03', 80, 100)
        obstacle = waiting('V11', 'BL0', 'BT01', 38, -100)
        adjacent = waiting('V2', 'BS002', 'BT07', 120, 0)
        first.update(
            stock_moves=[['BP03', 'BP04', 1002]],
            goals=['BT04', 'BW01'],
            dock_steps=[{}, {}],
            spec=dict(target='BP04', exit='BW01'),
            selection=dict(chosen=dict(robot='V21', approach_s=23.5, unloaded_clear_s=131.8)),
            wire_sends=[dict(vehicle='V21', grant='g-V21', leg=0, task_id='into-BL1', reply_ns=1)],
            auto_park=True,
        )
        obstacle['selection'] = dict(chosen=dict(approach_s=23.5, cost_s=dict(travel=157.8)))
        child = dict(
            child,
            stock_after=['V21'],
            spec=dict(pickup='BP04', target='BP03', exit='BW02'),
            stock_moves=[['BP04', 'BP03', 1002]],
            goals=['BP04', 'BP03', 'BW02'],
        )
        jobs = {r['id']: r for r in (first, obstacle, adjacent, child)}
        s.prepare_sections(list(jobs.values()))
        s.pending_release = {k: r for k, r in jobs.items() if 'vehicle' in r}
        occupied = {k: s.roads().stop_cells(q['approach_stop']) for k, q in s.pending_release.items()}
        self.assertTrue(s.work_exits['V2'].isdisjoint(occupied['V21']))
        with patch('time.time', return_value=210):
            self.assertIsNone(s.pending_pallet(child, jobs))
            proof = s.pending_pallet(child, jobs, occupied)
            self.assertEqual(proof['forecast']['shared_blockers'], ['V11'])
            self.assertEqual(proof['competing'], ['V2'])
            self.assertAlmostEqual(proof['forecast']['check_after_s'], 242.6)
            self.assertIsNone(s.pending_pallet(child, jobs, dict(occupied, V11=s.roads().stop_cells('A11'))))
            stale = dict(adjacent, approach_receipt=dict(adjacent['approach_receipt'], grant='stale'))
            self.assertIsNone(s.pending_pallet(child, dict(jobs, V2=stale), occupied))
            self.assertEqual(child['state'], 'queued')
            self.assertNotIn('grant', child)

    def test_earlier_stopped_order_precedes_direct_and_queued_continuation(self):
        from field.robokit_sections import ApproachGrants
        from field.robokit_policy import checked_policy

        w = ApproachGrants()
        w.cfg = {'zoning': self.plan}
        w.policy = checked_policy(dict(normal_wait_s=30))
        w.route_area = lambda legs: {e for leg in legs for e in leg}
        job = dict(id='new', kind='transport', created=19, priority=0)
        old = dict(
            job,
            id='other',
            created=20,
            state='awaiting_road',
            legs=[['stage'], ['red']],
            approach_receipt=dict(stopped_ns=123),
        )
        w.gate_contenders = [old]
        for kwargs in ({'jobs': [old]}, {}):
            self.assertEqual(w.earlier_at_gate(job, {'red'}, clock=21, **kwargs)['waiting'], 'other')
            self.assertIsNone(w.earlier_at_gate(job, {'green'}, clock=21, **kwargs))
            self.assertIsNone(w.earlier_at_gate(dict(job, priority=100), {'red'}, clock=21, **kwargs))
            self.assertTrue(
                w.earlier_at_gate(dict(job, created=49, priority=100), {'red'}, clock=52, **kwargs)
            )
        old['state'] = 'executing'
        self.assertIsNone(w.earlier_at_gate(job, {'red'}, clock=22))

    def test_new_garage_permit_keeps_old_receipt_and_cannot_cross_the_first_aisle(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from types import SimpleNamespace
        from unittest.mock import Mock

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures, s.busy = {}, [], set()
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan)
        s.controls, s.barrier_cells, s.reservations, s.deferred_path = dict(zones={}), set(), {}, None
        s.road_holds, s.stop, s.work_exits = {}, SimpleNamespace(is_set=lambda: False), {}
        gates = [('BS201', 'BL2'), ('BL2', 'BL1')]
        commands = [dict(task_id=str(i), source_id=a, id=b) for i,(a,b) in enumerate(gates)]
        u = SimpleNamespace(name='V21', observe=lambda: {})
        old = dict(grant='first', station='BL1', vehicle='V21', map_id=2, ids=['0', '1'], stopped_ns=8)
        stage = dict(
            job='out', tag=1005, source='BP10', target='BP09', map_id=2, vehicle='V1', grant='parent',
            segment='original', observed_ns=2, assigned='V21', authority='first', forecast=dict(joint_exit=True),
        )
        j = dict(
            id='back', spec=dict(pickup='BP10',target='BP09'), kind='transport',
            vehicle='V21', grant='first', leg=0, state='awaiting_road', map_id=2, start='BS201',
            legs=[gates, [('BL1','BL0'),('BL0','B0'),('B0','BLOW')]], approach_stop='BL1',
            goals=['BL1','BLOW','BW06'], stock_after=['out'], stock_moves=[['BP10','BP09',1005]],
            dock_steps=[dict(motion='staging',goal='BL1'), dict(motion='approach')],
            material_stage=stage, approach_receipt=old, segments=commands,
        )
        release = dict(job='out', tag=1005, station='BP10', vehicle='V1', grant='parent', parked=True,
                       map_id=2, verified_ns=9)
        s.dispatch_leg = Mock()
        s.check_intent = Mock()
        s.recheck_approach = Mock()
        s.verify_fleet_control = Mock()
        saved = copy.deepcopy(j)
        for evidence in (None, dict(release, parked=False), dict(release, grant='stale')):
            self.assertFalse(s.advance_after_delivery(j, u, {}, evidence))
        block = s.roads().stop_cells('BL0')
        self.assertFalse(s.advance_after_delivery(j, u, {'V1':block}, release))
        s.work_exits['V1'] = block
        self.assertFalse(s.advance_after_delivery(j, u, {}, release))
        self.assertEqual(j, saved)
        s.work_exits.clear()
        s.recheck_approach.side_effect = ValueError('旧段未核清')
        with self.assertRaisesRegex(ValueError, '旧段未核清'):
            s.advance_after_delivery(j, u, {}, release)
        self.assertEqual(j, saved)
        s.dispatch_leg.assert_not_called()
        s.recheck_approach.side_effect = None
        self.assertTrue(s.advance_after_delivery(j, u, {}, release))
        self.assertEqual(j['legs'][0], [('BL1','BL0')])
        self.assertEqual(j['legs'][1][0], ('BL0','B0'))
        self.assertNotEqual(j['grant'], old['grant'])
        self.assertEqual(j['garage_pass']['segments'], commands)
        s.check_material_stage(j, 'V21')
        self.assertEqual(s.check_intent.call_args.args[0]['grant'], 'first')
        s.dispatch_leg.assert_called_once()
        self.assertFalse(s.advance_after_delivery(j, u, {}, release))
        for delta in [dict(successor='other'), dict(station='BL0'), dict(delivery=dict(release,tag=1111)),
                      dict(receipt=dict(old,ids=['unrelated']))]:
            with self.assertRaises(ValueError):
                s.check_material_stage(dict(j,garage_pass=dict(j['garage_pass'],**delta)), 'V21')

    def test_pallet_return_predicts_only_a_confirmed_pair_of_crossing_exits(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures, s.busy = {}, [], set()
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan)
        s.controls, s.barrier_cells, s.reservations, s.deferred_path = dict(zones={}), set(), {}, None

        def request(car, src, dst, tag, park, gate=None):
            spec = dict(pickup=src, target=dst, exit=park)
            grant = 'g-' + car
            row = dict(
                id='order-' + car, kind='transport', vehicle=car, grant=grant, map_id=2,
                spec=spec, stock_moves=[[src, dst, tag]], dock_heights=[0.1, 0.3], goals=[src, dst, park],
                phases=['pickup', 'dropoff', 'exit'], auto_park=True, state='executing', leg=0,
                wire_sends=[dict(leg=0, vehicle=car, grant=grant, task_id='first-' + car, reply_ns=200)],
            )
            home = self.plan['homes'][car]
            legs, _, _, plan = s.planned_route(gate or home, row)
            row.update(plan, legs=legs)
            if gate:
                row['approach_stop'] = gate
                row['legs'] = s.route(home, [gate])[0] + legs
                row['goals'].insert(0, gate)
                row['dock_steps'].insert(0, dict(motion='staging', stage='approach'))
            return row

        a = request('V1', 'BP09', 'BP10', 1005, 'BW05')
        b = request('V41', 'YP01', 'YP02', 1006, 'YW04', 'YOUT')
        s.prepare_sections([a, b])
        areas = {'V1': s.route_area(a['legs']), 'V41': s.route_area(b['legs'][:1])}
        initial = copy.deepcopy((a, b))
        for first, other in ((a, b), (b, a)):
            result = s.projected_bay_pair(first, {a['id']: a, b['id']: b}, areas)
            self.assertEqual(result['waiting'], other['id'])
            self.assertEqual((result['leading'], result['following']), (a['id'], b['id']))
        self.assertEqual((a, b), initial)
        for change in (
            dict(state='paused'), dict(wire_sends=[]), dict(grant='replaced'), dict(map_id=8),
            dict(leg=1), dict(cancel=True), dict(custody={'state': 'aboard'}), dict(stock_after=['x']),
        ):
            self.assertIsNone(s.projected_bay_pair(a, {'b': dict(b, **change)}, areas), change)
        self.assertIsNone(s.projected_bay_pair(a, {'b': b}, dict(areas, V11=s.work_exits['V41'])))
        s.controls['zones'] = {'new-limit': {}}
        self.assertIsNone(s.projected_bay_pair(a, {'b': b}, areas))

    def test_disjoint_pallet_bays_can_overlap_but_neither_returns_on_the_others_permit(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet
        from field.robokit_roads import CellMask

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures, s.busy = {}, [], set()
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan)
        s.controls, s.barrier_cells, s.reservations, s.deferred_path = dict(zones={}), set(), {}, None
        roads = s.roads()

        def request(n, gate, source, target, tag, park, active=None):
            spec = dict(pickup=source, target=target, exit=park)
            row = dict(
                id='order-' + n,
                kind='transport',
                vehicle=n,
                grant='g-' + n,
                map_id=2,
                spec=spec,
                stock_moves=[[source, target, tag]],
                dock_heights=[0.1, 0.3],
                goals=[source, target, park],
                phases=['pickup', 'dropoff', 'exit'],
                auto_park=True,
            )
            legs, _, _, plan = s.planned_route(gate, row)
            start = self.plan['homes'][n]
            row.update(plan)
            row['goals'].insert(0, gate)
            row['dock_steps'].insert(0, dict(motion='staging', stage='approach'))
            row['phases'].insert(0, 'approach')
            row.update(
                state='executing' if active else 'awaiting_road',
                leg=active or 0,
                legs=s.route(start, [gate])[0] + legs,
                approach_stop=gate,
                progress=[2] if active else [4],
                approach_receipt=dict(station=gate),
            )
            return row

        blue = request('V11', 'BL0', 'BP01', 'BP02', 1001, 'BW06', 3)
        other = request('V21', 'BL1', 'BP07', 'BP08', 1004, 'BW07')
        crossed = request('V51', 'YL0', 'YP01', 'YP02', 1006, 'YW05')
        green = request('V91', 'GL1', 'GP03', 'GP04', 1011, 'GW06', 5)
        side = request('V81', 'GS101', 'GP06', 'GP05', 1012, 'GW02')
        blocked = request('V73', 'GS003', 'GP02', 'GP01', 1010, 'GW01')

        def examine(a, b, extras=(), extra_areas=None):
            n = a['vehicle']
            areas = {
                n: s.route_area(a['legs'][a['leg'] :]),
                b['vehicle']: roads.stop_cells(b['approach_stop']),
            }
            areas.update(extra_areas or {})
            claim = s.route_area(b['legs'][1:])
            blockers = s.blocking(b['vehicle'], claim, areas)
            return s.pair_candidate(b, [a, b, *extras], areas, blockers, claim), areas, claim

        self.assertIsNone(examine(blue, crossed)[0])
        self.assertIsNone(examine(green, blocked)[0])
        self.assertIsNone(examine(blue, dict(other, stock_moves=[['BP07', 'BP08', 1001]]))[0])
        self.assertIsNone(examine(blue, dict(other, stock_after=[blue['id']]))[0])
        self.assertIsNone(examine(blue, dict(other, vehicle='V51'))[0])
        self.assertIsNone(examine(dict(blue, leg=6), other)[0])
        self.assertIsNone(examine(dict(blue, state='unknown'), other)[0])
        self.assertIsNone(examine(blue, other, extra_areas={'V10': roads.stop_cells('BL0')})[0])
        chosen, masks, crossing = examine(blue, other)
        self.assertIs(chosen, blue)
        s.bind_bays(blue, other, masks, crossing)
        masks['V21'] = crossing
        self.assertEqual(blue['bay_pair']['id'], other['bay_pair']['id'])
        self.assertNotIn('released_ns', blue['bay_pair'])
        self.assertEqual(blue['bay_pair']['entry'], other['id'])
        self.assertTrue(masks['V11'].isdisjoint(masks['V21']))
        for n, r in [('V11', blue), ('V21', other)]:
            self.assertTrue(s.route_area([r['legs'][-1]]).issubset(CellMask.combine(masks.values())))
        self.assertIsNone(examine(blue, other)[0])
        self.assertIs(examine(green, side, [blue, other], masks)[0], green)
        # Unknown or intersecting third-party shadows must never be borrowed.
        self.assertIsNone(examine(green, side, [blue, other], {})[0])
        self.assertIsNone(examine(green, side, [blue, other], dict(masks, V21=roads.stop_cells('GL1')))[0])

    def test_loan_keeps_both_exits_out_of_every_third_grant(self):
        from field.robokit_bays import reserve_pair
        from field.robokit_roads import CellMask
        from types import SimpleNamespace

        # Each stationary work area is distinct. Only the two future empty
        # returns have cell 3 in common. The second approach currently uses it.
        def mask(*xs):
            return CellMask((x, 0) for x in xs)

        roads = SimpleNamespace(cells=lambda x, y: {0: mask(1, 2, 3, 4), 1: mask(3, 5, 6)}[x])

        def job(n, other, i):
            return dict(
                id=n,
                vehicle=n,
                grant='g' + n,
                map_id=2,
                legs=[[(i, 0)]],
                bay_pair=dict(id='pair', other=other, other_grant='g' + other, other_car=other),
            )

        first, second = job('A', 'B', 0), job('B', 'A', 1)
        areas = {'A': mask(1), 'B': mask(3, 6), 'C': mask(7)}
        reserve_pair([first, second], areas, roads)
        self.assertTrue(areas['A'].isdisjoint(areas['B']))
        self.assertEqual(areas['A'] | areas['B'], mask(1, 2, 3, 4, 5, 6))
        for x in (2, 4, 5):
            with self.assertRaises(ValueError):
                reserve_pair([first, second], {'A': mask(1), 'B': mask(6), 'C': mask(x)}, roads)
        for k in ('other', 'id', 'other_car', 'other_grant'):
            wrong = copy.deepcopy(second)
            wrong['bay_pair'][k] = 'wrong'
            with self.assertRaises(ValueError):
                reserve_pair([first, wrong], {'A': mask(1), 'B': mask(3, 6)}, roads)
        first['bay_pair']['released_ns'] = 1
        areas = {'A': mask(1, 2, 3, 4), 'B': mask(6)}
        reserve_pair([first, second], areas, roads)
        self.assertEqual(areas['B'], mask(5, 6))
        areas = {'B': mask(6), 'C': mask(10)}
        reserve_pair([second], areas, roads)
        self.assertEqual(areas['B'], mask(3, 5, 6))

    def test_dependent_job_may_reuse_its_own_closer_waiting_place(self):
        w = WorkshopAccess()
        w.cfg = {'zoning': self.plan}
        w.path = lambda target, exit: (None, None, {'BW05': 15, 'BW01': 90, 'A1': 46}[exit])
        job = dict(
            id='back',
            kind='transport',
            spec=dict(pickup='BP02', target='BP01', exit='BW01'),
            auto_park=True,
            stock_after=['first'],
            goals=['BP02', 'BP01', 'BW01'],
        )
        w.requested_stops = {'BW05': {'first'}}
        self.assertIs(w.workshop_job(job, 'V1', 'BW05'), job)
        back = w.workshop_job(job, 'V1', 'BW05', previous='first')
        self.assertEqual(
            (back['spec']['exit'], back['goals'][-1], back['parking_reuse']['saved_m']), ('BW05', 'BW05', 75)
        )
        self.assertEqual(job['spec']['exit'], 'BW01')
        self.assertIs(w.workshop_job(job, 'V1', 'YW04'), job)
        w.requested_stops = {}
        for patch in (
            dict(auto_park=False),
            dict(stock_after=[]),
            dict(exchange={'tag': 1}),
            dict(cycle_pallet=1),
        ):
            self.assertEqual(w.workshop_job(dict(job, **patch), 'V1', 'BW05')['spec']['exit'], 'BW01')
        self.assertEqual(
            w.workshop_job(dict(job, spec=dict(job['spec'], exit='A9')), 'V1', 'BW05')['spec']['exit'], 'BW05'
        )

    def test_candidate_areas_match_full_geometry(self):
        from common.maps import parse_map
        from field.robokit_roads import CellMask, Roads
        from field.robokit_fleet import sweep
        from field.robokit_sections import CandidateAreas
        import random

        doc = self.shop.document()
        roads = Roads(parse_map(doc), doc, sweep)
        rng = random.Random(20261223)
        edges = sorted(roads.edges)
        areas = {v: roads.stop_cells(h) for v, h in self.plan['homes'].items()}
        for _ in range(8):
            for n in ('V3', 'V23', 'V48', 'V50', 'V87', 'V93'):
                areas[n] = CellMask.combine(roads.cells(*e) for e in rng.sample(edges, 6))
            check = CandidateAreas(areas)
            single = CandidateAreas(areas, single=True)
            for i in range(80):
                parts = [roads.cells(*e) for e in rng.sample(edges, rng.randrange(1, 13))]
                parts.append(roads.stop_cells(rng.choice(sorted(roads.transit))))
                name = rng.choice(list(areas))
                full = CellMask.combine(parts)
                expected = sorted(k for k, v in areas.items() if k != name and not full.isdisjoint(v))
                self.assertEqual(check.blocked(name, parts), expected)
                self.assertEqual(single.blocked(name, parts), expected)

    def test_staged_same_batch_preserves_an_independent_line_for_the_fourth_return(self):
        import copy
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.mid, s.road_map, s.lab, s.reference = 2, None, True, False
        s.cache, s.closures = {}, []
        s.doc = self.shop.document()
        s.geometry = parse_map(s.doc)
        s.cfg = dict(zoning=self.plan)
        s.policy = dict(mode='adaptive')

        def transfer(source, target, parking):
            return dict(
                id=source,
                kind='transport',
                spec=dict(pickup=source, target=target, exit=parking),
                auto_park=True,
                received_ns=100,
            )

        head = transfer('YP02', 'YP01', 'YW03')
        following = [
            transfer('YP06', 'YP05', 'YW02'),
            transfer('YP08', 'YP07', 'A41'),
            transfer('YP04', 'YP03', 'A41'),
        ]
        s.material_holds = {r['id']: {'job': 'out-' + r['id']} for r in [head, *following]}
        bids, offers = [], []
        for number, gate, seconds in [
            (43, 'YS003', 254.7),
            (44, 'YS004', 258.4),
            (45, 'YS005', 262.0),
            (52, 'YS102', 258.8),
            (62, 'YL2', 256.6),
            (63, 'YL2', 256.6),
        ]:
            home, car = f'A{number}', f'V{number}'
            stops = [gate, 'YT02', 'YP02', 'YT02', 'YT01', 'YP01', 'YT01', 'YW03']
            path, _, distance = s.route(home, stops)
            early = s.roads().window_cells(path[0], 'YW03')
            offers.append((seconds, car, home, path, early, True, dict(approach_stop=gate, goals=stops)))
            bids.append(
                dict(robot=car, score=seconds, finish_s=seconds, empty_m=distance, predicted_soc=0.70)
            )

        def select(row=head, options=offers, others=following):
            return s.staged_group_choice(row, options[0], options, bids, others)

        before = copy.deepcopy((head, bids, following, s.material_holds))
        best, proof = select()
        self.assertIs(best, offers[4])
        self.assertAlmostEqual(proof['extra_s'], 1.9)
        self.assertEqual(set(proof['before']), {'YS004', 'YS005'})
        self.assertEqual(set(proof['after']), {'YS003', 'YS004', 'YS005'})
        self.assertEqual((head, bids, following, s.material_holds), before)
        # No pressure if there are only two following jobs; no substitution
        # from another release, for a nominated vehicle, or from a stale offer.
        self.assertIsNone(select(others=following[:2])[1])
        self.assertIsNone(select(others=[*following[:2], dict(following[2], received_ns=130)])[1])
        self.assertIsNone(select(dict(head, spec=dict(head['spec'], robot='V43')))[1])
        self.assertIsNone(select(options=offers[:3])[1])
        self.assertIs(select(options=offers[:4])[0], offers[3])
        s.policy['mode'] = 'classic'
        self.assertIsNone(select()[1])

    def test_single_stall_departure_is_not_a_free_choice_of_hold_point(self):
        from common.maps import parse_map
        from field.robokit_fleet import RoboKitFleet, sweep
        from field.robokit_roads import Roads

        doc = self.shop.document()
        roads = Roads(parse_map(doc), doc, sweep)
        stops = [k for k, v in self.plan['stations'].items() if v[1] == 'stop']
        s = RoboKitFleet.__new__(RoboKitFleet)
        s.lab = True
        s.cfg = dict(zoning=self.plan, holding_stations=stops)
        s.controls = dict(zones={})
        s.barrier_cells = set()
        s.reservations = {}
        s.roads = lambda: roads
        s.work_exits = {}
        for name, home in self.plan['homes'].items():
            (outlet,) = roads.outgoing[home]
            self.assertTrue(roads.stall_exit([(home, outlet)]))
            self.assertIn(outlet, stops)
            self.assertTrue(s.workshop_match(name, home))
        for edge in (
            [('BT01', 'BT02')],
            [('BS002', 'BS001')],
            [('A2', 'BS002'), ('BS002', 'BS001')],
            [('BW06', 'BF0')],
            [('BRED', 'BBR')],
        ):
            self.assertFalse(roads.stall_exit(edge))
        j = dict(kind='transport')
        legs = [
            [
                ('A2', 'BS002'),
                ('BS002', 'BS001'),
                ('BS001', 'BL0'),
                ('BL0', 'B0'),
                ('B0', 'BLOW'),
                ('BLOW', 'BT01'),
            ]
        ]
        detail = dict(
            goals=['BT01', 'BP01', 'BP02', 'BW05'],
            phases=['approach'],
            dock_steps=[dict(motion='approach', payload=1500)],
        )
        areas = {'V1': roads.stop_cells('BS001'), 'V2': roads.stop_cells('A2')}
        route, mask, plan = s.work_prefix(j, legs, detail, 'V2', areas)
        self.assertEqual(route[0], [('A2', 'BS002')])
        self.assertEqual(route[0] + route[1], legs[0])
        self.assertEqual(plan['approach_stop'], 'BS002')
        self.assertTrue(mask.isdisjoint(areas['V1']))
        s.work_exits = {'V1': roads.cells('BS001', 'BS002')}
        self.assertIsNone(s.work_prefix(j, legs, detail, 'V2', areas))
        s.work_exits = {}
        s.cfg['holding_stations'].remove('BS002')
        self.assertIsNone(s.work_prefix(j, legs, detail, 'V2', areas))

    def test_no_shared_release_without_persisted_clearance(self):
        from common.maps import parse_map
        from field.robokit_roads import Roads, WORK_APPROACH
        from field.robokit_fleet import sweep

        doc = self.shop.document()
        roads = Roads(parse_map(doc), doc, sweep)
        self.assertTrue(
            all(
                s in roads.transit and roads.roles[s] not in ('turn', 'shared', 'work', 'home')
                for s in WORK_APPROACH
            )
        )
        path = ['BT10', 'BT09', 'BBR', 'BRED', 'BTOP', 'BLOW', 'B0', 'BF0', 'BW05']
        edges = list(zip(path, path[1:]))
        segs = [dict(source_id=a, id=b, task_id=str(i)) for i, (a, b) in enumerate(edges)]
        j = dict(
            kind='transport',
            legs=[edges],
            goals=['BW05'],
            leg=0,
            segments=segs,
            vehicle='V1',
            start=path[0],
            map_id=2,
            grant='g',
            state='executing',
            progress=[4] * 7 + [2],
            dock_steps=[dict(stage='exit')],
            custody=dict(state='at_station', grant='g', cleared=path[0], cleared_ns=5),
        )
        entire = roads.held(j)
        proof = dict(
            count=6,
            last='5',
            buffer='6',
            active='7',
            ns=7,
            push='ok',
            map_id=2,
            grant='g',
            vehicle='V1',
            leg=0,
            reserved_boundary=['BBR', 'BRED', 'BT09', 'BT10'],
            position=list(roads.stations['BF0']),
            pushed_pose=list(roads.stations['BF0']),
        )
        self.assertLess(len(roads.held(dict(j, rearmost=proof))), len(entire))
        for change in (
            dict(reserved_boundary=[]),
            dict(pushed_pose=list(roads.stations['BRED'])),
            dict(position=[]),
        ):
            with self.assertRaises(ValueError):
                roads.held(dict(j, rearmost=dict(proof, **change)))
        with self.assertRaises(ValueError):
            roads.held(dict(j, rearmost=proof, custody={}))

    def test_compact_straight_and_persistence(self):
        from sim.robokit_controller import CompactMaps, trajectory

        u = Controller(1, 2, 1.8)
        u.zone = 'B'
        u.maps = CompactMaps()
        doc = self.shop.document()
        e = doc['advancedCurveList'][0]
        self.assertEqual(trajectory(e, linear=True), [trajectory(e)[-1]])
        bad = copy.deepcopy(e)
        bad['controlPos1']['x'] += 0.1
        self.assertEqual(trajectory(bad, linear=True), trajectory(bad))
        with tempfile.TemporaryDirectory() as directory:
            u.restore(directory, False)
            u.checkpoint(True)
            u.maps['coil106'] = doc
            u.load_map('coil106')
            u.checkpoint(True)
            u.checkpoint(True)
            self.assertEqual(len(list(Path(directory).glob('*.maps'))), 1)
            peer = Controller(1, 2, 1.8)
            peer.zone = 'B'
            peer.maps = CompactMaps()
            peer.restore(directory, False)
            self.assertEqual(peer.maps['coil106'], doc)
            self.assertEqual(peer.identity['current_map_md5'], u.identity['current_map_md5'])
            self.assertNotIn(('GEB', 'GEA'), peer.edges)
            peer.station = 'GEB'
            peer.x, peer.y = peer.points['GEB']
            peer.reloc_status = 1
            peer.zone = 'G'
            self.assertNotEqual(peer.enqueue([dict(source_id='GEB', id='GEA', task_id='r')])['ret_code'], 0)
            self.assertFalse(peer.queue)

    def test_turn_calibration(self):
        altered = Workshop(SOURCE, {'BP01': 4.2})
        self.assertEqual(altered.pos('BP01'), self.shop.pos('BP01'))
        self.assertNotEqual(altered.pos('BT01'), self.shop.pos('BT01'))
        with self.assertRaises(ValueError):
            Workshop(SOURCE, {'BP01': 0.2})


if __name__ == '__main__':
    unittest.main()
