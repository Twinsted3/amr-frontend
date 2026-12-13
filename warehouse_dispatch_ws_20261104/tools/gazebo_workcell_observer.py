"""Capture actual Gazebo odometry and ROS transfer results from a normal browser job."""
import json
import math
import sys
import time
from pathlib import Path

import rclpy
from nav_msgs.msg import Odometry
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import String

from warehouse_sim.ap13_scene import selected_scene
from warehouse_sim.route_graph import FORKLIFT_MODEL, RouteGraph, forklift_footprint
from warehouse_sim.workcell import FORK_TOLERANCE_M, POSITION_TOLERANCE_M, station_pose_matches


class Observer(Node):
    def __init__(self):
        super().__init__('workcell_transport_acceptance')
        self.events, self.samples, self.dispatch, self.hold_samples = [], [], [], []
        self.state = {}
        self.subs = [
            self.create_subscription(String, '/warehouse/status', self.on_warehouse, 100),
            self.create_subscription(String, '/dispatch/events', self.on_dispatch, 100),
            self.create_subscription(Odometry, '/agv01/odom', self.on_odom, 30),
        ]
        qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE)
        self.subs.append(self.create_subscription(String, '/dispatch/state', self.on_state, qos))

    def on_warehouse(self, message):
        self.events.append(dict(observed=time.monotonic(), **json.loads(message.data)))

    def on_dispatch(self, message):
        self.dispatch.append(dict(observed=time.monotonic(), **json.loads(message.data)))

    def on_odom(self, message):
        p, q = message.pose.pose.position, message.pose.pose.orientation
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.z * q.z + q.y * q.y))
        v = message.twist.twist
        self.samples.append((time.monotonic(), p.x, p.y, yaw, v.linear.x, abs(v.angular.z)))

    def on_state(self, message):
        self.state = json.loads(message.data)
        self.hold_samples.append((time.monotonic(), self.state.get('execution_adapter', {}).get('workcell_holds', {})))

    def latest_job(self):
        return next((job for job in self.state.get('jobs', {}).values() if job.get('goals') == ['AP13', 'AP_WORKCELL_DROP']), None)

    def wait(self, predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            rclpy.spin_once(self, timeout_sec=.08)
            if result := predicate():
                return result
        raise RuntimeError('timed out waiting for an accepted browser task and terminal scheduler receipt')

    def validate(self, job, graph):
        identity = job['id']
        assert job['state'] == 'DONE', job
        stages = [(event, next((other for other in self.events if other.get('command_id') == event.get('command_id')
                                and other['event'] == 'arrived'), None))
                  for event in self.events if event['event'] == 'dispatched' and event.get('workcell_phase')]
        operations = [event for event in self.events if event['event'] == 'handling_done' and event.get('cargo_id') == identity]
        stations = ('AP13', 'AP_WORKCELL_DROP')
        expected_stages = [(station, phase) for station in stations
                           for phase in ('maneuver', 'ingress', 'egress')
                           if phase != 'maneuver' or graph.workcells[station].maneuver]
        assert len(stages) == len(expected_stages) and len(operations) == 2, (stages, operations)
        summary = {'job_id': identity, 'elapsed_wall_s': round(stages[-1][1]['observed'] -
                   next(event['observed'] for event in self.dispatch if event['event'] == 'request_accepted'
                        and event.get('task_id') == identity), 3), 'moves': [], 'handling': []}
        for (motion, result), (station, phase) in zip(stages, expected_stages):
            profile = graph.workcells[station]
            assert result and result['stopped'] and station_pose_matches(graph, profile.goal(phase), result['pose']), result
            path = profile.nodes(phase)
            assert tuple(motion['route']) == path and motion['workcell_phase'] == phase, motion
            rows = [row for row in self.samples if motion['observed'] <= row[0] <= result['observed']]
            signed = sum((b[1]-a[1])*math.cos(a[3]) + (b[2]-a[2])*math.sin(a[3]) for a, b in zip(rows, rows[1:]))
            yaw_delta = max(abs(math.remainder(row[3]-rows[0][3], math.tau)) for row in rows)
            expected = sum(graph.edges[edge][1] for edge in zip(path, path[1:]))
            assert (signed if phase != 'ingress' else -signed) >= expected - 2 * POSITION_TOLERANCE_M, (station, signed)
            if phase == 'maneuver':
                approach = next(event for event in self.events if event['event'] == 'arrived'
                                and event.get('station') == profile.approach and event.get('workcell_phase') == 'approach')
                assert approach['stopped'] and approach['observed'] < motion['observed']
                assert station_pose_matches(graph, profile.approach, approach['pose'])
                turn = sum(math.remainder(b[3]-a[3], math.tau) for a, b in zip(rows, rows[1:]))
                smallest = min(abs(r[4]) / r[5] for r in rows if r[5] > .02)
                assert smallest >= forklift_footprint(FORKLIFT_MODEL).minimum_radius_m, smallest
                assert abs(turn + math.pi) < .25 and all(r[4] >= -.01 for r in rows), turn
                summary.setdefault('turns', []).append(dict(prepoint=profile.approach, stopped=approach['stopped'],
                                                           min_radius_m=round(smallest, 3),
                                                           degrees=round(math.degrees(turn), 2)))
            else:
                assert yaw_delta <= .35, (station, yaw_delta)
            holds = [hold.get('agv01', {}) for instant, hold in self.hold_samples if
                     motion['observed']+.5 <= instant <= result['observed']-.5]
            assert holds and all(hold.get('station') == station and hold.get('cargo_id') == identity for hold in holds), holds
            target = graph.stations[path[-1]]['pos']
            error = math.dist(result['pose'][:2], (target['x'], target['y']))
            summary['moves'].append(dict(station=station, phase=phase, route=path, map_pose=result['pose'],
                                         map_error_m=round(error, 4),
                                         signed_odom_m=round(signed, 3), yaw_span_rad=round(yaw_delta, 4),
                                         hold_samples=len(holds)))
        for operation, loaded in zip(operations, [True, False]):
            action = 'pickup' if loaded else 'dropoff'
            profile = graph.workcells[operation['station']]
            started = next(event for event in self.events if event['event'] == 'handling_accepted'
                           and event.get('command_id') == operation['command_id'])
            samples = [row for row in self.samples if started['observed'] <= row[0] <= operation['observed']]
            assert samples and all(abs(row[4]) < .04 and row[5] < .08 for row in samples)
            assert operation['loaded'] is loaded and abs(operation['joint_position'] - profile.fork_height(action)) < FORK_TOLERANCE_M
            summary['handling'].append(dict(station=operation['station'], action=action,
                                            joint_m=operation['joint_position'], stopped_samples=len(samples), loaded=loaded))
        for station in stations:
            cleared = next(event for event in self.dispatch if event['event'] == 'workstation_released'
                           and event.get('station') == station and event.get('task_id') == identity)
            arrival = next(result for (_, result), key in zip(stages, expected_stages) if key == (station, 'egress'))
            assert cleared['observed'] + .15 >= arrival['observed']
        assert self.state['handling']['cargo'][identity] == dict(location='AP_WORKCELL_DROP', delivered=True)
        assert not self.state['execution_adapter']['workcell_holds']
        assert not self.state['workstations']
        return summary


if __name__ == '__main__':
    rclpy.init()
    observer = Observer()
    result = {}
    output = Path(sys.argv[1])
    try:
        observer.wait(lambda: observer.state.get('durability', {}).get('adapters_ready'), 50)
        print('OBSERVING: Adapters ready for browser transfer AP13 -> AP_WORKCELL_DROP', flush=True)
        interactive = '--interactive' in sys.argv
        if interactive:
            observer.wait(observer.latest_job, 3600)
        job = observer.wait(lambda: job if (job := observer.latest_job()) and job['state'] in ('DONE','FAILED','CANCELLED') else None,
                            420 if interactive else 200)
        observer.wait(lambda: not observer.state['execution_adapter']['workcell_holds'], 3)
        result = observer.validate(job, RouteGraph(selected_scene()['dispatch_smap']))
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    finally:
        output.write_text(json.dumps(dict(summary=result, warehouse=observer.events, dispatch=observer.dispatch,
                                          odometry=observer.samples, holds=observer.hold_samples, final=observer.state),
                                    ensure_ascii=False, indent=2))
        observer.destroy_node()
        rclpy.shutdown()

