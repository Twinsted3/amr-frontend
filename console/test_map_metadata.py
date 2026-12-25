"""Regression coverage for persisted map metadata in isolated console databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from types import SimpleNamespace
import unittest

from app import ConsoleServer, Handler, claim_database
from common.dispatch import Dispatch
from common.maps import parse_map
from sim.fleet import Fleet as GazeboFleet
from sim.lightweight import LightweightFleet


def smap(name, destination=1):
    return {
        'header': {'mapName': name, 'version': '1.0.6'},
        'advancedPointList': [
            {'instanceName': 'A', 'pos': {'x': 0, 'y': 0}},
            {'instanceName': 'B', 'pos': {'x': destination, 'y': 0}},
        ],
        'advancedCurveList': [
            {'startPos': {'instanceName': 'A'}, 'endPos': {'instanceName': 'B'}},
        ],
    }


def legacy_store(path, maps, metadata, state, archived=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''
            CREATE TABLE maps (id INTEGER PRIMARY KEY, name TEXT NOT NULL, raw TEXT NOT NULL, geometry TEXT NOT NULL);
            CREATE TABLE archived_maps (id INTEGER PRIMARY KEY);
            CREATE TABLE site_map_metadata (
                map_id INTEGER PRIMARY KEY, warehouse TEXT, source_id INTEGER, scan_draft INTEGER NOT NULL
            );
            CREATE TABLE state (id INTEGER PRIMARY KEY CHECK (id=1), body TEXT NOT NULL);
        ''')
        db.executemany('INSERT INTO maps VALUES (?,?,?,?)', [
            (map_id, document['header']['mapName'],
             json.dumps(document, ensure_ascii=False, indent=2),
             json.dumps(parse_map(document), ensure_ascii=False, indent=2))
            for map_id, document in maps
        ])
        db.executemany('INSERT INTO archived_maps VALUES (?)', [(map_id,) for map_id in archived])
        db.executemany('INSERT INTO site_map_metadata VALUES (?,?,?,?)', metadata)
        db.execute('INSERT INTO state VALUES (1,?)', (json.dumps(state, ensure_ascii=False, indent=2),))


@contextmanager
def console(mode, dispatch, fleet=None):
    with ConsoleServer(('127.0.0.1', 0), Handler) as server:
        server.mode = mode
        server.dispatch = dispatch
        server.fleet = fleet
        server.vehicles = SimpleNamespace(snapshot=lambda: [])
        server.telemetry = None
        server.field_warehouse = 'WH-TEST' if mode == 'field' else None
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def call(port, path, body=None):
    method = 'GET' if body is None else 'POST'
    headers = {'Content-Type': 'application/json'} if body is not None else {}
    with closing(HTTPConnection('127.0.0.1', port, timeout=8)) as client:
        client.request(method, path, None if body is None else json.dumps(body), headers)
        response = client.getresponse()
        return response.status, json.load(response), response.getheader('Content-Disposition')


class MapMetadataTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / 'maps.sqlite3'

    def opened(self, path=None):
        dispatch = Dispatch(path or self.path, None, local_executor=False)
        self.addCleanup(dispatch.db.close)
        return dispatch

    def rows(self, dispatch):
        return {item['id']: item for item in dispatch.map_snapshot()['maps']}

    def test_renaming_creates_a_version_without_mutating_a_draft_or_live_map(self):
        dispatch = self.opened()
        source = smap('base')
        source['opaque'] = [{'keep': True}]
        old = dispatch.add_map(source, allow_empty=True, warehouse='DEMO')['id']
        selected = dispatch.map_snapshot()['preview_map_id']
        for name in ('base','BASE','../copy',' ', 2, 'copy.smap', 'a' * 121):
            with self.subTest(name=name), self.assertRaises(ValueError):
                dispatch.rename_map(old, name, 'DEMO')
        with self.assertRaises(ValueError):
            dispatch.rename_map(old, 'copy', 'REMOTE')
        with self.assertRaises(ValueError):
            dispatch.save_map_version(old, smap('copy',2), rename_only=True)
        copied = dispatch.rename_map(old, 'copy', 'DEMO')['id']
        self.assertEqual(dispatch.map(copied, raw=True)['opaque'], source['opaque'])
        self.assertEqual(dispatch.map(old, raw=True),source)
        self.assertEqual(dispatch.map_snapshot()['preview_map_id'],selected)
        self.assertEqual(dispatch.map_warehouse(copied),'DEMO')
        self.assertEqual(dispatch.db.execute('SELECT source_id,version_no FROM site_map_metadata WHERE map_id=?',
                                             (copied,)).fetchone(), (old, 2))
        dispatch.archive_map(copied)
        with self.assertRaises(ValueError):
            dispatch.rename_map(copied, 'bad', 'DEMO')

    def test_renaming_copies_spatial_layer_and_rejects_missing_converter(self):
        from field.robokit_spatial import revise, decode_spatial
        import sys
        from unittest.mock import patch
        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1] / 'tools'),*sys.path]):
            from robokit_maplog_trial import model,bundle

        dispatch=self.opened()
        blob=bundle(model())
        source=decode_spatial(blob)[0]
        old=dispatch.add_map(source,allow_empty=True,warehouse='DEMO',spatial=blob)['id']
        with self.assertRaises(ValueError):
            dispatch.rename_map(old,'new3d','DEMO')
        self.assertEqual(len(self.rows(dispatch)),1)
        new=dispatch.rename_map(old,'new3d','DEMO',revise_spatial=revise)['id']
        self.assertEqual(dispatch.map_archive(old),blob)
        doc=decode_spatial(dispatch.map_archive(new))[0]
        self.assertEqual(doc,dispatch.map(new,raw=True))
        self.assertEqual(doc['header']['mapName'],'new3d')

    def test_legacy_field_chain_migrates_with_archived_versions_and_state_unchanged(self):
        legacy_store(self.path, [(1, smap('default')), (2, smap('default-新版', 2)), (3, smap('旧归档版', 3)),
                                 (4, smap('源记录缺失', 4)), (5, smap('仓库与来源不符', 5))],
                     [(1, 'WH-A', None, 0), (2, 'WH-A', 1, 0), (3, 'WH-A', 2, 0),
                      (4, 'WH-A', 99, 0), (5, 'WH-B', 1, 0)],
                     {'map_id': 1, 'preview_map_id': 2, 'site_active': {'id': 1, 'warehouse': 'WH-A'}}, archived=(3,))

        def original_rows(db):
            return (
                db.execute('SELECT * FROM maps ORDER BY id').fetchall(),
                db.execute('SELECT map_id,warehouse,source_id,scan_draft FROM site_map_metadata ORDER BY map_id').fetchall(),
                db.execute('SELECT * FROM archived_maps').fetchall(),
                db.execute('SELECT body FROM state WHERE id=1').fetchone(),
            )

        with closing(sqlite3.connect(self.path)) as old_db:
            original = original_rows(old_db)
        for _ in range(2):
            with closing(Dispatch(self.path, None, local_executor=False).db) as db:
                self.assertEqual(original_rows(db), original)
                self.assertEqual(db.execute(
                    'SELECT map_id,series_id,version_no,created_at FROM site_map_metadata ORDER BY map_id'
                ).fetchall(), [(1, 1, 1, None), (2, 1, 2, None), (3, 1, 3, None),
                              (4, None, None, None), (5, None, None, None)])
        dispatch = self.opened()
        by_id = self.rows(dispatch)
        self.assertEqual(list(by_id), [1, 2, 4, 5])
        self.assertEqual(by_id[2]['version'], 'V2')
        self.assertIsNone(by_id[2]['created_at'])
        self.assertEqual(by_id[2]['storage_url'], '/api/maps/2/file')
        self.assertEqual(dispatch.save_map_version(1, smap('default-再次编辑', 4))['version'], 'V4')

    def test_unlinked_legacy_simulation_maps_remain_unknown_and_edits_record_source(self):
        legacy_store(self.path, [(1, smap('warehouse')), (2, smap('warehouse-新版', 2))],
                     [], {'map_id': 1, 'preview_map_id': 2})
        dispatch = self.opened()
        old_rows = self.rows(dispatch)
        for map_id, item in old_rows.items():
            self.assertIsNone(item['version'])
            self.assertIsNone(item['created_at'])
            self.assertEqual(item['storage_url'], f'/api/maps/{map_id}/file')

        first = dispatch.save_map_version(1, smap('已编号分支', 3))
        second = dispatch.save_map_version(1, smap('原始旧图的再次编辑', 4))
        self.assertEqual((first['version'], second['version']), ('V1', 'V2'))
        self.assertEqual(dispatch.db.execute(
            'SELECT source_id,series_id,version_no FROM site_map_metadata WHERE map_id=?', (second['id'],)
        ).fetchone(), (1, 1, 2))
        reopened = self.opened()
        self.assertEqual({map_id: self.rows(reopened)[map_id] for map_id in old_rows}, old_rows)

    def test_new_imports_are_independent_and_timestamps_survive_repeated_reads(self):
        dispatch = self.opened()
        document = smap('同名地图')
        first = dispatch.add_map(document, allow_empty=True, warehouse='WH-A')
        second = dispatch.add_map(document, allow_empty=True, warehouse='WH-A')
        self.assertEqual(dispatch.db.execute(
            'SELECT map_id,series_id,source_id FROM site_map_metadata ORDER BY map_id'
        ).fetchall(), [(first['id'], first['id'], None), (second['id'], second['id'], None)])
        snapshot = self.rows(dispatch)

        with console('field', dispatch) as port:
            for item in snapshot.values():
                self.assertEqual(item['version'], 'V1')
                saved_at = datetime.fromisoformat(item['created_at'])
                self.assertEqual(saved_at.utcoffset(), timedelta(0))
                resource = f"/api/maps/{item['id']}"
                for path in (resource, item['storage_url'], '/api/state'):
                    self.assertEqual(call(port, path)[0], 200, path)
                code, editor, _ = call(port, resource + '/edit')
                self.assertEqual((code, editor['version'], editor['created_at'], editor['map']),
                                 (200, 'V1', item['created_at'], document))
                status, downloaded, disposition = call(port, item['storage_url'])
                self.assertEqual(status, 200)
                self.assertEqual(downloaded, document)
                self.assertTrue(disposition.startswith('attachment;'))
                self.assertEqual(call(port, '/api/map-selection', {'id': item['id']})[0], 200)
            self.assertEqual(call(port, '/api/state')[1]['maps'], list(snapshot.values()))
        self.assertEqual(self.rows(self.opened()), snapshot)

    def test_concurrent_edits_keep_unique_versions_and_archived_number_is_not_reused(self):
        dispatch = self.opened()
        root_id = dispatch.add_map(smap('原始图'))['id']
        worker_count = 8
        barrier = Barrier(worker_count, timeout=10)

        def edit(index):
            worker = Dispatch(self.path, None, local_executor=False)
            with closing(worker.db):
                barrier.wait()
                return worker.save_map_version(root_id, smap(f'并发版本 {index}', index + 2))

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            results = list(pool.map(edit, range(worker_count)))
        self.assertEqual({item['version'] for item in results}, {f'V{n}' for n in range(2, 10)})
        self.assertEqual(dispatch.db.execute(
            'SELECT count(*) FROM site_map_metadata WHERE source_id=? AND series_id=?', (root_id, root_id)
        ).fetchone(), (worker_count,))
        archived_id = next(item['id'] for item in results if item['version'] == 'V9')
        dispatch.archive_map(archived_id)
        self.assertNotIn(archived_id, self.rows(dispatch))
        current = dispatch.save_map_version(root_id, smap('归档后再编辑', 10))
        self.assertEqual(current['version'], 'V10')

    def test_metadata_failure_rolls_back_maps_and_preview(self):
        dispatch = self.opened()
        root_id = dispatch.add_map(smap('原始图'))['id']
        original = self.rows(dispatch), dispatch.state()
        with self.assertRaisesRegex(ValueError, '地图没有改动'):
            dispatch.save_map_version(root_id, smap('仅改名称'))
        dispatch.db.execute('''
            CREATE TRIGGER deny_metadata BEFORE INSERT ON site_map_metadata
            BEGIN SELECT RAISE(ABORT,'地图元数据写入失败'); END
        ''')
        with self.assertRaises(sqlite3.IntegrityError):
            dispatch.add_map(smap('保存会失败的地图'))
        with self.assertRaises(sqlite3.IntegrityError):
            dispatch.save_map_version(root_id, smap('保存会失败的版本', 2), use=True)
        self.assertEqual((self.rows(dispatch), dispatch.state()), original)
        self.assertEqual(dispatch.db.execute('SELECT count(*) FROM maps').fetchone(), (1,))
        dispatch.db.execute('DROP TRIGGER deny_metadata')
        self.assertEqual(dispatch.save_map_version(root_id, smap('成功的新版本', 2))['version'], 'V2')

    def test_lightweight_apply_and_failed_apply_keep_persisted_versions(self):
        dispatch = self.opened()
        fleet = LightweightFleet(dispatch, self.directory, background=False)
        root_id = fleet.map_id
        path = f'/api/maps/{root_id}/edit'
        candidate = dispatch.map(root_id, raw=True)
        candidate['header']['mapName'] = '候选图'
        edge = ('LM_DOCK_24', 'LM_23_13')
        candidate['advancedCurveList'] = [
            curve for curve in candidate['advancedCurveList']
            if (curve['startPos']['instanceName'], curve['endPos']['instanceName']) != edge
        ]
        try:
            with console('sim', dispatch, fleet) as port:
                code, saved, _ = call(port, path, {'map': candidate, 'use': True})
                self.assertEqual(code, 200, saved)
                self.assertEqual(saved['version'], 'V2')
                self.assertEqual(call(port, '/api/state')[1]['running_map_id'], saved['id'])
                self.assertNotIn(edge, fleet.execution.graph.edges)
                state_before_retry = self.rows(dispatch)
                code, _, _ = call(port, '/api/fleet/map-application', {'id': saved['id']})
                self.assertEqual(code, 200)
                self.assertEqual(self.rows(dispatch), state_before_retry)

                unsafe = deepcopy(candidate)
                unsafe['header']['mapName'] = '停靠点不安全的新版本'
                dock = next(item for item in unsafe['advancedPointList'] if item['instanceName'] == 'CP_06')
                dock['pos']['x'] += .1
                code, rejected, _ = call(port, path, {'map': unsafe, 'use': True})
                self.assertEqual(code, 409, rejected)
                self.assertEqual(rejected['version'], 'V3')
                self.assertEqual(call(port, '/api/state')[1]['running_map_id'], saved['id'])
                before_restart = self.rows(dispatch)
                for _ in range(2):
                    self.assertEqual(call(port, '/api/fleet/map-application', {'id': rejected['id']})[0], 409)
                    self.assertEqual(self.rows(dispatch), before_restart)
                self.assertEqual(call(port, before_restart[rejected['id']]['storage_url'])[1], unsafe)
        finally:
            fleet.close()

        reopened = self.opened()
        with closing(LightweightFleet(reopened, self.directory, background=False)) as restarted:
            self.assertEqual(restarted.map_id, saved['id'])
            self.assertEqual(self.rows(reopened), before_restart)

    def test_gazebo_and_field_keep_separate_libraries_and_gazebo_apply_restriction(self):
        field_path = self.directory / 'field.sqlite3'
        claim_database(field_path, 'field')
        with self.assertRaises(ValueError):
            claim_database(field_path, 'sim')
        field = self.opened(field_path)
        claim_database(self.path, 'sim')
        gazebo = self.opened()
        external = GazeboFleet('http://127.0.0.1:1', gazebo)

        with console('field', field) as field_port, console('sim', gazebo, external) as gazebo_port:
            result = call(field_port, '/api/maps', {'document': smap('实车地图')})
            self.assertEqual(result[0], 200, result)
            result = call(gazebo_port, '/api/maps', {'document': smap('Gazebo 地图')})
            self.assertEqual(result[0], 200, result)
            source_id = result[1]['id']
            path = f'/api/maps/{source_id}/edit'
            before = call(gazebo_port, '/api/state')[1]['maps']
            self.assertEqual([row['name'] for row in call(field_port, '/api/state')[1]['maps']], ['实车地图'])
            self.assertEqual([(row['name'], row['version']) for row in before], [('Gazebo 地图', 'V1')])
            self.assertFalse(call(gazebo_port, path)[1]['can_use'])
            modified = smap('Gazebo 新版', 2)
            self.assertEqual(call(gazebo_port, path, {'map': modified, 'use': True})[0], 409)
            self.assertEqual(call(gazebo_port, '/api/state')[1]['maps'], before)
            status, result, _ = call(gazebo_port, path, {'map': modified, 'use': False})
            self.assertEqual(status, 200, result)
            self.assertEqual(result['version'], 'V2')
            self.assertEqual(call(gazebo_port, result['storage_url'])[1], modified)
            self.assertEqual(call(field_port, result['storage_url'])[0], 404)
