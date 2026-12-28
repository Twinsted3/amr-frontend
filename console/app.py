"""Run the laptop console using Python's standard library."""

import argparse
from contextlib import closing
import sys
import errno
import json
import os
from http import HTTPStatus
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from urllib.parse import parse_qs, quote, urlsplit
import webbrowser

from common.dispatch import Dispatch
from common.maps import export_name
from common.telemetry import Telemetry, invalid_constant
from common.views import DIST, NOT_FOUND, find_page, render_page, web_asset
from field.execution import RosEndpoints, ros_namespace
from field.operations import FieldError, TASK_ID, offline_state
from field.task_records import TaskRecords, UUID


ROOT = Path(__file__).resolve().parent
MAX_BODY = 12_000_000
MAX_REPLAY = 32_000_000
MAP_CAPABILITIES = {'archive': True, 'versioned_save': True}
PORTS = {'field': 8081, 'sim': 8082}
DB_IDS = {'rk-loopback':0x414D520D, 'rk-field':0x414D520E, 'field': 0x414D5201, 'sim': 0x414D5202, 'lightweight': 0x414D5203,
          'field-fixture': 0x414D5204, 'field-gazebo': 0x414D5205, 'field-shadow': 0x414D5206,
          'field-site': 0x414D5207, 'sim-jog': 0x414D5208, 'field-candidate': 0x414D5209,
          'candidate-ledger': 0x414D520A, 'robokit-lab': 0x414D520B, 'robokit-pair': 0x414D520C}
FIELD_DOMAINS = {'fixture': '68', 'gazebo': '69'}
TASK_RECORDS_PATH = '/api/field/task-records'
TASK_RECORD_PATH = re.compile(rf'{TASK_RECORDS_PATH}/({UUID})(/archive)?')
CAS_TASK = re.compile(rf'/api/task-management/(path|chain)(?:/({UUID})(/delete)?)?')
DEBUG_CONTROL = re.compile(r'/api/vehicles/([1-9][0-9]{0,17})/debug-control')


