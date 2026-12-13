"""Drive the actual candidate forms from Edge over a loopback-only SSH forward."""
import argparse
import json
from pathlib import Path
import time
from playwright.sync_api import sync_playwright
import tempfile
from g5_scene import scene

parser = argparse.ArgumentParser()
parser.add_argument('output',type=Path)
parser.add_argument('--transfer',action='store_true')
parser.add_argument('--handoff',action='store_true')
args=parser.parse_args()
url='http://127.0.0.1:18497'
records=[]
with sync_playwright() as driver:
    browser=driver.chromium.launch(channel='msedge',headless=True)
    page=browser.new_page(viewport={'width':1500,'height':1060})
    page.set_default_timeout(8000)
    page.on('pageerror',lambda err:print(err))
    page.goto(url+'/tasks/fleet')
    def read():
        return page.request.get(url+'/api/field/fleet').json()
    start=time.monotonic()
    def wait(check,timeout=35):
        end=time.monotonic()+timeout
        last=None
        while time.monotonic()<end:
            s=read()
            row=dict(version=s['map_version'],change=s['map_change'],fenced=s['fenced'],
                     cargo=s['cargo'],jobs={k:v['state'] for k,v in s['jobs'].items()},
                     resources=s['workstations'],vehicles={n:[v['station'],v.get('owner','auto'),
                     v.get('phase'),v.get('reason'),{k:g.get(k) for k in
                     ('nodes','map_version','workcell','target_height_m','generation','action')} if (g:=v['grant']) else None]
                     for n,v in s['vehicles'].items()})
            if row!=last:
                records.append(dict(at=time.monotonic()-start,**row))
                last=row
            if check(s):
                return s
            page.wait_for_timeout(120)
        raise RuntimeError(str(last)[:1100])
    def click(button):
        with page.expect_response(lambda r:r.request.method=='POST') as resp:
            button.click()
        result=resp.value
        records.append(dict(http=result.status,result=result.json()))
        assert result.ok,result.text()
    def action(op,robot='v_1',job=None):
        form=page.locator('#resolve')
        form.locator('[name=operation]').select_option(op)
        if not op.startswith('map_'):
            form.locator('[name=vehicle]').select_option(robot)
        if job:
            form.locator('[name=task]').fill(job)
        if op=='handoff':
            form.locator('[name=bay]').select_option('DROP_2')
            form.locator('[name=clearance]').select_option('HOME_0')
        if op=='map_save':
            with tempfile.TemporaryDirectory() as tmp:
                spec=json.loads((scene(Path(tmp)/'lab').parent/'v2.json').read_text())
            form.locator('[name=file]').set_input_files(dict(name='v2.json',mimeType='application/json',
                                                            buffer=json.dumps(spec).encode()))
        click(form.locator('button'))
    def task(key,n,goal,source=None):
        page.fill('#order [name=id]',key)
        page.select_option('#order [name=robot]',n)
        page.select_option('#order [name=type]','transport' if source else 'move')
        if source:
            page.select_option('#order [name=pickup]',source)
        page.select_option('#order [name=destination]',goal)
        click(page.locator('#order button[type=submit]'))
        if source:
            click(page.locator('#orders p').filter(has_text=key).get_by_text('确认虚拟货物在取货点'))
    try:
        first=wait(lambda s:all(v['feedback_ready'] for v in s['vehicles'].values()))
        assert len(first['vehicles'])==4 and not first['jobs']
        for field,text in [('operator','virtual QA'),('reason','isolated exercise'),('evidence','current inbox and stationary trace')]:
            page.fill('#resolve [name='+field+']',text)
        if args.transfer or args.handoff:
            task('transfer','v_1','DROP_3','DROP_0')
            if args.handoff:
                wait(lambda s:s['cargo'].get('transfer')=='v_1' and s['vehicles']['v_1']['grant'])
            click(page.locator('#orders').get_by_text('下一停靠点暂停'))
            wait(lambda s:s['vehicles']['v_1'].get('paused_at_stop'))
            if args.handoff:
                action('handoff',job='transfer')
            else:
                action('transfer',job='transfer')
                task('park','v_1','HOME_0')
            s=wait(lambda s:s['jobs']['transfer']['state']=='DONE')
            assert s['jobs']['transfer']['robot']!='v_1'
        else:
            action('take_manual','v_3')
            wait(lambda s:s['vehicles']['v_3'].get('owner')=='manual')
            action('restore_auto','v_3')
            wait(lambda s:s['vehicles']['v_3']['feedback_ready'])
            action('map_save')
            page.locator('#diagnostics').get_by_text('候选 2').wait_for()
            action('map_apply')
            wait(lambda s:s['map_version']==2 and not s['fenced'])
            task('reserve3','v_3','RESERVE_3')
            task('reserve4','v_4','RESERVE_4')
            task('ordinary','v_1','DROP','PICK')
            wait(lambda s:s['jobs']['ordinary']['state']=='DONE')
            task('new-link','v_2','WAIT')
            wait(lambda s:all(j['state']=='DONE' for j in s['jobs'].values()))
            assert any((r.get('vehicles',{}).get('v_1',[None])[-1] or {}).get('target_height_m')==.265 for r in records)
            assert any('NEW_LINK' in (r.get('vehicles',{}).get('v_2',[None])[-1] or {}).get('nodes',[]) for r in records)
            page.wait_for_timeout(1200)
            action('map_rollback')
            wait(lambda s:s['map_version']==1 and not s['fenced'])
        print('PASS',round(time.monotonic()-start,3))
    finally:
        args.output.write_text(json.dumps(records,indent=2,ensure_ascii=False),encoding='utf8')
        page.screenshot(path=str(args.output.with_suffix('.png')),full_page=True)
        browser.close()
