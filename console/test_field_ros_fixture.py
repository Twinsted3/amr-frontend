"""ROS 2 transport checks using a local action server and telemetry publishers."""

import os
from queue import Empty, Queue
import threading
import time
import unittest


from field.execution import RosEndpoints


ISOLATED = (os.environ.get('ROS_DOMAIN_ID') == '68'
            and os.environ.get('ROS_AUTOMATIC_DISCOVERY_RANGE') == 'LOCALHOST'
            and not os.environ.get('ROS_STATIC_PEERS'))

if ISOLATED:
    from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus, KeyValue
    from geometry_msgs.msg import PoseWithCovarianceStamped
    from nav_msgs.msg import Odometry
    from nav2_msgs.action import NavigateToPose
    from nav2_msgs.srv import LoadMap
    import rclpy
    from rclpy.action import ActionServer, CancelResponse, GoalResponse
    from rclpy.callback_groups import ReentrantCallbackGroup
    from rclpy.context import Context
    from rclpy.executors import MultiThreadedExecutor
    from rclpy.node import Node
    from std_srvs.srv import Empty as NoMotion
    from field.ros_adapter import Ros2FieldAdapter


class EndpointNamesTest(unittest.TestCase):
    def test_root_and_namespaced_endpoint_resolution(self):
        endpoints = RosEndpoints(odom='/odom', diagnostics='/nuodajia/diagnostics')
        self.assertEqual(endpoints.resolve('')['tf'], '/tf')
        self.assertEqual(endpoints.resolve('site/car')['odom'], '/odom')
        self.assertEqual(endpoints.resolve('site/car')['amcl_pose'], '/site/car/amcl_pose')
        with self.assertRaises(ValueError):
            endpoints.resolve('/bad//namespace')
        with self.assertRaises(ValueError):
            RosEndpoints(odom='~/private/odom')


