import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest

from common.dispatch import Dispatch
from field.operations import FieldError, FieldOperations, NavMap


MAP_DIR = Path(__file__).resolve().parent.parent / 'warehouse_dispatch_ws_20261104/src/warehouse_sim/maps'


class Adapter:
    vehicle = {'id': 'agv01', 'online': True, 'localization_valid': True, 'stopped': True,
               'pose': [6, 5, 1.5708], 'navigation_ready': True, 'map_service_ready': True}

    def __init__(self):
        self.vehicle = dict(self.vehicle)
        self.loads = []
        self.load_count = 0
        self.goals = []
        self.cancels = []

    def snapshot(self):
        return dict(self.vehicle)

    def navigate(self, task_id, pose, callback):
        self.goals.append(task_id)
        self.pose, self.feedback = pose, callback

    def cancel(self, task_id):
        self.cancels.append(task_id)
        return task_id in self.goals

    def load_map(self, path, *, timeout):
        self.load_count += 1
        self.assert_path = Path(path).is_file()
        result = self.loads.pop(0) if self.loads else None
        if isinstance(result, Exception):
            raise result
        return result or {'frame_id': 'map', 'resolution': 0.1, 'width': 744, 'height': 542,
                          'origin': [-0.8, -0.9, 0]}

    def close(self):
        pass


@unittest.skipUnless(importlib.util.find_spec('yaml') and importlib.util.find_spec('PIL'),
                     'requires field deployment map libraries')
class FieldOperationsTest(unittest.TestCase):
    def setUp(self):
        self.runtime = tempfile.TemporaryDirectory()
        self.addCleanup(self.runtime.cleanup)
        root = Path(self.runtime.name)
        self.dispatch = Dispatch(root / 'console.sqlite3', None, local_executor=False)
        self.addCleanup(self.dispatch.db.close)
        self.base = json.loads((MAP_DIR / 'warehouse.smap').read_text())
        self.id = self.dispatch.add_map(self.base)['id']
        self.adapter = Adapter()
        self.nav_map = NavMap(MAP_DIR / 'warehouse_slam_navigation.yaml', MAP_DIR / 'warehouse.smap', root)
        self.field = FieldOperations(self.dispatch, self.adapter, self.nav_map, 'fixture',
                                     accept_timeout=1, execution_timeout=1)
        self.addCleanup(self.field.close)

    def wait(self, expected):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            task = self.field.snapshot()['tasks'][0]
            if task['state'] == expected:
                return task
            time.sleep(0.05)
        self.fail(f'Expected {expected}, got {task}')

    def create(self, task_id='test-1', **changes):
        return self.field.create({'id': task_id, 'name': '到站联调', 'type': 'standby',
                                  'target': 'LM_DOCK_06', 'map_id': self.id, **changes})

    def test_arrival_requires_stop_and_correct_pose_and_request_is_idempotent(self):
        with self.assertRaisesRegex(FieldError, '先应用'):
            self.create()
        self.field.apply(self.id)
        self.assertTrue(self.adapter.assert_path)
        self.assertEqual(self.create()['state'], 'accepting')
        self.assertEqual(self.create()['state'], 'accepting')
        self.assertEqual(self.adapter.goals, ['test-1'])
        with self.assertRaisesRegex(FieldError, '不同内容'):
            self.create(name='另一单')
        with self.assertRaisesRegex(FieldError, '有任务'):
            self.field.apply(self.id)
        self.adapter.feedback('accepted', goal_id='fixture-goal')
        self.adapter.feedback('feedback', distance=5.0)
        self.adapter.vehicle['stopped'] = False
        self.adapter.feedback('succeeded')
        self.assertEqual(self.field.snapshot()['tasks'][0]['state'], 'executing')
        self.adapter.vehicle.update(stopped=True, pose=self.adapter.pose)
        result = self.wait('succeeded')
        self.assertEqual(result['goal_id'], 'fixture-goal')
        self.assertEqual(result['final_pose'], self.adapter.pose)

    def test_disconnect_fences_new_work_until_cancellation_and_stop(self):
        self.field.apply(self.id)
        self.create()
        self.adapter.feedback('accepted')
        self.adapter.vehicle.update(online=False, stopped=False)
        self.wait('unknown')
        with self.assertRaisesRegex(FieldError, '有任务'):
            self.create('test-2')
        self.assertEqual(self.field.cancel('test-1')['state'], 'cancelling')
        self.adapter.feedback('cancelled')
        self.assertEqual(self.field.snapshot()['tasks'][0]['state'], 'cancelling')
        self.adapter.vehicle.update(online=True, stopped=True)
        self.assertEqual(self.wait('cancelled')['id'], 'test-1')

    def test_driver_fault_requests_one_cancel_and_waits_for_trusted_stop(self):
        self.field.apply(self.id)
        self.adapter.vehicle.update(accepts_commands=True, driver_state={'terminal_stop': True})
        with self.assertRaisesRegex(FieldError, '报告终停'):
            self.create()
        self.adapter.vehicle.update(driver_state={'motor_ready': True})
        self.create()
        self.adapter.vehicle.update(goal_task_id='test-1', stopped=False)
        self.adapter.feedback('accepted')
        self.adapter.vehicle['driver_state'] = {'terminal_stop': True}
        self.wait('unknown')
        deadline = time.monotonic() + 2
        while not self.adapter.cancels and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.adapter.cancels, ['test-1'])
        with self.assertRaisesRegex(FieldError, '有任务'):
            self.create('test-2')
        self.adapter.feedback('cancelled')
        self.assertEqual(self.field.snapshot()['tasks'][0]['state'], 'cancelling')
        self.adapter.vehicle.update(stopped=True, goal_task_id=None)
        self.wait('cancelled')
        self.assertEqual(self.adapter.cancels, ['test-1'])

    def test_invalid_map_never_reaches_nav2_and_failed_confirmation_rolls_back(self):
        self.field.apply(self.id)
        candidate = json.loads(json.dumps(self.base))
        moved = next(item for item in candidate['advancedPointList'] if item['instanceName'] == 'CP_06')
        moved['pos']['x'] += 0.5
        self.assertEqual(self.adapter.load_count, 1)
        with self.assertRaisesRegex(FieldError, '固定参考点'):
            self.field.apply(self.dispatch.add_map(candidate)['id'])
        self.assertEqual(self.adapter.load_count, 1)
        self.adapter.loads = [RuntimeError('fixture rejection'), None]
        new_id = self.dispatch.add_map(self.base)['id']
        with self.assertRaisesRegex(FieldError, '已恢复'):
            self.field.apply(new_id)
        status = self.field.map_state()
        self.assertEqual(status['active_map_id'], self.id)
        self.assertEqual(status['map_status']['state'], 'rolled_back')
        self.adapter.loads = [TimeoutError('fixture timeout'), RuntimeError('fixture unavailable')]
        with self.assertRaisesRegex(FieldError, '旧版恢复未获确认'):
            self.field.apply(new_id)
        self.assertIsNone(self.field.map_state()['active_map_id'])
        self.assertFalse(self.field.snapshot()['capabilities']['navigate'])
        self.assertEqual(self.field.apply(new_id)['active_map_id'], new_id)


if __name__ == '__main__':
    unittest.main()
