"""Edge evidence for 3D preview, SMAP import/export and navigation without raw-file controls."""
import argparse
from pathlib import Path
import json
from playwright.sync_api import sync_playwright, expect
from robokit_equipment_browser import check_controls, read_frames
from robokit_orders_browser import FleetPage
from robokit_maplog_trial import instance, bundle, model
from robokit_trial import wait


def exercise(t, page):
    app = FleetPage(t, page)
    downloads = []
    page.on('request', lambda r: downloads.append(r.url) if '/api/field/scan-files' in r.url else None)

    def click(name):
        page.locator(f'[data-rk={name}]:visible').first.click()

    try:
        page.goto(t.url + '/vehicles')
        page.locator('.managed-debug').first.click()
        click('acquire')
        expect(page.locator('.debug-control-side .debug-note').first).to_have_text('已持有控制权')
        click('diagnose')
        expect(app.item('result')).to_contain_text('runtime')
        app.select('scan-type', '4')
        click('scan')
        expect(page.locator('#mapping-readiness')).to_contain_text('个三维点')
        expect(app.item('cloud')).to_be_visible()
        expect(app.item('image-time')).to_contain_text('模拟点云')
        # The controller still advertises the raw-file extension in active mode 4.
        state = t.state()
        assert state['vehicle']['raw_scans'] and state['scan']['mode'] == 4
        check_controls(page)
        app.capture('preview')
        click('finish')
        expect(app.item('result')).to_contain_text('等待建图结果')
        check_controls(page)
        click('result')
        expect(app.item('result')).to_contain_text('2D 导航层草稿')
        page.goto(t.url + '/maps')
        path = t.folder / 'spatial.smap'
        original = bundle(model())
        path.write_bytes(original)
        page.locator('#map-import-open').click()
        page.locator('#map-file').set_input_files(path)
        page.locator('#map-import button[type=submit]').click()
        row = page.locator('#map-list tbody tr').filter(has_text='spatial').first
        expect(row).to_contain_text('3D 地图')
        with page.expect_download() as exported:
            row.locator('[download]').first.click()
        assert exported.value.path().read_bytes() == original
        row.locator('[data-field-map-apply]').click()
        expect(page.locator('#field-active-map')).to_contain_text('spatial')
        app.capture('map')
        page.goto(t.url + '/vehicles/1/debug')
        app.select('location', 'A1')
        click('locate')
        wait(lambda: t.api('health')['eligible'] == 1)
        app.open()
        app.create('layer', 'move', 'V1', 'B1')
        job = app.settled('layer')
        assert t.state()['vehicle']['station'] == 'B1'
        assert not app.errors and not downloads, (app.errors, downloads)
        ops = [r['request'] for r in app.evidence if r['url'] == t.url + '/api/field/controller']
        assert all(r['vehicle'] == 'V1' for r in ops)
        assert [r['op'] for r in ops if r['op'] != 'device'] == [
            'acquire', 'scan', 'finish', 'result', 'locate'
        ]
        assert next(r for r in ops if r['op'] == 'scan')['slam_type'] == 4
        frames = read_frames(t.folder)
        sent = [op for _, vehicle, direction, op in frames if direction == 'rx']
        previews = sum(op == 17002 and direction == 'tx' for _, _, direction, op in frames)
        assert previews and sent.count(6100) == sent.count(6101) == sent.count(2025) == 1
        assert sent.index(6100) < sent.index(6101) < sent.index(2025)
        return dict(map=job['map_id'], result=t.verify(), previews=previews, raw_downloads=downloads,
                    rx=sent, raw_capable=True)
    except Exception:
        app.capture('failure')
        print(app.errors, page.locator('body').inner_text()[:800])
        raise
    finally:
        (t.folder / 'browser.json').write_text(
            json.dumps(app.evidence, indent=2, ensure_ascii=False), encoding='utf8'
        )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions required')
    args.folder = args.folder.resolve()
    args.folder.mkdir(parents=True)
    with instance(args.folder, 'edge', 9) as trial, sync_playwright() as driver:
        with driver.chromium.launch(channel='msedge') as browser:
            report = exercise(trial, browser.new_page(viewport=dict(width=1536, height=960)))
            (trial.folder / 'result.json').write_text(json.dumps(report, indent=2), encoding='utf8')
            print('3D SMAP and scan OK')
