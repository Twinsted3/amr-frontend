#!/usr/bin/env python3
"""Run on the vehicle in the same ROS 2 environment as nuodajia_ros_bridge."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import Lock, Thread
import time


DRIVE_TOPIC = '/cmd_vel'
FORK_TOPIC = '/nuodajia/fork_command'
LEASE_SECONDS = 0.4
HEALTH_TIMEOUT = 0.25
ZERO = (0.0, 0.0, 0)
ACTION_KIND = {'forward': 'drive', 'reverse': 'drive', 'left': 'turn', 'right': 'turn',
               'raise': 'fork', 'lower': 'fork'}


def speed(body, name, limit):
    value = body.get(name)
    if type(value) not in (int, float) or not 0 < value <= limit:
        raise ValueError(f'{name} 必须大于 0 且不超过 {limit}')
    return value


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

    def step(self, drive_error, fork_enabled):
        with self.lock:
            now = self.clock()
            # Expire against the previous tick before recording recovery from a stalled timer.
            self.check_hold(now)
            self.health_at = now
            self.errors = {
                'drive': drive_error,
                'turn': drive_error or ('' if self.left_sign else '车端尚未配置实测转向方向'),
                'fork': drive_error or ('' if fork_enabled else '车端尚未启用货叉控制'),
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
        if self.headers.get('Origin') is not None or not re.fullmatch(r'127\.0\.0\.1:[0-9]{1,5}', self.headers.get('Host', '')):
            status, result = 403, {'error': '仅接受本机控制台请求'}
        elif self.path != '/control' or self.headers.get_content_type() != 'application/json':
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
                status, result = self.server.control.command(body)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vehicle-id', required=True, help='与控制台登记编号一致')
    parser.add_argument('--port', type=int, default=8767, help='车端回环端口')
    parser.add_argument('--left-angular-sign', type=int, choices=(-1, 1), default=0,
                        help='现场测得的左转角速度符号，省略时禁用转向')
    args = parser.parse_args()
    if not 1 <= len(args.vehicle_id) <= 120 or args.vehicle_id != args.vehicle_id.strip():
        parser.error('车辆编号无效')
    if not 1 <= args.port <= 65535:
        parser.error('端口无效')

    import rclpy
    from diagnostic_msgs.msg import DiagnosticArray
    from geometry_msgs.msg import TwistStamped
    from rclpy.duration import Duration
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import QoSProfile
    from rclpy.signals import SignalHandlerOptions
    from std_msgs.msg import Int8

    with ThreadingHTTPServer(('127.0.0.1', args.port), GatewayHandler) as server:
        rclpy.init(args=[], signal_handler_options=SignalHandlerOptions.NO)
        node = rclpy.create_node('nuodajia_console_debug')
        qos = QoSProfile(depth=1, lifespan=Duration(nanoseconds=150_000_000))
        drive = node.create_publisher(TwistStamped, DRIVE_TOPIC, qos)
        fork = node.create_publisher(Int8, FORK_TOPIC, qos)
        diagnostic_at = float('-inf')
        driver_ready = fork_enabled = False

        def diagnostics(message):
            nonlocal diagnostic_at, driver_ready, fork_enabled
            for status in message.status:
                if status.name != 'nuodajia_ros_bridge' or status.hardware_id != 'nuodajia_control':
                    continue
                values = {entry.key: entry.value for entry in status.values}
                ages = [values.get(key, '') for key in ('wheel_speed_feedback_age_ms',
                                                       'steering_position_feedback_age_ms')]
                driver_ready = (values.get('driver_started') == 'true' and values.get('motor_ready') == 'true'
                                and values.get('terminal_stop') == 'false'
                                and values.get('zapi_error_code_decimal') == values.get('buke_error_code_decimal') == '0'
                                and all(age.isdecimal() and int(age) < 250 for age in ages))
                fork_enabled = values.get('fork_control_enabled') == 'true'
                diagnostic_at = time.monotonic()
                break

        def publish(linear, angular, direction):
            twist = TwistStamped()
            twist.header.stamp = node.get_clock().now().to_msg()
            twist.twist.linear.x = float(linear)
            twist.twist.angular.z = float(angular)
            drive.publish(twist)
            fork.publish(Int8(data=direction))

        control = server.control = JogControl(args.vehicle_id, args.left_angular_sign, publish)

        def tick():
            error = ''
            if time.monotonic() - diagnostic_at >= HEALTH_TIMEOUT or not driver_ready:
                error = '底盘诊断未就绪，请检查驱动、反馈和故障状态'
            elif any(node.count_publishers(topic) != 1 for topic in (DRIVE_TOPIC, FORK_TOPIC)):
                error = '检测到其他 ROS 指令源或话题尚未就绪'
            elif not drive.get_subscription_count():
                error = '底盘行驶订阅未连接'
            control.step(error, fork_enabled and bool(fork.get_subscription_count()))

        node.create_subscription(DiagnosticArray, '/nuodajia/diagnostics', diagnostics, 1)
        node.create_timer(0.05, tick)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        node.get_logger().info(f'车辆 {args.vehicle_id} 调试网关监听 127.0.0.1:{args.port}')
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
