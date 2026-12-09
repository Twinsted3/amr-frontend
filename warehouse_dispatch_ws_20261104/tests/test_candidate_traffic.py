"""G2 service tests with separate durable inboxes and an explicitly advanced model clock."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

WS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WS/'src/warehouse_sim'), str(WS/'tools'), str(WS.parent)]
from candidate_fleet_probe import prepare_traffic
from warehouse_sim.fleet_execution import FleetExecution, candidate_graph
from warehouse_sim.route_graph import FORKLIFT_MODEL, RouteError
from warehouse_sim.traffic_authority import TrafficAuthority
from warehouse_sim.virtual_peer import VirtualPeer


class CandidateTrafficTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = prepare_traffic(self.root/'map')
        self.now = 10.
        self.service = FleetExecution(self.profile, self.root/'journal', lambda: self.now)
        self.addCleanup(self.service.close)
        self.peers = {n: VirtualPeer(n, self.profile, self.root/n, lambda: self.now) for n in self.service.homes}
        for peer in self.peers.values():
            self.addCleanup(peer.close)
        self.tick()

    def tick(self, absent=()):
        self.now += .15
        for name, peer in self.peers.items():
            if name in absent:
                continue
            peer.advance()
            for envelope in self.service.observe(name, peer.query(self.service.query(name))):
                peer.accept(envelope)

    def order(self, name, goal):
        self.service.request(dict(id=name, robot=name, type='move', goal=goal))

    def test_zone_and_detour(self):
        self.order('v_4', 'F')
        self.tick()
        self.order('v_3', 'D')
        self.tick()
        self.assertIn('v_4', self.service.vehicles['v_3']['blockers'])
        self.assertIsNone(self.service.vehicles['v_3']['grant'])
        for _ in range(40):
            self.tick()
        self.assertEqual(self.service.fleet.jobs['v_3'].state, 'DONE')
        self.assertTrue(any(e['event']=='traffic_reroute' and 'P' in e['route'] for e in self.service.fleet.events))

    def test_swap_uses_commands_and_clearance(self):
        self.order('v_1','B')
        self.order('v_2','A')
        for _ in range(70):
            self.tick()
        self.assertEqual([self.service.fleet.jobs[n].state for n in ('v_1','v_2')], ['DONE','DONE'])
        events = self.service.fleet.events
        self.assertEqual(sum(e['event']=='traffic_cycle' for e in events), 1)
        self.assertEqual(sum(e['event']=='traffic_recovery_clear' for e in events), 3)
        self.assertEqual(sum(p.state['starts'] for p in self.peers.values()), 3)

    def test_closed_yield_then_lost_member_holds(self):
        self.service.request(dict(operation='set_closures', map_version=1, edges=[['A','Y']]))
        self.order('v_1','B')
        self.order('v_2','A')
        for _ in range(20):
            self.tick()
        self.assertFalse(any(v['grant'] for v in self.service.vehicles.values()))
        self.assertTrue(any(e.get('status')=='no_safe_plan' for e in self.service.fleet.events))
        for _ in range(9):
            self.tick(absent=['v_2'])
        self.service.request(dict(operation='set_closures', map_version=1, edges=[]))
        for _ in range(20):
            self.tick(absent=['v_2'])
        self.assertFalse(any(v['grant'] for v in self.service.vehicles.values()))
        for _ in range(65):
            self.tick()
        self.assertEqual(self.service.fleet.jobs['v_2'].state, 'DONE')

    def test_loaded_geometry_and_turn_continuity(self):
        config = json.loads(self.profile.read_text())
        doc = json.loads((self.profile.parent/config['smap']).read_text())
        graph = candidate_graph(config, doc)
        authority = TrafficAuthority(graph, dict(config, geometry=FORKLIFT_MODEL))
        pose = (0.,0.,0.)
        self.assertLessEqual(authority.parked(pose, False), authority.parked(pose, True))
        offset = (.22, .12, 0.)
        self.assertGreater(len(authority.parked(offset, True)), len(authority.parked(offset, False)))
        self.assertTrue(authority.passage(('A','B'), pose, True).cells)
        with self.assertRaises(RouteError):
            authority.passage(('A','D'), pose, False)
        with self.assertRaises(RouteError):
            authority.passage(('C','A','B'), (0,-15,1.570796), False)
