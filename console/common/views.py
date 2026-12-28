"""Server-rendered navigation and separate pages for the local console."""

from pathlib import Path
import re
from string import Template


DIST = Path(__file__).resolve().parent / 'web'
MODE_WEB = {mode: DIST.parent.parent / mode / 'web' for mode in ('field', 'sim')}
ROUTE_DISPLAY = DIST.parent.parent.parent / 'warehouse_dispatch_ws_20261104/src/warehouse_sim/web/route-display.js'
ASSET_TYPES = {'.js': 'application/javascript', '.css': 'text/css', '.svg': 'image/svg+xml'}
PAGES = {
    '/': ('overview', 'overview', '地图总览', '查看当前使用的地图，或开启编辑。'),
    '/maps': ('maps', 'maps', '地图管理', '管理 SMAP 地图版本、预览站点和路网。'),
    '/vehicles': ('vehicles', 'vehicles', '车辆管理', '登记叉车并查看各车辆的状态连接。'),
    '/map-editor': ('editor', 'overview', '地图编辑', '修改站点和路线并保存为新版本。'),
}
DETAILS = {
    'maps': ('map-detail', 'maps', '地图详情', '预览地图几何、站点和有向路径。'),
    'vehicles': ('vehicles', 'vehicles', '车辆管理', ''),
}
NOT_FOUND = ('not-found', '', '页面未找到', '请从导航中选择模块，或返回运行总览。')


def mode_pages(mode):
    if mode == 'field':
        from field import pages
    else:
        from sim import pages
    return pages


def web_file(mode, name):
    local = MODE_WEB[mode] / name
    return local if local.is_file() else DIST / name


def web_asset(mode, path):
    if not re.fullmatch(r'/[a-zA-Z0-9_-]+\.(?:js|css|svg)', path):
        return None
    file = ROUTE_DISPLAY if mode == 'sim' and path == '/route-display.js' else web_file(mode, path.removeprefix('/'))
    return (file, ASSET_TYPES[file.suffix]) if file.is_file() else None


def find_page(path, mode='sim'):
    specific = mode_pages(mode).PAGES
    if path in specific:
        return specific[path], None
    if path in PAGES:
        return PAGES[path], None
    debug = re.fullmatch(r'/vehicles/([1-9][0-9]{0,17})/debug', path)
    if debug:
        subtitle = ('查看车况与车端网关支持的手动调试操作。' if mode == 'field'
                    else '查看仿真车况和可用的调试操作。')
        return ('vehicle-debug', 'vehicles', '车辆管理', subtitle), int(debug[1])
    match = re.fullmatch(r'/(maps|tasks|vehicles)/([1-9][0-9]{0,17})', path)
    if match:
        if match[1] == 'tasks':
            return (specific['/tasks/queue'] if mode == 'sim' else NOT_FOUND), None
        return DETAILS[match[1]], int(match[2])
    return NOT_FOUND, None


def render_page(page, record_id=None, mode='sim', *, lightweight=False, robokit=False, rk_field=False, rk_config=False):
    name, active, title, subtitle = page
    pages = mode_pages(mode)
    navigation = []
    for group, entries in pages.NAVIGATION:
        links = []
        for item, href, label, caption in entries:
            current = ' aria-current="page"' if item == active else ''
            links.append(f'<a href="{href}" aria-label="{label}" title="{label}"{current}><svg aria-hidden="true"><use href="#icon-{item}"/></svg>'
                         f'<span>{label}</span><small>{caption}</small></a>')
        navigation.append(f'<div class="nav-group"><p>{group}</p>{"".join(links)}</div>')
    content = web_file(mode, f'pages/{name}.html').read_text(encoding='utf-8')
    if name == 'vehicle-debug':
        content = content.replace('{vehicle_url}', f'/vehicles/{record_id}' if record_id else '/vehicles')
    if name == 'cas-tasks':
        # Navigation depends on the server configuration, not on the first successful status poll.
        fleet_link = (
            '<a id="cas-task-fleet-link" class="button" href="/tasks/fleet">到站与车队调度</a>'
            if mode == 'field' and rk_config else ''
        )
        content = content.replace('<!-- RK_FLEET_LINK -->', fleet_link)
    for marker, filename in (('CONNECTION', 'fleet-connection'), ('TASK_FORM', 'task-form'),
                             ('TASK_LIST', 'task-list')):
        if f'<!-- {marker} -->' in content:
            content = content.replace(f'<!-- {marker} -->',
                                      web_file(mode, f'pages/{filename}.html').read_text(encoding='utf-8'))
    shell = Template(web_file(mode, 'shell.html').read_text(encoding='utf-8'))
    script = 'vehicle-debug.js' if name == 'vehicle-debug' else pages.PAGE_SCRIPTS.get(name)
    if rk_config and name == 'overview':
        script = 'rk-map-order.js field.js'
    if rk_config and name == 'vehicles':
        script='rk-vehicles.js'
    if rk_config and name == 'vehicle-debug':
        script += ' rk-debug.js'
    scripts = ''.join(f'<script src="/{asset}" defer></script>' for asset in (script or '').split())
    stylesheet = getattr(pages, 'PAGE_STYLESHEET', None)
    stylesheets = [stylesheet] if stylesheet else []
    if name in ('vehicle-debug', 'cas-tasks'):
        stylesheets.append(f'{name}.css')
    if rk_config and name == 'vehicle-debug':
        stylesheets.append('rk-debug.css')
    if name == 'rk-console':
        stylesheets.append('rk-console.css')
    if name == 'vehicles':
        stylesheets.append('cas-vehicles.css')
    if name == 'maps':
        stylesheets.append('maps.css')
    if name in ('overview', 'map-detail', 'editor'):
        stylesheets.append('cas-map.css')
    styles = ''.join(f'<link rel="stylesheet" href="/{item}">' for item in stylesheets)
    return shell.substitute(
        page=name, record_id=record_id or '', title=title, subtitle=subtitle,
        navigation=''.join(navigation), content=content,
        mode=mode, mode_suffix='（仿真）' if mode == 'sim' else '',
        environment=('RoboKit 现场' if rk_field else 'RoboKit 隔离模拟' if robokit else '候选车端联测' if name == 'candidate-fleet' else '仿真回放' if name == 'fleet-replay' else '轻量仿真' if lightweight
                     else '仿真调度' if mode == 'sim' else '实车调度'),
        page_scripts=scripts, page_styles=styles,
    ).encode('utf-8')
