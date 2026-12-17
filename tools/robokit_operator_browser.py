"""Exercise registry, commissioning and interrupted charge only on this tool's own loopback trial."""
import argparse
import json
from playwright.sync_api import sync_playwright, expect
from robokit_trial import Trial, roster, wait


def exercise(t):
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
            page.screenshot(path=t.folder / 'position.png', full_page=True)
            tab('motion')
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
    args = parser.parse_args()
    trial = Trial(args.folder, base=26404, http=18536)
    config = roster(1, trial.base)
    config['reserve'] = [roster(2, trial.base)['vehicles'][1]]
    trial.config.write_text(json.dumps(config), encoding='utf8')
    trial.charge_rate = 0.01
    with trial as t:
        t.spawn('console/sim/robokit_controller.py', '--first', 2, '--base', t.base + 100)
        exercise(t)
