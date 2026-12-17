"""Edge exercise against a local, disposable server or the forwarded loopback commissioning trial."""
import argparse
from playwright.sync_api import sync_playwright, expect
from robokit_trial import Trial


def exercise(url, folder):
    with sync_playwright() as runner:
        browser = runner.chromium.launch(channel='msedge')
        page = browser.new_page(viewport={'width': 1536, 'height': 960})
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on(
            'dialog', lambda dialog: dialog.accept('line_01') if dialog.type == 'prompt' else dialog.accept()
        )
        page.on('response', lambda r: print(r.status, r.url) if r.status >= 400 else None)

        def visit(path):
            page.goto(url + path)

        def click(op):
            page.locator('[data-rk=' + op + ']:visible').first.click()

        try:
            visit('/vehicles')
            expect(page.locator('#vehicle-management')).to_be_visible()
            page.locator('.managed-debug').first.click()
            expect(page.locator('.debug-tabs [role=tab]')).to_have_count(3)
            click('acquire')
            expect(page.locator('.debug-control-side .debug-note').first).to_have_text('已持有控制权')
            click('scan')
            expect(page.locator('#mapping-readiness')).to_contain_text('扫图中')
            expect(page.locator('#rk-image-time')).to_contain_text('模拟扫描')
            assert page.locator('#rk-image').evaluate('im=>im.naturalWidth') == 560
            page.screenshot(path=folder / 'preview.png', full_page=True)
            click('finish')
            expect(page.locator('#mapping-readiness')).to_contain_text('等待获取')
            click('result')
            expect(page.locator('#rk-result')).to_contain_text('草稿')
            page.screenshot(path=folder / 'scan.png')
            visit('/maps')
            page.get_by_text('编辑', exact=True).first.click()
            frame = page.frame_locator('#editor-frame')
            canvas = frame.locator('#mapCanvas')
            expect(frame.locator('#stationCount')).to_have_text('0')
            bounds = canvas.bounding_box()
            positions = [dict(x=bounds['width'] * k, y=bounds['height'] * 0.55) for k in (0.32, 0.68)]
            for i, pos in enumerate(positions, 1):
                frame.locator('[data-tool=station]').click()
                canvas.click(position=pos)
                expect(frame.locator('#stationCount')).to_have_text(str(i))
            frame.locator('[data-tool=path]').click()
            for pos in positions:
                canvas.click(position=pos)
            expect(frame.locator('#pathCount')).to_have_text('1')
            frame.locator('#saveUseBtn').click()
            page.wait_for_url(url + '/maps')
            page.locator('[data-field-map-apply]').click()
            expect(page.locator('#field-active-map')).to_contain_text('line_01')
            visit('/vehicles')
            expect(page.locator('#vehicle-management')).to_be_visible()
            page.locator('.managed-debug').first.click()
            expect(page.locator('.debug-tabs [role=tab]')).to_have_count(3)
            page.locator('#rk-location').select_option('LM1')
            click('locate')
            expect(page.locator('#debug-control-status')).to_contain_text('已定位')
            visit('/tasks/fleet')
            page.locator('#rk-target').select_option('LM2')
            page.locator('#rk-submit').click()
            expect(page.locator('#rk-jobs')).to_contain_text('已完成', timeout=20000)
            page.screenshot(path=folder / 'done.png')
            visit('/tasks')
            page.locator('[data-cas-kind=chain]').click()
            page.locator('#cas-task-new').click()
            page.locator('[name=chainName]').fill('return-to-start')
            page.locator('[name=chainJson]').fill(
                '[{"source_id":"LM2","id":"LM1","operation":"ForkHeight","fork_mid_height":0.24,"maxSpeed":1.3}]'
            )
            page.locator('#cas-task-save').click()
            page.locator('[data-cas-action=execute]').first.click()
            expect(page.locator('tbody')).to_contain_text('已完成', timeout=20000)
            result = page.request.get(url + '/api/field/state').json()
            chain = next(j for j in result['tasks'] if j['kind'] == 'chain')
            assert chain['state'] == 'succeeded' and chain['segments'][0]['max_speed'] == 1.3
            assert abs(result['vehicle']['fork']['fork_height'] - 0.24) < 0.005
            page.screenshot(path=folder / 'chain.png')
            visit('/')
            expect(page.locator('#map-canvas')).to_be_visible()
            page.wait_for_timeout(800)
            page.screenshot(path=folder / 'overview.png')
            assert not errors, errors
            print('Edge: lock, scan, save, edit two stations, apply, locate, move, overview OK')
        except Exception:
            page.screenshot(path=folder / 'failure.png')
            print(page.locator('body').inner_text()[-750:], errors)
            raise
        finally:
            browser.close()


