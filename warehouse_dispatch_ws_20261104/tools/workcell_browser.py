"""Drive the normal CAS form on a loopback simulation console. No direct task API."""
import argparse
import json
from pathlib import Path
import time
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('port', type=int)
parser.add_argument('output', type=Path)
parser.add_argument('--gazebo', action='store_true')
args = parser.parse_args()
url = f'http://127.0.0.1:{args.port}'
pickup, drop = ('AP13','AP_WORKCELL_DROP') if args.gazebo else ('PICK','DROP')
records = []
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel='msedge', headless=True)
    page = browser.new_page(viewport={'width':1550, 'height':980})
    page.set_default_timeout(6500)
    page.on('pageerror', lambda e: print(e))
    def capture(response):
        if response.request.method == 'POST':
            records.append(dict(url=response.url, status=response.status, body=response.request.post_data_json))
    page.on('response', capture)
    def state():
        result = page.request.get(url+'/api/fleet/state').json()
        assert result.get('source') in ('LIVE_ROS_GAZEBO_AMCL', 'LIVE_LIGHTWEIGHT_SIMULATION'), result.get('source')
        return result
    try:
        ready = state()
        assert ready['can_command'] and ready.get('map_id'), str(ready)[:500]
        page.goto(url+'/tasks')
        page.wait_for_timeout(800)
        page.locator('#cas-task-new').click()
        page.locator('#cas-task-save:enabled').wait_for()
        page.locator('[name=pathName]').fill('G4 ordinary transport')
        page.locator('[name=startStation]').select_option(pickup)
        page.locator('[name=endStation]').select_option(drop)
        page.screenshot(path=str(args.output.with_suffix('.png')))
        page.locator('#cas-task-save').click()
        page.locator('[data-cas-action=execute]').first.click()
        deadline = time.monotonic() + (190 if args.gazebo else 25)
        prev = None
        while time.monotonic() < deadline:
            page.wait_for_timeout(300)
            data = state()
            s = data['state']
            jobs = [j for j in s['jobs'].values() if j['goals']==[pickup,drop]]
            if not jobs:
                continue
            j = jobs[-1]
            phase = [j['state'], j.get('workcell'), s.get('workstations')]
            if phase != prev:
                records.append(dict(phase=phase, robot=j['robot'], job=j['id']))
                prev = phase
            if j['state'] in ('DONE','FAILED','CANCELLED'):
                print(j['state'],j['id'])
                assert j['state']=='DONE' and not s['workstations']
                break
        else:
            raise RuntimeError(str(records[-3:]))
    except Exception:
        print(page.locator('body').inner_text()[-550:])
        raise
    finally:
        args.output.write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf8')
        browser.close()
