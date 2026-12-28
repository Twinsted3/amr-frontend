"""Independent vehicle orders use real sockets and a controller-local durable queue."""
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from field.robokit_onboard import OnboardOrders, capable, checked_receipt, check_waiting_inventory
from field.robokit_tcp import Rejected
from sim.robokit_controller import Controller
from test_robokit_wire import WireRig
from vehicle_orders import FEATURE, QUEUE, RECEIPT, SUBMISSION, VehicleOrders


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

    def test_commissioning_requires_explicit_empty_or_known_waiting_queue(self):
        response = self.send(1900)
        check_waiting_inventory(response, 'V1', [])
        self.assertRaises(ValueError, check_waiting_inventory, {}, 'V1', [])
        self.assertRaises(ValueError, check_waiting_inventory, response, 'V2', [])
        self.lock()
        with self.assertRaises(Rejected):
            self.send(6900, {QUEUE: dict(vehicle='V1',waiting=[])})
        self.submit()
        data = self.send(1900)
        receipt = data[RECEIPT]
        self.assertEqual(data[QUEUE]['waiting'], [receipt['task_id']])
        self.assertRaises(ValueError, check_waiting_inventory, data, 'V1', [])
        job = dict(id=self.order['job'], onboard=dict(order=self.order, receipt=receipt))
        check_waiting_inventory(data, 'V1', [job])
        after = self.restart()
        self.assertEqual(after.business.inventory('V1'), data[QUEUE])
        for forged in [[], [receipt['task_id']]*2, ['unknown']]:
            bad = deepcopy(data)
            bad[QUEUE]['waiting'] = forged
            self.assertRaises(ValueError, check_waiting_inventory, bad, 'V1', [job])
        bad = deepcopy(data)
        bad[RECEIPT]['stored_ns'] += 1
        self.assertRaises(ValueError, check_waiting_inventory, bad, 'V1', [job])
        del data[RECEIPT]
        self.assertRaises(ValueError, check_waiting_inventory, data, 'V1', [job])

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

    def test_restore_between_vehicle_withdrawal_and_server_edit_commit(self):
        self.lock()
        self.submit()
        receipt = self.send(1900)[RECEIPT]
        job = dict(id='next', spec=dict(robot='V1', target='BB'), priority=0, state='queued',
                   onboard=dict(order=self.order, receipt=receipt, session='prior-session'))
        saved = []
        def persist(j, state, detail, **changes):
            j.update(state=state, **changes)
            saved.append(deepcopy(j))
        def connect_service():
            s = OnboardOrders()
            s.units = {'V1': SimpleNamespace(wire=self.wire, serial=threading.Lock())}
            s.check_business_channel = lambda unit: unit.wire.call(1000)
            s.arrival = threading.Event()
            s.waiting, s.order_owners = {}, {}
            s.save = persist
            return s
        initial = connect_service()
        initial.withdraw_onboard(job, '变更前撤回', edit=dict(priority=100, urgent=None))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['priority'], 0)
        self.assertEqual(self.send(1900)[RECEIPT]['state'], 'withdrawn')
        writes = self.peer.calls[6900]
        recovered = connect_service()
        current = deepcopy(saved[0])
        recovered.reconcile_onboard([current])
        self.assertTrue(recovered.arrival.is_set())
        self.assertEqual(current['priority'], 100)
        self.assertNotIn('onboard', current)
        self.assertEqual(current['prior_onboard'][0]['receipt'], receipt)
        recovered.reconcile_onboard([current])
        self.assertEqual(len(saved), 2)
        self.assertEqual(self.peer.calls[6900], writes)
        self.assertFalse(self.peer.queue)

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

    def later(self, proof, key):
        before = proof['order']
        return dict(before, request='request-' + key, job=key, predecessor=before['job'],
                    origin=before['target'], target=before['origin'], first_goal=before['origin'],
                    anchor=proof['task_id'])

    def test_three_real_receipts_persist_individually_and_only_head_can_move(self):
        self.lock()
        self.submit()
        first = self.send(1900)[RECEIPT]
        self.submit(self.later(first, 'second'))
        second = self.send(1900)[RECEIPT]
        with self.assertRaises(Rejected):
            self.submit(self.later(first, 'sibling'))
        self.submit(self.later(second, 'third'))
        data = self.send(1900)
        third = data[RECEIPT]
        for r in (first, second, third):
            self.assertEqual(checked_receipt(data, dict(order=r['order'])), r)
        with self.assertRaises(ValueError):
            checked_receipt(dict(data, other_business_receipts_v1=[first, first]), dict(order=first['order']))
        with self.assertRaises(Rejected):
            self.submit(self.later(third, 'fourth'))
        saved = self.restart()
        self.assertFalse(saved.queue)
        self.assertEqual(len(saved.business.waiting()), 3)
        self.assertEqual(saved.business.additional(), data['other_business_receipts_v1'])
        with self.assertRaises(Rejected):
            self.send(3066, self.moves(third['task_id']))
        self.send(3066, self.moves(first['task_id']))
        restored = self.restart()
        self.assertEqual(len(restored.business.waiting()), 2)
        self.assertIn(first['task_id'], restored.history)
        self.assertNotIn(second['task_id'], restored.history)
        self.assertNotIn(third['task_id'], restored.history)

    def test_car_rejects_missing_anchor_wrong_origin_and_cumulative_energy(self):
        self.lock()
        self.peer.soc = .24
        self.submit()
        first = self.send(1900)[RECEIPT]
        new = self.later(first, 'second')
        with self.assertRaises(Rejected):
            self.submit(new)
        self.peer.soc = .85
        for change in (dict(anchor='prior'), dict(pinned=False), dict(predecessor='not-the-parent'),
                       dict(map_id=4), dict(origin='BA', target='BB', first_goal='BB')):
            with self.subTest(change=change), self.assertRaises(Rejected):
                self.submit(dict(new, **change))
        self.submit(new)
        self.submit(dict(self.order, withdrawn=True, task_id=first['task_id']))
        self.assertEqual(self.send(1900)[RECEIPT]['state'], 'withdrawn')
        saved = self.restart()
        self.assertTrue(saved.business.pending())
        child = saved.business.waiting()[0]
        saved.station = 'BB'
        with self.assertRaises(ValueError):
            saved.business.permit([dict(source_id='BB', id='BA', task_id=child['task_id'])], saved)
        self.assertFalse(saved.queue)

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

    def test_low_busy_order_needs_real_predecessor_charge_and_exit_even_on_restart(self):
        self.lock()
        order = dict(self.order, condition='previous_charge')
        self.peer.soc = .215
        with self.peer.lock:
            self.peer.history['prior'] = 2
        for bad in (dict(order, pinned=False), dict(order, anchor=None), dict(order, anchor='unknown'),
                    dict(order, soc=.91), dict(order, predecessor=None)):
            with self.assertRaises(Rejected):
                self.submit(bad)
        self.submit(order)
        ticket = self.send(1900)[RECEIPT]
        saved = self.restart()
        self.assertEqual(saved.business.status(), ticket)
        moves = self.moves(ticket['task_id'])['move_task_list']
        saved.soc = .94
        # A healthy battery report by itself never satisfies a promised charge.
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.history['prior'] = 4
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.business.power(True, .21, 'plug')
        saved.business.power(False, .90)
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.history['plug'] = 4
        with self.assertRaises(ValueError):
            saved.business.permit(moves, saved)
        saved.finished = 'returned'
        saved.commands['returned'] = dict(id='BA')
        saved.history['returned'] = 4
        for field, value in (('prior', 6), ('plug', 6), ('returned', 3)):
            saved.history[field] = value
            with self.assertRaises(ValueError):
                saved.business.permit(moves, saved)
            saved.history[field] = 4
        self.assertTrue(saved.business.permit(moves, saved))
        self.assertFalse(saved.queue)

    def test_charge_after_an_accepted_busy_order_cannot_reuse_an_old_charge_or_foreign_grant(self):
        service = OnboardOrders()
        service.mid, service.tokens = 2, {'V1': self.order['map']}
        service.save = lambda *args: None
        order = dict(self.order, condition='previous_charge')
        first = dict(id='first', kind='move', state='succeeded', complete_ns=7, vehicle='V1',
                     map_id=2, grant='work', goals=['BX'])
        power = dict(id='power', kind='charge', vehicle='V1', map_id=2, grant='fuel', received_ns=8,
                     energy=dict(reason='forecast'), state='executing', start='BX', goals=['BC', 'BA'],
                     wire_sends=[dict(grant='fuel', vehicle='V1', task_id='plug', reply_ns=9)])
        ticket = dict(order=order, predecessor_grant='work', receipt=dict(task_id='actual'), received_ns=6,
                      session='live')
        j = dict(onboard=ticket, id='next', kind='move', vehicle='V1', priority=0, spec=dict(target='BB'),
                 map_id=2, leg=0, grant='fresh')
        service.run_id = 'live'
        with patch.object(service, 'business_parent', return_value=first):
            self.assertTrue(service.needs_charge_after_work(j, 'V1', 'BX'))
            self.assertFalse(service.needs_charge_after_work(j, 'V1', 'BB'))
            self.assertFalse(service.needs_charge_after_work(j, 'V2', 'BX'))
        for change in (dict(state='cancelled'), dict(grant='other'), dict(map_id=1)):
            with patch.object(service, 'business_parent', return_value=dict(first, **change)):
                self.assertFalse(service.needs_charge_after_work(j, 'V1', 'BX'))
        for change in (dict(received_ns=5), dict(map_id=1), dict(vehicle='V2'), dict(goals=['BC', 'BX']),
                       dict(start='BA'), dict(energy=None), dict(wire_sends=[]), dict(grant='work')):
            self.assertIsNone(service.link_charge(j, {'V1': dict(power, **change)}, first))
            self.assertNotIn('charging_parent', ticket)
        self.assertEqual(service.charge_after_work(j, first, {'V1': power}, {'power': power}), 'waiting')
        self.assertEqual((ticket['predecessor_grant'], ticket['charge_grant']), ('work', 'fuel'))
        for change in (dict(state='cancelled'), dict(grant='different'), dict(vehicle='V2')):
            self.assertEqual(service.charge_after_work(j, first, {}, {'power': dict(power, **change)}), 'retired')
        power.update(state='succeeded', power_rise_ns=12, power_off_ns=18, charge_exit_ns=19,
                     complete_ns=20, charged_soc=.91)
        segments = self.moves('unassigned')['move_task_list']
        parent = {'first': first, 'power': power}
        service.business_parent = parent.__getitem__
        for change in (dict(power_rise_ns=None), dict(power_off_ns=None), dict(charge_exit_ns=17),
                       dict(charged_soc=.89), dict(state='cancelled'), dict(grant='other'), dict(start='BZ')):
            parent['power'] = dict(power, **change)
            with self.assertRaises(ValueError):
                service.bind_business_motion(j, segments)
            self.assertNotIn('grant', ticket)
            self.assertEqual(segments[0]['task_id'], 'unassigned')
        parent['power'] = power
        service.bind_business_motion(j, segments)
        self.assertEqual(segments[0]['task_id'], 'actual')
        self.assertEqual((ticket['completed_prior_ns'], ticket['completed_charge_ns']), (7, 20))
        self.assertEqual(ticket['grant'], 'fresh')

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