def claim_database(path, mode):
    """Claim only an empty store or one already owned by this deployment."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA application_id').fetchone()[0]
        if current == DB_IDS[mode]:
            return
        if current or db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
            raise ValueError('数据库属于其他部署或旧版混合控制台，请使用独立数据库')
        db.execute(f'PRAGMA application_id = {DB_IDS[mode]}')


def simulation_route(path):
    return (path == '/api/fleet' or path.startswith('/api/fleet/')
            or path == '/api/telemetry/source')


def task_filters(query):
    try:
        values = parse_qs(query, keep_blank_values=True, max_num_fields=12)
    except ValueError as error:
        raise FieldError('查询参数过多', 400) from error
    if any(len(items) != 1 for items in values.values()):
        raise FieldError('查询参数不能重复', 400)
    return {key: items[0] for key, items in values.items()}


def open_replay(path):
    with path.open('rb') as source:
        data = source.read(MAX_REPLAY + 1)
    if len(data) > MAX_REPLAY:
        raise ValueError('联测回放文件超过 32 MB')
    document = json.loads(data, parse_constant=invalid_constant)
    if (not isinstance(document, dict) or type(document.get('schema_version')) is not int
            or document['schema_version'] != 1 or document.get('source') != 'LIGHTWEIGHT_BENCHMARK'
            or not isinstance(document.get('frames'), list) or not document['frames']):
        raise ValueError('联测回放文件缺少支持的版本或有效时间帧')
    return data


class ConsoleServer(ThreadingHTTPServer):
    # Browsers request multiple scripts and styles in parallel with live
    # status queries. Keep the loopback listen queue above the default five.
    request_queue_size = 64
    # Windows can otherwise allow multiple Python processes on the same address.
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if args and '" 2' in (fmt % args):
            return
        super().log_message(fmt, *args)

    def allowed(self):
        port = self.server.server_port
        hosts = (f'127.0.0.1:{port}', f'localhost:{port}')
        origin = self.headers.get('Origin')
        return self.headers.get('Host') in hosts and (not origin or origin in tuple(f'http://{host}' for host in hosts))

    def reply(self, data, status=200, media='application/json; charset=utf-8', attachment=None, embedded=False):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', media)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        ancestors = "'self'" if embedded else "'none'"
        self.send_header('Content-Security-Policy',
                         f"default-src 'self'; frame-ancestors {ancestors}; style-src 'self'; img-src 'self' data:")
        if attachment:
            self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{quote(attachment)}")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Page navigation can close a polling request before its response.
            pass

    def do_GET(self):
        if not self.allowed():
            self.reply({'error': '请通过本机地址访问'}, 403)
            return
        url = urlsplit(self.path)
        path = url.path
        dispatch = self.server.dispatch
        try:
            if self.server.fleet is None and simulation_route(path):
                self.reply({'error': '接口不存在'}, 404)
                return
            if path == '/api/field/scan.png' and getattr(self.server,'rk',False):
                self.reply(self.server.field_operations.preview(task_filters(url.query).get('vehicle')),media='image/png')
                return
            if path == '/api/field/fleet' and (getattr(self.server, 'rk', False) or getattr(self.server, 'robokit_pair', False)):
                self.reply(self.server.field_operations.snapshot())
                return
            if path == '/api/field/fleet' and getattr(self.server, 'candidate', None):
                self.reply(self.server.candidate.snapshot())
                return
            cas_task = CAS_TASK.fullmatch(path)
            if cas_task and not cas_task[3]:
                records = self.server.task_records
                result = (records.get(cas_task[2], kind=cas_task[1]) if cas_task[2]
                          else records.listing(task_filters(url.query), kind=cas_task[1]))
                if getattr(self.server,'rk',False):
                    with dispatch.lock:
                        for record in result.get('items',[result]):
                            row=dispatch.db.execute('SELECT state FROM rk_jobs WHERE id=?',(record['id'],)).fetchone()
                            if row:
                                record['state']=row[0]
                                record['submitted']=True
                self.reply(result)
                return
            if self.server.mode == 'field':
                record = TASK_RECORD_PATH.fullmatch(path)
                if path == TASK_RECORDS_PATH:
                    self.reply(self.server.task_records.listing(task_filters(url.query)))
                    return
                if record and not record[2]:
                    self.reply(self.server.task_records.get(record[1]))
                    return
            field = getattr(self.server, 'field_operations', None)
            if path == '/api/field/state' and self.server.mode == 'field':
                self.reply(field.snapshot() if field else offline_state())
                return
            if path == '/api/state':
                state = {**dispatch.map_snapshot(), 'map_capabilities': MAP_CAPABILITIES,
                         'vehicles': self.server.vehicles.snapshot()}
                if getattr(self.server.fleet, 'lightweight', False):
                    with self.server.fleet.lock:
                        state['running_map_id'] = self.server.fleet.map_id
                    state['map_application'] = True
                elif self.server.fleet and self.server.fleet.address:
                    runtime = self.server.fleet.snapshot()
                    state['map_application'] = runtime.get('map_application', False)
                    with dispatch.lock:
                        stored = dispatch.state()
                    if runtime.get('map_version') and runtime['map_version'] == stored.get('gazebo_map_version'):
                        state['running_map_id'] = stored.get('gazebo_map_id')
                if self.server.mode == 'field':
                    field_state = field.map_state() if field else offline_state()
                    if getattr(self.server, 'rk', False):
                        with field.lock:
                            state['vehicles'] = field.vehicles()
                            state['rk'] = True
                            state['rk_roster'] = field.roster_view()
                            state['rk_deployment'] = field.deployment_view()
                            state['rk_writable'] = field.writable and not field.error
                            state['rk_add'] = bool(state['rk_writable'] and not field.mid and not field.pending and
                                                   not field.scope and (field.lab or not field.motion))
                    if getattr(self.server, 'robokit_lab', False):
                        state['vehicles'] = field.vehicles()
                        state['robokit_lab'] = True
                    state['field_map_application'] = field_state['map_status']
                    state['active_map_id'] = state['running_map_id'] = field_state['active_map_id']
                    state['active_warehouse'] = field_state.get('active_warehouse')
                if self.server.telemetry:
                    state['telemetry'] = self.server.telemetry.snapshot()
                self.reply(state)
                return
            if path=='/api/field/events' and getattr(self.server,'rk',False):
                self.reply({'events':field.events()})
                return
            if path=='/api/field/fleet/history' and getattr(self.server,'rk',False):
                self.reply(field.history(parse_qs(url.query,keep_blank_values=True,max_num_fields=4)))
                return
            if path=='/api/field/fleet/traffic' and getattr(self.server,'rk',False):
                self.reply(field.traffic_history())
                return
            scan_file = re.fullmatch(r'/api/field/scan-files/([a-f0-9]{32})/(\d{1,3})',path)
            if scan_file and getattr(self.server,'rk',False):
                name,data=field.raw_download(scan_file[1],int(scan_file[2]))
                self.reply(data,media='application/zip',attachment=name)
                return
            if path == '/api/health':
                self.reply({'ready': True, 'pid': os.getpid(), 'mode': self.server.mode,
                            'map_capabilities': MAP_CAPABILITIES, **(field.health() if getattr(self.server,'rk',False) else {})})
                return
            debug = DEBUG_CONTROL.fullmatch(path)
            if debug and (self.server.mode == 'field' or getattr(self.server, 'sim_manual', False)):
                status, result = self.server.vehicles.debug_control(int(debug[1]), {'operation': 'status'})
                self.reply(result, status)
                return
            if path == '/api/fleet/state':
                self.reply(self.server.fleet.snapshot())
                return
            if path == '/api/fleet/replay':
                replay = getattr(self.server, 'fleet_replay', None)
                if replay is None:
                    self.reply({'error': '当前控制台尚未载入联测回放文件'}, 404)
                else:
                    self.reply(replay)
                return
            if path == '/api/fleet/scenario' and getattr(self.server.fleet, 'lightweight', False):
                if self.server.fleet.batches:
                    self.reply({'batches': self.server.fleet.batches})
                else:
                    self.reply({'error': '当前未启用百台联测场景'}, 404)
                return
            if path == '/api/fleet/config':
                self.reply(self.server.fleet.config())
                return
            if path == '/api/fleet/map':
                try:
                    self.reply(self.server.fleet.map())
                except (OSError, HTTPException, ValueError, RecursionError):
                    self.reply({'error': '暂时无法读取仿真地图'}, 503)
                return
            match = re.fullmatch(r'/api/maps/(\d+)(/file)?', path)
            if match:
                with dispatch.lock:
                    value = dispatch.map(int(match[1]), raw=bool(match[2]))
                    archive = dispatch.map_archive(int(match[1])) if match[2] else None
                name = export_name(value['header']['mapName']) if match[2] else None
                if archive is None:
                    self.reply(value, attachment=name)
                else:
                    self.reply(archive,media='application/octet-stream',attachment=name)
                return
            editor_map = re.fullmatch(r'/api/maps/([1-9][0-9]{0,17})/edit', path)
            if editor_map:
                with dispatch.lock:
                    map_id = int(editor_map[1])
                    document = dispatch.map(map_id, raw=True)
                    metadata = dispatch.map_metadata(map_id)
                fleet = self.server.fleet
                runtime = fleet.snapshot() if fleet and fleet.address else {}
                can_use = not (fleet and fleet.address) or runtime.get('map_application', False)
                if self.server.mode == 'sim' and fleet:
                    from sim.editor_layers import reference_layer
                    references = reference_layer(fleet, dispatch, map_id, document, runtime)
                    if references:
                        metadata['warehouse_obstacles'] = references
                self.reply({'map': document, 'map_path': document['header']['mapName'], **metadata,
                            'versioned_save': True, 'can_use': can_use})
                return
            editor_assets = {'index.html': 'text/html', 'app.js': 'application/javascript', 'style.css': 'text/css'}
            if path.startswith('/smap-editor/') and path.removeprefix('/smap-editor/') in editor_assets:
                name = path.removeprefix('/smap-editor/')
                content = (DIST/'smap-editor'/name).read_text(encoding='utf-8')
                if name == 'index.html':
                    if self.server.mode == 'field' or getattr(self.server.fleet, 'lightweight', False):
                        content = content.replace('Gazebo 世界坐标', '地图坐标').replace('Gazebo 实体', '地图实体')
                    if self.server.mode == 'field':
                        content = content.replace('保存并使用', '保存并设为预览')
                    elif getattr(self.server.fleet, 'lightweight', False):
                        content = content.replace('保存并使用', '保存并应用')
                self.reply(content.encode(), media=editor_assets[name]+'; charset=utf-8', embedded=True)
                return
            asset = web_asset(self.server.mode, path)
            if asset:
                file, media = asset
                self.reply(file.read_bytes(), media=media+'; charset=utf-8')
                return
            if path.startswith('/api/'):
                self.reply({'error': '接口不存在'}, 404)
                return
            page, record_id = find_page('/' if path == '/index.html' else path.rstrip('/') or '/', self.server.mode)
            if getattr(self.server, 'rk', False):
                if page[0] == 'field-tasks' or path == '/tasks/fleet':
                    page = ('rk-console', 'tasks', '任务管理', 'RoboKit · '+field.cfg['warehouse'])
                elif page[0] == 'maps':
                    page = ('maps','maps','地图管理','管理 SMAP 版本、浏览器预览及 RoboKit 车队载图。')
                elif page[0] == 'field-ros-debug':
                    page, record_id = find_page('/vehicles', self.server.mode)
            if getattr(self.server, 'robokit_lab', False):
                if getattr(self.server, 'robokit_pair', False) and (path == '/tasks/fleet' or page[0] in (
                        'cas-tasks', 'field-tasks', 'vehicles', 'field-ros-debug', 'vehicle-debug')):
                    page = ('robokit-pair', 'vehicles' if path.startswith('/vehicles') else 'tasks',
                            '双车调度', '本机 TCP 模拟车 · M–N 双向共享通道')
                    record_id = None
                elif page[0] in ('cas-tasks', 'field-tasks'):
                    page = ('field-tasks', 'tasks', '单车任务', '本机 TCP 模拟车 · 独占预装路网')
                elif page[0] in ('vehicles', 'field-ros-debug', 'vehicle-debug'):
                    page = ('field-ros-debug', 'vehicles', '模拟车状态', '本机 TCP · 仅本次隔离联测')
                elif page[0] in ('maps', 'editor', 'map-detail'):
                    page = ('overview', 'maps', '预装地图', '本机模拟环境只读路网')
            if path == '/tasks/fleet' and getattr(self.server, 'candidate', None):
                page = ('candidate-fleet', 'tasks', '车队任务', '本机 ROS 2 虚拟车端联测')
            try:
                configured = getattr(self.server, 'rk', False)
                if configured and page[0] in ('vehicles','vehicle-debug') and record_id is not None:
                    with field.lock:
                        if not any(i == record_id and name in field.roster
                                   for i, name in enumerate(field.catalog, 1)):
                            raise ValueError('车辆未登记')
                with dispatch.lock:
                    if page[0] == 'map-detail':
                        dispatch.map(record_id)
                    elif not configured and page[0] in ('vehicles', 'vehicle-debug') and record_id is not None:
                        if not self.server.vehicles.exists(record_id):
                            raise ValueError('车辆未登记')
            except ValueError:
                page, record_id = NOT_FOUND, None
            self.reply(render_page(page, record_id, self.server.mode, rk_config=configured, rk_field=getattr(self.server,'rk',False) and not field.simulated,
                                   robokit=getattr(self.server, 'robokit_lab', False) or (getattr(self.server,'rk',False) and field.simulated),
                                   lightweight=getattr(self.server.fleet, 'lightweight', False)),
                       404 if page == NOT_FOUND else 200, 'text/html; charset=utf-8')
        except FieldError as error:
            self.reply({'error': str(error)}, error.status)
        except ValueError as error:
            self.reply({'error': str(error)}, 404)

    def do_POST(self):
        received_ns = time.perf_counter_ns()
        if not self.allowed():
            self.reply({'error': '请通过本机地址访问'}, 403)
            return
        if urlsplit(self.path).path=='/api/field/maps/spatial' and getattr(self.server,'rk',False):
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if (self.headers.get_content_type()!='application/octet-stream' or self.headers.get('Transfer-Encoding')
                        or not 0<length<=16_000_000):
                    raise ValueError('3D 地图须为不超过 16 MB 的完整 SMAP 压缩文件')
                self.connection.settimeout(10)
                data=self.rfile.read(length)
                if len(data)!=length:
                    raise ValueError('3D 地图接收不完整')
                self.reply(self.server.field_operations.import_spatial(data))
            except (ValueError,TypeError,KeyError,RecursionError,OverflowError,OSError,sqlite3.Error) as exc:
                if isinstance(exc,sqlite3.Error):
                    self.server.field_operations.error='运行库异常，停止派单'
                self.reply({'error':str(exc)},409)
            return
        if self.headers.get_content_type() != 'application/json':
            self.reply({'error': '请使用 JSON 请求'}, 415)
            return
        path = urlsplit(self.path).path
        dispatch = self.server.dispatch
        try:
            if self.server.fleet is None and simulation_route(path):
                self.reply({'error': '接口不存在'}, 404)
                return
            debug = DEBUG_CONTROL.fullmatch(path)
            if debug and self.server.mode != 'field' and not getattr(self.server, 'sim_manual', False):
                # A close with an unread request body can reset the connection on Windows.
                # Discard only a bounded body; never parse or forward this disabled command.
                self.close_connection = True
                length = self.headers.get('Content-Length', '')
                if length.isascii() and length.isdigit() and len(length) <= 4 and 0 < int(length) <= 2048:
                    self.connection.settimeout(0.5)
                    try:
                        self.rfile.read(int(length))
                    except OSError:
                        pass
                self.reply({'error': '接口不存在'}, 404)
                return
            size = int(self.headers.get('Content-Length', '0'))
            if debug and not 0 < size <= 2048:
                raise ValueError('调试控制请求大小无效')
            if not 0 < size <= MAX_BODY:
                raise ValueError('请求为空或文件超过 12 MB')
            self.connection.settimeout(0.5 if debug else 10)
            payload = self.rfile.read(size)
            if debug and len(payload) != size:
                raise ValueError('调试控制请求不完整')
            if getattr(self.server, 'rk', False):
                from field.robokit_tcp import parse_json

                if len(payload) != size:
                    raise ValueError('请求正文不完整')
                # Match the strict vehicle JSON rules before using authorization or device fields.
                body = parse_json(payload.removeprefix(b'\xef\xbb\xbf'))
            else:
                body = json.loads(payload.decode('utf-8-sig'), parse_constant=invalid_constant)
            if not isinstance(body, dict):
                raise ValueError('请求必须是 JSON 对象')
            if getattr(self.server,'rk',False):
                rk = self.server.field_operations
                try:
                    if path == '/api/field/preview-csv':
                        self.reply(rk.preview_csv(body))
                        return
                    if path == '/api/field/execute-record':
                        self.reply(rk.execute_record(self.server.task_records,body,received_ns))
                        return
                    if CAS_TASK.fullmatch(path):
                        match=CAS_TASK.fullmatch(path)
                        records=self.server.task_records
                        with rk.lock,dispatch.lock:
                            token = body.pop('client_id', None) if not match[2] else None
                            if token is not None:
                                if not isinstance(token,str) or not re.fullmatch(UUID,token):
                                    raise FieldError('提交编号格式无效')
                                if dispatch.db.execute('SELECT 1 FROM rk_jobs WHERE id=?',(token,)).fetchone():
                                    raise FieldError('该编号已提交，请刷新核实原单')
                            if match[1]=='path' and not match[3]:
                                rk.validate_record(records._spec(body))
                            if match[2]:
                                if dispatch.db.execute('SELECT 1 FROM rk_jobs WHERE id=?',(match[2],)).fetchone():
                                    raise FieldError('任务已提交，原记录不可更改')
                                item=records.change(match[2],body,archive=bool(match[3]),kind=match[1])
                            else:
                                item=records.create(body,kind=match[1],request_key=token)
                            if match[1]=='chain':
                                rk.persist(**{'chain_'+item['id']:[item['revision'],rk.mid]})
                        self.reply(item)
                        return
                    if path == '/api/field/reviewed-maps':
                        self.reply(rk.reload_maps(body))
                        return
                    if path == '/api/field/startup':
                        self.reply(rk.startup(body))
                        return
                    if path == '/api/field/roster':
                        self.reply(rk.manage(body))
                        return
                    if path == '/api/field/controller':
                        self.reply(rk.operate(body))
                        return
                    if path == '/api/field/fleet/tasks':
                        self.reply(rk.request(body,received_ns))
                        return
                    if path == '/api/field/map-application':
                        self.reply(rk.apply(body.get('id'),reference=body.get('reference',False)))
                        return
                    if rk.cfg.get('zoning') and (path == '/api/maps' or re.fullmatch(r'/api/maps/[0-9]+/edit',path)):
                        from field.robokit_workshop import validate_workshop
                        validate_workshop(body.get('document' if path=='/api/maps' else 'map'),rk.cfg['zoning'])
                    rename = re.fullmatch(r'/api/maps/([1-9][0-9]{0,17})/rename', path)
                    if rename:
                        if set(body) != {'name'}:
                            raise FieldError('地图重命名只接收新图名')
                        self.reply(dispatch.rename_map(int(rename[1]), body['name'], rk.cfg['warehouse'],
                                                       revise_spatial=rk.revise_spatial))
                        return
                    if path not in ('/api/map-selection','/api/maps') and not re.fullmatch(r'/api/maps/[0-9]+/(edit|archive)',path):
                        raise FieldError('本部署禁止使用其他执行通道',403)
                except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
                    if isinstance(exc,sqlite3.Error):
                        rk.error='运行库异常，停止派单'
                    self.reply({'error':str(exc)},409)
                    return
            if getattr(self.server, 'robokit_lab', False):
                if getattr(self.server, 'robokit_pair', False):
                    if path != '/api/field/fleet/tasks':
                        self.reply({'error': '双车实验只允许通过车队队列执行'}, 403)
                    else:
                        self.reply(self.server.field_operations.request(body))
                    return
                action = re.fullmatch(rf'/api/field/tasks/({TASK_ID})/(pause|resume|cancel)', path)
                if action:
                    self.reply(self.server.field_operations.action(*action.groups()))
                elif path == '/api/field/tasks':
                    self.reply(self.server.field_operations.create(body))
                else:
                    self.reply({'error': '隔离模拟车只开放单车任务操作'}, 403)
                return
            if debug:
                status, result = self.server.vehicles.debug_control(int(debug[1]), body)
                self.reply(result, status)
                return
            if path == '/api/field/fleet/tasks' and getattr(self.server, 'candidate', None):
                try:
                    result = self.server.candidate.request(body, received_ns)
                    bridge = getattr(self.server,'candidate_bridge',None)
                    if bridge:
                        bridge.business_changed(result)
                    self.reply(result)
                except (KeyError, TypeError, AttributeError) as error:
                    raise ValueError('任务缺少有效字段') from error
                except RuntimeError as error:
                    self.reply({'error': str(error)}, 503)
                return
            cas_task = CAS_TASK.fullmatch(path)
            if cas_task:
                records = self.server.task_records
                if cas_task[2]:
                    self.reply(records.change(cas_task[2], body, archive=bool(cas_task[3]), kind=cas_task[1]))
                else:
                    self.reply(records.create(body, kind=cas_task[1]), HTTPStatus.CREATED)
                return
            if self.server.mode == 'field':
                record = TASK_RECORD_PATH.fullmatch(path)
                if path == TASK_RECORDS_PATH:
                    self.reply(self.server.task_records.create(body), HTTPStatus.CREATED)
                    return
                if record:
                    self.reply(self.server.task_records.change(record[1], body, archive=bool(record[2])))
                    return
            if path == '/api/fleet/commands':
                if getattr(self.server.fleet, 'lightweight', False):
                    status, result = self.server.fleet.command(body, received_ns=received_ns)
                else:
                    status, result = self.server.fleet.command(body)
                self.reply(result, status)
                return
            if path == '/api/fleet/config':
                if getattr(self.server, 'sim_manual', False):
                    self.reply({'error': '仿真手动调试须与车队自动运行分开启动'}, 409)
                    return
                self.reply(self.server.fleet.configure(body.get('url')))
                return
            field = getattr(self.server, 'field_operations', None)
            cancel = re.fullmatch(rf'/api/field/tasks/({TASK_ID})/cancel', path)
            if self.server.mode == 'field' and (path == '/api/field/tasks' or cancel):
                if field is None:
                    raise FieldError('任务执行端未配置')
                self.reply(field.cancel(cancel[1]) if cancel else field.create(body))
                return
            vehicle_match = re.fullmatch(r'/api/vehicles/([1-9][0-9]{0,17})/(connect|disconnect|remove|edit)', path)
            editor_map = re.fullmatch(r'/api/maps/([1-9][0-9]{0,17})/edit', path)
            delete_map = re.fullmatch(r'/api/maps/([1-9][0-9]{0,17})/archive', path)
            if editor_map:
                use = body.get('use') is True
                if use and getattr(self.server.fleet, 'lightweight', False):
                    fleet = self.server.fleet
                    with fleet.lock:
                        try:
                            fleet.check_idle()
                        except ValueError as error:
                            self.reply({'error': str(error)}, 409)
                            return
                        result = dispatch.save_map_version(int(editor_map[1]), body.get('map'))
                        try:
                            result.update(fleet.apply_map(result['id']))
                        except ValueError as error:
                            self.reply({**result, 'error': f"已保存版本 #{result['id']}，应用失败：{error}"}, 409)
                            return
                elif use and self.server.fleet and self.server.fleet.address:
                    fleet = self.server.fleet
                    if not fleet.snapshot().get('map_application'):
                        self.reply({'error': '车队换图尚未接通，请先用「保存新版本」保留修改。'}, 409)
                        return
                    result = dispatch.save_map_version(int(editor_map[1]), body.get('map'))
                    try:
                        result.update(fleet.apply_map(result['id']))
                    except ValueError as error:
                        self.reply({**result, 'error': f"已保存版本 #{result['id']}，应用失败：{error}"}, 409)
                        return
                else:
                    result = dispatch.save_map_version(int(editor_map[1]), body.get('map'), use=use,
                                                       allow_empty=self.server.mode == 'field',
                                                       revise_spatial=getattr(field,'revise_spatial',None)
                                                       if getattr(self.server,'rk',False) else None)
                    if use and self.server.mode == 'field':
                        result['preview_map_id'] = result['id']
            elif path == '/api/field/map-application' and self.server.mode == 'field':
                if type(body.get('id')) is not int:
                    raise ValueError('地图编号无效')
                coordinator = field or getattr(self.server, 'map_cutover', None)
                if coordinator is None:
                    self.reply({'error': '现场调度与车端地图确认接口尚未接通'}, 409)
                    return
                result = coordinator.apply(body['id'])
            elif delete_map:
                result = dispatch.archive_map(int(delete_map[1]))
            elif vehicle_match:
                vehicle_id, action = int(vehicle_match[1]), vehicle_match[2]
                if action == 'edit':
                    result = self.server.vehicles.edit(vehicle_id, body)
                else:
                    result = self.server.vehicles.command(vehicle_id, action, body.get('mode', 'tcp'))
            elif path == '/api/vehicles':
                result = self.server.vehicles.add(body)
            elif path == '/api/maps':
                if self.server.mode == 'field':
                    assignment = getattr(self.server, 'field_warehouse', None)
                    requested = body.get('warehouse')
                    if assignment is not None and requested not in (None, assignment):
                        raise FieldError('地图归属与当前部署配置不一致', 409)
                    result = dispatch.add_map(body.get('document'), allow_empty=True, warehouse=assignment or requested)
                else:
                    result = dispatch.add_map(body.get('document'))
            elif path == '/api/fleet/map-application' and self.server.fleet:
                if type(body.get('id')) is not int:
                    raise ValueError('地图编号无效')
                try:
                    result = self.server.fleet.apply_map(body['id'])
                except ValueError as error:
                    self.reply({'error': str(error)}, 409)
                    return
            elif path == '/api/map-selection':
                if type(body.get('id')) is not int:
                    raise ValueError('地图编号无效')
                if self.server.fleet and self.server.fleet.address:
                    self.reply({'error': '车队换图尚未接通。当前地图与任务队列保持原状。'}, 409)
                    return
                result = dispatch.select_preview(body['id'])
            elif path == '/api/telemetry/source':
                mode = body.get('mode')
                if mode not in ('sample', 'replay', 'stopped'):
                    raise ValueError('请选择历史样本来源')
                self.server.telemetry.select(mode)
                result = self.server.telemetry.snapshot()
            else:
                self.reply({'error': '接口不存在'}, 404)
                return
            self.reply(result)
        except FieldError as error:
            self.reply({'error': str(error)}, error.status)
        except (ValueError, OverflowError, TimeoutError, RecursionError) as error:
            self.reply({'error': str(error)}, HTTPStatus.BAD_REQUEST)


def main():
    parser = argparse.ArgumentParser(description='AMR 调度控制台')
    parser.add_argument('--mode', choices=PORTS, default='field')
    parser.add_argument('--port', type=int)
    parser.add_argument('--field-ros', choices=(*FIELD_DOMAINS, 'shadow'),
                        help='启用隔离执行或只读 ROS 2 联调')
    parser.add_argument('--field-endpoints', type=Path, help='ROS 2 话题、动作和服务名 JSON 文件')
    parser.add_argument('--candidate-fleet', type=Path, help='正式调度服务，使用独立本机 ROS 2 候选车端配置')
    parser.add_argument('--field-site-config', type=Path, help='现场单车适配器部署配置 JSON 文件')
    parser.add_argument('--robokit-config', type=Path, help='部署配置，默认只读')
    parser.add_argument('--robokit-acceptance', type=Path, help='单车建图或分色车队的本地核准单，不授予写权限')
    parser.add_argument('--exit-on-stdin-close', action='store_true', help='仅隔离回环，随父进程管道关闭而退出')
    parser.add_argument('--enable-robokit', action='store_true', help='同时要求配置授权')
    parser.add_argument('--robokit-lab', type=int, metavar='BASE', help='本机 TCP 模拟车状态端口，默认只读')
    parser.add_argument('--robokit-pair', type=int, metavar='BASE_B', help='第二台本机 TCP 模拟车，独立双车库')
    parser.add_argument('--robokit-control', action='store_true', help='允许控制本机 RoboKit 模拟车')
    parser.add_argument('--robokit-version', type=int, choices=(1, 2), help='模拟车协议版本，默认 2')
    parser.add_argument('--field-warehouse', help='现场地图库的新图归属，仅用于后端部署')
    parser.add_argument('--field-vehicle', default='agv01', help='ROS 2 车辆展示编号')
    parser.add_argument('--field-namespace', default='agv01', help='车辆 ROS 2 命名空间')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--debug-target', nargs=2, action='append', metavar=('VEHICLE_ID', 'LOCAL_PORT'),
                        default=[], help='实车编号和对应的本机 SSH 转发端口，可重复指定')
    parser.add_argument('--sim-debug-target', nargs=2, action='append', metavar=('VEHICLE_ID', 'LOCAL_PORT'),
                        default=[], help='仿真车辆编号和 Gazebo 调试网关的本机端口')
    parser.add_argument('--vehicle-address-binding', nargs=3, action='append', default=[],
                        metavar=('IP', 'VEHICLE_PORT', 'VEHICLE_ID'), help='将表单地址绑定到受信任车端编号')
    parser.add_argument('--ros-status-target', nargs=2, action='append', metavar=('VEHICLE_ID', 'LOCAL_PORT'),
                        default=[], help='仅接收该车号的 ROS 2 车况，可重复指定')
    parser.add_argument('--gazebo-url', help='已运行的 ROS/Gazebo 调度接口，例如 http://127.0.0.1:8866')
    parser.add_argument('--workcell-demo', type=Path, help='仅轻量隔离测试使用的工位场景 JSON')
    parser.add_argument('--lightweight', action='store_true', help='启用控制台内置轻量仿真执行端')
    parser.add_argument('--resume-sim', action='store_true', help='从一致的轻量仿真检查点接续')
    parser.add_argument('--shared-vehicles', type=int, choices=(10, 100), help='启用共享路网的规模场景')
    parser.add_argument('--fleet-benchmark-seed', type=int, help='启用百台跨区叉车联测和可复跑任务种子')
    parser.add_argument('--fleet-replay', type=Path, help='载入百台联测实际记录以供网页回放')
    parser.add_argument('--open-browser', action='store_true', help='启动后打开控制台')
    args = parser.parse_args()
    rk = None
    if args.robokit_config:
        if (args.mode!='field' or args.field_site_config or args.candidate_fleet or args.field_ros
                or args.debug_target or args.ros_status_target or args.vehicle_address_binding
                or args.robokit_lab is not None or args.field_warehouse):
            parser.error('RoboKit 需单独部署')
        from field.robokit_site import configuration
        try:
            rk = configuration(args.robokit_config, args.robokit_acceptance)
        except (ValueError, OSError, IndexError, TypeError, KeyError, OverflowError, AttributeError) as exc:
            parser.error(str(exc))
        args.field_warehouse = rk['warehouse']
    elif args.enable_robokit or args.robokit_acceptance:
        parser.error('请提供 --robokit-config')
    if args.exit_on_stdin_close and (not rk or rk['mode']!='loopback' or not sys.stdin or sys.stdin.isatty()):
        parser.error('仅限已配置的回环控制器及父进程管道')
    lab = args.robokit_lab is not None
    pair = args.robokit_pair is not None
    if pair and (not lab or not 20000 <= args.robokit_pair <= 65438
                 or abs(args.robokit_lab - args.robokit_pair) < 98):
        parser.error('--robokit-pair 需要 --robokit-lab 和两个间隔至少 98 的模拟端口组')
    if lab and (args.mode != 'field' or not 20000 <= args.robokit_lab <= 65438 or args.field_site_config
                or args.candidate_fleet or args.field_ros or args.debug_target or args.ros_status_target
                or args.vehicle_address_binding or args.field_warehouse):
        parser.error('RoboKit 隔离联测仅允许独立的本机模拟车，BASE 为 20000 至 65438')
    if not lab and (args.robokit_control or args.robokit_version):
        parser.error('模拟控制与版本参数仅用于 --robokit-lab')
    if args.candidate_fleet and (args.mode != 'field' or args.field_site_config or args.field_ros
                                 or args.debug_target or args.ros_status_target or args.vehicle_address_binding):
        parser.error('候选车队使用独立 field 配置和本机 ROS 2 域')
    if args.debug_target and (args.mode != 'field' or args.field_ros or args.field_site_config):
        parser.error('--debug-target 需单独运行实车手动调试，不能与 --field-ros 或 --field-site-config 同时启用')
    if args.sim_debug_target and (args.mode != 'sim' or args.gazebo_url or args.lightweight or args.fleet_replay):
        parser.error('--sim-debug-target 需单独运行仿真手动调试')
    if args.field_warehouse is not None and (args.mode != 'field'
                                             or not re.fullmatch(r'[\w.-]{1,64}', args.field_warehouse)):
        parser.error('--field-warehouse 仅用于实车部署，填写有效的仓库编号')
    if args.field_ros in FIELD_DOMAINS:
        parser.error('仿真和测试车辆须从 --mode sim 的相关入口运行，实车配置仅允许 --field-ros shadow')
    if args.ros_status_target and args.mode != 'field':
        parser.error('--ros-status-target 需搭配 --mode field')
    if args.field_site_config and (args.mode != 'field' or args.field_ros):
        parser.error('--field-site-config 需搭配 --mode field，并独立于 --field-ros')
    endpoints = None
    if args.field_endpoints and not args.field_ros:
        parser.error('--field-endpoints 需搭配 --field-ros')
    if args.field_ros:
        if args.mode != 'field':
            parser.error('--field-ros 需搭配 --mode field')
        domain = os.environ.get('ROS_DOMAIN_ID', '')
        discovery = os.environ.get('ROS_AUTOMATIC_DISCOVERY_RANGE')
        if os.environ.get('RMW_IMPLEMENTATION', 'rmw_fastrtps_cpp') != 'rmw_fastrtps_cpp':
            parser.error('此 ROS 2 联调入口使用 Fast DDS')
        if not re.fullmatch(r'[0-9]{1,3}', domain) or int(domain) > 232 or discovery not in {'LOCALHOST', 'SUBNET'}:
            parser.error('只读联调需显式设置 ROS_DOMAIN_ID 和 LOCALHOST 或 SUBNET 发现范围')
        if not re.fullmatch(TASK_ID, args.field_vehicle):
            parser.error('车辆编号无效')
        try:
            args.field_namespace = ros_namespace(args.field_namespace)
            if args.field_endpoints:
                config = json.loads(args.field_endpoints.read_text(encoding='utf-8-sig'), parse_constant=invalid_constant)
                endpoints = RosEndpoints(**config)
        except (TypeError, ValueError, OSError) as error:
            parser.error(f'无法读取 ROS 2 接口配置：{error}')
    if args.mode == 'field' and args.gazebo_url is not None:
        parser.error('实车部署不接受仿真服务地址，请明确选择 --mode sim')
    if args.workcell_demo and (not args.lightweight or args.shared_vehicles):
        parser.error('--workcell-demo 仅用于独立轻量场景')
    if args.lightweight and (args.mode != 'sim' or args.gazebo_url is not None):
        parser.error('--lightweight 需搭配 --mode sim 且独立于 Gazebo')
    if (args.shared_vehicles or args.resume_sim) and not args.lightweight:
        parser.error('--shared-vehicles 和 --resume-sim 需搭配 --lightweight')
    if args.fleet_benchmark_seed is not None and args.shared_vehicles != 100:
        parser.error('--fleet-benchmark-seed 需搭配 --lightweight --shared-vehicles 100')
    if args.fleet_replay is not None and args.mode != 'sim':
        parser.error('--fleet-replay 需搭配 --mode sim')
    try:
        replay = open_replay(args.fleet_replay) if args.fleet_replay else None
    except (OSError, ValueError) as error:
        parser.error(f'无法载入联测回放：{error}')
    other = 'sim' if args.mode == 'field' else 'field'
    port = PORTS[args.mode] if args.port is None else args.port
    if port == PORTS[other] or not 1 <= port <= 65535:
        parser.error('端口无效或为另一部署的默认端口')
    debug_targets, ros_status_targets, sim_debug_targets = {}, {}, {}
    bound_vehicles, bound_ports = {}, {}
    for entries, targets in ((args.debug_target, debug_targets), (args.ros_status_target, ros_status_targets),
                             (args.sim_debug_target, sim_debug_targets)):
        for identity, value in entries:
            if not value.isascii() or not value.isdecimal() or len(value) > 5:
                parser.error('ROS 2 网关本机端口无效')
            local_port = int(value)
            if (not 1 <= local_port <= 65535 or local_port == port or not 1 <= len(identity) <= 120
                    or identity != identity.strip() or identity in targets
                    or bound_ports.get(local_port, identity) != identity
                    or bound_vehicles.get(identity, local_port) != local_port):
                parser.error('每辆车须使用唯一的登记编号和本机网关端口，车况与调试使用同一绑定')
            targets[identity] = local_port
            bound_vehicles[identity] = local_port
            bound_ports[local_port] = identity
    address_bindings = {}
    for host, value, identity in args.vehicle_address_binding:
        try:
            address = IPv4Address(host)
            if (address.is_unspecified or address.is_multicast or (args.mode == 'field' and address.is_loopback)
                    or not re.fullmatch(r'[0-9]{1,5}', value) or not 1 <= int(value) <= 65535
                    or not 1 <= len(identity) <= 120 or identity != identity.strip()):
                raise ValueError('地址、端口或车号无效')
            key = (str(address), int(value))
            if key in address_bindings or identity in address_bindings.values():
                raise ValueError('每个地址和车号只允许绑定一次')
            address_bindings[key] = identity
        except ValueError as error:
            parser.error(f'--vehicle-address-binding 无效：{error}')
    profile = ('robokit-lab' if lab else 'field-candidate' if args.candidate_fleet else 'field-site' if args.field_site_config else f'field-{args.field_ros}' if args.field_ros
               else 'lightweight' if args.lightweight else 'sim-jog' if sim_debug_targets else args.mode)
    if rk:
        profile = 'rk-'+rk['mode']
    if pair:
        profile = 'robokit-pair'
    default_file = (f'forklift-cross-100-{args.fleet_benchmark_seed}.sqlite3' if args.fleet_benchmark_seed is not None
                    else f'shared-{args.shared_vehicles}.sqlite3' if args.shared_vehicles else 'console.sqlite3')
    db_path = (args.db or ROOT/'runtime'/profile/default_file).resolve()
    try:
        server = ConsoleServer(('127.0.0.1', port), Handler)
    except OSError as error:
        if getattr(error, 'winerror', None) in (10013, 10048) or error.errno == errno.EADDRINUSE:
            parser.error(f'端口 {port} 无法独占绑定。请检查占用该端口的进程，关闭旧控制台后重试。')
        raise
    site_lock = None
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if args.field_site_config or lab or rk:
            from field.site_execution import lock_site_database

            site_lock = lock_site_database(db_path)
        claim_database(db_path, profile)
        server.mode = args.mode
        server.rk = bool(rk)
        server.robokit_lab = lab
        server.robokit_pair = pair
        server.site_profile = bool(args.field_site_config)
        server.field_warehouse = args.field_warehouse
        server.sim_manual = bool(sim_debug_targets)
        server.fleet_replay = replay
        if args.mode == 'sim':
            from sim.fleet import Fleet
            from sim.vehicles import SAMPLE_DIR, SAMPLE_PREFIX, SimVehicles

            server.dispatch = Dispatch(db_path, None if args.lightweight else SAMPLE_DIR, local_executor=False)
            if args.lightweight:
                from sim.lightweight import LightweightFleet
                simulation_db = db_path.with_suffix('.execution.sqlite3') if args.resume_sim else None
                server.fleet = LightweightFleet(server.dispatch, db_path.parent / 'sessions',
                                               args.shared_vehicles, resume_db=simulation_db,
                                               benchmark_seed=args.fleet_benchmark_seed, workcell_demo=args.workcell_demo)
            else:
                server.fleet = Fleet(args.gazebo_url, server.dispatch)
            server.telemetry = Telemetry(SAMPLE_DIR, identity_prefix=SAMPLE_PREFIX)
            server.vehicles = SimVehicles(server.dispatch, debug_targets=sim_debug_targets,
                                           address_bindings=address_bindings)
        else:
            from field.vehicles import FieldVehicles

            server.dispatch = Dispatch(db_path, None, local_executor=False)
            server.fleet = server.telemetry = None
            server.vehicles = FieldVehicles(server.dispatch, debug_targets, ros_status_targets,
                                             address_bindings=address_bindings)
            if rk:
                from field.robokit_fleet import RoboKitFleet
                server.field_operations = RoboKitFleet(server.dispatch,rk,args.enable_robokit)
            elif pair:
                from field.robokit_pair import PairLab
                server.field_operations = PairLab(server.dispatch, args.robokit_lab, args.robokit_pair,
                                                   args.robokit_version or 2, args.robokit_control)
            elif lab:
                from field.robokit_lab import LabOperations
                server.field_operations = LabOperations(server.dispatch, args.robokit_lab, args.robokit_version or 2,
                                                        args.robokit_control)
            elif args.candidate_fleet:
                sys.path.insert(0, str(ROOT.parent / 'warehouse_dispatch_ws_20261104/src/warehouse_sim'))
                sys.path.insert(0, str(ROOT.parent))
                from warehouse_sim.candidate_ros import CandidateBridge, isolated_domain
                from warehouse_sim.fleet_execution import FleetExecution

                isolated_domain()
                ledger = db_path.with_name(db_path.name + '.ledger')
                claim_database(ledger, 'candidate-ledger')
                server.candidate = FleetExecution(args.candidate_fleet, ledger)
                try:
                    server.candidate_bridge = CandidateBridge(server.candidate)
                except Exception:
                    server.candidate.close()
                    raise
            elif args.field_site_config:
                from field.site_execution import load_site_config
                from field.site_operations import SiteOperations

                vehicle_id, allow_commands, adapter = load_site_config(args.field_site_config, allow_fixture=False)
                try:
                    server.field_operations = SiteOperations(server.dispatch, adapter, vehicle_id, allow_commands)
                except Exception:
                    adapter.close()
                    raise
            elif args.field_ros:
                from field.operations import FieldOperations
                from field.ros_adapter import Ros2FieldAdapter

                adapter = Ros2FieldAdapter(args.field_vehicle, args.field_namespace, endpoints=endpoints,
                                           read_only=True)
                try:
                    server.field_operations = FieldOperations(server.dispatch, adapter, None, 'shadow')
                except Exception:
                    adapter.close()
                    raise
        server.task_records = TaskRecords(server.dispatch)
    except (ImportError, OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        if site_lock is not None:
            site_lock.close()
        server.server_close()
        parser.error(str(error))
    entry = 'tasks/fleet' if args.candidate_fleet else 'fleet/replay' if replay else 'fleet' if server.fleet else ''
    if rk:
        entry='vehicles'
    if lab:
        entry = 'tasks/fleet' if pair else 'tasks/navigation'
    url = f'http://127.0.0.1:{server.server_port}/{entry}'
    print(f'AMR 控制台 {url}  mode={args.mode}  PID={os.getpid()}  数据库={db_path}', flush=True)
    if args.open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    if args.exit_on_stdin_close:
        def watch_parent():
            try:
                while os.read(sys.stdin.fileno(), 1):
                    pass
            finally:
                server.shutdown()
        threading.Thread(target=watch_parent, name='local-supervisor', daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if getattr(server, 'candidate', None):
            server.candidate_bridge.close()
            server.candidate.close()
        if server.telemetry:
            server.telemetry.stop.set()
        if getattr(server.fleet, 'lightweight', False):
            server.fleet.close()
        field = getattr(server, 'field_operations', None)
        if field:
            field.close()
        server.vehicles.close()
        server.server_close()
        if site_lock is not None:
            site_lock.close()


if __name__ == '__main__':
    main()
