"""Ordinary transport, using the same profiles as the browser and ROS lab."""
import json
from pathlib import Path
import tempfile
import unittest

from warehouse_sim.durable_dispatch import DurableDispatch
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.lightweight_execution import LightweightExecution
from warehouse_sim.route_graph import RouteGraph, RouteError
from warehouse_sim.traffic_policy import TrafficStops


LAB = Path(__file__).parents[1] / 'tools/resources'


class CellTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.doc = json.loads((LAB/'workcell.smap').read_text())
        config = json.loads((LAB/'workcell.json').read_text())
        graph = RouteGraph(document=self.doc, clearance=lambda x, y: True)
        self.f = Fleet(graph, config['vehicles'], feedback_handling=True)
        for r in self.f.robots.values():
            r.model = config['geometry']
        self.db = DurableDispatch(self.f, Path(self.tmp.name)/'ledger', 'lab')
        self.addCleanup(self.db.close)
        self.e = LightweightExecution(self.db, config['vehicles'], TrafficStops.load(graph.stations))
        self.submit('first', 'v_1')

    def submit(self, key, vehicle):
        self.db.request(dict(id=key, type='transport', pickup='PICK', dropoff='DROP', robot=vehicle), 0)

    def until(self, condition):
        for _ in range(90):
            self.e.step()
            if condition():
                return
        self.fail(str((self.e.waiting, self.f.jobs)))

    def test_competition_and_holds(self):
        self.submit('second', 'v_2')
        job = self.f.jobs['first']
        self.until(lambda: job.loaded)
        self.assertEqual(self.f.workstations['PICK']['phase'], 'egressing')
        self.assertEqual(self.f.jobs['second'].state, 'QUEUED')
        self.f.clear_departed_workstations({'v_1': (100., 100.)})
        self.assertIn('PICK', self.f.workstations)
        self.e.feedback_unavailable.add('v_1')
        for _ in range(4):
            self.e.step()
        self.assertEqual(self.e.workcell_holds['v_1']['station'], 'PICK')
        self.assertEqual(self.e.checkpoint()['workcell_holds'], self.e.workcell_holds)
        self.e.feedback_unavailable.clear()
        self.until(lambda: job.state == 'DONE')
        self.assertEqual(self.e.cargo['first']['location'], 'DROP')
        self.assertFalse(self.e.overlap_cells)
        self.assertNotIn('v_1', self.e.workcell_holds)
        self.assertTrue(any(x.get('phase') == 'maneuver' for x in self.f.events))

    def test_release_predictions_are_not_grants(self):
        from warehouse_sim.rolling_plan import PlanWindow, RollingPolicy
        self.until(lambda: self.f.jobs['first'].loaded)
        self.submit('second','v_2')
        window = PlanWindow(self.f, self.e.tick, (), RollingPolicy(resource_windows=True))
        owner = self.f.workstations['PICK'].copy()
        window.project('v_2',[self.f.jobs['second']])
        record = window.timelines['v_2','second'][0]
        self.assertGreater(record['release_s'],record['handled_s'])
        self.assertEqual(owner,self.f.workstations['PICK'])
        self.assertGreater(window.resources.remaining('PICK'),0.)

    def test_timeout_retains_job_and_occupied_lane(self):
        self.submit('second','v_2')
        self.until(lambda: 'v_1' in self.e.workcell_holds)
        job = self.f.jobs['first']
        job.workcell['started'] -= 500
        for _ in range(8):
            self.e.step()
        self.assertEqual(job.state,'WORKCELL_HOLD')
        self.assertEqual(self.f.workstations['PICK']['phase'],'uncertain')
        self.assertEqual(self.f.jobs['second'].state,'QUEUED')
        self.assertIn('v_1',self.e.workcell_holds)

    def test_repeated_receipt(self):
        self.e.feedback_profile = {'handling_done': dict(delay_ticks=1, retry_ticks=0, duplicate_delay_ticks=2)}
        self.until(lambda: self.f.jobs['first'].state == 'DONE')
        self.assertEqual(sum(x['event'] == 'pickup_confirmed' for x in self.f.events), 1)

    def test_geometry_and_binding(self):
        for key, bad in [('map_version','wrong'), ('pickup_height_m',2.), ('ingress',['H2','PICK']),
                         ('clearance_m',20), ('models',['unknown']), ('load_confirmation',False)]:
            doc = json.loads(json.dumps(self.doc))
            next(p for p in doc['advancedPointList'] if p['instanceName']=='PICK')['workcell'][key] = bad
            with self.subTest(key=key), self.assertRaises(RouteError):
                RouteGraph(document=doc, clearance=lambda x, y: True)
        self.doc['advancedPointList'][2]['dir'] = 3.14
        with self.assertRaises(RouteError):
            RouteGraph(document=self.doc, clearance=lambda x, y: True)

    def bad_receipt(self, fields):
        original = self.e.handle_cargo
        self.e.handle_cargo = lambda command: {**original(command), **fields}
        self.until(lambda: self.f.jobs['first'].state == 'FAILED')
        self.assertEqual(self.f.workstations['PICK']['phase'], 'uncertain')
        self.assertIn('v_1', self.e.workcell_holds)

    def test_recognition(self):
        self.bad_receipt(dict(recognized=False))

    def test_dock(self):
        self.bad_receipt(dict(docked=False))

    def test_fork(self):
        self.bad_receipt(dict(joint_position=.04))

    def test_pick_failure(self):
        self.bad_receipt(dict(event='handling_failed', loaded=False))

    def test_unknown_load(self):
        self.bad_receipt(dict(loaded=None))
