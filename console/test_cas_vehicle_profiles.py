"""Regression checks for CAS profile metadata and server-owned transport."""

from unittest import TestCase
from unittest.mock import patch

from common.dispatch import Dispatch
from field.vehicles import FieldVehicles
from sim.vehicles import SimVehicles


class VehicleProfileTest(TestCase):
    def setUp(self):
        self.dispatch = Dispatch(':memory:', None, local_executor=False)
        self.addCleanup(self.dispatch.db.close)
        self.form = {'name': '测试车', 'vehicle_type': '叉车式', 'brand': '诺达佳',
                     'motor_brand': '', 'radar_brand': '', 'host': '192.0.2.51', 'port': 5451}

    def test_unbound_form_stays_offline_and_preserves_readonly_id(self):
        vehicles = FieldVehicles(self.dispatch)
        with patch('field.vehicles.RosVehicleFeed.start') as start:
            profile = vehicles.add(self.form)
            self.assertEqual(profile['source'], 'ros2')
            self.assertEqual((profile['host'], profile['port']), ('192.0.2.51', 5451))
            self.assertEqual(vehicles.debug_control(profile['id'], {'operation': 'halt'})[0], 503)
            changed = vehicles.edit(profile['id'], {**self.form, 'name': '编辑后的车', 'vehicle_id': 'spoofed'})
            self.assertEqual(changed['vehicle_id'], profile['vehicle_id'])
            self.assertEqual(changed['name'], '编辑后的车')
            self.assertFalse(vehicles.snapshot()[0]['debug_available'])
            self.assertIsNone(vehicles.snapshot()[0]['telemetry'])
            start.assert_not_called()
        with self.assertRaisesRegex(ValueError, '已登记'):
            vehicles.add(self.form)

    def test_bound_car_cannot_edit_to_another_configured_car(self):
        bindings = {('192.0.2.51', 5451): 'FIELD-51', ('192.0.2.52', 5451): 'FIELD-52'}
        vehicles = FieldVehicles(self.dispatch, debug_targets={'FIELD-51': 18151}, address_bindings=bindings)
        self.addCleanup(vehicles.close)
        with patch('field.vehicles.RosVehicleFeed.start', autospec=True, side_effect=lambda feed: feed):
            typed = vehicles.add(self.form)
            feed = vehicles.feeds[typed['id']]
            self.assertEqual((feed.identity, feed.port, feed.expected_profile), ('FIELD-51', 18151, 'field'))
            with self.assertRaisesRegex(ValueError, '另一台车'):
                vehicles.edit(typed['id'], {**self.form, 'host': '192.0.2.52'})
            changed = vehicles.edit(typed['id'], {**self.form, 'host': '192.0.2.53'})
            self.assertEqual(changed['gateway_id'], 'FIELD-51')
            self.assertTrue(feed.stop.is_set())
            self.assertFalse(vehicles.snapshot()[0]['debug_available'])

    def test_simulation_and_legacy_preserve_transport_boundaries(self):
        vehicles = SimVehicles(self.dispatch, debug_targets={'agv01': 18152},
                               address_bindings={('192.0.2.51', 5451): 'agv01'})
        self.addCleanup(vehicles.close)
        with patch('field.vehicles.RosVehicleFeed.start', autospec=True, side_effect=lambda feed: feed):
            sim = vehicles.add(self.form)
            self.assertEqual(vehicles.feeds[sim['id']].expected_profile, 'gazebo')
            with patch('field.vehicles.gateway_request', return_value=(200, {})) as relay:
                self.assertEqual(vehicles.debug_control(sim['id'], {'operation': 'halt'})[0], 200)
                relay.assert_called_once_with(18152, 'agv01', {'operation': 'halt'}, expected_profile='gazebo')
        legacy = vehicles.add({'vehicle_id': 'SIM-DEMO-FORKLIFT', 'name': '旧样本'})
        edited = vehicles.edit(legacy['id'], {**self.form, 'host': '127.0.0.1', 'port': 0})
        self.assertEqual((edited['source'], edited['host'], edited['port']), ('tcp', '127.0.0.1', 0))
