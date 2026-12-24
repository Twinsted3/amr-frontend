"""Independent vehicle orders use real sockets and a controller-local durable queue."""
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from field.robokit_onboard import capable, checked_receipt
from field.robokit_tcp import Rejected
from sim.robokit_controller import Controller
from test_robokit_wire import WireRig
from vehicle_orders import FEATURE, RECEIPT, SUBMISSION, VehicleOrders


def setup_vehicle(peer, directory):
    peer.zone = 'B'
    peer.business = VehicleOrders()
    peer.order_log = io.StringIO()
    peer.restore(directory, False)
    a, b = [dict(instanceName=k, className='LocationMark', pos=dict(x=i*3, y=0), zone='B')
            for i, k in enumerate(('BA', 'BB'))]
    other = dict(b, instanceName='YB', zone='Y')
    peer.maps['bench'] = dict(advancedPointList=[a, b, other],
                              advancedCurveList=[dict(startPos=a, endPos=b)])
    peer.load_map('bench')
    peer.reloc_status, peer.station = 1, 'BA'
    peer.finished = 'prior'
    peer.commands['prior'] = dict(source_id='BX', id='BA', task_id='prior')
    peer.history['prior'] = 4
    return dict(job='next', request='same-request', vehicle='V1', map=peer.identity['current_map_md5'],
                map_id=2, kind='move', priority=0, pickup=None, target='BB', exit=None,
                tag=None, predecessor='first', anchor='prior', condition='previous', origin='BA',
                soc=0.225, pinned=True, first_goal='BB')


