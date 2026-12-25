#!/usr/bin/env python3
"""Bridge one registered identity to field ROS 2 or an isolated Gazebo model."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import re
import signal
from threading import Lock, Thread
import time


DRIVE_TOPIC = '/cmd_vel'
FORK_TOPIC = '/nuodajia/fork_command'
LEASE_SECONDS = 0.4
HEALTH_TIMEOUT = 0.25
FIELD_TELEMETRY_TIMEOUT = 0.5
GAZEBO_TELEMETRY_TIMEOUT = 0.75
GAZEBO_DOMAIN = '70'
GAZEBO_FORK_MIN_M = 0.0
GAZEBO_FORK_MAX_M = 1.6
GAZEBO_FORK_LEAD_M = 0.02
DIAGNOSTIC_KEYS = (
    'driver_started', 'motor_ready', 'terminal_stop', 'fork_control_enabled',
    'wheel_speed_feedback_age_ms', 'steering_position_feedback_age_ms',
    'zapi_error_code_decimal', 'buke_error_code_decimal',
    'height_can_connected', 'height_feedback_age_ms', 'height_scale_source',
    'height_calibration_confirmed', 'fork_auto_enabled', 'fork_auto_active',
    'fork_auto_state', 'fork_auto_rearm_required',
)
ZERO = (0.0, 0.0, 0)
ACTION_KIND = {'forward': 'drive', 'reverse': 'drive', 'left': 'turn', 'right': 'turn',
               'raise': 'fork', 'lower': 'fork'}


def speed(body, name, limit):
    value = body.get(name)
    if type(value) not in (int, float) or not 0 < value <= limit:
        raise ValueError(f'{name} 必须大于 0 且不超过 {limit}')
    return value


class RosTelemetry:
    def __init__(self, identity, profile, namespace, clock=time.monotonic):
        self.identity, self.profile, self.namespace = identity, profile, namespace
        self.clock = clock
        self.lock = Lock()
        self.samples = {}
        self.timeout = GAZEBO_TELEMETRY_TIMEOUT if profile == 'gazebo' else FIELD_TELEMETRY_TIMEOUT
        self.fork_frame = (namespace.rsplit('/', 1)[-1] + '_fork_elevator_joint'
                           if profile == 'gazebo' else 'fork_lowest_reference')

    def record(self, key, value):
        with self.lock:
            self.samples[key] = (self.clock(), value)

    def latest(self, key):
        with self.lock:
            stamp, value = self.samples.get(key, (float('-inf'), None))
            return self.clock() - stamp, value

    def odometry(self, message):
        pose = message.pose.pose
        velocity = message.twist.twist
        q = pose.orientation
        if not all(math.isfinite(value) for value in (
                pose.position.x, pose.position.y, q.x, q.y, q.z, q.w,
                velocity.linear.x, velocity.angular.z)):
            return
        if not math.isclose(q.x*q.x + q.y*q.y + q.z*q.z + q.w*q.w, 1.0, abs_tol=0.01):
            return
        yaw = math.atan2(2 * (q.w*q.z + q.x*q.y), 1 - 2 * (q.y*q.y + q.z*q.z))
        self.record('odom', {'x': pose.position.x, 'y': pose.position.y, 'yaw_rad': yaw,
                             'linear_mps': velocity.linear.x, 'angular_rad_s': velocity.angular.z,
                             'frame_id': message.header.frame_id[:96]})

    def diagnostics(self, message):
        for status in message.status:
            if status.name == 'nuodajia_ros_bridge' and status.hardware_id == 'nuodajia_control':
                values = {entry.key: entry.value[:96] for entry in status.values if entry.key in DIAGNOSTIC_KEYS}
                if values:
                    self.record('diagnostics', values)
                return

    def height(self, message):
        if message.header.frame_id == self.fork_frame and math.isfinite(message.point.z):
            self.record('fork', message.point.z)

    def joints(self, message):
        try:
            position = message.position[message.name.index(self.fork_frame)]
        except (ValueError, IndexError):
            return
        if math.isfinite(position) and -0.01 <= position <= GAZEBO_FORK_MAX_M + 0.01:
            self.record('fork', position)

    def snapshot(self):
        with self.lock:
            samples = dict(self.samples)
        now = self.clock()
        ages = {key: max(0, now - stamp) for key, (stamp, _) in samples.items()}
        fresh = {key: value for key, (_, value) in samples.items()
                 if ages[key] < self.timeout}
        return {'vehicle_id': self.identity, 'profile': self.profile,
                'ros_namespace': self.namespace or '/', 'online': bool(fresh),
                'age_seconds': round(min(ages.values()), 3) if ages else None,
                **{f'{key}_age_seconds': round(ages[key], 3) if key in ages else None
                   for key in ('odom', 'diagnostics', 'fork')},
                'odom': fresh.get('odom'), 'diagnostics': fresh.get('diagnostics', {}),
                'fork_height_relative_m': fresh.get('fork'), 'fork_height_frame': self.fork_frame}


class JogControl:
    def __init__(self, identity, left_sign, publish, clock=time.monotonic):
        self.identity = identity
        self.left_sign = left_sign
        self.publish = publish
        self.clock = clock
        self.lock = Lock()
        self.hold = None
        self.pending_zero = False
        self.health_at = float('-inf')
        self.errors = {}

    def error_for(self, kind, now):
        if now - self.health_at >= HEALTH_TIMEOUT:
            return '车端 ROS 控制循环未就绪'
        return self.errors[kind]

    def clear_hold(self):
        if self.hold and self.hold['armed']:
            self.pending_zero = True
        self.hold = None

    def check_hold(self, now):
        if self.hold and (now >= self.hold['until'] or self.error_for(self.hold['kind'], now)):
            self.clear_hold()

    def step(self, drive_error, fork_enabled, fork_error=''):
        with self.lock:
            now = self.clock()
            # Expire against the previous tick before recording recovery from a stalled timer.
            self.check_hold(now)
            self.health_at = now
            self.errors = {
                'drive': drive_error,
                'turn': drive_error or ('' if self.left_sign else '车端尚未配置实测转向方向'),
                'fork': drive_error or fork_error or ('' if fork_enabled else '车端尚未启用货叉控制'),
            }
            self.check_hold(now)
            if self.pending_zero:
                self.publish(*ZERO)
                self.pending_zero = False
            elif self.hold and self.hold['armed']:
                self.publish(*self.hold['target'])

    def command(self, body):
        if body.get('vehicle_id') != self.identity:
            return 409, {'error': '车端车辆编号与登记编号不一致'}
        operation = body.get('operation')
        token = body.get('token')
        with self.lock:
            now = self.clock()
            self.check_hold(now)
            if operation == 'status':
                return 200, {**{f'{kind}_error': self.error_for(kind, now) for kind in ('drive', 'turn', 'fork')},
                             'busy': self.hold is not None}
            if operation == 'halt':
                self.clear_hold()
                return 200, {'ok': True}
            if not isinstance(token, str) or not re.fullmatch(r'[0-9a-f-]{36}', token):
                return 400, {'error': '按住操作的令牌无效'}
            if operation == 'release':
                if self.hold and self.hold['token'] == token:
                    self.clear_hold()
                return 200, {'ok': True}
            if operation == 'renew':
                if not self.hold or self.hold['token'] != token:
                    return 409, {'error': '调试操作已停止，请重新按住操作按钮'}
                self.hold['armed'] = True
                self.hold['until'] = now + LEASE_SECONDS
                return 200, {'ok': True}
            action = body.get('action')
            if operation != 'start' or not isinstance(action, str) or action not in ACTION_KIND:
                return 400, {'error': '车端不支持该调试操作'}
            if self.hold:
                return 409, {'error': '已有调试操作进行中'}
            kind = ACTION_KIND[action]
            if error := self.error_for(kind, now):
                return 409, {'error': error}
            try:
                if kind == 'fork':
                    target = (0.0, 0.0, 1 if action == 'raise' else -1)
                else:
                    linear = speed(body, 'linear_mps', 0.3)
                    angular = speed(body, 'angular_rad_s', 0.5) if kind == 'turn' else 0.0
                    angular *= self.left_sign * (-1 if action == 'right' else 1)
                    target = (-linear if action == 'reverse' else linear, angular, 0)
            except ValueError as error:
                return 400, {'error': str(error)}
            # The initial request reserves the slot. Only a still-held input can renew and start output.
            self.hold = {'token': token, 'kind': kind, 'target': target, 'until': now + LEASE_SECONDS, 'armed': False}
            return 200, {'ok': True}


class GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        profile = self.server.telemetry.profile if hasattr(self.server, 'telemetry') else 'field'
        profile_path = f'/control/{profile}'
        if self.headers.get('Origin') is not None or not re.fullmatch(r'127\.0\.0\.1:[0-9]{1,5}', self.headers.get('Host', '')):
            status, result = 403, {'error': '仅接受本机控制台请求'}
        elif self.path not in ('/control', profile_path):
            # Closing with an unread request body can turn the 409 into a TCP reset.
            # Never parse or execute a cross-profile command.
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if 0 < size <= 2048:
                    self.connection.settimeout(.5)
                    self.rfile.read(size)
            except (OSError, ValueError):
                pass
            status, result = 409, {'error': '车端网关模式与调度模式不匹配'}
        elif self.headers.get_content_type() != 'application/json':
            status, result = 400, {'error': '无效的调试控制请求'}
        else:
            try:
                self.connection.settimeout(0.5)
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 2048:
                    raise ValueError('调试控制请求大小无效')
                data = self.rfile.read(size)
                body = json.loads(data)
                if len(data) != size or not isinstance(body, dict):
                    raise ValueError('调试控制请求格式无效')
                control = self.server.control
                operation = body.get('operation')
                if self.path == '/control' and operation not in ('status', 'telemetry'):
                    status, result = 409, {'error': '控制请求必须指定网关模式'}
                elif operation == 'telemetry' and hasattr(self.server, 'telemetry'):
                    if body.get('vehicle_id') != control.identity:
                        status, result = 409, {'error': '车端车辆编号与登记编号不一致'}
                    else:
                        status, result = 200, self.server.telemetry.snapshot()
                else:
                    status, result = control.command(body)
            except (ValueError, OSError, RecursionError):
                status, result = 400, {'error': '无效的调试控制请求'}
        payload = json.dumps(result, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass


def read_only_ros_io():
    def publish(*_output):
        pass

    def health():
        return '网关仅采集 ROS 2 车况，未启用控制', False, ''

    return publish, health


def field_ros_io(node, telemetry, qos, sensor_qos, read_only):
    from diagnostic_msgs.msg import DiagnosticArray
    from geometry_msgs.msg import PointStamped, TwistStamped
    from std_msgs.msg import Int8

    drive_topic = telemetry.namespace + DRIVE_TOPIC
    fork_topic = telemetry.namespace + FORK_TOPIC
    diagnostic_topic = telemetry.namespace + '/nuodajia/diagnostics'
    auto_fork_topic = telemetry.namespace + '/nuodajia/fork_target_height'
    node.create_subscription(DiagnosticArray, diagnostic_topic, telemetry.diagnostics, sensor_qos)
    node.create_subscription(PointStamped, telemetry.namespace + '/nuodajia/fork_height_relative',
                             telemetry.height, sensor_qos)
    if read_only:
        return read_only_ros_io()
    drive = node.create_publisher(TwistStamped, drive_topic, qos)
    fork = node.create_publisher(Int8, fork_topic, qos)

    def publish(linear, angular, direction):
        twist = TwistStamped()
        twist.header.stamp = node.get_clock().now().to_msg()
        twist.twist.linear.x = float(linear)
        twist.twist.angular.z = float(angular)
        drive.publish(twist)
        fork.publish(Int8(data=direction))

    def health():
        diagnostic_age, values = telemetry.latest('diagnostics')
        if diagnostic_age >= HEALTH_TIMEOUT or node.count_publishers(diagnostic_topic) != 1:
            return '底盘诊断未就绪，请检查驱动、反馈和诊断来源', False, ''
        ages = [values.get(key, '') for key in ('wheel_speed_feedback_age_ms', 'steering_position_feedback_age_ms')]
        if not (values.get('driver_started') == values.get('motor_ready') == 'true'
                and values.get('terminal_stop') == 'false'
                and values.get('zapi_error_code_decimal') == values.get('buke_error_code_decimal') == '0'
                and all(age.isdecimal() and int(age) < 250 for age in ages)):
            return '底盘诊断未就绪，请检查驱动、反馈和故障状态', False, ''
        odom_age, _ = telemetry.latest('odom')
        if odom_age >= HEALTH_TIMEOUT or node.count_publishers(telemetry.namespace + '/odom') != 1:
            return '车端里程计无有效反馈或有多个来源', False, ''
        if (any(node.count_publishers(topic) != 1 for topic in (drive_topic, fork_topic))
                or node.count_publishers(auto_fork_topic)
                or values.get('fork_auto_active') == 'true'):
            return '检测到其他 ROS 指令源或货叉自动目标', False, ''
        if not drive.get_subscription_count():
            return '底盘行驶订阅未连接', False, ''
        return '', values.get('fork_control_enabled') == 'true' and bool(fork.get_subscription_count()), ''

    return publish, health


def gazebo_ros_io(node, telemetry, qos, sensor_qos, read_only):
    from geometry_msgs.msg import Twist
    from sensor_msgs.msg import JointState
    from std_msgs.msg import Float64

    drive_topic = telemetry.namespace + '/cmd_vel'
    fork_topic = telemetry.namespace + '/fork_position'
    joint_topic = telemetry.namespace + '/joint_states'
    node.create_subscription(JointState, joint_topic, telemetry.joints, sensor_qos)
    if read_only:
        return read_only_ros_io()
    drive = node.create_publisher(Twist, drive_topic, qos)
    fork = node.create_publisher(Float64, fork_topic, qos)
    fork_moving = False

    def publish(linear, angular, direction):
        nonlocal fork_moving
        twist = Twist()
        twist.linear.x = float(linear)
        twist.angular.z = float(angular)
        drive.publish(twist)
        if direction or fork_moving:
            _, position = telemetry.latest('fork')
            if position is not None:
                # Step only a short distance ahead of the measured joint. On release
                # command its last observed position, even if joint feedback went stale.
                target = position + direction * GAZEBO_FORK_LEAD_M
                fork.publish(Float64(data=max(GAZEBO_FORK_MIN_M, min(target, GAZEBO_FORK_MAX_M))))
            fork_moving = bool(direction)

    def health():
        age, odom = telemetry.latest('odom')
        if age >= telemetry.timeout or node.count_publishers(telemetry.namespace + '/odom') != 1:
            return 'Gazebo 里程计无有效反馈或有多个来源', False, ''
        if any(node.count_publishers(topic) != 1 for topic in (drive_topic, fork_topic)):
            return '检测到其他 ROS 指令源，请结束导航或其他仿真控制', False, ''
        if not drive.get_subscription_count():
            return 'Gazebo 底盘订阅未连接', False, ''
        joint_age, _ = telemetry.latest('fork')
        if joint_age >= telemetry.timeout or node.count_publishers(joint_topic) != 1:
            return '', False, 'Gazebo 货叉关节无有效反馈或有多个来源'
        if abs(odom['linear_mps']) > 0.02 or abs(odom['angular_rad_s']) > 0.08:
            return '', False, '等待 Gazebo 车体停稳后再控制货叉'
        return '', bool(fork.get_subscription_count()), ''

    return publish, health


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vehicle-id', required=True, help='与控制台登记编号一致')
    parser.add_argument('--port', type=int, default=8767, help='车端回环端口')
    parser.add_argument('--read-only', action='store_true', help='只采集车况，不建立 ROS 2 命令发布者')
    parser.add_argument('--profile', choices=('field', 'gazebo'), default='field',
                        help='车端驱动或隔离 Gazebo')
    parser.add_argument('--ros-namespace', default='', help='ROS 2 话题命名空间，实车默认根命名空间')
    parser.add_argument('--left-angular-sign', type=int, choices=(-1, 1), default=0,
                        help='现场测得的左转角速度符号，实车省略时禁用转向')
    args = parser.parse_args()
    if not 1 <= len(args.vehicle_id) <= 120 or args.vehicle_id != args.vehicle_id.strip():
        parser.error('车辆编号无效')
    if not 1 <= args.port <= 65535:
        parser.error('端口无效')
    namespace = args.ros_namespace.strip('/')
    if namespace and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(/[A-Za-z][A-Za-z0-9_]*)*', namespace):
        parser.error('ROS 2 命名空间无效')
    if args.profile == 'gazebo':
        if not re.fullmatch(r'agv(0[1-9]|10)', namespace):
            parser.error('Gazebo 调试须指定仿真车号命名空间，例如 agv01')
        if (os.environ.get('ROS_DOMAIN_ID') != GAZEBO_DOMAIN
                or os.environ.get('ROS_AUTOMATIC_DISCOVERY_RANGE') != 'LOCALHOST'
                or os.environ.get('ROS_STATIC_PEERS')):
            parser.error(f'Gazebo 调试只允许 ROS_DOMAIN_ID={GAZEBO_DOMAIN}、LOCALHOST 且无静态对端')
    namespace = '/' + namespace if namespace else ''

    import rclpy
    from nav_msgs.msg import Odometry
    from rclpy.duration import Duration
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from rclpy.signals import SignalHandlerOptions

    with ThreadingHTTPServer(('127.0.0.1', args.port), GatewayHandler) as server:
        rclpy.init(args=[], signal_handler_options=SignalHandlerOptions.NO)
        node = rclpy.create_node('nuodajia_console_debug' if args.profile == 'field' else 'gazebo_console_debug')
        qos = QoSProfile(depth=1, lifespan=Duration(nanoseconds=150_000_000))
        sensor_qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        telemetry = server.telemetry = RosTelemetry(args.vehicle_id, args.profile, namespace)
        node.create_subscription(Odometry, namespace + '/odom', telemetry.odometry, sensor_qos)
        if args.profile == 'gazebo':
            publish, health = gazebo_ros_io(node, telemetry, qos, sensor_qos, args.read_only)
        else:
            publish, health = field_ros_io(node, telemetry, qos, sensor_qos, args.read_only)
        sign = args.left_angular_sign or (1 if args.profile == 'gazebo' else 0)
        control = server.control = JogControl(args.vehicle_id, sign, publish)

        def tick():
            control.step(*health())

        node.create_timer(0.05, tick)
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        node.get_logger().info(f'{args.profile} 车辆 {args.vehicle_id} 调试网关监听 127.0.0.1:{args.port}')
        try:
            rclpy.spin(node)
        except (KeyboardInterrupt, ExternalShutdownException):
            pass
        finally:
            server.shutdown()
            worker.join()
            if rclpy.ok():
                control.step('正在关闭调试网关', False)
            node.destroy_node()
            rclpy.try_shutdown()


if __name__ == '__main__':
    main()
