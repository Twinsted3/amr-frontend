"""Additional local 3D capabilities from map format and realtime scanning appendices."""
import io
import json
import math
import re
import struct
import zipfile
import zlib

from field.robokit_evidence import require, scan_state
from field.robokit_scanlog import fields, interpret
from field.robokit_tcp import parse_json, MAP_LIMIT

ARCHIVE = {'info.json', '0.smap', '0.3dsmap'}
RAW_INDEX = re.compile(r'robokit_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.(0|[1-9]\d{0,7})\.zip')


def entries(raw, expected=None):
    """Never extract untrusted paths. Bound both on-wire and decoded data."""
    require(
        isinstance(raw, bytes) and 0 < len(raw) <= MAP_LIMIT and raw.startswith(b'PK\x03\x04'),
        '3D 数据包格式或大小无效',
    )
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            items = archive.infolist()
            if expected:
                require(
                    len(items) == len(expected) and {i.filename for i in items} == expected, '3D 地图包须含三个根目录文件'
                )
            else:
                require(
                    len(items) == 1 and re.fullmatch(r'[A-Za-z0-9._-]{1,120}\.rawmap', items[0].filename),
                    '压缩记录须为单个根目录 rawmap 文件',
                )
            require(sum(i.file_size for i in items) <= 32_000_000, '3D 数据包展开后过大')
            result = {}
            for item in items:
                require(
                    not item.flag_bits & 1
                    and item.filename == item.orig_filename
                    and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    and 0 < item.file_size <= MAP_LIMIT,
                    '压缩数据加密、过大或类型不支持',
                )
                with archive.open(item) as member:
                    value = member.read(MAP_LIMIT + 1)
                    require(len(value) == item.file_size, '压缩文件长度不一致')
                    result[item.filename] = value
            return result
    except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, struct.error, NotImplementedError) as exc:
        raise ValueError('3D 压缩数据损坏') from exc


def decode_spatial(blob):
    files = entries(blob, ARCHIVE)
    info = parse_json(files['info.json'])
    doc = parse_json(files['0.smap'])
    require(
        isinstance(info, dict)
        and isinstance(info.get('zipName'), str)
        and re.fullmatch(r'[\w.-]{1,128}', info['zipName']),
        '3D 元信息无效',
    )
    require(
        isinstance(doc, dict)
        and isinstance(doc.get('header'), dict)
        and isinstance(doc['header'].get('mapName'), str)
        and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', doc['header']['mapName']),
        '3D 地图缺少可用的 2D 导航层',
    )
    name = doc['header']['mapName']
    points = 0
    features = False
    header = None
    for number, typ, value, _ in fields(files['0.3dsmap']):
        if number == 2:
            require(header is None and typ == 2 and len(value) <= 65536, '3D 地图头重复或损坏')
            header = {}
            for k, t, p, _ in fields(value):
                if k in (1, 2):
                    require(k not in header and t == 2, '3D 类型或图名重复')
                    header[k] = bytes(p).decode('utf8')
        elif number == 3:
            require(typ == 2, '3D 点格式无效')
            for k, t, p, _ in fields(value):
                if k in (1, 2, 3):
                    require(t == 1 and math.isfinite(struct.unpack('<d', p)[0]), '3D 点坐标无效')
            points += 1
        elif number == 4:
            require(typ == 2 and value, '空特征地图')
            for _ in fields(value):
                features = True
    require(
        header and header.get(1) == '3D-Map' and header.get(2) == name and (features or points),
        '3D 图名、类型或内容与导航层不一致',
    )
    return doc, dict(zip_name=info['zipName'], points=points, feature_map=features, size=len(blob))


def block(number, payload):
    length = len(payload)
    data = bytearray((number * 8 + 2,))
    while length >= 128:
        data.append((length & 127) | 128)
        length >>= 7
    data.append(length)
    return bytes(data) + payload


