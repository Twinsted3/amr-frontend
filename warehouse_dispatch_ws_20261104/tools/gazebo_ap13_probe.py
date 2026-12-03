"""Run the same-workcell AP13 loop against the live ROS2/Gazebo executors."""

import argparse
from collections import deque
import json
import math
from pathlib import Path
import time
import uuid

from nav_msgs.msg import Odometry
import rclpy
from rclpy.node import Node
from rclpy.parameter import Parameter
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import String

from warehouse_sim.ap13_scene import AP13, EXIT, EXIT_TURN, LM7, LM8, WAIT, selected_scene
from warehouse_sim.domain_owner import DomainOwner
from warehouse_sim.pose_tracker import PoseTracker
from warehouse_sim.route_graph import RouteGraph, occupied_cells


def angle_difference(current, previous):
    return math.atan2(math.sin(current - previous), math.cos(current - previous))


class AP13Probe(Node):
    def __init__(self, count, fixture):
        super().__init__('ap13_roundtrip_probe', parameter_overrides=[
            Parameter('use_sim_time', Parameter.Type.BOOL, True)])
        self.names = [f'agv{i:02d}' for i in range(1, count + 1)]
        self.graph = RouteGraph(fixture['dispatch_smap'])
        self.sample = {name: [] for name in self.names}
        self.latest = {}
        self.events = []
        self.results = []
        self.owns_workcell = None
        self.waiting_for_workcell = deque()
        self.route = self.create_publisher(String, '/warehouse/task', 10)
        self.actions = self.create_publisher(String, '/warehouse/actions', 20)
        self.tracker = PoseTracker(self, self.names)
        qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE)
        self.probe_subscriptions = [self.create_subscription(String, '/warehouse/status', self.on_event, 100)]
        for key, topic in (('route', '/warehouse/executor_state'), ('actions', '/warehouse/actions_state'),
                           ('traffic', '/warehouse/traffic')):
            self.probe_subscriptions.append(self.create_subscription(
                String, topic, lambda msg, key=key: self.latest.update({key: json.loads(msg.data)}), qos))
        for name in self.names:
            self.probe_subscriptions.append(self.create_subscription(
                Odometry, f'/{name}/odom', lambda msg, name=name: self.on_odom(name, msg), 30))

    def on_event(self, message):
        self.events.append({'wall_monotonic': time.monotonic(), **json.loads(message.data)})

    def on_odom(self, name, message):
        now = time.monotonic()
        point = message.pose.pose.position
        q = message.pose.pose.orientation
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
        speed = message.twist.twist
        self.sample[name].append([now, point.x, point.y, yaw,
                                  math.hypot(speed.linear.x, speed.linear.y), abs(speed.angular.z)])

    def note(self, action, **values):
        row = dict(action=action, wall_monotonic=time.monotonic(), **values)
        self.results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    def wait(self, predicate, description, timeout=65):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and rclpy.ok():
            rclpy.spin_once(self, timeout_sec=.05)
            value = predicate()
            if value:
                return value
        raise RuntimeError(f'等待超时：{description}')

    def command(self, group, robot, task, goal, terminal, **extra):
        publisher = self.route if group == 'route' else self.actions
        before = len(self.events)
        identity = uuid.uuid4().hex
        command = dict(robot=robot, task_id=task, goal=goal, command_id=identity,
                       map_name='warehouse', **extra)
        publisher.publish(String(data=json.dumps(command)))

        def terminal_event():
            for event in self.events[before:]:
                if event.get('command_id') != identity:
                    continue
                if event['event'] == terminal:
                    return event
                if event['event'] in ('failed', 'rejected', 'handling_failed', 'handling_command_rejected'):
                    raise RuntimeError(f'{task}：{event}')
            return None

        return self.wait(terminal_event, task)

    def stopped(self, name):
        samples = self.sample[name]
        if not samples or time.monotonic() - samples[-1][0] > .4:
            return False
        end = samples[-1][0]
        recent = [row for row in samples[-20:] if end - row[0] <= .55]
        return bool(recent and end - recent[0][0] >= .28
                    and all(row[4] < .04 and row[5] < .08 for row in recent))

    def at(self, robot, station):
        reading = self.tracker.read(robot)
        target = self.graph.stations[station]
        return (reading and math.dist(reading[0][:2], (target['pos']['x'], target['pos']['y'])) <= .65
                and abs(angle_difference(reading[0][2], target['dir'])) <= .35 and self.stopped(robot))

    def request_workcell(self, robot):
        if robot == self.owns_workcell or robot in self.waiting_for_workcell:
            raise RuntimeError('该车辆已有 AP13 工位请求')
        self.waiting_for_workcell.append(robot)
        if self.owns_workcell:
            self.note('排队等待工位释放', robot=robot, holder=self.owns_workcell)
        else:
            self.grant_next_workcell()

    def grant_next_workcell(self):
        if self.waiting_for_workcell and self.owns_workcell is None:
            self.owns_workcell = self.waiting_for_workcell.popleft()
            self.note('工位授权', robot=self.owns_workcell, station=AP13)

    def move(self, name, stage, start, end, *, reverse=False, curved=False, via=()):
        if self.owns_workcell != name:
            raise RuntimeError('车辆没有 AP13 工位授权')
        self.wait(lambda: self.at(name, start), f'{name} 在 {start} 停稳', timeout=12)
        initial = len(self.sample[name]) - 1
        event = self.command('route', name, f'ap13-{name}-{stage}', end, 'arrived')
        self.wait(lambda: self.at(name, end), f'{name} 到 {end} 停稳', timeout=10)
        samples = self.sample[name][initial:]
        signed = 0.0
        for previous, current in zip(samples, samples[1:]):
            signed += ((current[1] - previous[1]) * math.cos(previous[3])
                       + (current[2] - previous[2]) * math.sin(previous[3]))
        heading_span = max(abs(angle_difference(row[3], samples[0][3])) for row in samples)
        expected_route = [start, *via, end]
        expected = sum(self.graph.edges[edge][1] for edge in zip(expected_route, expected_route[1:]))
        if ((-signed if reverse else signed) < expected - .65
                or (not curved and heading_span > .35)):
            raise RuntimeError(f'{stage} 的实测位移或朝向不符：{signed:.3f} m / {heading_span:.3f} rad')
        dispatch = next(value for value in self.events
                        if value['event'] == 'dispatched' and value.get('command_id') == event['command_id'])
        if dispatch.get('route') != expected_route:
            raise RuntimeError(f'实际授权路线不符：{dispatch}')
        self.note('驶达', robot=name, stage=stage, route=expected_route, reverse=reverse,
                  signed_odom_m=round(signed, 3), heading_span_rad=round(heading_span, 4),
                  map_pose=self.tracker.read(name)[0], command_id=event['command_id'])

    def operate_fork(self, name, action, cargo):
        assert self.owns_workcell == name
        self.wait(lambda: self.at(name, AP13), '装卸前确认停稳', timeout=10)
        initial = len(self.sample[name]) - 1
        result = self.command('actions', name, f'ap13-{name}-{action}', AP13, 'handling_done',
                              action=action, cargo_id=cargo)
        loaded = action == 'pickup'
        expected_height = .22 if loaded else 0
        samples = self.sample[name][initial:]
        assert result['loaded'] is loaded and result['cargo_id'] == cargo and result['station'] == AP13
        assert abs(result['joint_position'] - expected_height) < .015
        assert all(sample[4] < .04 and sample[5] < .08 for sample in samples), '装卸过程车辆未保持停稳'
        assert math.dist(samples[0][1:3], samples[-1][1:3]) < .04
        location = name if loaded else AP13
        self.wait(lambda: self.latest['actions']['cargo'].get(cargo, {}).get('location') == location,
                  '确认货物归属', timeout=8)
        self.note('装卸回执', robot=name, operation=action, joint_m=result['joint_position'],
                  cargo=cargo, location=location, command_id=result['command_id'])

    def release(self, name):
        if self.owns_workcell != name or not self.at(name, EXIT):
            raise RuntimeError('前车的工位清空证据缺失')
        pose = self.tracker.read(name)[0]
        inbound = self.graph.path_points([LM7, LM8, AP13])
        if not occupied_cells([pose]).isdisjoint(occupied_cells(inbound)):
            raise RuntimeError('前车仍占用 AP13 联运通道')
        self.wait(lambda: not self.latest['route']['active'] and not self.latest['traffic']['active'],
                  '执行端释放路权', timeout=8)
        self.owns_workcell = None
        self.note('工位释放', robot=name, exit_pose=pose)
        self.grant_next_workcell()

    def run(self):
        self.wait(lambda: {'route', 'actions', 'traffic'} <= self.latest.keys()
                  and self.route.get_subscription_count() and self.actions.get_subscription_count()
                  and all(self.at(name, station) for name, station in zip(self.names, (LM7, WAIT))),
                  'Gazebo 里程计、定位和执行器就绪', timeout=120)
        first = self.names[0]
        second = self.names[1] if len(self.names) == 2 else None
        cargo = 'AP13-逻辑货物'
        self.command('actions', 'station', 'ap13-stock', AP13, 'cargo_at_source', action='stock', cargo_id=cargo)
        self.request_workcell(first)
        if second:
            self.request_workcell(second)
        self.move(first, '取货前置', LM7, LM8, reverse=True)
        self.move(first, '倒入取货', LM8, AP13, reverse=True)
        self.operate_fork(first, 'pickup', cargo)
        self.move(first, '载货正出', AP13, LM8)
        self.move(first, '带载中转', LM8, LM7)
        assert self.latest['actions']['loads'].get(first) == cargo
        self.note('核对 LM7 带载', robot=first, station=LM7, cargo=cargo)
        self.move(first, '卸货前置', LM7, LM8, reverse=True)
        self.move(first, '倒入卸货', LM8, AP13, reverse=True)
        self.operate_fork(first, 'dropoff', cargo)
        self.move(first, '卸货后正出', AP13, LM8)
        self.move(first, '驶离车道', LM8, LM7)
        self.move(first, '驶离工位缓冲区', LM7, EXIT, curved=True, via=(EXIT_TURN,))
        self.release(first)
        if second:
            if self.owns_workcell != second:
                raise RuntimeError('释放后未按排队顺序授权后车')
            self.wait(lambda: self.at(second, WAIT), '后车仍在候车位，等待新鲜反馈', timeout=16)
            queued_at = next(r['wall_monotonic'] for r in self.results if r['action'] == '排队等待工位释放')
            waiting_samples = [row for row in self.sample[second] if row[0] >= queued_at]
            if not waiting_samples or any(row[4] >= .04 or row[5] >= .08 for row in waiting_samples):
                raise RuntimeError('后车排队期间未保持停稳')
            if any(event.get('robot') == second and event['event'] == 'dispatched' for event in self.events):
                raise RuntimeError('前车释放前后车已收到路线授权')
            self.note('核对后车停稳等待', robot=second, samples=len(waiting_samples),
                      max_linear_mps=max(row[4] for row in waiting_samples),
                      max_angular_rps=max(row[5] for row in waiting_samples))
            self.move(second, '后车获准驶向 LM7', WAIT, LM7, curved=True)
            self.move(second, '后车倒到前置点', LM7, LM8, reverse=True)
            self.move(second, '后车倒入 AP13', LM8, AP13, reverse=True)
            self.move(second, '后车正出 AP13', AP13, LM8)
            self.move(second, '后车回到 LM7', LM8, LM7)
            self.note('后车完成通行核对', robot=second, last_station=LM7)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--robots', type=int, choices=(1, 2), required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    fixture = selected_scene()
    if not fixture:
        parser.error('先设置专用场景 SIM_AP13_SCENE')
    rclpy.init()
    owner = DomainOwner('ap13-probe')
    probe = AP13Probe(args.robots, fixture)
    failure = None
    try:
        probe.run()
    except Exception as error:
        failure = str(error) or type(error).__name__
        print(f'FAIL: {failure}', flush=True)
    finally:
        args.report.write_text(json.dumps(dict(passed=failure is None, error=failure, operations=probe.results,
                                               ros_events=probe.events, odometry=probe.sample),
                                         ensure_ascii=False, indent=2), encoding='utf-8')
        probe.destroy_node()
        owner.close()
        rclpy.shutdown()
    return int(failure is not None)


if __name__ == '__main__':
    raise SystemExit(main())
