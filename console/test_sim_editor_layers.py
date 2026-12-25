"""Simulation reference rectangles belong only to the current, matched map."""
from contextlib import closing
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from common.dispatch import Dispatch
from sim.editor_layers import rectangles
from sim.fleet import Fleet
from sim.lightweight import LightweightFleet
from test_map_metadata import console, call, smap


class EditorReferenceTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.store = Dispatch(self.root / 'control.db', None, local_executor=False)
        self.addCleanup(self.store.db.close)

    def test_attached_to_running_lightweight_map_only(self):
        with closing(LightweightFleet(self.store, self.root, background=False)) as fleet:
            active = fleet.map_id
            clone = self.store.add_map(smap('other'))['id']
            with console('sim', self.store, fleet) as port:

                def view(mid):
                    status, payload, _ = call(port, f'/api/maps/{mid}/edit')
                    self.assertEqual(status, 200)
                    return payload

                self.assertNotIn('warehouse_obstacles', view(clone))
                before = self.store.map(active, raw=True)
                stored = view(active)
                self.assertEqual(stored['map'], before)
                self.assertEqual(stored['warehouse_obstacles'], rectangles(fleet.map()['obstacles']))
                self.assertTrue(stored['warehouse_obstacles'])
                self.assertNotIn('warehouse_obstacles', self.store.map(active, raw=True))

    def test_plain_field_map_never_acquires_warehouse_reference(self):
        mid = self.store.add_map(smap('warehouse_v2'))['id']
        with console('field', self.store) as port:
            response = call(port, f'/api/maps/{mid}/edit')
            self.assertEqual(response[0], 200)
            self.assertNotIn('warehouse_obstacles', response[1])

    def test_gazebo_reference_requires_live_matching_version_and_stations(self):
        doc = smap('room')
        mid = self.store.add_map(doc)['id']
        with self.store.lock, self.store.db:
            saved = self.store.state()
            saved.update(gazebo_map_version='rev1', gazebo_map_id=mid)
            self.store.store_state(saved)
        fleet = Fleet('http://127.0.0.1:1', self.store)
        runtime = dict(
            connected=True, fresh=True, map_version='rev1', map_application=False, connection='conn'
        )
        snapshot = dict(
            connection='conn',
            map_version='rev1',
            map_name='room',
            stations={p['instanceName']: p for p in doc['advancedPointList']},
            obstacles=[[1, 3, 5, 7]],
        )
        with console('sim', self.store, fleet) as port, patch.object(fleet, 'snapshot') as live, patch.object(
            fleet, 'map'
        ) as layer:

            def load():
                status, payload, _ = call(port, f'/api/maps/{mid}/edit')
                self.assertEqual(status, 200)
                self.assertFalse(payload['can_use'])
                return payload.get('warehouse_obstacles')

            live.return_value = runtime
            layer.return_value = snapshot
            self.assertEqual(load(), [dict(x=1, y=3, width=5, height=7)])
            for mismatch in (
                dict(map_version='rev2'),
                dict(map_name='other'),
                dict(connection='stale'),
                dict(obstacles=[[0, True, 3, 3]]),
                dict(obstacles=[[0, 0, 0, 1]]),
                dict(stations={}),
                dict(stations={'A': {'pos': {'x': 44, 'y': 0}}, 'B': doc['advancedPointList'][1]}),
            ):
                with self.subTest(mismatch=mismatch):
                    layer.return_value = dict(snapshot, **mismatch)
                    self.assertIsNone(load())
            layer.side_effect = ConnectionError('unavailable')
            self.assertIsNone(load())
            layer.reset_mock()
            live.return_value = dict(runtime, fresh=False)
            self.assertIsNone(load())
            layer.assert_not_called()
