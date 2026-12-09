"""G2 service tests with separate durable inboxes and an explicitly advanced model clock."""
from contextlib import ExitStack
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
from test_cycle_recovery import circular_graph, straight_graph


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

    def test_disjoint_movements_can_run_together(self):
        self.order('v_1','D')
        self.order('v_4','F')
        self.tick()
        self.assertTrue(all(self.service.vehicles[n]['grant'] for n in ('v_1','v_4')))

    def test_budget_exhaustion_holds_both_peers(self):
        self.service.search_states = 0
        self.order('v_1','B')
        self.order('v_2','A')
        for _ in range(18):
            self.tick()
        self.assertTrue(any(e.get('status')=='search_limit' for e in self.service.fleet.events))
        self.assertEqual(sum(p.state['starts'] for p in self.peers.values()), 0)

    def test_workcell_exit_guard_and_drive_direction(self):
        graph = straight_graph(dict(OUT=(0,0), DOCK=(10,0)), [('OUT','DOCK'),('DOCK','OUT')])
        graph.reverse_edges.add(('OUT','DOCK'))
        graph.stations['DOCK']['workcell'] = dict(ingress=['OUT','DOCK'], egress=['DOCK','OUT'])
        for station in graph.stations.values():
            station['dir'] = 3.141592653589793
        graph.lane_widths.update({edge:4. for edge in graph.edges})
        config = dict(stops=['OUT','DOCK'], geometry=FORKLIFT_MODEL)
        authority = TrafficAuthority(graph, config)
        claims = authority.claims(('DOCK',))
        parked = authority.parked((10.,0.,0.), True)
        guarded = authority.guard(set(parked), claims)
        self.assertTrue(guarded > parked)
        self.assertTrue(authority.parked((0.,0.,3.141592653589793), False) <= guarded)
        graph.reverse_edges.clear()
        with self.assertRaises(ValueError):
            TrafficAuthority(graph, config)

    def test_independent_groups_survive_a_missing_member(self):
        doc = dict(header=dict(mapName='two-cycles'), advancedPointList=[], advancedCurveList=[])
        for prefix, offset in (('L',0),('R',100)):
            graph = straight_graph({prefix+n:(x+offset,y) for n,(x,y) in
                    {'A':(0,0),'B':(28,0),'Y':(14,12),'C':(28,30)}.items()},
                    [(prefix+a,prefix+b) for a,b in [('A','B'),('B','A'),('A','Y'),('Y','B'),('B','C')]])
            doc['advancedPointList'].extend(graph.stations.values())
            doc['advancedCurveList'].extend(c for c,_ in graph.edges.values())
        # Make each local C a charging station so both groups have feasible bids.
        doc = json.loads(json.dumps(doc).replace('"LC"','"CP_L"').replace('"RC"','"CP_R"'))
        p = self.root/'groups'
        p.mkdir()
        (p/'map').write_text(json.dumps(doc))
        homes = dict(v_1='LA',v_2='LB',v_3='RA',v_4='RB')
        profile = p/'profile'
        profile.write_text(json.dumps(dict(vehicles=homes, smap='map', map_version=1,
                virtual_free_space_m=[-5,-5,135,37], stops=[i['instanceName'] for i in doc['advancedPointList']],
                yield_bays=['LY','RY'])))
        with ExitStack() as cleanup:
            service = FleetExecution(profile, p/'ledger', lambda:self.now)
            cleanup.callback(service.close)
            peers = {n:VirtualPeer(n,profile,p/n,lambda:self.now) for n in homes}
            for n,peer in peers.items():
                cleanup.callback(peer.close)
                service.request(dict(id=n,robot=n,type='move',goal=homes[n][0]+('A' if homes[n][1]=='B' else 'B')))
            both_planned = False
            for _ in range(55):
                self.now += .2
                for n,peer in peers.items():
                    if both_planned and n=='v_1':
                        continue
                    peer.advance()
                    for envelope in service.observe(n, peer.query(service.query(n))):
                        peer.accept(envelope)
                both_planned |= len(service.core.traffic.get('recoveries', {})) == 2
            self.assertTrue(both_planned)
            self.assertTrue(all(service.fleet.jobs[n].state=='DONE' for n in ('v_3','v_4')))
            self.assertTrue(service.group_for('v_1'))
            self.assertNotEqual(service.fleet.jobs['v_1'].state, 'DONE')

    def test_candidate_ring_receipts(self):
        for size in (6,12):
            with self.subTest(size=size), ExitStack() as cleanup:
                graph, ring = circular_graph(size, charger=True)
                p = self.root/f'ring-{size}'
                p.mkdir()
                vehicles = {f'v_{a}':a for a,_ in ring}
                doc = dict(header=dict(mapName=f'ring-{size}'), advancedPointList=list(graph.stations.values()),
                           advancedCurveList=[curve for curve,_ in graph.edges.values()])
                (p/'map').write_text(json.dumps(doc))
                profile = p/'profile'
                profile.write_text(json.dumps(dict(vehicles=vehicles, smap='map', map_version=1,
                                     virtual_free_space_m=[-65,-65,65,65], stops=list(graph.stations), yield_bays=['Y'])))
                clock = lambda: self.now
                service = FleetExecution(profile, p/'ledger', clock)
                cleanup.callback(service.close)
                peers = {n:VirtualPeer(n, profile, p/n, clock) for n in vehicles}
                for peer in peers.values():
                    cleanup.callback(peer.close)
                for a,b in ring:
                    service.request(dict(id=a, robot=f'v_{a}', type='move', goal=b))
                for _ in range(4*size+20):
                    self.now += .5
                    for n,peer in peers.items():
                        peer.advance()
                        report = peer.query(service.query(n))
                        for envelope in service.observe(n, report):
                            peer.accept(envelope)
                    if all(j.state=='DONE' for j in service.fleet.jobs.values()):
                        break
                self.assertTrue(all(j.state=='DONE' for j in service.fleet.jobs.values()))
                self.assertEqual(sum(peer.state['starts'] for peer in peers.values()), size+1)
                self.assertEqual(sum(e['event']=='traffic_recovery_clear' for e in service.fleet.events),size+1)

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
