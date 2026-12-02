"""Real-vehicle registration and data-connection rules."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
import json
import re

from common.telemetry import invalid_constant
from common.vehicles import Vehicles


class FieldVehicles(Vehicles):
    def __init__(self, dispatch, debug_targets=None):
        super().__init__(dispatch)
        self.debug_targets = debug_targets or {}

    def address(self, identity, body):
        host, port = super().address(identity, body)
        if (identity.upper().startswith('SIM-')
                or re.fullmatch(r'agv\d+', identity, re.IGNORECASE)
                or IPv4Address(host).is_loopback):
            raise ValueError('请使用现场车辆编号及车端局域网地址')
        return host, port

    def debug_control(self, record_id, body):
        operation = body.get('operation')
        if operation not in ('status', 'start', 'renew', 'release', 'halt'):
            return 400, {'error': '未知调试操作'}
        with self.lock:
            row = self.db.execute('SELECT vehicle_id FROM vehicles WHERE id=?', (record_id,)).fetchone()
            if row is None:
                return 404, {'error': '车辆未登记'}
            if operation not in ('release', 'halt') and not self.online(record_id):
                return 409, {'error': '车辆车况连接已断开或过期'}
            identity = row[0]
        port = self.debug_targets.get(identity)
        if port is None:
            return 503, {'error': '当前车辆尚未配置调试连接'}
        try:
            # The browser selects a registered record. Only startup configuration selects the SSH tunnel.
            with closing(HTTPConnection('127.0.0.1', port, timeout=0.45)) as client:
                client.request('POST', '/control', json.dumps({**body, 'vehicle_id': identity}),
                               {'Content-Type': 'application/json'})
                response = client.getresponse()
                result = json.loads(response.read(2049), parse_constant=invalid_constant)
                if not isinstance(result, dict) or response.status not in (200, 400, 409, 503):
                    raise ValueError('无效的车端回复')
                return response.status, result
        except (OSError, HTTPException, ValueError, RecursionError):
            return 503, {'error': '车端调试网关未连接，请检查 SSH 转发和车端进程'}
