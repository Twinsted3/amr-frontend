"""One or two Gazebo vehicles for the explicitly configured AP13 workcell."""

import os
from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue

from warehouse_sim.ap13_scene import selected_scene


def generate_launch_description():
    fixture = selected_scene()
    if not fixture:
        raise ValueError('先用 warehouse_sim.ap13_scene 生成和选择独立 AP13 场景')
    root = Path(fixture['dispatch_smap']).parent
    demo = os.path.join(get_package_share_directory('warehouse_sim'), 'launch', 'demo.launch.py')
    robots = LaunchConfiguration('robots')
    actions = [
        DeclareLaunchArgument('robots', default_value='1', choices=['1', '2']),
        DeclareLaunchArgument('gui', default_value='false'),
        IncludeLaunchDescription(PythonLaunchDescriptionSource(demo), launch_arguments={
            'robots': robots, 'gui': LaunchConfiguration('gui'), 'initial_soc': '0.85',
            'executor_db': str(root / 'route.sqlite3'), 'battery_db': str(root / 'battery.sqlite3'),
        }.items()),
        Node(package='warehouse_sim', executable='sim_actions', output='screen', parameters=[{
            'robots': ParameterValue(robots, value_type=int), 'database': str(root / 'actions.sqlite3'),
            'use_sim_time': True,
        }]),
    ]
    if fixture.get('ordinary_transport'):
        actions.append(Node(package='warehouse_sim', executable='fleet_scheduler', output='screen', parameters=[{
            'robots': ParameterValue(robots, value_type=int), 'smap_path': fixture['dispatch_smap'],
            'evidence_dir': str(root / 'events'), 'durable_db': str(root / 'dispatch.sqlite3'),
            'demo_controls': True, 'feedback_handling': True, 'use_sim_time': True,
        }]))
    return LaunchDescription(actions)
