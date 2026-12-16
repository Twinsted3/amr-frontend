"""Apply an editor-produced version via the normal simulation map library."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

parser=argparse.ArgumentParser()
parser.add_argument('edited',type=Path)
parser.add_argument('out',type=Path)
parser.add_argument('--rollback',action='store_true')
args=parser.parse_args()
url='http://127.0.0.1:18504'
target=json.loads(args.edited.read_text(encoding='utf8'))['original' if args.rollback else 'new']['id']
with sync_playwright() as driver:
    browser=driver.chromium.launch(channel='msedge',headless=True)
    page=browser.new_page()
    page.set_default_timeout(6500)
    assert page.request.get(url+'/api/fleet/state').json()['source']=='LIVE_LIGHTWEIGHT_SIMULATION'
    page.goto(url+'/maps')
    with page.expect_response(lambda r:r.url.endswith('/api/fleet/map-application')) as answer:
        page.locator(f'button[data-map="{target}"]').click()
    response=answer.value
    state=page.request.get(url+'/api/fleet/state').json()
    record=dict(status=response.status,response=response.json(),active=state['map_id'],target=target)
    print(record)
    args.out.write_text(json.dumps(record,indent=2))
    assert response.ok and state['map_id']==target
    browser.close()
