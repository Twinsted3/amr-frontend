"""Exercise reviewed deployment profiles in Edge. Only accept the local TCP rehearsal."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect


def check(page, url, scope):
    response = page.request.get(url + '/api/field/state')
    if not response.ok:
        raise RuntimeError('缺少受信回环部署')
    data = response.json()
    record = data.get('deployment') or {}
    if not (data.get('simulated') is True and record.get('scope') == scope
            and record.get('purpose') == 'rehearsal' and record.get('reference') in ('LOOPBACK-ONLY','LOOPBACK-REVIEW-2')
            and all(r['host'] == '127.0.0.1' and r['base'] >= 20000 for r in data['roster']['catalog'])):
        raise RuntimeError('只可用于核准单回环演练')
    return data


def survey(page, url, root):
    initial = check(page, url, 'survey')
    assert list(initial['vehicles']) == ['V1'] and not initial['vehicle']['owned']
    page.goto(url + '/vehicles')
    expect(page.locator('#vehicle-management')).to_be_visible()
    page.locator('.managed-debug').first.click()
    expect(page.locator('.debug-tabs [role=tab]')).to_have_count(3)

    def click(op, feedback=None):
        page.locator('[data-rk=' + op + ']:visible').first.click()
        if feedback:
            expect(page.locator('#rk-result')).to_contain_text(feedback)

    click('acquire')
    expect(page.locator('.debug-control-side .debug-note').first).to_have_text('已持有控制权')
    click('raise', '叉高已核实')
    expect(page.locator('#debug-fork-feedback')).to_contain_text('0.135')
    click('lower', '叉高已核实')
    expect(page.locator('#debug-fork-feedback')).to_contain_text('0.085')
    click('scan')
    expect(page.locator('#mapping-readiness')).to_contain_text('扫图中')
    expect(page.locator('#rk-image-time')).to_contain_text('模拟扫描')
    assert page.locator('#rk-image').evaluate('im=>im.naturalWidth') == 560
    page.locator('button[data-debug-action=forward]:visible').click()
    expect(page.locator('#rk-result')).to_contain_text('限时点动请求已发送')
    click('stop', '已确认停止点动')
    page.screenshot(path=root/'survey.png', full_page=True)
    click('finish')
    expect(page.locator('#mapping-readiness')).to_contain_text('等待获取')
    with page.expect_response(lambda r: r.url.endswith('/api/field/controller')) as result:
        click('result', '草稿')
    mid = result.value.json()['id']
    raw = page.request.get(url + f'/api/maps/{mid}/file')
    assert raw.ok and raw.json()['simulation'] is True and len(raw.json()['normalPosList']) == 800
    (root/'survey.smap').write_bytes(raw.body())
    click('release')
    expect(page.locator('.debug-control-side .debug-note').first).not_to_have_text('已持有控制权')
    data = check(page, url, 'survey')
    assert not data['scan'] and not data['vehicle']['owned']
    assert not data['capabilities']['apply_map'] and not data['active_map_id']
    return dict(scan=mid, points=800, released=True)


def map_orders(page, url, root):
    from robokit_coil_browser import calibrate
    from robokit_trial import wait

    def state():
        return check(page, url, 'workshop')

    initial = state()
    assert not initial['tasks'] and initial['active_map_id'] and len(initial['vehicles']) == 100
    assert all(r['owned'] and r['map_verified'] and r['localization_valid'] for r in initial['vehicles'].values())
    page.goto(url+'/')
    page.locator('#rk-map-order').click()
    page.evaluate("""() => {
      window.amrTiming = [];
      addEventListener('amr-submit',e=>window.amrTiming.push({event:'submitted',ids:e.detail,ms:performance.now()}));
    }""")
    clocks = [calibrate(page)]
    sent = []
    page.on('request', lambda r: sent.append(r.post_data_json)
            if r.url.endswith('/api/field/fleet/tasks') and r.method=='POST' else None)
    actions = ['#map-order-robot', '#map-order-pick', '#map-order-target', '#map-order-send']
    car, pickup, target, send = [page.locator(s) for s in actions]
    canvas = page.locator('#map-canvas')

    def select(name):
        x, y = page.evaluate("k=>project(geometry.stations[k])",name)
        canvas.click(position=dict(x=x,y=y))

    def dump():
        (root/'browser.json').write_text(json.dumps(dict(events=page.evaluate('window.amrTiming'),
            calibrations=clocks, requests=sent, states=[], errors=[], network_errors=[]),
            ensure_ascii=False, indent=2), encoding='utf8')

    try:
        box = canvas.bounding_box()
        page.mouse.move(box['x']+100, box['y']+100)
        page.mouse.down()
        page.mouse.move(box['x']+116,box['y']+105,steps=4)
        page.mouse.up()
        expect(pickup).to_have_value('')
        expect(send).to_be_disabled()
        car.select_option('V1')
        select('GP01')
        expect(pickup).to_have_value('')
        expect(send).to_be_disabled()
        assert not sent
        car.select_option('')
        mid = initial['active_map_id']
        bad = dict(id='wrong-zone',type='transport',robot='V1',pickup='GP01',target='GP02')
        for which, order in [(mid, bad),(mid+123, dict(bad,robot=None))]:
            res = page.request.post(url+'/api/field/fleet/tasks',
                                    data=dict(operation='map_submit',map_id=which,orders=[order]))
            assert res.status == 409, res.text()
        assert not state()['tasks']
        for start, end in [('BP09','BP10'), ('YP01','YP02'), ('GP01','GP02')]:
            select(start)
            expect(pickup).to_have_value(start)
            expect(send).to_be_disabled()
            select(end)
            expect(target).to_have_value(end)
            expect(send).to_be_enabled()
            if not sent:
                page.screenshot(path=root/'pick.png')
                # A second browser can switch its preview before this form sees it.
                versions = page.request.get(url+'/api/state').json()['maps']
                other = next((r['id'] for r in versions if r['id'] != mid), None)
                if other:
                    stale = dict(bad,id='stale-preview',robot=None)
                    try:
                        assert page.request.post(url+'/api/map-selection',data=dict(id=other)).ok
                        res = page.request.post(url+'/api/field/fleet/tasks',
                                                data=dict(operation='map_submit',map_id=mid,orders=[stale]))
                        assert res.status == 409 and '预览图' in res.text(), res.text()
                    finally:
                        assert page.request.post(url+'/api/map-selection',data=dict(id=mid)).ok
                    assert not state()['tasks']
                    page.wait_for_timeout(1600)
                    if not pickup.input_value():
                        select(start)
                        select(end)
            before = len(sent)
            with page.expect_response(lambda r: r.url.endswith('/api/field/fleet/tasks')) as resp:
                send.dblclick(delay=30)
            assert resp.value.ok, resp.value.text()
            expect(send).to_be_disabled()
            assert len(sent) == before + 1
            dump()
        page.wait_for_timeout(2300)
        page.screenshot(path=root/'in-progress.png')
        ids = [r['orders'][0]['id'] for r in sent]
        assert len(ids) == len(set(ids)) == 3
        def done():
            current = {j['id']: j['state'] for j in state()['tasks']}
            assert all(current.get(k) not in ('failed', 'rejected', 'cancelled') for k in ids), current
            return all(current.get(k) == 'succeeded' for k in ids)
        wait(done, 660)
        after = state()
        assert {j['id'] for j in after['tasks'] if j['state']=='succeeded'} == set(ids)
        for entry in sent:
            order = entry['orders'][0]
            assert after['workshop']['stock'][order['target']] == initial['workshop']['stock'][order['pickup']]
        return dict(ids=ids, completed=3, map_id=mid, stale_preview=bool(other))
    finally:
        clocks.append(calibrate(page))
        dump()


def lost_submit(page, url, root):
    """Record a server-side commit, then drop only its HTTP reply in the browser."""
    from robokit_trial import wait

    state = check(page, url, 'workshop')
    mid = state['active_map_id']
    assert mid and 'V10' in state['vehicles'] and not state['tasks']
    assert state['vehicles']['V10']['owned'] and state['vehicles']['V10']['map_verified']
    assert state['workshop']['homes']['V10'] == 'A10'
    endpoint = url + '/api/field/fleet/tasks'
    invalid = dict(id='bad-version', type='move', robot='V10', target='BW01')
    for version in (True, str(mid), float(mid)):
        body = dict(operation='map_submit', map_id=version, orders=[invalid])
        response = page.request.post(endpoint, data=json.dumps(body), headers={'Content-Type':'application/json'})
        assert response.status == 409, response.text()
    assert not check(page, url, 'workshop')['tasks']
    sent = []

    def drop(route):
        req = route.request
        assert req.method == 'POST' and req.url == endpoint
        assert not sent and req.post_data_json['operation'] == 'map_submit'
        order, = req.post_data_json['orders']
        assert order['robot'] == 'V10' and order['target'] == 'BW01'
        sent.append(req.post_data_json)
        reply = route.fetch(max_redirects=0)
        assert reply.ok and reply.json()['received'] == 1
        route.abort('failed')

    page.route(endpoint, drop)
    page.goto(url + '/')
    page.locator('#rk-map-order').click()
    page.locator('#map-order-kind').select_option('move')
    page.locator('#map-order-robot').select_option('V10')
    target = page.locator('#map-order-target')
    target.select_option('BW01')
    send = page.locator('#map-order-send')
    send.click()
    expect(page.locator('#map-order-hint')).to_contain_text('上一单')
    key = sent[0]['orders'][0]['id']
    expect(page.locator('#map-order-track')).to_have_attribute('href', '/tasks/fleet?job=' + key)
    expect(target).to_have_value('')
    expect(send).to_be_disabled()
    page.screenshot(path=root/'confirmed.png')

    def finished():
        job, = check(page, url, 'workshop')['tasks']
        assert job['id'] == key and job['state'] not in ('cancelled', 'rejected', 'failed')
        return job if job['state'] == 'succeeded' else None

    completed = wait(finished, 160)
    assert len(sent) == 1 and completed['vehicle'] == 'V10'
    expect(target).to_have_value('')
    expect(send).to_be_disabled()
    return dict(submitted=sent, completed=completed, invalid_versions=3, button_disabled=True)


def location_loss(root, source, http, base):
    """One actual 2002, a lost reply and a new server process against the original controller."""
    import base64
    from robokit_trial import Trial, wait
    from robokit_local import configuration, create, rehearsal
    from robokit_fault_trial import stop_test_process
    from robokit_coil import Workshop
    from field.robokit_alignment import overlay
    from sim.robokit_survey import survey_scan, survey_anchors

    if not (1024 <= http < 20000 and 20000 <= base < 65438):
        raise ValueError('只允许本机演练端口')
    shop = Workshop(source)
    root.mkdir(parents=True, exist_ok=False)
    policy = dict(shop.policy(),homes={'V1':'A1'})
    doc = overlay(survey_scan(),shop.document(),survey_anchors(),name='pose_check',
                  version='1.0.6',purpose='rehearsal',reference='test')
    create(root/'demo.smap',doc)
    create(root/'zoning.json',policy)
    cfg = configuration('coil', base, root)
    cfg['vehicles'] = cfg['vehicles'][:1]
    approval = rehearsal(cfg, 'coil', root)
    assert approval['purpose']=='rehearsal'
    t = Trial(root/'session', 1, base, http, False, 1.5).with_witness()
    t.config.write_text(json.dumps(cfg),encoding='utf8')
    t.acceptance = t.folder/'acceptance.json'
    create(t.acceptance,approval)
    t.controller_args += ['--zone','B','--business-log',t.folder/'business.jsonl','--state-dir',
                          root/'controllers','--reply-log',t.folder/'replies.jsonl','--fault','lost-location']
    blocked = []

    def deny(action):
        try:
            action()
        except ValueError as exc:
            assert exc.args[0]==409, exc
            blocked.append(str(exc))
        else:
            raise AssertionError('expected refusal')

    with t:
        assert t.state()['simulated'] and t.state()['deployment']['purpose']=='rehearsal'
        t.command('acquire')
        wait(lambda: t.state()['vehicle']['owned'])
        mid=t.api('maps',dict(document=doc))['id']
        t.api('field/map-application',dict(id=mid))
        deny(lambda:t.command('locate',map_id=mid,station='A2'))
        deny(lambda:t.command('locate',map_id=mid,station='A1'))
        intent=t.state()['location_pending']
        assert intent['station']=='A1'
        wait(lambda:t.state()['vehicle'].get('station')=='A1')
        deny(lambda:t.api('field/fleet/tasks', dict(map_id=mid,orders=[dict(id='too-early',target='BW01')])))
        deny(lambda:t.api('field/map-application',dict(id=mid)))
        stop_test_process(t.child)
        t.server()
        assert t.state()['location_pending']==intent and not t.api('health')['dispatch_ready']
        t.command('acquire')
        wait(lambda:t.state()['vehicle']['owned'])
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='msedge')
            page=browser.new_page(viewport={'width':1536,'height':960})
            page.goto(t.url+'/vehicles/1/debug')
            page.locator('[data-rk=check_location]').click(timeout=12000)
            expect(page.locator('#rk-result')).to_contain_text('未重发指令')
            page.screenshot(path=root/'recovered.png')
            browser.close()
        assert not t.state()['location_pending'] and not t.state()['tasks']
        wait(lambda:t.api('health')['eligible']==1)
        assert t.command('cancel_loc',map_id=mid)['confirmed']
        assert not t.state()['vehicle']['localization_valid']
    frames=[json.loads(x) for x in (t.folder/'wire.jsonl').read_text(encoding='utf8').splitlines()]
    writes=[int.from_bytes(base64.b64decode(x['frame'])[8:10],'big') for x in frames if x['direction']=='rx']
    assert writes.count(2002)==writes.count(2004)==1, writes
    create(root/'result.json',dict(blocked=blocked,location=intent,reads=writes.count(1004),
                                  placements=writes.count(2002),cancels=writes.count(2004)))
    print('定位应答丢失后，重启复核原定位且未重发，取消回读已确认')


def exercise(http, root, process=survey):
    if not 1024 <= http < 20000:
        raise ValueError('请使用隔离控制台端口')
    root.mkdir(parents=True, exist_ok=False)
    url = f'http://127.0.0.1:{http}'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='msedge')
        page = browser.new_page(viewport={'width': 1536, 'height': 960})
        page.set_default_timeout(12000)
        errors, commands = [], []
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.on('dialog', lambda d: d.accept())
        page.on('request', lambda r: commands.append(r.post_data_json['op'])
                if r.url.endswith('/api/field/controller') else None)
        try:
            outcome = process(page, url, root)
            assert not errors, errors
            outcome.update(commands=commands, errors=errors)
            (root/'summary.json').write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding='utf8')
            print(outcome)
        except Exception:
            page.screenshot(path=root/'failure.png', full_page=True)
            print('commands', commands, 'errors', errors)
            raise
        finally:
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--http', required=True, type=int)
    parser.add_argument('--lost-submit', action='store_true', help='模拟地图下单后浏览器丢答，检查原单和选点')
    parser.add_argument('--orders',action='store_true',help='在已定位的回环车队总览图上点选取货和卸货位置')
    parser.add_argument('--lost-location',type=Path,metavar='SOURCE',help='使用车间输入文件验证定位丢答')
    parser.add_argument('--base',type=int,default=35004)
    args = parser.parse_args()
    if sum(map(bool, (args.orders, args.lost_location, args.lost_submit))) > 1:
        parser.error('请单独验证每项场景')
    if args.lost_submit:
        exercise(args.http, args.directory, lost_submit)
    elif args.lost_location:
        location_loss(args.directory,args.lost_location,args.http,args.base)
    else:
        exercise(args.http, args.directory, map_orders if args.orders else survey)
