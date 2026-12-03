from pathlib import Path
import tempfile
import time
import unittest

from common.dispatch import Dispatch
from field.operations import FieldError
from field.site_execution import lock_site_database
from field.site_fixture import FixtureAdapter, FixturePeer
from field.site_operations import SiteOperations


def document(name, *, blank=False):
    return {'header': {'mapName': name}, 'normalPosList': [{'x': 0, 'y': 0}, {'x': 16, 'y': 14}],
            'advancedPointList': [] if blank else [
                {'instanceName': 'Origin', 'pos': {'x': 6, 'y': 5}},
                {'instanceName': 'End', 'pos': {'x': 6, 'y': 10}},
            ], 'advancedCurveList': [] if blank else [
                {'startPos': {'instanceName': 'Origin'}, 'endPos': {'instanceName': 'End'}},
            ]}


class SiteOperationsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'site.sqlite3'
        self.dispatch = Dispatch(self.path, None, local_executor=False)
        self.addCleanup(self.dispatch.db.close)
        self.peer = FixturePeer('QA-01', 'WH-A', 1.25)
        self.site = SiteOperations(self.dispatch, FixtureAdapter(self.peer.call), 'QA-01', True, map_timeout=0.12)
        self.addCleanup(lambda: self.site.close())

    def candidate(self, name, warehouse='WH-A', **options):
        return self.dispatch.add_map(document(name, **options), allow_empty=True, warehouse=warehouse)['id']

    def wait_state(self, task, expected):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            result = next(record for record in self.site.snapshot()['tasks'] if record['id'] == task)
            if result['state'] == expected:
                return result
            time.sleep(.05)
        self.fail(result)

    def goal(self, map_id, identifier='TEST-01'):
        return self.site.create({'id': identifier, 'name': '联调', 'type': 'standby', 'map_id': map_id, 'target': 'End'})

    def test_blank_import_version_inherits_warehouse_and_mismatch_is_rejected(self):
        draft = self.candidate('扫描草稿', blank=True)
        self.assertTrue(self.dispatch.map_snapshot()['maps'][0]['scan_draft'])
        with self.assertRaisesRegex(FieldError, '地图仍是草稿'):
            self.site.apply(draft)
        ready = self.dispatch.save_map_version(draft, document('布站完成'), allow_empty=True)['id']
        self.assertEqual(self.dispatch.map_warehouse(ready), 'WH-A')
        self.assertEqual(self.site.apply(ready)['active_map_id'], ready)
        foreign = self.candidate('B 仓', 'WH-B')
        with self.assertRaisesRegex(FieldError, '所在仓库不一致'):
            self.site.apply(foreign)
        self.peer.call('scenario', {'warehouse': 'WH-B'})
        self.assertFalse(self.site.snapshot()['capabilities']['navigate'])
        self.assertEqual(self.site.apply(foreign)['active_warehouse'], 'WH-B')

    def test_roll_back_after_failure_and_fence_if_old_map_cannot_be_confirmed(self):
        old, new = self.candidate('旧版'), self.candidate('新版')
        self.site.apply(old)
        self.peer.call('scenario', {'fail_activation': 1})
        with self.assertRaisesRegex(FieldError, '地图应用未完成'):
            self.site.apply(new)
        state = self.site.snapshot()
        self.assertEqual(state['active_map_id'], old)
        self.assertEqual(state['map_status']['state'], 'rolled_back')
        self.peer.call('scenario', {'fail_activation': 2})
        with self.assertRaises(FieldError):
            self.site.apply(new)
        self.assertEqual(self.site.snapshot()['map_status']['state'], 'uncertain')
        self.assertFalse(self.site.snapshot()['capabilities']['navigate'])
        self.assertEqual(self.site.apply(new)['active_map_id'], new)

    def test_restart_queries_existing_goal_and_does_not_repeat_send(self):
        current = self.candidate('有效地图')
        self.site.apply(current)
        self.assertEqual(self.goal(current)['state'], 'accepted')
        self.goal(current)
        self.assertEqual(self.peer.call('metrics')['goal_requests'], 1)
        self.site.close()
        self.site = SiteOperations(self.dispatch, FixtureAdapter(self.peer.call), 'QA-01', True)
        success = self.wait_state('TEST-01', 'succeeded')
        self.assertEqual(success['final_pose'][:2], [6, 10])
        self.assertEqual(self.peer.call('metrics')['goal_requests'], 1)

    def test_vehicle_permissions_and_confirmed_cancellation(self):
        current = self.candidate('有效地图')
        self.site.apply(current)
        self.peer.call('scenario', {'safety': False})
        with self.assertRaisesRegex(FieldError, '独立安全许可'):
            self.goal(current)
        self.peer.call('scenario', {'safety': True})
        self.goal(current)
        self.assertEqual(self.site.cancel('TEST-01')['state'], 'cancelled')
        self.assertTrue(self.site.snapshot()['vehicle']['stopped'])

    def test_database_has_one_sender(self):
        with lock_site_database(self.path):
            with self.assertRaisesRegex(ValueError, '运行中的控制台'):
                lock_site_database(self.path)
        with lock_site_database(self.path):
            pass

    def test_disconnect_and_wrong_version_receipt_keep_task_occupied(self):
        current = self.candidate('有效地图')
        self.site.apply(current)
        self.goal(current)
        self.peer.call('scenario', {'online': False})
        self.wait_state('TEST-01', 'unknown')
        with self.assertRaises(FieldError):
            self.goal(current, 'TEST-02')
        self.site.close()

        def wrong_version(action, body=None):
            value = self.peer.call(action, body)
            if action == 'query' and value:
                return {**value, 'map_version': value['map_version'] + 1}
            return value

        self.peer.call('scenario', {'online': True})
        self.site = SiteOperations(self.dispatch, FixtureAdapter(wrong_version), 'QA-01', True)
        self.wait_state('TEST-01', 'unknown')
        self.assertFalse(self.site.snapshot()['capabilities']['navigate'])
        with self.assertRaises(FieldError):
            self.site.apply(current)
        self.site.close()
        self.site = SiteOperations(self.dispatch, FixtureAdapter(self.peer.call), 'QA-01', True)
        self.wait_state('TEST-01', 'succeeded')
        self.assertEqual(self.peer.call('metrics')['goal_requests'], 1)

    def test_default_read_only_blocks_actuation_with_ready_vehicle(self):
        current = self.candidate('有效地图')
        self.site.apply(current)
        self.site.close()
        self.site = SiteOperations(self.dispatch, FixtureAdapter(self.peer.call), 'QA-01', False)
        state = self.site.snapshot()
        self.assertEqual(state['active_map_id'], current)
        self.assertFalse(state['vehicle']['accepts_commands'])
        with self.assertRaisesRegex(FieldError, '只读'):
            self.goal(current)
        with self.assertRaisesRegex(FieldError, '只读'):
            self.site.apply(current)
        self.assertEqual(self.peer.call('metrics')['goal_requests'], 0)
