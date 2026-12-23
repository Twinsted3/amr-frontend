"""CAS validates the same authoritative station types on save, CSV preview and dispatch."""
import csv
from collections import Counter
import io
import re

from field.robokit_evidence import require


CSV_HEADER = ['单号', '任务类型', '车辆', '取货点', '目标点', '停靠点', '优先级', '待命秒数']
TYPES = {'搬运': 'transport', '返程': 'return', '充电': 'charge', '待命': 'standby', '到站': 'move'}
LEVELS = {'高': 100, '中': 0, '低': -100, '': 0}


def parse_row(cells):
    require(len(cells) == len(CSV_HEADER), '请使用模板中的 8 列')
    key, kind, name, pickup, target, stop, level, seconds = [x.strip() for x in cells]
    require(key and target, '单号和目标点不能为空')
    require(kind in TYPES, '类型可选搬运、返程、充电、待命、到站')
    require(level in LEVELS, '优先级可填高、中、低')
    require((kind == '搬运') == bool(pickup), '仅搬运须填取货点')
    require(not stop or kind in ('搬运', '充电'), '仅搬运和充电可填停靠点')
    require(not seconds or kind == '待命' and re.fullmatch(r'[0-9]{1,5}', seconds), '仅待命可填 0–86400 整秒')
    order = dict(id=key, type=TYPES[kind], target=target, priority=LEVELS[level])
    if name:
        order['robot'] = name
    if pickup:
        order['pickup'] = pickup
    if stop:
        order['exit'] = stop
    if seconds:
        order['wait_s'] = int(seconds)
    return order


class OrderIntake:
    def preview_csv(self, body):
        require(
            set(body) == {'map_id', 'text'}
            and isinstance(body['text'], str)
            and len(body['text'].encode('utf8')) <= 262144,
            '请选择不超过 256 KiB 的 UTF-8 CSV',
        )
        with self.lock, self.dispatch.lock:
            require(body['map_id'] == self.mid and self.mid and not self.pending, '图版有变，请重新预览')
            try:
                reader = csv.reader(io.StringIO(body['text'].lstrip('\ufeff'), newline=''), strict=True)
                require(next(reader, []) == CSV_HEADER, '表头不符，请先下载模板')
                rows = [(reader.line_num, row) for row in reader if any(c.strip() for c in row)]
            except csv.Error as exc:
                raise ValueError(f'第 {reader.line_num} 行 CSV 格式错误') from exc
            require(1 <= len(rows) <= 100, '文件须有 1–100 行业务数据')
            counts = Counter(row[0].strip() for _, row in rows)
            results = []
            prepared = []
            for line, cells in rows:
                key = cells[0].strip()
                row = dict(line=line, id=key, status='invalid', fields=(cells + [''] * 5)[:5])
                try:
                    order = parse_row(cells)
                    require(counts[key] == 1, '文件内编号重复，请保留唯一一行')
                    existing = self.db.execute('SELECT 1 FROM rk_jobs WHERE id=?', (key,)).fetchone()
                    self.submit([order], self.mid, 0, preview=True, prepared=prepared)
                    row.update(
                        order=order,
                        status='existing' if existing else 'ready',
                        message='同号同内容已登记，跳过' if existing else '可提交',
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    row['message'] = str(exc)
                results.append(row)
            return dict(rows=results, map_id=self.mid)

    def validate_record(self, record):
        mid = record.get('map_id')
        robot = record.get('robot')
        require(not robot or robot in self.roster, '请选择已登记车辆或自动选车')
        if not mid:
            return
        doc = self.doc if mid == self.mid else self.dispatch.map(mid, raw=True)
        kinds = {p['instanceName']: p['className'] for p in doc.get('advancedPointList', [])}
        kind = record['taskType']
        a, b, out = record['startPos'], record['endPos'], record['endPoint']
        for point, label, role in ((a, '起始位置', 'pickup'), (b, '目标位置', 'dropoff')):
            if not point:
                continue
            s = point['station']
            if kind == 'transport':
                require(
                    kinds.get(s) == 'ActionPoint' and point['operation'] in ('none', role),
                    f'{label} {s} 必须是匹配的取卸作业位 AP',
                )
            elif kind == 'charging':
                require(
                    point is b and point['operation'] == 'none' and kinds.get(s) == 'ChargePoint',
                    '充电只填写目标充电位 CP',
                )
            else:
                require(
                    point['operation'] == 'none' and kinds.get(s) == 'LocationMark',
                    f'{label}须为普通站 LM，不允许货叉动作',
                )
        require(not out or kinds.get(out) == 'LocationMark', '停靠点只允许可停车的普通站 LM')
        require(all(kinds.get(v) == 'LocationMark' for v in record['waypoint']), '必经点只能选择普通站 LM')
        if a and b:
            require(a['station'] != b['station'], '请指定不同的取货和卸货工位')
        if self.cfg.get('zoning') and mid == self.mid:
            nodes = [p['station'] for p in (a, b) if p] + record['waypoint'] + ([out] if out else [])
            if nodes:
                policy = self.cfg['zoning']
                require(
                    len({policy['stations'][n][0] for n in nodes}) == 1
                    and (not robot or all(self.workshop_match(robot, n) for n in nodes)),
                    '车辆、起终点和途经站的分区或车位不匹配',
                )
            require(not out or self.workshop_role(out) in ('wait', 'home', 'store'), '请选允许停靠的位置或留空')

    def ordinary_parking(self, spec, jobs):
        places = {
            p['instanceName'] for p in self.doc['advancedPointList'] if p['className'] == 'LocationMark'
        }
        work = {p['instanceName'] for p in self.doc['advancedPointList'] if p['className'] == 'ActionPoint'}
        exclude = {j['spec'].get('exit', j['spec']['target']) for j in jobs}
        exclude.update(u.observe().get('current_station') for u in self.units.values())
        exclude.update(a for a, b in self.roads().edges if b in work)
        choices = []
        for s in places - exclude:
            if sum(node in places for node in self.roads().outgoing[s]) != 1:
                continue
            try:
                choices.append((self.path(spec['target'], s)[2], s))
            except ValueError:
                pass
        require(choices, '无可用的同图独立停车位，请指定合法停靠点')
        return min(choices)[1]
