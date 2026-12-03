"""Single-vehicle field execution interface used by the console."""

from collections.abc import Sequence
from dataclasses import dataclass, fields
import re
from typing import Literal, Protocol, TypedDict


NavigationEvent = Literal['accepted', 'rejected', 'feedback', 'succeeded',
                          'failed', 'cancelled', 'cancel_rejected', 'unknown']


class NavigationCallback(Protocol):
    def __call__(self, event: NavigationEvent, **data: object) -> None: ...


class LoadedMap(TypedDict):
    frame_id: str
    resolution: float
    width: int
    height: int
    origin: list[float]


class FieldSnapshot(TypedDict):
    id: str
    accepts_commands: bool
    namespace: str
    endpoints: dict[str, str]
    online: bool
    localization_valid: bool
    stopped: bool
    pose: list[float] | None
    velocity: dict[str, float] | None
    navigation_ready: bool
    map_service_ready: bool
    age_s: float | None
    odom_age_s: float | None
    localization_age_s: float | None
    diagnostics_age_s: float | None
    diagnostics: dict[str, str]
    driver_state: dict[str, bool | None]
    busy: bool
    map_busy: bool
    goal_task_id: str | None
    fault: str | None


class FieldExecution(Protocol):
    """Asynchronous goal receipts and synchronous observation/map confirmation.

    ``accepts_commands`` describes the deployment policy. Action and service
    readiness identify discovered endpoints and never grant permission by themselves.
    Callbacks carry a transport goal ID on acceptance and the final transport result
    where available. Unknown receipts must not be reported as completion.
    """

    def snapshot(self) -> FieldSnapshot: ...

    def navigate(self, task_id: str, pose: Sequence[float], callback: NavigationCallback) -> None: ...

    def cancel(self, task_id: str) -> None: ...

    def load_map(self, path: str, timeout: float = 12) -> LoadedMap: ...

    def close(self) -> None: ...


_GRAPH_NAME = re.compile(r'/?[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*')


def ros_namespace(namespace: str) -> str:
    if namespace in ('', '/'):
        return '/'
    if not isinstance(namespace, str) or not _GRAPH_NAME.fullmatch(namespace):
        raise ValueError('ROS 2 命名空间必须是根命名空间或合法相对/绝对名称')
    return '/' + namespace.lstrip('/')


@dataclass(frozen=True)
class RosEndpoints:
    """Configured ROS 2 names. Absolute names are independent of the vehicle namespace."""

    odom: str = 'odom'
    amcl_pose: str = 'amcl_pose'
    diagnostics: str = 'nuodajia/diagnostics'
    tf: str = 'tf'
    tf_static: str = 'tf_static'
    navigate_to_pose: str = 'navigate_to_pose'
    map_load: str = 'map_server/load_map'
    nomotion_update: str = 'request_nomotion_update'
    navigation_state: str = 'bt_navigator/get_state'

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not isinstance(value, str) or not _GRAPH_NAME.fullmatch(value):
                raise ValueError(f'ROS 2 接口 {field.name} 须为合法的相对或绝对名称')

    def resolve(self, namespace: str) -> dict[str, str]:
        prefix = ros_namespace(namespace).rstrip('/')
        resolved = {}
        for field in fields(self):
            name = getattr(self, field.name)
            resolved[field.name] = name if name.startswith('/') else f'{prefix}/{name}'
        return resolved
