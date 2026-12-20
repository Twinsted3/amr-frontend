"""Check original CAS controls with and without isolated equipment capabilities on loopback."""
import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.request import build_opener, ProxyHandler

from playwright.sync_api import expect, sync_playwright
from robokit_trial import ROOT, Trial, wait


# Excluded from ordinary operator interactions, including the map preview tab.
EXCLUDED = {1675, 1676, 1665, 1901, 1902, 1903, 1904, 4353, 4356, 4357, 6910, 1780, 1800}
DIAGNOSTICS = dict(runtime=1002, areas=1011, ownership_history=1061, brake=1008, power_summary=1102)
EXPECTED = {
    'status': [1000, 1060, 1025, 1110],
    'verify': [1060, 1005, 1012, 1028, 1007, 1004, 1021, 1300, 1110],
    'diagnose': list(DIAGNOSTICS.values()),
    'maps': [1300],
    'download': [4011],
    'stop': [2000, 1005, 1060],
    'fork_stop': [6041],
}


def load(path):
    return json.loads(path.read_text(encoding='utf8'))


def check_controls(page):
    expect(page.get_by_role('tab')).to_have_count(3)
    assert not page.locator(
        '[id^="rk-equipment"], #rk-sound-file, #rk-language, [data-rk=equipment_run], '
        '[data-rk=device_history], [data-rk=review_effect], [data-rk=rawmaps], '
        'a[href*="/api/field/scan-files"]'
    ).count()
    text = page.locator('body').text_content()
    assert '虚拟车设备核验' not in text and '读取 3D 扫描文件' not in text


def read_frames(folder):
    frames = []
    with (folder / 'wire.jsonl').open(encoding='utf8') as log:
        for line in log:
            row = json.loads(line)
            raw = base64.b64decode(row['frame'], validate=True)
            assert raw[:2] == b'\x5a\x02' and len(raw) == 16 + int.from_bytes(raw[4:8], 'big')
            op = int.from_bytes(raw[8:10], 'big')
            if row['direction'] == 'rx':
                assert op not in EXCLUDED, (row['vehicle'], op)
            frames.append((row['time_ns'], row['vehicle'], row['direction'], op))
    assert frames
    return frames


def check_wire(folder, actions):
    frames = read_frames(folder)
    for item in actions:
        sent = [op for ns, name, direction, op in frames if direction == 'rx' and name == item['vehicle']
                and item['start_ns'] <= ns <= item['end_ns']]
        # The controller may also receive identity checks and periodic status queries.
        remaining = iter(sent)
        expected = EXPECTED[item['button']]
        assert all(op in remaining for op in expected), (item, sent)
        item['rx'] = sent
    assert [(name, op) for _, name, direction, op in frames if direction == 'rx' and op in (2000, 6041)] == [
        (a['vehicle'], EXPECTED[a['button']][0]) for a in actions if a['button'] in ('stop', 'fork_stop')
    ]
    return len(frames)


def stale_controls(page):
    # Old DOM nodes, changed actions and a manually enabled hidden operation must all be inert.
    page.locator('[data-rk=status]').evaluate("""button => {
        for (const action of ['rawmaps','equipment_run','device_history','review_effect','stop']) {
            const previous = button.cloneNode(true);
            previous.dataset.rk = action;
            button.after(previous);
            previous.click();
            previous.remove();
        }
        for (const action of ['verify','rawmaps']) {
            button.dataset.rk = action;
            button.click();
        }
        button.dataset.rk = 'status';
        const pending = document.querySelector('[data-rk=verify_device]');
        if (!pending.hidden || !pending.disabled) throw Error('unexpected unresolved operation');
        pending.disabled = false;
        pending.click();
        pending.disabled = true;
    }""")


