"""Vehicle registry with operator-configured gateway bindings."""

from ipaddress import IPv4Address
import re

from common.vehicles import Vehicles
from .ros_vehicle_feed import RosVehicleFeed, gateway_request


class GatewayVehicles(Vehicles):
    expected_profile = 'field'

    def __init__(self, dispatch, debug_targets=None, ros_status_targets=None, address_bindings=None):
        super().__init__(dispatch)
        self.debug_targets = debug_targets or {}
        self.ros_status_targets = {**(ros_status_targets or {}), **self.debug_targets}
        self.address_bindings = address_bindings or {}
        with self.lock:
            rows = self.db.execute(self.profile_query).fetchall()
            for row in rows:
                self.start_configured_feed(self.profile(row))

    @staticmethod
    def profile(row):
        profile = Vehicles.profile(row)
        gateway_vehicle = profile['host'] is None or profile.get('gateway_backed')
        return {**profile, 'source': 'ros2' if gateway_vehicle else 'tcp'}

    def address_gateway(self, host, port):
        return self.address_bindings.get((host, port))

    def previous_gateway(self, profile):
        if profile['vehicle_id'] in self.ros_status_targets:
            return profile['vehicle_id']
        return None

    def runtime_identity(self, profile):
        if not profile.get('gateway_backed') or profile['host'] is None:
            return profile['vehicle_id']
        identity = self.address_gateway(profile['host'], profile['port'])
        bound = profile.get('gateway_id')
        return identity if not bound or bound == identity else None

    def start_configured_feed(self, profile):
        if profile['source'] == 'ros2':
            self.connect_ros_feed(profile)

    def connect_ros_feed(self, profile, *, explicit=False):
        identity = self.runtime_identity(profile)
        port = self.ros_status_targets.get(identity)
        if port is None:
            if explicit:
                raise ValueError('该车辆未配置 ROS 2 车况网关，请核对控制台启动参数及车辆地址')
            return None
        vehicle = profile['id']
        if profile.get('gateway_backed') and profile['host'] is not None and not profile.get('gateway_id'):
            with self.db:
                self.db.execute('UPDATE vehicle_profiles SET gateway_id=? WHERE id=?', (identity, vehicle))
        feed = self.feeds.get(vehicle)
        if not isinstance(feed, RosVehicleFeed) or feed.stop.is_set():
            self.stop_feed(vehicle)
            feed = self.feeds[vehicle] = RosVehicleFeed(identity, port, expected_profile=self.expected_profile).start()
        return {**profile, 'telemetry': feed.snapshot()}

    def command(self, vehicle, operation, mode='tcp'):
        with self.lock:
            if operation == 'connect':
                profile = self.get_profile(vehicle)
                if profile and profile['source'] == 'ros2':
                    return self.connect_ros_feed(profile, explicit=True)
            return super().command(vehicle, operation, mode)

    def snapshot(self):
        with self.lock:
            profiles = super().snapshot()
            for profile in profiles:
                identity = self.runtime_identity(profile)
                feed = profile['telemetry']
                simulated = self.expected_profile == 'gazebo'
                profile['debug_available'] = bool(
                    identity in self.debug_targets and feed and feed['online']
                    and bool(feed.get('simulated')) == simulated
                )
            return profiles

    def debug_control(self, record_id, body):
        operation = body.get('operation')
        if operation not in ('status', 'start', 'renew', 'release', 'halt'):
            return 400, {'error': '未知调试操作'}
        with self.lock:
            profile = self.get_profile(record_id)
            if profile is None:
                return 404, {'error': '车辆未登记'}
            identity = self.runtime_identity(profile)
            port = self.debug_targets.get(identity)
            if port is None:
                return 503, {'error': '当前车辆尚未配置调试连接'}
            if operation not in ('release', 'halt') and not self.online(record_id):
                return 409, {'error': '车辆车况连接已断开或过期'}
        return gateway_request(port, identity, body, expected_profile=self.expected_profile)


class FieldVehicles(GatewayVehicles):
    def __init__(self, dispatch, debug_targets=None, ros_status_targets=None, address_bindings=None):
        super().__init__(dispatch, debug_targets, ros_status_targets, address_bindings)
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            columns = self.db.execute('PRAGMA table_info(vehicles)').fetchall()
            if any(name == 'host' and required for _, name, _, required, _, _ in columns):
                self.db.execute('ALTER TABLE vehicles RENAME TO existing_tcp_vehicles')
                self.db.execute(self.table_sql)
                self.db.execute('INSERT INTO vehicles SELECT * FROM existing_tcp_vehicles')
                self.db.execute('DROP TABLE existing_tcp_vehicles')


    def address(self, identity, body):
        source = body.get('source', 'tcp')
        if source == 'ros2':
            if body.get('host') is not None or body.get('port') is not None:
                raise ValueError('ROS 2 车辆按编号连接配置的网关，请清空 TCP 地址和端口')
            return None, None
        if source != 'tcp':
            raise ValueError('请选择 ROS 2 或 TCP 车况来源')
        host, port = super().address(identity, body)
        if (identity.upper().startswith('SIM-')
                or re.fullmatch(r'agv\d+', identity, re.IGNORECASE)
                or IPv4Address(host).is_loopback):
            raise ValueError('请使用现场车辆编号及车端局域网地址')
        return host, port
