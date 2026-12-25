"""Routes and navigation for the field dispatch console."""

PAGES = {
    '/': ('overview', 'overview', '地图总览', '查看浏览器预览地图与当前生效的调度地图。'),
    '/tasks': ('cas-tasks', 'tasks', '任务管理', ''),
    '/tasks/navigation': ('field-tasks', 'tasks', '单车任务', '查看单车到站任务和车端回执。'),
    '/maps': ('maps', 'maps', '地图管理', '管理 SMAP 版本、浏览器预览和 ROS 车端应用。'),
    '/vehicles': ('vehicles', 'vehicles', '车辆管理', ''),
    '/vehicles/ros-debug': ('field-ros-debug', 'vehicles', '调度诊断', '查看车辆定位、导航和当前任务回执。'),
}

NAVIGATION = (
    ('', (
        ('overview', '/', '地图总览', '总览'),
        ('tasks', '/tasks', '任务管理', '任务'),
        ('vehicles', '/vehicles', '车辆管理', '车辆'),
        ('maps', '/maps', '地图管理', '地图'),
    )),
)

PAGE_STYLESHEET = 'field.css'
PAGE_SCRIPTS = dict.fromkeys(
    ('field-tasks', 'maps', 'field-ros-debug', 'overview'),
    'field.js',
)
PAGE_SCRIPTS['candidate-fleet'] = 'candidate-fleet.js'
PAGE_SCRIPTS['rk-console'] = 'rk-orders.js rk-console.js'
PAGE_SCRIPTS['robokit-pair'] = 'robokit-pair.js'
PAGE_SCRIPTS['cas-tasks'] = 'cas-tasks.js'
