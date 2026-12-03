"""One namespaced ROS 2 and Nav2 endpoint for the field console."""

from collections.abc import Sequence
from dataclasses import dataclass
import math
from threading import Event, RLock, Thread
import time

from action_msgs.msg import GoalStatus
from diagnostic_msgs.msg import DiagnosticArray
from geometry_msgs.msg import PoseWithCovarianceStamped
from lifecycle_msgs.msg import State
from lifecycle_msgs.srv import GetState
from nav_msgs.msg import Odometry
from nav2_msgs.action import NavigateToPose
from nav2_msgs.srv import LoadMap
import rclpy
from rclpy.action import ActionClient
from rclpy.clock import Clock, ClockType
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.parameter import Parameter
from rclpy.qos import qos_profile_sensor_data
from rclpy.signals import SignalHandlerOptions
from rclpy.time import Time
from std_srvs.srv import Empty
from tf2_ros import Buffer, TransformException, TransformListener

from .execution import (FieldSnapshot, LoadedMap, NavigationCallback,
                        RosEndpoints, ros_namespace)


_FRESH_S = 2.0
_STILL_S = 0.2
_DRIVER_FLAGS = ('driver_started', 'motor_ready', 'terminal_stop', 'fork_active',
                 'fork_control_enabled')
_DRIVER_KEYS = {*_DRIVER_FLAGS, 'fork_direction', 'wheel_speed_feedback_age_ms',
                'steering_position_feedback_age_ms', 'zapi_error_code_decimal',
                'buke_error_code_decimal'}


def _stamp_ns(stamp):
    return stamp.sec * 1_000_000_000 + stamp.nanosec


def _xy_yaw(position, orientation):
    x, y = position.x, position.y
    quaternion = [orientation.x, orientation.y, orientation.z, orientation.w]
    if not all(math.isfinite(value) for value in [x, y, *quaternion]):
        raise ValueError("ROS 位姿包含非有限数值")
    magnitude = math.hypot(*quaternion)
    if not 0.95 <= magnitude <= 1.05:
        raise ValueError("ROS 位姿四元数无效")
    qx, qy, qz, qw = (value / magnitude for value in quaternion)
    yaw = math.atan2(2 * (qw * qz + qx * qy), 1 - 2 * (qy * qy + qz * qz))
    return [x, y, yaw]


@dataclass
class _Navigation:
    task_id: str
    callback: NavigationCallback
    handle: object = None
    cancel_requested: bool = False


@dataclass
class _MapRequest:
    done: Event
    result: LoadedMap | None = None
    error: str | None = None


