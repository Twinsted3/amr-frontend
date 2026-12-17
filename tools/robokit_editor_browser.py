"""Full CAS SMAP editor exercise. Interact through DOM forms and visible canvas coordinates."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import expect
from robokit_catalog_browser import Check, run_suite
from robokit_trial import wait


def edit_input(control, value):
    control.fill(str(value))
    control.blur()


class Editor(Check):
    def editor(self):
        t, p = self.t, self.page
        p.set_viewport_size(dict(width=1690, height=1080))
        t.command('acquire')
        wait(lambda: t.state()['vehicles']['V1']['owned'])
        t.command('scan')
        t.command('finish')
        source = t.command('result')['id']
        draft = t.api(f'maps/{source}/edit')['map']
        self.goto('/map-editor?id=' + str(source))
        f = p.frame_locator('#editor-frame')

        def get(x):
            return f.locator('#' + x)

        def tool(x):
            f.locator('[data-tool=' + x + ']').click()

        canvas = get('mapCanvas')
        expect(get('saveState')).to_have_text('已载入')
        expect(get('stationCount')).to_have_text('0')
        expect(get('toggleEntitiesBtn')).to_be_hidden()
        self.record([122], '扫描草稿未加载 Gazebo 实体参考层，显隐按钮按条件隐藏')
        get('fitBtn').click()
        box = canvas.bounding_box()
        pts = draft['normalPosList']
        x0 = min([-1] + [q['x'] for q in pts])
        x1 = max([1] + [q['x'] for q in pts])
        y0 = min([-1] + [q['y'] for q in pts])
        y1 = max([1] + [q['y'] for q in pts])
        scale = max(4, min((box['width'] - 90) / (x1 - x0), (box['height'] - 90) / (y1 - y0)))

        def xy(x, y):
            return dict(
                x=box['width'] / 2 + (x - (x0 + x1) / 2) * scale,
                y=box['height'] / 2 - (y - (y0 + y1) / 2) * scale,
            )

        stations = {
            'LM1': (5, 1),
            'LM2': (13, 9),
            'C': (5, 9),
            'F': (13, 5),
            'AP1': (1.2, 1),
            'AP2': (9.2, 9),
            'CP1': (17, 9),
            'B': (17, 5),
        }

        def at(key):
            return xy(*stations[key])

        def select(key):
            tool('select')
            canvas.click(position=at(key))
            expect(get('stationName')).to_have_value(key)

        for n, (key, (x, y)) in enumerate(stations.items(), 1):
            tool('station')
            canvas.click(position=xy(x, y))
            expect(get('stationCount')).to_have_text(str(n))
            kind = (
                'ActionPoint'
                if key.startswith('AP')
                else 'ChargePoint'
                if key.startswith('CP')
                else 'LocationMark'
            )
            get('stationClass').select_option(kind)
            edit_input(get('stationName'), key)
            edit_input(get('stationX'), x)
            edit_input(get('stationY'), y)
            edit_input(get('stationHeading'), 0)
            if key in ('LM1', 'LM2', 'AP1', 'AP2'):
                get('stationIgnoreDir').uncheck()
            expect(get('stationClass')).to_have_value(kind)
            expect(get('stationName')).to_have_value(key)
        self.record([110, 111, 112], '在扫描空图创建 5 个 LM、2 个 AP、1 个 CP，编辑名称、坐标、方向')
        select('B')
        edit_input(get('stationName'), 'C')
        expect(get('toast')).to_contain_text('重复')
        expect(get('stationName')).to_have_value('B')
        start = at('B')
        canvas.hover(position=start)
        p.mouse.down()
        b = canvas.bounding_box()
        p.mouse.move(b['x'] + start['x'] + scale, b['y'] + start['y'] - scale, steps=8)
        p.mouse.up()
        assert float(get('stationX').input_value()) > 17.8
        get('undoBtn').click()
        select('B')
        expect(get('stationX')).to_have_value('17')
        get('deleteBtn').click()
        expect(get('stationCount')).to_have_text('7')
        get('undoBtn').click()
        expect(get('stationCount')).to_have_text('8')
        get('redoBtn').click()
        expect(get('stationCount')).to_have_text('7')
        get('undoBtn').click()
        expect(get('stationCount')).to_have_text('8')
        tool('pan')
        self.drag(canvas, 50, 44)
        tool('select')
        canvas.click(position=dict(x=start['x'] + 50, y=start['y'] + 44))
        expect(get('stationName')).to_have_value('B')
        get('fitBtn').click()
        select('LM1')
        self.record([108, 109, 117, 118, 119, 120, 121], '选点重名被拒绝，拖动坐标后撤销，删除 8→7、撤销和重做符合预期，平移并适配后仍可选中')
        for i, (a, b) in enumerate(
            [
                ('LM1', 'AP1'),
                ('LM1', 'C'),
                ('C', 'LM2'),
                ('LM2', 'AP2'),
                ('LM2', 'CP1'),
                ('LM2', 'F'),
                ('F', 'B'),
            ],
            1,
        ):
            get('newPathDirection').select_option('forward' if b == 'B' else 'both')
            tool('path')
            canvas.click(position=at(a))
            canvas.click(position=at(b))
            expect(get('pathCount')).to_have_text(str(i))
            expect(get('pathStart')).to_have_value(a)
            if b.startswith('AP'):
                get('driveGear').select_option('1')
                get('backGear').select_option('0')
            if b == 'CP1':
                get('driveGear').select_option('0')
                get('backGear').select_option('1')
        expect(get('oneWayCount')).to_have_text('1')
        expect(get('twoWayCount')).to_have_text('6')
        get('pathDirection').select_option('reverse')
        expect(get('pathStart')).to_have_value('B')
        get('pathDirection').select_option('both')
        expect(get('twoWayCount')).to_have_text('7')
        get('pathDirection').select_option('reverse')
        expect(get('pathStart')).to_have_value('F')
        get('pathClass').select_option('BezierPath')
        get('straightenBtn').click()
        expect(get('pathClass')).to_have_value('DegenerateBezier')
        self.shot('directed')
        self.record([113, 114, 115, 116], '建立 6 组双向、1 条单向，反转/双向切换，指定 AP 倒入与 CP 倒出，曲线拉直')
        for a, b, kind in [('AP1', 'LM1', 'pickup'), ('AP2', 'LM2', 'dropoff')]:
            select(a)
            settings = get('workcellSettings')
            if not get('wcEnabled').is_visible():
                settings.locator('summary').click()
            get('wcEnabled').check()
            get('wcKind').select_option(kind)
            get('wcAdapter').select_option('staged')
            get('wcIngress').fill(b + ',' + a)
            get('wcEgress').fill(a + ',' + b)
            get('wcPickup').fill('.41')
            get('wcDropoff').fill('.10')
            get('wcPallet').select_option('800x1200')
            get('wcPayload').fill('800')
            get('wcTimeout').fill('60')
            if a == 'AP1':
                get('wcRecognize').uncheck()
                get('wcApply').click()
                expect(get('toast')).to_contain_text('已写入')
                select('C')
                select(a)
                expect(get('wcRecognize')).not_to_be_checked()
                assert t.api(f'maps/{source}/edit')['map'] == draft
            get('wcRecognize').check()
            extra = json.loads(get('wcExtra').input_value())
            extra.update(fork_zero_m=0.01, service_s=0.45)
            get('wcExtra').fill(json.dumps(extra))
            get('wcApply').click()
            expect(get('toast')).to_contain_text('已写入')
        self.shot('workcells')
        self.record([123], '两处 AP 写入取卸工序、升降零点、托盘、能力、载重及方向，后续载图执行')
        select('C')
        get('stationGateway').check()
        get('routeAreaMode').select_option('manual')
        get('addRouteArea').click()
        area = get('routeAreas').locator('.route-area')
        edit_input(area.locator('input').first, 'dock corridor')
        for index, value in enumerate([0, -1, 18, 11], 1):
            edit_input(area.locator('input').nth(index), value)
        get('addRouteArea').click()
        expect(area).to_have_count(2)
        area.last.get_by_role('button').click()
        expect(area).to_have_count(1)
        get('routeAreaMode').select_option('auto')
        edit_input(get('routeBuffer'), 0.1)
        expect(get('toast')).to_contain_text('0.25')
        edit_input(get('routeBuffer'), 1.5)
        edited = self.capture_download(get('downloadBtn'), 'draft.smap')
        assert edited['normalPosList'] == draft['normalPosList']
        assert edited['navigation']['route_buffer'] == 1.5
        assert edited['navigation']['route_areas'] == [
            dict(name='dock corridor', min_x=0, min_y=-1, max_x=18, max_y=11)
        ]
        self.record([124, 125], '切换手动矩形与自动路线，非法缓冲拒绝，下载副本保留扫描点和指定区域')
        self.answer = 'editing_v2'
        get('saveBtn').click()
        expect(get('saveState')).to_have_text('已保存')
        old = next(m['id'] for m in t.api('state')['maps'] if m['name'] == 'editing_v2')
        first = t.api(f'maps/{old}/edit')['map']
        assert t.api(f'maps/{source}/edit')['map'] == draft
        assert not t.state()['active_map_id']
        self.record([126], '另存第二版，扫描原图未改，未自动启用车端')
        get('routeAreaMode').select_option('manual')
        self.answer = 'editing_v3'
        get('saveUseBtn').click()
        p.wait_for_url(t.url + '/maps')
        expect(self.item('map-preview-current')).to_have_text('editing_v3')
        mid = t.api('state')['preview_map_id']
        assert mid != old
        t.mid = mid
        live = t.api(f'maps/{mid}/edit')['map']
        assert live['navigation']['area_mode'] == 'manual' and first['navigation']['area_mode'] == 'auto'
        sites = {x['instanceName']: x for x in live['advancedPointList']}
        assert sites['C']['navigationGateway']
        for name in ('AP1', 'AP2'):
            assert sites[name]['workcell']['map_version'] == str(live['header']['version'])
            assert sites[name]['workcell']['pallet'] == '800x1200'
            assert sites[name]['workcell']['recognition'] is True
        self.record(['T-editor-recognition'], '取消识别选项后重选 AP1 仍未勾选，原图未改，恢复勾选后另存的两个 AP 均要求识别')
        reverse = {
            c['instanceName']
            for c in live['advancedCurveList']
            if any(d.get('key') == 'direction' and d['int32Value'] == 1 for d in c['property'])
        }
        assert reverse == {'LM1-AP1', 'LM2-AP2', 'CP1-LM2'} and len(live['advancedCurveList']) == 13
        assert not t.state()['active_map_id']
        p.locator(f'[data-field-map-apply="{mid}"]').click()
        wait(lambda: t.state()['active_map_id'] == mid)
        t.command('locate', map_id=mid, station='LM1')
        wait(lambda: t.api('health')['eligible'] == 1)
        self.record([127], '第三版设为浏览器预览后单独申请应用，控制器图版与 13 条有向边一致')
        self.goto('/map-editor?id=' + str(mid))
        expect(get('saveState')).to_have_text('已载入')
        expect(get('stationCount')).to_have_text('8')
        select('AP1')
        expect(get('wcEnabled')).to_be_checked()
        expect(get('wcIngress')).to_have_value('LM1,AP1')
        p.locator('#page-heading-actions a[href="/maps"]').click()
        expect(self.item('map-count')).to_contain_text('3 张')
        t.orders(
            [
                dict(
                    id='editor-haul',
                    type='transport',
                    pickup='AP1',
                    target='AP2',
                    exit='F',
                    pallet='800x1200',
                )
            ]
        )
        job = wait(lambda: next((j for j in t.state()['tasks'] if j['state'] == 'succeeded'), None), 92)
        assert job['map_id'] == mid and job['custody']['holder'] == 'AP2'
        assert [e['height'] for e in t.motion() if e['event'] in ('loaded', 'unloaded')] == [0.42, 0.11]
        result = t.verify()
        assert result['accepted'] == result['completed']
        self.record([128], '保存重开无丢失，返回地图库，编辑后图版实际取卸 0.42/0.11 m 并驶离')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    run_suite(Editor, ['editor'], parser.parse_args().folder, 34704, 18736)
