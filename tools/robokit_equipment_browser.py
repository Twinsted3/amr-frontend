"""A real Edge pass of the operator's equipment controls across a cold launcher restart."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.request import build_opener, ProxyHandler

from playwright.sync_api import expect, sync_playwright
from robokit_trial import ROOT, Trial, wait


def load(path):
    return json.loads(path.read_text(encoding='utf8'))


def browser(root, folder, proc, resumed, port):
    ready = folder / 'ready.json'
    wait(lambda: ready.exists() or proc.poll() is not None, 45)
    meta = load(ready)
    assert meta['pid'] == proc.pid and meta['port'] == port and meta['resumed'] == resumed
    base = 'http://127.0.0.1:' + str(port)
    client = SimpleNamespace(url=base, _http=build_opener(ProxyHandler({})))
    # Only the owner process's loopback deployment can be operated.
    def state():
        return Trial.api(client, 'field/state')
    health = Trial.api(client, 'health')
    site = state()
    assert health['pid'] == meta['server'] and health['mode'] == 'field' and health['ready']
    assert site['simulated'] and site['writable'] and site['vehicles']['V1']['equipment_feedback']
    assert not site['tasks'] and site['active_map_name'] == 'plant'
    evidence, errors = [], []
    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel='msedge', headless=True)
        page = edge.new_page(viewport={'width': 1440, 'height': 960}, reduced_motion='reduce')
        page.set_default_timeout(10000)
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('dialog', lambda d: d.accept())
        def capture(r):
            if r.url == base + '/api/field/controller' and r.request.method == 'POST':
                req = r.request.post_data_json
                evidence.append([req.get('op'), req.get('action'), req.get('ticket'), r.status])
        page.on('response', capture)
        try:
            page.goto(base + '/vehicles')
            page.get_by_role('link', name='调试 V1', exact=True).click()
            panel = page.locator('#rk-equipment')
            expect(panel).to_be_visible()
            assert page.get_by_role('tab').count() == 3
            assert page.locator('#rk-sound-file, #rk-language').count() == 0
            assert '音频' not in panel.text_content()
            panel.locator('summary').click()
            choice = panel.locator('#rk-equipment-choice')
            submit = panel.locator('[data-rk=equipment_run]')
            result = panel.locator('#rk-equipment-result')
            history = panel.locator('#rk-equipment-history')
            assert not evidence
            def records():
                with page.expect_response(lambda r: r.url == base + '/api/field/controller') as response:
                    panel.locator('[data-rk=device_history]').click()
                values = response.value.json()['records']
                expect(history).to_be_visible()
                return values
            if resumed:
                prior = records()
                assert len(prior) == 11 and all(v['state'] == 'verified' for v in prior)
                assert [v['ticket'] for v in prior] == load(root / 'first.json')['tickets']
                choice.select_option('play')
                expect(submit).to_be_disabled()
                page.locator('[data-rk=acquire]:visible').first.click()
                expect(page.locator('#rk-result')).to_contain_text('已核实本服务持有控制权')
                steps = ('play', 'stop')
            else:
                steps = ('projection', 'battery-on', 'battery-off', 'indicator-on', 'indicator-off',
                         'shelf', 'clear', 'record', 'finish', 'play', 'stop', 'start-tags', 'list-tags',
                         'stop-tags', 'files', 'recognize')
            actions = []
            for step in steps:
                choice.select_option(step)
                with page.expect_response(lambda r: r.url == base + '/api/field/controller') as response:
                    submit.click()
                body = response.value.json()
                assert response.value.status == 200, (step, body)
                if step in ('list-tags', 'files', 'recognize'):
                    expect(result).to_contain_text({'list-tags': '二维码 2 个', 'files': 'bin.pcd',
                                                    'recognize': '收到识别结果字段'}[step])
                else:
                    assert body['confirmed'] is True and body['state'] == 'verified', (step, body)
                    expect(result).to_contain_text(body['ticket'])
                actions.append([step, body['api'], body.get('state', 'read')])
            items = records()
            assert len(items) == (12 if resumed else 11)
            assert all(r['state'] == 'verified' for r in items) and not errors
            expect(history).to_contain_text('脚本')
            assert not state()['tasks']
            panel.scroll_into_view_if_needed()
            assert panel.evaluate('(e)=>e.scrollWidth<=e.clientWidth')
            page.screenshot(path=root / ('after.png' if resumed else 'before.png'), animations='disabled')
            assert all(status == 200 for _, _, _, status in evidence)
            return dict(server=meta['server'], actions=actions, errors=errors, requests=evidence,
                        tickets=[v['ticket'] for v in items])
        except Exception:
            page.screenshot(path=folder / 'unexpected.png', full_page=True)
            print(page.locator('body').inner_text()[:620], errors)
            raise
        finally:
            edge.close()


def run(root, base, port):
    root.mkdir(parents=True)
    service = [sys.executable, '-B', 'tools/robokit_local.py', str(root / 'plant')]
    initial = ['--scenario', 'plant', '--equipment', 'shelf', '--http', str(port), '--base', str(base)]
    for n, label in enumerate(('first', 'resume'), 1):
        folder = root / 'plant' / f'run-{n:04d}'
        with (root / (label + '.log')).open('x', encoding='utf8') as log:
            proc = subprocess.Popen(service + (initial if n == 1 else ['--resume']), cwd=ROOT,
                                    stdout=log, stderr=subprocess.STDOUT)
            try:
                summary = browser(root, folder, proc, n > 1, port)
            finally:
                if proc.poll() is None and (folder / 'ready.json').is_file():
                    subprocess.run(service + ['--stop'], cwd=ROOT, check=True, timeout=40,
                                   stdout=log, stderr=subprocess.STDOUT)
                assert proc.wait(timeout=45) == 0
            summary['exits'] = load(folder / 'stopped.json')['exit_codes']
            assert summary['exits'] and not any(summary['exits'])
            (root / (label + '.json')).write_text(json.dumps(summary, indent=2), encoding='utf8')
            print(label, len(summary['actions']), 'actions,', len(summary['tickets']), 'tickets displayed')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('folder', type=Path)
    cli.add_argument('--base', type=int, default=45204)
    cli.add_argument('--http', type=int, default=18878)
    args = cli.parse_args()
    if not __debug__:
        cli.error('assertions required')
    run(args.folder.resolve(), args.base, args.http)
