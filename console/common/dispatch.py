"""Persistent maps and the local path-task executor."""

import json
import math
import re
import sqlite3
import threading

from .maps import parse_map, plan
from .telemetry import now


ACTIVE = {'accepted', 'running', 'paused'}
TERMINAL = {'done', 'failed', 'cancelled'}


def event(task, state, message):
    task['state'] = state
    task['updated_at'] = now()
    task['events'].append({'at': task['updated_at'], 'state': state, 'message': message})


def map_resource_fields(map_id, version_no, created_at):
    return {
        'version': f'V{version_no}' if version_no is not None else None,
        'created_at': created_at,
        'storage_url': f'/api/maps/{map_id}/file',
    }


class Dispatch:
    def __init__(self, db_path, data_dir, *, local_executor=True):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS maps (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, raw TEXT NOT NULL, geometry TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS archived_maps (id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS map_layers (map_id INTEGER PRIMARY KEY, archive BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS site_map_metadata (
                map_id INTEGER PRIMARY KEY, warehouse TEXT, source_id INTEGER, scan_draft INTEGER NOT NULL,
                series_id INTEGER, version_no INTEGER CHECK (version_no > 0), created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id=1), body TEXT NOT NULL);
        ''')
        self._migrate_map_metadata()
        with self.db:
            if data_dir is not None and not self.db.execute('SELECT 1 FROM maps LIMIT 1').fetchone():
                for name in ('workshop.smap', 'default.smap'):
                    self.add_map(json.loads((data_dir/name).read_text(encoding='utf-8-sig')))
            row = self.db.execute('SELECT body FROM state WHERE id=1').fetchone()
            if row is None:
                first = self.db.execute('SELECT MIN(id) FROM maps').fetchone()[0]
                state = self.initial_pose(first) if local_executor else {'map_id': first}
                self.store_state(state)
            elif local_executor:
                state = json.loads(row[0])
                state['auto'] = False
                if state['active']:
                    task = self.task(state['active'])
                    event(task, 'paused', '服务已重启，任务等待继续')
                    self.store_task(task)
                self.store_state(state)

    def _migrate_map_metadata(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(site_map_metadata)')}
            additions = {
                'series_id': 'INTEGER',
                'version_no': 'INTEGER CHECK (version_no > 0)',
                'created_at': 'TEXT',
            }
            for column, declaration in additions.items():
                if column not in columns:
                    self.db.execute(f'ALTER TABLE site_map_metadata ADD COLUMN {column} {declaration}')
            if 'version_no' not in columns:
                self._backfill_map_versions()
            self.db.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS site_map_metadata_series_version
                ON site_map_metadata(series_id, version_no)
            ''')

    def _backfill_map_versions(self):
        # The old table records field imports and their explicit parents. Plain
        # maps without metadata do not establish either a root or a lineage.
        known = {}
        latest = {}
        rows = self.db.execute('''
            SELECT metadata.map_id, metadata.source_id, metadata.warehouse
            FROM site_map_metadata AS metadata JOIN maps ON maps.id = metadata.map_id
            ORDER BY metadata.map_id
        ''').fetchall()
        for map_id, source_id, warehouse in rows:
            if source_id is None:
                series_id = map_id
            elif source_id in known and known[source_id][1] == warehouse:
                series_id = known[source_id][0]
            else:
                continue
            version_no = latest.get(series_id, 0) + 1
            known[map_id] = (series_id, warehouse)
            latest[series_id] = version_no
            self.db.execute('UPDATE site_map_metadata SET series_id=?, version_no=? WHERE map_id=?',
                            (series_id, version_no, map_id))

    def _insert_map(self, raw, geometry):
        result = self.db.execute('INSERT INTO maps(name,raw,geometry) VALUES(?,?,?)',
                                 (geometry['name'], json.dumps(raw, ensure_ascii=False, allow_nan=False),
                                  json.dumps(geometry, ensure_ascii=False, allow_nan=False)))
        return {'id': result.lastrowid, 'name': geometry['name']}

    def _map_metadata(self, result, geometry, warehouse, *, field_map, source_id=None):
        map_id = result['id']
        if source_id is None:
            series_id, version_no = map_id, 1
        else:
            ancestor = self.db.execute('SELECT series_id FROM site_map_metadata WHERE map_id=?',
                                       (source_id,)).fetchone()
            # An unnumbered old map anchors the series without inventing its version.
            series_id = ancestor[0] if ancestor and ancestor[0] is not None else source_id
            version_no = self.db.execute('''
                SELECT COALESCE(MAX(version_no), 0) + 1 FROM site_map_metadata WHERE series_id=?
            ''', (series_id,)).fetchone()[0]

        created_at = now()
        draft = field_map and (not geometry['edges'] or len(geometry['stations']) < 2)
        self.db.execute('''
            INSERT INTO site_map_metadata(map_id,warehouse,source_id,scan_draft,series_id,version_no,created_at)
            VALUES (?,?,?,?,?,?,?)
        ''', (map_id, warehouse, source_id, draft, series_id, version_no, created_at))
        if field_map:
            result.update(warehouse=warehouse, scan_draft=draft)
        result.update(map_resource_fields(map_id, version_no, created_at))

    def map_metadata(self, map_id):
        with self.lock:
            row = self.db.execute('SELECT version_no, created_at FROM site_map_metadata WHERE map_id=?',
                                  (map_id,)).fetchone()
            return map_resource_fields(map_id, *(row or (None, None)))

    def map_warehouse(self, map_id):
        with self.lock:
            row = self.db.execute('SELECT warehouse FROM site_map_metadata WHERE map_id=?', (map_id,)).fetchone()
            return row[0] if row else None

    def map_archive(self, map_id):
        with self.lock:
            row = self.db.execute('SELECT archive FROM map_layers WHERE map_id=? AND map_id NOT IN '
                                  '(SELECT id FROM archived_maps)', (map_id,)).fetchone()
            return row[0] if row else None

    def add_map(self, raw, *, allow_empty=False, warehouse=None, spatial=None):
        if warehouse is not None:
            if not isinstance(warehouse, str) or not re.fullmatch(r'[\w.-]{1,64}', warehouse.strip()):
                raise ValueError('仓库编号须为 1 至 64 个字母、数字、汉字或 _.-')
            warehouse = warehouse.strip()
        geometry = parse_map(raw, allow_empty=allow_empty)
        with self.lock, self.db:
            result = self._insert_map(raw, geometry)
            if spatial is not None:
                self.db.execute('INSERT INTO map_layers(map_id,archive) VALUES(?,?)', (result['id'],spatial))
            self._map_metadata(result, geometry, warehouse, field_map=allow_empty or warehouse is not None)
            row = self.db.execute('SELECT body FROM state WHERE id=1').fetchone()
            if row:
                state = json.loads(row[0])
                if state['map_id'] is None and not allow_empty:
                    state['map_id'] = result['id']
                    self.store_state(state)
            return result

    def rename_map(self, source_id, name, warehouse, *, revise_spatial=None):
        """Copy a version with a new controller name, preserving the active and preview IDs."""
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', name.strip()):
            raise ValueError('控制器图名限 1 至 120 位英文字母、数字、下划线与短横线')
        with self.lock:
            source = self.map(source_id, raw=True)
            if not warehouse or self.map_warehouse(source_id) != warehouse:
                raise ValueError('地图站场不一致')
            source['header']['mapName'] = name.strip()
            return self.save_map_version(source_id, source, allow_empty=True,
                                         revise_spatial=revise_spatial, rename_only=True)

    def save_map_version(self, source_id, document, use=False, *, allow_empty=False, revise_spatial=None,
                         rename_only=False):
        geometry = parse_map(document, allow_empty=allow_empty)
        document = {**document, 'header': {**document['header'], 'mapName': geometry['name']}}
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            source = self.map(source_id, raw=True)
            comparable = {**document, 'header': {**document['header'], 'mapName': source['header']['mapName']}}
            if rename_only and (comparable != source or use):
                raise ValueError('重命名不能修改或启用地图内容')
            if comparable == source and not rename_only:
                raise ValueError('地图没有改动，无需创建新版本')
            if self.db.execute('SELECT 1 FROM maps WHERE lower(trim(name))=lower(?) AND id NOT IN (SELECT id FROM archived_maps)',
                               (geometry['name'],)).fetchone():
                raise ValueError('地图名称已存在，请为新版本另取名称')
            result = self._insert_map(document, geometry)
            original = self.map_archive(source_id)
            if original is not None:
                if revise_spatial is None:
                    raise ValueError('当前模式不能修改 3D 图层')
                archive = revise_spatial(original, source, document)
                self.db.execute('INSERT INTO map_layers(map_id,archive) VALUES(?,?)', (result['id'],archive))
            warehouse = self.map_warehouse(source_id) if allow_empty else None
            self._map_metadata(result, geometry, warehouse, field_map=allow_empty, source_id=source_id)
            if use:
                state = self.state()
                state['preview_map_id'] = result['id']
                self.store_state(state)
        return {**result, 'summary': {'stations': len(geometry['stations']),
                                      'directed_paths': len(geometry['edges'])}}

    def archive_map(self, map_id):
        with self.lock, self.db:
            self.map(map_id)
            state = self.state()
            cutover = state.get('map_cutover') or {}
            if map_id in {state['map_id'], state.get('preview_map_id'), cutover.get('old'), cutover.get('target')}:
                raise ValueError('当前使用的地图或本地运行地图不能删除')
            self.db.execute('INSERT INTO archived_maps(id) VALUES(?)', (map_id,))
        return {'id': map_id}

    def map(self, map_id, raw=False):
        column = 'raw' if raw else 'geometry'
        row = self.db.execute(f'SELECT {column} FROM maps WHERE id=? AND id NOT IN (SELECT id FROM archived_maps)', (map_id,)).fetchone()
        if row is None:
            raise ValueError('地图不存在')
        return json.loads(row[0])

    def initial_pose(self, map_id):
        geometry = self.map(map_id)
        station = geometry['edges'][0]['from'] if geometry['edges'] else next(iter(geometry['stations']))
        return {'map_id': map_id, 'station': station, 'position': geometry['stations'][station],
                'heading': 0, 'active': None, 'auto': False, 'vehicle_id': 'SIM-01'}

    def state(self):
        return json.loads(self.db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])

    def store_state(self, state):
        self.db.execute('INSERT OR REPLACE INTO state(id,body) VALUES(1,?)', (json.dumps(state),))

    def set_map(self, map_id):
        with self.lock, self.db:
            if self.state()['active']:
                raise ValueError('请先完成或取消当前任务，再切换地图')
            state = self.initial_pose(map_id)
            self.store_state(state)
            return state

    def select_preview(self, map_id):
        with self.lock, self.db:
            self.map(map_id)
            state = self.state()
            state['preview_map_id'] = map_id
            self.store_state(state)
            return {'preview_map_id': map_id}

    def set_station(self, station):
        with self.lock, self.db:
            state = self.state()
            if state['active']:
                raise ValueError('任务占用车辆，无法设置仿真位置')
            stations = self.map(state['map_id'])['stations']
            if not isinstance(station, str) or station not in stations:
                raise ValueError('请选择当前地图的站点')
            state.update(station=station, position=stations[station])
            self.store_state(state)
            return state

    def task(self, task_id):
        row = self.db.execute('SELECT body FROM tasks WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('任务不存在')
        return json.loads(row[0])

    def store_task(self, task):
        self.db.execute('UPDATE tasks SET body=? WHERE id=?', (json.dumps(task, ensure_ascii=False), task['id']))

    def create(self, body):
        name, stops = body.get('name'), body.get('stops')
        priority = body.get('priority', 'normal')
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError('请填写 1 至 100 字的任务名称')
        if not isinstance(stops, list) or not 2 <= len(stops) <= 32 or any(not isinstance(s, str) for s in stops):
            raise ValueError('请选择起终点和可选必经点，最多 32 个点')
        if any(a == b for a, b in zip(stops, stops[1:])) or priority not in ('normal', 'urgent'):
            raise ValueError('相邻站点不可重复，优先级须为普通或紧急')
        with self.lock, self.db:
            state = self.state()
            if type(body.get('map_id')) is not int or body['map_id'] != state['map_id']:
                raise ValueError('地图已切换，请重新选择任务点位')
            geometry = self.map(state['map_id'])
            plan(geometry, stops)
            task = {'name': name.strip(), 'map_id': state['map_id'], 'map_name': geometry['name'],
                    'stops': stops, 'priority': priority, 'events': [], 'created_at': now(), 'progress': 0,
                    'distance': 0, 'route': None, 'vehicle_id': None, 'execution_id': None}
            task['id'] = self.db.execute('INSERT INTO tasks(body) VALUES(?)', ('{}',)).lastrowid
            event(task, 'created', '任务已登记')
            self.store_task(task)
            return task

    def start(self, state, task):
        if task['map_id'] != state['map_id']:
            raise ValueError('请先切回该任务所用地图')
        if state['station'] is None:
            raise ValueError('请在车辆状态页面将仿真车放到一个已知站点')
        geometry = self.map(state['map_id'])
        task['route'] = plan(geometry, [state['station'], *task['stops']])
        task['vehicle_id'] = state['vehicle_id']
        task['execution_id'] = f"LOCAL-{task['id']:06d}"
        task['distance'] = 0
        state['active'] = task['id']
        event(task, 'accepted', '本地执行端已接收路径')

    def command(self, task_id, action):
        with self.lock, self.db:
            state, task = self.state(), self.task(task_id)
            current = task['state']
            if action == 'dispatch':
                if current in ACTIVE or current == 'queued' or current in TERMINAL:
                    return task
                if task['map_id'] != state['map_id']:
                    raise ValueError('请先切回该任务所用地图')
                if not state['active'] and state['station'] is None:
                    raise ValueError('请在车辆状态页面将仿真车放到一个已知站点')
                event(task, 'queued', '已提交给本地调度队列')
            elif action == 'pause' and current in ('accepted', 'running'):
                event(task, 'paused', '已暂停本地执行')
            elif action == 'resume' and current == 'paused':
                event(task, 'running', '已继续本地执行')
            elif action == 'cancel' and current not in TERMINAL:
                event(task, 'cancelled', '任务已取消')
                if state['active'] == task_id:
                    state['active'] = None
            else:
                raise ValueError('当前任务状态不支持此操作')
            self.store_task(task)
            self.store_state(state)
            return task

    def set_auto(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('调度开关值无效')
        with self.lock, self.db:
            state = self.state()
            state['auto'] = enabled
            self.store_state(state)
            return state

    def tick(self, dt):
        with self.lock, self.db:
            state = self.state()
            if state['active'] is None:
                if state['station'] is None:
                    return
                candidates = []
                for row in self.db.execute('SELECT body FROM tasks ORDER BY id'):
                    task = json.loads(row[0])
                    eligible = task['state'] == 'queued' or state['auto'] and task['state'] == 'created'
                    if eligible and task['map_id'] == state['map_id']:
                        candidates.append(task)
                if not candidates:
                    return
                task = min(candidates, key=lambda t: (t['priority'] != 'urgent', t['id']))
                try:
                    self.start(state, task)
                except ValueError as error:
                    event(task, 'failed', str(error))
            else:
                task = self.task(state['active'])
                if task['state'] == 'paused':
                    return
                if task['state'] == 'accepted':
                    event(task, 'running', '仿真车开始执行')
                self.advance(state, task, dt)
            self.store_task(task)
            self.store_state(state)

    def advance(self, state, task, dt):
        route = task['route']
        task['distance'] = min(route['length'], task['distance'] + .9*dt)
        if task['distance'] >= route['length']:
            state.update(active=None, station=task['stops'][-1], position=route['points'][-1])
            task['progress'] = 100
            event(task, 'done', '已到达终点')
            return
        task['progress'] = round(100*task['distance']/route['length'], 1)
        remaining = task['distance']
        for a, b, segment in zip(route['points'], route['points'][1:], route['segments']):
            length = segment['length']
            if remaining <= length:
                ratio = remaining/length
                heading = math.atan2(b[1]-a[1], b[0]-a[0])
                if segment['reverse']:
                    heading += math.pi
                state.update(station=None, heading=heading, position=[a[i]+ratio*(b[i]-a[i]) for i in range(2)])
                return
            remaining -= length

    def map_snapshot(self):
        with self.lock:
            state = self.state()
            maps = []
            spatial = {row[0] for row in self.db.execute('SELECT map_id FROM map_layers')}
            for map_id, name, warehouse, draft, version_no, created_at in self.db.execute('''
                SELECT id, name, warehouse, scan_draft, version_no, created_at FROM maps
                LEFT JOIN site_map_metadata ON map_id=id
                WHERE id NOT IN (SELECT id FROM archived_maps) ORDER BY id
            '''):
                item = {'id': map_id, 'name': name, **map_resource_fields(map_id, version_no, created_at)}
                if warehouse:
                    item['warehouse'] = warehouse
                if draft:
                    item['scan_draft'] = True
                if map_id in spatial:
                    item['spatial'] = True
                maps.append(item)
            preview = state.get('preview_map_id', state['map_id'])
            return {'maps': maps, 'preview_map_id': preview if preview is not None else maps[0]['id'] if maps else None}

    def snapshot(self):
        with self.lock:
            state = self.state()
            tasks = [json.loads(row[0]) for row in self.db.execute(
                'SELECT body FROM tasks WHERE id=? OR id IN (SELECT id FROM tasks ORDER BY id DESC LIMIT 200) ORDER BY id DESC',
                (state['active'],))]
            for task in tasks:
                if task['id'] != state['active']:
                    task.pop('route', None)
            return {**self.map_snapshot(), 'sim': state, 'tasks': tasks}
