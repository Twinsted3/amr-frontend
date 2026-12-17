"""Exercise original CAS pages with isolated files, HTTP evidence and independent TCP fixtures."""
import argparse
import json
from pathlib import Path
import time
import traceback

from playwright.sync_api import sync_playwright, expect
from robokit_fault_trial import stop_test_process
from robokit_order_trial import Orders
from robokit_scenarios import commission
from robokit_workcell_trial import docks, rows
from robokit_trial import wait


class Check:
    def __init__(self, t, page):
        self.t, self.page = t, page
        self.calls = []
        self.failures = []
        self.verdicts = {}
        self.dialogs = []
        self.answer = True
        self.folder = t.folder
        page.on('pageerror', lambda err: self.failures.append(str(err)))
        page.on('response', self.response)
        page.on('dialog', self.dialog)
        page.set_default_timeout(9000)

    def response(self, r):
        if not r.url.startswith(self.t.url + '/api/'):
            return
        req = r.request
        if req.method == 'POST' or r.status >= 400:
            self.calls.append(
                dict(
                    at_ns=time.perf_counter_ns(),
                    status=r.status,
                    url=r.url,
                    method=req.method,
                    body=req.post_data_json
                    if req.post_data and 'application/json' in req.headers.get('content-type', '')
                    else None,
                )
            )

    def dialog(self, d):
        self.dialogs.append([d.type, d.message, self.answer])
        if self.answer is False:
            d.dismiss()
        elif isinstance(self.answer, str) and d.type == 'prompt':
            d.accept(self.answer)
        else:
            d.accept()
        self.answer = True

    def record(self, keys, msg):
        for k in keys:
            key = f'F{k:03}' if type(k) == int else k
            self.verdicts[key] = dict(result=msg, at_ns=time.perf_counter_ns(), posts=len(self.calls))
        self.write()

    def shot(self, name):
        self.page.screenshot(path=self.folder / (name + '.png'), full_page=True, animations='disabled')

    def write(self):
        (self.folder / 'browser.json').write_text(
            json.dumps(
                dict(errors=self.failures, posts=self.calls, dialogs=self.dialogs, evidence=self.verdicts),
                indent=2,
                ensure_ascii=False,
            ),
            encoding='utf8',
        )

    def item(self, x):
        return self.page.locator('#' + x)

    def click(self, x):
        self.item(x).click()

    def goto(self, x):
        self.page.goto(self.t.url + x)

    def drag(self, canvas, dx, dy):
        canvas.scroll_into_view_if_needed()
        box = canvas.bounding_box()
        x = box['x'] + box['width'] / 2
        y = box['y'] + box['height'] / 2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.page.mouse.move(x + dx, y + dy, steps=7)
        self.page.mouse.up()

    def capture_download(self, button, name):
        with self.page.expect_download() as req:
            button.click()
        dest = self.folder / name
        req.value.save_as(dest)
        return json.loads(dest.read_text(encoding='utf-8-sig'))

    def overview(self):
        t, p = self.t, self.page
        self.goto('/')
        expect(self.item('map-caption')).to_contain_text('请在地图管理导入')
        expect(self.item('edit-current-map')).to_be_hidden()
        self.shot('empty')
        self.record([1], '空库显示导入提示，编辑入口隐藏')
        for key, route, entry in [(2, '/maps', 'map-list'), (3, '/vehicles', 'managed-vehicle-add')]:
            p.locator('#page-heading-actions a[href="' + route + '"]').click()
            expect(self.item(entry)).to_be_visible()
            assert p.url == t.url + route
            self.record([key], '导航到 ' + route)
            self.goto('/')
        assert not self.calls
        commission(t, docks(competition=True), dict(V1='A1', V2='Z'))
        self.goto('/')
        expect(self.item('field-map-overlay-state')).to_have_text('RoboKit 车队')
        expect(self.item('field-vehicle-id')).to_contain_text('2 台')
        expect(self.item('map-detail-name')).to_have_text('high-bays')
        canvas = self.item('map-canvas')

        def pointers():
            # Count the two visible paint colours and check their relative positions on the canvas.
            return canvas.evaluate(
                """c=>{
                const b=c.getContext('2d').getImageData(0,0,c.width,c.height).data;
                return [[67,235,217],[230,168,71]].map(([r,g,u])=>{
                  let n=0,x=0,y=0;
                  for(let i=0;i<b.length;i+=4)if(b[i]===r&&b[i+1]===g&&b[i+2]===u){
                    n++;x+=i/4%c.width;y+=Math.floor(i/4/c.width);
                  }
                  return [n,n?x/n:0,n?y/n:0];
                })
            }"""
            )

        a, b = pointers()
        assert a[0] > 10 and b[0] > 10 and a[1] > b[1] and a[2] < b[2], (a, b)
        self.shot('fleet')
        self.record([8], '已定位 V1、V2 两色箭头分别处于 A1、Z，方向与上下位置相符')
        self.drag(canvas, 52, -26)
        after = pointers()
        assert after[0][1] > a[1] + 40 and after[0][2] < a[2] - 20
        self.click('zoom-in')
        expect(self.item('map-scale')).to_contain_text('125%')
        self.click('zoom-out')
        expect(self.item('map-scale')).to_contain_text('100%')
        canvas.hover()
        p.mouse.wheel(0, 150)
        expect(self.item('map-scale')).to_contain_text('80%')
        self.record([5, 6, 7], f'拖动后视图改变，缩放 125%、100%，滚轮到 80%，无车端写入')
        self.click('edit-current-map')
        expect(p.frame_locator('#editor-frame').locator('#saveState')).to_have_text('已载入')
        assert p.url.endswith('/map-editor?id=' + str(t.mid))
        p.locator('#page-heading-actions a[href="/"]').click()
        expect(self.item('field-map-overlay-state')).to_have_text('RoboKit 车队')
        self.record([4, 128], '当前版本从总览进入原编辑器，返回地图显示原车队')
        stop_test_process(t.peers[0])
        wait(lambda: not any(v['online'] for v in t.state()['vehicles'].values()))
        expect(self.item('field-map-overlay-state')).to_contain_text('等待')
        self.shot('offline')
        a, b = pointers()
        assert not a[0] and not b[0], (a, b)
        expect(self.item('field-map-overlay-detail')).to_contain_text('离线', timeout=4000)
        assert not self.calls
        self.record([9], '控制器断连后地图隐藏旧位姿，并逐车提示离线')

    def mismatch(self):
        t, p = self.t, self.page
        commission(t, docks(competition=True), dict(V1='A1', V2='Z'))
        doc = docks(competition=True)
        doc['header']['mapName'] = 'conflict'
        doc['normalPosList'] = [dict(x=2.0, y=1.0)]
        other = t.api('maps', dict(document=doc))['id']
        self.goto('/maps')
        p.locator(f'[data-field-map-apply="{other}"]').click()
        expect(self.item('notice')).to_contain_text('同名地图内容不符')
        expect(self.item('field-map-status')).to_contain_text('版本待确认')
        self.shot('rejected')
        s = t.state()
        assert (
            not s['active_map_id']
            and s['vehicles']['V1']['map'] == 'conflict'
            and s['vehicles']['V2']['map'] == 'high-bays'
        )
        assert self.calls[-1]['status'] == 409
        self.record([106], 'V1 载入新版，V2 的同名异图触发 409，未覆盖原车图')
        for restart in (False, True):
            if restart:
                t.restart()
                p.reload()
                expect(self.item('field-map-status')).to_contain_text('版本待确认')
            assert not t.state()['active_map_id']
            try:
                t.orders([dict(id='invalid', robot='V1', target='B')])
            except ValueError as e:
                assert e.args[0] == 409 and not t.state()['tasks']
            else:
                raise AssertionError('mixed maps allowed dispatch')
            assert not rows(t.folder / 'accepted-0.jsonl')
        p.locator(f'[data-field-map-apply="{t.mid}"]').click()
        wait(lambda: t.state()['active_map_id'] == t.mid)
        expect(self.item('field-map-status')).to_contain_text('版本已确认')
        for v, key in [('V1', 'A1'), ('V2', 'Z')]:
            t.command('locate', v, map_id=t.mid, station=key)
        wait(lambda: t.api('health')['eligible'] == 2)
        t.orders([dict(id='valid', robot='V1', target='B')])
        completed = t.task('valid', 'succeeded')
        assert completed['map_id'] == t.mid and completed['vehicle'] == 'V1'
        assert all(v['map_verified'] and v['map'] == 'high-bays' for v in t.state()['vehicles'].values())
        assert t.verify()['completed'] == 2
        self.shot('restored')
        self.record([107], '混合载图重启前后都拒单且 0 发送，页面恢复原版，双车重新定位后 V1 执行 2 段成功')

    def library(self):
        t, p = self.t, self.page
        self.goto('/maps')
        expect(self.item('map-count')).to_contain_text('0 张')
        document = docks(competition=True)
        document['opaqueVendorData'] = {'preserve': ['联调', 3, {'feature': True}]}
        path = t.folder / 'original.smap'
        path.write_text(json.dumps(document, ensure_ascii=False), encoding='utf8')
        dialog = self.item('map-import-dialog')
        for text in ('取消', '关闭导入地图'):
            self.click('map-import-open')
            expect(dialog).to_be_visible()
            self.item('map-file').set_input_files(path)
            dialog.get_by_role('button', name=text, exact=True).click()
            expect(dialog).to_be_hidden()
            expect(self.item('map-file')).to_have_value('')
        assert not self.calls
        self.record([88, 90, 91], '取消与关闭均清空文件，未导入')
        self.click('map-import-open')
        self.item('map-file').set_input_files(dict(name='bad.smap', mimeType='application/json', buffer=b'{'))
        dialog.get_by_role('button', name='导入地图', exact=True).click()
        expect(self.item('map-import-error')).to_contain_text('无法解析')
        assert not self.calls
        self.item('map-file').set_input_files(path)
        dialog.get_by_role('button', name='导入地图', exact=True).click()
        expect(self.item('map-count')).to_contain_text('1 张')
        expect(self.item('map-list').locator('thead th')).to_have_count(5)
        maps = t.api('state')['maps']
        assert len(maps) == 1
        source = maps[0]['id']

        def row(n):
            return p.locator('#map-list tbody tr').filter(has=p.locator(f'button[data-map="{n}"]'))

        src = row(source)
        assert t.api(f'maps/{source}/edit')['map'] == document
        self.shot('library')
        self.record([89], '未解析的 JSON 被本地拒绝，随后导入五列版本记录，未知嵌套属性一致')
        src.get_by_role('link', name='high-bays', exact=True).click()
        expect(self.item('map-stations')).to_contain_text('A2')
        self.click('zoom-out')
        expect(self.item('map-scale')).to_contain_text('80%')
        self.click('zoom-in')
        expect(self.item('map-scale')).to_contain_text('100%')
        self.click('zoom-in')
        self.drag(self.item('map-canvas'), 65, 40)
        self.click('fit')
        expect(self.item('map-scale')).to_contain_text('100%')
        assert self.capture_download(self.item('export-map'), 'detail.smap') == document
        self.shot('detail')
        p.get_by_role('link', name='返回地图库').click()
        expect(src).to_be_visible()
        self.record([92, 101, 102, 103, 104], '地图名进入详情，缩小和放大后适配窗口，导出与原图一致并返回')
        src.get_by_role('link', name='预览', exact=True).click()
        expect(self.item('map-detail-name')).to_have_text('high-bays')
        expect(self.item('map-enable')).to_be_disabled()
        p.get_by_role('link', name='返回地图库').click()
        expect(self.item('map-preview-current')).to_have_text('high-bays')
        assert t.api('state')['preview_map_id'] == source and not t.state()['active_map_id']
        assert self.capture_download(src.get_by_role('link', name='下载', exact=True), 'list.smap') == document
        self.record([93, 97], '预览按钮进入原图，已预览版禁用重复选择，地图库下载逐字段一致')
        src.get_by_role('link', name='编辑', exact=True).click()
        expect(p.frame_locator('#editor-frame').locator('#saveState')).to_have_text('已载入')
        p.locator('#page-heading-actions a[href="/maps"]').click()
        self.record([95], '从原表跳转编辑器并返回')
        rename = src.get_by_role('button', name='重命名')
        expect(rename).to_be_visible()
        self.answer = False
        n = len(self.calls)
        rename.click()
        assert len(self.calls) == n
        self.answer = 'bay_copy'
        rename.click()
        expect(self.item('map-count')).to_contain_text('2 张')
        copies = t.api('state')['maps']
        duplicate = next(m['id'] for m in copies if m['name'] == 'bay_copy')
        copy = t.api(f'maps/{duplicate}/edit')['map']
        assert copy == dict(document, header=dict(document['header'], mapName='bay_copy'))
        assert t.api(f'maps/{source}/edit')['map'] == document
        assert t.api('state')['preview_map_id'] == source
        self.record([96], '原版本与预览不变，重命名另存 bay_copy，保留全部路径及未知属性')
        row(duplicate).get_by_role('link', name='预览', exact=True).click()
        self.click('map-enable')
        expect(self.item('map-enable')).to_be_disabled()
        p.get_by_role('link', name='返回地图库').click()
        expect(self.item('map-preview-current')).to_have_text('bay_copy')
        src.locator('[data-map]').click()
        expect(self.item('map-preview-current')).to_have_text('high-bays')
        self.record([94], '列表预览在两个版本间切换，调度版仍为空')
        for i in range(1, t.n + 1):
            t.command('acquire', f'V{i}')
        wait(lambda: all(v['owned'] for v in t.state()['vehicles'].values()))
        src.locator('[data-field-map-apply]').click()
        wait(lambda: t.state()['active_map_id'] == source)
        expect(src.locator('[data-field-map-apply]')).to_be_disabled()
        row(duplicate).locator('[data-map]').click()
        expect(self.item('map-preview-current')).to_have_text('bay_copy')
        expect(src.locator('[data-delete-map]')).to_be_disabled()
        self.shot('applied')
        self.goto('/')
        expect(self.item('map-detail-name')).to_have_text('bay_copy')
        expect(self.item('field-map-overlay-detail')).to_contain_text('预览版本')
        self.shot('wrong-preview')
        self.goto('/maps')
        src.locator('[data-map]').click()
        expect(self.item('map-preview-current')).to_have_text('high-bays')
        self.record([100, 105], '从地图库下发旧版并比对实车模拟回读，预览新版不能删除生效图或混画跨图车辆')
        self.answer = False
        row(duplicate).locator('[data-delete-map]').click()
        expect(row(duplicate)).to_be_visible()
        self.record([99], '取消删除后副本仍可查')
        row(duplicate).locator('[data-delete-map]').click()
        expect(self.item('map-count')).to_contain_text('1 张')
        assert [r['id'] for r in t.api('state')['maps']] == [source]
        t.restart()
        p.reload()
        expect(self.item('map-count')).to_contain_text('1 张')
        assert t.state()['active_map_id'] == source
        assert t.api(f'maps/{source}/edit')['map'] == document
        self.record([98], '归档只移除副本，原库重启后原图仍可读且导航生效版不变')


