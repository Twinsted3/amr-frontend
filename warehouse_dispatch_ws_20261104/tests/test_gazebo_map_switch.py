import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from warehouse_sim.gazebo_map_switch import GazeboMapSwitch, MapSwitchPeer, acknowledges_map_request


class MapSwitchAcknowledgementTests(unittest.TestCase):
    def test_ack_is_bound_to_request_target_phase_and_boolean_result(self):
        request = {'request_id': 'switch-2', 'target': 'smap-ready', 'phase': 'activate'}
        accepted = {**request, 'ok': True}
        self.assertTrue(acknowledges_map_request(accepted, request))
        self.assertTrue(acknowledges_map_request({**accepted, 'ok': False}, request))
        for field, value in (('request_id', 'switch-1'), ('target', 'smap-previous'),
                             ('phase', 'prepare'), ('ok', 'false')):
            with self.subTest(field=field):
                self.assertFalse(acknowledges_map_request({**accepted, field: value}, request))

    def test_peer_rechecks_same_target_for_a_later_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            switch = GazeboMapSwitch(root / 'warehouse.smap', root)
            switch.validate = Mock(return_value=(object(), object()))
            idle, install = Mock(), Mock()
            peer = MapSwitchPeer(switch)
            state = {'active': 'warehouse', 'target': 'smap-ready', 'phase': 'prepare',
                     'request_id': 'switch-1'}

            switch.set_state(state)
            self.assertTrue(peer.update(idle, install))
            first_ack = peer.ack
            self.assertTrue(acknowledges_map_request(first_ack, state))
            self.assertTrue(peer.update(idle, install))
            self.assertEqual(switch.validate.call_count, 1)

            later = {**state, 'request_id': 'switch-2'}
            switch.set_state(later)
            self.assertTrue(peer.update(idle, install))
            self.assertFalse(acknowledges_map_request(first_ack, later))
            self.assertTrue(acknowledges_map_request(peer.ack, later))
            self.assertEqual(switch.validate.call_count, 2)
            self.assertEqual(idle.call_count, 2)
            install.assert_not_called()
