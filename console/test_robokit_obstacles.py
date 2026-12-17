"""Adversarial geometry and restart-state checks. Server and isolated device use different models."""
import math
import random
from types import SimpleNamespace
import unittest

from field.robokit_devices import encode_device
from field.robokit_fleet import sweep, zone
from field.robokit_obstacles import ObstacleRules, before_change, matches, protected_cells, vertices
from sim.robokit_equipment import Equipment


def box(name='lane', x=4, y=0, width=1, height=2):
    return dict(name=name, x1=x, y1=y, x2=x + width, y2=y, x3=x + width, y3=y + height, x4=x, y4=y + height)


def controller(rect, *, relative=False, angle=0, start=(0, 0)):
    peer = SimpleNamespace(station='A1', x=start[0], y=start[1], angle=angle)
    device = Equipment()
    device.obstacle(peer, 4350 if relative else 4351, rect)
    return device


def reserve(points):
    return protected_cells(dict(V1=dict(items=dict(rect=points))))


class ObstacleTests(unittest.TestCase):
    def test_invalid_rectangles_and_batches(self):
        for d in (
            box(name=True),
            box(name=4),
            box(name='../bad'),
            box(width=0),
            box(y=math.inf),
            dict(box(), x1=False),
            dict(box(), y2=0.1),
            dict(box(), x1=1e5),
            [box(), box()],
            [],
            [box(name='x' + str(i)) for i in range(33)],
        ):
            for op in (4350, 4351):
                with self.subTest(op=op, parameters=d), self.assertRaises(ValueError):
                    encode_device(op, d, None, None)
        for d in ({}, [], dict(name=1), dict(name='*'), dict(name=''), [dict(name='a'), dict(name='a')]):
            with self.assertRaises(ValueError):
                encode_device(4352, d, None, None)

    def test_matching_reordered_reversed_edges_and_malformed_feedback(self):
        rect = box()
        expected = {'lane': vertices(rect)}
        edges = controller(rect).obstacles['lane']

        def report(segments):
            return [dict(name='lane', objects=segments)]

        reverse = [
            dict(start_x=e['end_x'], start_y=e['end_y'], end_x=e['start_x'], end_y=e['start_y'])
            for e in edges
        ]
        self.assertTrue(matches(report([reverse[3], edges[0], reverse[2], edges[1]]), expected))
        self.assertTrue(matches(report([dict(edges[0], start_x=4.0005), *edges[1:]]), expected))
        for bad in (
            None,
            {},
            [],
            [None],
            report(edges) * 2,
            report([]),
            report(edges[:-1]),
            report([edges[0]] * 4),
            report([{}, *edges[1:]]),
            report([None] * 4),
        ):
            self.assertFalse(matches(bad, expected))
        for x in (4.01, True, None, math.inf, math.nan, {}, '4'):
            self.assertFalse(matches(report([dict(edges[0], start_x=x), *edges[1:]]), expected))
        small = box(width=0.0003, height=0.0003)
        self.assertFalse(
            matches(report([controller(small).obstacles['lane'][0]] * 4), {'lane': vertices(small)})
        )

    def test_prior_inventory_does_not_hide_unrelated_or_duplicate_objects(self):
        a = box('A')
        b = box('B', x=-4)
        reported = [dict(name=k, objects=v) for k, v in controller([a, b]).obstacles.items()]
        original = before_change(reported, {'A': vertices(a)}, ['B'])
        self.assertTrue(matches(reported, original))
        self.assertFalse(matches(reported[:-1], original))
        for bad in (
            reported + [reported[1]],
            reported[:-1],
            [dict(name='X', objects=[])],
            [dict(name='B', objects=[reported[0]['objects'][0]] * 4)],
            None,
        ):
            with self.assertRaises(ValueError):
                before_change(bad, {}, ['B'])
        with self.assertRaises(ValueError):
            before_change(reported, {'A': vertices(box(x=1))}, ['B'])
        self.assertEqual(before_change([], {}, ['already_absent']), {})

    def test_body_frame_rotation_translation_and_source_identity(self):
        pose = dict(x=-15.2, y=8.0, angle=math.pi / 2)
        p = vertices(box(), pose)
        self.assertAlmostEqual(p[0][0], -15.2)
        self.assertAlmostEqual(p[0][1], 12)
        self.assertAlmostEqual(p[2][0], -17.2)
        self.assertAlmostEqual(p[2][1], 13)
        owners = {'V1': dict(map_id=7, device='DEV-1', items=dict(lane=p))}
        fleet = ObstacleRules()
        fleet.mid = 7
        valid = SimpleNamespace(name='V1', row={'device': 'DEV-1'})
        self.assertEqual(fleet.expected_objects(valid, owners), {'lane': p})
        with self.assertRaises(ValueError):
            fleet.expected_objects(SimpleNamespace(name='V1', row={'device': 'other'}), owners)
        fleet.mid += 1
        with self.assertRaises(ValueError):
            fleet.expected_objects(valid, owners)

    def test_interiors_grazes_and_storage_limits(self):
        cells = reserve(vertices(box(x=-7, y=-7, width=14, height=14)))
        self.assertTrue({(0, 0), (-14, -14), (14, 14)} <= cells)
        self.assertFalse(cells.isdisjoint(zone([(0, 0)])))
        with self.assertRaises(ValueError):
            reserve(vertices(box(width=5000, height=5000)))
        with self.assertRaises(ValueError):
            reserve(vertices(box(x=math.nan)))
        with self.assertRaises(ValueError):
            protected_cells(dict(V1=dict(items={str(i): vertices(box()) for i in range(129)})))

    def test_recheck_requires_current_lock_pose_and_map_on_source(self):
        fleet = ObstacleRules()
        fleet.catalog = {'V1': {}}
        fleet.profiles = {}
        fleet.mid = 1
        fleet.pending = False
        fleet.load_obstacles(
            dict(rk_barriers={'V1': dict(map_id=1, device='DEV-1', items=dict(lane=vertices(box())))})
        )
        live = dict(online=True, owned=True, localization_valid=True, map_verified=True)
        self.assertFalse(fleet.obstacle_view({'V1': live})['verified'])
        import time

        fleet.barrier_check = time.monotonic()
        self.assertEqual(len(fleet.obstacle_view({'V1': live})['regions']), 1)
        for key in live:
            self.assertFalse(fleet.obstacle_view({'V1': dict(live, **{key: False})})['regions'])
        fleet.barrier_pending = dict(vehicle='V1', ticket='one', op=4352, target={'private': False})
        held = fleet.obstacle_view({'V1': live})
        self.assertFalse(held['verified'])
        self.assertNotIn('target', held['pending'])
        with self.assertRaises(ValueError):
            fleet.verify_obstacles()

    def test_device_clips_chords_with_round_corners_and_extension_at_goal(self):
        device = controller(box(x=2.5, y=2.5))
        self.assertFalse(device.obstructed([(-6, 0.15), (0.15, 0.15)]))
        self.assertTrue(device.obstructed([(-6, 0.15), (2.5, 0.15)]))
        self.assertTrue(device.obstructed([(-8, 3), (9, 3)]))
        self.assertTrue(device.obstructed([(3, -8), (3, 8)]))
        self.assertTrue(device.obstructed([(3, 3), (3, 3)]))
        self.assertFalse(device.obstructed([(0, 0), (0, 0)]))
        self.assertFalse(device.obstructed([(0, 0), (0, 3)]))
        self.assertTrue(device.obstructed([(0, 0), (0, 3)], 0.2))
        self.assertFalse(device.obstructed([(0, 3), (0, 0)], 0.2))
        self.assertTrue(device.obstructed([(0, -5), (3, 3), (9, 0)]))

    def test_device_atomic_batch_does_not_partially_insert_or_delete(self):
        device = controller(box('A'))
        peer = SimpleNamespace(station='A1')
        for op, batch in [
            (4351, [box('B'), box('A')]),
            (4352, [{'name': 'A'}, {'name': 'B'}]),
            (4351, [box('B'), box('C', width=0)]),
            (4351, [box('B'), dict(box('C'), x1=True)]),
        ]:
            with self.assertRaises(ValueError):
                device.obstacle(peer, op, batch)
            self.assertEqual(list(device.obstacles), ['A'])

    def test_independent_continuous_conflicts_are_never_missed_by_road_raster(self):
        rng = random.Random(53832)
        flags = []
        for _ in range(240):
            rect = box(
                x=rng.uniform(-5, 5),
                y=rng.uniform(-5, 5),
                width=rng.uniform(0.05, 4),
                height=rng.uniform(0.05, 4),
            )
            angle = rng.uniform(-math.pi, math.pi)
            path = [(rng.uniform(-9, 9), rng.uniform(-9, 9)) for _ in range(3)]
            device = controller(rect, relative=True, angle=angle)
            p = vertices(rect, dict(angle=angle, x=0, y=0))
            self.assertTrue(matches([dict(name='lane', objects=device.obstacles['lane'])], {'lane': p}))
            flags.append(device.obstructed(path))
            if flags[-1]:
                self.assertFalse(reserve(p).isdisjoint(sweep([dict(points=path)])), (rect, path))
        self.assertGreater(sum(flags), 40)
        self.assertGreater(flags.count(False), 15)
