"""Start a single simulated forklift for the ROS 2 field-console workflow."""

from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    SetEnvironmentVariable,
    TimerAction,
    UnsetEnvironmentVariable,
)
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import EnvironmentVariable, LaunchConfiguration


def generate_launch_description():
    share = Path(get_package_share_directory('warehouse_sim'))
    warehouse = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(str(share / 'launch' / 'warehouse.launch.py')),
        launch_arguments={'robots': '1', 'gui': LaunchConfiguration('gui')}.items(),
    )
    navigation = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(str(share / 'launch' / 'navigation_full.launch.py')),
        launch_arguments={'robots': '1', 'map': LaunchConfiguration('nav_map')}.items(),
    )
    return LaunchDescription([
        DeclareLaunchArgument('gui', default_value='false', description='Show the Gazebo window'),
        DeclareLaunchArgument(
            'nav_map',
            default_value=str(share / 'maps' / 'warehouse_slam_navigation.yaml'),
            description='Nav2 occupancy map YAML in the simulated warehouse coordinate system',
        ),
        DeclareLaunchArgument(
            'simulation_domain', default_value='69', description='ROS domain for the local simulation',
        ),
        SetEnvironmentVariable('ROS_DOMAIN_ID', LaunchConfiguration('simulation_domain')),
        SetEnvironmentVariable('ROS_AUTOMATIC_DISCOVERY_RANGE', 'LOCALHOST'),
        UnsetEnvironmentVariable('ROS_STATIC_PEERS'),
        SetEnvironmentVariable(
            'GZ_PARTITION',
            EnvironmentVariable('GZ_PARTITION', default_value='amr_field_validation'),
        ),
        warehouse,
        # Give Gazebo time to spawn agv01 and begin publishing its clock and sensors.
        TimerAction(period=6.0, actions=[navigation]),
    ])
