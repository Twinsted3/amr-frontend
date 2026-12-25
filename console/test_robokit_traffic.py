"""Regression checks for the independent geometric witness and policy boundary."""
from pathlib import Path
import math
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_geometry import closest
from field.robokit_policy import checked_policy, business_rank


class EvidenceTests(unittest.TestCase):
    def test_only_equal_normal_initial_moves_yield_to_an_observed_obstacle_bypass(self):
        from field.robokit_fleet import FirstMoves

        sent = []
        batch = FirstMoves(lambda j, vehicle, mask: sent.append((j['id'], vehicle, mask)), 'wall')
        notice = dict(action='detour', blockers=['wall'])

        def entry(name, stamp, **changes):
            job = dict(id=name, kind='move', priority=0, leg=0, selection=dict(rank='normal'),
                       commit_ns=stamp, received_ns=1)
            job.update(changes)
            return job, 'car-' + name, {name}

        def ids():
            self.assertTrue(all(vehicle == 'car-' + name and mask == {name} for name, vehicle, mask in sent))
            return [item[0] for item in sent]

        batch.submit([entry('a', 2), entry('b', 2, conflict=notice)], 2)
        self.assertEqual(ids(), ['b'])
        batch.submit([entry('c', 3), entry('d', 3, conflict=notice)], 3)
        self.assertEqual(ids(), ['b', 'd'])
        batch.submit([entry('e', 4, received_ns=3)], 4)
        self.assertEqual(ids(), ['b', 'd', 'a', 'c', 'e'])
        batch.drain()
        self.assertEqual(len(sent), 5)
        for update in (dict(priority=1), dict(urgent=True), dict(kind='charge'), dict(kind='transport'),
                       dict(leg=1), dict(windows=[1]), dict(gate='H'), dict(clearance='H'),
                       dict(selection=dict(rank='aged')), dict(conflict=dict(action='approach', blockers=['V1'])),
                       dict(retired=[{}]), dict(yield_order='case'), dict(received_ns=6)):
            with self.subTest(change=update):
                sent.clear()
                batch.submit([entry('x', 5, **update), entry('y', 5, conflict=notice)], 5)
                self.assertEqual(ids(), ['x', 'y'])
        sent.clear()
        batch.submit([entry('s', 10), entry('t', 10, conflict=notice)], 10)
        batch.submit([entry('u', 100000010), entry('v', 100000010, conflict=notice)], 100000010)
        self.assertEqual(ids(), ['t', 'v'])
        batch.drain()
        self.assertEqual(ids(), ['t', 'v', 's', 'u'])
        sent.clear()
        batch.submit([entry('old', 800000001), entry('other', 800000001, received_ns=8,
                                                     conflict=notice)], 800000001)
        self.assertEqual(ids(), ['old', 'other'])
        sent.clear()
        for n in range(25):
            stamp = 5_000_000 * (n + 1)
            jobs = [entry(str(n*4 + k), stamp) for k in range(3)]
            batch.submit(jobs + [entry(str(n*4 + 3), stamp, conflict=notice)], stamp)
        self.assertEqual(ids(), [str(4*i + 3) for i in range(25)])
        batch.drain()
        self.assertEqual(ids()[25:], [str(i) for i in range(100) if i % 4 != 3])
        self.assertEqual(len(set(ids())), 100)

    def test_deferred_starts_leave_the_pass_even_on_failed_planning(self):
        from field.robokit_fleet import RoboKitFleet
        from types import SimpleNamespace

        started = []

        def select(pending, idle, areas, moving, stops, waits, batch):
            common = dict(kind='move', priority=0, leg=0, commit_ns=5, received_ns=2, selection=dict(rank='n'))
            batch.submit([(dict(common), 'valid', None), (dict(common, conflict=dict(
                action='detour', blockers=['wall'])), 'detour', None)], 5)
            self.assertEqual(started, ['detour'])
            raise ValueError('separate order failed')

        obj = SimpleNamespace(barrier_cells={1}, barrier_label='wall', select_pending=select,
                              start_committed=lambda j, car, mask: started.append(car))
        with self.assertRaisesRegex(ValueError, 'separate order'):
            RoboKitFleet.grant_pending(obj, [], {}, {}, set(), [], {})
        self.assertEqual(started, ['detour', 'valid'])

    def test_committed_cycle_workers_get_a_short_read_window(self):
        import threading
        from concurrent.futures import Future
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from field.robokit_circular import ConcurrentFirstLegs
        from field.robokit_fleet import RoboKitFleet

        site = RoboKitFleet.__new__(RoboKitFleet)
        site.lock, site.dispatch = threading.Lock(), SimpleNamespace(lock=threading.Lock())
        site.db = nullcontext()
        site.deferred_conflicts = {}
        site.busy = set()
        site.combined_hold = lambda j: {j['vehicle']}
        stored, sent = [], []
        site.write_case = lambda case: stored.append(case['id'])
        site.write_job = lambda j, status, **data: stored.append((j['id'],status))

        def launch(j,u,cells):
            self.assertFalse(site.dispatch.lock.locked())
            self.assertIn((j['id'],'sending'),stored)
            self.assertIn(u.name,site.busy)
            f = Future()
            sent.append(f)
            return f
        site.start_committed = launch

        def commit(group, delivery, ids):
            batch = ConcurrentFirstLegs(dict(workcells=delivery,id=group))
            for i in ids:
                job = dict(id=i,vehicle=i,leg=0,segments=[dict(task_id='motion-'+i)])
                batch.append((job,SimpleNamespace(name=i),{}))
            site.flush_grants(batch)
            self.assertFalse(batch)

        with patch('field.robokit_fleet.time.monotonic',return_value=10):
            commit('vacancy',False,['V20','V10'])
            self.assertEqual(site.cycle_senders, tuple(sent))
            for f in sent:
                f.set_result(None)
            commit('blue',True,['V1','V11'])
            commit('green',True,['V71','V81','V91'])
        self.assertEqual(site.cycle_senders, tuple(sent[2:]))
        sent[2].set_result(None)
        sent[4].set_exception(OSError('车辆未应答'))
        before = set(site.busy)

        def check_pending(fs, timeout):
            self.assertFalse(site.lock.locked())
            self.assertFalse(site.dispatch.lock.locked())
            self.assertEqual(tuple(fs),(sent[3],sent[5],sent[6]))
            self.assertAlmostEqual(timeout,.025)

        with patch('field.robokit_fleet.time.monotonic', return_value=10.045), patch(
            'field.robokit_fleet.wait_for_workers',side_effect=check_pending
        ) as wait:
            with site.status_view():
                self.assertTrue(site.lock.locked())
                self.assertTrue(site.dispatch.lock.locked())
            wait.assert_called_once()
        # Even if none of the remaining workers finished, a later reader
        # receives the current evidence without extending the same deadline.
        with patch('field.robokit_fleet.time.monotonic',return_value=10.10), patch(
            'field.robokit_fleet.wait_for_workers'
        ) as wait:
            with site.status_view():
                self.assertTrue(site.lock.locked())
            wait.assert_not_called()
        self.assertEqual(before,site.busy)
        self.assertEqual(len(sent), 7)
        self.assertFalse(any(f.cancelled() for f in sent))

    def test_health_and_snapshot_take_fresh_state_after_read_window(self):
        from contextlib import nullcontext
        from concurrent.futures import Future
        from types import SimpleNamespace
        from unittest.mock import patch
        from field.robokit_fleet import RoboKitFleet

        site = RoboKitFleet.__new__(RoboKitFleet)
        site.lock, site.dispatch = nullcontext(), SimpleNamespace(lock=nullcontext())
        site.db = SimpleNamespace(execute=lambda sql: SimpleNamespace(fetchone=lambda:None))
        site.worker = SimpleNamespace(is_alive=lambda:True)
        site.units, site.roster, site.error, site.motion = {}, {}, '', False

        class DataRead(Exception):
            pass

        def enter():
            raise DataRead

        site.open_jobs = enter
        site.cycle_read_until = 100.07
        with patch('field.robokit_fleet.time.monotonic',return_value=100), patch(
            'field.robokit_fleet.wait_for_workers'
        ) as pause:
            site.cycle_senders = (Future(),)
            pause.side_effect = lambda *a, **k: setattr(site, 'error', '现场状态已变')
            status = site.health()
            self.assertFalse(status['ready'])
            self.assertEqual(status['error'], '现场状态已变')
            pause.assert_called_once()
            pause.reset_mock()
            with self.assertRaises(DataRead):
                site.snapshot()
            pause.assert_called_once()
            site.cycle_senders[0].set_result(None)
            pause.reset_mock()
            with self.assertRaises(DataRead):
                site.snapshot()
            pause.assert_not_called()

    def test_cycle_rollback_keeps_pending_conflicts_and_sends_nothing(self):
        import sqlite3
        import threading
        from contextlib import closing
        from types import SimpleNamespace
        from field.robokit_circular import ConcurrentFirstLegs
        from field.robokit_fleet import RoboKitFleet

        site = RoboKitFleet.__new__(RoboKitFleet)
        site.dispatch = SimpleNamespace(lock=threading.RLock())
        incident = dict(id='risk', job='carry', detected_ns=123, action='clear_gate')
        site.deferred_conflicts = {'risk': incident}
        case = dict(id='two', workcells=True, phase='rotating')
        site.start_committed = lambda *args: self.fail('回滚不得启动发令')
        with closing(sqlite3.connect(':memory:')) as db:
            site.db = db
            db.executescript(
                'CREATE TABLE rk_conflicts(id TEXT PRIMARY KEY,job TEXT,first_seen INTEGER,body TEXT);'
                'CREATE TABLE witness(k TEXT);'
                'INSERT INTO rk_conflicts VALUES("risk","carry",123,"old");'
            )
            site.write_case = lambda value: db.execute('INSERT INTO witness VALUES(?)', (value['id'],))

            def fail(job, state):
                self.assertTrue(db.in_transaction)
                self.assertIn('clear_gate', db.execute('SELECT body FROM rk_conflicts').fetchone()[0])
                raise sqlite3.IntegrityError('模拟授权写入失败')

            site.write_job = fail
            batch = ConcurrentFirstLegs(case)
            batch.append((dict(id='carry'), None, {}))
            with self.assertRaises(sqlite3.IntegrityError):
                site.flush_grants(batch)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM witness').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT body FROM rk_conflicts').fetchone(), ('old',))
            self.assertEqual(site.deferred_conflicts, {'risk': incident})
            self.assertFalse(site.cycle_senders)
            site.flush_conflicts()
            self.assertFalse(site.deferred_conflicts)
            self.assertIn('clear_gate', db.execute('SELECT body FROM rk_conflicts').fetchone()[0])

    def test_parked_mask_retains_half_metre_boundaries_and_exact_coverage(self):
        from field.robokit_fleet import stopped_body, zone
        from field.robokit_roads import CellMask

        rng = random.Random(516)
        points = [(x,y) for x in (-.251,-.25,-.249,.249,.25,.251) for y in (-.75,.75)]
        points += [(rng.uniform(-150,150),rng.uniform(-110,110)) for _ in range(1100)]
        for x,y in points:
            body = stopped_body(x,y)
            expected = CellMask(zone([(x,y)]))
            self.assertEqual(body,expected)
            self.assertEqual(body.bounds,expected.bounds)
            self.assertIs(body,stopped_body(x,y))
        self.assertLessEqual(stopped_body.cache_info().currsize,1024)

    def test_idle_releases_commit_together_and_yield_only_to_their_own_senders(self):
        from concurrent.futures import Future
        from contextlib import contextmanager, nullcontext
        from types import SimpleNamespace
        from field.robokit_fleet import RoboKitFleet

        site = RoboKitFleet.__new__(RoboKitFleet)
        site.barrier_cells, site.busy = set(), set()
        site.dispatch = SimpleNamespace(lock=nullcontext())
        site.check_workshop_grant = lambda *args: None
        site.projected = lambda *args: (4, 0, .01)
        site.roads = lambda: SimpleNamespace(edges={('start','home'): {'length': 4.}})
        site.combined_hold = lambda job: {job['vehicle']}
        transactions, launches, pending = [], [], []

        def submit(job, unit, claim):
            self.assertIn(unit.name,site.busy)
            self.assertIn(unit.name,claim)
            self.assertIn(unit.name,transactions[-1])
            self.assertIn('leg_commit_ns',job)
            future = Future()
            launches.append((job['id'],future))
            return future

        def persist(job, state, **changes):
            self.assertEqual(state, 'sending')
            self.assertEqual(len(changes['segments']), 1)
            pending.append(job['vehicle'])
            job.update(changes)

        class RecordingStore:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                if exc_type is None:
                    transactions.append(tuple(pending))
                    pending.clear()

        def select(rows, idle, areas, moving, stops, waits, batch):
            for j in rows:
                site.dispatch_leg(j,SimpleNamespace(name=j['vehicle']),batch)
            site.flush_grants(batch)

        site.start_committed, site.write_job, site.select_pending = submit, persist, select
        def orders(count):
            return [dict(id=str(i), vehicle='V'+str(i), kind='move', yield_order='case'+str(i),
                         legs=[[('start','home')]], leg=0, grant='g'+str(i), spec=dict(target='home'))
                    for i in range(count)]

        site.db = RecordingStore()
        senders = site.grant_pending(orders(10), {}, {}, set(), [], {}, departures=True)
        self.assertEqual(list(map(len, transactions)), [10])
        self.assertEqual(list(senders),[f for _,f in launches])
        self.assertEqual(len({id(f) for f in senders}),10)
        # Bound one group to the pool. Unrelated admissions keep their
        # original six-job commit window and do not request this handoff.
        launches.clear()
        transactions.clear()
        site.busy.clear()
        wave = site.grant_pending(orders(18), {}, {}, set(), [], {}, departures=True)
        self.assertEqual(list(map(len, transactions)), [16, 2])
        self.assertEqual(len(wave),18)
        launches.clear()
        transactions.clear()
        site.busy.clear()
        ordinary = orders(10)
        for job in ordinary:
            job.pop('yield_order')
        self.assertIsNone(site.grant_pending(ordinary, {}, {}, set(), [], {}))
        self.assertEqual(list(map(len, transactions)), [6, 4])
        self.assertEqual(len(launches),10)

        # A failed commit can never reveal an uncommitted motion to a worker.
        @contextmanager
        def broken():
            yield
            raise OSError('commit failed')

        launches.clear()
        site.busy.clear()
        site.db = broken()
        with self.assertRaises(OSError):
            site.grant_pending(orders(10), {}, {}, set(), [], {}, departures=True)
        self.assertFalse(launches)
        self.assertFalse(site.busy)
        self.assertEqual(len(pending),10)

    def test_coordinator_keeps_controls_unlocked_during_the_bounded_handoff(self):
        import threading
        from unittest.mock import patch
        from concurrent.futures import Future
        from field.robokit_fleet import RoboKitFleet

        q = RoboKitFleet.__new__(RoboKitFleet)
        q.stop, q.arrival = threading.Event(), threading.Event()
        q.lock = threading.Lock()
        q.arrival.set()
        q.error, q.fork_request = '', False
        q.feedback_change = threading.Condition(q.lock)
        q.can_run = lambda: True
        q.record_sends = lambda: None
        q.check_jobs = lambda jobs: {}
        q.open_jobs = lambda: []
        active = [Future(), Future()]
        def arbitrate(jobs):
            if seen:
                q.stop.set()
                return
            q.arrival.set()
            return active

        q.arbitrate = arbitrate
        seen = []
        def handoff(futures, timeout):
            seen.append((futures, q.lock.locked(), timeout))

        with patch('field.robokit_fleet.wait_for_workers', side_effect=handoff):
            q.run()
        self.assertEqual(len(seen),1)
        self.assertEqual(seen[0][:2],(active,False))
        self.assertGreater(seen[0][2],0)
        self.assertLess(seen[0][2],.07)
        self.assertFalse(any(f.done() or f.cancelled() for f in active))

    def test_stop_prefix_uses_exact_immutable_mask_only_to_the_last_safe_stop(self):
        from field.robokit_roads import CellMask, Roads

        nodes = 'AHJKLMZ'
        edges = list(zip(nodes, nodes[1:]))
        zones = [CellMask({(0, 0), (2, 2)}), CellMask({(1, 2)}),
                 CellMask({(2, 3)}), CellMask({(5, 4)}), CellMask({(8, 5)}), CellMask({(9, 0)})]
        roads = Roads(dict(stations=dict.fromkeys(nodes), edges=[]), dict(advancedPointList=[]), None)
        roads.zones = dict(zip(edges, zones))
        roads.transit = set(nodes) - {'L'}
        mask = {('obstacles', 0): CellMask({(1, 1)}), 'V1': zones[0], ('capacity', 0): {(8, 5)}}
        legs, claim = roads.approach(edges, 'HLJMZ', mask, 'V1')
        self.assertEqual(legs, [edges[:2]])
        self.assertEqual(claim, set().union(*zones[:2]))
        self.assertIsInstance(claim, CellMask)
        self.assertEqual(claim.bounds, (0, 2, 0, 2))
        self.assertIsNone(roads.approach(edges, 'LMZ', mask, 'V1'))
        self.assertIsNone(roads.approach(edges, nodes, dict(mask, V2={(2, 2)}), 'V1'))
        self.assertIsNone(roads.approach(edges, 'Z', {}, 'V1'))
        self.assertIsNone(roads.approach(edges[:1], nodes, {}, 'V1'))
        self.assertEqual(roads.zones, dict(zip(edges, zones)))

    def test_detour_holds_only_current_section_and_parked_destination(self):
        from field.robokit_fleet import sweep
        from field.robokit_roads import Roads

        marks = {s: (i*10, 0) for i, s in enumerate('AHKJB')}
        edges = list(zip('AHKJ', 'HKJB'))
        graph = dict(stations=marks, edges=[
            {'from': a, 'to': b, 'points': [marks[a], marks[b]]} for a, b in edges
        ])
        doc = dict(advancedPointList=[dict(instanceName=n, className='LocationMark') for n in marks])
        roads = Roads(graph, doc, sweep)
        self.assertIsNone(roads.detour_windows(edges, []))
        self.assertIsNone(roads.detour_windows(edges, ['A', 'B']))
        roads.transit.remove('K')
        self.assertIsNone(roads.detour_windows(edges, ['K']))
        roads.transit.add('K')
        route = roads.detour_windows(edges, ['H', 'J'])
        start = dict(kind='move', spec=dict(target='B'), state='executing', vehicle='V1', grant='g', map_id=1,
                     windows=route, start='A', goals=['H'], gate='H', leg=0, legs=route[:1],
                     segments=[dict(source_id='A', id='H', task_id='one')], progress=[2])
        self.assertEqual(roads.held(start), roads.cells('A', 'H') | roads.stop_cells('B'))
        self.assertTrue(roads.held(start).isdisjoint(roads.stop_cells('K')))
        proof = dict(vehicle='V1', grant='g', map_id=1, leg=0, station='H', stopped_ns=100, segments=['one'])
        parked = dict(start, state='holding', progress=[4], cleared_windows=[proof])
        self.assertEqual(roads.held(parked), roads.stop_cells('H') | roads.stop_cells('B'))
        self.assertEqual(roads.held(dict(parked, state='unknown')), roads.held(parked))
        for key, value in dict(vehicle='V2', grant='old', map_id=2, leg=1, station='K', stopped_ns=0,
                               segments=['other']).items():
            with self.subTest(field=key), self.assertRaises(ValueError):
                roads.held(dict(parked, cleared_windows=[dict(proof, **{key: value})]))
        for update in (dict(progress=[2]), dict(kind='charge'), dict(kind='transport'), dict(yield_order='case'),
                       dict(goals=['K']), dict(segments=[dict(source_id='A', id='K', task_id='one')]),
                       dict(windows=[route[0], [['J', 'B']]]), dict(windows=[*route, [['B', 'A']]])):
            with self.subTest(update=update), self.assertRaises(ValueError):
                roads.held(dict(parked, **update))
        crossing = dict(parked, state='sending', progress=[], legs=route[:2], goals=['H', 'J'], gate='J', leg=1,
                        completed_legs=[parked['segments']], segments=[
                            dict(source_id=a, id=b, task_id=str(n)) for n, (a, b) in enumerate(route[1])
                        ])
        claim = roads.held(crossing)
        self.assertEqual(claim, roads.cells('H', 'K') | roads.cells('K', 'J') | roads.stop_cells('B'))
        self.assertTrue(claim.isdisjoint(roads.stop_cells('A')))

    def test_waiting_line_matches_full_prefix_scan_with_mixed_occupancies(self):
        from field.robokit_roads import CellMask, Roads

        rng = random.Random(694)
        for _ in range(300):
            nodes = list(range(rng.randrange(2, 13)))
            edges = list(zip(nodes, nodes[1:]))
            roads = Roads(dict(stations=dict.fromkeys(nodes), edges=[]), dict(advancedPointList=[]), None)
            roads.transit = {k for k in nodes if rng.randrange(5)}
            stops = {k for k in nodes if rng.randrange(2)}
            roads.zones = {e: CellMask((rng.randrange(-6, 7), rng.randrange(-6, 7))
                                      for _ in range(rng.randrange(1, 6))) for e in edges}
            occupied = {'V1': roads.zones[edges[0]]}
            for name, cls in [('V2', set), (('case', 0), CellMask), (('capacity', 1), frozenset)]:
                occupied[name] = cls((rng.randrange(-6, 7), rng.randrange(-6, 7)) for _ in range(5))
            expected = None
            for i in range(1, len(edges)):
                zone = set().union(*[set(roads.zones[e]) for e in edges[:i]])
                if any(zone & set(claim) for name, claim in occupied.items() if name != 'V1'):
                    break
                if nodes[i] in stops and nodes[i] in roads.transit:
                    expected = ([edges[:i]], zone)
            self.assertEqual(roads.approach(edges, stops, occupied, 'V1'), expected)

    def test_uncached_reach_keeps_the_extended_disc_until_retracted(self):
        from field.robokit_fleet import sweep, zone
        from field.robokit_roads import Roads

        geo = dict(
            stations={'A': (-10, 0), 'B': (0, 0)},
            edges=[{'from': 'A', 'to': 'B', 'points': [(-10, 0), (0, 0)]}],
        )
        roads = Roads(geo, dict(advancedPointList=[]), sweep)
        extension = dict(operation='ForkForward', fork_dist=0.16)
        home = dict(operation='ForkForward', fork_dist=0.0)
        job = dict(
            start='A',
            kind='chain',
            leg=0,
            goals=['B', 'B'],
            legs=[[('A', 'B')], [('SELF_POSITION', 'SELF_POSITION')]],
            segments=[dict(source_id='A', id='B', **extension)],
            spec=dict(work=dict(options=[extension, home])),
        )
        other = zone([(1.5, 5.0)])
        self.assertTrue(roads.cells('A', 'B').isdisjoint(other))
        roads.MAX_HELD_CELLS = 0
        self.assertFalse(roads.held(job).isdisjoint(other))
        self.assertFalse(roads.remaining)
        job.update(leg=1, segments=[dict(source_id='SELF_POSITION', id='SELF_POSITION', **home)])
        self.assertFalse(roads.held(job).isdisjoint(other))
        with self.assertRaisesRegex(ValueError, '收回授权'):
            roads.held(dict(job, legs=[job['legs'][0], [('A', 'B')]], segments=[dict(source_id='A', id='B')]))

    def test_cached_sweep_identical_on_negative_turning_and_half_cells(self):
        from field.robokit_fleet import sweep, zone

        rng = random.Random(81492)
        paths = [
            [(0.25, 0.75), (-0.25, -0.75), (-0.25, -0.75)],
            [(0.0, 0.0)],
            [(10.0, 5.0), (13.0, 5.0), (13.0, -6.0)],
        ]
        paths.extend(
            [[(rng.uniform(-9.0, 9.0), rng.uniform(-9.0, 9.0)) for _ in range(5)] for _ in range(50)]
        )
        for path in paths:
            points = []
            for a, b in zip(path, path[1:]):
                n = max(1, math.ceil(math.dist(a, b) / 0.25))
                points.extend(
                    [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n)]
                )
            points.append(path[-1])
            self.assertEqual(sweep([dict(points=path)]), zone(points))

    def test_exact_occupancy_and_broad_phase_agree_on_intersections_and_boundaries(self):
        from field.robokit_roads import CellMask

        rng = random.Random(3794)
        samples = [set(), {(-2, 0), (0, 0)}, {(0, 0), (1, 0)}, {(-4, 0), (4, 0)}, {(0, 4), (0, -4)}]
        samples.extend(
            {(rng.randint(-12, 12), rng.randint(-9, 9)) for _ in range(rng.randrange(50))} for _ in range(95)
        )
        masks = [CellMask(sample) for sample in samples]
        for i, mask in enumerate(masks):
            parts = masks[max(0, i - 3) : i + 1]
            expected = set().union(*samples[max(0, i - 3) : i + 1])
            combo = CellMask.combine(parts)
            self.assertEqual(expected, combo)
            self.assertEqual(CellMask.combine([expected]), combo)
            for n, other in enumerate(masks):
                self.assertEqual(mask.isdisjoint(other), samples[i].isdisjoint(samples[n]))
                self.assertEqual(combo.isdisjoint(other), expected.isdisjoint(samples[n]))
                self.assertEqual(other.isdisjoint(combo), samples[n].isdisjoint(expected))
        self.assertEqual(CellMask.combine([]), set())

    def test_shortest_valid_path_avoids_shorter_intervening_ap(self):
        from common.maps import shortest_edges
        from field.robokit_roads import Roads

        edges = [
            dict(zip(('from', 'to', 'length'), x))
            for x in [('A', 'P', 1.0), ('P', 'B', 1.0), ('A', 'L', 3.0), ('L', 'B', 4.0)]
        ]
        geo = dict(stations=dict.fromkeys('ABLP'), edges=edges)
        doc = dict(
            advancedPointList=[
                dict(instanceName=n, className='LocationMark' if n != 'P' else 'ActionPoint')
                for n in geo['stations']
            ]
        )
        roads = Roads(geo, doc, lambda edges: set())
        self.assertEqual(shortest_edges(geo, 'A', 'B'), edges[:2])
        self.assertEqual(
            shortest_edges(geo, 'A', 'B', outgoing=roads.forward, transit=roads.transit), edges[2:]
        )

    def test_compact_tracks_reject_wrong_vehicle_gaps_and_out_of_grant_movement(self):
        from robokit_track_audit import Reader
        import io
        import struct

        def reader(rows, number=1, tail=b''):
            raw = (
                struct.pack('<4sI', b'RKT1', number) + b''.join(struct.pack('<Qdd', *r) for r in rows) + tail
            )
            return Reader(io.BytesIO(raw), 1, (10, 'A'), [(20, 50, 'A', 'B')], {'A': (0, 0), 'B': (4, 0)})

        valid = [(10, 0, 0), (20, 0, 0), (30, 2, 0), (50, 4, 0)]
        r = reader(valid)
        self.assertEqual(r.take(25)[-1], (25, 1.0, 0.0))
        self.assertEqual(r.take(40), [(25, 1.0, 0.0), (30, 2.0, 0.0), (40, 3.0, 0.0)])
        self.assertEqual(r.take(56)[-1], (56, 4.0, 0.0))
        with self.assertRaisesRegex(ValueError, 'header'):
            reader(valid, number=3)
        with self.assertRaisesRegex(ValueError, 'partial'):
            reader(valid, tail=b'a').take(90)
        for item in [(30, 2, 0.5), (30, -0.001, 0), (30, 4.5, 0), (29, float('nan'), 0), (19, 0, 0)]:
            with self.assertRaises(ValueError):
                reader(valid[:2] + [item] + valid[-1:]).take(90)
        with self.assertRaises(ValueError):
            reader(valid + [(80, 3, 0)]).take(90)

    def test_conflict_episode_merges_overlapping_periods_only_on_same_corridor(self):
        from robokit_shift_audit import distinct, zone_id

        self.assertEqual(distinct({1: [(0, 10), (2, 4), (9, 11), (12, 17)], 2: [(2, 6)]}), 3)
        self.assertEqual(zone_id([['N3', 'M3']]), 3)
        self.assertEqual(zone_id([['H6', 'J6']]), 1)
        self.assertIsNone(zone_id([['P3', 'A4']]))

    def test_continuous_crossing_between_samples(self):
        first = [(1, -10, 0), (101, 10, 0)]
        across = [(1, 0, -10), (101, 0, 10)]
        distance, stamp, n = closest(first, across)
        self.assertEqual((distance, stamp, n), (0, 51, 1))
        late = [(1, 0, -10), (101, 0, -10), (201, 0, 10)]
        self.assertEqual(closest([(1, -10, 0), (101, 10, 0), (201, 10, 0)], late)[0], 10)

    def test_no_negative_weights_or_departure_tuning(self):
        for change in (
            dict(normal_wait_s=True),
            dict(energy_per_m=0),
            dict(reserve_soc=0.01),
            dict(weights=dict(travel=1, congestion=-1, energy=1)),
            dict(mode='operator_override'),
        ):
            with self.assertRaises(ValueError):
                checked_policy(change)

    def test_old_priority_orders_precede_later_rush(self):
        cfg = checked_policy(dict(normal_wait_s=30))
        low = dict(priority=-100, created=1.0, kind='move')
        rush = dict(priority=100, created=29.0, kind='move', urgent='now')
        self.assertLess(business_rank(rush, 30, cfg)[0], business_rank(low, 30, cfg)[0])
        self.assertGreater(business_rank(rush, 31, cfg)[0], business_rank(low, 31, cfg)[0])
        self.assertLess(
            business_rank(dict(low, kind='return'), 62, cfg)[0],
            business_rank(dict(rush, created=61), 62, cfg)[0],
        )
