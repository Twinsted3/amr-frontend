"""ROS 2 transport for the isolated candidate execution contract."""
import json
import os
import threading
import time

import rclpy
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
from std_msgs.msg import String

from warehouse_sim.domain_owner import DomainOwner
from warehouse_sim import task_trace as trace


def isolated_domain():
    if (os.environ.get('ROS_DOMAIN_ID') != '91'
            or os.environ.get('ROS_AUTOMATIC_DISCOVERY_RANGE') != 'LOCALHOST'
            or os.environ.get('ROS_STATIC_PEERS') or os.environ.get('ROS_DISCOVERY_SERVER')):
        raise ValueError('candidate requires dedicated domain 91 and LOCALHOST discovery without static peers')


def qos():
    return QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE, durability=DurabilityPolicy.VOLATILE)


def unpack(msg):
    if len(msg.data) > 262144:
        raise ValueError('candidate message exceeds 256 KiB')
    value = json.loads(msg.data)
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value


def publish(publisher, data):
    publisher.publish(String(data=json.dumps(data, separators=(',', ':'), allow_nan=False)))


class CandidateBridge:
    def __init__(self, service):
        isolated_domain()
        self.service = service
        self.owner = DomainOwner('candidate-server')
        self.context = Context()
        rclpy.init(context=self.context)
        self.node = Node('coordinator', namespace='/amr_candidate', context=self.context)
        self.executor = SingleThreadedExecutor(context=self.context)
        self.executor.add_node(self.node)
        self.transmit = {}
        for name in service.homes:
            prefix = f'/amr_candidate/{name}'
            self.transmit[name] = self.node.create_publisher(String, prefix + '/request', qos())
            self.node.create_subscription(String, prefix + '/state',
                                          lambda msg, n=name: self.receive(n, msg), qos())
        self.business_targets = {}
        self.business_lock = threading.Lock()
        self.business_guard = self.node.create_guard_condition(self.flush_business)
        self.node.create_timer(.2, self.poll)
        self.thread = threading.Thread(target=self.executor.spin, daemon=True)
        self.thread.start()

    def poll(self):
        for name, publisher in self.transmit.items():
            if publisher.get_subscription_count():
                self.prompt(name)

    def business_changed(self, result):
        # Wake only affected sessions. The peer must still answer a new challenge.
        self.queue_business(self.service.business_targets(result))

    def queue_business(self, targets):
        if not targets:
            return
        with self.business_lock:
            self.business_targets.update((name,None) for name in sorted(targets) if name in self.transmit)
        self.business_guard.trigger()

    def flush_business(self):
        # Serialize challenges with command publication on the ROS executor.
        with self.business_lock:
            targets = list(self.business_targets)[:4]
            for name in targets:
                del self.business_targets[name]
            remaining = bool(self.business_targets)
        for name in targets:
            self.prompt(name)
        if remaining:
            self.business_guard.trigger()

    def prompt(self, name):
        with self.service.lock:
            pending = self.service.challenges.get(name)
            if pending and self.service.clock() - pending[1] < self.service.freshness:
                return
            publish(self.transmit[name], self.service.query(name))

    def receive(self, name, msg):
        try:
            received_ns = time.perf_counter_ns()
            body = unpack(msg)
            if body.get('op') == 'state_changed':
                if body.get('robot') == name and body.get('server') == self.service.session:
                    self.prompt(name)
                return
            with self.service.lock:
                previously_ready = self.service.recovery_heads()
            envelopes = self.service.observe(name, body, received_ns)
            with self.service.lock:
                wake = self.service.recovery_heads() - previously_ready
                waiters = [n for n, v in self.service.vehicles.items() if name in v.get('blockers', ())]
            for envelope in envelopes:
                command = envelope['command']
                publish(self.transmit[name], envelope)
                if trace.stream:
                    trace.record('ros_send', job=command['job'], robot=name, op=command['op'],
                                 command=command['command_id'], incident=command.get('recovery'))
                with self.service.lock:
                    self.service.core.published(command)
                self.node.get_logger().info(f"sent {name} {command['op']} {command['command_id']}")
            targets = {robot for _, robot, _ in wake}
            if body.get('phase') == 'cleared' and body.get('retired') is True:
                targets.update(waiters)
            for robot in sorted(targets):
                self.prompt(robot)
            self.queue_business(self.service.activated_peers(received_ns,name))
        except (ValueError, TypeError, KeyError, OverflowError, RuntimeError) as error:
            self.service.rejected(name, error)
            self.node.get_logger().warning(f'{name}: {error}', throttle_duration_sec=1)

    def close(self):
        self.executor.shutdown()
        self.thread.join()
        self.node.destroy_node()
        self.context.shutdown()
        self.owner.close()