def business(trial, finish_cycle=False, *, precommissioned=False):
    if not precommissioned:
        trial.provision()
    with sync_playwright() as runner:
        browser = runner.chromium.launch(channel='msedge')
        page = browser.new_page(viewport={'width': 1536, 'height': 960})
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on(
            'dialog',
            lambda dialog: dialog.accept('2' if '几轮' in dialog.message else 'test-confirmed')
            if dialog.type == 'prompt'
            else dialog.accept(),
        )
        try:
            page.goto(trial.url + '/tasks')
            for kind, target in [
                ('transport', 'D'),
                ('charging', 'CP'),
                ('inspection', 'A1'),
                ('maintenance', 'A1'),
            ]:
                page.locator('#cas-task-new').click()
                page.locator('[name=taskType]').select_option(kind)
                page.locator('[name=pathName]').fill('test-' + kind)
                if kind == 'transport':
                    page.locator('[name=startStation]').select_option('P')
                    page.locator('[name=startOperation]').select_option('pickup')
                page.locator('[name=endStation]').select_option(target)
                if kind == 'transport':
                    page.locator('[name=endOperation]').select_option('dropoff')
                    page.locator('[name=startHeight]').fill('0.32')
                    page.locator('[name=endHeight]').fill('0.10')
                    page.locator('[name=runHeight]').fill('0.25')
                    page.locator('#cas-task-add-waypoint').click()
                    page.locator('[aria-label=必经站点]').select_option('A1')
                    page.locator('.cas-task-switch').click()
                page.locator('[name=endPoint]').select_option('B1')
                page.locator('#cas-task-save').click()
                row = page.locator('tbody tr').filter(has_text='test-' + kind)
                row.locator('[data-cas-action=execute]').click()
                if finish_cycle and kind == 'transport':
                    fleet = browser.new_page(viewport={'width': 1536, 'height': 960})
                    fleet.on('pageerror', lambda error: errors.append(str(error)))
                    fleet.goto(trial.url + '/tasks/fleet')
                    fleet.locator('[data-act=finish_cycle]').click()
                    expect(fleet.locator('#rk-jobs')).to_contain_text('当前轮驶离后结束循环')
                    fleet.screenshot(path=trial.folder / 'finish-cycle.png')
                    fleet.close()
                if kind in ('inspection', 'maintenance'):
                    expect(row).to_contain_text('待人工确认')
                    row.locator('[data-cas-action=receipt]').click()
                expect(row).to_contain_text('已完成', timeout=48000)
                page.screenshot(path=trial.folder / (kind + '.png'))
            assert not errors, errors
            if precommissioned:
                assert sum(j['state'] == 'succeeded' for j in trial.state()['tasks']) == 4
            else:
                assert trial.report()['completed'] == 4
            job = next(j for j in trial.state()['tasks'] if j['kind'] == 'transport')
            assert bool(job.get('finish_cycle')) == finish_cycle
            assert job['rounds_done'] == (1 if finish_cycle else 2) and job['goals'] == ['P', 'A1', 'D', 'B1']
            assert job['completed_legs'][1][-1]['fork_mid_height'] == 0.25
            print('CAS transport, custom heights, via, charge and departure confirmed', job['rounds_done'])
        except Exception:
            page.screenshot(path=trial.folder / 'failure.png')
            print(page.locator('body').inner_text()[-800:], errors)
            raise
        finally:
            browser.close()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('folder')
    p.add_argument('--business', action='store_true')
    p.add_argument('--finish-cycle', action='store_true', help='在两轮搬运的首轮选择本轮后结束')
    args = p.parse_args()
    if args.finish_cycle:
        args.business = True
    with Trial(
        args.folder, base=30204, http=18464, drop=True, speed=10 if args.business else 3
    ).with_witness() as trial:
        if args.business:
            business(trial, args.finish_cycle)
        else:
            exercise(trial.url, trial.folder)
        report = trial.report()
        assert report['completed'] == report['accepted'] == (4 if args.business else 2)
        assert not report['leg_mismatch'] and not report['duplicate_ids'], report
