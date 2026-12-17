"""Regression checks for the independent geometric witness and policy boundary."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_geometry import closest
from field.robokit_policy import checked_policy, business_rank


class EvidenceTests(unittest.TestCase):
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
