"""Original vehicle management and debug tabs exercised with independent local TCP ownership."""
import argparse
import json
from pathlib import Path
import socket
import struct
import time
from playwright.sync_api import expect

from robokit_catalog_browser import Check, run_suite
from robokit_trial import roster, wait
from robokit_fault_trial import stop_test_process
from robokit_operator_browser import multiple


def lock_socket(t):
    # An unrelated commissioning client on this fixture's loopback listener.
    stream = socket.create_connection(('127.0.0.1', t.base + 3), timeout=2)
    data = b'{"nick_name":"local-observer"}'
    stream.sendall(struct.pack('!BBHIH6s', 90, 2, 177, len(data), 4005, bytes(6)) + data)

    def read(n):
        buf = b''
        while len(buf) < n:
            part = stream.recv(n - len(buf))
            if not part:
                raise ConnectionError('controller closed')
            buf += part
        return buf

    header = struct.unpack('!BBHIH6s', read(16))
    result = json.loads(read(header[3]))
    assert header[2] == 177 and header[4] == 14005 and result['ret_code'] == 0
    return stream


class Vehicles(Check):
    def managed(self, name):
        return self.item('managed-vehicle-' + name)

    def op(self, key):
        return self.page.locator('[data-rk="' + key + '"]:visible').first

    def act(self, key, expected=None):
        self.op(key).click()
        if expected:
            expect(self.item('rk-result')).to_contain_text(expected)

    def tab(self, key):
        self.click('tab-' + key)
        expect(self.item('tab-' + key)).to_have_attribute('aria-selected', 'true')

    def list(self):
        t, p = self.t, self.page
        t.spawn(
            'console/sim/robokit_controller.py',
            '--first',
            2,
            '--base',
            t.base + 100,
            '--motion-log',
            t.folder / 'reserve-motion.jsonl',
            '--wire-log',
            t.folder / 'reserve-wire.jsonl',
            '--accept-log',
            t.folder / 'reserve-accepted.jsonl',
        )
        self.goto('/vehicles')
        m = self.managed
        expect(m('name')).to_have_text('V1')
        expect(m('remove')).to_be_disabled()
        expect(self.item('managed-status-info')).to_contain_text('在线')
        expect(self.item('managed-simulation-picker')).to_be_hidden()
        expect(self.item('managed-sample-actions')).to_be_hidden()
        with p.expect_response(lambda r: r.url == t.url + '/api/state'):
            m('refresh').click()
        self.record([10, 19, 27], '当前档案与在线状态匹配，刷新读回 /api/state，末车禁止删除，模拟样本操作不显示')
        form = m('form')
        for key, selector in [
            ('add', '[data-close-vehicle-dialog][aria-label]'),
            ('edit', '.managed-dialog-actions [data-close-vehicle-dialog]'),
        ]:
            m(key).click()
            expect(m('dialog')).to_be_visible()
            expect(form.locator('[name=host]')).not_to_be_editable()
            expect(form.locator('[name=port]')).not_to_be_editable()
            expect(form.locator('[name=vehicle_type]')).to_be_disabled()
            form.locator(selector).click()
            expect(m('dialog')).to_be_hidden()
        assert not self.calls
        self.record([11, 13, 15, 16], '新增与编辑打开正确弹窗，地址端口只读，关闭与取消未写入')
        m('edit').click()
        form.locator('[name=name]').fill('过期档案')
        revision = t.state()['roster']['revision']
        t.api('field/roster', dict(op='edit', id='V1', alias='新修订', revision=revision))
        form.locator('button[type=submit]').click()
        expect(self.item('managed-form-error')).to_contain_text('清单已更新')
        assert self.calls[-1]['status'] == 409 and t.state()['roster']['entries']['V1']['alias'] == '新修订'
        self.shot('stale')
        form.locator('[aria-label=关闭]').click()
        m('refresh').click()
        expect(m('name')).to_have_text('新修订')
        self.record([24], '打开弹窗后清单修订改变，提交 409 且未覆盖新值')
        m('edit').click()
        form.locator('[name=name]').fill('叉车甲')
        form.locator('[name=motor_brand]').fill('A 型电机')
        form.locator('[name=radar_brand]').fill('测试雷达')
        form.locator('[name=brand]').select_option('未提供')
        form.locator('button[type=submit]').click()
        expect(m('name')).to_have_text('叉车甲')
        expect(self.item('managed-basic-info')).to_contain_text('A 型电机')
        m('add').click()
        expect(self.item('managed-rk-device')).to_have_value('V2')
        form.locator('[name=name]').fill('叉车甲')
        form.locator('button[type=submit]').click()
        expect(self.item('managed-form-error')).to_contain_text('名称已存在')
        form.locator('[name=name]').fill('叉车乙')
        form.locator('button[type=submit]').click()
        expect(m('name')).to_have_text('叉车乙')
        expect(m('add')).to_be_disabled()
        current = t.state()['roster']
        assert current['entries']['V2']['connected'] is False
        self.shot('added')
        stop_test_process(t.child)
        t.server()
        p.reload()
        expect(m('name')).to_have_text('叉车乙')
        assert t.state()['roster'] == current
        self.record([12, 14, 25], '重名 409 后补入 V2，更新 V1，服务器原库重启后 V2 断开且档案修订保留')
        m('remove').click()
        self.item('managed-remove-dialog').locator('[value=dismiss]').click()
        expect(m('name')).to_have_text('叉车乙')
        m('remove').click()
        self.item('managed-remove-dialog').locator('[data-close-managed-remove]').click()
        assert t.state()['roster'] == current
        self.record([18], '取消和关闭删除弹窗均未改变清单')
        p.locator('a[href="/vehicles/2/debug"]').click()
        expect(self.item('debug-control-status')).to_contain_text('已断开')
        expect(self.op('acquire')).to_be_disabled()
        self.click('debug-exit')
        expect(m('name')).to_have_text('叉车乙')
        self.record([28, 39], '离线档案可进入和退出调试，控制权按钮禁用，返回选中 V2')
        p.locator('a[href="/vehicles/2/debug"]').click()
        self.act('connect')
        expect(self.item('debug-control-status')).to_contain_text('在线')
        self.act('status', 'DEV-2')
        self.act('verify', 'fork_height')
        self.act('disconnect')
        expect(self.item('debug-control-status')).to_contain_text('已断开')
        self.click('debug-exit')
        expect(m('name')).to_have_text('叉车乙')
        p.locator('[data-managed-vehicle="r:1"]').click()
        p.locator('a[href="/vehicles/1/debug"]').click()
        self.act('status', 'DEV-1')
        selected = [x['body']['vehicle'] for x in self.calls if x['url'].endswith('/controller')]
        assert selected == ['V2', 'V2', 'V1'], selected
        self.click('debug-exit')
        expect(m('name')).to_have_text('叉车甲')
        self.record([30, 31, 34, 35, 40, 42], '连接 V2、查询与复核 DEV-2、断开切车后只查询 DEV-1，调试返回原档案')
        p.locator('[data-managed-vehicle="r:2"]').click()
        m('remove').click()
        self.item('managed-remove-dialog').locator('[value=confirm]').click()
        expect(m('list').locator('article')).to_have_count(1)
        assert set(t.state()['roster']['entries']) == {'V1'}
        assert not (t.folder / 'accepted-0.jsonl').read_text()
        assert not (t.folder / 'reserve-accepted.jsonl').read_text()
        self.record([17], '仅删除已退出且断开的 V2，保留唯一车辆与控制器清单，零导航接收')

    def pages(self):
        t, p = self.t, self.page
        multiple(t, p)
        self.item('managed-page-size').select_option('20')
        expect(self.managed('list').locator('article')).to_have_count(12)
        self.item('managed-page-size').select_option('50')
        expect(self.item('managed-next')).to_be_disabled()
        self.item('managed-page-size').select_option('10')
        self.item('managed-page-jump').fill('99')
        self.item('managed-page-jump').blur()
        expect(self.item('managed-page')).to_have_text('2')
        self.item('managed-page-jump').fill('0')
        self.item('managed-page-jump').blur()
        expect(self.item('managed-page')).to_have_text('1')
        self.record(
            [20, 21, 22, 23, 26, 'V-page-size', 'V-jump'],
            '12 台，10/20/50 条切换，页码首末限位，V12 位置为 88 m，退出保留第 2 页，860 px 窄屏无横向溢出',
        )

    def wire(self, ids):
        import base64

        seen = []
        for line in (self.folder / 'wire.jsonl').read_text(encoding='utf8').splitlines():
            row = json.loads(line)
            if row['direction'] != 'rx':
                continue
            data = base64.b64decode(row['frame'])
            op = int.from_bytes(data[8:10], 'big')
            if op in ids:
                assert int.from_bytes(data[4:8], 'big') == len(data) - 16
                seen.append([op, json.loads(data[16:] or b'{}')])
        return seen

    def jogging(self, position):
        t, p = self.t, self.page
        status = self.item('debug-control-status')
        panel = self.item('debug-position-panel' if position else 'debug-panel')
        for key in ('forward', 'reverse', 'left', 'right'):
            before = t.state()['vehicle']['pose']
            n = len(self.wire([2010]))
            panel.locator('[data-debug-action=' + key + ']').click()
            expect(self.item('rk-result')).to_contain_text('限时点动请求已发送')
            wait(lambda: len(self.wire([2010])) == n + 1)
            time.sleep(0.32)
            after = wait(
                lambda: (
                    r['pose'] if (r := t.state()['vehicle'])['stopped'] and r['pose'] != before else None
                ),
                5,
            )
            if key in ('forward', 'reverse'):
                assert (after[0] - before[0]) * (1 if key == 'forward' else -1) > 0.01, (key, after, before)
            else:
                assert (after[2] - before[2]) * (1 if key == 'left' else -1) > 0.005
            if not position:
                self.act('stop', '已确认停止点动')
                expect(status).to_contain_text('已停稳')
        data = [v for _, v in self.wire([2010])][-4:]
        assert all(r['duration'] == 250 for r in data)
        assert [(r['vx'], r['w']) for r in data] == [(0.1, 0), (-0.1, 0), (0.1, 0.05), (0.1, -0.05)]
        self.record(
            [79, 80, 81, 82] if position else [53, 54, 55, 56, 57],
            '四方向各一次 2010，独立报文 250 ms，编码速度与位姿变化方向相符，停稳后才下一步',
        )

    def motion(self):
        t, p = self.t, self.page
        t.provision()
        self.goto('/vehicles/1/debug')
        status = self.item('debug-control-status')
        expect(status).to_contain_text('已定位')
        result = self.item('rk-result')
        panel = self.item('debug-panel')
        linear = panel.locator('input[name=linear_mps]').first
        linear.fill('0.15')
        panel.locator('[data-debug-action=forward]').click()
        expect(result).to_contain_text('点动速度限')
        linear.fill('0.10')
        self.item('rk-height').fill('1.61')
        self.act('fork', '超出车型叉高')
        assert not self.wire([2010, 6040])
        self.shot('parameters')
        self.record([70, 71], '越界速度 0.15 和叉高 1.61 均被拒绝，没有 2010 或 6040 请求')
        self.jogging(False)
        for op, n in [('translate', 3055), ('rotate', 3056), ('arc', 3058)]:
            row = p.locator('.debug-nav-row').filter(has=p.locator('[data-rk=' + op + ']'))
            before = t.state()['vehicle']['pose']
            self.act(op)
            expect(status).to_contain_text('运动中')
            wait(lambda: t.state()['vehicle']['pose'] != before)
            row.locator('[data-rk=cancel_debug]').click()
            expect(result).to_contain_text('调试已取消')
            expect(status).to_contain_text('已停稳')
            assert t.state()['vehicle']['navigation'] == 6
        assert [n for n, _ in self.wire([3055, 3056, 3058, 3003])] == [3055, 3003, 3056, 3003, 3058, 3003]
        self.record([58, 59, 60, 61, 62, 63], '平动、转动、弧线真实位姿变化，各由本行 3003 停止，导航 6 且停稳')
        self.act('soft_stop', '已确认软急停')
        expect(status).to_contain_text('急停')
        self.answer = False
        self.act('soft_reset')
        assert t.state()['vehicle']['soft']
        self.act('soft_reset', '软急停已复位')
        assert not t.state()['vehicle']['soft']
        self.record([64, 65], '软急停复核，取消复位保持急停，再确认后解除')
        for op, value in [('raise', 0.135), ('lower', 0.085), ('fork', 0.32)]:
            if op == 'fork':
                self.item('rk-height').fill(str(value))
            n = len(self.wire([6040]))
            self.act(op)
            wait(lambda: len(self.wire([6040])) == n + 1)
            expect(self.item('debug-fork-feedback')).to_contain_text(f'{value:.3f}')
            wait(lambda: not t.state()['fork_request'])
        self.act('fork_stop', '等待货叉停稳反馈')
        wait(lambda: not t.state()['fork_request'])
        assert [v['height'] for op, v in self.wire([6040])] == [0.135, 0.085, 0.32]
        assert len(self.wire([6041])) == 1
        self.record([66, 67, 68, 69], '升降 0.05 m、定高 0.32 m 和 6041 停叉均有真实请求及稳定反馈')
        self.act('cancel_loc', '已取消重定位')
        self.item('rk-location').select_option('A1')
        self.act('locate', '定位查询一致')
        expect(status).to_contain_text('已定位')
        self.tab('position')
        canvas = self.item('map-canvas')
        expect(canvas).to_have_attribute('data-vehicle-visible', 'true')
        self.click('zoom-in')
        expect(self.item('map-scale')).to_contain_text('125%')
        self.click('zoom-out')
        expect(self.item('map-scale')).to_contain_text('100%')
        self.drag(canvas, 85, 46)
        assert self.item('rk-x').input_value() == ''
        self.click('fit')
        expect(self.item('map-scale')).to_contain_text('100%')
        before = len(self.calls)
        canvas.click(
            position=dict(x=canvas.bounding_box()['width'] * 0.51, y=canvas.bounding_box()['height'] * 0.46)
        )
        expect(result).to_contain_text('已选地图坐标')
        assert (
            self.item('rk-x').input_value() and self.item('rk-y').input_value() and len(self.calls) == before
        )
        self.shot('pick-position')
        self.record([73, 74, 75, 76, 77], '位置窗口放大、缩小、平移后未选位置，复位后点图只填入坐标，没有直接发车')
        self.jogging(True)
        self.tab('control')
        self.item('rk-x').fill('0')
        self.item('rk-y').fill('0')
        self.item('rk-angle').fill('0')
        self.act('locate_xy', '定位查询一致')
        wait(lambda: t.state()['vehicle']['station'] == 'A1')
        assert [n for n, _ in self.wire([2002, 2004])] == [2002, 2004, 2002, 2002]
        self.record([50, 51, 52], '2004 取消定位，随后站点和坐标两种方式均经 2002 及位置回读回到 A1')
        self.act('exclude')
        expect(status).to_contain_text('未纳入调度')
        self.act('include')
        expect(status).to_contain_text('调度已启用')
        self.record([32], '核实车号、停靠和图版后重新纳入 V1')
        self.act('maps', '控制器地图')
        self.item('rk-source').select_option('plant')
        self.act('download', '已保存地图')
        assert self.wire([4011])[-1][1] == {'map_name': 'plant'}
        self.record([48, 49], '查询 1300 地图清单，选中 plant 后 4011 读回入库')
        self.tab('charge')
        self.item('rk-cp').select_option('CP')
        self.item('rk-leave').select_option('B1')
        self.act('charge')
        expect(self.item('rk-power')).to_contain_text('正在补能', timeout=20000)
        levels = [r['soc'] for r in t.motion() if r['charging']]
        wait(lambda: t.state()['vehicle']['soc'] > levels[0])
        self.shot('power')
        self.act('stop_charge')
        expect(self.item('rk-power')).to_contain_text('无活动充电单', timeout=20000)
        j = t.state()['tasks'][0]
        assert j['state'] == 'cancelled' and j['interrupted'] and t.state()['vehicle']['station'] == 'B1'
        assert not t.state()['vehicle']['charging'] and not t.state()['vehicle']['attached']
        assert [v['status'] for _, v in self.wire([6005])] == [True, False]
        t.verify()
        self.record([84, 85, 86, 87], '点选 CP 与 B1，接触后 6005 通电，电量上涨后中止；确认停供、离桩、空载驶离，订单已取消')

    def scan(self):
        t, p = self.t, self.page
        self.goto('/vehicles/1/debug')
        self.act('acquire', '已核实本服务持有控制权')
        self.act('scan', '6100')
        assert t.state()['scan']['state'] == 'starting'
        expect(self.op('scan')).to_be_disabled()
        self.act('scan_sync', '已恢复扫图状态')
        expect(self.item('mapping-readiness')).to_contain_text('扫图中')
        expect(self.item('rk-image-time')).to_contain_text('模拟扫描')
        assert self.item('rk-image').evaluate('img=>img.naturalWidth') == 560
        assert len(self.wire([6100])) == 1
        self.shot('recovered-scan')
        self.record([43, 44, 46], '6100 受理后丢应答，回查 1025 与推送恢复扫描，只有一次 6100，预览图 560 px')
        self.act('finish', '等待建图结果')
        expect(self.item('mapping-readiness')).to_contain_text('等待获取')
        self.act('scan_sync', '请继续获取建图结果')
        assert t.state()['scan']['state'] == 'building'
        self.act('result', '地图已存为草稿')
        wait(lambda: not t.state()['scan'])
        assert len(self.wire([6101])) == 1
        assert any(req.get('return_resultmap') for _, req in self.wire([1025]))
        assert t.api('state')['maps'][0]['scan_draft']
        self.record([45, 47], '结束只发送一次 6101，结果生成中不因空闲而丢弃，轮询至入库草稿')

    def diagnostics(self):
        t, p = self.t, self.page
        t.provision()
        self.goto('/vehicles/1/debug')
        expect(self.item('debug-control-status')).to_contain_text('已定位')
        self.act('diagnose', 'runtime')
        expect(self.item('rk-result')).to_contain_text('brake')
        assert all(
            op in [n for n, _ in self.wire([1002, 1008, 1061, 1102])] for op in [1002, 1008, 1061, 1102]
        )
        expect(self.op('clear_errors')).to_be_disabled()
        self.record(['V-diagnose'], '诊断查询 1002、1008、1061、1102，未报故障时禁止清错')

        def device(ticket, action, params):
            return t.command(
                'device',
                action=action,
                parameters=params,
                confirm=True,
                reason='isolated test',
                ticket=ticket,
                map_id=t.mid,
                revision=t.state()['roster']['revision'],
            )

        device('reported-error', 'error', {'msg': 'Maintenance fixture'})
        wait(lambda: t.state()['vehicle']['errors'])
        self.answer = False
        self.act('clear_errors')
        assert t.state()['vehicle']['errors'] and not self.wire([4009])
        self.answer = '核实模拟测试故障已处理'
        self.act('clear_errors', '已回读确认故障清除')
        expect(self.op('clear_errors')).to_be_disabled()
        assert not t.state()['vehicle']['errors'] and len(self.wire([4009])) == 1
        self.record(['V-clear'], '注入 4800 故障，取消复核时未发清除，再确认后 4009 回读一致')
        try:
            device('late-arrival', 'single_test', {'id': 'B1'})
        except ValueError as error:
            assert error.args[0] == 409 and '未决' in str(error), error
        else:
            raise AssertionError('expected a pending slow trip')
        assert t.state()['device_intent']['ticket'] == 'late-arrival'
        expect(self.op('verify_device')).to_be_visible()
        wait(lambda: t.state()['vehicle']['station'] == 'B1', 22)
        self.act('verify_device', '已核对调试终态')
        assert not t.state()['device_intent'] and len(self.wire([3051])) == 1 and not self.wire([3066])
        assert (
            len([r for r in t.motion() if r['event'] == 'completed' and r['task_id'] == 'late-arrival']) == 1
        )
        self.shot('verified')
        self.record(['V-review'], '单车调试 3051 超过 6 s 保留原编号，终态后页面核对释放，无重发')

    def readonly(self):
        t, p = self.t, self.page
        self.goto('/vehicles')
        expect(self.managed('edit')).to_be_disabled()
        expect(self.managed('add')).to_be_disabled()
        expect(self.managed('remove')).to_be_disabled()
        p.locator('.managed-debug').first.click()
        expect(self.item('debug-control-status')).to_contain_text('只读')
        self.act('status', 'DEV-1')
        self.act('verify', 'fork_height')
        for op in [
            'acquire',
            'release',
            'soft_stop',
            'soft_reset',
            'disconnect',
            'exclude',
            'jog',
            'fork',
            'scan',
            'locate',
            'translate',
        ]:
            expect(self.op(op)).to_be_disabled()
        self.tab('charge')
        expect(self.op('charge')).to_be_disabled()
        self.tab('position')
        expect(self.op('acquire')).to_be_disabled()
        expect(self.op('jog')).to_be_disabled()
        assert not self.wire([4005, 4006, 6004, 2010, 6040, 6100, 2002, 3055, 6005, 3066])
        self.record(['V-readonly'], '只读配置可看详情、查控制器，档案、调试、充电和位置控制均禁用，无控制帧')

    def ownership(self):
        t, p = self.t, self.page
        with lock_socket(t):
            self.goto('/vehicles/1/debug')
            note = p.locator('.debug-control-side section:first-child .debug-note')
            expect(note).to_contain_text('local-observer')
            expect(self.op('acquire')).to_be_disabled()
            expect(self.op('release')).to_be_disabled()
            self.tab('position')
            expect(self.op('acquire')).to_be_disabled()
            self.tab('charge')
            self.tab('control')
            assert not self.calls
            try:
                t.command('acquire')
            except ValueError as e:
                assert e.args[0] == 409
            else:
                raise AssertionError('took another owner lock')
            self.shot('external')
        self.record([29, 38, 72, 83], '独立外部 TCP 客户端持锁，三个标签只读切换，两处申请入口禁用，服务端同时拒绝抢占')
        expect(note).to_have_text('未持有控制权')
        self.act('acquire', '已核实本服务持有控制权')
        expect(note).to_have_text('已持有控制权')
        self.answer = False
        before = len(self.calls)
        self.act('release')
        assert t.state()['vehicle']['owned'] and len(self.calls) == before
        self.act('release', '已确认控制权释放')
        expect(note).to_have_text('未持有控制权')
        self.tab('position')
        self.act('acquire', '已核实本服务持有控制权')
        self.tab('control')
        self.act('exclude')
        expect(self.item('debug-control-status')).to_contain_text('未纳入调度')
        expect(self.op('include')).to_be_disabled()
        self.act('release', '已确认控制权释放')
        p.locator('.rk-details summary').click()
        expect(p.locator('.rk-details pre')).to_contain_text('acquire')
        self.shot('audit')
        assert not t.state()['vehicle']['owned'] and not t.state()['roster']['entries']['V1']['enabled']
        self.record([33, 36, 37, 41, 78], '两处申请经 4005 复核，撤销确认时未写入，释放后 1060 无锁，未载图退出调度，联调日志可查')


def fixture(t, name):
    if name == 'scan':
        t.controller_args += ['--fault', 'lost-scan']
    if name in ('diagnostics', 'readonly'):
        cfg = roster(1, t.base)
        cfg['vehicles'][0]['interfaces'] = ['diagnostics', 'alerts', 'debug_route']
        if name == 'readonly':
            cfg.update(write=False, allow_motion=False)
        t.speed = 0.65
        t.config.write_text(json.dumps(cfg), encoding='utf8')
    if name == 'motion':
        t.charge_rate = 0.01
    if name == 'list':
        cfg = roster(1, t.base)
        cfg['reserve'] = [roster(2, t.base)['vehicles'][1]]
        t.config.write_text(json.dumps(cfg), encoding='utf8')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    names = ['list', 'ownership', 'pages', 'motion', 'scan', 'diagnostics', 'readonly']
    p.add_argument('--cases', nargs='+', choices=names, default=names)
    args = p.parse_args()
    run_suite(Vehicles, args.cases, args.folder, 35104, 18747, fixture, dict(pages=12))