@unittest.skipUnless(ISOLATED, 'requires isolated local ROS domain 68')
class RosTransportTest(unittest.TestCase):
    def setUp(self):
        self.context = Context()
        rclpy.init(context=self.context)
        namespace = f'field_fixture_{os.getpid()}'
        self.node = Node('fixture_vehicle', namespace=namespace, context=self.context)
        self.group = ReentrantCallbackGroup()
        self.odom = self.node.create_publisher(Odometry, 'odom', 10)
        self.pose = self.node.create_publisher(PoseWithCovarianceStamped, 'amcl_pose', 10)
        self.x, self.y = 2.0, 3.0
        self.publish_odom = self.publish_pose = True
        self.reject_goal = self.abort_goal = False
        self.goal_duration = 0.35
        self.goal_requests = self.map_requests = 0
        self.action = ActionServer(self.node, NavigateToPose, 'navigate_to_pose', self.execute,
                                   goal_callback=self.goal_request, cancel_callback=lambda _: CancelResponse.ACCEPT,
                                   callback_group=self.group)
        self.map_server = self.node.create_service(LoadMap, 'map_server/load_map', self.load,
                                                   callback_group=self.group)
        self.node.create_timer(0.05, self.telemetry, callback_group=self.group)
        self.executor = MultiThreadedExecutor(num_threads=3, context=self.context)
        self.executor.add_node(self.node)
        self.spin = threading.Thread(target=self.executor.spin, daemon=True)
        self.spin.start()
        self.addCleanup(self.close_peer)
        self.adapter = Ros2FieldAdapter('fixture', namespace)
        self.addCleanup(self.adapter.close)
        self.events = Queue()
        self.wait_state(lambda state: state['stopped'] and state['localization_valid']
                        and state['navigation_ready'] and state['map_service_ready'])

    def close_peer(self):
        self.executor.shutdown()
        self.spin.join()
        self.action.destroy()
        self.node.destroy_node()
        self.context.try_shutdown()

    def telemetry(self):
        stamp = self.node.get_clock().now().to_msg()
        if self.publish_odom:
            data = Odometry()
            data.header.stamp = stamp
            data.header.frame_id = 'odom'
            data.child_frame_id = 'base_link'
            data.pose.pose.orientation.w = 1.0
            self.odom.publish(data)
        if self.publish_pose:
            data = PoseWithCovarianceStamped()
            data.header.stamp = stamp
            data.header.frame_id = 'map'
            data.pose.pose.position.x, data.pose.pose.position.y = self.x, self.y
            data.pose.pose.orientation.w = 1.0
            self.pose.publish(data)

    def goal_request(self, request):
        self.goal_requests += 1
        return GoalResponse.REJECT if self.reject_goal or request.pose.header.frame_id != 'map' else GoalResponse.ACCEPT

    def execute(self, goal):
        feedback = NavigateToPose.Feedback()
        feedback.distance_remaining = 1.0
        feedback.current_pose = goal.request.pose
        feedback.navigation_time.nanosec = 50000000
        goal.publish_feedback(feedback)
        deadline = time.monotonic() + self.goal_duration
        while time.monotonic() < deadline:
            if goal.is_cancel_requested:
                goal.canceled()
                return NavigateToPose.Result()
            time.sleep(0.025)
        if self.abort_goal:
            goal.abort()
            result = NavigateToPose.Result()
            result.error_code = 1
            result.error_msg = 'fixture abort'
            return result
        self.x, self.y = goal.request.pose.pose.position.x, goal.request.pose.pose.position.y
        goal.succeed()
        return NavigateToPose.Result()

    def load(self, request, response):
        self.map_requests += 1
        if request.map_url.endswith('/slow.yaml'):
            time.sleep(0.4)
        if request.map_url.endswith('/reject.yaml'):
            response.result = LoadMap.Response.RESULT_INVALID_MAP_DATA
            return response
        response.result = LoadMap.Response.RESULT_SUCCESS
        response.map.header.frame_id = 'map'
        response.map.info.resolution = 0.1
        response.map.info.width = response.map.info.height = 2
        response.map.info.origin.orientation.w = 1.0
        response.map.data = [0, 0, 0, 0]
        return response

    def wait_state(self, ready, timeout=8, *, adapter=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            snapshot = (adapter or self.adapter).snapshot()
            if ready(snapshot):
                return snapshot
            time.sleep(0.05)
        self.fail(f'ROS state did not match: {snapshot}')

    def navigate(self, task):
        self.adapter.navigate(task, [3.0, 4.0, 0], lambda event, **fields: self.events.put((event, fields)))

    def event(self, event):
        seen = []
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                item, fields = self.events.get(timeout=0.1)
            except Empty:
                continue
            if event == item:
                return fields
            seen.append(item)
        self.fail(f'Expected {event}, got {seen}')

    def test_telemetry_navigation_accept_feedback_result_cancel_and_reject(self):
        self.assertEqual(self.adapter.snapshot()['pose'], [2.0, 3.0, 0.0])
        self.navigate('arrive')
        self.assertTrue(self.event('accepted')['goal_id'])
        self.assertEqual(self.event('feedback')['distance_remaining'], 1.0)
        self.event('succeeded')
        self.wait_state(lambda state: state['pose'] == [3.0, 4.0, 0.0] and not state['busy'])
        self.goal_duration = 2
        self.navigate('cancel')
        self.event('accepted')
        self.adapter.cancel('cancel')
        self.event('cancelled')
        self.reject_goal = True
        self.navigate('reject')
        self.event('rejected')
        self.reject_goal = False
        self.abort_goal = True
        self.goal_duration = 0.2
        self.navigate('abort')
        self.event('accepted')
        self.event('failed')

    def test_root_shadow_observes_remapped_endpoints_without_command_calls(self):
        namespace = self.node.get_namespace()
        diagnostics_topic = f'{namespace}_diagnostics'
        publisher = self.node.create_publisher(DiagnosticArray, diagnostics_topic, 10)
        diagnostics = DiagnosticArray(status=[DiagnosticStatus(values=[
            KeyValue(key='driver_started', value='true'),
            KeyValue(key='motor_ready', value='false'),
            KeyValue(key='terminal_stop', value='true'),
            KeyValue(key='zapi_error_code_decimal', value='42'),
        ])])
        self.node.create_timer(0.05, lambda: publisher.publish(diagnostics), callback_group=self.group)
        nomotion_calls = []

        def nomotion(request, response):
            nomotion_calls.append(request)
            return response

        nomotion_name = f'{namespace}_nomotion'
        self.node.create_service(NoMotion, nomotion_name, nomotion, callback_group=self.group)
        endpoints = RosEndpoints(odom=f'{namespace}/odom', amcl_pose=f'{namespace}/amcl_pose',
                                 diagnostics=diagnostics_topic,
                                 navigate_to_pose=f'{namespace}/navigate_to_pose',
                                 map_load=f'{namespace}/map_server/load_map',
                                 nomotion_update=nomotion_name,
                                 navigation_state=f'{namespace}/bt_navigator/get_state')
        shadow = Ros2FieldAdapter('shadow', '/', endpoints=endpoints, read_only=True)
        self.addCleanup(shadow.close)
        state = self.wait_state(lambda state: state['localization_valid'] and state['stopped']
                                and state['navigation_ready'] and state['map_service_ready']
                                and state['driver_state']['terminal_stop'] is True, adapter=shadow)
        self.assertEqual(state['namespace'], '/')
        self.assertEqual(state['endpoints']['tf'], '/tf')
        self.assertIs(state['accepts_commands'], False)
        self.assertEqual(state['diagnostics']['zapi_error_code_decimal'], '42')
        self.assertIs(state['driver_state']['motor_ready'], False)
        self.assertIsNone(state['driver_state']['fork_active'])
        self.assertIsNotNone(state['diagnostics_age_s'])
        for command in (lambda: shadow.navigate('forbidden', [3.0, 4.0, 0.0], lambda *_: None),
                        lambda: shadow.cancel('forbidden'), lambda: shadow.load_map('/forbidden.yaml')):
            with self.assertRaisesRegex(ValueError, '只读'):
                command()
        self.publish_pose = False
        self.wait_state(lambda state: state['online'] and not state['localization_valid'], adapter=shadow)
        self.assertEqual(nomotion_calls, [])
        self.assertEqual((self.goal_requests, self.map_requests), (0, 0))

    def test_localization_disconnect_and_map_receipt_failures(self):
        self.publish_pose = False
        self.wait_state(lambda state: state['online'] and not state['localization_valid'])
        with self.assertRaises(ValueError):
            self.navigate('unsafe-goal')
        result = self.adapter.load_map('/ok.yaml', timeout=3)
        self.assertEqual((result['frame_id'], result['width'], result['height']), ('map', 2, 2))
        self.assertFalse(self.adapter.snapshot()['localization_valid'])
        self.publish_pose = True
        self.wait_state(lambda state: state['localization_valid'])
        with self.assertRaisesRegex(ValueError, '拒绝换图'):
            self.adapter.load_map('/reject.yaml', timeout=3)
        with self.assertRaisesRegex(ValueError, '时限'):
            self.adapter.load_map('/slow.yaml', timeout=0.1)
        self.assertTrue(self.adapter.snapshot()['map_busy'])
        self.wait_state(lambda state: not state['map_busy'])
        self.publish_odom = False
        self.wait_state(lambda state: not state['online'] and not state['stopped'])


if __name__ == '__main__':
    unittest.main()
