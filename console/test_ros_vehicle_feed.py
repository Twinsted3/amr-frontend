from threading import Event
import time
import unittest
from unittest.mock import patch

from common.dispatch import Dispatch
from field.vehicles import FieldVehicles


class VehicleRosFeedTest(unittest.TestCase):
    def setUp(self):
        self.dispatch = Dispatch(':memory:', None, local_executor=False)
        self.addCleanup(self.dispatch.db.close)

    def test_existing_tcp_data_and_sequence_survive_ros_registration(self):
        db = self.dispatch.db
        with db:
            db.execute('''CREATE TABLE vehicles (
                       id INTEGER PRIMARY KEY, vehicle_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                       host TEXT NOT NULL, port INTEGER NOT NULL, UNIQUE(host, port))''')
            db.execute("INSERT INTO vehicles VALUES (7,'FIELD-TCP','Legacy','192.0.2.77',19301)")
            db.execute('CREATE TABLE vehicle_sequence(id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL)')
            db.execute('INSERT INTO vehicle_sequence VALUES (1, 11)')
        vehicles = FieldVehicles(self.dispatch)
        previous = vehicles.snapshot()[0]
        self.assertEqual((previous['id'], previous['source'], previous['host'], previous['port']),
                         (7, 'tcp', '192.0.2.77', 19301))
        self.assertEqual(vehicles.add({'vehicle_id': 'QA-ROS', 'name': 'ROS车', 'source': 'ros2'}),
                         {'id': 12, 'vehicle_id': 'QA-ROS', 'name': 'ROS车', 'source': 'ros2',
                          'host': None, 'port': None})
        self.assertEqual(vehicles.add({'vehicle_id': 'QA-OTHER', 'name': '未配置车', 'source': 'ros2'})['id'], 13)
        with self.assertRaisesRegex(ValueError, '未配置 ROS 2 车况'):
            vehicles.command(12, 'connect')
        with self.assertRaises(ValueError):
            vehicles.add({'vehicle_id': 'QA-ROS2', 'name': '混合地址', 'source': 'ros2', 'port': 19301})

    def test_status_port_is_read_only_and_does_not_refresh_old_ros_data(self):
        vehicles = FieldVehicles(self.dispatch, ros_status_targets={'QA-ROS': 18770})
        self.addCleanup(vehicles.close)
        record = vehicles.add({'vehicle_id': 'QA-ROS', 'name': 'ROS车', 'source': 'ros2'})['id']
        # An initial disconnect must never turn this record into a TCP feed.
        vehicles.command(record, 'disconnect')
        bad_identity = Event()
        stale = Event()

        def reply(port, identity, body, *, limit, expected_profile):
            self.assertEqual(expected_profile, 'field')
            self.assertEqual((port, identity, body['operation']), (18770, 'QA-ROS', 'telemetry'))
            return 200, {'vehicle_id': 'WRONG' if bad_identity.is_set() else identity,
                         'profile': 'field', 'online': True, 'age_seconds': 5 if stale.is_set() else 0.02,
                         'odom': {'x': 1, 'linear_mps': 0, 'frame_id': 'odom'},
                         'fork_height_relative_m': 0.138, 'fork_height_frame': 'fork_lowest_reference',
                         'diagnostics': {'height_calibration_confirmed': 'false', 'fork_auto_state': 'idle'}}

        def wait_until(expected):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                result = vehicles.snapshot()[0]['telemetry']
                if result and expected(result):
                    return result
                time.sleep(0.02)
            self.fail(f'未收到期望的 ROS 2 车况: {vehicles.snapshot()}')

        with patch('field.ros_vehicle_feed.gateway_request', side_effect=reply):
            vehicles.command(record, 'connect')
            sample = wait_until(lambda profile: profile['online'])
            self.assertEqual(sample['vehicle']['fork_height_relative_m'], 0.138)
            self.assertFalse(sample['vehicle']['height_calibration_confirmed'])
            self.assertEqual(vehicles.debug_control(record, {'operation': 'halt'})[0], 503)
            stale.set()
            wait_until(lambda profile: not profile['online'] and profile['age_seconds'] > 2)
            stale.clear()
            wait_until(lambda profile: profile['online'])
            bad_identity.set()
            wait_until(lambda profile: not profile['online'] and '车号' in profile['status'])
            vehicles.command(record, 'disconnect')
            self.assertFalse(vehicles.snapshot()[0]['telemetry']['connected'])


if __name__ == '__main__':
    unittest.main()
