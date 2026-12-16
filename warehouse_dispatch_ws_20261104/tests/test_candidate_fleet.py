"""Transaction-level candidate contract tests. No ROS transport or physical device."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

WS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WS/'src/warehouse_sim'), str(WS/'tools'), str(WS.parent)]
from candidate_fleet_probe import prepare
from warehouse_sim.durable_dispatch import DurabilityError
from warehouse_sim.fleet_execution import FleetExecution
from warehouse_sim.virtual_peer import VirtualPeer


class CandidateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = prepare(self.root/'scene')
        self.now = 100.
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda: self.now)
        self.addCleanup(lambda: self.service.close())
        self.peers = {n: VirtualPeer(n, self.profile, self.root/n, lambda: self.now)
                      for n in self.service.homes}
        self.addCleanup(lambda: [p.close() for p in self.peers.values()])
        self.cycle()

    def sample(self, name):
        return self.peers[name].query(self.service.query(name))

    def send(self, name, edits=None, deliver=True):
        sample = self.sample(name)
        sample.update(edits or {})
        messages = self.service.observe(name, sample)
        if deliver:
            for envelope in messages:
                self.peers[name].accept(json.loads(json.dumps(envelope)))
        return messages

    def cycle(self):
        for name, peer in self.peers.items():
            peer.advance()
            self.send(name)

    def orders(self):
        for n, goal in [('v_1','DROP_1'),('v_2','DROP_0')]:
            data = dict(id=n, goal=goal, robot=n, type='move')
            self.service.request(data)
            self.service.request(data)
        self.cycle()

    def test_expiry_cancel_restart_and_clearance(self):
        self.orders()
        grant = self.service.vehicles['v_1']['grant']
        self.assertTrue(grant)
        self.now += .6
        self.cycle()
        self.now += 5
        self.send('v_2')
        self.service.request(dict(operation='cancel', id='v_1'))
        self.assertEqual(self.service.vehicles['v_1']['grant']['cells'], grant['cells'])
        self.assertIsNone(self.service.vehicles['v_2']['grant'])
        self.service.close()
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda: self.now)
        self.assertTrue(self.service.core.fenced)
        self.peers['v_1'].close()
        self.peers['v_1'] = VirtualPeer('v_1', self.profile, self.root/'v_1', lambda: self.now)
        self.cycle()
        self.assertEqual(self.peers['v_1'].state['starts'], 1)
        self.assertIsNone(self.service.vehicles['v_2']['grant'])
        self.peers['v_1'].advance(recover=True)
        self.cycle()
        self.assertEqual(self.service.fleet.jobs['v_1'].state, 'CANCELLED')
        self.assertIsNone(self.service.vehicles['v_1']['grant'])
        self.assertTrue(self.service.vehicles['v_2']['grant'])

    def test_ambiguous_or_foreign_feedback_cannot_clear(self):
        self.orders()
        peer = self.peers['v_1']
        grant = self.service.vehicles['v_1']['grant']
        for changes in [dict(robot='v_2'), dict(task_id='obsolete'), dict(command_id='wrong'),
                        dict(map_version=2), dict(cargo_known=False), dict(cargo_id='mystery'),
                        dict(control='manual'), dict(control=None), dict(fault=True), dict(safety='unknown'),
                        dict(boot=0), dict(box='new-inbox'), dict(seq=0), dict(generation=0),
                        dict(phase='cleared', retired=True, stopped=False),
                        dict(phase='cleared', retired=True, stopped=True), dict(phase='done', retired=False)]:
            with self.subTest(changes=changes):
                try:
                    self.send('v_1', changes)
                except ValueError:
                    pass
                self.send('v_2')
                self.assertEqual(self.service.vehicles['v_1']['grant']['grant_id'], grant['grant_id'])
                self.assertIsNone(self.service.vehicles['v_2']['grant'])
        sample = self.sample('v_1')
        self.service.observe('v_1', sample)
        with self.assertRaises(ValueError):
            self.service.observe('v_1', sample)
        late = self.sample('v_1')
        self.now += 3
        with self.assertRaises(ValueError):
            self.service.observe('v_1', late)
        self.assertEqual(peer.state['starts'], 1)

    def test_exactly_once_inbox_and_no_automatic_replay(self):
        self.service.request(dict(id='x', type='move', robot='v_1', goal='DROP_0'))
        env, = self.send('v_1', deliver=False)
        env = json.loads(json.dumps(env))
        peer = self.peers['v_1']
        self.assertTrue(peer.accept(env))
        self.assertFalse(peer.accept(env))
        with self.assertRaises(ValueError):
            peer.accept({**env, 'command': {**env['command'], 'end':'HOME_1'}})
        self.assertEqual(peer.state['starts'], 1)
        # A server crash after commit and before learning the receiver's outcome.
        self.service.close()
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda:self.now)
        self.assertFalse(self.send('v_1'))
        self.assertIsNotNone(self.service.vehicles['v_1']['grant'])
        self.assertEqual(peer.state['starts'], 1)
        with self.assertRaises(ValueError):
            peer.accept(env)
        result = self.service.request(dict(id='x', type='move', robot='v_1', goal='DROP_0'))
        self.assertEqual(result['id'], 'x')
        with self.assertRaises(ValueError):
            self.service.request(dict(id='x', type='move', goal='DROP_1'))

    def test_commit_failure_preserves_previous_state_and_fences_publication(self):
        self.service.request(dict(id='x', type='move', robot='v_1', goal='DROP_0'))
        pre = self.service.core.journal.load()
        with patch.object(self.service.core.journal, 'commit', side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaises(DurabilityError):
                self.send('v_1')
        self.assertEqual(self.service.core.journal.load(), pre)
        self.assertTrue(self.service.core.failed)
        self.assertEqual(self.peers['v_1'].state['starts'], 0)
        self.service.close()
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda:self.now)
        self.assertTrue(self.service.core.fenced)

    def test_lost_send_stays_protected_after_restart(self):
        self.service.request(dict(id='x', type='move', robot='v_1', goal='DROP_1'))
        env, = self.send('v_1', deliver=False)
        self.service.close()
        self.service = FleetExecution(self.profile, self.root/'ledger', lambda:self.now)
        self.cycle()
        self.assertTrue(self.service.core.fenced)
        self.assertEqual(self.service.vehicles['v_1']['grant']['command_id'], env['command']['command_id'])
        self.assertEqual(self.peers['v_1'].state['starts'], 0)

    def test_load_and_success_require_clearance_and_matching_cargo(self):
        self.service.request(dict(id='pallet', type='transport', pickup='HOME_0', dropoff='DROP_1'))
        self.cycle()
        self.assertIsNone(self.service.core.traffic['cargo']['pallet'])
        self.assertEqual(self.service.fleet.jobs['pallet'].state, 'QUEUED')
        self.service.request(dict(operation='confirm_stock', id='pallet', station='HOME_0'))
        for _ in range(80):
            self.cycle()
            self.now += .2
            if self.service.fleet.jobs['pallet'].state == 'DONE':
                break
        self.assertEqual(self.service.fleet.jobs['pallet'].state, 'DONE')
        self.assertEqual(self.service.core.traffic['cargo'], {'pallet':'DROP_1'})
        self.assertEqual(self.service.fleet.workstations['DROP_1']['phase'], 'departing')
        self.assertEqual(self.peers['v_1'].state['cargo_id'], None)

    def test_intermediate_stop_retires_prefix_before_next_grant(self):
        self.service.close()
        doc = json.loads(self.profile.read_text())
        doc['stops'].append('J_0')
        self.profile.write_text(json.dumps(doc))
        self.service = FleetExecution(self.profile, self.root/'with-stop', lambda:self.now)
        self.cycle()
        self.service.request(dict(id='legs', type='move', robot='v_1', goal='DROP_0'))
        first, = self.send('v_1')
        self.assertEqual(first['command']['end'], 'J_0')
        self.now += 1.4
        self.peers['v_1'].advance()
        self.assertEqual(self.send('v_1'), [])
        second, = self.send('v_1')
        self.assertEqual(second['command']['task_id'], first['command']['task_id'])
        self.assertEqual(second['command']['end'], 'DROP_0')
        self.assertGreater(second['command']['generation'], first['command']['generation'])
        self.assertNotEqual(second['command']['grant_id'], first['command']['grant_id'])
