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

    def test_renewal_and_closure_retain_the_committed_prefix(self):
        self.order('v_4','F')
        self.tick()
        v = self.service.vehicles['v_4']
        grant = v['grant']
        cells = list(grant['cells'])
        self.service.request(dict(operation='renew', robot='v_4', grant_id=grant['grant_id']))
        self.tick()
        peer = self.peers['v_4']
        self.assertGreater(peer.expires, peer.started + grant['lease_s'])
        self.assertEqual(peer.state['starts'], 1)
        self.service.request(dict(operation='set_closures', map_version=1, edges=[['E','F']]))
        self.tick()
        self.assertEqual(peer.state['phase'], 'stopped')
        self.now += 4.
        self.tick()
        self.assertEqual(v['grant']['cells'], cells)
        with self.assertRaises(ValueError):
            self.service.request(dict(operation='renew', robot='v_4', grant_id=grant['grant_id']))

    def test_tail_and_exit_remain_protected(self):
        cfg = json.loads(self.profile.read_text())
        cfg['traffic_resources']['aisle']['clearance'] = ['B']
        a = TrafficAuthority(self.service.graph, cfg)
        self.assertIn('aisle', a.spatial_claims(a.parked((5.5,0.,0.), True)))
        p = a.passage(('A','B'), (0.,0.,0.), False)
        self.assertEqual(a.blockers(p, {'lost':(a.parked((28.,0.,0.), True), set())}), ['lost'])
        self.assertEqual(a.travel_directions(('B','A')), {'aisle':'reverse'})

    def test_turn_matrix_keeps_geometric_veto(self):
        cfg = json.loads(self.profile.read_text())
        cfg['stops'].remove('A')
        allowed = [('C','A','D'),('B','A','Y')]
        cfg['compatible_turns'] = {'A':[allowed]}
        a = TrafficAuthority(self.service.graph, cfg)
        self.assertFalse(a.turn_locks[allowed[0]].intersection(a.turn_locks[allowed[1]]))
        self.assertTrue(a.turn_locks[('B','A','D')].intersection(a.turn_locks[allowed[0]]))
        p = a.passage(allowed[0], (0,-15,0.), False)
        other = a.passage(('B','A','Y'), (28,0,0.), False)
        self.assertEqual(a.blockers(p, {'cross':(other.cells, other.resources)}), ['cross'])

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
