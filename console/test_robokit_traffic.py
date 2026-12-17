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