def revise(blob, original, document):
    """Copy the full layer, rewriting only the redundant map name during versioning."""
    current, _ = decode_spatial(blob)
    require(current == original, '原 3D 文件与数据库导航层不符')
    name = document['header']['mapName']
    files = entries(blob, ARCHIVE)
    parts = []
    for k, _, value, raw in fields(files['0.3dsmap']):
        if k == 2:
            header = b''.join(
                block(2, name.encode()) if n == 2 else bytes(field) for n, _, _, field in fields(value)
            )
            parts.append(block(2, header))
        else:
            parts.append(bytes(raw))
    files['0.3dsmap'] = b''.join(parts)
    files['0.smap'] = json.dumps(document, ensure_ascii=False, allow_nan=False).encode()
    info = parse_json(files['info.json'])
    if info['zipName'] == original['header']['mapName']:
        info['zipName'] = name
        files['info.json'] = json.dumps(info, ensure_ascii=False, allow_nan=False).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as archive:
        for file, value in files.items():
            archive.writestr(file, value)
    updated = buf.getvalue()
    decode_spatial(updated)
    return updated


class SpatialMaps:
    revise_spatial = staticmethod(revise)

    def supports_spatial(self, u):
        return self.supports('spatial_maps', u.name) and 'localization' in u.caps.interfaces

    def import_spatial(self, blob):
        require(
            self.writable and any(self.supports_spatial(u) for u in self.units.values()), '未配置 3D 地图与合并上传能力'
        )
        doc, metadata = decode_spatial(blob)
        with self.lock:
            result = self.dispatch.add_map(
                doc, allow_empty=True, warehouse=self.cfg['warehouse'], spatial=blob
            )
            self.event('*', 'spatial-import', dict(id=result['id'], **metadata))
            return dict(result, spatial=metadata)

    def raw_download(self, ticket, index):
        with self.dispatch.lock:
            row = self.db.execute(
                'SELECT name,archive FROM rk_raw_scans WHERE scan=? AND idx=?', (ticket, index)
            ).fetchone()
            require(row, '未取得此扫描文件')
            return row[0], row[1]

    def collect_raw(self, u, body):
        scan = self.scan
        require(
            self.writable
            and self.supports_spatial(u)
            and u.row.get('raw_index_reply')
            and scan.get('ticket') == body.get('ticket')
            and scan.get('vehicle') == u.name
            and scan.get('mode') == 4
            and scan['state'] in ('scanning', 'building'),
            '请核实实时 3D 扫描会话和文件读取权限',
        )
        u.guard(permit=False)
        if scan['state'] == 'scanning':
            require(scan_state(u.wire.call(1100, dict(keys=['slam_status']))) == 4, '未确认实时 3D 扫图')
        first = scan.get('next', 0)
        require(first < 256, '本次扫描文件计数达到上限')
        response = u.wire.call(1780, dict(index=first))
        require(isinstance(response, dict), '3D 文件索引未返回对象')
        names = response.get('list')
        require(isinstance(names, list) and len(names) <= 256 - first, '文件清单异常')
        checked = []
        for i, name in enumerate(names, first):
            match = RAW_INDEX.fullmatch(name) if isinstance(name, str) else None
            require(
                match
                and int(match[1]) == i
                and (not scan.get('prefix') or name.split('.')[0] == scan['prefix']),
                '3D 文件名、批次或索引异常',
            )
            checked.append((i, name))
        require(len({name.split('.')[0] for _, name in checked}) <= 1, '同一清单出现多个扫描批次')
        results = []
        for i, name in checked[:4]:
            blob = u.wire.call(1800, dict(type='users', file_path=name))
            summary = interpret(next(iter(entries(blob).values())), limit=MAP_LIMIT)
            require(summary['points3d'] or summary['raw_bytes'], '未核实 3D 日志内容')
            require(u.owned(u.wire.call(1060)), '扫描期间失去控制权')
            updated = dict(scan, next=i + 1, prefix=name.split('.')[0])
            with self.dispatch.lock, self.db:
                self.db.execute(
                    'INSERT INTO rk_raw_scans(scan,idx,vehicle,name,archive) VALUES(?,?,?,?,?)',
                    (scan['ticket'], i, u.name, name, blob),
                )
                state = self.dispatch.state()
                state['rk_scan'] = updated
                self.dispatch.store_state(state)
            self.scan = scan = updated
            results.append(dict(index=i, name=name, **summary))
        self.event(u.name, 'scan-files', dict(next=scan.get('next', 0), received=len(results)))
        return dict(
            ticket=scan['ticket'],
            next=scan.get('next', 0),
            files=results,
            detail='本次核实 ' + str(len(results)) + ' 个 3D 扫描文件',
        )
