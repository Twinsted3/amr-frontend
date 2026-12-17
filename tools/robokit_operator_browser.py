"""Exercise registry, commissioning and interrupted charge only on this tool's own loopback trial."""
import argparse
import json
import sys
from playwright.sync_api import sync_playwright, expect
from robokit_trial import Trial, roster, wait


def task_controls(page, t, click, local, tab):
    t.provision()
    page.goto(t.url + '/vehicles')
    expect(local('cars')).to_contain_text('已定位')
    tab('motion')
    for direction in ('forward', 'reverse', 'left', 'right'):
        page.locator(f'button[data-dir={direction}]:visible').click()
        expect(local('result')).to_contain_text('限时点动请求已发送')
        click('stop')
        expect(local('result')).to_contain_text('已确认停止点动')
    for op in ('translate', 'rotate', 'arc'):
        click(op)
        expect(local('nav')).to_have_text('运动中')
        click('cancel_debug')
        expect(local('nav')).to_have_text('已取消')
    click('fork_stop')
    expect(local('result')).to_contain_text('等待货叉停稳反馈')
    tab('position')
    click('cancel_loc')
    expect(local('result')).to_contain_text('已取消重定位')
    local('location').select_option('A1')
    click('locate')
    expect(local('cars')).to_contain_text('已定位')
    page.goto(t.url + '/tasks/fleet')

    def create(key, target):
        local('id').fill(key)
        local('robot').select_option('V1')
        local('target').select_option(target)
        local('submit').click()

    def act(key, op):
        page.locator(f'button[data-job={key}][data-act={op}]').click()

    create('drive', 'B1')
    act('drive', 'pause')
    expect(local('jobs')).to_contain_text('已暂停')
    create('next', 'A1')
    act('next', 'urgent')
    act('next', 'normal')
    act('next', 'cancel')
    expect(local('jobs')).to_contain_text('已取消')
    page.screenshot(path=t.folder / 'paused.png')
    act('drive', 'resume')
    act('drive', 'cancel')
    expect(page.locator('tr[data-order=drive]')).to_contain_text('已取消')
    local('audit').locator('summary').click()
    expect(local('events')).to_contain_text('drive')
    events = t.api('field/events')['events']
    jobs = t.state()['tasks']
    assert len(jobs) == 2 and all(j['state'] == 'cancelled' for j in jobs)
    assert sum(row['event'] == 'sending' for row in events) == 1
    assert not t.state()['vehicle']['station'] and t.state()['vehicle']['stopped']
    (t.folder / 'actions.json').write_text(
        json.dumps(dict(events=events, jobs=jobs), ensure_ascii=False, indent=2), encoding='utf8'
    )
    page.screenshot(path=t.folder / 'cancelled.png', full_page=True)
    print('Edge jog, stop, navigation debug, cancel location, pause/resume, priority and cancellation OK')


def holding_controls(page, t):
    t.provision('throat')
    page.goto(t.url + '/tasks/fleet')
    t.orders([dict(id='lead', robot='V1', target='B1'), dict(id='rear', robot='V2', target='B2')])
    lead = page.locator('tr[data-order=lead]')
    rear = page.locator('tr[data-order=rear]')
    lead.locator('[data-act=pause]').click()
    expect(lead).to_contain_text('已暂停')
    expect(rear).to_contain_text('等待通行')
    expect(rear).to_contain_text('H2 → B2')
    expect(rear).to_contain_text('等待清场 V1')
    page.screenshot(path=t.folder / 'holding.png', full_page=True)
    rear.locator('[data-act=cancel]').click()
    expect(rear).to_contain_text('已取消')
    lead.locator('[data-act=resume]').click()
    expect(lead).to_contain_text('已完成', timeout=24000)
    page.screenshot(path=t.folder / 'released.png', full_page=True)
    end = t.state()['vehicles']['V2']
    assert end['station'] == 'H2' and end['stopped']
    evidence = t.report()
    assert evidence['legs'] == 2 and not evidence['leg_mismatch'] and not evidence['duplicate_ids']
    print('Edge verified stationary H2, visible blocker, cancelled suffix, leader completion')


