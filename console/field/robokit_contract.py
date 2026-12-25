"""Forklift RPC register. IDs are directions, not arithmetic. No vendor files at runtime."""
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Rpc:
    page: int
    channel: int
    reply: int
    name: str
    group: str
    writes: bool


_registry = {}


def _register(channel, group, reads=(), writes=()):
    for writable, rows in ((False, reads), (True, writes)):
        for page, request, reply, name in rows:
            if request in _registry:
                raise ValueError(f'duplicate RPC {request}')
            _registry[request] = Rpc(page, channel, reply, name, group, writable)


# The ordinary fleet only gets explicitly commissioned operations. The port is
# never a permission; even the 19204 status service has state-changing RPCs.
_register(
    19204,
    'core',
    (
        (18, 1000, 11000, 'identity'),
        (20, 1004, 11004, 'pose'),
        (21, 1005, 11005, 'velocity'),
        (22, 1006, 11006, 'blockage'),
        (24, 1007, 11007, 'battery'),
        (28, 1025, 11025, 'scan_status'),
        (30, 1012, 11012, 'emergency'),
        (36, 1020, 11020, 'navigation'),
        (37, 1110, 11110, 'segments'),
        (38, 1021, 11021, 'localization'),
        (39, 1022, 11022, 'map_status'),
        (41, 1028, 11028, 'fork_status'),
        (43, 1050, 11050, 'alarms'),
        (47, 1060, 11060, 'owner'),
        (48, 1300, 11300, 'maps'),
        (49, 1301, 11301, 'stations'),
        (50, 1302, 11302, 'map_tokens'),
    ),
)
_register(
    19205,
    'core',
    writes=(
        (95, 2000, 12000, 'stop'),
        (97, 2002, 12002, 'relocate'),
        (98, 2004, 12004, 'cancel_location'),
        (99, 2010, 12010, 'jog'),
        (100, 2022, 12022, 'load_map'),
    ),
)
_register(
    19206,
    'core',
    writes=(
        (106, 3066, 13066, 'move_list'),
        (107, 3055, 13055, 'translate'),
        (108, 3056, 13056, 'turn'),
        (109, 3058, 13058, 'arc'),
        (112, 3001, 13001, 'pause'),
        (113, 3002, 13002, 'resume'),
        (114, 3003, 13003, 'stop_debug'),
        (119, 3067, 13067, 'clear_navigation'),
    ),
)
_register(
    19207,
    'core',
    ((141, 4011, 14011, 'download_map'),),
    (
        (122, 4010, 14010, 'upload_map'),
        (123, 4005, 14005, 'acquire'),
        (124, 4006, 14006, 'release'),
        (154, 4009, 14009, 'clear_errors'),
    ),
)
_register(
    19210,
    'core',
    writes=(
        (170, 6041, 16041, 'stop_fork'),
        (172, 6004, 16004, 'soft_stop'),
        (177, 6005, 16005, 'charge_relay'),
        (179, 6040, 16040, 'set_height'),
        (213, 6100, 16100, 'start_scan'),
        (214, 6101, 16101, 'end_scan'),
    ),
)
_register(19301, 'core', writes=((223, 9300, 19300, 'session_push'),))

