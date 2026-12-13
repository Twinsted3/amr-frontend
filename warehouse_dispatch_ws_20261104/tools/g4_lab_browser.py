"""Submit competing transfers and charge through the candidate page on the loopback lab."""
import argparse
import json
from pathlib import Path
from time import monotonic
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('out',type=Path)
out = parser.parse_args().out
url = 'http://127.0.0.1:18497'
events = []
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel='msedge',headless=True)
    page = browser.new_page(viewport={'width':1510,'height':1000})
    page.set_default_timeout(8500)
    page.on('pageerror',lambda e:print(e))
    def read():
        data = page.request.get(url+'/api/field/fleet').json()
        assert data.get('charge_exits')=={'CP_A':'PP_A'} and set(data['vehicles'])=={'v_1','v_2'}
        return data
    def send(key,n):
        charge = key=='supply'
        page.fill('[name=id]',key)
        page.select_option('[name=robot]',n)
        page.select_option('[name=type]','charge' if charge else 'transport')
        if not charge:
            page.select_option('[name=pickup]','PICK')
        page.select_option('[name=destination]','CP_A' if charge else 'DROP')
        with page.expect_response(lambda r:r.request.method=='POST') as w:
            page.locator('#order button[type=submit]').click()
        assert w.value.ok, w.value.text()
        if not charge:
            page.locator('#orders p').filter(has_text=key).locator('button').first.click()
    try:
        page.goto(url+'/tasks/fleet')
        data = read()
        assert not data['jobs'] and all(v['feedback_ready'] for v in data['vehicles'].values())
        send('first','v_1')
        send('other','v_2')
        started = monotonic()
        commanded = False
        prev = None
        while monotonic()-started<70:
            data = read()
            jobs = {k:v['state'] for k,v in data['jobs'].items()}
            row = dict(jobs=jobs,claims=data['workstations'],cargo=data['cargo'],chargers=data['chargers'],
                       step=data['vehicles']['v_1'].get('charge',{}).get('step'),
                       station={k:v['station'] for k,v in data['vehicles'].items()})
            if row!=prev:
                events.append(dict(t=round(monotonic()-started,3),**row))
                prev = row
            if not commanded and jobs['first']=='DONE':
                send('supply','v_1')
                commanded = True
            if row['step']=='supply':
                page.screenshot(path=str(out.with_suffix('.png')))
            if len(jobs)==3 and set(jobs.values())=={'DONE'}:
                break
            page.wait_for_timeout(120)
        assert len(jobs)==3 and set(jobs.values())=={'DONE'},str(events[-2:])
        assert any(e['claims'].get('PICK',{}).get('robot')=='v_1' and e['jobs']['other']=='QUEUED' for e in events)
        assert any(e['step']=='depart' and e['chargers']=={'CP_A':'v_1'} for e in events)
        assert not row['claims'] and not row['chargers'] and row['cargo']=={'first':'DROP','other':'DROP'}
        print('PASS',len(events),jobs)
    finally:
        out.write_text(json.dumps(events,ensure_ascii=False,indent=2),encoding='utf8')
        print(page.locator('#result').inner_text())
        browser.close()
