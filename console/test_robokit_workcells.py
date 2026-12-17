"""Small counterexamples for actual route grants and the independent dock controller."""
from pathlib import Path
import sys
import unittest

from common.maps import parse_map
from field.robokit_capabilities import capabilities
from field.robokit_cargo import cargo_leg
from field.robokit_fleet import RoboKitFleet
from sim.robokit_controller import Controller

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_workcell_trial import docks
from robokit_trial import roster


class DockTests(unittest.TestCase):
    def setUp(self):
        self.document = docks(detailed=True)
        f = self.fleet = RoboKitFleet.__new__(RoboKitFleet)
        f.mid = 12
        f.doc = self.document
        f.geometry = parse_map(f.doc)
        f.validate_graph(f.doc, f.geometry)
        f.closures = []
        f.road_map = None
        f.reference = False
        f.cache = {}
        f.units = {'V1': None}
        f.roster = {'V1': {'enabled': True}}
        row = roster(1)['vehicles'][0]
        f.profiles = {'V1': capabilities(row, 'loopback')}
        f.catalog = {'V1': row}
        self.job = dict(
            kind='transport',
            id='dock',
            map_id=f.mid,
            spec=dict(robot='V1', type='transport', pickup='P', target='D', exit='F', pallet='800x1200'),
            phases=['pickup', 'dropoff', 'exit'],
            goals=['P', 'D', 'F'],
        )

    def test_workcell_route_honors_maneuver_and_clearance(self):
        fleet, j = self.fleet, self.job
        fleet.validate_docks(j)
        legs, zone, _, plan = fleet.planned_route('A1', j)
        self.assertEqual(plan['goals'], ['P', 'A1', 'B', 'A2', 'D', 'A2', 'F'])
        self.assertIn([('B', 'A2')], legs)
        self.assertTrue(fleet.roads().cells('P', 'A1') <= zone)
        self.assertNotIn(('C', 'A2'), sum(legs, []))
        j.update(plan, leg=0, vehicle='V1', grant='grant')
        segments = [dict(id='P', source_id='A1', task_id='load')]
        cargo_leg(j, segments)
        self.assertAlmostEqual(segments[0]['start_height'], 0.1)
        self.assertAlmostEqual(segments[0]['end_height'], 0.42)
        self.assertEqual(segments[0]['method'], 'backward')
        self.assertTrue(segments[0]['recognize'])

    def test_no_shortcut_around_closed_maneuver(self):
        self.fleet.closures = ['B-A2']
        self.fleet.validate_docks(self.job)
        with self.assertRaisesRegex(ValueError, '封闭'):
            self.fleet.planned_route('A1', self.job)

    def test_no_unapproved_workcell_override(self):
        for fields in (
            dict(work=dict(lift=0.22)),
            dict(work=dict(down=0.085)),
            dict(weight_kg=601),
            dict(pallet='1000x1200'),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.fleet.validate_docks(dict(self.job, spec=dict(self.job['spec'], **fields)))
        self.fleet.profiles['V1'] = capabilities(
            dict(roster(1)['vehicles'][0], features=['transport']), 'loopback'
        )
        with self.assertRaisesRegex(ValueError, '工位'):
            self.fleet.validate_docks(self.job)

    def test_pose_checked_against_both_samples(self):
        fleet, j = self.fleet, self.job
        fleet.validate_docks(j)
        _, _, _, plan = fleet.planned_route('A1', j)
        j.update(plan, leg=1, segments=[dict(source_id='P', id='A1')])
        p = dict(
            current_station='A1',
            x=0.0,
            y=0.0,
            angle=0.0,
            confidence=0.99,
            vx=0.0,
            vy=0.0,
            w=0.0,
            is_stop=True,
        )
        fleet.check_dock_pose(j, p, p)
        for edit in (dict(x=0.05), dict(angle=0.08), dict(confidence=0.5), dict(current_station='F')):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                fleet.check_dock_pose(j, p, dict(p, **edit))

    def test_peer_refuses_wrong_properties_before_enqueue(self):
        car = Controller(1, 2, 1.0)
        car.maps['mine'] = self.document
        car.load_map('mine')
        car.station = 'A1'
        car.reloc_status = 1
        m = dict(
            task_id='take',
            source_id='A1',
            id='P',
            method='backward',
            max_speed=0.28,
            operation='ForkLoad',
            start_height=0.1,
            end_height=0.42,
            recognize=True,
        )
        for change in (
            dict(operation='Wait'),
            dict(end_height=0.22),
            dict(start_height=0.085),
            dict(end_height=True),
            dict(recognize=1),
            dict(recognize=False),
            dict(max_speed=1.0),
            dict(method='forward'),
            dict(fork_mid_height=0.19),
        ):
            with self.subTest(change=change):
                self.assertNotEqual(car.enqueue([dict(m, **change)])['ret_code'], 0)
                self.assertFalse(car.queue)
        self.assertEqual(car.enqueue([m])['ret_code'], 0)

    def test_bin_observation_on_paused_grant_does_not_unlock_other_writes(self):
        car = Controller(1, 2, 1.0)
        address = ('127.0.0.1', 55501)
        car.owner = (address, 'fixture')
        car.queue = [dict(source_id='A1', id='P', task_id='taken')]
        car.history['taken'] = 3

        def probe(seq=43):
            return car.dispatch(19210, 6901, dict(seq=seq), address)['ret_code']

        self.assertEqual(probe(), 0)
        self.assertEqual(car.equipment.last_detection, 43)
        self.assertEqual(car.dispatch(19210, 6910, dict(api_type='record_start'), address)['ret_code'], 40102)
        car.charging = True
        self.assertEqual(probe(44), 40102)
        car.charging = False
        car.emergency['emergency'] = True
        self.assertEqual(probe(44), 40102)
        car.history['taken'] = 2
        car.emergency['emergency'] = False
        car.alarms['errors'] = [{'test': 1}]
        self.assertEqual(probe(44), 40102)
        car.owner = None
        self.assertEqual(probe(44), 40020)
        self.assertEqual(car.equipment.last_detection, 43)
        self.assertEqual(len(car.queue), 1)