class Ros2FieldAdapter:
    """Keep ROS callbacks on a private executor and expose data to HTTP threads."""

    def __init__(self, vehicle_id: str, namespace: str, *, use_sim_time: bool = False,
                 endpoints: RosEndpoints | None = None, read_only: bool = False):
        self._namespace = ros_namespace(namespace)
        self._endpoints = (endpoints or RosEndpoints()).resolve(self._namespace)
        self._read_only = read_only
        self._vehicle_id = vehicle_id
        self._lock = RLock()
        self._closed = False
        self._active = None
        self._pending_map = None
        self._fault = None
        self._odom_at = 0.0
        self._odom_stamp = 0
        self._body_frame = ""
        self._velocity = None
        self._still_since = None
        self._still_confirmed = False
        self._amcl_pose = None
        self._amcl_stamp = 0
        self._map_pose = None
        self._map_pose_stamp = 0
        self._pose_after = 0
        self._diag_at = 0.0
        self._diagnostics = {}
        self._nomotion_future = None
        self._nomotion_at = 0.0
        self._lifecycle_future = None
        self._lifecycle_at = 0.0
        self._lifecycle_active = False

        self._context = Context()
        rclpy.init(args=[], context=self._context, signal_handler_options=SignalHandlerOptions.NO)
        self._node = Node(
            "amr_field_console_adapter",
            namespace=self._namespace,
            context=self._context,
            parameter_overrides=[Parameter("use_sim_time", value=use_sim_time)],
        )
        self._tf = Buffer(node=self._node)
        names = self._endpoints
        self._tf_listener = TransformListener(
            self._tf, self._node, tf_topic=names['tf'], tf_static_topic=names['tf_static']
        )
        self._node.create_subscription(Odometry, names['odom'], self._on_odom, qos_profile_sensor_data)
        self._node.create_subscription(
            PoseWithCovarianceStamped, names['amcl_pose'], self._on_amcl, qos_profile_sensor_data
        )
        self._node.create_subscription(
            DiagnosticArray, names['diagnostics'], self._on_diagnostics, qos_profile_sensor_data
        )
        self._navigator = ActionClient(self._node, NavigateToPose, names['navigate_to_pose'])
        self._map_server = self._node.create_client(LoadMap, names['map_load'])
        self._nomotion = None if read_only else self._node.create_client(Empty, names['nomotion_update'])
        self._lifecycle = self._node.create_client(GetState, names['navigation_state'])
        self._node.create_timer(0.1, self._tick, clock=Clock(clock_type=ClockType.STEADY_TIME))
        self._executor = SingleThreadedExecutor(context=self._context)
        self._executor.add_node(self._node)
        self._thread = Thread(target=self._executor.spin, name="amr-field-ros", daemon=True)
        self._thread.start()

    def _fresh_stamp(self, stamp, now_ns):
        return stamp > 0 and -1.0 <= (now_ns - stamp) / 1e9 <= _FRESH_S

    def _on_odom(self, msg):
        now = time.monotonic()
        stamp = _stamp_ns(msg.header.stamp)
        ros_now = self._node.get_clock().now().nanoseconds
        twist = msg.twist.twist
        linear = math.hypot(twist.linear.x, twist.linear.y, twist.linear.z)
        angular = math.hypot(twist.angular.x, twist.angular.y, twist.angular.z)
        if not self._fresh_stamp(stamp, ros_now) or not math.isfinite(linear + angular):
            return
        with self._lock:
            if stamp <= self._odom_stamp and now - self._odom_at <= _FRESH_S:
                return
            if now - self._odom_at > _FRESH_S or linear > 0.02 or angular > 0.04:
                self._still_since = None
                self._still_confirmed = False
            if linear <= 0.02 and angular <= 0.04:
                if self._still_since is None:
                    self._still_since = now
                self._still_confirmed = now - self._still_since >= _STILL_S
            self._odom_at = now
            self._odom_stamp = stamp
            self._body_frame = msg.child_frame_id
            self._velocity = {"linear": linear, "angular": angular}

    def _on_amcl(self, msg):
        stamp = _stamp_ns(msg.header.stamp)
        now_ns = self._node.get_clock().now().nanoseconds
        if msg.header.frame_id != "map" or not self._fresh_stamp(stamp, now_ns):
            return
        try:
            pose = _xy_yaw(msg.pose.pose.position, msg.pose.pose.orientation)
        except ValueError:
            return
        with self._lock:
            if self._pending_map is None and stamp > max(self._amcl_stamp, self._pose_after):
                self._amcl_pose = pose
                self._amcl_stamp = stamp

    def _on_diagnostics(self, msg):
        diagnostics = {
            entry.key: entry.value for status in msg.status for entry in status.values
            if entry.key in _DRIVER_KEYS
        }
        if not diagnostics:
            return
        with self._lock:
            self._diag_at = time.monotonic()
            self._diagnostics = diagnostics

    def _refresh_pose(self, ros_now):
        if self._pending_map is not None or self._amcl_pose is None:
            self._map_pose = None
            return
        if self._body_frame:
            try:
                transform = self._tf.lookup_transform("map", self._body_frame, Time())
                stamp = _stamp_ns(transform.header.stamp)
                if stamp > self._pose_after and self._fresh_stamp(stamp, ros_now):
                    self._map_pose = _xy_yaw(
                        transform.transform.translation, transform.transform.rotation
                    )
                    self._map_pose_stamp = stamp
                    return
            except (TransformException, ValueError):
                pass
        self._map_pose = self._amcl_pose
        self._map_pose_stamp = self._amcl_stamp

    def _odom_fresh(self, now, ros_now):
        return now - self._odom_at <= _FRESH_S and self._fresh_stamp(self._odom_stamp, ros_now)

    def _navigation_ready(self, now):
        if not self._navigator.server_is_ready():
            return False
        if self._lifecycle.service_is_ready():
            return self._lifecycle_active and now - self._lifecycle_at <= _FRESH_S
        return True

    def snapshot(self) -> FieldSnapshot:
        with self._lock:
            now = time.monotonic()
            ros_now = self._node.get_clock().now().nanoseconds if not self._closed else 0
            odom_publishers = self._node.count_publishers(self._endpoints['odom']) if not self._closed else 0
            pose_publishers = self._node.count_publishers(self._endpoints['amcl_pose']) if not self._closed else 0
            duplicate = odom_publishers > 1 or pose_publishers > 1
            odom_fresh = odom_publishers == 1 and not duplicate and self._odom_fresh(now, ros_now)
            last = max(self._odom_at, self._diag_at)
            age = now - last if last else None
            localized = (
                odom_fresh and self._pending_map is None and self._map_pose is not None
                and self._fresh_stamp(self._map_pose_stamp, ros_now)
            )
            diagnostics_fresh = bool(self._diag_at) and now - self._diag_at <= _FRESH_S
            diagnostics = dict(self._diagnostics) if diagnostics_fresh else {}
            driver_state = {key: {'true': True, 'false': False}.get(diagnostics.get(key, '').lower())
                            for key in _DRIVER_FLAGS}
            return {
                "id": self._vehicle_id,
                "accepts_commands": not self._read_only and not self._closed,
                "namespace": self._namespace,
                "endpoints": dict(self._endpoints),
                "online": not self._closed and (odom_fresh or diagnostics_fresh),
                "localization_valid": localized,
                "stopped": odom_fresh and self._still_confirmed,
                "pose": list(self._map_pose) if localized else None,
                "velocity": dict(self._velocity) if odom_fresh else None,
                "navigation_ready": not self._closed and self._navigation_ready(now),
                "map_service_ready": not self._closed and self._map_server.service_is_ready(),
                "age_s": round(age, 3) if age is not None else None,
                "odom_age_s": round(now - self._odom_at, 3) if self._odom_at else None,
                "localization_age_s": (round(max(0, (ros_now - self._map_pose_stamp) / 1e9), 3)
                                       if self._map_pose_stamp and not self._closed else None),
                "diagnostics_age_s": round(now - self._diag_at, 3) if self._diag_at else None,
                "diagnostics": diagnostics,
                "driver_state": driver_state,
                "busy": self._active is not None or self._pending_map is not None,
                "map_busy": self._pending_map is not None,
                "goal_task_id": self._active.task_id if self._active else None,
                "fault": "同一车辆命名空间有多个里程计或定位发布者" if duplicate else self._fault,
            }

    def _tick(self):
        with self._lock:
            if self._closed:
                return
            now = time.monotonic()
            ros_now = self._node.get_clock().now().nanoseconds
            self._refresh_pose(ros_now)
            if self._lifecycle.service_is_ready() and now - self._lifecycle_at >= 0.5:
                if self._lifecycle_future is None or self._lifecycle_future.done():
                    self._lifecycle_future = self._lifecycle.call_async(GetState.Request())
                    self._lifecycle_future.add_done_callback(self._on_lifecycle)
            if (self._nomotion is not None and self._pending_map is None
                    and self._odom_fresh(now, ros_now) and not self._fresh_stamp(self._amcl_stamp, ros_now)
                    and self._nomotion.service_is_ready() and now - self._nomotion_at >= 0.75):
                if self._nomotion_future is None or self._nomotion_future.done():
                    self._nomotion_future = self._nomotion.call_async(Empty.Request())
                    self._nomotion_at = now

    def _on_lifecycle(self, future):
        with self._lock:
            try:
                self._lifecycle_active = future.result().current_state.id == State.PRIMARY_STATE_ACTIVE
            except Exception:
                self._lifecycle_active = False
            self._lifecycle_at = time.monotonic()

    def _require_commands(self):
        if self._read_only:
            raise ValueError("只读联调配置禁止发送车端命令")

    def navigate(self, task_id: str, pose: Sequence[float], callback: NavigationCallback) -> None:
        self._require_commands()
        try:
            x, y, yaw = (float(value) for value in pose)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("导航目标应包含 x、y、yaw") from exc
        if not all(math.isfinite(value) for value in (x, y, yaw)):
            raise ValueError("导航目标坐标无效")

        with self._lock:
            telemetry = self.snapshot()
            if self._closed or telemetry["busy"]:
                raise ValueError("ROS 2 执行器不可用或仍持有活动请求")
            if not all(telemetry[key] for key in ("stopped", "localization_valid", "navigation_ready")):
                raise ValueError("车端须定位有效并停稳，且 Nav2 已就绪")
            goal = NavigateToPose.Goal()
            goal.pose.header.frame_id = "map"
            goal.pose.header.stamp = self._node.get_clock().now().to_msg()
            goal.pose.pose.position.x = x
            goal.pose.pose.position.y = y
            goal.pose.pose.orientation.z = math.sin(yaw / 2)
            goal.pose.pose.orientation.w = math.cos(yaw / 2)
            navigation = _Navigation(task_id, callback)
            self._active = navigation
            self._fault = None
            try:
                future = self._navigator.send_goal_async(
                    goal, feedback_callback=lambda message: self._on_feedback(navigation, message)
                )
            except Exception as exc:
                self._active = None
                raise RuntimeError("无法确认 Nav2 导航目标是否发出") from exc
            future.add_done_callback(lambda response: self._on_acceptance(navigation, response))

    def _notify(self, navigation, event, **fields):
        try:
            navigation.callback(event, **fields)
        except Exception as exc:
            self._node.get_logger().error(f"调度回执处理失败：{exc}")

    @staticmethod
    def _goal_id(navigation):
        return bytes(navigation.handle.goal_id.uuid).hex()

    def _on_acceptance(self, navigation, future):
        with self._lock:
            if self._closed or self._active is not navigation:
                return
            try:
                navigation.handle = future.result()
            except Exception:
                self._fault = "导航目标接单结果未知"
                event = "unknown"
                fields = {"reason": self._fault}
            else:
                if not navigation.handle.accepted:
                    self._active = None
                    event = "rejected"
                    fields = {"reason": "Nav2 拒绝接单"}
                else:
                    event = "accepted"
                    fields = {"goal_id": self._goal_id(navigation)}
        self._notify(navigation, event, **fields)
        if event != "accepted":
            return

        error = None
        with self._lock:
            if self._closed or self._active is not navigation:
                return
            try:
                result = navigation.handle.get_result_async()
                result.add_done_callback(lambda response: self._on_result(navigation, response))
            except Exception:
                self._fault = "无法订阅 Nav2 导航终态"
                error = self._fault
            if navigation.cancel_requested:
                try:
                    self._dispatch_cancel(navigation)
                except ValueError as exc:
                    cancel_error = str(exc)
                else:
                    cancel_error = None
            else:
                cancel_error = None
        if cancel_error:
            self._notify(navigation, "cancel_rejected", reason=cancel_error)
        if error:
            self._notify(navigation, "unknown", reason=error)

    def _on_feedback(self, navigation, message):
        with self._lock:
            if self._closed or self._active is not navigation or navigation.handle is None:
                return
        feedback = message.feedback
        fields = {}
        if math.isfinite(feedback.distance_remaining) and feedback.distance_remaining >= 0:
            fields["distance_remaining"] = feedback.distance_remaining
        if feedback.current_pose.header.frame_id == "map":
            try:
                pose = feedback.current_pose.pose
                fields["pose"] = _xy_yaw(pose.position, pose.orientation)
            except ValueError:
                pass
        self._notify(navigation, "feedback", **fields)

    def _on_result(self, navigation, future):
        with self._lock:
            if self._closed or self._active is not navigation:
                return
            try:
                response = future.result()
                status = response.status
                error_code = response.result.error_code
            except Exception:
                self._fault = "未收到有效的 Nav2 导航终态"
                event = "unknown"
                fields = {"reason": self._fault}
            else:
                fields = {"goal_id": self._goal_id(navigation), "status": status, "error_code": error_code}
                if status == GoalStatus.STATUS_SUCCEEDED and error_code == 0:
                    event = "succeeded"
                elif status == GoalStatus.STATUS_CANCELED:
                    event = "cancelled"
                elif status in (GoalStatus.STATUS_ABORTED, GoalStatus.STATUS_SUCCEEDED):
                    event = "failed"
                    fields["reason"] = response.result.error_msg or f"Nav2 导航失败（{error_code}）"
                else:
                    event = "unknown"
                    self._fault = f"Nav2 导航终态未知（状态码 {status}）"
                    fields["reason"] = self._fault
                if event != "unknown":
                    self._active = None
                    self._fault = None
        self._notify(navigation, event, **fields)

    def cancel(self, task_id: str) -> None:
        self._require_commands()
        with self._lock:
            navigation = self._active
            if self._closed or navigation is None or navigation.task_id != task_id:
                raise ValueError("当前没有此任务的 ROS 2 导航目标")
            if navigation.cancel_requested:
                return
            navigation.cancel_requested = True
            if navigation.handle is not None:
                self._dispatch_cancel(navigation)

    def _dispatch_cancel(self, navigation):
        try:
            future = navigation.handle.cancel_goal_async()
        except Exception:
            navigation.cancel_requested = False
            raise ValueError("无法发送 Nav2 取消请求") from None
        future.add_done_callback(lambda response: self._on_cancel_reply(navigation, response))

    def _on_cancel_reply(self, navigation, future):
        with self._lock:
            if self._closed or self._active is not navigation:
                return
            try:
                response = future.result()
                goal_uuid = navigation.handle.goal_id.uuid
                accepted = any(item.goal_id.uuid == goal_uuid for item in response.goals_canceling)
            except Exception:
                accepted = False
            if accepted:
                return
            navigation.cancel_requested = False
        self._notify(navigation, "cancel_rejected", reason="Nav2 未确认取消请求，继续等待目标终态")

    def load_map(self, path: str, timeout: float = 12) -> LoadedMap:
        self._require_commands()
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Nav2 地图路径不能为空")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("地图响应超时应为正数")
        with self._lock:
            telemetry = self.snapshot()
            if self._closed or telemetry["busy"] or not telemetry["stopped"]:
                raise ValueError("换图要求车端在线、停稳且无活动请求")
            if not telemetry["map_service_ready"]:
                raise ValueError("Nav2 换图服务未就绪")
            pending = _MapRequest(Event())
            self._pending_map = pending
            self._fault = None
            request = LoadMap.Request(map_url=path)
            try:
                future = self._map_server.call_async(request)
            except Exception as exc:
                self._pending_map = None
                raise ValueError("无法发送 Nav2 换图请求") from exc
            future.add_done_callback(lambda response: self._on_map_reply(pending, response))

        if not pending.done.wait(timeout):
            with self._lock:
                if not pending.done.is_set():
                    self._fault = "未在时限内收到 Nav2 换图回执"
                    raise ValueError(self._fault)
        if pending.error or pending.result is None:
            raise ValueError(pending.error or "未收到可确认的 Nav2 地图回执")
        return pending.result

    def _on_map_reply(self, pending, future):
        with self._lock:
            if self._closed or self._pending_map is not pending:
                return
            try:
                response = future.result()
                result_code = response.result
            except Exception:
                self._fault = "Nav2 换图执行结果未知"
                pending.error = self._fault
                pending.done.set()
                return

            self._pending_map = None
            self._fault = None
            if result_code == LoadMap.Response.RESULT_SUCCESS:
                self._amcl_pose = self._map_pose = None
                self._amcl_stamp = self._map_pose_stamp = 0
                self._pose_after = self._node.get_clock().now().nanoseconds
                try:
                    grid = response.map
                    info = grid.info
                    if (grid.header.frame_id != "map" or info.width <= 0 or info.height <= 0
                            or not math.isfinite(info.resolution) or info.resolution <= 0
                            or len(grid.data) != info.width * info.height):
                        raise ValueError("Nav2 返回的地图栅格元数据无效")
                    pending.result = {
                        "frame_id": grid.header.frame_id,
                        "resolution": info.resolution,
                        "width": info.width,
                        "height": info.height,
                        "origin": _xy_yaw(info.origin.position, info.origin.orientation),
                    }
                except ValueError as exc:
                    pending.error = str(exc)
            else:
                pending.error = f"Nav2 拒绝换图（响应码 {result_code}）"
            pending.done.set()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._pending_map is not None:
                self._pending_map.error = "ROS 2 执行器已关闭，换图结果未知"
                self._pending_map.done.set()
        self._executor.shutdown()
        self._thread.join()
        self._node.destroy_node()
        self._context.try_shutdown()
