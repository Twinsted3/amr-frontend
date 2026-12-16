"""Exercise the existing CAS map editor against the synthetic two-station lab only."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('port',type=int)
parser.add_argument('output',type=Path)
args = parser.parse_args()
url = f'http://127.0.0.1:{args.port}'
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel='msedge',headless=True)
    page = browser.new_page(viewport={'width':1600,'height':1000})
    page.set_default_timeout(5000)
    page.on('pageerror',lambda e:print(e))
    page.on('dialog',lambda d:d.accept('G4-editor-copy'))
    state = page.request.get(url+'/api/fleet/state').json()
    assert state['source']=='LIVE_LIGHTWEIGHT_SIMULATION'
    key = state['map_id']
    def fetch(i):
        data = page.request.get(f'{url}/api/maps/{i}/edit').json()['map']
        wc = next(p['workcell'] for p in data['advancedPointList'] if p['instanceName']=='PICK')
        return dict(id=i,header_version=data['header']['version'], binding=wc)
    old = fetch(key)
    assert old['binding']['pickup_height_m']==.24
    page.goto(f'{url}/smap-editor/index.html?id={key}')
    page.wait_for_function('map && station("PICK")')
    page.locator('#mapCanvas').click(position=page.evaluate('screen(station("PICK").pos)'))
    page.locator('#workcellSettings summary').click()
    def save(height):
        page.locator('#wcPickup').fill(str(height))
        page.locator('#wcApply').click()
        with page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('/edit')) as waiting:
            page.locator('#saveBtn').click()
        return waiting.value
    invalid = save(3.)
    print(invalid.status,invalid.text()[:100])
    assert 400 <= invalid.status < 500
    response = save(.265)
    print(response.status,response.text()[:150])
    new = fetch(response.json()['id'])
    assert new['binding']['pickup_height_m']==.265 and str(new['header_version'])==new['binding']['map_version']
    assert old==fetch(key) and old['id']!=new['id'] and old['header_version']!=new['header_version']
    page.screenshot(path=str(args.output.with_suffix('.png')))
    args.output.write_text(json.dumps(dict(original=old,new=new,rejected=invalid.json()),indent=2),encoding='utf8')
    browser.close()
