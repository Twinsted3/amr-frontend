"""RoboKit endpoint, field isolation, lost receipts and resource regression."""
import errno
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
import random

from common.dispatch import Dispatch
from field.robokit_fleet import RoboKitFleet
from field.robokit_lab import check_route
from field.robokit_site import configuration
from field.robokit_tcp import frame
from sim.robokit_controller import Station, scan_map

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_trial import roster, layout, wait


class ProtocolTests(unittest.TestCase):
    def test_alarm_permits_require_one_valid_timestamp_key_and_agreeing_new_fields(self):
        from field.robokit_evidence import alarm_codes, check_alarms

        clear = dict(fatals=[], errors=[], warnings=[], notices=[])
        old = {'54900': 1697436477, 'desc': 'warning', 'times': 2}
        current = dict(old, code=54900, timestamp=1697436477, dataTime='2023-10-16T14:07:57.000+0800')
        for row in (old, current, dict(current, code=54900.0), dict(current, extra='unused')):
            self.assertEqual(alarm_codes([row]), {54900})
            check_alarms(dict(clear, warnings=[row]))
        for key in clear:
            with self.assertRaises(ValueError):
                check_alarms({k: v for k, v in clear.items() if k != key})
        for rows in (
            None, {}, [None], [True], [{}], [dict(code=54025)], [old, current],
            [dict(current, code=54025)], [dict(current, code='54900')], [dict(current, timestamp=False)],
            [dict(current, timestamp=1697436478)], [dict(current, times=True)], [dict(current, desc=None)],
            [{**old, '54900': False}], [{**old, '54013 ': 1}], [{**old, '54004': 1}],
            [{'５４０２５': 1, 'desc': 'stop', 'times': 1}],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_alarms(dict(clear, notices=rows))
        for code in (54004, 54013, 54025, 52900, 50100, 53001):
            row = {str(code): 1712458103, 'desc': 'safety', 'times': 1, 'code': code}
            for key in clear:
                with self.subTest(code=code, key=key), self.assertRaisesRegex(ValueError, str(code)):
                    check_alarms({**clear, key: [row]})

    def test_alarm_clear_needs_parseable_matching_codes(self):
        from types import SimpleNamespace
        from field.robokit_devices import expected_feedback

        def read(rows, op=4009, data=None):
            unit = SimpleNamespace(wire=SimpleNamespace(call=lambda api: dict(errors=rows, warnings=rows)))
            return expected_feedback(op, data or {}, unit)[0]

        alert = {'52900': 1712458103, 'code': 52900, 'times': 1, 'desc': 'error'}
        self.assertTrue(read([], 4009))
        self.assertTrue(read([alert], 4009, dict(error_codes=[52901])))
        self.assertFalse(read([alert], 4009, dict(error_codes=[52900])))
        self.assertTrue(read([alert], 4800))
        self.assertFalse(read([alert], 4801))
        for records in ([{}], [dict(code=52900)], [dict(alert, code=52901)], [alert, alert], [True], None):
            for op in (4009, 4800, 4801, 4802, 4803):
                with self.subTest(op=op, records=records):
                    self.assertFalse(read(records, op, dict(error_codes=[52900])))

    def test_active_position_samples_need_real_coordinates_and_consistent_heading(self):
        import math
        from field.robokit_evidence import matching_position, measured_position

        p = dict(x=0, y=0.0, angle=math.pi - 0.01, confidence=.8, current_station='A1')
        self.assertTrue(matching_position(p, dict(p, x=0.01, angle=-math.pi + 0.01, confidence=1)))
        for field in ('x', 'y', 'angle', 'confidence'):
            for value in (False, True, None, '0', float('inf'), float('nan'), [], {}):
                with self.subTest(field=field, value=value):
                    bad = {**p, field: value}
                    self.assertFalse(measured_position(bad))
                    self.assertFalse(matching_position(p, bad))
                    self.assertFalse(matching_position(bad, p))
            self.assertFalse(measured_position({k: v for k, v in p.items() if k != field}))
        for delta in (dict(confidence=.799), dict(confidence=1.01), dict(angle=0), dict(x=.09),
                      dict(current_station=None), dict(current_station='B1')):
            self.assertFalse(matching_position(p, {**p, **delta}))

    def test_peer_body_check_matches_direct_raster_near_rounding_boundaries(self):
        from field.robokit_fleet import body_clear, zone, sweep
        from field.robokit_roads import CellMask

        route = sweep([{'points': [(-3.25, -5.0), (7.75, 3.25), (10, -2.50)]}])
        with self.assertRaises(ValueError):
            body_clear(CellMask(), 0.0, 0.0)
        rng = random.Random(41928)
        centers = [(rng.uniform(-11, 18), rng.uniform(-14, 12)) for _ in range(350)]
        for x in [-7.75, -7.25, -3.25, -0.25, 0.25, 8.25, 14.75, 15.25]:
            for y in [-10.25, -9.75, -5.25, -0.25, 0.25, 3.75, 8.25]:
                for step in (-1e-8, 0.0, 1e-8):
                    centers.append((x + step, y - step))
        for claim in (route, CellMask(route)):
            for x, y in centers:
                self.assertEqual(body_clear(claim, x, y), route.isdisjoint(zone([(x, y)])), (x, y))

    def test_only_force_complete_unambiguous_plug_groups(self):
        from itertools import permutations, product
        from field.robokit_policy import forced_plug_groups

        # Exhaust connected graphs of three cars and three plugs, including
        # impossible covers and duplicate exits. Order of enumeration has no cost.
        subsets = [set(i for i in range(3) if mask & (1 << i)) for mask in range(1, 8)]
        checked = 0
        for choices in product(subsets, repeat=3):
            if len(set.union(*choices)) < 3:
                continue
            if any(choices[k].isdisjoint(choices[k - 1] | choices[k - 2]) for k in range(3)):
                continue
            matches = [v for v in permutations(range(3)) if all(p in c for p, c in zip(v, choices))]
            routes = {i: [(0, False, p, exit_id) for p in paths for exit_id in ('A', 'B')]
                      for i, paths in enumerate(choices)}
            expected = [dict(zip(matches[0], range(3)))] if len(matches) == 1 else []
            self.assertEqual(list(forced_plug_groups(routes)), expected)
            checked += 1
        self.assertEqual(checked, 205)

    def test_charging_preview_stops_at_the_shared_travel_time(self):
        from field.robokit_policy import Selection

        class Selector(Selection):
            def blocking(self, owner, claim, trial):
                return any(not claim.isdisjoint(held) for name, held in trial.items() if name != owner)

        policy = Selector()
        policy.performance = {
            car: dict(occupied_wait_s=15.0, empty_speed_mps=speed)
            for car, speed in [('a', 0.5), ('b', 1.0), ('c', 0.6)]
        }

        def choose(extra, claims):
            # 'a' must give up C1, 'b' must give up C2, and 'c' has no other exit.
            opts = [('a', [('C1', 16), ('F', 20)]), ('b', [('C2', 16), ('C1', 16 + extra)]), ('c', [('C2', 16)])]
            candidates = []
            for i, (name, data) in enumerate(opts):
                paths = [(cost, False, cp, name, frozenset((cp,))) for cp, cost in data]
                candidates.append((0.16 + 0.01 * i, len(data), name, name, 'low', True, paths))
            return policy.joint_plug_choices(candidates, claims, {'C2': [('c', candidates[-1][-1])]})

        areas = {'unrelated': frozenset(('D',))}
        self.assertEqual(set(choose(7, areas)), {'a', 'b', 'c'})
        self.assertEqual(areas, {'unrelated': frozenset(('D',))})
        self.assertFalse(choose(7.01, areas))
        self.assertFalse(choose(7, {'outside': frozenset(('F',))}))

    def test_charge_row_nearest_baseline_uses_an_adjacent_plug_and_the_same_exit(self):
        import math
        from robokit_energy_matrix import plant, row_request

        for shape, width in (('row4', 4), ('skew4', 4), ('row10', 10), ('skew10', 10)):
            with self.subTest(shape=shape):
                doc, plugs = plant(2 * width, shape)
                sites = {s['instanceName']: (s['pos']['x'], s['pos']['y']) for s in doc['advancedPointList']}
                edges = {(e['startPos']['instanceName'], e['endPos']['instanceName'])
                         for e in doc['advancedCurveList']}
                self.assertEqual(len(set(plugs)), 2 * width)
                for index in range(1, 2 * width + 1):
                    start = f'A{index}'
                    choices = {p: math.dist(sites[start], sites[p]) for p in plugs if (start, p) in edges}
                    soc, cp = row_request(index, width)
                    self.assertEqual(choices[cp], min(choices.values()))
                    self.assertIn((cp, start), edges)
                    self.assertAlmostEqual(soc, 0.19 - ((-index) % width) * 0.01)
                with self.assertRaises(ValueError):
                    plant(width + 2, shape)

    def test_unknown_foreign_status_does_not_mean_idle(self):
        segments = [dict(task_id='ours', source_id='A', id='B')]
        for code in (0, 7, 404):
            with self.subTest(code=code):
                state = dict(
                    task_status_list=[dict(task_id='ours', status=4), dict(task_id='other', status=code)]
                )
                self.assertFalse(check_route(state, segments, [4]))

    def test_order_and_current_path(self):
        segments = [dict(task_id=str(i), source_id=a, id=b) for i, (a, b) in enumerate(zip('AMN', 'MNC'))]
        rows = [dict(task_id=str(i), status=code) for i, code in enumerate((2, 1, 1))]
        state = dict(task_status_list=rows, source_name='A', target_name='M')
        self.assertTrue(check_route(state, segments, [2, 1, 1]))
        self.assertFalse(
            check_route(dict(state, task_status_list=[rows[0], rows[2], rows[1]]), segments, [2, 1, 1])
        )
        with self.assertRaises(ValueError):
            check_route(dict(state, target_name='X'), segments, [2, 1, 1])

    def test_map_body_limit(self):
        body = dict(data='a' * 2_100_000)
        self.assertGreater(len(frame(2, 1, 4010, body)), 2_000_000)
        with self.assertRaises(ValueError):
            frame(2, 1, 3066, body)

    def test_config_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'config'
            cfg = roster(2)
            for k, v in [('base', 24004), ('device', 'DEV-1'), ('host', '192.168.50.1'), ('version', True)]:
                row = cfg['vehicles'][1]
                original = row[k]
                row[k] = v
                p.write_text(json.dumps(cfg))
                with self.assertRaises(ValueError):
                    configuration(p)
                row[k] = original


class SiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.peers = []
        self.site = None
        self.addCleanup(self.close)
        self.db = Dispatch(Path(self.temp.name) / 'console.db', None, local_executor=False)

    def close(self):
        if self.site:
            self.site.close()
        for s in self.peers:
            s.close()
        self.db.db.close()

    def start(self, n=1, write=True, speed=16, drop=False, auto=False, profiles=None):
        for attempt in range(15):
            self.base = random.randrange(20000, 32000)
            try:
                for i in range(n):
                    self.peers.append(Station(self.base + 100 * i, i + 1, speed=speed, drop_reply=drop))
                break
            except OSError as exc:
                for peer in self.peers:
                    peer.close()
                self.peers.clear()
                if exc.errno not in (errno.EADDRINUSE, 10048) or attempt == 14:
                    raise
        self.cfg = roster(n, self.base)
        for row, options in zip(self.cfg['vehicles'], profiles or []):
            row.update(options)
        self.cfg['auto_charge'] = auto
        self.peer = self.peers[0].peer
        self.site = RoboKitFleet(self.db, self.cfg, write)
        wait(lambda: self.site.health()['online'] == n)
        if write:
            self.acquire()

    def acquire(self):
        for name in self.site.units:
            self.op('acquire', name)
        wait(lambda: all(x['owned'] for x in self.site.snapshot()['vehicles'].values()))

    def recent_history(self, with_events):
        self.start(write=False)
        db = self.db.db
        states = ('succeeded', 'failed', 'cancelled', 'rejected')
        orders = [(f'history-{i}', states[i % 4]) for i in range(4096)]
        # Count SQLite operations rather than timing a particular disk or CPU.
        blocks = 0

        def progress():
            nonlocal blocks
            blocks += 1
            return 0

        with self.site.lock:
            with self.db.lock, db:
                db.executemany(
                    'INSERT INTO rk_jobs(id,state,priority,body) VALUES (?,?,?,?)',
                    [(key, state, i % 3, json.dumps(dict(id=key, state=state)))
                     for i, (key, state) in enumerate(orders)],
                )
                # The very first order finished last, after all later submissions.
                if with_events:
                    db.executemany('INSERT INTO rk_events(job,event) VALUES (?,?)', orders[1:])
                db.execute('INSERT INTO rk_events(job,event) VALUES (?,?)', orders[0])
                db.execute("INSERT INTO rk_events(job,event) VALUES ('history-1','succeeded')")
                db.execute("INSERT INTO rk_events(job,event) VALUES ('','failed')")
            db.set_progress_handler(progress, 100)
            try:
                tasks = self.site.snapshot()['tasks']
            finally:
                db.set_progress_handler(None, 0)
        self.assertEqual([(t['id'], t['state']) for t in tasks], [orders[0], *orders[:-30:-1]])
        self.assertLess(blocks, 100, 'state polling scanned the closed order history')

    def test_cas_task_history_is_bounded_read_only_and_does_not_override_trace(self):
        self.recent_history(True)
        summary = self.site.history({'view': ['tasks'], 'limit': ['100']})
        self.assertTrue(summary['more'])
        self.assertEqual([j['id'] for j in summary['jobs']], [f'history-{n}' for n in range(4095, 3995, -1)])
        self.assertTrue(all(j['archived'] and not j['confirmed'] for j in summary['jobs']))
        older=self.site.history({'view':['tasks'],'limit':['100'],'before':[str(summary['before'])]})
        self.assertEqual([j['id'] for j in older['jobs']], [f'history-{n}' for n in range(3995,3895,-1)])
        self.assertNotIn('archived', self.site.history({'id': ['history-1']})['jobs'][0])
        for query in ({'view': ['tasks'], 'id': ['history-1']}, {'view': ['other']},
                      {'view': ['tasks', 'tasks']}, {'view': ['tasks'], 'limit': ['101']}):
            with self.assertRaises(ValueError):
                self.site.history(query)

    def test_archive_distinguishes_support_and_checks_current_vehicle_receipt(self):
        from field.robokit_orders import summary_order
        sent=dict(grant='old',vehicle='V1',reply_ns=10)
        row=dict(vehicle='V11',grant='new',spec=dict(target='A11'),wire_sends=[sent])
        summary=lambda **extra:summary_order(json.dumps(dict(row,**extra)))
        self.assertFalse(summary()['confirmed'])
        self.assertFalse(summary(grant='old')['confirmed'])
        self.assertFalse(summary(vehicle='V1')['confirmed'])
        self.assertTrue(summary(vehicle='V1',grant='old')['confirmed'])
        feedback=dict(grant='new',vehicle='V11',feedback_ns=13)
        self.assertFalse(summary(wire_sends=[dict(feedback,feedback_states=[4,5,6])])['confirmed'])
        self.assertTrue(summary(wire_sends=[dict(feedback,feedback_states=[4,2,1])])['confirmed'])
        self.assertIsNone(summary()['system_task'])
        self.assertEqual(summary(yield_order='other')['system_task'],'腾位')
        self.assertEqual(summary(energy={'reason':'low'})['system_task'],'补能')

    def test_state_poll_starts_at_latest_valid_terminal_event(self):
        self.recent_history(True)

    def test_state_poll_backfills_missing_legacy_events_without_a_history_sort(self):
        self.recent_history(False)

    def filtered_pages(self, legacy):
        db = self.db.db
        if legacy:
            with db:
                db.execute(
                    'CREATE TABLE rk_jobs(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,state TEXT,priority INTEGER,body TEXT)'
                )
                db.execute('CREATE INDEX rk_open ON rk_jobs(state,priority DESC,seq)')
        else:
            self.start(write=False)
        with self.db.lock, db:
            orders = [(str(i), 'succeeded' if i % 5 else 'failed') for i in range(1, 4097)]
            db.executemany(
                'INSERT INTO rk_jobs(id,state,priority,body) VALUES (?,?,?,?)',
                [(key, state, int(key) % 7, json.dumps(dict(id=key, state=state))) for key, state in orders],
            )
        if legacy:
            self.start(write=False)
        blocks = 0

        def progress():
            nonlocal blocks
            blocks += 1
            return 0

        with self.site.lock, self.db.lock:
            db.set_progress_handler(progress, 100)
            try:
                page = self.site.history({'state': ['succeeded']})
                older = self.site.history({'state': ['succeeded'], 'before': [str(page['before'])]})
                missing = self.site.history({'state': ['rejected']})
            finally:
                db.set_progress_handler(None, 0)
        expected = [key for key, state in reversed(orders) if state == 'succeeded']
        self.assertEqual([r['id'] for r in page['jobs'] + older['jobs']], expected[:50])
        self.assertEqual((page['before'], older['before']), (int(expected[24]), int(expected[49])))
        self.assertEqual(missing, {'jobs': [], 'before': None})
        self.assertLess(blocks, 100, 'filtered history sorted the full backlog under the dispatch lock')

    def test_history_pages_keep_sequence_order_across_priorities(self):
        self.filtered_pages(False)

    def test_history_pages_from_a_database_with_the_older_priority_index(self):
        self.filtered_pages(True)

    def op(self, op, vehicle='V1', **args):
        return self.site.operate(dict(op=op, vehicle=vehicle, **args))

    def add(self, doc):
        return self.db.add_map(doc, allow_empty=True, warehouse='DEMO')['id']

    def provision(self, n=1, shared=False):
        self.mid = self.add(layout(n, shared))
        self.site.apply(self.mid)
        for i in range(1, n + 1):
            self.op('locate', f'V{i}', station=f'A{i}', angle=0.1, map_id=self.mid)
        wait(lambda: self.site.health()['dispatch_ready'])

    def submit(self, *orders):
        self.site.request(dict(orders=list(orders), map_id=self.mid), time.perf_counter_ns())

    def task(self, state, key='test', timeout=10):
        return wait(
            lambda: next(
                (j for j in self.site.snapshot()['tasks'] if j['id'] == key and j['state'] == state), None
            ),
            timeout,
        )

    def control(self, op):
        self.site.request(dict(id='test', operation=op), time.perf_counter_ns())

    def test_read_only(self):
        self.start(write=False)
        self.assertEqual(self.op('maps')['maps'], [])
        for op in ['scan', 'acquire', 'soft_stop', 'jog', 'fork', 'release']:
            with self.assertRaises(ValueError):
                self.op(op)
        self.assertFalse(self.peer.owner)
        self.assertEqual(self.peer.calls[4005], 0)

    def test_standby_is_exclusive_and_no_motion_case_has_no_false_send(self):
        self.start()
        self.provision()
        self.submit(dict(id='test', target='A1', type='standby', wait_s=0), dict(id='next', target='B1'))
        j = self.task('standby')
        self.assertNotIn('output_ns', j)
        self.assertEqual(self.peer.calls[3066], 0)
        self.task('queued', 'next')
        action = dict(
            operation='finish_standby',
            id='test',
            robot='V1',
            grant=j['grant'],
            revision=j['revision'],
            map_id=self.mid,
            confirm=True,
        )
        for change in (
            dict(map_id=True),
            dict(robot='V2'),
            dict(revision=j['revision'] - 1),
            dict(grant='stale'),
        ):
            with self.assertRaises(ValueError):
                self.site.request(dict(action, **change), time.perf_counter_ns())
        self.site.request(action, time.perf_counter_ns())
        self.assertTrue(self.task('succeeded')['woken'])
        self.task('succeeded', 'next')
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(self.site.history(dict(id=['test']))['intents'], [])
        with self.assertRaises(ValueError):
            self.site.history(dict(limit=['101']))

    def test_queued_revision_and_original_request_survive_change(self):
        self.start()
        self.provision(shared=True)
        spec = dict(id='test', target='B1', model='restricted')
        self.submit(spec)
        j = self.task('queued')
        body = dict(
            operation='replace', id='test', revision=j['revision'], map_id=self.mid, target='N', confirm=True
        )
        self.site.request(body, time.perf_counter_ns())
        with self.assertRaises(ValueError):
            self.site.request(dict(body, target='M'), time.perf_counter_ns())
        self.submit(spec)
        self.assertEqual(self.task('queued')['goals'], ['N'])
        with self.assertRaises(ValueError):
            self.submit(dict(spec, target='N'))
        self.control('cancel')
        self.assertEqual(self.site.history(dict(id=['test']))['jobs'][0]['original_spec'], spec)
        self.assertEqual(self.peer.calls[3066], 0)

    def test_refused_device_write_is_durable_and_not_repeatable(self):
        self.start(profiles=[dict(interfaces=['io'])])
        self.provision()
        self.peer.unsupported.add(6001)
        data = dict(
            action='output',
            parameters=dict(id=1, status=True),
            ticket='one-output',
            map_id=self.mid,
            revision=self.site.revision,
            confirm=True,
        )
        with self.assertRaises(ValueError):
            self.op('device', **data)
        with self.db.lock:
            row = self.db.db.execute(
                "SELECT state,sequence FROM rk_device_ops WHERE ticket='one-output'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], 'rejected')
        self.assertIsInstance(row[1], int)
        self.peer.unsupported.remove(6001)
        with self.assertRaisesRegex(ValueError, '编号已使用'):
            self.op('device', **data)
        self.assertTrue(self.op('device', **dict(data, ticket='new-output'))['confirmed'])

    def test_pickup_address_is_not_cargo_evidence(self):
        self.start(speed=1)
        self.provision()
        self.submit(dict(id='test', type='transport', pickup='P', target='D', exit='B1'))
        job = self.task('executing')
        history = self.site.history({'id': ['test']})
        self.assertEqual(history['cargo'], [])
        for current in (job, history['jobs'][0]):
            custody = current['custody']
            self.assertEqual((custody['state'], custody['station']), ('pickup_pending', 'P'))
            self.assertIsNone(custody['holder'])
            self.assertEqual(custody['grant'], job['grant'])

    def test_older_unconfirmed_holder_is_not_a_receipt(self):
        from field.robokit_orders import public_order

        for status, holder in [('pickup_pending', 'P'), ('mismatch', 'V1')]:
            source = dict(custody=dict(state=status, holder=holder, vehicle='V1', station='P', round=2))
            view = public_order(source)
            self.assertEqual(view['custody'], dict(source['custody'], holder=None))
            self.assertEqual(source['custody']['holder'], holder)
        for status, holder in [('aboard', 'V1'), ('dropoff_pending', 'V1'), ('at_station', 'D')]:
            job = dict(custody=dict(state=status, holder=holder))
            self.assertEqual(public_order(job)['custody']['holder'], holder)

    def test_loaded_resume_rejects_unverified_or_unrelated_custody(self):
        self.start()
        controller = self.site.units['V1']
        job = dict(kind='transport', grant='original', leg=1, phases=['pickup', 'dropoff', 'exit'])
        proof = dict(state='aboard', grant='original', holder='V1', vehicle='V1')
        for change in (
            dict(state='pickup_pending'), dict(state='mismatch'), dict(state='at_station'),
            dict(grant='different'), dict(holder='V2'), dict(vehicle='V2'), dict(state=None),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, '带货归属不符'):
                self.site.resume_evidence(dict(job, custody=dict(proof, **change)), controller, {}, [])
        self.assertEqual(self.peer.calls[3002], 0)

    def test_cargo_typed_tags_and_reservation(self):
        from field.robokit_cargo import tag_matches

        for tags in ([True], [1.0], ['1'], None, [1, 1]):
            self.assertFalse(tag_matches(tags, [1]))
        self.assertTrue(tag_matches([1], [1]))
        self.start()
        self.provision()
        spec = dict(id='test', type='transport', pickup='P', target='D', exit='B1')
        for extra in (
            {'handover': dict(station='D', exit='B1', robot='V1', rfid=1)},
            {'additional': []},
            {'additional': [dict(pickup='B1', target='D')]},
        ):
            with self.assertRaises(ValueError):
                self.submit(dict(spec, **extra))
        self.assertFalse(self.site.open_jobs())
        self.assertEqual(self.peer.calls[3066], 0)

    def test_legacy_location_and_combined_load_require_opt_in(self):
        self.start(
            profiles=[
                dict(
                    interfaces=['localization'],
                    map_transfer='combined',
                    legacy_location=True,
                    map_suffix='.smap',
                )
            ]
        )
        self.peer.needs_location_confirmation = True
        self.provision()
        self.assertEqual([self.peer.calls[k] for k in (2025, 4010, 2022, 1302, 2003)], [1, 0, 0, 1, 1])
        self.submit(dict(id='test', target='B1'))
        self.task('succeeded')

    def test_cannot_defer_road_closure_across_unissued_sections(self):
        from unittest.mock import patch

        self.start(profiles=[dict(interfaces=['routes'])])
        self.provision()
        request = dict(operation='close_path', map_id=self.mid, path='A1-B1', confirm=True, defer=True)
        before = self.peer.calls[3059]
        # Existing authorities must be able to clear without a new arbitration
        # pass. Otherwise a deferred closure would prevent its own prerequisite.
        for field in ('gate', 'approach_stop', 'bay_pair'):
            job = dict(vehicle='V1', state='executing', **{field: 'reserved'})
            with self.subTest(field=field), self.site.lock, patch.object(self.site, 'open_jobs', return_value=[job]):
                with self.assertRaisesRegex(ValueError, '清场'):
                    self.site.request(request, time.perf_counter_ns())
                self.assertFalse(self.site.deferred_path)
                self.assertFalse(self.site.closure_pending)
                self.assertEqual(self.peer.calls[3059], before)

    def test_partial_closure_recovery_without_reapplying_first_vehicle(self):
        self.start(n=2, profiles=[dict(interfaces=['routes'])] * 2)
        self.provision(n=2)
        self.peers[1].peer.unsupported.add(3059)
        body = dict(operation='close_path', map_id=self.mid, path='A1-B1', confirm=True)
        with self.assertRaises(ValueError):
            self.site.request(body, time.perf_counter_ns())
        self.assertEqual(self.peer.equipment.disabled, {'A1-B1'})
        self.assertTrue(self.site.snapshot()['path_pending'])
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 2 and all(not x.peer.owner for x in self.peers))
        self.acquire()
        self.assertFalse(self.site.health()['dispatch_ready'])
        self.peers[1].peer.unsupported.remove(3059)
        calls = self.peer.calls[3059]
        self.site.request(body, time.perf_counter_ns())
        self.assertEqual(self.peer.calls[3059] - calls, 2)
        self.submit(dict(id='test', target='B1', robot='V1'))
        self.task('queued')
        time.sleep(0.3)
        self.assertEqual(self.peer.calls[3066], 0)
        self.site.request(dict(body, operation='open_path'), time.perf_counter_ns())
        self.task('succeeded')

    def test_3068_truncation_waits_for_confirmed_stop(self):
        self.start(profiles=[dict(interfaces=['routes'])], speed=3)
        self.provision(shared=True)
        self.submit(dict(id='test', target='B1'))
        self.task('executing')
        self.control('pause')
        paused = self.task('paused')
        cut = paused['segments'][0]
        body = dict(operation='stop_after', id='test', grant=paused['grant'], task_id=cut['task_id'])
        with self.assertRaises(ValueError):
            self.site.request(dict(body, grant='old'), time.perf_counter_ns())
        self.site.request(body, time.perf_counter_ns())
        self.task('paused')
        self.control('resume')
        job = self.task('cancelled')
        self.assertEqual(job['progress'], [4, 6, 6])
        self.assertEqual(self.peer.station, cut['id'])
        self.assertEqual(self.peer.calls[3068], 1)
        self.assertFalse(self.peer.calls[3067])

    def test_capability_rejections_and_model_filter(self):
        self.start(profiles=[dict(features=[], capacity_kg=750)])
        self.provision()
        with self.assertRaises(ValueError):
            self.op('fork', height=0.2)
        with self.assertRaises(ValueError):
            self.op('rotate', amount=10)
        with self.assertRaises(ValueError):
            self.submit(dict(id='unsafe', type='charge', target='CP', exit='B1'))
        self.submit(dict(id='test', model='other-model', target='B1'))
        time.sleep(0.3)
        self.assertIn('车型', self.task('queued')['detail'])
        self.assertFalse(any(self.peer.calls[k] for k in (3066, 3056, 6040, 6005)))
        self.control('cancel')
        self.submit(dict(id='permitted', target='B1'))
        self.task('succeeded', 'permitted')

    def test_stored_map_token_and_station_type_are_checked(self):
        self.start()
        original = self.peer.equipment.read

        def wrong(p, op, d):
            response = original(p, op, d)
            if op == 1302:
                response['map_info'][0]['md5'] = 'another'
            return response

        self.peer.equipment.read = wrong
        mid = self.add(layout(1))
        with self.assertRaisesRegex(ValueError, '存图'):
            self.site.apply(mid)
        self.assertIsNone(self.site.map_state()['active_map_id'])
        self.peer.equipment.read = original
        self.peer.station_rows = lambda: [dict(x, type='ChargePoint') for x in self.peer.stations]
        with self.assertRaisesRegex(ValueError, '站点'):
            self.site.apply(mid)
        self.assertFalse(self.peer.calls[3066])

    def test_no_map_scan_and_readback(self):
        self.start()
        self.op('scan')
        self.op('finish')
        raw = self.op('result')
        self.assertTrue(raw['scan_draft'])
        with self.assertRaises(ValueError):
            self.site.apply(raw['id'])
        self.provision()
        self.assertEqual(self.op('maps')['maps'], ['plant'])
        self.assertEqual(self.op('download', name='plant')['name'], 'plant')

    def test_load_and_charge(self):
        self.start()
        self.provision()
        self.submit(dict(id='test', type='transport', target='D', pickup='P', exit='B1'))
        self.task('succeeded')
        self.assertEqual([op for _, op in self.peer.operations], ['ForkLoad', 'ForkUnload'])
        self.assertEqual(self.peer.station, 'B1')
        self.submit(dict(id='power', type='charge', target='CP', exit='B1'))
        self.task('succeeded', 'power')
        self.assertFalse(self.peer.attached)
        self.assertGreater(self.peer.soc, 0.89)
        self.assertEqual(self.peer.calls[6005], 2)

    def test_auto_charge(self):
        self.start(auto=True)
        self.provision()
        with self.peer.lock:
            self.peer.soc = 0.18
        wait(
            lambda: any(
                j['state'] == 'succeeded' and j['kind'] == 'charge' for j in self.site.snapshot()['tasks']
            ),
            16,
        )
        self.assertEqual(self.peer.station, 'B1')

    def test_partial_map_load_and_recovery(self):
        self.start(n=2)
        self.provision(n=2)
        other = layout(2)
        other['header']['mapName'] = 'second'
        self.peers[1].peer.maps['second'] = scan_map()
        mid = self.add(other)
        with self.assertRaises(ValueError):
            self.site.apply(mid)
        self.assertIsNone(self.site.map_state()['active_map_id'])
        with self.assertRaises(ValueError):
            self.submit(dict(id='test', target='B1'))
        self.site.apply(self.mid)
        self.assertEqual(self.site.map_state()['active_map_id'], self.mid)

    def disconnect_all(self):
        """Close the service, then observe the simulator without polling any TCP endpoint."""
        self.site.close()
        self.site = None

        def disconnected():
            with self.peer.lock:
                return self.peer.owner is None and not any(self.peer.clients.values())

        wait(disconnected, 4)
        with self.peer.lock:
            return self.peer.calls.copy()

    def test_motion_and_completion_without_any_tcp_client(self):
        from io import StringIO

        self.start(speed=3, drop=True)
        self.provision()
        with self.peer.lock:
            self.peer.motion_log = StringIO()
        self.submit(dict(id='test', target='B1'))
        original = self.task('executing')
        calls = self.disconnect_all()
        start = time.perf_counter_ns()
        with self.peer.lock:
            task = self.peer.queue[0]['task_id']
        wait(lambda: self.peer.finished == task, 5)
        with self.peer.lock:
            self.assertFalse(any(self.peer.clients.values()))
            self.assertEqual(self.peer.calls, calls)
            self.assertEqual(self.peer.history[task], 4)
            self.assertEqual(self.peer.station, 'B1')
            events = list(map(json.loads, self.peer.motion_log.getvalue().splitlines()))
        offline = [e for e in events if e['ns'] > start and e['task_id'] == task]
        self.assertGreaterEqual(len({e['position'][0] for e in offline if e['event'] == 'sample'}), 3)
        self.assertEqual([e['task_id'] for e in offline if e['event'] == 'completed'], [task])
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 1)
        self.acquire()
        self.assertEqual(self.task('succeeded')['grant'], original['grant'])
        self.assertEqual(self.peer.calls[3066], 1)

    def test_disconnected_controller_charges_without_issuing_an_exit(self):
        self.start()
        with self.peer.lock:
            self.peer.soc = 0.55
            self.peer.charge_rate = 0.03
        self.provision()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='B1'))
        self.task('charging')
        calls = self.disconnect_all()
        level = self.peer.soc
        wait(lambda: self.peer.soc >= level + 0.012, 2)
        with self.peer.lock:
            self.assertTrue(self.peer.attached and self.peer.charging)
            self.assertEqual(self.peer.station, 'CP')
            self.assertFalse(self.peer.queue)
            self.assertEqual(self.peer.calls, calls)
            self.assertEqual(calls[6005], 1)
            self.assertEqual(calls[3066], 1)

    def test_paused_controller_stays_stopped_without_any_tcp_client(self):
        self.check_disconnected_stop('paused')

    def test_emergency_stop_holds_without_any_tcp_client(self):
        self.check_disconnected_stop('emergency')

    def check_disconnected_stop(self, reason):
        self.start(speed=2)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        self.task('executing')
        if reason == 'paused':
            self.control('pause')
            self.task('paused')
        else:
            with self.peer.lock:
                self.peer.emergency['emergency'] = True
        calls = self.disconnect_all()
        with self.peer.lock:
            first = self.peer.last
            at = self.peer.x, self.peer.y
            segment = self.peer.queue[0]['task_id']
        wait(lambda: self.peer.last >= first + 0.3, 2)
        with self.peer.lock:
            self.assertEqual((self.peer.x, self.peer.y), at)
            self.assertEqual(self.peer.linear_speed, 0)
            self.assertEqual(self.peer.history[segment], 3 if reason == 'paused' else 2)
            self.assertEqual(self.peer.calls, calls)
            self.assertEqual(self.peer.calls[3002], 0)

    def test_stationary_offline_samples_survive_the_end_of_a_batch(self):
        from io import StringIO

        self.start()
        self.provision()
        self.submit(dict(id='test', target='B1'))
        self.task('succeeded')
        calls = self.disconnect_all()
        with self.peer.lock:
            self.peer.motion_log = StringIO()

        def samples():
            with self.peer.lock:
                return list(map(json.loads, self.peer.motion_log.getvalue().splitlines()))

        wait(lambda: len(samples()) >= 3, 2)
        rows = samples()
        self.assertTrue(all(s['event'] == 'sample' and s['station'] == 'B1' for s in rows))
        self.assertTrue(all(s['queue'] == 0 and s['vx'] == 0 and not s['task_id'] for s in rows))
        self.assertEqual(len({tuple(s['position']) for s in rows}), 1)
        self.assertEqual(self.peer.calls, calls)

    def enable_controller_checkpoint(self):
        with self.peer.lock:
            self.peer.restore(Path(self.temp.name) / 'controller', False)
            self.peer.checkpoint(True)

    def restored_controller(self):
        from sim.robokit_controller import Controller

        peer = Controller(1, 2, self.peer.speed)
        peer.restore(self.peer.state_file.parent, False)
        self.assertFalse(peer.owner or peer.queue or peer.debug or peer.jog_until)
        self.assertIsNone(peer.height_target)
        return peer

    def test_disconnected_lift_persists_terminal_height_before_shutdown(self):
        self.start()
        self.enable_controller_checkpoint()
        self.assertFalse(self.op('fork', height=1.5)['confirmed'])
        calls = self.disconnect_all()
        wait(lambda: self.peer.height_target is None, 4)
        with self.peer.lock:
            self.assertEqual(self.peer.calls, calls)
            self.assertAlmostEqual(self.peer.fork['fork_height'], 1.5)
            self.assertAlmostEqual(self.restored_controller().fork['fork_height'], 1.5)

    def check_disconnected_manual_stop(self, op, distance):
        import math

        self.start()
        self.provision()
        self.enable_controller_checkpoint()
        start = self.peer.x, self.peer.y
        if op == 'jog':
            self.op('jog', direction='forward')
        else:
            self.op('translate', amount=distance, speed=0.1)
        calls = self.disconnect_all()
        wait(lambda: not self.peer.debug and self.peer.last >= self.peer.jog_until, 4)
        with self.peer.lock:
            self.assertEqual(self.peer.calls, calls)
            self.assertAlmostEqual(math.dist(start, (self.peer.x, self.peer.y)), distance, delta=0.002)
            copy = self.restored_controller()
            self.assertEqual((copy.x, copy.y, copy.station), (self.peer.x, self.peer.y, ''))

    def test_timed_jog_persists_stop_position_with_no_network(self):
        self.check_disconnected_manual_stop('jog', 0.025)

    def test_manual_translation_persists_stop_position_with_no_network(self):
        self.check_disconnected_manual_stop('translate', 0.15)

    def test_restart_paused_lost_reply(self):
        self.start(drop=True, speed=2.5)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        first = self.task('executing')
        self.control('pause')
        self.task('paused')
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        self.assertEqual(self.site.open_jobs()[0]['state'], 'unknown')
        with self.assertRaises(ValueError):
            self.control('resume')
        wait(lambda: self.site.health()['online'] == 1 and self.peer.owner is None)
        self.acquire()
        self.task('paused')
        self.control('resume')
        self.assertEqual(first['grant'], self.task('succeeded')['grant'])
        self.assertEqual(self.peer.calls[3066], 1)

    def parked_rotation(self, checkpoint=False):
        from robokit_traffic_trial import rings

        self.start(n=3, speed=16)
        doc, requests, bays = rings([3], checkpoint=checkpoint)
        self.site.cfg['yield_stations'] = bays
        if checkpoint:
            self.site.cfg.update(holding_stations=['K'], clearance_stations=['K'])
        self.mid = self.add(doc)
        self.site.apply(self.mid)
        for i in range(1, 4):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['eligible'] == 3)
        return requests

    def test_cycle_first_grant_precedes_another_feedback_poll(self):
        requests = self.parked_rotation()
        with self.site.lock:
            self.submit(*requests)
            self.site.arbitrate(self.site.open_jobs())
            [case] = self.site.cases.values()
            self.assertEqual(case['phase'], 'rotating')
            live = {j['id']: j for j in self.site.open_jobs()}
            first = live[case['yield_job']]
            self.assertEqual(first['state'], 'sending')
            self.assertEqual(first['goals'], [case['plan'][0]['target']])
            self.assertEqual(first['vehicle'], case['plan'][0]['vehicle'])
            self.assertTrue(all(live[r['id']]['state'] == 'queued' for r in requests))
        for req in requests:
            self.task('succeeded', req['id'], timeout=22)
        self.assertEqual(sum(s.peer.calls[3066] for s in self.peers), 4)

    def test_yield_grant_keeps_the_configured_clearance_stop(self):
        requests = self.parked_rotation(checkpoint=True)
        with self.site.lock:
            self.submit(*requests)
            self.site.arbitrate(self.site.open_jobs())
            [case] = self.site.cases.values()
            first = next(j for j in self.site.open_jobs() if j['id'] == case['yield_job'])
            self.assertEqual(first.get('clearance'), 'K')
            self.assertEqual(first['legs'], [[['A1', 'K']], [['K', 'Y0']]])
            self.assertEqual([s['id'] for s in first['segments']], ['K'])
        resolved = self.task('succeeded', first['id'], timeout=12)
        self.assertEqual([s['leg'] for s in resolved['wire_sends']], [0, 1])
        for req in requests:
            self.task('succeeded', req['id'], timeout=22)
        self.assertEqual(sum(s.peer.calls[3066] for s in self.peers), 5)

    def test_cycle_first_grant_rechecks_other_controller_before_sending(self):
        requests = self.parked_rotation()
        unit = self.site.units['V2']
        original = self.site.cycle_report

        def lose_lock(*args):
            result = original(*args)
            with self.peers[1].peer.lock:
                self.peers[1].peer.owner = None
            wait(lambda: not unit.owned(unit.observe().get('current_lock')))
            return result

        with self.site.lock:
            self.submit(*requests)
            self.site.cycle_report = lose_lock
            try:
                with self.assertRaisesRegex(ValueError, '控制权未确认'):
                    self.site.arbitrate(self.site.open_jobs())
            finally:
                self.site.cycle_report = original
            [case] = self.site.cases.values()
            self.assertEqual(case['phase'], 'rotating')
            waiting = self.site.open_jobs()
            self.assertEqual(len(waiting), 4)
            self.assertTrue(all(j['state'] == 'queued' for j in waiting))
            self.assertEqual(sum(s.peer.calls[3066] for s in self.peers), 0)
        self.op('acquire', 'V2')
        for req in requests:
            self.task('succeeded', req['id'], timeout=22)
        self.assertEqual(sum(s.peer.calls[3066] for s in self.peers), 4)

    def test_cycle_and_safe_cancel(self):
        self.start(n=2, speed=5)
        self.provision(2, True)
        self.submit(dict(id='test', robot='V1', target='A2'), dict(id='other', robot='V2', target='A1'))
        wait(lambda: self.site.snapshot()['cycles'] == [['V1', 'V2']])
        self.assertEqual(self.peer.calls[3066], 0)
        self.control('cancel')
        self.submit(dict(id='go', robot='V1', target='B1'))
        self.task('executing', 'go')
        wait(lambda: self.peer.x > 9)
        self.site.request(dict(id='go', operation='cancel'), time.perf_counter_ns())
        self.task('cancelled', 'go')
        wait(lambda: '清场' in self.site.hold)
        self.assertEqual(self.peers[1].peer.calls[3066], 0)

    def test_atomic_and_duplicate(self):
        self.start()
        self.provision()
        order = dict(id='test', target='B1')
        with self.assertRaises(ValueError):
            self.submit(order, dict(id='bad', target='absent'))
        self.assertFalse(self.site.open_jobs())
        self.submit(order, order)
        self.task('succeeded')
        self.submit(order)
        with self.assertRaises(ValueError):
            self.submit(dict(order, target='A1'))
        self.assertEqual(self.peer.calls[3066], 1)

    def test_disconnected_unknown(self):
        self.start(speed=2)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        self.task('executing')
        self.peer.push_enabled = False
        self.task('unknown')
        self.peer.push_enabled = True
        self.task('succeeded')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_exchange_uses_only_declared_bay(self):
        self.start(n=2)
        doc = layout(2, True)
        doc['advancedPointList'].append(
            dict(instanceName='Y', className='LocationMark', pos=dict(x=-9, y=4), dir=0, ignoreDir=True)
        )
        for a, b in [('A1', 'Y'), ('Y', 'A2'), ('A2', 'A1'), ('A1', 'A2')]:

            def point(key):
                return dict(
                    instanceName=key,
                    pos=next(p['pos'] for p in doc['advancedPointList'] if p['instanceName'] == key),
                )

            doc['advancedCurveList'].append(
                dict(
                    instanceName=a + '-' + b, className='DegenerateBezier', startPos=point(a), endPos=point(b)
                )
            )
        self.cfg['yield_stations'] = ['Y']
        self.mid = self.add(doc)
        self.site.apply(self.mid)
        for i in (1, 2):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        self.submit(dict(id='test', robot='V1', target='A2'), dict(id='other', robot='V2', target='A1'))
        self.task('succeeded', 'other')
        self.task('succeeded')
        self.assertEqual([s.peer.station for s in self.peers], ['A2', 'A1'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [2, 1])

    def recovery(self, j, op='resend', **changes):
        args = dict(
            operation=op,
            id=j['id'],
            robot=j['vehicle'],
            grant=j['grant'],
            map_id=j['map_id'],
            confirm=True,
            task_id=j.get('missing', {}).get('task_id'),
        )
        args.update(changes)
        return self.site.request(args, time.perf_counter_ns())

    def test_notfound_requires_idle_identity_and_preserves_id(self):
        self.start(speed=8)
        self.provision()
        self.peer.faults.add('drop-before')
        self.submit(dict(id='test', target='B1'))
        original = wait(lambda: next((j for j in self.site.open_jobs() if j.get('missing')), None))
        for bad in (
            {'robot': 'V2'},
            {'grant': 'wrong'},
            {'map_id': 0},
            {'task_id': 'bad'},
            {'confirm': False},
        ):
            with self.assertRaises(ValueError):
                self.recovery(original, **bad)
        self.peer.fork['fork_pressure_actual'] = 250
        with self.assertRaises(ValueError):
            self.recovery(original)
        self.peer.fork['fork_pressure_actual'] = 0
        wait(lambda: self.site.snapshot()['vehicle']['fork']['fork_pressure_actual'] == 0)
        self.assertFalse(self.peer.history)
        self.recovery(original)
        with self.assertRaises(ValueError):
            self.recovery(original)
        final = self.task('succeeded')
        self.assertEqual(original['segments'], final['segments'])
        self.assertEqual(original['grant'], final['grant'])
        self.assertEqual(original['output_ns'], final['output_ns'])
        self.assertEqual(final['replayed']['ids'], [s['task_id'] for s in original['segments']])
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_intents').fetchone()[0], 1)

    def test_missing_fork_action_and_explicit_rejection_are_not_replayed(self):
        self.start()
        self.provision()
        self.peer.faults.add('drop-before')
        self.submit(dict(id='test', target='D', type='transport', pickup='P', exit='B1'))
        original = wait(lambda: next((j for j in self.site.open_jobs() if j.get('missing')), None))
        with self.assertRaises(ValueError):
            self.recovery(original)
        self.assertFalse(self.peer.operations)
        self.assertEqual(self.peer.calls[3066], 1)

    def test_explicit_rejection_does_not_imply_task_loss(self):
        self.start()
        self.provision()
        self.peer.faults.add('reject-once')
        self.submit(dict(id='test', target='B1'))
        original = wait(lambda: next((j for j in self.site.open_jobs() if j.get('missing')), None))
        self.assertEqual(original['rejected_api'], 40003)
        with self.assertRaises(ValueError):
            self.recovery(original)
        self.assertEqual(self.peer.calls[3066], 1)

    def test_failed_terminal_is_immutable_and_redo_is_linked(self):
        self.start(speed=5)
        self.provision()
        self.peer.faults.add('fail-first')
        self.submit(dict(id='test', target='B1'))
        failed = self.task('failed')
        with self.assertRaises(ValueError):
            self.recovery(failed)
        self.recovery(failed, 'redo', new_id='new')
        done = self.task('succeeded', 'new')
        self.assertEqual(done['redo_of']['id'], 'test')
        self.assertNotEqual(done['segments'], failed['segments'])
        self.assertEqual(self.task('failed'), failed)
        self.assertTrue(self.recovery(failed, 'redo', new_id='new')['duplicate'])
        self.assertEqual(self.peer.calls[3066], 2)

    def test_history_loss_holds_grant(self):
        self.start(speed=2)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        original = self.task('executing')
        with self.peer.lock:
            self.peer.queue.clear()
            self.peer.history.clear()
        wait(lambda: '404' in self.task('unknown')['detail'])
        self.submit(dict(id='later', target='A1'))
        time.sleep(0.45)
        self.assertEqual(self.task('unknown')['grant'], original['grant'])
        self.task('queued', 'later')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_admission_group_aborts_before_any_wire_send(self):
        self.start(2)
        self.provision(2)
        with self.assertLogs(level='ERROR') as records:
            with self.site.lock, self.db.lock:
                self.db.db.executescript(
                    "CREATE TRIGGER reject_second BEFORE INSERT ON rk_intents "
                    "WHEN NEW.job='second' BEGIN SELECT RAISE(ABORT,'storage interruption'); END;"
                )
                self.submit(
                    dict(id='first', robot='V1', target='B1'), dict(id='second', robot='V2', target='B2')
                )
            wait(lambda: self.site.error)
        self.assertIn('storage interruption', str(records.output))
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM rk_intents').fetchone()[0], 0)
        self.assertEqual([j['state'] for j in self.site.open_jobs()], ['queued', 'queued'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [0, 0])

    def test_no_resume_after_loaded_feedback_disappears(self):
        self.start(speed=3)
        self.provision()
        self.submit(dict(id='test', type='transport', pickup='P', target='D', exit='B1'))
        wait(lambda: self.site.snapshot()['tasks'][0].get('leg') == 1 and not self.peer.station, 12)
        self.task('executing')
        self.control('pause')
        original = self.task('paused')
        self.assertEqual(original['custody']['holder'], 'V1')
        with self.peer.lock:
            self.peer.fork['fork_pressure_actual'] = 0.0
        wait(lambda: self.site.snapshot()['vehicles']['V1']['fork']['fork_pressure_actual'] == 0)
        with self.assertRaisesRegex(ValueError, '载荷'):
            self.control('resume')
        self.assertEqual(self.peer.calls[3002], 0)
        self.assertEqual(self.task('paused')['grant'], original['grant'])
        with self.peer.lock:
            self.peer.fork['fork_pressure_actual'] = 250.0
        wait(lambda: self.site.snapshot()['vehicles']['V1']['fork']['fork_pressure_actual'] == 250.0)
        self.control('resume')
        self.task('succeeded', timeout=20)
        self.assertEqual(self.peer.calls[3002], 1)
        self.assertEqual([op for _, op in self.peer.operations], ['ForkLoad', 'ForkUnload'])

    def test_storage_fence_before_motion(self):
        self.start()
        self.provision()
        with self.assertLogs(level='ERROR') as records:
            with self.site.lock, self.db.lock:
                self.submit(dict(id='test', target='B1'))
                self.db.db.execute('PRAGMA query_only=ON')
            wait(lambda: self.site.error)
        self.assertIn('readonly', str(records.output))
        self.assertFalse(self.site.health()['ready'])
        self.assertEqual(self.peer.calls[3066], 0)
        self.task('queued')
        self.db.db.execute('PRAGMA query_only=OFF')

    def test_no_conflicting_control_or_replayed_actions(self):
        self.start()
        self.provision()
        self.op('fork', height=0.22)
        self.assertAlmostEqual(self.peer.fork['fork_height'], 0.22)
        self.assertTrue(self.op('soft_stop')['confirmed'])
        with self.assertRaises(ValueError):
            self.op('jog', direction='forward')
        self.assertEqual(self.peer.calls[2010], 0)
        self.assertTrue(self.op('soft_reset', confirm=True)['confirmed'])
        self.op('release')
        with self.assertRaises(ValueError):
            self.op('scan')
        self.assertEqual(self.peer.calls[6100], 0)

    def test_confirmed_empty_transfer_preserves_original(self):
        self.start(n=2, speed=9)
        self.provision(2, True)
        self.submit(dict(id='test', target='B1'))
        original = self.task('executing')
        u = original['vehicle']
        failed = self.peers[int(u[1:]) - 1].peer
        with failed.lock:
            for i, move in enumerate(failed.queue):
                failed.history[move['task_id']] = 6 if i else 5
                failed.finished = move['task_id']
            failed.queue.clear()
            failed.station = original['start']
            failed.x, failed.y = failed.points[failed.station]
        job = self.task('succeeded')
        self.assertNotEqual(job['vehicle'], u)
        self.assertEqual(job['retired'][0]['grant'], original['grant'])
        self.assertEqual(job['received_ns'], original['received_ns'])
        self.assertEqual(job['output_ns'], original['output_ns'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [1, 1])

    def test_wrong_identity_or_map_disables_motion(self):
        self.start()
        self.provision()
        self.peer.identity.update(current_map_md5='other')
        wait(lambda: not self.site.health()['dispatch_ready'])
        self.assertIsNone(self.site.map_state()['active_map_id'])
        self.submit(dict(id='test', target='B1'))
        self.task('queued')
        time.sleep(0.3)
        self.assertEqual(self.peer.calls[3066], 0)

    def test_device_substitution_at_completion_keeps_grant(self):
        self.start(speed=5)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        grant = self.task('executing')['grant']
        self.peer.identity['id'] = 'replacement'
        wait(lambda: self.peer.station == 'B1')
        time.sleep(0.45)
        task = self.site.snapshot()['tasks'][0]
        self.assertEqual(task['state'], 'unknown')
        self.assertIn('身份', task['detail'])
        self.peer.identity['id'] = 'DEV-1'
        self.assertEqual(self.task('succeeded')['grant'], grant)
        self.assertEqual(self.peer.calls[3066], 1)

    def distort_read(self, rpc, field, value, *, only_once=False):
        """Change active controller reads only, never the independent push or actual state."""
        original = self.peer.request
        seen = []

        def read(channel, op, data, address):
            result = original(channel, op, data, address)
            if op == rpc and (not only_once or not seen):
                seen.append(result[field])
                return dict(result, **{field: value})
            return result

        self.peer.request = read
        return original, seen

    def test_first_send_needs_the_active_battery_reserve(self):
        self.start()
        self.provision()
        original, seen = self.distort_read(1007, 'battery_level', 0.01)
        self.submit(dict(id='test', robot='V1', target='B1'))
        blocked = self.task('rejected')
        self.assertTrue(seen and seen[0] > blocked['reserve_soc'] > 0.01)
        self.assertIn('电量不足', blocked['detail'])
        self.assertIn('主动回读 1.00%', blocked['detail'])
        self.assertIn(f"本段需 {blocked['reserve_soc']:.2%}", blocked['detail'])
        self.assertFalse(blocked.get('output_ns'))
        self.assertEqual(self.peer.calls[3066], 0)
        self.peer.request = original
        self.distort_read(1007, 'battery_level', blocked['reserve_soc'])
        self.submit(dict(id='exact', robot='V1', target='B1'))
        self.task('succeeded', 'exact')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_a_later_empty_fork_read_cannot_erase_a_conflicting_first_read(self):
        self.start()
        self.provision()
        for i, mass in enumerate((170, True, None)):
            with self.subTest(mass=mass):
                original, seen = self.distort_read(1028, 'fork_pressure_actual', mass, only_once=True)
                try:
                    key = f'bad-load-{i}'
                    self.submit(dict(id=key, robot='V1', target='B1'))
                    blocked = self.task('rejected', key)
                    self.assertEqual(seen, [0])
                    self.assertIn('载', blocked['detail'])
                    self.assertFalse(self.peer.calls[3066])
                finally:
                    self.peer.request = original

    def test_start_requires_consistent_measured_fork_height(self):
        self.start()
        self.provision()
        for i, height in enumerate((1.25, True, None, 0.0)):
            with self.subTest(height=height):
                original, seen = self.distort_read(1028, 'fork_height', height)
                try:
                    key = f'bad-height-{i}'
                    self.submit(dict(id=key, target='B1'))
                    reason = self.task('rejected', key)['detail']
                    self.assertIn('叉高', reason)
                    if height == 1.25:
                        self.assertIn('主动回读 1.250 m', reason)
                    self.assertTrue(seen)
                    self.assertEqual(self.peer.calls[3066], 0)
                finally:
                    self.peer.request = original
        self.submit(dict(id='test', target='B1'))
        self.task('succeeded')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_paused_motion_needs_a_fresh_active_battery_read(self):
        self.start(speed=2.5)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        initial = self.task('executing')
        self.control('pause')
        self.task('paused')
        original, seen = self.distort_read(1007, 'battery_level', 0.01)
        with self.assertRaisesRegex(ValueError, '电量'):
            self.control('resume')
        self.assertTrue(seen)
        self.assertEqual(self.peer.calls[3002], 0)
        self.assertEqual(self.task('paused')['grant'], initial['grant'])
        self.peer.request = original
        self.control('resume')
        self.assertEqual(self.task('succeeded')['grant'], initial['grant'])
        self.assertEqual(self.peer.calls[3002], 1)
        self.assertEqual(self.peer.calls[3066], 1)

    def test_notfound_does_not_bypass_active_battery_or_fork_checks(self):
        self.start(speed=8)
        self.provision()
        self.peer.faults.add('drop-before')
        self.submit(dict(id='test', target='B1'))
        job = wait(lambda: next((j for j in self.site.open_jobs() if j.get('missing')), None))
        for op, key, value, reason in [(1007, 'battery_level', 0.01, '电量'), (1028, 'fork_height', True, '叉高')]:
            with self.subTest(field=key):
                original, seen = self.distort_read(op, key, value)
                try:
                    with self.assertRaisesRegex(ValueError, reason):
                        self.recovery(job)
                    self.assertTrue(seen)
                    self.assertEqual(self.peer.calls[3066], 1)
                    self.assertFalse(self.site.open_jobs()[0].get('replayed'))
                finally:
                    self.peer.request = original
        self.recovery(job)
        final = self.task('succeeded')
        self.assertEqual((final['grant'], final['segments']), (job['grant'], job['segments']))
        self.assertEqual(self.peer.calls[3066], 2)

    def test_active_height_mismatch_keeps_terminal_occupancy(self):
        self.start(speed=3)
        self.provision()
        self.submit(dict(id='test', target='B1'))
        grant = self.task('executing')['grant']
        original, seen = self.distort_read(1028, 'fork_height', 1.25)
        wait(lambda: self.peer.station == 'B1' and seen)
        held = self.task('unknown')
        self.assertEqual(held['grant'], grant)
        self.assertIn('叉高', held['detail'])
        self.peer.request = original
        self.assertEqual(self.task('succeeded')['grant'], grant)
        self.assertEqual(self.peer.calls[3066], 1)

    def verify_unsent_after_low_read(self, charge):
        self.start()
        self.peer.charge_rate = 0.002
        self.provision()
        request = self.peer.request

        def under_reserve(channel, op, data, address):
            result = request(channel, op, data, address)
            withdrawing = self.peer.attached and not self.peer.charging
            if op == 1007 and (withdrawing if charge else self.peer.station == 'P' and self.peer.load):
                return dict(result, battery_level=0.01)
            return result

        if charge:
            self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='B1'))
            self.task('charging')
            self.peer.request = under_reserve
            self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        else:
            self.peer.request = under_reserve
            self.submit(dict(id='test', type='transport', pickup='P', target='D', exit='B1', weight_kg=250))
        held = wait(lambda: next((j for j in self.site.open_jobs() if j.get('blocked_send')), None))
        self.assertEqual((held['state'], held['leg']), ('unknown', 1))
        self.assertIn('电量', held['detail'])
        self.assertEqual(self.peer.calls[3066], 1)
        if charge:
            self.assertTrue(self.peer.attached and not self.peer.charging)
            self.assertEqual(self.peer.calls[6005], 2)
        else:
            self.assertEqual(held['custody']['holder'], 'V1')
            self.assertEqual(self.peer.fork['fork_pressure_actual'], 250)
        body = dict(
            id='test', operation='retry_leg', robot='V1', grant=held['grant'], task_id=held['blocked_send']['task_id'],
            confirm=True, map_id=self.mid, revision=held['revision'],
        )
        with self.assertRaisesRegex(ValueError, '电量'):
            self.site.request(body, time.perf_counter_ns())
        self.assertEqual(self.peer.calls[3066], 1)
        self.peer.request = request
        self.site.request(body, time.perf_counter_ns())
        done = self.task('cancelled' if charge else 'succeeded')
        self.assertEqual(done['grant'], held['grant'])
        self.assertEqual(done['preflight_history'], [held['blocked_send']])
        self.assertEqual(done['wire_sends'][1]['task_id'], body['task_id'])
        self.assertEqual(self.peer.calls[3066], 2 if charge else 3)
        self.assertEqual(self.peer.station, 'B1')
        if charge:
            self.assertFalse(self.peer.charging or self.peer.attached)
            self.assertEqual(self.peer.calls[6005], 2)
        else:
            self.assertEqual(done['custody']['holder'], 'D')
            self.assertEqual([op for _, op in self.peer.operations], ['ForkLoad', 'ForkUnload'])

    def test_first_blocked_send_includes_unsent_reason_without_a_second_revision(self):
        import queue

        s = RoboKitFleet.__new__(RoboKitFleet)
        s.sent_results = queue.SimpleQueue()
        s.busy = {'V1'}
        written = []
        s.save = lambda j, state, reason, **times: written.append((state, reason, times))
        failed = dict(vehicle='V1', blocked_send=dict(detail='电量不足', task_id='not-sent'))
        s.sent_results.put((failed, 'unknown', '电量不足', {}))
        s.sent_results.put((dict(vehicle='V2'), 'unknown', '连接中断', {}))
        s.record_sends()
        self.assertEqual(written, [('unknown', '发送前校验未通过，原段尚未发出。电量不足', {}),
                                   ('unknown', '连接中断', {})])
        self.assertEqual(failed['blocked_send']['detail'], '电量不足')
        self.assertFalse(s.busy)

    def test_active_battery_blocks_undocking_without_delaying_power_off(self):
        self.verify_unsent_after_low_read(True)

    def test_active_battery_keeps_cargo_on_the_original_vehicle(self):
        self.verify_unsent_after_low_read(False)

    def test_malformed_alarm_read_cannot_authorize_navigation_over_a_good_push(self):
        self.start()
        self.provision()
        request = self.peer.request

        def contradictory_alarm(channel, op, data, address):
            result = request(channel, op, data, address)
            if op == 1050:
                return dict(result, warnings=[{'54900': 1712458103, 'code': 54025, 'desc': 'alarm', 'times': 1}])
            return result

        self.peer.request = contradictory_alarm
        self.submit(dict(id='test', target='B1', robot='V1'))
        job = self.task('rejected')
        self.assertIn('报警', job['detail'])
        self.assertFalse(job.get('output_ns'))
        self.assertFalse(self.peer.calls[3066])
        self.peer.request = request
        self.submit(dict(id='after', target='B1', robot='V1'))
        self.task('succeeded', 'after')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_alarm_push_keeps_vehicle_online_and_explains_motion_block(self):
        self.start()
        self.provision()
        car = lambda: self.site.snapshot()['vehicles']['V1']
        self.peer.alarms['warnings'] = [dict(code=54025)]
        wait(lambda: '报警' in car()['fault'])
        self.assertTrue(car()['online'])
        self.peer.alarms['warnings'] = [{'54004': 1712458103, 'code': 54004, 'desc': 'emergency', 'times': 1}]
        wait(lambda: '54004' in car()['fault'])
        self.assertTrue(car()['owned'])
        self.peer.alarms['warnings'] = []
        wait(lambda: not car()['fault'])
        self.assertFalse(self.peer.calls[3066])

    def test_navigation_start_needs_a_valid_active_pose_even_with_a_good_push(self):
        self.start()
        self.provision()
        request = self.peer.request

        def overconfident(channel, op, data, address):
            result = request(channel, op, data, address)
            return dict(result, confidence=1.01) if op == 1004 else result

        self.peer.request = overconfident
        self.submit(dict(id='test', target='B1', robot='V1'))
        job = self.task('rejected')
        self.assertFalse(job.get('output_ns'))
        self.assertFalse(self.peer.calls[3066])
        self.assertIn('定位', job['detail'])

    def test_invalid_active_pose_holds_the_last_grant_until_fresh_stop_samples(self):
        self.start()
        self.provision()
        request = self.peer.request
        bad = True

        def invalid_coordinate(channel, op, data, address):
            result = request(channel, op, data, address)
            if bad and op == 1004 and result.get('current_station') == 'B1':
                return dict(result, y=False)
            return result

        self.peer.request = invalid_coordinate
        self.submit(dict(id='test', target='B1', robot='V1'))

        def awaiting():
            return next(
                (row for row in self.site.snapshot()['tasks']
                 if row['state'] == 'unknown' and '停稳位置' in row['detail']),
                None,
            )

        job = wait(awaiting)
        self.assertIn('停稳位置', job['detail'])
        self.assertNotIn('complete_ns', job)
        self.assertTrue(self.site.roads().held(job))
        bad = False
        completed = self.task('succeeded')
        self.assertEqual(completed['grant'], job['grant'])
        self.assertEqual(completed['command'], job['command'])
        self.assertEqual(self.peer.calls[3066], 1)

    def test_relocation_does_not_confirm_a_confidence_above_one(self):
        self.start()
        self.provision()
        request = self.peer.request

        def invalid(channel, op, data, address):
            result = request(channel, op, data, address)
            return dict(result, confidence=1.01) if op == 1004 else result

        self.peer.request = invalid
        reply = self.op('locate', station='A1', angle=0.1, map_id=self.mid)
        self.assertFalse(reply['readback'])
        self.peer.request = request
        self.assertTrue(self.op('locate', station='A1', angle=0.1, map_id=self.mid)['readback'])

    def test_active_position_blocks_the_following_vehicle_until_clear(self):
        self.start(n=2)
        self.provision(n=2, shared=True)
        request = self.peer.request
        impaired = True
        observations = 0

        def low_confidence(channel, op, data, address):
            nonlocal observations
            result = request(channel, op, data, address)
            if impaired and op == 1004 and result.get('current_station') == 'B1':
                observations += 1
                return dict(result, confidence=0.2)
            return result

        self.peer.request = low_confidence
        self.submit(dict(id='test', robot='V1', target='B1'))
        wait(lambda: self.peer.calls[3066])
        self.submit(dict(id='follow', robot='V2', target='B2'))
        wait(lambda: observations >= 3)
        held = self.task('unknown')
        self.assertIn('停稳位置', held['detail'])
        self.assertEqual(self.task('queued', 'follow')['state'], 'queued')
        self.assertFalse(self.peers[1].peer.calls[3066])
        impaired = False
        first = self.task('succeeded')
        second = self.task('succeeded', 'follow')
        self.assertEqual(first['grant'], held['grant'])
        self.assertLessEqual(first['complete_ns'], second['commit_ns'])
        self.assertEqual([peer.peer.calls[3066] for peer in self.peers], [1, 1])

    def test_missing_load_is_not_zero_and_missing_scan_is_not_idle(self):
        self.start()
        self.provision()
        self.peer.fork['fork_pressure_actual'] = False
        time.sleep(0.25)
        self.assertFalse(self.site.health()['dispatch_ready'])
        with self.assertRaises(ValueError):
            self.op('fork', height=0.24)
        self.assertFalse(self.peer.calls[6040])
        self.peer.fork['fork_pressure_actual'] = 0.0
        push, status = self.peer.push, self.peer.status

        def omitted():
            state = push()
            del state['slam_status']
            return state

        self.peer.push = omitted
        self.peer.status = lambda: {**status(), 1025: {}}
        time.sleep(0.25)
        self.submit(dict(id='test', target='B1'))
        time.sleep(0.6)
        self.assertFalse(self.peer.calls[3066])

    def test_sparse_push_fills_only_from_current_sensor_queries(self):
        self.start()
        self.provision()
        push = self.peer.push
        omitted = {'blocked', 'manual_charge', 'current_lock', 'soft_emc', 'warnings', 'slam_status'}
        self.peer.push = lambda: {k: v for k, v in push().items() if k not in omitted}
        wait(
            lambda: set(self.site.snapshot()['vehicle']['status_queries'])
            == {1006, 1007, 1012, 1025, 1050, 1060}
        )
        self.peer.blocked = True
        wait(lambda: not self.site.health()['dispatch_ready'])
        self.submit(dict(id='test', target='B1'))
        time.sleep(0.3)
        self.assertFalse(self.peer.calls[3066])
        self.peer.blocked = False
        self.task('succeeded')
        self.assertEqual(self.peer.calls[3066], 1)

    def distort_push_during_preflight(self, *, duration=0.35, release=False, freeze=False, corrupt=False):
        from datetime import datetime, timedelta
        from threading import Event

        self.start(n=2, speed=6)
        self.provision(n=2)
        peer = self.peers[1].peer
        push = peer.push
        requests = self.peer.request
        flag = Event()
        sent = []
        shifted = []
        armed = []
        held = []

        def stale():
            sample = push()
            if armed and time.monotonic() < armed[0]:
                sample['create_on'] = (
                    datetime.fromisoformat(sample['create_on']) - timedelta(seconds=0.5)
                ).isoformat(timespec='milliseconds')
                if freeze:
                    held.append(sample['create_on'])
                    sample['create_on'] = held[0]
                shifted.append(time.monotonic())
                flag.set()
            elif armed and corrupt:
                sample['current_map_md5'] = 'wrong-map'
            return sample

        def latency(port, op, data, address):
            if op == 1004 and not armed:
                armed.append(time.monotonic() + duration)
                flag.wait(0.35)
                time.sleep(0.04)
                if release:
                    with self.peer.lock:
                        self.peer.owner = None
            if op == 3066:
                sent.append(time.monotonic())
            return requests(port, op, data, address)

        peer.push = stale
        self.peer.request = latency
        self.submit(dict(id='test', robot='V1', target='B1'))
        wait(lambda: flag.is_set())
        return armed, sent, shifted

    def test_preflight_waits_for_strictly_new_push_before_the_first_transmission(self):
        armed, sent, shifted = self.distort_push_during_preflight()
        wait(lambda: self.site.snapshot()['tasks'][0]['state'] in ('executing', 'succeeded', 'rejected'), 4)
        job = self.site.snapshot()['tasks'][0]
        self.assertNotEqual(job['state'], 'rejected', job.get('detail'))
        done = self.task('succeeded')
        self.assertEqual(len(sent), 1)
        self.assertGreater(sent[0], armed[0])
        self.assertGreater(len(shifted), 1)
        self.assertEqual(len(done['wire_sends']), 1)
        self.assertEqual(done['preflight_waits'][0]['vehicle'], 'V2')
        self.assertEqual(done['preflight_waits'][0]['task_id'], done['wire_sends'][0]['task_id'])
        self.assertGreaterEqual(self.peer.calls[1004], 3)

    def test_preflight_never_sends_after_continued_stale_push(self):
        _, sent, _ = self.distort_push_during_preflight(duration=2.0, freeze=True)
        job = self.task('rejected')
        self.assertFalse(sent)
        self.assertIn('推送', job['detail'])
        self.assertFalse(job.get('wire_sends'))
        self.assertNotIn('output_ns', job)
        wait(lambda: self.site.health()['online'] == 2)
        self.assertEqual(self.peer.calls[3066], 0)

    def test_preflight_does_not_accept_a_newer_push_with_a_different_map(self):
        _, sent, _ = self.distort_push_during_preflight(corrupt=True)
        job = self.task('rejected')
        self.assertFalse(sent)
        self.assertNotIn('output_ns', job)
        self.assertIn('图', job['detail'])

    def test_preflight_rechecks_ownership_after_time_regression(self):
        _, sent, _ = self.distort_push_during_preflight(release=True)
        job = self.task('rejected')
        self.assertFalse(sent)
        self.assertNotIn('output_ns', job)
        self.assertIn('控制权', job['detail'])

    def test_clock_and_identity_faults_prevent_control(self):
        self.start()
        push = self.peer.push
        for override in (
            {'create_on': None},
            {'create_on': '2001-01-01T00:00:00Z'},
            {'vehicle_id': 'V2'},
            {'ret_code': 40020},
        ):
            self.peer.push = lambda: dict(push(), **override)
            time.sleep(0.22)
            self.assertFalse(self.site.snapshot()['vehicle']['online'])
            with self.assertRaises(ValueError):
                self.op('jog', direction='forward')
        self.assertFalse(self.peer.calls[2010])
        self.peer.push = push
        wait(lambda: self.site.health()['online'] == 1)

    def test_curve_is_followed(self):
        self.start(speed=4)
        doc = layout(1)
        edge = doc['advancedCurveList'][0]
        edge.update(className='BezierPath', controlPos1=dict(x=2, y=4), controlPos2=dict(x=6, y=4))
        self.mid = self.add(doc)
        self.site.apply(self.mid)
        self.op('locate', station='A1', map_id=self.mid)
        self.submit(dict(id='test', target='B1'))
        wait(lambda: self.peer.y > 2.7)
        self.task('succeeded')
        self.assertEqual(self.peer.station, 'B1')

    def test_debug_only_and_stop(self):
        self.start()
        self.provision()
        for op in ('translate', 'rotate', 'arc'):
            result = self.op(op, amount=0.4 if op == 'translate' else 45, radius=2.0)
            self.assertEqual(result['task_status'], 2)
            time.sleep(0.15)
            with self.assertRaises(ValueError):
                self.op('scan')
            result = self.op('cancel_debug')
            self.assertEqual(result['task_status'], 6)
            self.assertTrue(result['confirmed'])
            self.assertTrue(self.site.snapshot()['vehicle']['stopped'])
        self.assertEqual(self.peer.calls[3003], 3)
        self.assertFalse(self.peer.calls[3066])

    def test_invalid_direction_and_no_write(self):
        self.start()
        doc = layout(1)
        edge = next(e for e in doc['advancedCurveList'] if e['endPos']['instanceName'] == 'P')
        edge['property'][0].update(int32Value=0, value='MA==')
        with self.assertRaisesRegex(ValueError, '倒入正出'):
            self.site.apply(self.add(doc))
        self.assertEqual(self.peer.calls[4010], 0)

    def test_bounded_jog_while_mapping(self):
        self.start()
        self.op('scan')
        self.op('jog', direction='forward')
        time.sleep(0.5)
        self.assertTrue(self.peer.x > 0)
        self.assertTrue(self.peer.status()[1005]['is_stop'])
        self.op('finish')
        self.assertTrue(self.op('result')['scan_draft'])
        self.assertFalse(self.site.health()['dispatch_ready'])

    def manage(self, op, name='V1', **kwargs):
        return self.site.manage({'op': op, 'id': name, 'revision': self.site.revision, **kwargs})

    def test_roster_revision_reconnect_and_persistence(self):
        self.start()
        self.op('release')
        self.manage('edit', alias='甲车')
        with self.assertRaises(ValueError):
            self.manage('edit', alias='旧编辑', revision=1)
        with self.assertRaises(ValueError):
            self.manage('disconnect')
        self.manage('exclude')
        self.manage('disconnect')
        self.assertFalse(self.site.health()['dispatch_ready'])
        self.assertFalse(self.site.snapshot()['vehicles']['V1']['online'])
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        self.assertEqual(self.site.roster['V1']['alias'], '甲车')
        self.assertFalse(self.site.units)
        self.manage('connect')
        wait(lambda: self.site.health()['online'] == 1)
        self.acquire()
        self.mid = self.add(layout(1))
        self.site.apply(self.mid)
        self.op('locate', station='A1', map_id=self.mid)
        wait(lambda: self.site.units['V1'].public()['localization_valid'])
        with self.assertRaisesRegex(ValueError, '纳入'):
            self.submit(dict(id='excluded', target='B1'))
        self.manage('include')
        wait(lambda: self.site.health()['dispatch_ready'])
        self.submit(dict(id='test', target='B1'))
        with self.assertRaises(ValueError):
            self.manage('exclude')
        self.task('succeeded')

    def test_roster_add_remove_allowlist(self):
        cfg = roster(2, self.base if hasattr(self, 'base') else 25004)
        cfg['reserve'] = [cfg['vehicles'].pop()]
        self.site = RoboKitFleet(self.db, cfg, True)
        with self.assertRaises(ValueError):
            self.manage('add', 'V3')
        self.manage('add', 'V2')
        with self.assertRaises(ValueError):
            self.manage('edit', 'V2', host='127.0.0.1')
        self.assertFalse(self.site.roster['V2']['connected'])
        self.manage('remove', 'V2')
        self.assertNotIn('V2', self.site.roster)

    def test_preview_is_bound_to_owned_active_scan(self):
        self.start()
        with self.assertRaises(ValueError):
            self.site.preview('V1')
        self.op('scan')
        wait(lambda: self.site.units['V1'].observe().get('slam_status') == 2)
        with self.assertRaises(ValueError):
            self.site.preview('V2')
        first = self.site.preview('V1')
        self.assertTrue(first.startswith(bytes.fromhex('89504e47')))
        time.sleep(0.25)
        self.assertNotEqual(first, self.site.preview('V1'))
        self.op('finish')
        with self.assertRaises(ValueError):
            self.site.preview('V1')
        self.op('result')

    def test_height_pending_stop_and_recheck(self):
        self.start()
        self.op('raise')
        self.assertAlmostEqual(self.peer.fork['fork_height'], 0.135)
        self.op('lower')
        self.assertAlmostEqual(self.peer.fork['fork_height'], 0.085)
        self.assertFalse(self.op('fork', height=1.5)['confirmed'])
        with self.assertRaises(ValueError):
            self.op('jog', direction='forward')
        self.op('fork_stop')
        wait(lambda: not self.site.fork_request)
        self.assertLess(self.peer.fork['fork_height'], 1.5)
        self.assertEqual(self.peer.calls[6041], 1)

    def test_controller_charge_interruption_keeps_exit(self):
        self.start()
        self.peer.charge_rate = 0.01
        self.provision()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='B1'))
        self.task('charging')
        with self.assertRaises(ValueError):
            self.control('stop_charge')
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        self.task('cancelled')
        self.assertFalse(self.peer.attached or self.peer.charging)
        self.assertEqual(self.peer.station, 'B1')
        self.assertEqual(self.peer.calls[6005], 2)

    def bypass_jobs(self, enabled=True):
        self.start(n=2, speed=6, drop=True)
        self.site.cfg['reroute'] = enabled
        self.mid = self.add(layout(2, 'mixed', True))
        self.site.apply(self.mid)
        for i in (1, 2):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid, angle=0)
        wait(lambda: self.site.health()['dispatch_ready'])
        self.submit(dict(id='test', robot='V1', target='B1'), dict(id='other', robot='V2', target='B2'))

    def test_detour_grant_survives_restart(self):
        self.bypass_jobs()
        other = self.task('executing', 'other')
        first = self.task('executing')
        self.assertEqual('detour', other['conflict']['action'])
        self.assertEqual(['X0', 'Y0', 'B2'], [s['id'] for s in other['segments']])
        roads = self.site.roads()
        self.assertTrue(roads.held(other).isdisjoint(roads.held(first)))
        with self.assertRaises(ValueError):
            roads.held(dict(other, legs=first['legs']))
        for key in ('other', 'test'):
            self.site.request(dict(id=key, operation='pause'), time.perf_counter_ns())
            self.task('paused', key)
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 2 and all(p.peer.owner is None for p in self.peers))
        self.acquire()
        for key in ('test', 'other'):
            self.task('paused', key)
        for key in ('test', 'other'):
            self.site.request(dict(id=key, operation='resume'), time.perf_counter_ns())
        for key, original in (('test', first), ('other', other)):
            done = self.task('succeeded', key)
            for attr in ('grant', 'segments', 'legs', 'command'):
                self.assertEqual(original[attr], done[attr])
        self.assertEqual([1, 1], [p.peer.calls[3066] for p in self.peers])
        with self.db.lock:
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_intents').fetchone()[0], 2)

    def test_no_detour_preserves_wait_and_cancellation(self):
        self.bypass_jobs(False)
        self.task('executing')
        queued = self.task('queued', 'other')
        self.assertIn('等待清场', queued['detail'])
        self.assertNotIn('grant', queued)
        self.site.request(dict(id='other', operation='cancel'), time.perf_counter_ns())
        self.task('cancelled', 'other')
        self.assertFalse(self.peers[1].peer.calls.get(3066))

    def test_parallel_resume_keeps_unresolved_foreign_grant(self):
        self.bypass_jobs()
        for key in ('test', 'other'):
            self.task('executing', key)
            self.site.request(dict(id=key, operation='pause'), time.perf_counter_ns())
            self.task('paused', key)
        with self.peer.lock:
            self.peer.owner = None
        self.task('unknown')
        other = self.task('paused', 'other')
        with self.assertRaisesRegex(ValueError, '其他车辆原授权'):
            self.site.request(dict(id='other', operation='resume'), time.perf_counter_ns())
        self.assertEqual(self.task('paused', 'other')['grant'], other['grant'])
        self.assertEqual([p.peer.calls[3002] for p in self.peers], [0, 0])
        self.op('acquire')
        self.task('paused')
        for key in ('test', 'other'):
            self.site.request(dict(id=key, operation='resume'), time.perf_counter_ns())
        for key in ('test', 'other'):
            self.task('succeeded', key)
        self.assertEqual([p.peer.calls[3002] for p in self.peers], [1, 1])

    def test_reconcile_scan_without_resending(self):
        self.start()
        wire = self.site.units['V1'].wire
        rpc = wire.call

        def interrupted(kind, *args, **kwargs):
            reply = rpc(kind, *args, **kwargs)
            if kind in (6100, 6101):
                raise OSError('response lost')
            return reply

        wire.call = interrupted
        with self.assertRaises(OSError):
            self.op('scan')
        wait(lambda: self.site.units['V1'].public()['scan'] in (1, 2))
        self.assertEqual(self.op('scan_sync')['state'], 'scanning')
        with self.assertRaises(OSError):
            self.op('finish')
        wait(lambda: self.site.units['V1'].public()['scan'] == 0)
        with self.assertRaises(ValueError):
            self.op('scan_sync')
        self.assertTrue(self.op('result')['scan_draft'])
        self.assertEqual((self.peer.calls[6100], self.peer.calls[6101]), (1, 1))

    def test_scan_reconciliation_only_retries_reads_while_push_catches_up(self):
        self.start()
        unit = self.site.units['V1']
        rpc, observe = unit.wire.call, unit.observe

        def lost(op, *args, **kwargs):
            value = rpc(op, *args, **kwargs)
            if op == 6100:
                raise OSError('lost acknowledgement')
            return value

        with self.assertRaises(OSError):
            unit.wire.call = lost
            self.op('scan')
        wait(lambda: unit.public()['scan'] == 2)
        unit.observe = lambda: dict(observe(), slam_status=0)
        with self.assertRaisesRegex(ValueError, '一致'):
            self.op('scan_sync')
        self.assertEqual(self.site.scan['state'], 'starting')
        previous = self.peer.calls[1025]
        unit.observe = (
            lambda: dict(observe(), slam_status=0) if self.peer.calls[1025] == previous else observe()
        )
        self.assertEqual(self.op('scan_sync')['state'], 'scanning')
        self.assertGreaterEqual(self.peer.calls[1025] - previous, 2)
        self.assertEqual(self.peer.calls[6100], 1)
        self.assertEqual(self.peer.calls[6101], 0)

    def test_loaded_idle_debug_cannot_move_or_hide_a_missing_reading(self):
        self.start()
        self.provision()
        for value in [250.0, None, False]:
            with self.peer.lock:
                self.peer.fork['fork_pressure_actual'] = value
            for op, api, args in [
                ('jog', 2010, dict(direction='forward')),
                ('translate', 3055, dict(amount=0.1)),
                ('rotate', 3056, dict(amount=1)),
                ('arc', 3058, dict(radius=2, amount=2)),
            ]:
                with self.assertRaises(ValueError):
                    self.op(op, **args)
                self.assertEqual(self.peer.calls[api], 0)
        self.assertTrue(self.op('stop')['confirmed'])

    def test_unreceived_scan_and_stop_feedback(self):
        self.start()
        wire = self.site.units['V1'].wire
        rpc = wire.call

        def missing(kind, *args, **kwargs):
            if kind == 6100:
                raise OSError('no connection')
            return rpc(kind, *args, **kwargs)

        wire.call = missing
        with self.assertRaises(OSError):
            self.op('scan')
        with self.assertRaises(ValueError):
            self.op('jog', direction='forward')
        self.assertEqual(self.op('scan_sync'), {})
        self.assertFalse(self.peer.calls[6100])
        self.op('jog', direction='forward')
        self.assertTrue(self.op('stop')['confirmed'])
        self.assertEqual(self.peer.calls[2000], 1)
        self.peer.sliding = True
        self.assertFalse(self.op('stop')['confirmed'])

    def test_device_versions_reject_boolean_or_floating_ids(self):
        self.start(profiles=[dict(interfaces=['io'])])
        self.provision()
        request = dict(
            action='output',
            parameters=dict(id=1, status=True),
            ticket='wrong-type',
            confirm=True,
            map_id=self.mid,
            revision=self.site.revision,
        )
        for key in ('map_id', 'revision'):
            for wrong in (True, 1.0):
                with self.subTest(key=key, wrong=wrong), self.assertRaisesRegex(ValueError, '清单修订'):
                    self.op('device', **{**request, key: wrong})
        self.assertEqual(self.peer.calls[6001], 0)

    def test_cas_draft_id_cannot_be_claimed_by_another_order(self):
        from field.task_records import TaskRecords

        self.start()
        self.provision()
        records = TaskRecords(self.db)
        path = records.create(
            dict(
                taskName='inspect',
                taskType='inspection',
                map_id=self.mid,
                endPos=dict(station='B1', operation='none'),
                endPoint='A1',
            )
        )
        chain = records.create(dict(taskName='chain', steps=[dict(source_id='A1', id='B1')]), kind='chain')
        with self.site.lock:
            for row in (path, chain):
                with self.assertRaisesRegex(ValueError, '草稿'):
                    self.submit(dict(id=row['id'], target='B1'))
            self.assertFalse(self.site.open_jobs())
            self.assertEqual(self.peer.calls[3066], 0)

    def test_cas_boolean_map_cannot_release_a_record(self):
        from field.task_records import TaskRecords

        self.start()
        self.provision()
        records = TaskRecords(self.db)
        self.assertEqual(self.mid, 1)
        record = records.create(
            dict(
                taskName='inspect',
                taskType='inspection',
                map_id=self.mid,
                endPos=dict(station='B1', operation='none'),
                endPoint='A1',
            )
        )
        with self.site.lock:
            with self.assertRaisesRegex(ValueError, '地图'):
                self.site.execute_record(
                    records,
                    dict(kind='path', id=record['id'], revision=1, map_id=True),
                    time.perf_counter_ns(),
                )
            self.assertFalse(self.site.open_jobs())

    def test_chain_attributes_validate_and_execute(self):
        from field.task_records import TaskRecords

        self.start(speed=3, drop=True)
        self.provision()
        records = TaskRecords(self.db)

        def execute(step):
            r = records.create(
                dict(taskName='定高试验', steps=[dict(source_id='A1', id='B1', **step)]), kind='chain'
            )
            self.site.persist(**{'chain_' + r['id']: [1, self.mid]})
            return self.site.execute_record(
                records, dict(id=r['id'], kind='chain', revision=1, map_id=self.mid), time.perf_counter_ns()
            )['id']

        for extra in [
            dict(method='backward'),
            dict(maxSpeed=100),
            dict(operation='ForkHeight'),
            dict(operation='ForkLoad'),
            dict(fork_mid_height=0.35),
        ]:
            with self.assertRaises(ValueError):
                execute(extra)
        self.assertFalse(self.peer.calls[3066])
        key = execute(dict(method='forward', operation='ForkHeight', fork_mid_height=0.34, maxSpeed=1.5))
        live = self.task('executing', key)

        # §3.2.3 raises the fork during travel. Measure a partial lift followed
        # by stable height while moving and keep the independent speed ceiling.
        def cruise():
            status = self.site.units['V1'].wire.call(1005)
            self.assertTrue(0 <= status['vx'] <= 1.5)
            if status['vx'] > 0:
                height = self.site.units['V1'].wire.call(1028)['fork_height']
                self.assertGreater(height, 0.085)
                self.assertLessEqual(height, 0.34)
                return status['vx'], height

        speed, partial = wait(cruise, 2)
        self.assertEqual(speed, 1.5)
        self.assertLess(partial, 0.34)
        wait(lambda: cruise() == (1.5, 0.34), 2)
        self.assertNotIn('maxSpeed', live['segments'][0])
        with self.assertRaisesRegex(ValueError, '定高段'):
            self.site.request(dict(id=key, operation='cancel'), time.perf_counter_ns())
        done = self.task('succeeded', key)
        self.assertEqual(done['segments'][0]['max_speed'], 1.5)
        self.assertAlmostEqual(self.peer.fork['fork_height'], 0.34)
        self.assertFalse(self.peer.load)
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertFalse(self.peer.calls[3051])

    def traffic(self, n, scene='throat', speed=6, auto=False):
        from robokit_trial import holding_stations

        self.start(n=n, speed=speed, drop=True, auto=auto)
        self.cfg['holding_stations'] = holding_stations(n, scene)
        self.provision(n, scene)

    def wait_for_fleet_restart(self, size):
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == size and all(not s.peer.owner for s in self.peers))

    def test_recovery_with_partial_ownership_preserves_both_original_legs(self):
        self.traffic(4, speed=8)
        pickup = self.peers[2].peer
        dock = self.peers[3].peer
        self.submit(
            dict(id='test', type='transport', robot='V3', pickup='P3', target='D3', exit='B3'),
            dict(id='dock', type='charge', robot='V4', target='CP4', exit='B4'),
        )
        carrying = wait(lambda: next((j for j in self.site.snapshot()['tasks'] if j['id'] == 'test'
                                         and j['state'] == 'executing' and j['leg'] == 1), None))
        approaching = self.task('executing', 'dock')
        self.assertEqual(carrying['custody']['holder'], 'V3')
        self.assertEqual(approaching['leg'], 0)
        self.wait_for_fleet_restart(4)
        wait(lambda: pickup.station == 'D3' and not pickup.queue and dock.attached and not dock.queue)
        for name in ('V4', 'V3', 'V2'):
            self.op('acquire', name)
        wait(lambda: all(self.site.snapshot()['vehicles'][k]['owned'] for k in ('V4', 'V3', 'V2')))
        # With V1 missing, repeatedly checking a stopped vehicle must not create a departure intent.
        wait(lambda: all(j['state'] == 'unknown' and '控制权' in j['detail'] and 'V1' in j['detail']
                         for j in self.site.snapshot()['tasks']), 3)
        for key, original in [('test', carrying), ('dock', approaching)]:
            stopped = self.task('unknown', key)
            self.assertNotIn('blocked_send', stopped)
            for field in ('grant', 'leg', 'segments', 'map_id', 'command'):
                self.assertEqual(stopped[field], original[field])
        self.assertEqual([pickup.calls[3066], dock.calls[3066], dock.calls[6005]], [2, 1, 0])
        with self.db.lock:
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_intents').fetchone(), (3,))
        # Restart once more while the service is fenced, then reacquire every vehicle.
        self.wait_for_fleet_restart(4)
        self.acquire()
        for key, original in [('test', carrying), ('dock', approaching)]:
            done = self.task('succeeded', key)
            self.assertEqual(done['grant'], original['grant'])
            self.assertEqual(done['command'], original['command'])
            self.assertEqual(done['completed_legs'][original['leg']], original['segments'])
            self.assertNotIn('blocked_send', done)
        self.assertEqual([pickup.calls[3066], dock.calls[3066], dock.calls[6005]], [3, 2, 2])
        self.assertFalse(dock.attached or dock.charging or pickup.load)
        with self.db.lock:
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_intents').fetchone(), (5,))
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_cargo').fetchone(), (3,))

    def test_partial_control_does_not_delay_cutoff_or_release_a_docked_vehicle(self):
        self.upstream_site()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='E'))
        charging = self.task('charging')
        self.wait_for_fleet_restart(2)
        self.op('acquire', 'V1')
        self.task('charging')
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        wait(lambda: not self.peer.charging)
        def waiting():
            row = self.site.snapshot()['tasks'][0]
            return row if '控制权' in row['detail'] and row['state'] == 'unknown' else None
        held = wait(waiting, 4)
        self.assertEqual(held['power'], 'stopping')
        self.assertEqual(held['leg'], 0)
        self.assertNotIn('blocked_send', held)
        self.assertTrue(self.peer.attached)
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertEqual(held['grant'], charging['grant'])
        self.op('acquire', 'V2')
        done = self.task('cancelled')
        self.assertNotIn('complete_ns', done)
        self.assertFalse(self.peer.charging or self.peer.attached)
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertEqual(self.peer.station, 'E')

    def block_departures(self):
        self.traffic(4, speed=16)
        final_check = self.site.preflight

        def intercept(job, unit, claim):
            final_check(job, unit, claim)
            if job['leg'] == len(job['legs']) - 1:
                raise ValueError('试验拦截末段，未进入导航调用')

        self.site.preflight = intercept
        self.submit(
            dict(id='test', type='transport', robot='V3', pickup='P3', target='D3', exit='B3'),
            dict(id='dock', type='charge', robot='V4', target='CP4', exit='B4'),
        )

        def read_pair():
            jobs = self.site.snapshot()['tasks']
            if len(jobs) == 2 and all(j.get('blocked_send') and '原段尚未发出' in j['detail'] for j in jobs):
                return {j['id']: j for j in jobs}

        prior = wait(read_pair)
        self.assertEqual(prior['test']['custody']['holder'], 'D3')
        self.assertEqual(prior['dock']['leg'], 1)
        self.assertFalse(self.peers[3].peer.charging)
        self.assertTrue(self.peers[3].peer.attached)
        self.wait_for_fleet_restart(4)
        self.acquire()
        rows = wait(read_pair)
        result = {}
        for k, j in rows.items():
            self.assertEqual(j['blocked_send'], prior[k]['blocked_send'])
            result[k] = dict(operation='retry_leg', id=k, grant=j['grant'], task_id=j['blocked_send']['task_id'],
                             map_id=self.mid, revision=j['revision'], robot=j['vehicle'], confirm=True)
        return result

    def test_stopped_unsent_departures_recover_individually_from_original_ledger(self):
        bodies = self.block_departures()
        a = self.peers[2].peer
        b = self.peers[3].peer
        for key in ('dock', 'test'):
            request = bodies[key]
            current = self.task('unknown', key)
            for bad in (dict(revision=-1), dict(robot='V2'), dict(task_id='unrelated'),
                        dict(grant='stale'), dict(map_id=-1), dict(confirm=False)):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    self.site.request(dict(request, **bad), time.perf_counter_ns())
            answer = self.site.request(request, time.perf_counter_ns())
            self.assertEqual(answer['task_id'], request['task_id'])
            with self.assertRaises(ValueError):
                self.site.request(request, time.perf_counter_ns())
            done = self.task('succeeded', key)
            self.assertEqual(done['grant'], request['grant'])
            self.assertEqual(done['segments'], current['segments'])
            self.assertEqual(done['preflight_history'], [current['blocked_send']])
            self.assertNotIn('blocked_send', done)
            self.assertEqual(done['wire_sends'][-1]['task_id'], request['task_id'])
            if key == 'dock':
                self.assertEqual(a.calls[3066], 2)
                self.assertEqual(self.task('unknown')['custody']['holder'], 'D3')
        self.assertEqual([a.calls[3066], b.calls[3066], b.calls[6005]], [3, 2, 2])
        self.assertFalse(b.charging or b.attached or a.load)
        with self.db.lock:
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_intents').fetchone(), (5,))
            self.assertEqual(self.db.db.execute('SELECT count(*) FROM rk_cargo').fetchone(), (3,))

    def test_unsent_exit_rejects_missing_or_conflicting_peer_evidence(self):
        bodies = self.block_departures()
        departure = bodies['dock']
        wire = self.site.units['V4'].wire
        original = wire.call
        observed = self.task('unknown', 'dock')
        prior = observed['completed_legs'][0][-1]['task_id']
        claimed = observed['segments'][0]['task_id']

        def apply_bad(kind, *args, **kwargs):
            result = original(kind, *args, **kwargs)
            if fault == 'powered' and kind == 1007:
                return dict(result, charging=True)
            if fault == 'contact' and kind == 1007:
                return dict(result, auto_charge=False)
            if kind == 1110 and args:
                for row in result['task_status_package']['task_status_list']:
                    if row['task_id'] == prior and fault == 'history':
                        row['status'] = 404
                    if row['task_id'] == claimed and fault == 'accepted':
                        row['status'] = 4
                if fault == 'empty':
                    return dict(task_status_package=dict(task_status_list=[]))
            return result

        wire.call = apply_bad
        for fault in ('history', 'empty', 'accepted', 'powered', 'contact'):
            for key in ('dock', 'test'):
                with self.subTest(fault=fault, order=key), self.assertRaises(ValueError):
                    self.site.request(bodies[key], time.perf_counter_ns())
        wire.call = original
        self.assertEqual(self.task('unknown', 'dock')['blocked_send'], observed['blocked_send'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [0, 0, 2, 1])
        self.assertEqual(self.peers[3].peer.calls[6005], 2)
        self.assertTrue(self.peers[3].peer.attached)
        self.site.request(departure, time.perf_counter_ns())
        self.task('succeeded', 'dock')
        self.assertEqual(self.peers[3].peer.calls[3066], 2)

    def test_undock_after_reboot_still_waits_for_an_occupied_exit(self):
        self.upstream_site()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='E'))
        original = self.task('charging')
        self.site.close()
        # During the outage an independent, unassigned peer moved to the planned exit.
        peer = self.peers[1].peer
        with peer.lock:
            peer.station = 'E'
            peer.x, peer.y = peer.points['E']
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 2 and all(not s.peer.owner for s in self.peers))
        self.acquire()
        self.task('charging')
        self.assertEqual(self.site.snapshot()['vehicles']['V2']['station'], 'E')
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        wait(lambda: not self.peer.charging)

        def checked():
            j = self.site.snapshot()['tasks'][0]
            return j if self.peer.calls[3066] != 1 or '占用重叠' in j.get('detail', '') else None

        held = wait(checked, 5)
        self.assertEqual(self.peer.calls[3066], 1, 'dispatched into the occupied exit')
        self.assertEqual(held['leg'], 0)
        self.assertEqual(held['power'], 'stopping')
        self.assertEqual(held['grant'], original['grant'])
        self.assertTrue(self.peer.attached)
        self.assertNotIn('blocked_send', held)
        with peer.lock:
            peer.station = 'A2'
            peer.x, peer.y = peer.points['A2']
        wait(lambda: self.site.snapshot()['vehicles']['V2']['station'] == 'A2')
        done = self.task('cancelled')
        self.assertEqual(done['grant'], original['grant'])
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.peer.station, 'E')

    def test_exit_occupied_between_commit_and_send_must_be_reviewed_after_clearance(self):
        self.upstream_site()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='E'))
        charging = self.task('charging')
        peer = self.peers[1].peer
        initial = self.site.preflight
        at_commit = []

        def move_other_to(station):
            with peer.lock:
                peer.station = station
                peer.x, peer.y = peer.points[station]
            wait(lambda: self.site.units['V2'].observe()['current_station'] == station, 3)

        def newly_occupied(job, unit, claim):
            if job['leg'] == 1 and not at_commit:
                at_commit.append(job['segments'][0]['task_id'])
                move_other_to('E')
            initial(job, unit, claim)

        self.site.preflight = newly_occupied
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())

        def blocked():
            row = self.site.snapshot()['tasks'][0]
            return row if row.get('blocked_send') and '原段尚未发出' in row['detail'] else None

        job = wait(blocked, 6)
        self.assertEqual(job['grant'], charging['grant'])
        self.assertEqual(at_commit, [job['blocked_send']['task_id']])
        self.assertIn('占用重叠', job['blocked_send']['detail'])
        self.assertTrue(job['interrupted'] and self.peer.attached and not self.peer.charging)
        request = dict(operation='retry_leg', id='test', robot='V1', task_id=at_commit[0],
                       map_id=self.mid, grant=job['grant'], revision=job['revision'], confirm=True)
        with self.assertRaisesRegex(ValueError, '占用重叠'):
            self.site.request(request, time.perf_counter_ns())
        move_other_to('A2')
        for item in (
            dict(interrupted=False), dict(interrupted_soc=None), dict(power_off_ns=0),
            dict(contact_ns=job['power_stop_ns'] + 1), dict(leg=0), dict(power='starting'),
            dict(wire_sends=job['wire_sends'] + [dict(task_id=at_commit[0])]),
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                self.site.check_unsent(dict(job, **item))
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertEqual(self.task('unknown')['revision'], job['revision'])
        self.site.request(request, time.perf_counter_ns())
        done = self.task('cancelled')
        self.assertNotIn('complete_ns', done)
        self.assertFalse(self.peer.attached or self.peer.charging)
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertEqual(done['wire_sends'][-1]['task_id'], at_commit[0])
        self.assertEqual(done['preflight_history'], [job['blocked_send']])

    def test_gate_restart_preserves_unsent_suffix(self):
        self.traffic(2)
        self.submit(dict(id='test', robot='V1', target='B1'), dict(id='next', robot='V2', target='B2'))
        self.task('executing')
        self.control('pause')
        self.task('paused')
        held = self.task('holding', 'next')
        self.assertEqual(held['goals'], ['H2'])
        self.assertIn('V1', held['detail'])
        self.assertEqual(self.peers[1].peer.calls[3066], 1)
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 2 and all(not p.peer.owner for p in self.peers))
        self.acquire()
        self.task('paused')
        self.task('holding', 'next')
        self.control('resume')
        first = self.task('succeeded')
        next_job = self.task('succeeded', 'next', 18)
        self.assertEqual(held['grant'], next_job['grant'])
        self.assertEqual(held['segments'], next_job['completed_legs'][0])
        self.assertGreater(next_job['crossing_ns'], first['complete_ns'])
        self.assertEqual([p.peer.calls[3066] for p in self.peers], [1, 2])

    def test_gate_rejects_missing_history_and_releases_after_cancel(self):
        self.traffic(2)
        self.submit(dict(id='test', robot='V1', target='B1'), dict(id='next', robot='V2', target='B2'))
        self.task('executing')
        self.control('pause')
        self.task('paused')
        h = self.task('holding', 'next')
        peer = self.peers[1].peer
        request = dict(id='next', operation='cancel')
        wire = self.site.units['V2'].wire
        rpc = wire.call

        def missing(kind, *args, **kw):
            if kind == 1110 and args:
                return dict(task_status_package=dict(task_status_list=[]))
            return rpc(kind, *args, **kw)

        wire.call = missing
        with self.assertRaises(ValueError):
            self.site.request(request, time.perf_counter_ns())
        self.assertEqual(self.task('holding', 'next')['grant'], h['grant'])
        wire.call = rpc
        self.site.request(request, time.perf_counter_ns())
        self.task('cancelled', 'next')
        self.assertEqual(peer.calls[3066], 1)
        self.assertEqual(peer.station, 'H2')

    def test_four_way_crossing_has_one_admission_at_a_time(self):
        self.traffic(4, 'junction', speed=18)
        self.submit(*[dict(id=f'x{i}', robot=f'V{i}', target=f'B{i}') for i in range(1, 5)])
        rows = [self.task('succeeded', f'x{i}', 20) for i in range(1, 5)]
        for earlier, later in zip(rows, rows[1:]):
            self.assertGreater(later['crossing_ns'], earlier['complete_ns'])
            self.assertLess(later['stopped_ns'], later['crossing_ns'])
        self.assertEqual([p.peer.calls[3066] for p in self.peers], [1, 2, 2, 2])

    def test_adaptive_keeps_an_alternate_path_for_the_second_order(self):
        self.traffic(2, 'shift', speed=14)
        with self.site.lock:
            self.peers[0].peer.soc = 0.225
            self.peers[1].peer.soc = 0.228
            wait(
                lambda: self.site.units['V1'].observe()['battery_level'] == 0.225
                and self.site.units['V2'].observe()['battery_level'] == 0.228
            )
            self.submit(dict(id='test', target='B1'), dict(id='second', target='B2'))
        a, b = self.task('succeeded'), self.task('succeeded', 'second')
        self.assertEqual((a['vehicle'], b['vehicle']), ('V1', 'V2'))
        self.assertEqual(a['selection']['paired']['job'], 'second')
        self.assertEqual(b['conflict']['action'], 'detour')
        self.assertLessEqual(b['conflict']['detected_ns'], b['conflict']['confirmed_ns'])
        self.assertIn(['X2', 'Y2'], b['legs'][0])
        self.assertLess(b['output_ns'], a['complete_ns'])

    def test_pair_prices_energy_for_both_requests_before_accepting_a_wait(self):
        # First measured in the 27th batch. Picking the higher-SOC truck for B1 forces
        # the other truck to wait at H1. Assigning it to B1 leaves X2-Y2 free for B2.
        self.traffic(2, 'shift', speed=14)
        with self.site.lock:
            self.peer.soc = 0.460
            self.peers[1].peer.soc = 0.616
            wait(
                lambda: self.site.units['V1'].observe()['battery_level'] == 0.460
                and self.site.units['V2'].observe()['battery_level'] == 0.616
            )
            self.submit(dict(id='test', target='B1'), dict(id='second', target='B2'))
        a, b = self.task('succeeded'), self.task('succeeded', 'second')
        self.assertEqual((a['vehicle'], b['vehicle']), ('V1', 'V2'))
        decision = a['selection']['paired']
        self.assertLess(decision['parallel_score'], decision['serial_score'])
        self.assertNotIn('gate', b)
        self.assertEqual(b['conflict']['action'], 'detour')
        self.assertTrue(self.site.roads().held(a).isdisjoint(self.site.roads().held(b)))
        self.assertLess(b['output_ns'], a['complete_ns'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [1, 1])

    def test_pair_costs_do_not_reassign_an_urgent_move_for_a_normal_one(self):
        self.traffic(2, 'shift', speed=14)
        with self.site.lock:
            self.peer.soc = 0.460
            self.peers[1].peer.soc = 0.616
            wait(
                lambda: self.site.units['V1'].observe()['battery_level'] == 0.460
                and self.site.units['V2'].observe()['battery_level'] == 0.616
            )
            self.submit(dict(id='test', target='B1', priority=100), dict(id='second', target='B2'))
        a, b = self.task('succeeded'), self.task('succeeded', 'second')
        self.assertEqual((a['vehicle'], b['vehicle']), ('V2', 'V1'))
        self.assertNotIn('paired', a['selection'])
        self.assertEqual(b['conflict']['action'], 'approach')
        self.assertGreater(b['crossing_ns'], b['stopped_ns'])

    def test_idle_charge_never_moves_to_another_exit_and_remembers_same_map(self):
        self.traffic(1, 'network', speed=16, auto=True)
        self.cfg['idle_forecast'] = True
        with self.site.lock:
            self.peer.soc = 0.226
            self.peer.charge_rate = 0.5
            self.peer.drain = 0.003
            wait(lambda: self.site.units['V1'].observe()['battery_level'] == 0.226)
            self.site.set_control(
                dict(
                    operation='set_charger',
                    charger='CPB1',
                    available=False,
                    reason='检修',
                    confirm=True,
                    map_id=self.mid,
                    revision=self.site.controls['revision'],
                )
            )
            self.submit(dict(id='test', target='B1'))
        self.task('succeeded')
        wait(lambda: self.site.snapshot()['energy_wait'].get('V1'))
        self.assertEqual(self.peer.calls[3066], 1)
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 1 and self.peer.owner is None)
        self.acquire()
        wait(lambda: self.site.snapshot()['energy_wait'].get('V1'))
        self.assertEqual(self.peer.calls[3066], 1)
        with self.site.lock:
            self.site.set_control(
                dict(
                    operation='set_charger',
                    charger='CPB1',
                    available=True,
                    reason='已恢复',
                    confirm=True,
                    map_id=self.mid,
                    revision=self.site.controls['revision'],
                )
            )
        j = wait(
            lambda: next(
                (j for j in self.site.snapshot()['tasks'] if j.get('energy') and j['state'] == 'succeeded'),
                None,
            )
        )
        self.assertEqual(j['energy']['reason'], 'idle_forecast')
        self.assertEqual(j['goals'], ['CPB1', 'B1'])
        self.assertEqual(self.peer.calls[6005], 2)

    def test_predictive_charge_returns_to_work(self):
        self.traffic(1, 'network', speed=16, auto=True)
        with self.peer.lock:
            self.peer.soc = 0.21
            self.peer.charge_rate = 0.5
        wait(lambda: self.site.units['V1'].observe()['battery_level'] == 0.21)
        self.submit(dict(id='test', target='B1', robot='V1'))
        task = self.task('succeeded', timeout=18)
        energy = next(j for j in self.site.snapshot()['tasks'] if j.get('energy'))
        self.assertEqual(energy['energy']['reason'], 'forecast')
        self.assertEqual(energy['goals'], ['CPA1', 'A1'])
        self.assertGreater(task['commit_ns'], energy['complete_ns'])
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertFalse(self.peer.attached)

    def test_original_corridor_handoff_after_clearance(self):
        self.start(n=2, speed=6, drop=True)
        self.cfg.update(holding_stations=['M0', 'N0'], clearance_stations=['M0', 'N0'])
        self.provision(2, 'mixed')
        self.submit(dict(id='test', target='B1', robot='V1'), dict(id='next', target='B2', robot='V2'))
        self.task('executing')
        self.assertNotIn('vehicle', self.task('queued', 'next'))
        first = self.task('succeeded')
        second = self.task('succeeded', 'next')
        self.assertEqual(first['clearance'], 'N0')
        self.assertEqual(second['gate'], 'M0')
        self.assertLess(first['cleared_ns'], second['commit_ns'])
        self.assertLess(second['output_ns'], first['complete_ns'])
        self.assertLess(first['complete_ns'], second['crossing_ns'])
        self.assertEqual([s.peer.calls[3066] for s in self.peers], [2, 2])

    def upstream_site(self):
        from robokit_scenarios import Plan

        self.start(n=2, speed=15, drop=True)
        self.peer.charge_rate = 0.002
        plan = Plan('ChargeEntry')
        for name, x, y in [('A1', -10, 0), ('A2', -10, 12), ('K', 6, 0), ('E', 16, 10)]:
            plan.point(name, x, y)
        plan.point('CP', 16, 0, 'ChargePoint')
        plan.chain('A2', 'A1', 'K', 'CP', 'E')
        self.mid = self.add(plan.document())
        self.site.apply(self.mid)
        for i in (1, 2):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['dispatch_ready'])

    def test_powered_dock_can_retire_only_the_cleared_approach(self):
        self.upstream_site()
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='E'))
        active = self.task('charging')
        self.submit(dict(id='visit', robot='V2', target='A1'))
        other = self.task('succeeded', 'visit', 5)
        self.assertTrue(self.peer.charging and self.peer.attached)
        self.assertLessEqual(active['power_rise_ns'], other['commit_ns'])
        road = self.site.roads()
        claimed = road.held(active)
        self.assertTrue(road.cells('K', 'CP').issubset(claimed))
        self.assertTrue(road.cells('CP', 'E').issubset(claimed))
        self.assertTrue(road.cells('A2', 'A1').isdisjoint(claimed))
        receipt = active['charge_entry']
        for field, value in (
            ('vehicle', 'V2'),
            ('map_id', -1),
            ('plug', 'E'),
            ('grant', 'bad'),
            ('run', 'past'),
            ('segments', []),
            ('exit_route', []),
            ('last_edge', ['A1', 'K']),
            ('verified_ns', 0),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                road.held(dict(active, charge_entry={**receipt, field: value}))
        legacy = {k: v for k, v in active.items() if k != 'charge_entry'}
        self.assertTrue(road.cells('A1', 'K').issubset(road.held(legacy)))
        self.submit(dict(id='last', robot='V2', target='K'))
        wait(lambda: self.task('queued', 'last')['detail'].startswith('等待清场'))
        self.assertEqual(self.peers[1].peer.calls[3066], 1)
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        final = self.task('cancelled')
        self.assertTrue(road.cells('K', 'CP').issubset(road.held(final)))
        last = self.task('succeeded', 'last')
        self.assertNotIn('complete_ns', final)
        self.assertLess(final['charge_exit_ns'], last['commit_ns'])
        self.assertEqual(self.peer.station, 'E')
        self.assertEqual(self.peer.calls[6005], 2)

    def test_charge_entry_needs_fresh_pose_and_recovers_after_reboot(self):
        self.upstream_site()
        wire = self.site.units['V1'].wire
        original = wire.call
        stale = True

        def override(kind, *args, **kwargs):
            result = original(kind, *args, **kwargs)
            if stale and kind == 1004 and self.peer.charging:
                return dict(result, current_station='A1')
            return result

        wire.call = override
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='E'))

        def awaiting():
            return next((j for j in self.site.snapshot()['tasks'] if '充电停靠位置' in j.get('detail', '')), None)

        fenced = wait(awaiting)
        self.assertEqual(fenced['state'], 'unknown')
        self.assertNotIn('charge_entry', fenced)
        self.assertTrue(self.site.roads().cells('A1', 'K').issubset(self.site.roads().held(fenced)))
        self.submit(dict(id='visit', robot='V2', target='A1'))
        time.sleep(0.25)
        self.assertFalse(self.peers[1].peer.calls[3066])
        stale = False
        charging = self.task('charging')
        self.task('succeeded', 'visit')
        self.assertTrue(self.peer.charging)
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        wait(lambda: self.site.health()['online'] == 2 and all(not s.peer.owner for s in self.peers))
        self.task('unknown')
        self.acquire()
        recovered = self.task('charging')
        self.assertEqual(charging['charge_entry'], recovered['charge_entry'])
        self.assertTrue(self.peer.charging)
        self.assertEqual(self.peer.calls[6005], 1)
        self.site.request(dict(id='test', operation='stop_charge', robot='V1'), time.perf_counter_ns())
        self.task('cancelled')
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.peer.calls[6005], 2)

    def test_lost_power_replies_do_not_enable_unproven_departure(self):
        self.start(speed=14)
        self.provision()
        self.peer.charge_rate = 0.01
        wire = self.site.units['V1'].wire
        original = wire.call
        unavailable = False

        def disturbed(kind, *args, **kwargs):
            if unavailable and kind == 1110 and args:
                return dict(task_status_package=dict(task_status_list=[]))
            answer = original(kind, *args, **kwargs)
            if kind == 6005:
                raise OSError('relay reply lost')
            return answer

        wire.call = disturbed
        self.submit(dict(id='test', type='charge', robot='V1', target='CP', exit='B1'))
        self.task('charging')
        unavailable = True
        with self.peer.lock:
            self.peer.soc = 0.91
        self.task('unknown')
        time.sleep(0.4)
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(self.peer.calls[6005], 1)
        self.assertTrue(self.peer.attached)
        unavailable = False
        self.task('succeeded')
        self.assertEqual(self.peer.calls[3066], 2)
        self.assertEqual(self.peer.calls[6005], 2)
        self.assertFalse(self.peer.attached or self.peer.charging)

    def charge_row(self, *, front=8, zones=()):
        from robokit_scenarios import Plan

        n = 6 if zones else 4
        self.start(n=n, speed=10, auto=True)
        plan = Plan('chargeRow')
        plan.point('F', -10, 0, 'ChargePoint')
        for i in range(1, n + 1):
            x, y = (16 * (i - 1), 0) if i <= 4 else (0, 28 * (i - 4))
            station = plan.point(f'A{i}', x, y)
            plan.link(station, plan.point(f'B{i}', x, y + 8))
            if i <= 4:
                plan.link(station, 'F' if i == 1 else f'C{i - 1}')
                if i < 4:
                    plan.link(station, plan.point(f'C{i}', x + front, y, 'ChargePoint'))
            else:
                plan.link(station, plan.point('D' if i == 5 else 'E', x + 8, y, 'ChargePoint'))
        self.mid = self.add(plan.document())
        self.site.apply(self.mid)
        for i in range(1, n + 1):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['eligible'] == n)
        with self.site.lock:
            for plug in zones:
                self.site.set_control(
                    dict(
                        operation='set_traffic_zone',
                        zone='shared-' + plug,
                        stations=['F', plug],
                        capacity=1,
                        confirm=True,
                        map_id=self.mid,
                        revision=self.site.controls['revision'],
                    )
                )
            # Present all low-charge observations to the same scheduling decision.
            for i, station in enumerate(self.peers, 1):
                with station.peer.lock:
                    station.peer.charge_rate = 0.5
                    station.peer.soc = round(0.12 + 0.01 * i, 2)
            wait(lambda: all(u.observe()['battery_level'] < 0.2 for u in self.site.units.values()))
        wait(lambda: len(self.site.snapshot()['tasks']) == n)
        wait(lambda: all(j['state'] == 'succeeded' for j in self.site.snapshot()['tasks']))
        tasks = {j['vehicle']: j for j in self.site.snapshot()['tasks']}
        self.assertEqual(len(tasks), n)
        self.assertTrue(all(j['charged_soc'] >= 0.9 for j in tasks.values()))
        self.assertTrue(all(p.peer.calls[6005] == 2 for p in self.peers))
        for i in range(1, n + 1):
            self.assertEqual(tasks[f'V{i}']['goals'][-1], f'A{i}')
        return tasks

    def test_chain_of_plugs_preserves_the_only_remaining_route(self):
        tasks = self.charge_row()
        self.assertLess(max(j['commit_ns'] for j in tasks.values()), min(j['complete_ns'] for j in tasks.values()))
        self.assertEqual([tasks[f'V{i}']['goals'][0] for i in range(1, 5)], ['F', 'C1', 'C2', 'C3'])
        first = tasks['V1']
        self.assertEqual(first['energy']['alternative']['group_size'], 4)
        self.assertEqual(first['energy']['alternative']['vehicle'], 'V2')
        self.assertIn('4 车协同选桩', first['selection']['reason'])

    def test_chain_cannot_spend_the_detour_allowance_once_per_car(self):
        # Three separate 8 m detours would each fit in 9 m, but 24 m does not.
        tasks = self.charge_row(front=6)
        self.assertEqual([tasks[f'V{i}']['goals'][0] for i in range(1, 5)], ['C1', 'C2', 'C3', 'C3'])
        self.assertLess(tasks['V3']['complete_ns'], tasks['V4']['commit_ns'])

    def test_charging_preview_cannot_displace_a_different_group_in_a_zone(self):
        # Using F would start V4 sooner at the cost of delaying both V5 and V6.
        tasks = self.charge_row(zones=('D', 'E'))
        initial = min(j['complete_ns'] for j in tasks.values())
        wave = {v: j['goals'][0] for v, j in tasks.items() if j['commit_ns'] < initial}
        self.assertEqual(wave, {'V1': 'C1', 'V2': 'C2', 'V3': 'C3', 'V5': 'D', 'V6': 'E'})
        self.assertLess(tasks['V3']['complete_ns'], tasks['V4']['commit_ns'])

    def test_equal_charge_need_reserves_the_only_reachable_plug_first(self):
        from robokit_energy_matrix import plant

        self.start(n=2, speed=15, auto=True)
        self.mid = self.add(plant(2, 'scarce')[0])
        self.site.apply(self.mid)
        for i in (1, 2):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['eligible'] == 2)
        with self.site.lock:
            for station in self.peers:
                with station.peer.lock:
                    station.peer.charge_rate = 0.5
                    station.peer.soc = 0.18
            wait(lambda: all(u.observe()['battery_level'] == 0.18 for u in self.site.units.values()))
        tasks = wait(lambda: self.site.snapshot()['tasks'])
        # Allow asynchronous publication. A vehicle cannot finish, return and give up C0 in this window.
        if len(tasks) < 2:
            time.sleep(0.5)
            tasks = self.site.snapshot()['tasks']
        self.assertEqual({j['spec']['robot']: j['spec']['target'] for j in tasks}, {'V1': 'CP1', 'V2': 'C0'})
        wait(lambda: all(j['state'] == 'succeeded' for j in self.site.snapshot()['tasks']))
        self.assertTrue(all(peer.peer.calls[6005] == 2 for peer in self.peers))

    def uneven_charge(self, *, first=0.16, zone=False, layout='unequal'):
        from robokit_energy_matrix import plant

        self.start(n=2, speed=10, auto=True)
        self.mid = self.add(plant(2, layout)[0])
        self.site.apply(self.mid)
        for i in (1, 2):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['eligible'] == 2)
        with self.site.lock:
            if zone:
                self.site.set_control(
                    dict(
                        operation='set_traffic_zone',
                        zone='charge',
                        stations=['C0', 'CP1'],
                        capacity=1,
                        confirm=True,
                        map_id=self.mid,
                        revision=self.site.controls['revision'],
                    )
                )
            for station, soc in zip(self.peers, (first, 0.19)):
                with station.peer.lock:
                    station.peer.charge_rate = 0.5
                    station.peer.soc = soc
            wait(lambda: all(u.observe()['battery_level'] < 0.2 for u in self.site.units.values()))
        wait(lambda: len(self.site.snapshot()['tasks']) == 2, 12)
        wait(lambda: all(j['state'] == 'succeeded' for j in self.site.snapshot()['tasks']), 14)
        return sorted(self.site.snapshot()['tasks'], key=lambda j: j['commit_ns'])

    def test_adaptive_charge_serves_lower_soc_first_without_occupying_the_only_shared_plug(self):
        tasks = self.uneven_charge()
        self.assertEqual([j['vehicle'] for j in tasks], ['V1', 'V2'])
        self.assertEqual([j['goals'] for j in tasks], [['CP1', 'A1'], ['C0', 'A2']])
        self.assertLess(tasks[1]['commit_ns'], tasks[0]['complete_ns'])
        preview = tasks[0]['energy']['alternative']
        self.assertEqual((preview['vehicle'], preview['plug']), ('V2', 'C0'))
        self.assertAlmostEqual(preview['extra_m'], 4)
        self.assertIn('C0', tasks[0]['selection']['reason'])
        self.assertTrue(all(j['charged_soc'] >= 0.9 for j in tasks))
        self.assertTrue(all(peer.peer.calls[6005] == 2 for peer in self.peers))

    def check_shared_queue(self, tasks):
        first, second = tasks
        self.assertEqual([j['vehicle'] for j in tasks], ['V1', 'V2'])
        self.assertEqual([j['goals'] for j in tasks], [['C0', 'A1'], ['C0', 'A2']])
        self.assertNotIn('alternative', first['energy'])
        self.assertLess(first['complete_ns'], second['commit_ns'])
        self.assertTrue(all(peer.peer.calls[6005] == 2 for peer in self.peers))

    def test_no_spare_plug_detour_with_common_capacity_limit(self):
        self.check_shared_queue(self.uneven_charge(zone=True))

    def test_no_spare_plug_detour_across_charge_reserve(self):
        # The central 16 m round trip needs 2.8%, the 20 m spare trip needs 3%.
        tasks = self.uneven_charge(first=0.029)
        self.check_shared_queue(tasks)
        self.assertEqual(tasks[0]['energy']['available'], 1)

    def test_no_spare_plug_detour_beyond_occupied_wait_cost(self):
        tasks = self.uneven_charge(layout='remote')
        self.check_shared_queue(tasks)
        self.assertEqual(tasks[0]['energy']['available'], 2)

    def test_single_charger_queue_lowest_first(self):
        self.start(n=2, speed=15, auto=True)
        doc = layout(2)
        doc['advancedPointList'].append(
            dict(instanceName='CP', className='ChargePoint', pos=dict(x=-9, y=4), ignoreDir=True)
        )
        for a in ['A1', 'A2']:
            for u, v in [(a, 'CP'), ('CP', a)]:

                def point(k):
                    return dict(
                        instanceName=k,
                        pos=next(p['pos'] for p in doc['advancedPointList'] if p['instanceName'] == k),
                    )

                gear = int(u == 'CP')
                doc['advancedCurveList'].append(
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
        self.mid = self.add(doc)
        self.site.apply(self.mid)
        for i, station in enumerate(self.peers, 1):
            self.op('locate', f'V{i}', station=f'A{i}', map_id=self.mid)
        wait(lambda: self.site.health()['dispatch_ready'])
        with self.site.lock:
            for station, level in zip(self.peers, (0.18, 0.12)):
                with station.peer.lock:
                    station.peer.charge_rate = 0.5
                    station.peer.soc = level
            wait(lambda: all(u.observe()['battery_level'] < 0.2 for u in self.site.units.values()))
        wait(lambda: self.site.snapshot()['energy_wait'].get('V1'))
        self.assertFalse(self.peers[0].peer.calls[3066])
        wait(lambda: sum(j['state'] == 'succeeded' for j in self.site.snapshot()['tasks']) == 2, 18)
        rows = sorted(self.site.snapshot()['tasks'], key=lambda j: j['commit_ns'])
        self.assertEqual([j['vehicle'] for j in rows], ['V2', 'V1'])
        self.assertLess(rows[0]['complete_ns'], rows[1]['commit_ns'])
        self.assertTrue(all(j['charged_soc'] >= 0.9 for j in rows))
        self.assertTrue(all(not s.peer.charging and not s.peer.attached for s in self.peers))

    def test_cas_catalog_ids_stay_bound_when_first_disconnects(self):
        self.start(n=2)
        self.op('release')
        self.manage('exclude')
        self.manage('disconnect')
        labels = dict(brand='测试品牌', motor_brand='演练电机', radar_brand='')
        self.manage('edit', 'V2', alias='二号叉车', profile=labels)
        rows = self.site.vehicles()
        self.assertEqual([(r['id'], r['vehicle_id']) for r in rows], [(1, 'V1'), (2, 'V2')])
        self.assertFalse(rows[0]['telemetry']['online'])
        self.assertEqual(rows[1]['telemetry']['vehicle']['vehicle_id'], 'V2')
        self.assertEqual(rows[1]['name'], '二号叉车')
        self.assertEqual(rows[1]['port'], self.base + 197)
        with self.assertRaises(ValueError):
            self.manage('edit', 'V2', profile=dict(labels, host='127.0.0.1'))
        self.manage('remove')
        self.assertEqual(self.site.vehicles()[0]['id'], 2)
        self.site.close()
        self.site = RoboKitFleet(self.db, self.cfg, True)
        v = self.site.vehicles()[0]
        self.assertEqual((v['id'], v['vehicle_id'], v['motor_brand']), (2, 'V2', '演练电机'))

    def test_rk_cas_debug_respects_speed_and_motion_limits(self):
        self.start()
        for speed in [0, 0.2, True]:
            with self.assertRaises(ValueError):
                self.op('jog', direction='forward', speed=speed)
        with self.assertRaises(ValueError):
            self.op('jog', direction='right', turn=0.11)
        self.assertFalse(self.peer.calls[2010])
        self.op('jog', direction='right', speed=0.08, turn=0.03)
        self.assertEqual((self.peer.velocity, self.peer.turn), (0.08, -0.03))
        self.assertTrue(self.op('stop')['confirmed'])
        self.provision()
        with self.assertRaises(ValueError):
            self.op('arc', amount=10, radius=2, speed=0.08)
        self.assertFalse(self.peer.calls[3058])


class EnduranceTests(unittest.TestCase):
    def test_read_interruption_requires_original_process_and_never_replays_writes(self):
        from unittest.mock import Mock
        from robokit_endurance import read_state

        with tempfile.TemporaryDirectory() as folder:
            t = Mock(folder=Path(folder))
            t.child.pid = 712
            t.child.poll.return_value = None
            t.api.return_value = dict(pid=712, ready=True)
            t.state.side_effect = [ConnectionRefusedError(), dict(tasks=[])]
            self.assertEqual(read_state(t), dict(tasks=[]))
            t.api.assert_called_once_with('health')
            t.api.return_value = dict(pid=713, ready=True)
            t.state.side_effect = ConnectionRefusedError()
            with self.assertRaises(RuntimeError):
                read_state(t)
            t.child.poll.return_value = 1
            with self.assertRaises(ConnectionRefusedError):
                read_state(t)
            t.orders.assert_not_called()
            self.assertEqual(t.state.call_count, 4)
            failures = [json.loads(s) for s in (t.folder / 'read_errors.jsonl').read_text().splitlines()]
            self.assertEqual([bool(s.get('restored_ns')) for s in failures], [True, False, False])
