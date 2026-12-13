import json
import tempfile
import unittest
from pathlib import Path

from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer
from warehouse_sim.energy import EnergyModel, joint_slots


class StationContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.cfg = Path(__file__).parents[1]/'tools/resources/workcell.json'
        self.now = 100.
        self.service = self.open()
        self.addCleanup(lambda: self.service.close())
        self.peers = {n: VirtualPeer(n,self.cfg,self.d/n,lambda:self.now) for n in self.service.homes}
        self.addCleanup(lambda: [peer.close() for peer in self.peers.values()])
        self.step()

    def open(self):
        return FleetExecution(self.cfg, self.d/'ledger',lambda:self.now)

    def step(self, edit=lambda sample: None):
        self.now += .25
        for name, peer in self.peers.items():
            peer.advance()
            sample = json.loads(json.dumps(peer.query(self.service.query(name))))
            if name == 'v_1':
                edit(sample)
            for envelope in self.service.observe(name,sample):
                peer.accept(json.loads(json.dumps(envelope)))

    def until(self, condition):
        for i in range(150):
            self.step()
            if condition(self.service.vehicles['v_1']):
                return
        self.fail(str(self.service.vehicles['v_1'].get('reason')))

    def job(self, kind):
        data = dict(pickup='PICK',dropoff='DROP') if kind=='transport' else dict(goal='CP_A')
        self.service.request(dict(type=kind,id=kind,robot='v_1',**data))
        if kind=='transport':
            self.service.request(dict(operation='confirm_stock',id=kind,station='PICK'))

    def test_restart_transport_and_charging(self):
        for kind, op in [('transport','workcell_action'),('charge','charge')]:
            self.job(kind)
            self.until(lambda v:(v['grant'] or {}).get('op')==op)
            previous = self.service.vehicles['v_1']['grant']['grant_id']
            self.service.close()
            self.service = self.open()
            self.assertEqual(self.service.vehicles['v_1']['grant']['grant_id'],previous)
            if kind=='charge':
                self.until(lambda v:v.get('charge',{}).get('step')=='depart')
                self.assertEqual(self.service.fleet.chargers,{'CP_A':'v_1'})
            self.until(lambda v:self.service.fleet.jobs[kind].state=='DONE')
        self.assertFalse(self.service.fleet.chargers)
        self.assertEqual(self.service.core.traffic['cargo'],{'transport':'DROP'})

    def test_low_soc_schedules_automatic_supply(self):
        self.peers['v_1'].state['soc'] = .17
        self.until(lambda v:v.get('charge',{}).get('step')=='supply')
        job = self.service.fleet.jobs[self.service.vehicles['v_1']['charge']['job']]
        self.assertEqual(job.charge_trigger,'automatic')
        self.until(lambda v:job.state=='DONE')
        self.assertEqual(self.service.vehicles['v_1']['station'],'PP_A')
        self.assertFalse(self.service.fleet.chargers)
        self.assertGreater(self.service.fleet.robots['v_1'].soc,.79)
        self.peers['v_1'].state['soc'] = .82
        self.step()
        with self.assertRaises(ValueError):
            self.job('charge')

    def test_charger_fault_and_expired_feedback(self):
        self.job('charge')
        self.until(lambda v:v.get('charge',{}).get('step')=='supply' and v['grant'])
        self.step(lambda msg:msg.update(charger_fault=True))
        self.assertFalse(self.service.fresh('v_1'))
        self.now += 62
        self.step()
        self.assertFalse(self.service.fresh('v_1'))
        self.assertEqual(self.service.fleet.chargers,{'CP_A':'v_1'})

    def test_failure_timeout_and_disconnect(self):
        self.job('charge')
        self.until(lambda v:v.get('charge',{}).get('step')=='unlock' and v['grant'])
        for _ in range(12):
            def fault(msg):
                if msg.get('device'):
                    msg['device']['locked'] = True
            self.step(fault)
        v = self.service.vehicles['v_1']
        self.assertFalse(v['safe'])
        self.now += 62
        self.step()
        self.assertFalse(v['safe'])
        self.assertEqual(self.service.fleet.chargers,{'CP_A':'v_1'})

    def test_interrupted_and_ambiguous_load(self):
        self.job('transport')
        self.until(lambda v:(v['grant'] or {}).get('op')=='handling')
        peer = self.peers['v_1']
        peer.close()
        self.peers['v_1'] = VirtualPeer('v_1',self.cfg,self.d/'v_1',lambda:self.now)
        self.step(lambda msg: msg.update(cargo_known=False))
        self.assertFalse(self.service.fresh('v_1'))
        self.step()
        self.assertEqual(self.service.vehicles['v_1']['phase'],'interrupted')
        self.assertIn('PICK',self.service.fleet.workstations)
        self.assertEqual(self.service.core.traffic['cargo']['transport'],'PICK')

    def test_legacy_traffic_is_not_a_handling_profile(self):
        from candidate_fleet_probe import prepare_forklift
        from warehouse_sim.route_graph import RouteGraph, RouteError
        profile = prepare_forklift(self.d/'legacy')
        doc = json.loads((profile.parent/'candidate.smap').read_text())
        with self.assertRaises(RouteError):
            RouteGraph(document=doc,clearance=lambda x,y:True)
        service = FleetExecution(profile, self.d/'legacy-ledger', lambda:self.now)
        self.addCleanup(service.close)
        self.assertNotIn('A',service.graph.workcells)
        self.assertIn('workcell/A',service.authority.resources)

    def test_curve_and_critical_priority(self):
        model = EnergyModel()
        self.assertGreater(model.duration(.8,.9),model.duration(.7,.8))
        self.assertGreater(model.burn(loaded=5),model.burn(empty=5))
        queue = {'a':{'cp':(25,1)},'b':{'cp':(10,1)}}
        self.assertEqual(joint_slots(['a','b'],queue,{'cp':0},{'a'},{'a':0,'b':0},{}),{'a':'cp'})