_register(
    19204,
    'diagnostics',
    (
        (19, 1002, 11002, 'runtime'),
        (29, 1011, 11011, 'areas'),
        (44, 1100, 11100, 'summary'),
        (45, 1101, 11101, 'motion_summary'),
        (46, 1102, 11102, 'power_summary'),
        (55, 1400, 11400, 'parameters'),
        (56, 1500, 11500, 'model'),
        (85, 1001, 11001, 'clients'),
        (86, 1008, 11008, 'brake'),
        (90, 1026, 11026, 'task_list'),
        (92, 1061, 11061, 'ownership_history'),
    ),
)
_register(19204, 'calibration_inventory', ((52, 1509, 11509, 'calibration_devices'),))
_register(19204, 'robot_calibration', ((53, 1510, 11510, 'robot_calibration_status'),))
_register(19204, 'camera_images', ((57, 1668, 11668, 'camera_image'),))
_register(
    19204,
    'sensors',
    (
        (23, 1018, 11018, 'encoders'),
        (26, 1040, 11040, 'motors'),
        (27, 1009, 11009, 'lasers'),
        (32, 1014, 11014, 'imu'),
        (34, 1016, 11016, 'ultrasonic'),
        (82, 1513, 11513, 'cost_map'),
        (88, 1023, 11023, 'calibration'),
        (89, 1024, 11024, 'tracking'),
        (93, 1105, 11105, 'depth'),
    ),
)
_register(
    19204,
    'io',
    (
        (25, 1071, 11071, 'registers'),
        (31, 1013, 11013, 'io'),
        (33, 1015, 11015, 'rfid'),
        (35, 1017, 11017, 'pgv'),
        (64, 1900, 11900, 'passthrough'),
    ),
)
_register(
    19210,
    'io',
    writes=(
        (166, 6086, 16086, 'write_registers'),
        (167, 6049, 16049, 'peripheral'),
        (168, 6900, 16900, 'write_passthrough'),
        (173, 6020, 16020, 'virtual_input'),
        (174, 6003, 16003, 'relay'),
        (175, 6002, 16002, 'outputs'),
        (176, 6001, 16001, 'output'),
    ),
)
_register(19204, 'bin', ((17, 1803, 11803, 'observed_bins'), (84, 1310, 11310, 'station_bins')))
_register(19210, 'bin', writes=((169, 6901, 16901, 'detect_bins'),))
_register(
    19204,
    'tools',
    (
        (61, 1506, 11506, 'scripts'),
        (62, 1507, 11507, 'script_details'),
        (63, 1508, 11508, 'script_args'),
    ),
)
_register(
    19205,
    'localization',
    writes=(
        (96, 2003, 12003, 'confirm_location'),
        (103, 2025, 12025, 'upload_and_load'),
    ),
)
_register(19207, 'localization', writes=((133, 4012, 14012, 'remove_map'),))
_register(19204, 'routes', ((51, 1303, 11303, 'path_between'),))
_register(
    19206,
    'routes',
    ((118, 3053, 13053, 'path_to'),),
    (
        (110, 3059, 13059, 'path_switch'),
        (120, 3068, 13068, 'truncate'),
    ),
)
# 3051 may never be used to dispatch a job. Only allow in a fenced, empty, single-controller test.
_register(19206, 'debug_route', writes=((105, 3051, 13051, 'single_test'),))
_register(
    19206,
    'saved_chain',
    (
        (115, 3101, 13101, 'saved_status'),
        (116, 3115, 13115, 'saved_chains'),
    ),
    ((117, 3106, 13106, 'run_saved'),),
)
_register(19204, 'shelf', ((91, 1031, 11031, 'hook'),))
_register(19207, 'shelf', writes=((127, 4357, 14357, 'shelf'),))
_register(19210, 'shelf', writes=((200, 6080, 16080, 'reset_cargo'),))
_register(
    19210,
    'containers',
    writes=(
        (215, 6804, 16804, 'bind_goods'),
        (216, 6801, 16801, 'unbind_goods'),
        (217, 6802, 16802, 'empty_container'),
        (218, 6803, 16803, 'empty_containers'),
    ),
)
_register(19204, 'obstacles', ((87, 1019, 11019, 'obstacles'),))
_register(
    19207,
    'obstacles',
    writes=(
        (132, 4352, 14352, 'remove_obstacles'),
        (158, 4350, 14350, 'body_obstacles'),
        (159, 4351, 14351, 'world_obstacles'),
    ),
)
_register(19207, 'push_config', writes=((137, 4091, 14091, 'global_push'),))
_register(
    19207,
    'alerts',
    writes=(
        (138, 4151, 14151, 'clear_motor'),
        (151, 4802, 14802, 'warning'),
        (152, 4803, 14803, 'clear_warning'),
        (153, 4800, 14800, 'error'),
        (157, 4801, 14801, 'clear_error'),
    ),
)
_register(19204, 'sounds', ((80, 1850, 11850, 'audio_status'),))
_register(
    19210,
    'sounds',
    ((163, 6031, 16031, 'download_audio'), (219, 6033, 16033, 'sounds')),
    (
        (164, 6030, 16030, 'upload_audio'),
        (171, 6012, 16012, 'stop_audio'),
        (199, 6011, 16011, 'resume_audio'),
        (201, 6000, 16000, 'play_audio'),
        (202, 6010, 16010, 'pause_audio'),
    ),
)
_register(
    19204,
    'resources',
    ((59, 1800, 11800, 'download_resource'), (60, 1798, 11798, 'resources')),
    ((58, 1799, 11799, 'upload_resource'),),
)
_register(19204, 'recognition', writes=((71, 1675, 11675, 'projection'),))
_register(
    19204,
    'signals',
    writes=(
        (72, 1901, 11901, 'start_battery'),
        (73, 1902, 11902, 'stop_battery'),
        (74, 1903, 11903, 'start_indicator'),
        (75, 1904, 11904, 'stop_indicator'),
    ),
)
_register(19204, 'geo', ((78, 1760, 11760, 'gnss'), (79, 1761, 11761, 'gnss_list')))
_register(19210, 'trace', writes=((220, 6910, 16910, 'replay'),))

