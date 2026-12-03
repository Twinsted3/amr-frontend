import json
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest

from common.dispatch import Dispatch
from field.operations import FieldError
from field.task_records import TaskRecords


SAMPLE = (Path(__file__).resolve().parent.parent / 'warehouse_dispatch_ws_20261104'
          / 'src/warehouse_sim/maps/warehouse.smap')


class TaskRecordsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / 'console.sqlite3'
        self.dispatch = Dispatch(self.file, None, local_executor=False)
        self.addCleanup(self.dispatch.db.close)
        self.records = TaskRecords(self.dispatch)
        self.map_id = self.dispatch.add_map(json.loads(SAMPLE.read_text()))['id']

    def test_validation_and_portable_business_record_survive_restart(self):
        body = {'taskName': '物料入库', 'taskType': 'transport', 'map_id': self.map_id,
                'startPos': {'station': 'LM_DOCK_06', 'operation': 'pickup', 'forkHeight': 0.42},
                'endPos': {'station': 'LM_13_13', 'operation': 'dropoff', 'forkHeight': 0.35},
                'waypoint': ['LM_06_13'], 'endPoint': 'CP_06', 'pry': 'high'}
        record = self.records.create(body)
        restored = Dispatch(self.file, None, local_executor=False)
        self.addCleanup(restored.db.close)
        self.assertEqual(TaskRecords(restored).get(record['id']), record)
        self.assertEqual(record['startPos']['forkHeight'], 0.42)
        self.assertEqual(record['state'], 'draft')
        self.assertEqual(self.dispatch.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)
        with self.assertRaisesRegex(FieldError, '不在所选地图'):
            self.records.create({**body, 'waypoint': ['unknown']})
        with self.assertRaisesRegex(FieldError, '先选择地图'):
            self.records.create({**body, 'map_id': None})
        with self.assertRaisesRegex(FieldError, '不能填写货叉高度'):
            self.records.create({**body, 'startPos': {**body['startPos'], 'operation': 'none'}})

    def test_partial_cas_draft_edit_archive_and_composable_filters(self):
        first = self.records.create({'taskName': '设备检查 A', 'taskType': 'maintenance'})
        self.records.create({'taskName': '设备检查 B', 'taskType': 'inspection', 'pry': 'high'})
        self.records.create({'taskName': '补电准备', 'taskType': 'charging'})
        revised = self.records.change(first['id'], {'taskName': '维护工单 A', 'taskType': 'maintenance',
                                                   'revision': 1, 'pry': 'low'})
        self.assertEqual(revised['revision'], 2)
        with self.assertRaisesRegex(FieldError, '草稿已有更新'):
            self.records.change(first['id'], {'revision': 1}, archive=True)
        self.assertEqual(self.records.listing({'page': '2', 'size': '2'})['total'], 3)
        self.assertEqual(len(self.records.listing({'page': '2', 'size': '2'})['items']), 1)
        today = date.today().isoformat()
        outcome = self.records.listing({'type': 'maintenance', 'search': '工单', 'priority': 'low', 'from': today})
        self.assertEqual(outcome['items'], [revised])
        self.assertEqual(self.records.listing({'to': (date.today() - timedelta(days=1)).isoformat()})['total'], 0)
        archived = self.records.change(first['id'], {'revision': 2}, archive=True)
        self.assertEqual(self.records.listing({'state': 'archived'})['items'], [archived])
        self.assertEqual(self.records.listing({'state': 'draft'})['total'], 2)
        with self.assertRaisesRegex(FieldError, '已归档'):
            self.records.change(first['id'], {'revision': 3})


    def test_custom_task_chain_validates_json_and_preserves_independent_lifecycle(self):
        body = {'taskName': '库区任务链', 'desc': '检查表单参数',
                'steps': [{'source_id': 'LM_DOCK_06', 'id': 'LM_13_13',
                           'operation': 'ForkHeight', 'fork_mid_height': 0.5, 'method': 'forward', 'maxSpeed': 0.2}]}
        record = self.records.create(body, kind='chain')
        self.assertEqual(record['steps'], body['steps'])
        self.assertEqual(self.records.listing({}, kind='path')['total'], 0)
        self.assertEqual(self.records.listing({'state': 'draft'}, kind='chain')['items'], [record])
        with self.assertRaisesRegex(FieldError, '任务记录不存在'):
            self.records.get(record['id'], kind='path')
        for steps in ([], ['bad'], [{'source_id': 'A'}], [{'source_id': 'A', 'id': 'B', 'maxSpeed': -1}],
                      [{'source_id': 'A', 'id': 'B', 'fork_mid_height': None}]):
            with self.subTest(steps=steps), self.assertRaises(FieldError):
                self.records.create({**body, 'steps': steps}, kind='chain')
        edited = self.records.change(record['id'], {**body, 'taskName': '新任务链', 'revision': 1}, kind='chain')
        self.assertEqual(edited['revision'], 2)
        self.assertEqual(self.records.get(record['id'], kind='chain')['taskName'], '新任务链')
        self.records.change(edited['id'], {'revision': 2}, archive=True, kind='chain')
        self.assertEqual(self.records.listing({'state': 'draft'}, kind='chain')['total'], 0)
        self.assertEqual(self.records.listing({'state': 'archived'}, kind='chain')['total'], 1)
