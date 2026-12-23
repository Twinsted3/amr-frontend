"""CAS path task records and custom task chains, kept in the active console database."""

from datetime import date, datetime
import json
import math
import uuid

from common.telemetry import now
from field.operations import FieldError


TASK_TYPES = {'transport', 'maintenance', 'inspection', 'charging'}
PRIORITIES = {'low', 'medium', 'high'}
OPERATIONS = {'none', 'pickup', 'dropoff'}
TABLES = {'path': 'cas_task_drafts', 'chain': 'cas_task_chains'}
UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'


def _text(value, label, limit, *, required=False):
    if value is None and not required:
        return ''
    if (not isinstance(value, str) or len(value) > limit or '\x00' in value
            or (required and not value.strip())):
        raise FieldError(f'{label}须在 {limit} 字以内' + ('且不能为空' if required else ''), 400)
    return value.strip()


def _choice(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise FieldError(f'{label}无效', 400)
    return value


def _height(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 10 or not math.isfinite(value):
        raise FieldError('高度须在 0 至 10 米之间', 400)
    return value


def _point(value, label):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {'station', 'operation', 'forkHeight'}:
        raise FieldError(f'{label}需要站点、作业和货叉高度字段', 400)
    station = _text(value.get('station'), label, 120, required=True)
    operation = _choice(value.get('operation', 'none'), OPERATIONS, '工位作业')
    height = _height(value.get('forkHeight'))
    if operation == 'none' and height is not None:
        raise FieldError(f'{label}未选货叉作业，不能填写货叉高度', 400)
    return {'station': station, 'operation': operation, 'forkHeight': height}


def _date(value, label):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
    except ValueError as error:
        raise FieldError(f'{label}须为 YYYY-MM-DD', 400) from error
    return parsed.isoformat()


def _chain(body):
    if body.keys() - {'taskName', 'desc', 'steps', 'revision'}:
        raise FieldError('任务链包含未知字段', 400)
    name = _text(body.get('taskName'), '任务链名称', 100, required=True)
    note = _text(body.get('desc'), '备注', 2000)
    raw = body.get('steps')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
        raise FieldError('任务链 JSON 必须是包含 1 至 100 项的数组', 400)
    steps = []
    for number, step in enumerate(raw, start=1):
        allowed = {'source_id', 'id', 'operation', 'fork_mid_height', 'method', 'maxSpeed',
                   'start_height', 'end_height', 'fork_dist'}
        if not isinstance(step, dict) or step.keys() - allowed:
            raise FieldError(f'子任务 {number} 必须为对象且只使用支持的字段', 400)
        entry = {key: _text(step.get(key), f'子任务 {number} 的 {key}', 120, required=True)
                 for key in ('source_id', 'id')}
        for key in ('operation', 'method'):
            if key in step:
                entry[key] = _text(step[key], f'子任务 {number} 的 {key}', 48, required=True)
        for field in ('start_height','fork_mid_height','end_height'):
            if field in step:
                height = _height(step[field])
                if height is None:
                    raise FieldError(f'子任务 {number} 的货叉高度不能为空', 400)
                entry[field] = height
        if 'fork_dist' in step:
            distance=step['fork_dist']
            if type(distance) not in (int,float) or not 0<=distance<=.3:
                raise FieldError(f'子任务 {number} 前移目标必须在 0–0.30 m',400)
            entry['fork_dist']=distance
        if 'maxSpeed' in step:
            speed = step['maxSpeed']
            if type(speed) not in (int, float) or not (0 < speed < math.inf):
                raise FieldError(f'子任务 {number} 的 maxSpeed 必须为有限正数', 400)
            entry['maxSpeed'] = speed
        steps.append(entry)
    return {'taskName': name, 'desc': note, 'steps': steps, 'taskType': 'chain', 'pry': ''}


def _table(kind):
    try:
        return TABLES[kind]
    except (KeyError, TypeError) as error:
        raise FieldError('任务分组无效', 400) from error


class TaskRecords:
    def __init__(self, dispatch):
        self.dispatch = dispatch
        self.lock, self.db = dispatch.lock, dispatch.db
        with self.lock, self.db:
            for table in TABLES.values():
                self.db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL,
                    task_name TEXT NOT NULL, task_type TEXT NOT NULL, priority TEXT NOT NULL,
                    created_at TEXT NOT NULL, created_date TEXT NOT NULL, updated_at TEXT NOT NULL,
                    body TEXT NOT NULL
                )''')

    def _spec(self, body):
        allowed = {'taskName', 'taskType', 'pry', 'desc', 'map_id', 'startPos', 'endPos',
                   'waypoint', 'endPoint', 'isCycle', 'runHeight', 'revision', 'robot'}
        if body.keys() - allowed:
            raise FieldError('草稿包含未知字段', 400)
        name = _text(body.get('taskName'), '任务名称', 100, required=True)
        kind = _choice(body.get('taskType'), TASK_TYPES, '任务类型')
        priority = _choice(body.get('pry', 'medium'), PRIORITIES, '优先级')
        note = _text(body.get('desc'), '备注', 2000)
        source = _point(body.get('startPos'), '起始位置')
        target = _point(body.get('endPos'), '目标位置')
        waypoints = body.get('waypoint', [])
        if not isinstance(waypoints, list) or len(waypoints) > 32:
            raise FieldError('必经点需为数组，最多 32 个', 400)
        waypoints = [_text(stop, '必经点', 120, required=True) for stop in waypoints]
        robot = _text(body.get('robot'), '指定车辆', 64)
        parking = _text(body.get('endPoint'), '停靠点', 120) or None
        height = _height(body.get('runHeight'))
        cycle = body.get('isCycle', False)
        if type(cycle) is not bool:
            raise FieldError('循环执行字段无效', 400)
        map_id = body.get('map_id')
        if map_id is not None and (type(map_id) is not int or not 0 < map_id < 10 ** 18):
            raise FieldError('地图版本编号无效', 400)
        stops = [point['station'] for point in (source, target) if point] + waypoints
        if parking:
            stops.append(parking)
        if map_id is None and stops:
            raise FieldError('填写站点前请先选择地图版本', 400)
        if map_id is not None:
            try:
                known = self.dispatch.map(map_id)['stations']
            except ValueError as error:
                raise FieldError('所选地图不存在或已归档', 400) from error
            missing = next((stop for stop in stops if stop not in known), None)
            if missing:
                raise FieldError(f'站点 {missing} 不在所选地图版本中', 400)
        return {**({'robot': robot} if robot else {}), 'taskName': name, 'taskType': kind, 'pry': priority, 'desc': note, 'map_id': map_id,
                'startPos': source, 'endPos': target, 'waypoint': waypoints, 'endPoint': parking,
                'isCycle': cycle, 'runHeight': height}

    def _get(self, task_id, kind):
        row = self.db.execute(f'SELECT body FROM {_table(kind)} WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise FieldError('任务记录不存在', 404)
        return json.loads(row[0])

    def get(self, task_id, *, kind='path'):
        with self.lock:
            return self._get(task_id, kind)

    def create(self, body, *, kind='path', request_key=None):
        table = _table(kind)
        with self.lock, self.db:
            spec = self._spec(body) if kind == 'path' else _chain(body)
            created = now()
            if request_key:
                prior = self.db.execute(f'SELECT body FROM {table} WHERE id=?', (request_key,)).fetchone()
                if prior:
                    saved = json.loads(prior[0])
                    if saved['state']!='draft' or saved['revision']!=1 or not all(saved.get(k)==v for k,v in spec.items()) or saved.get('robot')!=spec.get('robot'):
                        raise FieldError('原提交已保存，内容发生变化，请刷新后按原编号核对')
                    return saved
            record = {**spec, 'id': request_key or str(uuid.uuid4()), 'revision': 1, 'state': 'draft',
                      'created_at': created, 'updated_at': created}
            local_date = datetime.fromisoformat(created).astimezone().date().isoformat()
            self.db.execute(f'INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                            (record['id'], 1, 'draft', spec['taskName'], spec['taskType'], spec['pry'],
                             created, local_date, created, json.dumps(record, ensure_ascii=False)))
            return record

    def change(self, task_id, body, *, archive=False, kind='path'):
        table = _table(kind)
        with self.lock, self.db:
            previous = self._get(task_id, kind)
            if previous['state'] != 'draft':
                raise FieldError('此草稿已归档')
            if type(body.get('revision')) is not int or body['revision'] != previous['revision']:
                raise FieldError('草稿已有更新，请刷新后重试')
            if archive and body.keys() != {'revision'}:
                raise FieldError('归档请求只接受草稿版本', 400)
            spec = {} if archive else (self._spec(body) if kind == 'path' else _chain(body))
            if kind=='path' and not archive and 'robot' not in spec:
                previous.pop('robot', None)
            record = {**previous, **spec, 'revision': previous['revision'] + 1, 'updated_at': now(),
                      'state': 'archived' if archive else 'draft'}
            self.db.execute(f'''UPDATE {table} SET revision=?, state=?, task_name=?, task_type=?,
                            priority=?, updated_at=?, body=? WHERE id=?''',
                            (record['revision'], record['state'], record['taskName'], record['taskType'],
                             record['pry'], record['updated_at'], json.dumps(record, ensure_ascii=False), task_id))
            return record

    def listing(self, query, *, kind='path'):
        table = _table(kind)
        try:
            page, size = int(query.get('page', '1')), int(query.get('size', '15'))
            if not 1 <= page <= 1_000_000 or not 1 <= size <= 50:
                raise ValueError
        except ValueError as error:
            raise FieldError('分页参数无效，每页最多 50 条', 400) from error
        clauses, params = [], []
        for key, column, choices in (('type', 'task_type', TASK_TYPES), ('priority', 'priority', PRIORITIES),
                                     ('state', 'state', {'draft', 'archived'})):
            if query.get(key):
                clauses.append(f'{column} = ?')
                params.append(_choice(query[key], choices, key))
        if query.get('from') and query.get('to') and query['from'] > query['to']:
            raise FieldError('结束日期应在开始日期之后', 400)
        for key, operator in (('from', '>='), ('to', '<=')):
            if query.get(key):
                clauses.append(f'created_date {operator} ?')
                params.append(_date(query[key], '创建日期'))
        term = _text(query.get('search'), '搜索词', 120).lower()
        if term:
            clauses.append('(instr(lower(task_name), ?) > 0 OR instr(id, ?) > 0 OR instr(task_type, ?) > 0)')
            shown_types = {'物料搬运': 'transport', '设备维护': 'maintenance', '安全检查': 'inspection', '充电任务': 'charging'}
            params.extend((term, term, shown_types.get(term, term)))
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with self.lock:
            total = self.db.execute(f'SELECT COUNT(*) FROM {table}' + where, params).fetchone()[0]
            rows = self.db.execute(f'SELECT body FROM {table}' + where +
                                   ' ORDER BY updated_at DESC, rowid DESC LIMIT ? OFFSET ?',
                                   (*params, size, (page - 1) * size)).fetchall()
            return {'items': [json.loads(row[0]) for row in rows], 'total': total, 'page': page, 'size': size}
