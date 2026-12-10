"""Contract for the replaceable single-vehicle site adapter."""

from importlib import import_module
import json
import os
from pathlib import Path
import re
from typing import Protocol, TypedDict, runtime_checkable


IDENTITY = re.compile(r'[\w.-]{1,64}', re.ASCII)


class VehicleSnapshot(TypedDict, total=False):
    id: str
    age_s: float
    online: bool
    pose: list[float] | None
    stopped: bool
    localization_valid: bool
    control_owned: bool
    driver_ready: bool
    safety_ready: bool
    accepts_commands: bool
    navigation_ready: bool
    map_service_ready: bool
    site_warehouse: str
    warehouse: str | None
    map_version: int | None
    goal_task_id: str | None


class GoalReceipt(TypedDict, total=False):
    task_id: str
    warehouse: str
    map_version: int
    state: str
    detail: str
    feedback: dict


@runtime_checkable
class SiteExecution(Protocol):
    """Bounded calls with stable identities. Map stage/activate alone proves no result.

    The vehicle reports its commissioned physical site separately from its loaded map.
    Pose is in the loaded map frame, in metres and radians. Use fresh samples, bound
    command IDs to site and version, and query the vehicle's durable command outcome.
    Staging must validate the SMAP-to-vehicle asset pairing in the commissioned frame
    before accepting the asset. Never advertise an active version until it is loaded.
    Vehicle-side independent stop and control arbitration remain adapter dependencies.
    """

    def snapshot(self) -> VehicleSnapshot: ...
    def send_goal(self, task_id: str, pose: list[float], warehouse: str, map_version: int) -> GoalReceipt: ...
    def query_goal(self, task_id: str) -> GoalReceipt | None: ...
    def cancel_goal(self, task_id: str) -> GoalReceipt: ...
    def stage_map(self, warehouse: str, map_version: int, document: dict) -> None: ...
    def activate_map(self, warehouse: str, map_version: int) -> None: ...
    def close(self) -> None: ...


def load_site_config(path: Path, *, allow_fixture=True) -> tuple[str, bool, SiteExecution]:
    """Load a trusted, operator-selected local Python provider at server startup."""
    with path.open(encoding='utf-8-sig') as source:
        config = json.loads(source.read(65_537))
    if not isinstance(config, dict) or config.keys() - {'vehicle_id', 'allow_commands', 'provider', 'options'}:
        raise ValueError('车端配置字段无效')
    identity, provider = config.get('vehicle_id'), config.get('provider')
    options, writable = config.get('options', {}), config.get('allow_commands', False)
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        raise ValueError('车端配置缺少有效 vehicle_id')
    if (not isinstance(provider, str)
            or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*', provider, re.ASCII)):
        raise ValueError('provider 须为可信本地 Python 模块及工厂名，例如 field.site_fixture:create_http_adapter')
    if not isinstance(options, dict) or type(writable) is not bool:
        raise ValueError('options 须为对象，allow_commands 须为布尔值')
    module, factory = provider.split(':')
    if not allow_fixture and module == 'field.site_fixture':
        raise ValueError('实车部署禁止接入测试车端')
    build = getattr(import_module(module), factory, None)
    if not callable(build):
        raise ValueError('找不到配置中的车端适配器工厂')
    adapter = build(identity, options)
    if not isinstance(adapter, SiteExecution):
        close = getattr(adapter, 'close', None)
        if callable(close):
            close()
        raise ValueError('车端适配器未实现 SiteExecution 接口')
    return identity, writable, adapter


def lock_site_database(path: Path):
    """Keep two server processes from sending different goals using one ledger."""
    lock = path.with_name(path.name + '.site-lock').open('a+b')
    try:
        if os.name == 'nt':
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        lock.close()
        raise ValueError('此现场数据库已有运行中的控制台') from error
    return lock
