"""CAS task records and their durable relation to the live TCP queue."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import expect
from robokit_catalog_browser import Check, run_suite
from robokit_trial import wait


class Records(Check):
    def box(self, key):
        return self.item('cas-task-' + key)

    def field(self, key):
        return self.box('form').locator('[name=' + key + ']')

    def row(self, name):
        return self.box('table').locator('tbody tr').filter(has_text=name)

    def action(self, name, operation):
        return self.row(name).locator('[data-cas-action=' + operation + ']')

    def ready(self):
        self.goto('/tasks')
        expect(self.box('table')).to_have_attribute('aria-busy', 'false')
        expect(self.box('fleet-link')).to_be_visible()
        expect(self.box('new')).to_be_enabled()
        expect(self.box('refresh')).to_be_enabled()
        expect(self.page.locator('[data-cas-init][inert]')).to_have_count(0)

    def _counts(self, total, *, chain=False):
        # An unread list cannot prove either zero tasks or the size of a preserved draft list.
        expect(self.box('count')).to_have_text('条数待核实' if total is None else f'共 {total} 条')
        if not chain:
            values = ['—'] * 4 if total is None else [str(total), '0', '0', str(total)]
            expect(self.box('stats').locator('[data-cas-stat]')).to_have_text(values)

    def _repeat_entry(self, case, path, *, query='', script=False):
        """Repeat the same entry with only the browser-side resource unavailable."""
        p, t = self.page, self.t
        self.ready()
        self.box('fleet-link').click()
        expect(self.item('rk-cars')).to_contain_text('V1')
        self.item('rk-link').click()
        expect(self.item('managed-vehicle-add')).to_be_visible()
        held = []
        target = t.url + path

        def isolate(route):
            assert route.request.method == 'GET'
            held.append(route)
            if script:
                route.abort('failed')

        p.route(target, isolate)
        try:
            with p.expect_request(target):
                self.goto('/tasks' + query)
            link = p.locator('a[href="/tasks/fleet"]')
            expect(link).to_have_count(1)
            expect(link).to_be_visible()
            if script:
                expect(self.box('new')).to_be_disabled()
                expect(self.box('refresh')).to_be_disabled()
                expect(p.locator('[data-cas-init][inert]')).to_have_count(4)
                expect(self.box('table')).to_contain_text('F5 重新加载本页')
                expect(self.box('stats').locator('[data-cas-stat]')).to_have_text(['—'] * 4)
                expect(self.box('count')).to_be_empty()
            else:
                expect(self.box('notice')).to_contain_text('读取超时')
                expect(self.box('table')).to_have_attribute('aria-busy', 'false')
                expect(self.box('table')).not_to_contain_text('暂无匹配任务')
                self._counts(None, chain=case == 'chain')
            self.shot('isolated')
        finally:
            # Finish pending requests before removing the last route. Edge can
            # release them immediately when the interception pattern is removed.
            if not script:
                for route in held:
                    route.abort('aborted')
            p.unroute(target, isolate)
        assert held
        if not script:
            with p.expect_response(lambda r: r.url.startswith(target.rstrip('*')) and r.status == 200):
                self.box('refresh').click()
            expect(self.box('notice')).to_be_empty()
            expect(self.box('table')).to_contain_text('暂无匹配任务')
            self._counts(0, chain=case == 'chain')
        expect(link).to_have_count(1)
        link.click()
        expect(self.item('rk-cars')).to_contain_text('V1')
        p.locator('.rk-head a[href="/maps"]').click()
        expect(self.item('map-import-open')).to_be_visible()
        if script:
            self.ready()
            expect(self.box('table')).to_contain_text('暂无匹配任务')
            self._counts(0)
        assert not self.calls and not self.dialogs and not self.failures
        assert not t.state()['tasks'] and not t.state()['vehicles']['V1']['owned']
        assert not (t.folder / 'accepted-0.jsonl').stat().st_size
        self.record(['T-reentry-' + case], '从车辆页再次进入，保留唯一车队调度入口，复验地图库跳转，无写请求')

    def entry_script(self):
        self._repeat_entry('script', '/cas-tasks.js', script=True)

    def entry_state(self):
        self._repeat_entry('state', '/api/field/state')

    def entry_path(self):
        self._repeat_entry('path', '/api/task-management/path?*')

    def entry_chain(self):
        self._repeat_entry('chain', '/api/task-management/chain?*', query='?tab=chain')

    def entry_draft(self):
        """A late draft read freezes the old draft. A delayed POST must retain a single revision."""
        t, p = self.t, self.page
        t.provision()
        name = 'reentry-preserved'
        record = t.api('task-management/path', dict(taskName=name, taskType='inspection', map_id=t.mid))
        key = 'task-management/path/' + record['id']
        self.ready()
        expect(self.action(name, 'edit')).to_be_enabled()
        self._counts(1)
        held = []
        target = t.url + '/api/task-management/path?*'

        def pause(route):
            held.append(route)

        p.route(target, pause)
        try:
            with p.expect_request(target):
                self.box('refresh').click()
            expect(self.box('notice')).to_contain_text('读取超时')
            expect(self.action(name, 'view')).to_be_enabled()
            for keyname in ('edit', 'execute', 'delete'):
                expect(self.action(name, keyname)).to_be_disabled()
            self._counts(None)
            self.shot('preserved')
        finally:
            for route in held:
                assert route.request.method == 'GET'
                route.abort('aborted')
            p.unroute(target, pause)
        assert held and not self.calls and t.api(key) == record
        self.box('refresh').click()
        expect(self.box('notice')).to_be_empty()
        self._counts(1)
        self.action(name, 'edit').click()
        self.opened()
        self.field('pathName').fill('reentry-checked')
        held.clear()
        target = t.url + '/api/' + key
        p.route(target, pause)
        try:
            with p.expect_request(target):
                self.box('save').click()
            # Keep the write pending beyond the read deadline. The browser must not retry it.
            p.wait_for_timeout(2600)
            assert len(held) == 1 and held[0].request.method == 'POST'
            assert not self.calls and t.api(key) == record
            expect(self.box('save')).to_be_disabled()
            with p.expect_response(lambda r: r.url == target and r.status == 200):
                held[0].continue_()
        finally:
            p.unroute(target, pause)
        expect(self.row('reentry-checked')).to_be_visible()
        updated = t.api(key)
        assert updated['id'] == record['id'] and updated['revision'] == record['revision'] + 1
        assert updated['taskName'] == 'reentry-checked' and len(self.calls) == 1
        assert self.calls[0]['method'] == 'POST' and not (t.folder / 'accepted-0.jsonl').stat().st_size
        self.record(['T-reentry-draft'], '草稿读取超时后仅可查看，刷新后恢复。写入延迟超过读取时限，只提交一次')

    def tab(self, key):
        b = self.page.locator('[data-cas-kind=' + key + ']')
        b.click()
        expect(b).to_have_attribute('aria-pressed', 'true')
        expect(self.box('table').locator('table')).to_have_attribute('data-kind', key)

    def opened(self):
        expect(self.box('form-dialog')).to_be_visible()
        expect(self.box('save')).to_be_enabled()

    def draft(self):
        p, t = self.page, self.t
        t.provision()
        self.ready()
        self.tab('chain')
        expect(self.box('stats')).to_be_hidden()
        self.tab('path')
        expect(self.box('stats')).to_be_visible()
        self.record([129, 130], '切换路径和自定义任务，列表列名、筛选栏与按钮更新')
        for label in ('取消', '关闭'):
            self.box('new').click()
            self.opened()
            self.field('pathName').fill('aborted')
            self.box('form').get_by_role('button', name=label, exact=True).click()
            expect(self.box('form-dialog')).to_be_hidden()
        assert not self.calls
        self.record([137, 144, 145], '取消创建与右上角关闭未写入')
        self.box('new').click()
        self.opened()
        self.field('taskType').select_option('transport')
        self.field('pathName').fill('fixture-one')
        self.field('pathDesc').fill('本机审查')
        for k, v in [
            ('startStation', 'P'),
            ('endStation', 'D'),
            ('startOperation', 'pickup'),
            ('endOperation', 'dropoff'),
            ('pry', 'high'),
            ('endPoint', 'B1'),
        ]:
            self.field(k).select_option(v)
        self.field('runHeight').fill('.27')
        self.field('startHeight').fill('.33')
        self.field('endHeight').fill('.10')
        points = self.box('waypoints').locator('li')
        for name in ('A1', 'B1'):
            self.box('add-waypoint').click()
            points.last.locator('select').select_option(name)
        points.last.locator('[data-cas-waypoint=up]').click()
        expect(points.first.locator('select')).to_have_value('B1')
        points.first.locator('[data-cas-waypoint=down]').click()
        expect(points.first.locator('select')).to_have_value('A1')
        points.last.locator('[data-cas-waypoint=remove]').click()
        expect(points).to_have_count(1)
        self.box('form').locator('.cas-task-switch').click()
        expect(self.field('isCycle')).to_be_checked()
        self.shot('path')
        self.box('save').click()
        expect(self.row('fixture-one')).to_contain_text('待执行')
        record = t.api('task-management/path?state=draft')['items'][0]
        assert record['isCycle'] and record['waypoint'] == ['A1'] and record['runHeight'] == 0.27
        assert record['startPos']['forkHeight'] == 0.33 and record['endPos']['forkHeight'] == 0.10
        assert record['map_id'] == t.mid and record['revision'] == 1
        self.record([139, 140, 141, 142, 143, 146], '必经点增删、上移下移及循环开关保存后按修订 1 和当前地图读回')
        self.action('fixture-one', 'view').click()
        expect(self.box('detail')).to_contain_text('本机审查')
        expect(self.box('detail')).to_contain_text('0.33')
        self.box('detail-dialog').get_by_role('button', name='关闭', exact=True).last.click()
        expect(self.box('detail-dialog')).to_be_hidden()
        self.action('fixture-one', 'edit').click()
        self.opened()
        expect(self.field('isCycle')).to_be_checked()
        self.field('pathName').fill('fixture-edited')
        self.box('save').click()
        expect(self.row('fixture-edited')).to_be_visible()
        latest = t.api('task-management/path/' + record['id'])
        assert latest['revision'] == 2 and latest['taskName'] == 'fixture-edited'
        self.action('fixture-edited', 'edit').click()
        self.opened()
        other = t.api(
            'task-management/path/' + record['id'],
            dict(taskType='transport', taskName='updated-by-2', revision=2, pry='high', map_id=t.mid),
        )
        self.field('pathName').fill('stale')
        self.box('save').click()
        expect(self.box('form-status')).to_contain_text('更新')
        assert t.api('task-management/path/' + record['id']) == other and other['revision'] == 3
        self.box('form').get_by_role('button', name='取消').click()
        self.record([148, 149, 153, 154, 'T-stale'], '详情高度与备注匹配，修订 2 已保存，旧表单不能覆盖另一入口的修订 3')
        for i in range(13):
            t.api('task-management/path', dict(taskName=f'batch-{i:02}', taskType='inspection', map_id=t.mid))
        self.box('refresh').click()
        expect(self.box('count')).to_have_text('共 14 条')
        self.box('next').click()
        expect(self.box('current')).to_have_text('2')
        expect(self.box('table').locator('tbody tr')).to_have_count(4)
        self.box('previous').click()
        expect(self.box('current')).to_have_text('1')
        self.box('jump').fill('99')
        self.box('jump').blur()
        expect(self.box('current')).to_have_text('2')
        self.box('size').select_option('20')
        expect(self.box('table').locator('tbody tr')).to_have_count(14)
        self.box('size').select_option('50')
        expect(self.box('current')).to_have_text('1')
        self.record([131, 135, 136, 'T-size', 'T-jump'], '14 条真实草稿，10/20/50 条每页、跳页、前后翻页及刷新计数一致')
        for key, n in [('running', 0), ('completed', 0), ('pending', 14), ('total', 14)]:
            button = p.locator('[data-cas-filter=' + key + ']')
            button.click()
            expect(button).to_have_attribute('aria-pressed', 'true')
            expect(self.box('count')).to_have_text(f'共 {n} 条')
        filters = self.box('filters')
        filters.locator('[name=search]').fill('updated')
        filters.locator('[name=priority]').select_option('high')
        filters.locator('[name=state]').select_option('pending')
        filters.locator('[name=from]').fill('2020-02-02')
        filters.locator('[name=to]').fill('2020-01-01')
        filters.locator('[type=submit]').click()
        expect(self.box('notice')).to_contain_text('结束日期')
        filters.locator('[name=to]').fill('2099-10-10')
        filters.locator('[type=submit]').click()
        expect(self.box('count')).to_have_text('共 1 条')
        expect(self.action('updated-by-2', 'execute')).to_be_disabled()
        self.shot('query')
        for width in (1440, 1280, 860):
            p.set_viewport_size(dict(width=width, height=940))
            data = self.box('table').evaluate(
                """table=>{
              const cells=[...table.querySelectorAll('tbody tr:first-child td')];
              const bounds=cells.map(el=>el.getBoundingClientRect());
              return [document.documentElement.scrollWidth<=innerWidth,
                bounds.every((b,i)=>bounds.slice(0,i).every(a=>
                  a.right<=b.left+.5||a.bottom<=b.top+.5||a.left>=b.right-.5||a.top>=b.bottom-.5)),
                table.scrollWidth<=table.clientWidth+1];
            }"""
            )
            assert all(data), (width, data)
        self.shot('narrow')
        p.set_viewport_size(dict(width=1440, height=960))
        filters.locator('[type=reset]').click()
        expect(self.box('count')).to_have_text('共 14 条')
        self.record([132, 133, 134], '统计四卡可筛选；非法时间区间拒绝；名称、高优先级、状态、日期交集命中一条；重置恢复全部')
        self.action('updated-by-2', 'delete').click()
        self.box('confirm-dialog').locator('[value=dismiss]').click()
        expect(self.row('updated-by-2')).to_be_visible()
        self.action('updated-by-2', 'delete').click()
        self.box('confirm-dialog').locator('[data-cas-close]').click()
        self.action('updated-by-2', 'delete').click()
        self.box('confirm-button').click()
        expect(self.box('count')).to_have_text('共 13 条')
        assert t.api('task-management/path?state=archived')['items'][0]['id'] == record['id']
        assert not t.state()['tasks'] and not (t.folder / 'accepted-0.jsonl').read_text()
        t.restart()
        self.ready()
        expect(self.box('count')).to_have_text('共 13 条')
        self.record([150, 151, 152], '两次撤销删除，最终确认归档，原库重启后仍留 13 条，车端未接收任何段')

    def interrupted_status(self, name, key):
        """Only the browser's status channel fails. The device and task API stay available."""
        p, t = self.page, self.t
        url = t.url + '/api/field/state'
        before = len(self.calls)
        samples = {}
        original = t.api('task-management/chain/' + key)

        for suffix, change in [
            ('', dict(taskName='stale-edit', steps=original['steps'])),
            ('/delete', {}),
        ]:
            try:
                t.api('task-management/chain/' + key + suffix, dict(revision=original['revision'], **change))
                raise AssertionError('changed a submitted record')
            except ValueError as error:
                assert error.args[0] == 409 and '已提交' in json.loads(error.args[1])['error'], error
        assert t.api('task-management/chain/' + key) == original

        def sample(label):
            samples[label] = dict(
                message=self.box('notice').inner_text(),
                items=self.box('table').locator('tbody tr').evaluate_all(
                    """rows => rows.map(r=>({
                        name:r.cells[1].innerText, state:r.querySelector('.cas-task-state[data-state]').innerText,
                        enabled:[...r.querySelectorAll('button:enabled')].map(b=>b.dataset.casAction),
                        reasons:[...new Set([...r.querySelectorAll('button:disabled')].map(b=>b.title))]
                    }))"""
                ),
            )
            (t.folder / 'state-interruption.json').write_text(
                json.dumps(samples, indent=2, ensure_ascii=False), encoding='utf8'
            )

        def refuse(route):
            assert route.request.method == 'GET'
            route.abort('connectionrefused')

        sample('initial')
        search = self.box('filters')
        search.locator('[name=state]').select_option('pending')
        search.locator('[type=submit]').click()
        expect(self.action(name, 'cancel')).to_be_enabled()
        p.route(url, refuse)
        try:
            with p.expect_event('requestfailed', predicate=lambda req: req.url == url):
                self.box('refresh').click()
            # Wait for a real change in the queued row before reading both tabs.
            expect(self.action(name, 'cancel')).to_be_disabled()
            sample('chain')
            self.shot('chain-interrupted')
            self.action(name, 'view').click()
            expect(self.box('detail')).to_contain_text('状态待核')
            self.page.keyboard.press('Escape')
            self.tab('path')
            sample('path')
            self.shot('path-interrupted')
            self.tab('chain')
        finally:
            p.unroute(url, refuse)
        for tab, names in [('chain', {name}), ('path', {'parked', 'stored-draft'})]:
            seen = samples[tab]
            assert {x['name'] for x in seen['items']} == names, seen
            assert '调度状态暂不可用' in seen['message'], seen
            assert all(x['state'] == ('待执行' if x['name'] == 'stored-draft' else '状态待核') for x in seen['items'])
            assert all(
                x['enabled'] == ['view'] and len(x['reasons']) == 1 and '调度状态暂不可用' in x['reasons'][0]
                for x in seen['items']
            ), seen
        assert not (t.folder / 'accepted-0.jsonl').read_text()
        assert len(self.calls) == before and t.task(key, 'queued')['grant_seed']
        expect(self.action(name, 'cancel')).to_be_enabled()
        expect(self.box('notice')).to_be_empty()
        sample('reconnected')

        def changed(route):
            route.fulfill(json=dict(profile='offline', tasks=[]))

        p.route(url, changed)
        try:
            self.box('refresh').click()
            expect(self.box('notice')).to_contain_text('运行模式已变化')
            expect(self.row(name)).to_contain_text('状态待核')
            sample('changed')
            assert samples['changed']['items'][0]['enabled'] == ['view']
        finally:
            p.unroute(url, changed)
        self.box('refresh').click()
        expect(self.action(name, 'cancel')).to_be_enabled()
        expect(self.box('notice')).to_be_empty()
        assert len(self.calls) == before
        self.record(['T-state-gap'], '状态读取中断或返回其他运行模式，保留原任务，仅可查看。恢复后可撤销原单')

    def withdraw(self):
        # Keep V1 parked so the task stays queued. Only the original CAS row may cancel it.
        t = self.t
        t.provision()
        t.orders([dict(id='parked', robot='V1', target='A1', type='standby')])
        t.task('parked', 'standby')
        t.api('task-management/path', dict(taskName='stored-draft', taskType='inspection', map_id=t.mid))
        self.ready()
        self.tab('chain')
        self.box('new').click()
        self.opened()
        name = 'queued-withdraw'
        self.field('chainName').fill(name)
        self.field('chainJson').fill(json.dumps([dict(source_id='A1', id='B1')]))
        self.box('save').click()
        expect(self.row(name)).to_contain_text('待执行')
        key = t.api('task-management/chain')['items'][0]['id']
        self.action(name, 'execute').click()
        j = t.task(key, 'queued')
        assert not j.get('output_ns') and not j.get('grant')
        expect(self.action(name, 'cancel')).to_be_enabled()
        assert self.calls[-1]['url'].endswith('/api/field/execute-record')
        self.interrupted_status(name, key)
        before = len(self.calls)
        self.action(name, 'cancel').click()
        expect(self.box('confirm-title')).to_have_text('取消任务')
        self.box('confirm-dialog').locator('[value=dismiss]').click()
        expect(self.box('confirm-dialog')).to_be_hidden()
        assert len(self.calls) == before and t.task(key, 'queued')['revision'] == j['revision']
        self.action(name, 'cancel').click()
        self.box('confirm-button').click()
        expect(self.row(name)).to_contain_text('已取消')
        expect(self.action(name, 'execute')).to_be_disabled()
        expect(self.action(name, 'cancel')).to_be_disabled()
        assert len(self.calls) == before + 1
        command = self.calls[-1]
        assert command['status'] == 200 and command['body']['operation'] == 'cancel'
        assert command['body']['id'] == key and command['body']['revision'] == j['revision']
        final = t.task(key, 'cancelled')
        assert not final.get('output_ns') and not final.get('grant')
        t.action(t.task('parked', 'standby'), 'finish_standby')
        t.task('parked', 'succeeded')
        t.restart()
        self.goto('/tasks?tab=chain')
        expect(self.row(name)).to_contain_text('已取消')
        assert t.verify()['accepted'] == 0
        self.shot('withdrawn')
        self.record(['T-queue-cancel'], '原任务链行撤回确认不发请求，确认取消仅一次，原库重启后仍已取消，授权和车辆接收均为零')

    def reach(self):
        from robokit_fork_trial import EXTEND, RETRACT

        t = self.t
        t.provision()
        self.ready()
        self.tab('chain')
        self.box('new').click()
        self.opened()
        self.field('chainName').fill('reach-return')
        self.field('chainDesc').fill('到站前移、收回和返程定高')
        steps = [EXTEND, RETRACT, dict(source_id='B1', id='A1', operation='ForkHeight', end_height=0.20)]
        self.field('chainJson').fill(json.dumps(steps))
        self.box('save').click()
        expect(self.row('reach-return')).to_contain_text('待执行')
        d = t.api('task-management/chain')['items'][0]
        assert d['steps'] == steps
        self.action('reach-return', 'execute').click()
        wait(lambda: t.state()['vehicle']['fork']['forward_val'] > 0.03)
        expect(self.action('reach-return', 'cancel')).to_be_disabled()
        self.shot('extending')
        expect(self.row('reach-return')).to_contain_text('已完成', timeout=25000)
        j = t.task(d['id'], 'succeeded')
        assert [v['target'] for v in j['extension_records']] == [0.16, 0.0]
        assert all(row.get('vx', 0) == 0 for row in t.motion() if row.get('reach', 0))
        assert t.state()['vehicle']['fork']['fork_height'] == 0.20
        assert t.state()['vehicle']['station'] == 'A1'
        audit = t.verify()
        assert audit['accepted'] == audit['completed'] == 3
        self.action('reach-return', 'view').click()
        expect(self.box('detail')).to_contain_text('SELF_POSITION')
        self.shot('returned')
        self.record(['T-reach', 'T-end-height'], '到站前移 0.16 m，独立原地收回，返程清场后定高 0.20 m，三段均已核对')

    def chain(self):
        p, t = self.page, self.t
        t.provision()
        self.ready()
        self.tab('chain')
        self.box('new').click()
        self.opened()
        self.field('chainName').fill('height-step')
        self.field('chainDesc').fill('空载定高')
        self.field('chainJson').fill('{')
        self.box('save').click()
        expect(self.box('form-status')).to_contain_text('JSON')
        assert not self.calls
        step = dict(
            source_id='A1',
            id='B1',
            operation='ForkHeight',
            fork_mid_height=0.34,
            method='forward',
            maxSpeed=1.0,
        )
        self.field('chainJson').fill(json.dumps([step]))
        self.box('save').click()
        expect(self.row('height-step')).to_contain_text('待执行')
        d = t.api('task-management/chain')['items'][0]
        assert d['steps'] == [step]
        self.action('height-step', 'view').click()
        expect(self.box('detail')).to_contain_text('ForkHeight')
        self.box('detail-dialog').get_by_role('button', name='关闭').first.click()
        self.record([138, 147], '非法 JSON 未提交，修正后读回任务链步骤、速度和高度')
        self.answer = False
        self.action('height-step', 'execute').click()
        assert not t.state()['tasks']
        self.action('height-step', 'execute').click()
        self.action('height-step', 'pause').click()
        expect(self.row('height-step')).to_contain_text('已暂停')
        held = t.task(d['id'], 'paused')
        for op in ('execute', 'edit', 'delete', 'cancel'):
            expect(self.action('height-step', op)).to_be_disabled()
        t.reject(held, 'cancel')
        assert t.task(d['id'], 'paused')['grant'] == held['grant']
        self.shot('paused')
        self.action('height-step', 'resume').click()
        expect(self.row('height-step')).to_contain_text('已完成', timeout=24000)
        report = t.verify()
        assert report['accepted'] == report['completed'] == 1
        assert t.state()['vehicle']['fork']['fork_height'] == 0.34
        self.action('height-step', 'view').click()
        self.box('detail').get_by_role('link', name='查看授权与执行记录').click()
        expect(self.item('rk-trace')).to_contain_text(held['grant'])
        self.shot('related')
        self.record(
            [156, 157, 184, 'T-trace', 'T-pause', 'T-resume'], '执行自定义直连段、暂停后拒绝撤销及草稿编辑，继续后回读叉高 0.34 m，详情跳到同一授权'
        )
        # Push the finished chain out of the 30 most recent wire jobs.
        t.orders([dict(id='barrier', robot='V1', target='B1', type='standby')])
        t.task('barrier', 'standby')
        t.orders([dict(id=f'archive-{i}', robot='V1', target='A1') for i in range(31)])
        for i in range(31):
            t.action(t.task(f'archive-{i}', 'queued'), 'cancel')
        assert not any(j['id'] == d['id'] for j in t.state()['tasks'])
        self.goto('/tasks?tab=chain')
        expect(self.row('height-step')).to_contain_text('已完成')
        expect(self.action('height-step', 'execute')).to_be_disabled()
        self.action('height-step', 'view').click()
        self.box('detail').get_by_role('link', name='查看授权与执行记录').click()
        expect(self.item('rk-trace')).to_contain_text(held['grant'])
        self.shot('past')
        t.action(t.task('barrier', 'standby'), 'finish_standby')
        t.task('barrier', 'succeeded')
        assert t.verify()['accepted'] == 1
        self.record(['T-old'], '31 笔撤单后原链从最近列表退出；原 CAS 仍显示终态，无法重复执行，授权号可查')
        self.goto('/tasks')
        expect(self.box('count')).to_have_text('共 32 条')
        expect(self.box('stats').locator('[data-cas-stat]')).to_have_text(['32', '0', '1', '0'])
        self.box('jump').fill('4')
        self.box('jump').blur()
        expect(self.box('current')).to_have_text('4')
        expect(self.box('table').locator('tbody tr')).to_have_count(2)
        self.box('filters').locator('[name=search]').fill('archive-0')
        self.box('filters').get_by_role('button', name='查询').click()
        expect(self.box('count')).to_have_text('共 1 条')
        expect(self.row('archive-0')).to_contain_text('已取消')
        for op in ('cancel', 'pause', 'execute', 'delete', 'edit'):
            expect(self.action('archive-0', op)).to_be_disabled()
        self.shot('past-native')
        self.action('archive-0', 'view').click()
        self.box('detail').get_by_role('link', name='查看授权与执行记录').click()
        expect(self.item('rk-trace-title')).to_contain_text('archive-0')
        self.record(['T-archive'], '32 笔原生订单可翻页，最早已撤单只读，按原号查看历史')


def fixture(t, case):
    if case == 'reach':
        from robokit_fork_trial import fixture as configure

        configure(t, case)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    names = ['draft', 'chain', 'reach', 'withdraw']
    entry_cases = ['entry_script', 'entry_state', 'entry_path', 'entry_chain', 'entry_draft']
    p.add_argument('--cases', nargs='+', choices=names + entry_cases, default=names)
    args = p.parse_args()
    run_suite(Records, args.cases, args.folder, 37104, 18771, fixture)
