"""Regression tests for workshop assignment, trajectory and truncated queue safety."""
import itertools
from pathlib import Path
import math
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from dispatch_core.finish_time import assign_finish
from dispatch_core.travel_time import duration, straight
from field.robokit_continuation import after_cut, sequence_ok
from sim.robokit_steering import bend
from robokit_coil_safety import spacing, separation


class WorkshopStrategy(unittest.TestCase):

    def test_dependent_permit_requires_a_bracketed_parent_confirmation(self):
        from robokit_coil_review import parent_observed

        batch = dict(enter=1, ack_start_ns=4, ack=9, reply_ns=6)
        self.assertEqual(parent_observed(batch, dict(observed_ns=6)), 9)
        self.assertEqual(parent_observed(dict(batch, reply_ns=11), dict(observed_ns=11)), 11)
        self.assertIsNone(parent_observed(batch, dict(observed_ns=4)))
        self.assertIsNone(parent_observed(dict(batch, reply_ns=3), dict(observed_ns=3)))
        self.assertIsNone(parent_observed(dict(batch, ack_start_ns=None), dict(observed_ns=6)))
        self.assertIsNone(parent_observed(dict(batch, enter=5), dict(observed_ns=6)))
        self.assertIsNone(parent_observed(dict(batch, ack=3), dict(observed_ns=6)))
        self.assertIsNone(parent_observed(dict(batch, reply_ns=None), dict(observed_ns=6)))

    def test_independent_garage_advance_needs_both_real_stops_and_the_parent_terminal(self):
        from robokit_coil_review import material_receipt
        from copy import deepcopy

        old = dict(ids=['one'], vehicle='V21', grant='first', leg=0, captured_moves=True,
                   commit_ns=3, before_send=4, enter=5, ack=6)
        new = dict(old, ids=['two'], grant='next', commit_ns=11, before_send=12, enter=13, ack=14)
        road = dict(new, ids=['three'], leg=1, commit_ns=20, before_send=21, enter=22, ack=23)
        tasks = dict(back=dict(batches=[old, new, road]),
                     out=dict(complete_ns=9, batches=[dict(grant='g', ids=['outbound'], vehicle='V1',
                                                          enter=1, ack_start_ns=1, ack=2, reply_ns=2)]))
        release = dict(parked=True, job='out', vehicle='V1', grant='g', station='BP10', source='BP09',
                       tag=1005, map_id=2, verified_ns=9)
        receipt = dict(grant='first', vehicle='V21', station='BL1', map_id=2, ids=['one'], stopped_ns=8)
        job = dict(
            id='back', grant='next', map_id=2, vehicle='V21', start='BL1', approach_stop='BL0',
            stock_after=['out'], stock_moves=[['BP10', 'BP09', 1005]],
            completed_legs=[[dict(source_id='BL1', id='BL0', task_id='two')]],
            garage_pass=dict(receipt=receipt, start='BL2', station='BL1', grant='first', delivery=release,
                             vehicle='V21', destination='BL0', map_id=2, successor='next', checked_ns=10,
                             segments=[dict(source_id='BL2', id='BL1', task_id='one')]),
            material_stage=dict(job='out', vehicle='V1', grant='g', segment='outbound', map_id=2, tag=1005,
                                source='BP10', target='BP09', authority='next', assigned='V21',
                                release=release, observed_ns=2, bins=[14,15], rechecked_ns=17),
            approach_receipt=dict(receipt, grant='next', ids=['two'], station='BL0', stopped_ns=16, released_ns=19),
        )

        def check(row, terminal):
            errors = []
            material_receipt(row, old, tasks, terminal, errors, {'BL1':['B','gate'], 'BL0':['B','gate']})
            return errors

        times = {'one': 7, 'two': 15}
        self.assertEqual(check(job, times), [])
        tasks['out']['batches'][0]['ack'] = 4
        self.assertTrue(check(job, times))  # A reply end later than the original first commit is still refused.
        tasks['out']['batches'][0]['ack'] = 2
        self.assertTrue(check(job, dict(times, one=9)))
        self.assertTrue(check(job, dict(times, two=17)))
        for field, value in [('checked_ns', 8), ('successor','stale'), ('delivery',dict(release,verified_ns=8))]:
            changed = deepcopy(job)
            changed['garage_pass'][field] = value
            self.assertTrue(check(changed, times))

    def test_confirmation_requires_a_fresh_matching_admission_for_each_13066(self):
        from robokit_coil_audit import controller_receipts

        a = dict(vehicle='V1', ids=['a', 'b'], accepted_ns=11)
        ok = dict(vehicle='V1', ids=a['ids'], op=3066, reply=13066, received_ns=10,
                  start_ns=12, sent_ns=13, ret_code=0)
        for bad in [
            dict(ok, ids=['b', 'a']), dict(ok, ids=['a']), dict(ok, vehicle='V2'),
            dict(ok, ids=['a', 'a']), dict(ok, received_ns=12), dict(ok, start_ns=10),
            dict(ok, ret_code=False), dict(ok, ret_code=None),
        ]:
            with self.subTest(bad=bad):
                errors = []
                self.assertFalse(controller_receipts([a], [bad], errors)[1])
                self.assertTrue(errors)
        errors = []
        _, ack, _ = controller_receipts([a, dict(a, ids=['c', 'b'])], [ok, ok], errors)
        self.assertEqual(ack, {'a': ok})
        self.assertEqual(len(errors), 2)

    def test_lost_answer_waits_for_all_original_segment_ids_on_the_same_vehicle(self):
        from robokit_coil_audit import controller_receipts

        a = dict(vehicle='V1', ids=['a', 'b'], accepted_ns=11)
        status = dict(vehicle='V1', ids=a['ids'], op=1110, reply=11110, ret_code=0,
                      states=[4, 2], start_ns=20, sent_ns=21)
        samples = [
            dict(status, start_ns=10, sent_ns=10),
            dict(status, vehicle='V2', start_ns=13, sent_ns=14),
            dict(status, ids=['a'], states=[2], start_ns=14, sent_ns=16),
            dict(status, states=[4, 6], start_ns=16, sent_ns=17),
            dict(status, states=[4, True], start_ns=17, sent_ns=18),
            dict(status, sent_ns=27), status,
        ]
        errors = []
        _, ack, fallback = controller_receipts([a], samples, errors)
        self.assertFalse(errors)
        self.assertFalse(ack)
        self.assertEqual(fallback, {'a': status})

    def test_return_buffer_needs_an_independent_completion_before_early_release(self):
        from robokit_coil_timeline import return_clearance

        proof = dict(
            vacancy='c',
            vehicle='V1',
            map_id=2,
            grant='g',
            leg=0,
            last='x',
            buffer='y',
            active='z',
            count=1,
            ns=55,
            push='now',
            fork_kg=0.0,
        )
        edges = [['P', 'Q'], ['Q', 'R'], ['R', 'H']]
        steps = [dict(source_id=a, id=b, task_id=k) for (a, b), k in zip(edges, 'xyz')]
        case = dict(
            id='c',
            kind='idle_release',
            yield_job='release',
            members=['V1'],
            current_blocker='V1',
            plan=[dict(edges=edges)],
            map_id=2,
        )
        order = dict(yield_order='c', vehicle='V1', grant='g', map_id=2, segments=steps)
        batch = dict(grant='g', leg=0, vehicle='V1', ack=10, captured_moves=True, ids=list('xyz'))

        def check(modified, terminal):
            errors = []
            result = return_clearance(
                dict(cases=[case], jobs=[dict(id='release', batches=[batch])]),
                {'release': dict(order, road_releases=[modified])},
                terminal,
                errors,
            )
            return len(result), len(errors)

        times = {'x': 25, 'y': 50, 'z': 90}
        self.assertEqual(check(proof, times), (1, 0))
        for change in (dict(fork_kg=8), dict(count=2), dict(ns=49), dict(active='x'), dict(grant='stale')):
            self.assertEqual(check(dict(proof, **change), times), (0, 1))
        self.assertEqual(check(proof, {'x': 20, 'z': 90}), (0, 1))
        earlier = dict(run='one', vehicle='V1', map_id=2, grant='g', ns=51, states=[4,4,2], push='earlier')
        self.assertEqual(check(dict(proof,rechecked_from=earlier), times), (1, 0))
        for edit in (
            dict(vehicle='V2'), dict(grant='stale'), dict(map_id=1), dict(run=''),
            dict(push='now'), dict(ns=49), dict(ns=55), dict(states=[4,2,1]),
        ):
            changed = dict(proof, rechecked_from=dict(earlier, **edit))
            self.assertEqual(check(changed, times), (0, 1))
        case['kind'] = 'rotation'
        self.assertEqual(check(proof, times), (0, 1))

    def test_alignment_keeps_repeated_unknowns_and_clock_regression_separate(self):
        from robokit_coil_timeline import alignment

        rows = []
        for key, state, ms in [
            ('one', 'unknown', 110),
            ('two', 'unknown', 120),
            ('one', 'unknown', 150),
            ('one', 'acquire', 151),
            ('one', 'executing', 170),
            ('three', 'unknown', 200),
            ('three', 'holding', 180),
        ]:
            rows.append((len(rows) + 1, f'2026-12-23T05:00:00.{ms}+00:00', key, 'V1', state, 'await'))
        out = alignment(rows)
        self.assertEqual(out['summary']['total'], 3)
        self.assertEqual(out['summary']['pending'], ['two'])
        self.assertEqual(out['summary']['reasons']['await'], 4)
        self.assertEqual(out['summary']['wall_ms']['maximum'], 60)
        self.assertEqual(out['summary']['invalid_wall'], 1)

    def test_verified_charge_ends_uncertainty_before_normal_charging_dwell(self):
        from robokit_coil_timeline import alignment

        rows = [
            (349, '2026-12-24T20:20:10.560+00:00', 'plug', 'V10', 'unknown', '桩位反馈未同步'),
            (352, '2026-12-24T20:20:10.653+00:00', 'plug', 'V10', 'charging', ''),
            (386, '2026-12-24T20:20:47.074+00:00', 'plug', 'V10', 'checking', ''),
            (387, '2026-12-24T20:20:47.153+00:00', 'plug', 'V10', 'unknown', '待核实停供'),
        ]
        timeline = alignment(rows)
        self.assertEqual(timeline['intervals'][0]['next_state'], 'charging')
        self.assertEqual(timeline['summary']['wall_ms']['maximum'], 93)
        self.assertEqual(timeline['summary']['pending'], ['plug'])
        self.assertEqual(timeline['summary']['total'], 2)

    def test_timeline_uses_real_parking_occurrence_and_matched_release_only(self):
        from robokit_coil_timeline import control_timeline

        orders = {
            'arrive': dict(
                state='succeeded', vehicle='V1', goals=['P'], grant='a', map_id=2, complete_ns=120
            ),
            'wait': dict(
                state='holding',
                gate_receipt=dict(station='S', map_id=2, vehicle='V2', grant='b', ns=145, ids=['s']),
            ),
            'exit': dict(state='executing'),
        }

        def batch(name, grant, tid, when):
            return dict(
                vehicle=name,
                grant=grant,
                ids=[tid],
                leg=0,
                commit_ns=when - 1,
                issued=when,
                enter=when + 1,
                ack=when + 2,
            )

        arrived = batch('V1', 'a', 'p', 50)
        stopped = batch('V2', 'b', 's', 75)
        departure = batch('V1', 'r', 'e', 230)
        rows = [dict(id=k, batches=[b]) for k, b in zip(orders, [arrived, stopped, departure])]
        detected = dict(
            job='wait',
            phase='held_destination',
            candidate='V2',
            owner='V1',
            authority='b',
            map_id=2,
            gate='S',
            target='P',
            detected_ns=180,
            effective_job='exit',
            output_ns=230,
            confirmed_ns_tcp=232,
            effective_segment='e',
        )

        def fields(**changes):
            c = dict(detected, **changes)
            control_timeline(
                dict(conflicts=[c], jobs=rows), orders, {'p': 110, 's': 140, 'e': 310}, {'e': 250}
            )
            return c

        proof = fields()
        self.assertEqual(proof['coexist_ns'], 140)
        self.assertEqual(proof['control_commit_ns'], 229)
        self.assertEqual(proof['control_motion_ns'], 250)
        self.assertEqual(proof['control_arrival_ns'], 310)
        self.assertNotIn('coexist_ns', fields(gate='T'))
        self.assertNotIn('coexist_ns', fields(authority='old'))
        self.assertNotIn('control_vehicle', fields(effective_segment='other'))
        rows[-1]['batches'].append(batch('V1', 'other', 'later', 149))
        self.assertNotIn('coexist_ns', fields())

    def test_submission_clock_tracks_local_bracket_but_keeps_full_drift(self):
        from robokit_coil_audit import calibrated_submission

        clocks = [dict(samples=[[1000000, 0.0, 1200000], [2000000, 1.0, 2200000]])]
        remote = [
            dict(times=[[2000000, 3100000, 2200000]]),
            dict(times=[[4000000, 5300000, 4200000]]),
            dict(times=[[200000000, 251100000, 200200000]]),
        ]
        origin, error, evidence = calibrated_submission(2.0, clocks, remote, 1000000, 53000000)
        self.assertEqual(origin, 2200000)
        self.assertEqual(error, 50800000)
        self.assertEqual(evidence['before_ns'], 2200000)
        self.assertEqual(evidence['after_ns'], 4000000)
        self.assertEqual(calibrated_submission(2.0, clocks, [], 0, 11), (5, 6, None))
        with self.assertRaises(ValueError):
            calibrated_submission(2.0, clocks, remote[1:], 1000000, 53000000)

    def test_controls_use_integer_nanoseconds_and_need_independent_feedback(self):
        from robokit_coil_audit import control_in_time, duration

        t0 = 100000000000000
        border = t0 + 100000000
        self.assertEqual(duration(border + 1, t0), 100.0)
        self.assertTrue(control_in_time(t0, border, border + 10000000))
        self.assertTrue(control_in_time(t0, border, border - 1000))
        self.assertFalse(control_in_time(t0, border + 1, border + 2))
        self.assertFalse(control_in_time(t0, t0 - 1, border))
        self.assertFalse(control_in_time(t0, border, None))
        self.assertFalse(control_in_time(t0, None, border))
        self.assertFalse(control_in_time(t0, border, t0 - 1))

    def test_idle_release_matches_the_observed_occupant_not_only_the_waiting_order(self):
        from robokit_coil_audit import release_for_obstruction

        risk = dict(
            phase='held_destination',
            job='peak-V23',
            owner='V21',
            blockers=['V21'],
            target='BW07',
            map_id=2,
            detected_ns=10,
        )
        case = dict(kind='idle_release', cause='peak-V22', map_id=2, current_blocker='V21', yield_job='exit')
        first = dict(job='exit', source='BW07', vehicle='V21', feedback_ns=23, motion_ns=28, output_ns=20)
        sent = {'V21': [4, 20], 'V22': [15]}
        self.assertTrue(release_for_obstruction(risk, case, first, sent))
        self.assertTrue(release_for_obstruction(dict(risk, store='BW07', target='door'), case, first, sent))
        self.assertFalse(release_for_obstruction(risk, case, first, {'V21': [14, 20]}))
        self.assertFalse(
            release_for_obstruction(
                risk, dict(case, cause=risk['job'], current_blocker='V22'), dict(first, vehicle='V22'), sent
            )
        )
        for k, v in (
            ('source', 'BW06'),
            ('vehicle', 'V22'),
            ('feedback_ns', None),
            ('motion_ns', None),
            ('job', 'other'),
            ('output_ns', 9),
        ):
            self.assertFalse(release_for_obstruction(risk, case, dict(first, **{k: v}), sent), k)
        self.assertFalse(release_for_obstruction(risk, dict(case, map_id=1), first, sent))

    def test_quote_only_overlaps_the_garage_advance_with_residual_shared_wait(self):
        from field.robokit_quotes import FinishQuotes

        s = FinishQuotes()
        s.weights = dict(travel=1.0, congestion=1.0, energy=1.0)
        s.detailed_duration = lambda *args: 100.0
        for serial, available, expected in ((60, 0, 150), (70, 5, 150), (120, 12, 168)):
            bid = dict(approach_s=10, garage_advance_s=12, cost_s=dict(congestion=0, energy=0))
            s.price_quote({}, [], (), bid, delay=60, backlog=dict(same_zone_s=60, serial_s=serial))
            self.assertEqual(bid['finish_s'], expected)
            self.assertEqual(bid.get('garage_overlap_s', 0), available)
            self.assertEqual(bid['overlap_s'], 10 + available)
        # A real wait must remain when it already dominates the whole estimate.
        bid = dict(approach_s=10, garage_advance_s=12, cost_s=dict(congestion=140, energy=0))
        s.price_quote({}, [], (), bid, delay=60, backlog=dict(same_zone_s=60, serial_s=120))
        self.assertNotIn('garage_overlap_s', bid)
        self.assertEqual(bid['score'], 240)

    def test_queue_estimate_uses_live_intersecting_work_once_and_preserves_permits(self):
        import copy
        from types import SimpleNamespace
        from field.robokit_quotes import FinishQuotes

        s = FinishQuotes()
        s.mid, s.lab = 2, True
        s.policy = {'mode': 'adaptive'}
        s.weights = dict(travel=1.0, congestion=1.0, energy=1.0)
        s.cfg = {'zoning': {'stations': {'P': ('B', 'work'), 'Q': ('Y', 'work'), 'O': ('G', 'work')}}}
        s.roads = lambda: SimpleNamespace(cells=lambda a, b: frozenset({a, b}))
        s.detailed_duration = lambda *args: 90.0

        def order(name, fork, leg, travel, entry, release):
            return dict(
                id='job-' + name,
                vehicle=name,
                grant='permit-' + name,
                kind='transport',
                map_id=2,
                state='executing' if leg else 'awaiting_road',
                leg=leg,
                dock_steps=[1],
                spec={'pickup': fork},
                approach_stop='stop',
                approach_receipt=dict(released_ns=release),
                selection=dict(
                    chosen=dict(
                        robot=name,
                        cost_s={'travel': travel, 'congestion': 450.0},
                        finish_s=travel + 450.0,
                        approach_s=entry,
                    )
                ),
            )

        one = order('V1', 'P', 1, 140.0, 20.0, 80 * 10**9)
        two = order('V2', 'Q', 0, 100.0, 10.0, None)
        other = order('V3', 'O', 0, 1000.0, 30.0, None)
        s.pending_release = {j['vehicle']: j for j in [one, two, other]}
        s.work_exits = {'V2': {4, 5}, 'V3': {50}}
        areas = {'V1': {1, 2}, 'V2': {6}, 'V3': {30}}
        inputs = copy.deepcopy((s.pending_release, s.work_exits, areas))
        job = dict(kind='transport', id='test', dock_heights=[0.1, 0.3], spec={'pickup': 'P'})
        backlog = s.work_backlog(job, areas, 100 * 10**9)
        self.assertIsNone(s.queue_cost(backlog, 'V4', [[(1, 6)]]))
        self.assertIsNone(s.queue_cost(backlog, 'V1', [[(1, 4)]]))
        traffic = s.queue_cost(backlog, 'V4', [[(1, 4), (4, 5)]])
        self.assertEqual(traffic, dict(orders=['job-V1', 'job-V2'], same_zone_s=100.0, serial_s=190.0))
        self.assertEqual(inputs, (s.pending_release, s.work_exits, areas))
        bid = dict(cost_s={'congestion': 15.0, 'energy': 0.0}, approach_s=10.0)
        s.price_quote(job, [], None, bid, delay=100.0, backlog=traffic)
        self.assertEqual(bid['finish_s'], 225.0)
        self.assertEqual(bid['backlog']['direct_s'], 180.0)
        self.assertEqual(bid['cost_s']['congestion'], 135.0)
        # A measured later release cannot be shortened by the average.
        bid = dict(cost_s={'congestion': 15.0, 'energy': 0.0}, approach_s=10.0)
        s.price_quote(job, [], None, bid, delay=260.0, backlog=traffic)
        self.assertEqual(bid['finish_s'], 340.0)
        one['map_id'] = 5
        self.assertIsNone(s.queue_cost(s.work_backlog(job, areas, 100 * 10**9), 'V4', [[(1, 4)]]))
        s.lab = False
        self.assertIsNone(s.work_backlog(job, areas, 100 * 10**9))

    def test_minimax_then_sum(self):
        # Greedy would pick A for order 1 and delay order 2 by 40 seconds.
        rows = {1: {'A': 6.67, 'B': 20}, 2: {'A': 8, 'B': 60}}
        self.assertEqual(assign_finish(rows)[0], {1: 'B', 2: 'A'})
        self.assertEqual(assign_finish({1: rows[1]})[0], {1: 'A'})
        self.assertEqual(assign_finish({1: {'A': 41.67, 'B': 20}})[0], {1: 'B'})
        self.assertEqual(assign_finish({1: {'A': 34}, 2: {'A': 1}, 3: {'B': 1}})[0], {1: 'A', 3: 'B'})
        for bad in ({1: {'A': math.inf}}, {1: {'A': -1}}, {n: {} for n in range(33)}):
            with self.assertRaises(ValueError):
                assign_finish(bad)

    def test_independent_exhaustive_search(self):
        rng = random.Random(106)
        for _ in range(500):
            bids = {j: {n: rng.randint(1, 60) for n in range(1, 5) if rng.random() < 0.65} for j in range(4)}
            result, _ = assign_finish(bids)

            def rank(orders):
                times = [bids[j][v] for j, v in orders.items()]
                return -len(orders), tuple(sorted(orders)), max(times, default=0), sum(times)

            alternatives = []
            for choices in itertools.product(*[(0, *row) for row in bids.values()]):
                if len(set(choices) - {0}) != sum(bool(v) for v in choices):
                    continue
                alternatives.append(rank({j: v for j, v in enumerate(choices) if v}))
            self.assertEqual(rank(result), min(alternatives))

    def test_cleared_suffix_before_urgent(self):
        dep = dict(
            segments=[dict(id='B', task_id='aa'), dict(id='C', task_id='ab'), dict(id='D', task_id='ac')],
            end='C',
            cut=dict(index=1, target='C', task_id='ab'),
        )
        self.assertTrue(sequence_ok(after_cut(dep, [2, 1, 6, 1, 1])))
        self.assertTrue(sequence_ok(after_cut(dep, [4, 4, 6, 2, 1])))
        self.assertFalse(sequence_ok(after_cut(dep, [2, 1, 6, 2, 1])))
        for states in ([4, 2], [4, 2, 1], [4, 4, 4, 2], [4, 2, 5, 1]):
            with self.assertRaises(ValueError):
                after_cut(dep, states)
        with self.assertRaises(ValueError):
            after_cut(dict(dep, end='D'), [4, 2, 6])

    def test_confirmed_approach_and_wait_do_not_cost_the_same_time_twice(self):
        from unittest.mock import patch
        from field.robokit_quotes import FinishQuotes

        q = FinishQuotes()
        q.weights = dict(travel=1.0, congestion=1.0, energy=1.0)
        q.detailed_duration = lambda *args: 90.0
        bid = dict(cost_s=dict(energy=0.0, congestion=2.0), approach_s=30.0)
        q.price_quote({}, [], None, bid, delay=45.0)
        self.assertEqual((bid['finish_s'], bid['overlap_s']), (105.0, 30.0))
        active = dict(
            commit_ns=10**9, selection=dict(chosen=bid), approach_receipt=dict(stopped_ns=31 * 10**9)
        )
        q.pending_release = {'B': active}
        with patch('field.robokit_quotes.time.perf_counter_ns', return_value=81 * 10**9):
            self.assertEqual(q.conflict_delay(['B']), 60.0)
            active['approach_receipt']['released_ns'] = 65 * 10**9
            self.assertEqual(q.conflict_delay(['B']), 44.0)
        with patch('field.robokit_quotes.time.perf_counter_ns', return_value=200 * 10**9):
            self.assertEqual(q.conflict_delay(['B']), 0.0)

    def test_shared_garage_release_keeps_precision_until_after_overlap(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from field.robokit_quotes import FinishQuotes

        q = FinishQuotes()
        q.cfg = dict(zoning=dict(
            stations={n: ('blue', 'gate') for n in 'ABCD'},
            directions={'A-B': False, 'B-C': False, 'C-D': False},
            kinematics=dict(empty=1.8, reverse=0.35),
        ))
        q.policy = dict(mode='adaptive')
        q.weights = dict(travel=1., congestion=1., energy=1.)
        q.roads = lambda: SimpleNamespace(
            stations={n: (i, 0) for i, n in enumerate('ABCD')},
            edges={tuple(edge): dict(length=1.) for edge in ('AB', 'BC', 'CD')},
        )
        q.garage_prefix = lambda path: 1
        job = dict(
            kind='transport', approach_stop='B', material_stage=dict(forecast=dict(joint_exit=True)),
            dock_steps=[dict(motion='staging'), dict(motion='approach')],
        )
        legs = [[('A', 'B')], [('B', 'C'), ('C', 'D')]]
        q.units = {n: SimpleNamespace(observe=lambda: dict(current_station='A', angle=0)) for n in ('near', 'far')}

        def quote(name, approach, advance, meters, extra=0.):
            bid = dict(robot=name, empty_m=meters, predicted_soc=.80, cost_s=dict(energy=0, congestion=0))
            spans = (approach, advance, 181.1822 + extra)
            with patch('field.robokit_quotes.duration', side_effect=[(dict(travel=s - .22), 0.) for s in spans]):
                q.price_quote(job, legs, (3., 0.), bid, delay=186.0742,
                              backlog=dict(same_zone_s=186.0742, serial_s=364.2524))
            return bid

        # All travel up to C is absorbed by the same intersecting work.
        # Rounding the two pieces early used to push these equal bids to
        # opposite sides of the 456.3455 second millisecond boundary.
        near = quote('near', 13.0464, 13.69013, 141.817)
        far = quote('far', 23.4768, 10.83418, 155.817)
        self.assertEqual(near['score'], far['score'])
        self.assertEqual(near['garage_advance_s'], 13.6901)
        self.assertEqual(far['garage_advance_s'], 10.8342)
        self.assertEqual(near['finish_s'], 456.3455)
        for bids in itertools.permutations([near, far]):
            self.assertIs(min(bids, key=q.bid_order), near)
        faster = quote('far', 23.4768, 10.83418, 155.817, extra=-.002)
        self.assertIs(min((near, faster), key=q.bid_order), faster)

    def test_shared_release_uses_one_clock_and_never_rewards_extra_travel(self):
        from unittest.mock import patch
        from field.robokit_quotes import FinishQuotes

        q = FinishQuotes()
        q.cfg = {'zoning': {'stations': {}}}
        q.policy = dict(mode='adaptive')
        q.pending_release = {'incumbent': dict(commit_ns=10**9, selection=dict(chosen=dict(finish_s=180)))}
        for w in (1.0, 2.0):
            q.weights = dict(travel=1.0, congestion=w, energy=1.0)
            bids = []
            for name, seconds, distance in [('V40', 72.0, 194.0), ('V11', 24.0, 98.0), ('V20', 40.0, 135.0)]:
                with patch('field.robokit_quotes.time.perf_counter_ns', side_effect=AssertionError):
                    delay = q.conflict_delay(['incumbent'], at_ns=31 * 10**9)
                self.assertEqual(delay, 150.0)
                bid = dict(
                    robot=name,
                    empty_m=distance,
                    predicted_soc=0.8,
                    cost_s=dict(energy=0, congestion=2),
                    approach_s=seconds,
                )
                q.detailed_duration = lambda *a: 134.311 + seconds
                q.price_quote({}, [], None, bid, delay=delay)
                self.assertEqual(bid['finish_s'], 284.311)
                bids.append(bid)
            self.assertEqual(len({x['score'] for x in bids}), 1)
            for rows in itertools.permutations(bids):
                self.assertEqual(min(rows, key=q.bid_order)['robot'], 'V11')
            # An earlier legal completion is still more important than distance.
            bids[0]['score'] -= 1.0
            self.assertEqual(min(bids, key=q.bid_order)['robot'], 'V40')

    def test_near_wait_is_bounded_and_never_a_dispatch(self):
        from field.robokit_quotes import FinishQuotes
        from collections import Counter

        q = FinishQuotes()
        q.cfg = {'zoning': {'stations': {}}}
        q.lab = True
        q.policy = {'mode': 'adaptive'}
        q.waiting, q.reasons, q.claims = {}, {}, Counter()
        q.priority_text = {'back': '普通'}
        q.run_id = 'here'
        q.policy_revision = 9
        q.pending_release = {
            'incumbent': dict(
                grant='g', state='executing', commit_ns=10**9, selection=dict(chosen=dict(finish_s=120))
            )
        }
        q.workshop_role = lambda k: 'wait' if k == 'W' else 'road'
        calls = []

        def save(j, state, detail, **new):
            self.assertEqual(state, 'queued')
            j.update(new)
            calls.append(detail)

        q.save = save
        j = dict(
            id='back',
            kind='transport',
            spec={},
            stock_moves=[['P', 'Q', 1]],
            stock_after=['there'],
            auto_park=True,
        )
        candidate = dict(
            robot='near',
            empty_m=105.0,
            finish_s=195.0,
            score=195.0,
            available_after_s=90.0,
            predicted_soc=0.65,
            blockers=['incumbent'],
        )
        stage = dict(
            robot='far', empty_m=155.0, finish_s=211.0, score=211.0, approach_s=30.0, predicted_soc=0.63
        )
        at = 31 * 10**9

        def test(quote=candidate, when=at):
            return q.prefer_short_return(j, stage, [quote], ['incumbent', 'other'], when)

        self.assertFalse(test(dict(candidate, blockers=['x'])))
        self.assertFalse(test(dict(candidate, empty_m=200.0)))
        self.assertFalse(test(dict(candidate, finish_s=230.0)))
        self.assertTrue(test())
        self.assertTrue(test(when=at + 15 * 10**9))
        self.assertFalse(test(when=at + 16 * 10**9))
        q.pending_release['incumbent']['grant'] = 'other'
        self.assertFalse(test())
        self.assertNotIn('vehicle', j)
        self.assertNotIn('commit_ns', j)
        self.assertNotIn('wire_sends', j)
        self.assertEqual(len(calls), 1)
        inputs = []
        for changed in (
            dict(spec={'robot': 'V1'}),
            dict(urgent=True),
            dict(stock_after=[]),
            dict(auto_park=False),
        ):
            q.after_clearance_bid(
                inputs, dict(j, **changed), 'near', 'W', [], 1.0, (), 0.8, ['incumbent'], at
            )
        self.assertFalse(inputs)

    def test_reviewed_workshop_prices_the_batch_without_authorizing_an_append(self):
        from field.robokit_policy import checked_policy, scoring_profile
        from field.robokit_quotes import FinishQuotes
        from field.robokit_continuation import Continuations

        class Quotes(FinishQuotes, Continuations):
            scope = 'workshop'
            lab = False
            cfg = dict(zoning=dict(stations={'C': ('B', 'wait'), 'D': ('B', 'wait')}))
            weights = dict(travel=1, energy=1, congestion=1)
            claims = dict(near=0, far=0)
            performance = {n: scoring_profile({}) for n in ('near', 'far')}

            def distance_table(self, target):
                return {'N': 2, 'F': 7} if target == 'C' else {'N': 4, 'F': 90}

            def roads(self):
                return None

            def workshop_match(self, vehicle, dest):
                return True

            def qualified(self, vehicle, spec):
                return None

            def dock_capable(self, vehicle, job):
                return True

        site = Quotes()
        jobs = [dict(id=k, spec={}, kind='move', goals=[k], priority=0, created=1) for k in ('C', 'D')]
        idle = {n: dict(current_station=s, battery_level=.85) for n, s in [('near','N'), ('far','F')]}
        for enabled in (False, True):
            site.cfg['business_orders'] = enabled
            for mode in ('balanced', 'adaptive'):
                site.policy = checked_policy(dict(mode=mode))
                site.prepare_quotes(jobs, idle)
                self.assertEqual({k: x['robot'] for k, x in site.batch_choice.items()}, {'C': 'far', 'D': 'near'})
                self.assertEqual(site.candidate_order(jobs[0], idle, None)[0], 'far')
                self.assertIsNone(site.offer_append(jobs[0], {}, [], {}, None))
                self.assertNotIn('append_routes', site.cfg)
            for mode in ('classic', 'distance'):
                site.policy = checked_policy(dict(mode=mode))
                site.prepare_quotes(jobs, idle)
                self.assertFalse(site.shortlist)
                self.assertFalse(site.batch_choice)
        site.scope = 'survey'
        site.policy = checked_policy(dict(mode='adaptive'))
        self.assertFalse(site.finish_quotes_enabled())

    def test_closed_dock_is_not_a_quote_or_a_coordinator_failure(self):
        from field.robokit_quotes import FinishQuotes
        from types import SimpleNamespace

        q = FinishQuotes()
        q.cfg = {'append_routes': True}
        q.policy = {'mode': 'adaptive'}
        q.distance_table = lambda dst: {}
        q.path = lambda a, b: (None, None, 8.0)
        dock = SimpleNamespace(ingress=['X', 'C'], egress=['C', 'X'], service_s=1.0)
        q.dock_graph = lambda: SimpleNamespace(workcells={'C': dock})
        roads = SimpleNamespace(edges={('C', 'X'): dict(length=4.0)})
        q.roads = lambda: roads
        job = dict(id='cargo', spec={}, kind='transport', dock_heights=[0.1, 0.3], goals=['C', 'D', 'E'])
        other = dict(id='ordinary', spec={}, kind='move', goals=['B'])
        for a, b in [('X', 'C'), ('C', 'X')]:
            roads.edges = {(b, a): dict(length=4.0)}
            q.prepare_quotes([job, other], {})
            self.assertNotIn('cargo', q.shortlist)
            self.assertIn('ordinary', q.shortlist)
            roads.edges[a, b] = dict(length=4.0)
            q.prepare_quotes([job, other], {})
            self.assertIn('cargo', q.shortlist)

    def test_receipt_before_parking_needs_all_independent_physical_evidence(self):
        from robokit_coil_review import stock_timeline

        job = dict(id='back', map_id=3, received_ns=100, stock_after=['out'])
        head = dict(id='out', grant='q', state='succeeded', complete_ns=600, stock_moves=[['A', 'B', 7]])
        common = dict(job='out', map_id=3, vehicle='V1', grant='q', tag=7)
        drop = dict(common, station='B', segment='load-off', stage='dropoff', leg=4, verified_ns=210)
        edge = dict(
            common,
            station='T',
            dock='B',
            segment='leave',
            stage='exit',
            leg=5,
            motion='egress',
            clearance_checked=True,
            observed=[],
            mass=0,
            verified_ns=360,
        )
        raw = dict(
            cargo=[drop, edge],
            effects=[
                dict(
                    job='out',
                    event='unloaded',
                    ns=190,
                    task_id='load-off',
                    vehicle='V1',
                    station='B',
                    kg=0,
                    cargo=None,
                )
            ],
        )
        tasks = {
            'out': dict(
                batches=[
                    dict(grant='q', vehicle='V1', ids=['load-off'], enter=138, ack_start_ns=145,
                         ack=150, reply_ns=152, leg=4),
                    dict(grant='q', vehicle='V1', ids=['leave'], ack=245, leg=5, before_send=220, enter=237),
                ]
            )
        }
        terminal = {'leave': 345}
        proof = dict(common, source='A', station='B', turn='T', segment='leave', verified_ns=360)

        def check(evidence, start=400):
            issues = []
            result = stock_timeline(
                dict(job, cleared_before_park=evidence),
                dict(before_send=start, enter=start + 2),
                {'out': head},
                tasks,
                raw,
                terminal,
                issues,
            )
            return result, issues

        result, issues = check([proof])
        self.assertFalse(issues)
        self.assertTrue(result[0]['before_parking'])
        self.assertEqual(result[0]['physical_exit_ns'], 360)
        self.assertTrue(check([], 400)[1])
        self.assertFalse(check([], 605)[1])
        self.assertTrue(check([proof], 358)[1])
        self.assertTrue(check([dict(proof, grant='past')])[1])
        for key, value in (('mass', 120.0), ('tag', 8), ('observed', [7]), ('verified_ns', 344)):
            raw['cargo'] = [drop, dict(edge, **{key: value})]
            self.assertTrue(check([proof])[1])
        raw['cargo'] = [drop, edge]
        terminal.clear()
        self.assertTrue(check([proof])[1])

        terminal.update(leave=345, garage=171)
        stage = dict(
            job='out',
            grant='q',
            vehicle='V1',
            map_id=3,
            assigned='V2',
            authority='new',
            segment='load-off',
            observed_ns=152,
            source='B',
            target='A',
            tag=7,
            release=proof,
            bins=[381, 389],
            rechecked_ns=390,
        )
        gate = dict(grant='new', vehicle='V2', station='S', ids=['garage'], stopped_ns=172, released_ns=395)
        request = dict(
            job,
            vehicle='V2',
            grant='new',
            stock_moves=[['B', 'A', 7]],
            cleared_before_park=[proof],
            material_stage=stage,
            approach_receipt=gate,
            approach_stop='S',
            completed_legs=[[dict(task_id='garage', source_id='H', id='S')]],
        )
        start = dict(
            vehicle='V2',
            grant='new',
            leg=0,
            ids=['garage'],
            commit_ns=153,
            before_send=157,
            enter=158,
            ack=160,
            captured_moves=True,
        )
        control = dict(
            vehicle='V2',
            grant='new',
            leg=1,
            ids=['start'],
            commit_ns=397,
            before_send=400,
            enter=402,
            ack=407,
            captured_moves=True,
        )
        tasks['back'] = dict(batches=[start, control])

        def garage(ticket):
            observed = []
            r = stock_timeline(
                ticket, start, {'out': head}, tasks, raw, terminal, observed, {'S': ['B', 'stop']}
            )
            return r, observed

        records, failed = garage(request)
        self.assertFalse(failed)
        self.assertEqual((records[0]['next_receipt_ns'], records[0]['work_ack_ns']), (158, 407))
        for patch in [
            dict(material_stage=dict(stage, tag=8)),
            dict(material_stage=dict(stage, bins=[])),
            dict(approach_receipt=dict(gate, released_ns=300)),
            dict(completed_legs=[[dict(task_id='garage', id='S', operation='ForkLoad')]]),
        ]:
            self.assertTrue(garage(dict(request, **patch))[1])
        unloading = dict(request, material_stage=dict(stage, unloading_segment='load-off'))
        self.assertTrue(garage(unloading)[1])
        raw['cargo'].append(
            dict(
                common,
                stage='travel',
                leg=3,
                segment='carry',
                dock='B',
                observed=[7],
                mass=250,
                limit=1500,
                verified_ns=123,
            )
        )
        raw['effects'][0]['operation'] = 'ForkUnload'
        terminal['carry'] = 120
        tasks['out']['batches'][0].update(before_send=130, enter=138, captured_moves=True)
        tasks['out']['batches'].append(
            dict(grant='q', vehicle='V1', leg=3, ids=['carry'], ack=102, captured_moves=True)
        )
        self.assertFalse(garage(unloading)[1])
        for field, bad in [
            ('mass', 0),
            ('tag', 8),
            ('vehicle', 'V3'),
            ('observed', []),
            ('verified_ns', 140),
        ]:
            item = raw['cargo'][-1]
            raw['cargo'][-1] = dict(item, **{field: bad})
            self.assertTrue(garage(unloading)[1])
            raw['cargo'][-1] = item
        self.assertTrue(garage(dict(request, material_stage=dict(stage, unloading_segment='carry')))[1])
        tasks['back']['batches'].pop()
        self.assertTrue(garage(request)[1])

    def test_shared_entrance_needs_motion_proof_before_the_first_truck_leaves(self):
        from unittest.mock import patch
        from robokit_coil_review import return_windows

        def permits(k, peer, leave):
            return dict(
                id=k,
                grant=k,
                vehicle=k,
                map_id=2,
                state='succeeded',
                legs=[[['A', 'B']], [['B', 'C']], [['C', 'D']], [['D', 'E']], [['E', 'C']], [['C', 'B']]],
                bay_pair=dict(
                    id='two',
                    other=peer,
                    other_car=peer,
                    other_grant=peer,
                    grant=k,
                    map_id=2,
                    entry='second',
                    paired_ns=10,
                    path=[['C', 'B']],
                    station='E',
                    released_ns=leave,
                ),
                bay_stop=dict(ns=leave - 1, ids=[k + '3']),
            )

        a, b = permits('first', 'second', 65), permits('second', 'first', 110)
        tasks, begin, end = {}, {}, {}
        for j, t in [(a, 65), (b, 110)]:
            k = j['id']
            tasks[k] = dict(batches=[])
            for i, stamp in [(1, 12), (3, t - 12), (4, t + 1), (5, t + 12)]:
                uid = k + str(i)
                tasks[k]['batches'].append(
                    dict(grant=k, leg=i, ids=[uid], before_send=stamp, enter=stamp + 1, ack=stamp + 2)
                )
                begin[uid], end[uid] = stamp + 3, stamp + 8
        points = [dict(instanceName=name, pos=dict(x=i * 10.0, y=0.0)) for i, name in enumerate('ABCDE')]

        def issues():
            found = []
            with patch('robokit_coil_review.read', return_value=dict(advancedPointList=points)):
                (pair,) = return_windows(Path('.'), {'first': a, 'second': b}, tasks, end, begin, found)
            self.assertEqual(pair['entry']['job'], 'second')
            return found

        self.assertFalse(issues())
        end['second1'] = 66
        self.assertIn('重叠入口', str(issues()))
        del end['second1']
        self.assertTrue(issues())
        end['second1'] = 20
        tasks['second']['batches'][0]['before_send'] = 9
        self.assertIn('进入作业通道', str(issues()))
        tasks['second']['batches'][0]['before_send'] = 12
        b['bay_pair']['entry'] = 'first'
        self.assertIn('借用方', str(issues()))

    def test_time_quote(self):
        self.assertGreater(straight(36, 1.8), 20)
        profile = dict(acceleration=0.55, braking=0.75, bend=0.68, radius=1.3, pivot=0.55)
        smooth = [(0.0, 6.0, 1.8, False, True), (math.pi / 2, 6.0, 1.8, False, False)]
        first, yaw = duration(smooth, 0.0, profile)
        self.assertEqual(yaw, math.pi / 2)
        self.assertEqual(first['rotation'], 0.0)
        self.assertAlmostEqual(first['rolling'], 1.3 * math.pi / (2 * 0.68))
        second, _ = duration([(0.0, 1.0, 1.8, False, True), smooth[1]], 0.0, profile)
        self.assertEqual(second['rolling'], 0.0)
        self.assertGreater(second['rotation'], 2.8)

    def test_measured_remaining_time_charges_reverse_braking_and_heading(self):
        from field.robokit_continuation import Continuations
        from types import SimpleNamespace

        obj = Continuations()
        profile = dict(
            acceleration=0.55, braking=0.75, bend=0.68, radius=1.3, pivot=0.55, empty=1.8, reverse=0.4
        )
        cfg = dict(
            kinematics=profile,
            stations={'M': ('B', 'gate'), 'A': ('B', 'home')},
            headings={'A': (math.pi / 2, False)},
            directions={'R-M': False, 'M-A': True},
        )
        obj.cfg = {'zoning': cfg}
        obj.geometry = {'stations': {'R': (0, 0), 'M': (16, 0), 'A': (16, -6)}}
        obj.roads = lambda: SimpleNamespace(edges={('M', 'A'): {'length': 6.0}})
        parent = dict(progress=[2, 1], segments=[dict(source_id='R', id='M'), dict(source_id='M', id='A')])
        live = dict(x=4.0, y=0.0, vx=1.8, vy=0.0, angle=0.0)
        seconds = obj.time_left(parent, live)
        self.assertGreater(seconds, 12.0 / 1.8 + 6.0 / 0.4 + math.pi / 2 / 0.55)
        self.assertLess(seconds, obj.time_left(parent, dict(live, vx=0.0)))
        self.assertGreater(seconds, obj.time_left(dict(parent, cut={'index': 0}), live) + 15.0)
        cfg['headings']['A'] = (0.0, False)
        self.assertAlmostEqual(obj.time_left(parent, live) - seconds, math.pi / 2 / 0.55)
        obj.cfg = {}
        self.assertAlmostEqual(obj.time_left(parent, live), 18.0 / 1.8)

    def test_turn(self):
        p = bend((0, 0), (6, 0), (6, 6))
        self.assertAlmostEqual(p[0][0], 4.7)
        self.assertAlmostEqual(p[-1][1], 1.3)
        self.assertTrue(all(abs(math.dist(x, (4.7, 1.3)) - 1.30) < 1e-8 for x in p))
        self.assertIsNone(bend((0, 0), (1, 0), (1, 6)))
        self.assertIsNone(bend((0, 0), (4, 0), (0, 0)))

    def test_body_spacing(self):
        a = (0, 0, 0.0, 1.8, 1.62)
        self.assertLess(separation(a, (1.5, 0, 0.0, 0.0, 1.75)), 0)
        self.assertGreater(separation(a, (0, 2.4, math.pi, 1.0, 1.62)), 0)
        self.assertLess(spacing(a, (5, 0, 0.0, 1.5, 1.75))[1], 3)
        self.assertGreater(spacing(a, (5.1, 0, 0.0, 1.5, 1.75))[1], 3)
        self.assertEqual(spacing(a, (0, 2.4, math.pi, 1.0, 1.62))[0], 'pass')


if __name__ == '__main__':
    unittest.main()
