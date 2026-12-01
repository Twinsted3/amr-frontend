from contextlib import closing
from http.client import HTTPConnection
from threading import Thread
import unittest

from app import ConsoleServer, Handler
from common.dispatch import Dispatch
from common.telemetry import Telemetry
from common.views import NOT_FOUND, find_page, render_page, web_asset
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
        self.assertIn(f'href="{path}"', render_page(listing, mode='sim').decode())

    def test_debug_route_requires_current_field_telemetry_for_selected_vehicle(self):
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
        self.assertEqual(get(debug)[:2], (302, detail))

        feed = server.vehicles.feeds[vehicle['id']] = Telemetry()
        feed.mode = 'sample_tcp'
        feed.publish(feed.stop, vehicle={'vehicle_id': 'FIELD-01'}, status='接收中')
        self.assertEqual(get(debug)[:2], (302, detail))
        feed.mode = 'tcp'
        status, _, page = get(debug)
        self.assertEqual(status, 200)
        self.assertIn('手动重定位', page)
        self.assertIn(f'href="{detail}">退出调试', page)
        feed.last_seen -= 4
        self.assertEqual(get(debug)[:2], (302, detail))
