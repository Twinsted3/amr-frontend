from contextlib import closing, redirect_stderr
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import StringIO
import json
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from app import ConsoleServer, Handler, main
from common.dispatch import Dispatch
from common.telemetry import Telemetry
from common.views import NOT_FOUND, find_page, render_page, web_asset
from field.vehicle_gateway import GatewayHandler, JogControl
from field.vehicles import FieldVehicles


class VehicleDebugTest(unittest.TestCase):
    def test_sim_preview_without_vehicle_or_fleet(self):
        path = '/vehicles/sim/debug'
        self.assertEqual(find_page(path, 'field'), (NOT_FOUND, None))
        for mode in ('sim', 'field'):
            self.assertIsNotNone(web_asset(mode, '/vehicle-debug.js'))
        page, record = find_page(path, 'sim')
        self.assertEqual(page[0], 'vehicle-debug')
        html = render_page(page, record, 'sim').decode()
        self.assertIn('href="/vehicles">退出调试', html)
        self.assertIn('src="/vehicle-debug.js"', html)
        listing, _ = find_page('/vehicles', 'sim')
        vehicle_list = render_page(listing, mode='sim').decode()
        self.assertIn('id="managed-vehicle-dialog"', vehicle_list)
        self.assertNotIn(f'href="{path}"', vehicle_list)

    def test_registered_field_vehicle_debug_page_is_viewable_without_live_telemetry(self):
        server = ConsoleServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        server.mode, server.fleet = 'field', None
        server.dispatch = Dispatch(':memory:', None, local_executor=False)
        self.addCleanup(server.dispatch.db.close)
        server.vehicles = FieldVehicles(server.dispatch)
        vehicle = server.vehicles.add(dict(vehicle_id='FIELD-01', name='叉车', host='192.168.1.10', port=19301))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def get(path):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as client:
                client.request('GET', path)
                response = client.getresponse()
                return response.status, response.getheader('Location'), response.read().decode()

        detail = f"/vehicles/{vehicle['id']}"
        debug = detail + '/debug'
        self.assertEqual(find_page(debug, mode='sim')[1], vehicle['id'])
        self.assertEqual(get('/vehicles/999/debug')[0], 404)
        with patch.object(server.vehicles, 'debug_control') as control:
            status, location, page = get(debug)
            self.assertEqual(status, 200)
            self.assertIsNone(location)
            self.assertIn(f'data-record="{vehicle["id"]}"', page)
            self.assertIn(f'href="{detail}">退出调试', page)

            feed = server.vehicles.feeds[vehicle['id']] = Telemetry()
            feed.mode = 'sample_tcp'
            feed.publish(feed.stop, vehicle={'vehicle_id': 'FIELD-01'}, status='接收中')
            self.assertEqual(get(debug)[:2], (200, None))
            feed.mode = 'tcp'
            self.assertEqual(get(debug)[:2], (200, None))
            feed.last_seen -= 4
            self.assertEqual(get(debug)[:2], (200, None))
            control.assert_not_called()

    def test_manual_debug_cannot_start_with_other_execution_profiles(self):
        for options in (
            ['--mode', 'sim'],
            ['--field-site-config', 'site.json'],
            ['--field-ros', 'shadow'],
            ['--field-ros', 'fixture'],
            ['--field-ros', 'gazebo'],
        ):
            with self.subTest(options=options):
                argv = ['app.py', '--debug-target', 'FIELD-01', '18767', *options]
                with patch('sys.argv', argv), redirect_stderr(StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as rejected:
                        main()
                self.assertEqual(rejected.exception.code, 2)
                self.assertIn('--debug-target 需单独运行实车手动调试', stderr.getvalue())

    def test_field_control_relay_and_lease(self):
        def serve(server):
            worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            worker.start()
            self.addCleanup(server.server_close)
            self.addCleanup(worker.join)
            self.addCleanup(server.shutdown)

        now = 10.0
        samples = []
        gateway = ThreadingHTTPServer(('127.0.0.1', 0), GatewayHandler)
        gateway.control = JogControl('FIELD-01', -1, lambda *sample: samples.append(sample), lambda: now)
        serve(gateway)
        server = ConsoleServer(('127.0.0.1', 0), Handler)
        server.mode, server.fleet = 'field', None
        server.dispatch = Dispatch(':memory:', None, local_executor=False)
        self.addCleanup(server.dispatch.db.close)
        server.vehicles = FieldVehicles(server.dispatch, {'FIELD-01': gateway.server_port, 'FIELD-02': gateway.server_port})
        serve(server)

        def register(identity, host):
            profile = server.vehicles.add(dict(vehicle_id=identity, name='叉车', host=host, port=19301))
            record = profile['id']
            feed = server.vehicles.feeds[record] = Telemetry()
            feed.mode = 'tcp'
            feed.publish(feed.stop, vehicle={'vehicle_id': identity}, status='接收中')
            return record, feed

        def request(body=None, *, target=None):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as client:
                client.request('GET' if body is None else 'POST',
                               f'/api/vehicles/{record if target is None else target}/debug-control',
                               None if body is None else json.dumps(body), {'Content-Type': 'application/json'})
                response = client.getresponse()
                return response.status, json.loads(response.read())

        record, feed = register('FIELD-01', '192.168.1.10')
        wrong_record, _ = register('FIELD-02', '192.168.1.11')
        unconfigured, _ = register('FIELD-03', '192.168.1.12')
        control = gateway.control
        control.step('', False)
        token, other = str(uuid4()), str(uuid4())
        start = dict(operation='start', action='forward', token=token, linear_mps=0.1)
        renew = dict(operation='renew', token=token)
        release = dict(operation='release', token=token)

        self.assertEqual(request(start, target=unconfigured)[0], 503)
        self.assertEqual(request(dict(start, vehicle_id='FIELD-01'), target=wrong_record)[0], 409)
        self.assertEqual(request(dict(start, linear_mps=0.31))[0], 400)
        self.assertEqual(request(dict(start, action='raise'))[0], 409)
        self.assertTrue(request()[1]['fork_error'])
        self.assertEqual(request(start)[0], 200)
        control.step('', False)
        self.assertEqual(samples, [])  # A press released before the start acknowledgement cannot move.
        self.assertEqual(request(release)[0], 200)
        self.assertEqual(request(renew)[0], 409)

        for action, expected in (
            ('forward', (0.1, 0.0, 0)), ('reverse', (-0.1, 0.0, 0)),
            ('left', (0.1, -0.1, 0)), ('right', (0.1, 0.1, 0)),
            ('raise', (0.0, 0.0, 1)), ('lower', (0.0, 0.0, -1)),
        ):
            with self.subTest(action=action):
                control.step('', True)
                self.assertEqual(request(dict(start, action=action, angular_rad_s=0.1))[0], 200)
                self.assertEqual(request(dict(start, token=other))[0], 409)
                self.assertEqual(request(renew)[0], 200)
                control.step('', True)
                self.assertEqual(samples[-1], expected)
                self.assertEqual(request(release)[0], 200)
                control.step('', True)
                self.assertEqual(samples[-1], (0.0, 0.0, 0))

        self.assertEqual(request(start)[0], 200)
        self.assertEqual(request(renew)[0], 200)
        control.step('', True)
        now += 0.2
        control.step('', True)
        now += 0.21
        control.step('', True)
        self.assertEqual(samples[-1], (0.0, 0.0, 0))
        self.assertEqual(request(renew)[0], 409)

        self.assertEqual(request(start)[0], 200)
        self.assertEqual(request(renew)[0], 200)
        control.step('', True)
        feed.last_seen -= 4
        self.assertEqual(request(renew)[0], 409)
        self.assertEqual(request({'operation': 'halt'})[0], 200)
        control.step('', True)
        self.assertEqual(samples[-1], (0.0, 0.0, 0))
        server.mode = 'sim'
        self.assertEqual(request()[0], 404)
        self.assertEqual(request(start)[0], 404)
