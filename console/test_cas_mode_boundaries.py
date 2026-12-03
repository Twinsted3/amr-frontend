from contextlib import closing, redirect_stderr
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from app import ConsoleServer, Handler, main
from common.dispatch import Dispatch
from field.site_execution import load_site_config


class CasModeBoundaryTest(unittest.TestCase):
    def test_simulation_options_rejected_in_field_before_startup(self):
        for argv in (
            ['--mode', 'field', '--field-ros', 'gazebo'],
            ['--mode', 'field', '--field-ros', 'fixture'],
            ['--mode', 'field', '--sim-debug-target', 'SIM-01', '18770'],
            ['--mode', 'sim', '--debug-target', 'FIELD-01', '18767'],
            ['--mode', 'sim', '--sim-debug-target', 'SIM-01', '18770', '--lightweight'],
        ):
            with self.subTest(argv=argv), patch('sys.argv', ['app.py', *argv]), redirect_stderr(StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    main()
                self.assertEqual(result.exception.code, 2)
                self.assertTrue(any(word in stderr.getvalue() for word in ('仿真', '实车手动')))

    def test_field_app_cannot_load_fixture_provider(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / 'site.json'
            config.write_text(json.dumps({'vehicle_id': 'TEST', 'provider': 'field.site_fixture:create_direct_adapter'}),
                              encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '禁止接入测试车端'):
                load_site_config(config, allow_fixture=False)

    def test_map_upload_uses_configured_warehouse_without_form_field(self):
        server = ConsoleServer(('127.0.0.1', 0), Handler)
        server.mode = 'field'
        server.fleet = None
        server.field_warehouse = 'WH-A'
        server.dispatch = Dispatch(':memory:', None, local_executor=False)
        self.addCleanup(server.dispatch.db.close)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        document = {'header': {'mapName': '现场地图'}, 'advancedPointList': [
            {'instanceName': 'A', 'pos': {'x': 0, 'y': 0}}, {'instanceName': 'B', 'pos': {'x': 1, 'y': 0}}],
            'advancedCurveList': [{'startPos': {'instanceName': 'A'}, 'endPos': {'instanceName': 'B'}}]}

        def post(data):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as client:
                client.request('POST', '/api/maps', json.dumps(data), {'Content-Type': 'application/json'})
                response = client.getresponse()
                return response.status, json.load(response)

        status, saved = post({'document': document})
        self.assertEqual(status, 200)
        self.assertEqual(saved['warehouse'], 'WH-A')
        self.assertEqual(server.dispatch.map_warehouse(saved['id']), 'WH-A')
        self.assertEqual(post({'document': document, 'warehouse': 'DIFFERENT'})[0], 409)


if __name__ == '__main__':
    unittest.main()