# Conflicting/draft entries are separately selectable in isolation, never inferred from a version byte.
_register(19204, 'draft_recognition', ((70, 1676, 11675, 'recognize_file'),))
_register(19207, 'draft_shape', writes=((126, 4356, 14356, 'clear_shape'),))
SHAPE_PAGES = {'goods': 126, 'shelf': 156}
_register(19204, 'draft_tag', ((77, 1665, 11665, 'tags'),))
_register(19207, 'draft_tag', writes=((145, 4353, 14353, 'map_tags'),))
_register(19210, 'draft_sound', writes=((165, 6034, 16034, 'localized_audio'),))

RPC = MappingProxyType(_registry)
GROUPS = frozenset(item.group for item in RPC.values()) - {'core'}
BY_NAME = {item.name: op for op, item in RPC.items()}
PUSH_PAGES = {19301: 222, 9301: 238}
# The decimal and hexadecimal texts disagree on pages 70 and 71. One reply
# is selected per capability profile, never auto-detected from an incoming frame.
IMAGE_RESPONSES = {1676: (11675, 0x2D9C), 1675: (11675, 0x2D98)}
RESERVED_IDS = frozenset({
    *RPC, *(r.reply for r in RPC.values()), *PUSH_PAGES, 1780, 17002, 0x2D9C, 0x2D98,
})


def validate_variants(recognition_reply, projection_reply, raw_index_reply, group, local):
    for value, op in ((recognition_reply, 1676), (projection_reply, 1675)):
        if value is not None and not (
            local and RPC[op].group in group and type(value) is int and value in IMAGE_RESPONSES[op]
        ):
            raise ValueError(f'{op} 应答方案未核准')
    if raw_index_reply is not None and not (
        local and type(raw_index_reply) is int and 1 <= raw_index_reply <= 65535
        and raw_index_reply not in RESERVED_IDS and {'diagnostics', 'resources'} <= set(group)
    ):
        raise ValueError('1780 清单需独立的试验应答编号、状态和资源读取能力')


BINARY_REPLIES = frozenset({11105, 11513, 11668, 11800, 16031})
LARGE = frozenset(
    {1009, 1025, 1100, 1101, 1105, 1500, 1513, 1668, 1675, 1676, 1799, 1800, 2025, 4010, 4011, 6030, 6031, 6034}
)