def browser(folder, proc, profile, port):
    ready = folder / 'ready.json'
    wait(lambda: ready.exists() or proc.poll() is not None, 45)
    meta = load(ready)
    assert meta['pid'] == proc.pid and meta['port'] == port and not meta['resumed']
    base = 'http://127.0.0.1:' + str(port)
    client = SimpleNamespace(url=base, _http=build_opener(ProxyHandler({})))
    health = Trial.api(client, 'health')
    site = Trial.api(client, 'field/state')
    assert health['pid'] == meta['server'] and health['mode'] == 'field' and health['ready']
    assert site['simulated'] and site['writable'] and not site['tasks']
    evidence, errors, actions = [], [], []
    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel='msedge', headless=True)
        page = edge.new_page(viewport={'width': 1440, 'height': 960}, reduced_motion='reduce')
        page.set_default_timeout(10000)
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('dialog', lambda d: d.accept())

        def capture(req):
            if req.method == 'POST':
                assert req.url == base + '/api/field/controller', req.url
                body = req.post_data_json
                evidence.append([body['vehicle'], body['op'], body.get('action')])

        page.on('request', capture)
        page.on('response', lambda r: errors.append([r.url, r.status]) if r.status >= 400 else None)

        def click(name, key, expected):
            start = time.perf_counter_ns()
            count = len(evidence)
            page.locator(f'[data-rk={key}]:visible').first.click()
            expect(page.locator('#rk-result')).to_contain_text(expected)
            expect(page.locator('[data-rk=status]')).to_be_enabled()
            sent = evidence[count:]
            desired = [[name, 'device', k] for k in DIAGNOSTICS] if key == 'diagnose' else [[name, key, None]]
            assert sent == desired, (sent, desired)
            actions.append(dict(button=key, vehicle=name, start_ns=start, end_ns=time.perf_counter_ns()))

        try:
            page.goto(base + '/vehicles')
            for name in (['V1', 'V2'] if profile == 'goods' else ['V1']):
                v = site['vehicles'][name]
                assert v['owned'] and v['equipment_feedback'] == (profile != 'default')
                assert v['shape_target'] == (None if profile == 'default' else profile)
                count = len(evidence)
                page.get_by_role('link', name='调试 ' + name, exact=True).click()
                expect(page.locator('#debug-control-status')).to_contain_text(name + ' · 在线')
                check_controls(page)
                page.reload()
                expect(page.locator('[data-rk=status]')).to_be_enabled()
                check_controls(page)
                stale_controls(page)
                with page.expect_response(base + '/api/field/events'):
                    page.locator('summary').filter(has_text='联调日志').click()
                assert len(evidence) == count
                click(name, 'status', v['id'])
                click(name, 'verify', 'fork_height')
                click(name, 'diagnose', 'power_summary')
                click(name, 'maps', '控制器地图')
                click(name, 'download', '已保存地图')
                click(name, 'stop', '已确认停止点动并停稳')
                click(name, 'fork_stop', '等待货叉停稳反馈')
                page.locator('#debug-exit').click()
                expect(page.locator('#managed-vehicle-name')).to_have_text(name)
                assert len(evidence) == count + 6 + len(DIAGNOSTICS)
            assert not Trial.api(client, 'field/state')['tasks'] and not errors, errors
            return dict(server=meta['server'], controllers=meta['controllers'], profile=profile, actions=actions,
                        requests=evidence, errors=errors, excluded_rx=sorted(EXCLUDED))
        except Exception:
            page.screenshot(path=folder / 'unexpected.png', full_page=True)
            print(page.locator('body').inner_text()[:620], errors, evidence)
            raise
        finally:
            edge.close()


def run(root, base, port):
    root.mkdir(parents=True)
    for profile in ('default', 'shelf', 'goods'):
        service = [sys.executable, '-B', 'tools/robokit_local.py', str(root / profile)]
        scenario = 'fleet' if profile == 'goods' else 'plant'
        initial = ['--scenario', scenario, '--http', str(port), '--base', str(base)]
        if profile != 'default':
            initial += ['--equipment', profile]
        folder = root / profile / 'run-0001'
        with (root / (profile + '.log')).open('x', encoding='utf8') as log:
            proc = subprocess.Popen(service + initial, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
            try:
                summary = browser(folder, proc, profile, port)
            finally:
                if proc.poll() is None and (folder / 'ready.json').is_file():
                    subprocess.run(service + ['--stop'], cwd=ROOT, check=True, timeout=40,
                                   stdout=log, stderr=subprocess.STDOUT)
                assert proc.wait(timeout=45) == 0
            summary['exits'] = load(folder / 'stopped.json')['exit_codes']
            assert summary['exits'] and not any(summary['exits'])
            summary['frames'] = check_wire(folder, summary['actions'])
            (root / (profile + '.json')).write_text(json.dumps(summary, indent=2), encoding='utf8')
            print(profile, len(summary['actions']), 'buttons checked against TCP', flush=True)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('folder', type=Path)
    cli.add_argument('--base', type=int, default=45204)
    cli.add_argument('--http', type=int, default=18878)
    args = cli.parse_args()
    if not __debug__:
        cli.error('assertions required')
    run(args.folder.resolve(), args.base, args.http)
