"""Routes, navigation and page scripts owned by the simulation console."""

PAGES = {
    '/vehicles/sim/debug': ('vehicle-debug', 'vehicles', '车辆管理', '选择车辆后查看可用操作。'),
    '/vehicles': ('vehicles', 'vehicles', '车辆管理', ''),
    '/fleet': ('fleet', 'fleet', '车队运行', '查看 Gazebo 车队位置、当前许可路线和路权状态。'),
    '/fleet/replay': ('fleet-replay', 'replay', '百台联测回放', '查看联测记录中的车辆、任务与异常处置。'),
    '/fleet/task': ('fleet-task', 'fleet', '车队任务详情', '查看仿真调度、通行和到站反馈。'),
    '/vehicles/sim': ('vehicles', 'vehicles', '车辆管理', ''),
    '/vehicles/telemetry': ('telemetry', 'vehicles', '临时车况', '查看历史样本，或临时接收指定地址的车辆推送。'),
    '/tasks': ('cas-tasks', 'tasks', '任务管理', ''),
    '/tasks/queue': ('tasks', 'tasks', '车队任务队列', '查看运行中的仿真任务。'),
    '/tasks/new': ('task-new', 'tasks', '创建任务', '创建搬运、移动或待命任务，由调度系统自动选车。'),
    '/tasks/edit': ('task-edit', 'tasks', '编辑任务', '修改尚未分配车辆的排队或暂停任务。'),
    '/tasks/detail': ('fleet-task', 'tasks', '任务详情', '查看执行反馈，并按当前状态暂停、继续或取消。'),
}

NAVIGATION = (
    ('调度中心', (
        ('overview', '/', '地图总览', '首页'),
        ('fleet', '/fleet', '车队运行', '车队'),
        ('replay', '/fleet/replay', '百台联测回放', '回放'),
        ('tasks', '/tasks', '任务管理', '任务'),
    )),
    ('资源管理', (
        ('maps', '/maps', '地图管理', '地图'),
        ('vehicles', '/vehicles', '车辆管理', '车辆'),
    )),
)

PAGE_SCRIPTS = {
    'cas-tasks': 'cas-tasks.js',
    'fleet': 'route-display.js fleet.js', 'fleet-task': 'fleet.js', 'tasks': 'fleet.js',
    'task-new': 'fleet.js', 'task-edit': 'fleet.js', 'vehicles': 'vehicles.js',
    'sim-vehicle': 'vehicles.js',
    'fleet-replay': 'route-display.js fleet-replay.js',
}
