"""Fresh loopback-only CAS map import, guarded revision, rollback and browser smoke test."""
import argparse
from pathlib import Path
import copy
import json
import time
from playwright.sync_api import sync_playwright, expect
from robokit_coil_browser import local
from robokit_local import latest, read, check_settings
from robokit_trial import wait


def save(folder, name, value):
    with (folder / (name + '.json')).open('x', encoding='utf8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


class MapTrial:
    def __init__(self, root, folder, page):
        self.t = local(root, folder)
        self.page = page
        self.root = root
        self.out = folder
        self.log = dict(requests=[], errors=[], navigation=[], failures=[])
        page.set_default_timeout(22000)
        page.on('dialog', lambda d: d.accept('coil_review') if d.type == 'prompt' else d.accept())
        page.on('pageerror', lambda e: self.log['errors'].append(str(e)))
        page.on('requestfailed', lambda x: self.log['failures'].append([x.url, x.failure]))
        page.on(
            'response',
            lambda r: self.log['requests'].append([time.perf_counter_ns(), r.request.method, r.url, r.status])
            if r.request.method == 'POST' or r.status >= 400
            else None,
        )
        self.doc = read(root / 'demo.smap')
        self.policy = read(root / 'zoning.json')

    def go(self, path):
        self.page.goto(self.t.url + path)

    def capture(self, name):
        self.page.screenshot(path=self.out / (name + '.png'))

    def row(self, mid):
        return self.page.locator('#map-list tr').filter(has=self.page.locator(f'[data-map="{mid}"]'))

    def apply(self, mid):
        self.go('/maps')
        with self.page.expect_response(
            lambda r: r.url.endswith('/api/field/map-application'), timeout=95000
        ) as resp:
            self.row(mid).locator('[data-field-map-apply]').click()
        assert resp.value.ok, resp.value.text()
        wait(lambda: self.t.state()['active_map_id'] == mid, 45)
        self.capture('apply-' + str(mid))
        print('车队回读图版', mid, flush=True)

    def load(self, source):
        self.go('/maps')
        self.page.locator('#map-import-open').click()
        self.page.locator('#map-file').set_input_files(source)
        with self.page.expect_response(
            lambda r: r.url.endswith('/api/maps') and r.request.method == 'POST'
        ) as resp:
            self.page.locator('#map-import button[type=submit]').click()
        return resp.value

    def start_reviewed(self):
        t = self.t
        state = t.state()
        deployment = state['deployment']
        assert deployment['scope'] == 'workshop' and deployment['purpose'] == 'rehearsal'
        assert state['simulated'] and deployment['reference'] == 'LOOPBACK-ONLY'
        assert all(x['host'] == '127.0.0.1' for x in state['roster']['catalog'])
        self.go('/vehicles')
        self.page.locator('#rk-deployment').click()
        for selector in ('rk-inspect', 'rk-claim', 'rk-release-all', 'rk-claim'):
            with self.page.expect_response(lambda r: r.url.endswith('/api/field/startup'), timeout=90000) as call:
                self.page.locator('#'+selector).click()
            assert call.value.ok, call.value.text()
            data = call.value.json()
            self.log.setdefault('startup', []).append(data)
            assert data['complete'] and len(data['rows']) == 100, [x for x in data['rows'] if not x['ready']][:3]
            assert all(row['owned'] == (selector == 'rk-claim') for row in data['rows'])
            if selector == 'rk-claim':
                expect(self.page.locator('#rk-startup-state')).to_contain_text('持有 100 台')
        self.capture('fleet-ownership')
        wait(lambda: all(s['owned'] for s in t.state()['vehicles'].values()))
        for op in ('jog', 'raise', 'scan'):
            self.reject(op, lambda: t.command(op, direction='forward'))
        self.reject('profile', lambda: t.api('field/startup', dict(op='release', confirm=True,
                    deployment={**deployment, 'revision': 0})))

    def reject(self, key, action):
        try:
            action()
            raise AssertionError('操作未拦截 ' + key)
        except ValueError as exc:
            assert exc.args[0] == 409, exc
            self.log.setdefault('protected', {})[key] = str(exc)

    def map_review(self, mid, changed, revision):
        # A separate, explicitly simulated local review, never accepted for field hosts.
        from robokit_commission import revise, check
        root = latest(self.root)
        t = self.t
        self.reject('unapproved', lambda: t.api('field/map-application', dict(id=changed)))
        self.reject('reference', lambda: t.api('field/map-application', dict(id=mid, reference=True)))
        t.command('release', 'V100')
        wait(lambda: not t.state()['vehicles']['V100']['owned'])
        self.reject('last-unowned', lambda: t.api('field/map-application', dict(id=mid)))
        assert not t.state()['deployment']['pending'] and not t.state()['active_map_id']
        assert all(not t.command('maps', key)['maps'] for key in t.state()['vehicles'])
        t.command('acquire', 'V100')
        self.apply(mid)
        self.go('/maps')
        expect(self.row(changed).locator('[data-field-map-apply]')).to_be_disabled()
        source, target = root/'config.json', root/'acceptance.json'
        old = check(source, target)
        assert old.purpose == 'rehearsal' and old.reference == 'LOOPBACK-ONLY'
        assert all(r['host'] == '127.0.0.1' for r in old['vehicles']) and not target.is_symlink()
        record = revise(old, revision)
        assert record['purpose'] == 'rehearsal' and record['configuration']['mode'] == 'loopback'
        record.update(reference='LOOPBACK-REVIEW-2', checks=dict.fromkeys(record['checks'], True))
        save(self.out, 'original', read(target))
        save(self.out, 'next', record)
        (self.out/'next.json').replace(target)
        with self.page.expect_response(lambda r: r.url.endswith('/api/field/reviewed-maps'), timeout=90000) as resp:
            self.page.locator('#rk-refresh-maps').click()
        assert resp.value.ok, resp.value.text()
        assert t.state()['active_map_id'] == mid
        expect(self.row(changed).locator('[data-field-map-apply]')).to_be_enabled(timeout=20000)
        self.capture('reviewed')
        self.log['maps'] = resp.value.json()['maps']

    def commission(self):
        t = self.t
        data = t.state()
        assert len(data['vehicles']) == 100 and data['active_map_id'] is None and not data['tasks']
        reviewed = bool(data.get('deployment'))
        if reviewed:
            self.start_reviewed()
            draft = None
        else:
            for n, row in data['vehicles'].items():
                if not row['owned']:
                    t.command('acquire', n)
            wait(lambda: all(v['owned'] for v in t.state()['vehicles'].values()))
            t.command('scan')
            t.command('finish')
            draft = t.command('result')['id']
            before = t.api(f'maps/{draft}/edit')['map']
        original = self.load(self.root / 'demo.smap')
        assert original.ok, original.text()
        mid = original.json()['id']
        save(self.out, 'draft-and-import', dict(draft=draft, mid=mid))
        assert t.api(f'maps/{mid}/edit')['map'] == self.doc
        row = self.row(mid)
        row.locator('.map-button-primary').click()
        expect(self.page.locator('#map-stations')).to_contain_text('BP09')
        self.capture('preview')
        self.go('/maps')
        row.locator('.map-button-warning').click()
        editor = self.page.frame_locator('#editor-frame')
        expect(editor.locator('#saveState')).to_have_text('已载入')
        self.capture('editor')
        buffer = 2.5 if reviewed else 1.9
        editor.locator('#routeBuffer').fill(str(buffer))
        editor.locator('#routeBuffer').press('Tab')
        with self.page.expect_response(
            lambda r: r.url.endswith('/edit') and r.request.method == 'POST'
        ) as call:
            editor.locator('#saveBtn').click()
        assert call.value.ok, call.value.text()
        changed = call.value.json()['id']
        assert mid != changed
        revision = t.api(f'maps/{changed}/edit')['map']
        assert revision['coil'] == self.doc['coil'] and revision['navigation']['route_buffer'] == buffer
        assert revision['advancedCurveList'] == self.doc['advancedCurveList']
        expected = copy.deepcopy(self.doc['advancedPointList'])
        for x in expected:
            if x.get('workcell'):
                x['workcell']['map_version'] = revision['header']['version']
        assert expected == revision['advancedPointList']
        save(self.out, 'revision', dict(mid=mid, changed=changed, document=revision))
        if reviewed:
            self.map_review(mid, changed, revision)
        self.apply(changed)
        for key in ['coil', 'zone', 'heading', 'recognition', 'edge']:
            forged = copy.deepcopy(revision)
            forged['header']['mapName'] = 'bad_' + key
            if key == 'coil':
                forged.pop('coil')
            elif key == 'zone':
                forged['advancedPointList'][0].pop('zone')
            elif key == 'heading':
                forged['advancedPointList'][0]['dir'] = 0.7
            elif key == 'recognition':
                next(p for p in forged['advancedPointList'] if p.get('workcell'))['workcell'][
                    'recognition'
                ] = False
            else:
                forged['advancedCurveList'].pop()
            try:
                t.api(f'maps/{changed}/edit', dict(map=forged, use=True))
                raise AssertionError(key + ' 绕过限制')
            except ValueError as exc:
                assert exc.args[0] == 409
                self.log.setdefault('rejected', {})[key] = str(exc)
            assert t.state()['active_map_id'] == changed
        stripped = self.out / 'lost-zone.smap'
        stripped.write_text(json.dumps(dict(self.doc, coil=None)), encoding='utf8')
        failure = self.load(stripped)
        assert failure.status == 409
        self.log['import_error'] = failure.json()
        self.capture('rejected')
        assert t.state()['active_map_id'] == changed
        self.apply(mid)
        assert t.api(f'maps/{mid}/edit')['map'] == self.doc and (reviewed or t.api(f'maps/{draft}/edit')['map'] == before)
        self.locate(mid)

    def locate(self, mid):
        t = self.t
        live = t.state()['vehicles']
        for key, home in self.policy['homes'].items():
            if live[key]['localization_valid']:
                assert live[key]['station'] == home and live[key]['stopped']
                if abs(live[key]['pose'][2] - self.policy['headings'][home][0]) < 0.001:
                    continue
            if key in ('V1', 'V41', 'V71'):
                self.go('/vehicles')
                expect(self.page.locator('#managed-pagination-count')).to_contain_text('100')
                self.page.locator('#managed-page-size').select_option('50')
                button = self.page.get_by_role('link', name='调试 ' + key, exact=True)
                if not button.count():
                    self.page.locator('#managed-next').click()
                button.click()
                expect(self.page.locator('#debug-vehicle-title')).to_contain_text(key)
                self.page.locator('#rk-location').select_option(home)
                self.page.locator('[data-rk="locate"]').click()
                wait(lambda: t.state()['vehicles'][key].get('station') == home)
            else:
                t.command('locate', key, map_id=mid, station=home)
        wait(lambda: t.api('health')['eligible'] == 100, 40)
        state = t.state()
        assert all(
            abs(state['vehicles'][n]['pose'][2] - self.policy['headings'][k][0]) < 0.001
            for n, k in self.policy['homes'].items()
        )
        save(self.out, 'located', state)

    def check(self, repeats):
        state = self.t.state()
        save(self.out, 'active', state)
        assert state['active_map_id'] and len(state['vehicles']) == 100
        assert all(
            x['online'] and x['owned'] and x['map_verified'] and x['localization_valid']
            for x in state['vehicles'].values()
        )
        for i in range(repeats):
            for path, selector, value in [
                ('/', '#field-map-overlay-detail', '蓝 40 / 黄 30 / 绿 30'),
                ('/tasks', '#cas-task-import', ''),
                ('/vehicles', 'body', 'V1'),
                ('/maps', '#field-active-map', state['active_map_name']),
                ('/tasks/fleet', '#rk-cars', '已定位'),
            ]:
                start = time.perf_counter()
                self.go(path)
                item = self.page.locator(selector)
                expect(item).to_be_visible(timeout=20000)
                if value:
                    expect(item).to_contain_text(value, timeout=20000)
                self.log['navigation'].append([path, round((time.perf_counter() - start) * 1000, 1)])
                if i == 0:
                    self.page.wait_for_timeout(700)
                    self.capture(path.strip('/').replace('/', '-') or 'overview')
        assert not self.log['errors'], self.log['errors']


def run(root, action, name, repeats):
    root = root.resolve()
    current = latest(root)
    ready = read(current / 'ready.json')
    assert check_settings(read(root / 'demo.json'))['scenario'] == 'coil'
    folder = current / name
    folder.mkdir(exist_ok=False)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='msedge', headless=True)
        page = browser.new_page(viewport=dict(width=1600, height=1000))
        m = MapTrial(root, folder, page)
        try:
            if action == 'commission':
                assert ready['manual_setup'] and not ready['resumed']
                m.commission()
            elif action == 'locate':
                assert not m.t.state()['tasks'] and (ready['manual_setup'] or ready['resumed'])
                m.locate(m.t.state()['active_map_id'])
            m.check(repeats)
        except Exception:
            m.capture('failure')
            raise
        finally:
            save(folder, 'result', m.log)
            browser.close()
    print('入口测试完成', len(m.log['navigation']), '次')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    cli.add_argument('action', choices=['check', 'commission', 'locate'])
    cli.add_argument('--name', default='map-edge')
    cli.add_argument('--repeats', type=int, choices=range(1, 11), default=1)
    args = cli.parse_args()
    run(args.root, args.action, args.name, args.repeats)
