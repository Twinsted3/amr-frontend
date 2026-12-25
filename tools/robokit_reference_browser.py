"""Use a user-selected local SMAP from Edge, without altering the source file."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from robokit_trial import Trial


def run(t, source, origin, destination):
    doc = json.loads(source.read_bytes())
    name = doc['header']['mapName']
    points = {x['instanceName']: x for x in doc['advancedPointList']}
    assert points[origin]['className'] == points[destination]['className'] == 'LocationMark'
    with sync_playwright() as pw, pw.chromium.launch(channel='msedge') as browser:
        page = browser.new_page(viewport={'width': 1536, 'height': 960})
        page.set_default_timeout(12000)
        errors = []
        page.on('dialog', lambda d: d.accept())
        page.on('pageerror', lambda e: errors.append(str(e)))

        def visit(path):
            page.goto(t.url + path)

        def click(action):
            page.locator('[data-rk=' + action + ']:visible').first.click()

        try:
            visit('/vehicles')
            page.locator('.managed-debug').first.click()
            click('acquire')
            expect(page.locator('.debug-control-side .debug-note').first).to_have_text('已持有控制权')
            visit('/maps')
            page.locator('#map-import-open').click()
            page.locator('#map-file').set_input_files(source)
            page.locator('#map-import button[type=submit]').click()
            row = page.locator('#map-list tbody tr').filter(has_text=name).first
            expect(row).to_be_visible()
            expect(row.locator('td')).to_have_count(5)
            mid = int(row.locator('[data-map]').get_attribute('data-map'))
            with page.expect_download() as dl:
                row.locator('[download]').first.click()
            downloaded = dl.value.path()
            assert json.loads(downloaded.read_bytes()) == doc
            row.locator('.map-button-primary').click()
            for key in ('zoom-in', 'zoom-out', 'fit'):
                page.locator('#' + key).click()
            page.screenshot(path=t.folder / 'reference-detail.png')
            visit('/maps')
            # Full automatic operation must still reject this graph's drive directions.
            with page.expect_response('**/api/field/map-application') as response:
                row.locator('[data-field-map-apply]').click()
            assert response.value.status == 409, response.value.status
            refusal = response.value.json()
            assert any(s in refusal['error'] for s in ('方向', '倒入正出')), refusal
            assert not t.state()['active_map_id']
            page.locator('#map-reference').check()
            row.locator('[data-field-map-apply]').click()
            expect(page.locator('#field-active-map')).to_contain_text(name)
            expect(page.locator('#field-map-detail')).to_contain_text('普通站点')
            page.screenshot(path=t.folder / 'reference-limited.png')
            assert t.state()['reference'] and t.state()['active_map_id'] == mid
            try:
                t.api(
                    'field/fleet/tasks',
                    dict(
                        map_id=mid,
                        orders=[
                            dict(
                                id='forbidden',
                                type='charge',
                                target=next(k for k, v in points.items() if v['className'] == 'ChargePoint'),
                                exit=origin,
                            )
                        ],
                    ),
                )
            except ValueError as exc:
                assert '参考图' in str(exc)
            else:
                raise AssertionError('reference-only map authorized a charging job')
            visit('/vehicles')
            page.locator('.managed-debug').first.click()
            page.locator('#rk-location').select_option(origin)
            page.locator('#rk-angle').fill(str(points[origin].get('dir', 0)))
            click('locate')
            expect(page.locator('#debug-control-status')).to_contain_text('已定位')
            click('maps')
            page.locator('#rk-source').select_option(name)
            click('download')
            expect(page.locator('#rk-result')).to_contain_text('已保存地图')
            visit('/tasks/fleet')
            for n, target in enumerate((destination, origin)):
                page.locator('#rk-id').fill('reference-' + str(n))
                page.locator('#rk-target').select_option(target)
                page.locator('#rk-submit').click()
                expect(page.locator(f'tr[data-order=reference-{n}]')).to_contain_text('已完成', timeout=18000)
                assert t.state()['vehicle']['station'] == target
            page.screenshot(path=t.folder / 'reference-return.png')
            summary = t.report()
            assert summary['completed'] == summary['accepted'] == 2 and not summary['leg_mismatch']
            assert not errors, errors
            (t.folder / 'reference.json').write_text(
                json.dumps(
                    dict(
                        map_id=mid,
                        name=name,
                        points=len(points),
                        refusal=refusal,
                        source_preserved=json.loads(source.read_bytes()) == doc,
                        round_trip=[origin, destination, origin],
                        summary=summary,
                    ),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding='utf8',
            )
        except Exception:
            page.screenshot(path=t.folder / 'failure.png')
            print(errors, page.locator('body').inner_text()[-680:])
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder')
    parser.add_argument('map', type=Path)
    parser.add_argument('--origin', default='LM1')
    parser.add_argument('--target', default='LM2')
    args = parser.parse_args()
    with Trial(args.folder, base=33104, http=18594, speed=4).with_witness() as trial:
        run(trial, args.map.resolve(), args.origin, args.target)
