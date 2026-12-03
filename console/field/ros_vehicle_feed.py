"""Read the selected vehicle's ROS 2 status from a local gateway port."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import math
from threading import Event, Lock, Thread
import time

from common.telemetry import invalid_constant


def gateway_request(port, identity, body, *, expected_profile='field', limit=2048):
    # The profile-specific path must be checked by the gateway before any command.
    if expected_profile not in ('field', 'gazebo'):
        raise ValueError('未知车端网关模式')
    try:
        with closing(HTTPConnection('127.0.0.1', port, timeout=0.45)) as client:
            client.request('POST', f'/control/{expected_profile}', json.dumps({**body, 'vehicle_id': identity}),
                           {'Content-Type': 'application/json'})
            response = client.getresponse()
            payload = response.read(limit + 1)
            if len(payload) > limit or response.status not in (200, 400, 409, 503):
                raise ValueError('无效的车端回复')
            result = json.loads(payload, parse_constant=invalid_constant)
            if not isinstance(result, dict):
                raise ValueError('无效的车端回复')
            return response.status, result
    except (OSError, HTTPException, ValueError, RecursionError):
        return 503, {'error': '车端网关未连接，请检查转发端口和车端进程'}


def finite(value):
    return value if type(value) in (float, int) and -math.inf < value < math.inf else None


class RosVehicleFeed:
    """Cache telemetry with both the vehicle-side and local receive aging."""

    max_age = 2.0

    def __init__(self, identity, port, *, expected_profile='field'):
        self.identity = identity
        self.port = port
        self.expected_profile = expected_profile
        self.stop = Event()
        self.lock = Lock()
        self.sample = None
        self.status = '正在获取 ROS 2 车况'
        self.received_at = None
        self.failed = False
        self.frame_count = 0

    def start(self):
        Thread(target=self.read, daemon=True).start()
        return self

    def select(self, mode):
        if mode != 'stopped':
            raise ValueError('ROS 2 车况由登记来源决定')
        self.stop.set()

    def read(self):
        request = {'operation': 'telemetry'}
        while not self.stop.is_set():
            status, sample = gateway_request(
                self.port, self.identity, request, expected_profile=self.expected_profile, limit=8192)
            with self.lock:
                self.failed = (
                    status != 200 or sample.get('vehicle_id') != self.identity
                    or sample.get('profile') != self.expected_profile
                )
                if self.failed:
                    if status == 200:
                        self.status = '网关反馈车号或车况来源不一致'
                    elif status == 400:
                        self.status = '网关不支持 ROS 2 车况，请检查网关版本'
                    else:
                        self.status = sample.get('error') or '无法读取 ROS 2 车况'
                else:
                    self.sample = sample
                    self.received_at = time.monotonic()
                    self.frame_count += 1
                    self.status = '接收中' if sample.get('online') is True else '等待新鲜 ROS 2 反馈'
            self.stop.wait(0.25)

    def snapshot(self):
        with self.lock:
            sample = self.sample or {}
            elapsed = time.monotonic() - self.received_at if self.received_at is not None else 0.0
            age = finite(sample.get('age_seconds'))
            age = age + elapsed if age is not None and age >= 0 else None
            connected = not self.stop.is_set()
            online = (connected and not self.failed and sample.get('online') is True
                      and age is not None and age <= self.max_age)
            status = self.status
            if not connected:
                status = '已断开'
            elif status == '接收中' and not online:
                status = 'ROS 2 反馈已过期'
            vehicle = None
            if self.sample is not None:
                odom = sample.get('odom')
                odom = odom if isinstance(odom, dict) else {}
                diagnostics = sample.get('diagnostics')
                diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
                fork = finite(sample.get('fork_height_relative_m'))
                calibration = diagnostics.get('height_calibration_confirmed')
                vehicle = {
                    'vehicle_id': self.identity, 'ros_namespace': sample.get('ros_namespace'),
                    'odom_frame': odom.get('frame_id'),
                    'x': finite(odom.get('x')), 'y': finite(odom.get('y')),
                    'angle': finite(odom.get('yaw_rad')), 'vx': finite(odom.get('linear_mps')),
                    'w': finite(odom.get('angular_rad_s')),
                    'fork_height_relative_m': fork, 'fork_height_frame': sample.get('fork_height_frame'),
                    'fork_auto_state': diagnostics.get('fork_auto_state'),
                    'height_scale_source': diagnostics.get('height_scale_source'),
                    'height_calibration_confirmed': calibration == 'true' if calibration in ('true', 'false') else None,
                    'diagnostics': diagnostics, 'alarms': {},
                }
            return {
                'mode': 'ros2', 'connected': connected, 'online': online, 'status': status,
                'simulated': sample.get('profile') == 'gazebo', 'vehicle': vehicle,
                'age_seconds': round(age, 2) if age is not None else None,
                'frame_count': self.frame_count,
            }
