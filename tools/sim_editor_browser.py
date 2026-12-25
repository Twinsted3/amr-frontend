"""Run the original editor on an isolated lightweight warehouse. No remote simulation address."""
import argparse
import json
from pathlib import Path
import sys
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))
from app import claim_database
from common.dispatch import Dispatch
from sim.lightweight import LightweightFleet
from test_map_metadata import console


def run(folder):
    folder.mkdir(parents=True)
    db = folder / 'console.sqlite3'
    claim_database(db, 'lightweight')
    store = Dispatch(db, None, local_executor=False)
    demo = LightweightFleet(store, folder / 'sessions')
    try:
        with console('sim', store, demo) as port, sync_playwright() as driver:
            # Repeated canvas reads can switch Edge to software rendering partway
            # through this exact pixel comparison. Keep all three images on one path.
            browser = driver.chromium.launch(channel='msedge', args=['--disable-accelerated-2d-canvas'])
            p = browser.new_page(viewport=dict(width=1536, height=994))
            errors = []
            writes = []
            p.on('pageerror', lambda ex: errors.append(str(ex)))
            p.on('request', lambda req: writes.append(req.url) if req.method != 'GET' else None)
            base = f'http://127.0.0.1:{port}'
            current = p.request.get(base + '/api/state').json()
            mid = current['running_map_id']
            state = p.request.get(base + '/api/fleet/state').json()
            assert state['source'] == 'LIVE_LIGHTWEIGHT_SIMULATION' and state['map_id'] == mid
            url = base + f'/api/maps/{mid}/edit'
            before = p.request.get(url).json()
            shapes = before.get('warehouse_obstacles', [])
            p.goto(base + f'/map-editor?id={mid}')
            frame = p.frame_locator('#editor-frame')
            toggle = frame.locator('#toggleEntitiesBtn')
            canvas = frame.locator('#mapCanvas')
            expect(frame.locator('#saveState')).to_have_text('已载入')
            # The "loaded" state belongs to the map JSON. The optional raster arrives later.
            if before.get('slam_background'):
                canvas.evaluate(
                    """async () => {
                    await slamImage.decode();
                    await new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));
                    if (!slamImage.naturalWidth) throw Error("missing SLAM raster");
                }"""
                )
            p.screenshot(path=folder / 'with-objects.png', full_page=True)
            expect(toggle).to_be_visible()
            assert len(shapes) > 0 and all(item['width'] > 0 and item['height'] > 0 for item in shapes)

            def pixels():
                # Compare the rendered map bitmap, without sibling controls or focus outlines.
                return canvas.evaluate("c => c.toDataURL('image/png')")

            shown = pixels()
            toggle.click()
            expect(toggle).to_have_text('显示实体参考')
            hidden = pixels()
            p.screenshot(path=folder / 'without-objects.png', full_page=True)
            toggle.click()
            expect(toggle).to_have_text('隐藏实体参考')
            again = pixels()
            assert hidden != shown, 'reference toggle did not affect the rendered canvas'
            assert shown == again, 'reference layer did not return to its previous pixels'
            expect(frame.locator('#saveState')).to_have_text('已载入')
            assert p.request.get(url).json() == before
            assert not writes and not errors, (writes, errors)
            report = dict(
                source=state['source'],
                id=mid,
                rectangles=len(shapes),
                canvas_restored=True,
                canvas_renderer='software',
                slam_background=bool(before.get('slam_background')),
                unchanged=True,
                writes=writes,
                errors=errors,
            )
            print(report, flush=True)
            (folder / 'browser.json').write_text(json.dumps(report, indent=2), encoding='utf8')
            browser.close()
    finally:
        demo.close()
        store.db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    run(parser.parse_args().folder)