def exercise(t, actions=False, holding=False):
    with sync_playwright() as api:
        browser = api.chromium.launch(channel='msedge')
        page = browser.new_page(viewport={'width': 1536, 'height': 960})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('dialog', lambda d: d.accept())
        page.on('response', lambda r: errors.append(str(r.status) + ' ' + r.url) if r.status >= 400 else None)
        page.set_default_timeout(12000)
        local = lambda key: page.locator('#rk-' + key)

        def click(op):
            page.locator('[data-op="' + op + '"]:visible').click()

        def tab(key):
            page.locator('[data-tab=' + key + ']').click()

        try:
            if holding:
                holding_controls(page, t)
                assert not errors, errors
                return
            if actions:
                task_controls(page, t, click, local, tab)
                assert not errors, errors
                return
            page.goto(t.url + '/vehicles')
            local('edit').click()
            local('alias').fill('叉车一号')
            local('entry').locator('.primary').click()
            expect(local('profile')).to_contain_text('叉车一号')
            local('add').click()
            local('entry').locator('.primary').click()
            local('vehicle').select_option('V2')
            local('connect').click()
            expect(page.locator('#rk-cars tr').filter(has_text='V2')).to_contain_text('在线')
            click('status')
            expect(local('result')).to_contain_text('DEV-2')
            local('disconnect').click()
            local('remove').click()
            expect(local('vehicle').locator('option')).to_have_count(1)
            local('exclude').click()
            local('disconnect').click()
            local('connect').click()
            expect(local('cars')).to_contain_text('在线')
            click('acquire')
            expect(local('lock')).to_have_text('已持有控制权')
            click('verify')
            expect(local('result')).to_contain_text('fork_height')
            click('release')
            expect(local('lock')).to_have_text('未持有控制权')
            t.command('acquire')
            wait(lambda: t.state()['vehicle']['owned'])
            from robokit_trial import layout

            t.mid = t.api('maps', dict(document=layout(1)))['id']
            t.api('field/map-application', dict(id=t.mid))
            page.reload()
            tab('position')
            local('x').fill('0')
            local('y').fill('0')
            click('locate_xy')
            expect(local('cars')).to_contain_text('已定位')
            local('include').click()
            expect(local('profile')).to_contain_text('调度已启用')
            for key in ('in', 'out', 'fit'):
                local(key).click()
            box = local('canvas').bounding_box()
            page.mouse.move(box['x'] + 120, box['y'] + 95)
            page.mouse.down()
            page.mouse.move(box['x'] + 200, box['y'] + 115, steps=6)
            page.mouse.up()
            expect(local('x')).to_have_value('0')
            local('fit').click()
            page.screenshot(path=t.folder / 'position.png', full_page=True)
            tab('motion')
            for op, feedback in [('stop', '已确认停止点动'), ('soft_stop', '已确认软急停'), ('soft_reset', '软急停已复位')]:
                click(op)
                expect(local('result')).to_contain_text(feedback)
            for op in ('raise', 'lower', 'fork'):
                click(op)
                expect(local('result')).to_contain_text('叉高已核实')
            expect(local('cars')).to_contain_text('0.22')
            click('lower')
            expect(local('result')).to_contain_text('叉高已核实')
            local('height').fill('0.085')
            click('fork')
            expect(local('cars')).to_contain_text('0.085')
            tab('scan')
            click('maps')
            expect(local('source')).to_have_value('plant')
            click('download')
            expect(local('result')).to_contain_text('已保存地图')
            tab('charge')
            local('cp').select_option('CP')
            local('leave').select_option('B1')
            local('charge').click()
            expect(local('power')).to_contain_text('正在补能')
            page.screenshot(path=t.folder / 'charge.png', full_page=True)
            local('unplug').click()
            expect(local('power')).to_contain_text('无活动充电单')
            job = t.state()['tasks'][0]
            assert (
                job['state'] == 'cancelled' and job['interrupted'] and t.state()['vehicle']['station'] == 'B1'
            ), job
            page.goto(t.url + '/tasks/fleet')
            expect(local('jobs')).to_contain_text('已取消')
            page.screenshot(path=t.folder / 'interrupted.png')
            assert not errors, errors
            result = dict(job=job, roster=t.state()['roster'], events=t.api('field/events')['events'])
            (t.folder / 'operations.json').write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8'
            )
            print(
                'Edge registry, rebind, controller readback, XY pose, fork, maps, charge interrupt and exit OK'
            )
        except Exception:
            page.screenshot(path=t.folder / 'failure.png', full_page=True)
            print(errors, page.locator('body').inner_text()[:900])
            raise
        finally:
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder')
    parser.add_argument('--actions', action='store_true', help='逐项复核单车调试和车队任务按钮')
    parser.add_argument('--holding', action='store_true', help='等待线停车和取消后段')
    args = parser.parse_args()
    if args.holding:
        from robokit_trial import holding_stations

        trial = Trial(args.folder, n=2, base=34204, http=18543, speed=4, drop=True)
        cfg = roster(2, trial.base)
        cfg['holding_stations'] = holding_stations(2, 'throat')
        trial.config.write_text(json.dumps(cfg), encoding='utf8')
        with trial as t:
            exercise(t, holding=True)
        sys.exit(0)
    trial = Trial(args.folder, base=26404, http=18536, speed=1 if args.actions else 8)
    config = roster(1, trial.base)
    config['reserve'] = [roster(2, trial.base)['vehicles'][1]]
    trial.config.write_text(json.dumps(config), encoding='utf8')
    trial.charge_rate = 0.01
    with trial as t:
        if not args.actions:
            t.spawn('console/sim/robokit_controller.py', '--first', 2, '--base', t.base + 100)
        exercise(t, args.actions)
