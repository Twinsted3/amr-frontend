from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from math import pi, sqrt
from threading import Thread
from types import SimpleNamespace as Message
import unittest

from field.vehicle_gateway import (
    GatewayHandler, JogControl, RosTelemetry, read_only_ros_io,
)


class GatewayTelemetryTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.telemetry = RosTelemetry('FIELD-01', 'field', '', clock=lambda: self.now)

    def test_reads_independent_samples_and_expires_stale_values(self):
        header = Message(frame_id='wheel_odom')
        odom = Message(header=header, pose=Message(pose=Message(
            position=Message(x=2.0, y=-1.0),
            orientation=Message(x=0.0, y=0.0, z=sqrt(0.5), w=sqrt(0.5)))),
            twist=Message(twist=Message(linear=Message(x=0.1), angular=Message(z=-0.2))))
        self.telemetry.odometry(odom)
        snapshot = self.telemetry.snapshot()
        self.assertTrue(snapshot['online'])
        self.assertAlmostEqual(snapshot['odom']['yaw_rad'], pi / 2)
        self.assertEqual(snapshot['odom']['frame_id'], 'wheel_odom')
        self.assertEqual(snapshot['odom']['linear_mps'], 0.1)
        self.assertIsNone(snapshot['fork_height_relative_m'])

        self.now += 0.3
        self.telemetry.height(Message(header=Message(frame_id='wrong_reference'), point=Message(z=0.1)))
        self.assertIsNone(self.telemetry.snapshot()['fork_height_relative_m'])
        self.telemetry.height(Message(header=Message(frame_id='fork_lowest_reference'), point=Message(z=0.1)))
        self.now += 0.25
        snapshot = self.telemetry.snapshot()
        self.assertTrue(snapshot['online'])
        self.assertIsNone(snapshot['odom'])
        self.assertEqual(snapshot['odom_age_seconds'], 0.55)
        self.assertEqual(snapshot['fork_height_relative_m'], 0.1)
        self.now += 0.3
        self.assertFalse(self.telemetry.snapshot()['online'])
        self.assertIsNone(self.telemetry.snapshot()['fork_height_relative_m'])

    def test_diagnostics_require_driver_identity_and_allowlisted_keys(self):
        diagnostic = Message(name='nuodajia_ros_bridge', hardware_id='other', values=[
            Message(key='driver_started', value='true'),
            Message(key='fork_auto_state', value='reached'),
            Message(key='operator_note', value='ignored'),
        ])
        self.telemetry.diagnostics(Message(status=[diagnostic]))
        self.assertFalse(self.telemetry.snapshot()['online'])
        diagnostic.hardware_id = 'nuodajia_control'
        self.telemetry.diagnostics(Message(status=[diagnostic]))
        self.assertEqual(self.telemetry.snapshot()['diagnostics'],
                         {'driver_started': 'true', 'fork_auto_state': 'reached'})

    def test_gazebo_fork_matches_model_joint_and_keeps_simulation_label(self):
        sim = RosTelemetry('SIM-JOG01', 'gazebo', '/agv01', clock=lambda: self.now)
        sim.joints(Message(name=['agv02_fork_elevator_joint'], position=[0.4]))
        self.assertFalse(sim.snapshot()['online'])
        sim.joints(Message(name=['agv01_fork_elevator_joint'], position=[0.2]))
        self.assertEqual(sim.snapshot()['fork_height_relative_m'], 0.2)
        self.assertEqual(sim.snapshot()['profile'], 'gazebo')

    def test_loopback_telemetry_is_identity_bound_in_read_only_mode(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), GatewayHandler)
        self.addCleanup(server.server_close)
        publish, health = read_only_ros_io()
        server.control = JogControl('FIELD-01', 1, publish, clock=lambda: self.now)
        server.control.step(*health())
        server.telemetry = self.telemetry
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        def request(identity, operation, **fields):
            client = HTTPConnection('127.0.0.1', server.server_port, timeout=1)
            try:
                client.request('POST', '/control', json.dumps(
                    {'vehicle_id': identity, 'operation': operation, **fields}),
                    {'Content-Type': 'application/json'})
                response = client.getresponse()
                return response.status, json.load(response)
            finally:
                client.close()

        self.assertEqual(request('FIELD-02', 'telemetry')[0], 409)
        status, result = request('FIELD-01', 'telemetry')
        self.assertEqual(status, 200)
        self.assertEqual(result['vehicle_id'], 'FIELD-01')
        self.assertFalse(result['online'])
        self.assertEqual(request('FIELD-01', 'start', action='forward', linear_mps=0.1,
                                 token='00000000-0000-0000-0000-000000000000')[0], 409)


    def test_cross_mode_requests_cannot_move_or_halt_a_vehicle(self):
        from field.ros_vehicle_feed import gateway_request

        server = ThreadingHTTPServer(('127.0.0.1', 0), GatewayHandler)
        output = []
        server.telemetry = self.telemetry
        server.control = JogControl('FIELD-01', 1, lambda *values: output.append(values), clock=lambda: self.now)
        server.control.step('', True)
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        def relay(profile, operation, **fields):
            return gateway_request(server.server_port, 'FIELD-01', {'operation': operation, **fields},
                                   expected_profile=profile)

        token = '00000000-0000-4000-8000-000000000001'
        command = {'token': token, 'action': 'forward', 'linear_mps': 0.1}
        cases = (('field', 'gazebo'), ('gazebo', 'field'))
        for selected, wrong in cases:
            with self.subTest(selected=selected):
                server.telemetry = RosTelemetry('FIELD-01', selected, '', clock=lambda: self.now)
                self.assertEqual(relay(wrong, 'telemetry')[0], 409)
                self.assertEqual(relay(wrong, 'status')[0], 409)
                self.assertEqual(relay(wrong, 'start', **command)[0], 409)
                self.assertEqual(relay(selected, 'start', **command)[0], 200)
                self.assertEqual(relay(wrong, 'renew', token=token)[0], 409)
                server.control.step('', True)
                self.assertEqual(relay(selected, 'renew', token=token)[0], 200)
                self.assertEqual(relay(wrong, 'release', token=token)[0], 409)
                self.assertEqual(relay(wrong, 'halt')[0], 409)
                server.control.step('', True)
                self.assertEqual(output[-1], (0.1, 0.0, 0))
                self.assertEqual(relay(selected, 'release', token=token)[0], 200)
                server.control.step('', True)
                self.assertEqual(output[-1], (0.0, 0.0, 0))