class WaitingWireTests(WireRig):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.send = self.connect()
        with self.peer.lock:
            self.order = setup_vehicle(self.peer, self.tmp)

    def lock(self):
        self.send(4005, dict(nick_name='verified-owner'))

    def submit(self, order=None):
        return self.send(6900, {SUBMISSION: order or self.order})

    def moves(self, uid):
        return dict(move_task_list=[dict(task_id=uid, source_id='BA', id='BB')])

    def restart(self):
        clone = Controller(1, 2, 10)
        clone.zone, clone.business = 'B', VehicleOrders()
        clone.restore(self.tmp, False)
        return clone

    def test_owner_map_color_energy_and_identity(self):
        with self.assertRaises(Rejected):
            self.submit()
        self.lock()
        for change in (dict(vehicle='V9'), dict(map='other'), dict(first_goal='YB', target='YB'),
                       dict(map_id=True), dict(soc=.96), dict(anchor='unverified'), dict(priority=True),
                       dict(pinned=False, condition='charge'), dict(soc=.05), dict(unexpected=True)):
            with self.subTest(change=change), self.assertRaises(Rejected):
                self.submit(dict(self.order, **change))
        with self.assertRaises(Rejected):
            self.send(6900, {RECEIPT: dict(order=self.order)})
        self.assertNotIn(RECEIPT, self.send(1900))
        self.assertFalse(self.peer.queue)

    def test_single_accept_restart_then_single_actual_release(self):
        self.lock()
        response = self.submit()
        self.assertNotIn(RECEIPT, response)
        stored = json.loads((self.tmp/'V1.json').read_text(encoding='utf8'))
        proof = self.send(1900)[RECEIPT]
        self.assertEqual(proof, stored['business_orders']['current'])
        self.assertEqual(stored['state']['queue'], [])
        self.assertEqual(self.restart().business.status(), proof)
        self.assertIsNone(self.restart().owner)
        self.submit()
        self.assertEqual(self.send(1900)[RECEIPT], proof)
        for edit in (dict(request='next'), dict(target='BA'), dict(priority=100)):
            with self.assertRaises(Rejected):
                self.submit(dict(self.order, **edit))
        for uid in ('other-id', 'q'+'b'*31):
            with self.assertRaises(Rejected):
                self.send(3066, self.moves(uid))
        self.assertFalse(self.peer.queue)
        self.send(3066, self.moves(proof['task_id']))
        self.assertEqual(self.send(1900)[RECEIPT]['state'], 'released')
        with self.assertRaises(Rejected):
            self.send(3066, self.moves(proof['task_id']))
        current = self.restart()
        self.assertEqual(current.business.status()['state'], 'released')
        self.assertIn(proof['task_id'], current.history)
        self.assertEqual(len(current.commands), 2)
        self.assertFalse(current.business.pending())

    def test_lost_write_and_read_ack_reconcile_by_query(self):
        self.lock()
        self.peer.faults.update(('drop-order-write', 'drop-order-read'))
        with self.assertRaises((ValueError, OSError, EOFError)):
            self.submit()
        saved = self.restart()
        self.assertFalse(saved.queue)
        with self.assertRaises((ValueError, OSError, EOFError)):
            self.send(1900)
        self.assertEqual(self.send(1900)[RECEIPT], saved.business.status())
        self.assertEqual(self.peer.calls[6900], 1)
        self.assertFalse(self.peer.queue)

    def test_withdrawal_rejects_old_release_and_survives_restart(self):
        self.lock()
        self.submit()
        proof = self.send(1900)[RECEIPT]
        withdrawn = dict(self.order, withdrawn=True, task_id=proof['task_id'])
        with self.assertRaises(Rejected):
            self.submit(dict(withdrawn, task_id='wrong'))
        self.submit(withdrawn)
        self.submit(withdrawn)
        self.assertEqual(self.restart().business.status()['state'], 'withdrawn')
        with self.assertRaises(Rejected):
            self.send(3066, self.moves(proof['task_id']))
        with self.assertRaises(Rejected):
            self.submit()
        self.assertFalse(self.peer.queue)
        self.submit(dict(self.order, request='new-request'))
        newer = self.send(1900)[RECEIPT]
        self.assertNotEqual(newer['task_id'], proof['task_id'])
        with self.assertRaises(Rejected):
            self.submit(withdrawn)
        self.assertEqual(self.send(1900)[RECEIPT], newer)

    def test_no_ack_after_write_failure(self):
        self.lock()
        with patch.object(self.peer, 'checkpoint', side_effect=OSError('storage unavailable')):
            with self.assertRaises((ValueError, OSError, EOFError)):
                self.submit()
        self.assertNotIn(RECEIPT, self.send(1900))
        self.assertFalse(self.peer.queue)

    def test_not_commissioned_and_no_echo_as_confirmation(self):
        self.lock()
        self.peer.business = None
        with self.assertRaises(Rejected):
            self.submit()
        self.assertNotIn(RECEIPT, self.send(1900))
        known = dict(name=FEATURE, active=True)
        self.assertTrue(capable(dict(features=[known])))
        for data in ({}, None, dict(features=None), dict(features=[known, known]),
                     dict(features=[dict(known, active=1)]), dict(features=[dict(known, active=False)])):
            self.assertFalse(capable(data))
        for data in (None, {}, {SUBMISSION: self.order}, {RECEIPT: self.order},
                     {RECEIPT: dict(state='waiting', order=self.order)}):
            with self.assertRaises(ValueError):
                checked_receipt(data, dict(order=self.order))

    def test_sequence_zero_is_valid_but_changed_reply_and_terminal_are_not(self):
        self.lock()
        self.wire.sequence = 65535
        self.submit()
        info = self.send(1900)
        ticket = dict(order=self.order)
        proof = checked_receipt(info, ticket)
        self.assertEqual(proof['sequence'], 0)
        ticket['receipt'] = deepcopy(proof)
        for change in (dict(sequence=True), dict(sequence=1), dict(task_id='q'+'0'*31),
                       dict(state='withdrawn'), dict(order=dict(self.order, vehicle='V2'))):
            with self.assertRaises(ValueError):
                checked_receipt({RECEIPT: dict(proof, **change)}, ticket)

    def test_fork_load_map_and_failed_parent_block_release(self):
        self.lock()
        self.submit()
        token = self.send(1900)[RECEIPT]['task_id']
        p = self.peer
        moves = self.moves(token)['move_task_list']
        for prop, value in [('history', {'prior': 5}), ('history', {'prior': 6}), ('history', {'prior': 2}),
                            ('load', True), ('charging', True), ('attached', True), ('soc', .19),
                            ('identity', dict(p.identity, current_map_md5='different')), ('station', 'BB')]:
            with p.lock, patch.object(p, prop, value), self.assertRaises(ValueError):
                p.business.permit(moves, p)
        with self.assertRaises(ValueError):
            p.business.permit([dict(moves[0], operation='ForkLoad')], p)
        self.assertTrue(p.business.pending())
        self.assertFalse(p.queue)

    def test_unavailable_plug_wait_is_pinned_low_stationary_and_never_starts_on_soc_alone(self):
        self.lock()
        order = dict(self.order, condition='charge', anchor=None, predecessor=None)
        with self.assertRaises(Rejected):
            self.submit(order)
        self.peer.soc = .19
        for invalid in (dict(order, pinned=False), dict(order, condition='previous'),
                        dict(order, predecessor='foreign'), dict(order, origin='YB')):
            with self.assertRaises(Rejected):
                self.submit(invalid)
        self.submit(order)
        ticket = self.send(1900)[RECEIPT]
        saved = self.restart()
        self.assertEqual(ticket, saved.business.status())
        self.assertFalse(saved.queue)
        saved.soc = .95
        moves = self.moves(ticket['task_id'])['move_task_list']
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.business.power(True, .19, 'plug-approach')
        saved.business.power(False, .92)
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.history['plug-approach'] = 4
        saved.finished = 'undocked'
        saved.commands['undocked'] = dict(id='BA')
        saved.history['undocked'] = 4
        self.assertTrue(saved.business.permit(moves, saved))

    def test_confirmed_low_battery_cannot_start_before_complete_charge_and_departure(self):
        self.lock()
        self.peer.soc = .19
        self.submit(dict(self.order, condition='charge'))
        proof = self.send(1900)[RECEIPT]
        moves = self.moves(proof['task_id'])
        with self.assertRaises(Rejected):
            self.send(3066, moves)
        self.peer.soc = .93
        with self.assertRaises(Rejected):
            self.send(3066, moves)
        with self.peer.lock:
            self.peer.business.power(True, .19)
            self.peer.business.power(False, .90)
            self.peer.attached = True
            with self.assertRaises(ValueError):
                self.peer.business.permit(moves['move_task_list'], self.peer)
            self.peer.attached = False
            self.assertTrue(self.peer.business.permit(moves['move_task_list'], self.peer))
        self.assertTrue(self.peer.business.pending())
        self.assertFalse(self.peer.queue)


if __name__ == '__main__':
    unittest.main()
