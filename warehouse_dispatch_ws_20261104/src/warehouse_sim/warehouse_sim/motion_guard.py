"""Simulation velocity gate: route executor lease AND recent Nav2 command.

This process uses wall time, including while /clock is paused. It is a simulation
watchdog, not a replacement for a physical emergency stop.
"""
import json
import math
import time
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.clock import Clock, ClockType
from geometry_msgs.msg import Twist
from nav_msgs.msg import Odometry
from rclpy.qos import qos_profile_sensor_data
from std_msgs.msg import String
from warehouse_sim.ros_process import run_node
from warehouse_sim.domain_owner import DomainOwner
from warehouse_sim.ap13_scene import selected_scene
from warehouse_sim.route_graph import FORKLIFT_MODEL, forklift_footprint


class MotionGuard(Node):
    def __init__(self):
        super().__init__('motion_guard')
        self.declare_parameter('robots', 4)
        self.turn_radius = None
        if (selected_scene() or {}).get('turns'):
            # Margin for independent acceleration limits of simulated drive wheels.
            self.turn_radius = forklift_footprint(FORKLIFT_MODEL).minimum_radius_m + .4
        self.owner=DomainOwner('motion_guard')
        self.names = [f'agv{i:02d}' for i in range(1, int(self.get_parameter('robots').value)+1)]
        self.allowed, self.lease_at, self.commands = set(), -1e30, {}
        self.pubs = {n:self.create_publisher(Twist, f'/{n}/cmd_vel', 1) for n in self.names}
        self.create_subscription(String, '/warehouse/motion_lease', self.lease, 10)
        self.subs = [self.create_subscription(Twist, f'/{n}/cmd_vel_nav', lambda m,n=n:self.command(n,m), 1) for n in self.names]
        if self.turn_radius:
            self.speed = {}
            self.subs.extend(self.create_subscription(
                Odometry, f'/{n}/odom', lambda m,n=n:self.observe_speed(n,m), qos_profile_sensor_data
            ) for n in self.names)
        self.create_timer(.05, self.tick, clock=Clock(clock_type=ClockType.STEADY_TIME))

    def lease(self, msg):
        try:
            value = json.loads(msg.data)
            self.allowed = set(value['robots']) & set(self.names)
            self.lease_at = time.monotonic()
        except (ValueError, KeyError, TypeError):
            self.allowed = set()

    def observe_speed(self, name, msg):
        self.speed[name] = time.monotonic(), msg.twist.twist.linear.x

    def command(self, name, msg):
        if self.turn_radius:
            at, measured = self.speed.get(name, (-1e30, 0.))
            if time.monotonic() - at > .5 or not all(map(math.isfinite, (measured, msg.linear.x, msg.angular.z))):
                msg = Twist()
            # On startup the axle accelerates more slowly than the yaw controller.
            # Bound curvature by actual as well as requested speed, including reversals.
            limit = min(abs(msg.linear.x), abs(measured)) / self.turn_radius if msg.linear.x * measured > 0 else 0.
            msg.angular.z = max(-limit, min(limit, msg.angular.z))
        self.commands[name] = (time.monotonic(), msg)

    def tick(self):
        now = time.monotonic()
        for name,pub in self.pubs.items():
            at, command = self.commands.get(name, (-1e30, Twist()))
            pub.publish(command if name in self.allowed and now-self.lease_at < .8 and now-at < .5 else Twist())

    def stop(self):
        # Revoke every lease before sending the last command, even while /clock is paused.
        self.allowed.clear()
        self.commands.clear()
        self.tick()
        deadline = time.monotonic() + 0.25
        for name, pub in self.pubs.items():
            remaining = max(0.0, deadline - time.monotonic())
            if not pub.wait_for_all_acked(Duration(seconds=remaining)):
                self.get_logger().warning(f'{name}: final zero velocity delivery not confirmed')


def main():
    run_node(MotionGuard)