def run_suite(check_cls, cases, folder, base, http, fixtures=None, counts=None):
    folder.mkdir(parents=True, exist_ok=False)
    summary = {}
    with sync_playwright() as runner:
        browser = runner.chromium.launch(channel='msedge')
        for i, name in enumerate(cases):
            count = (counts or {'overview': 2, 'mismatch': 2}).get(name, 1)
            t = Orders(folder / name, count, base + i * 200, http + i)
            if fixtures:
                fixtures(t, name)
            try:
                with t:
                    page = browser.new_page(viewport=dict(width=1440, height=960), accept_downloads=True)
                    check = check_cls(t, page)
                    try:
                        getattr(check, name)()
                        assert not check.failures, check.failures
                        summary[name] = dict(rows=sorted(check.verdicts), posts=len(check.calls))
                    except Exception:
                        check.shot('failed')
                        print(page.locator('body').inner_text()[-450:], check.failures, flush=True)
                        raise
                    finally:
                        check.write()
                        page.close()
            except Exception as error:
                traceback.print_exc()
                summary[name] = dict(error=str(error))
            print(name, summary[name].get('rows', 'failed'), flush=True)
            (folder / 'summary.json').write_text(
                json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf8'
            )
        browser.close()
    if any('error' in v for v in summary.values()):
        raise SystemExit(1)


def library_fixture(t, name):
    if name == 'mismatch':
        doc = docks(competition=True)
        doc['header']['mapName'] = 'conflict'
        doc['normalPosList'] = [dict(x=22.0, y=5.0)]
        stored = t.folder / 'stored.smap'
        stored.write_text(json.dumps(doc, indent=2), encoding='utf8')
        t.controller_args += ['--stored-map', 'V2=' + str(stored)]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    names = ['overview', 'library', 'mismatch']
    parser.add_argument('--cases', nargs='+', choices=names, default=names)
    args = parser.parse_args()
    run_suite(Check, args.cases, args.folder, 32504, 18731, library_fixture)
