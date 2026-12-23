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
