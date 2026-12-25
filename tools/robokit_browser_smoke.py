"""Launch isolated peer and console processes, then exercise the real operator pages."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def close(child):
    if child.poll() is None:
        child.terminate()
    child.wait(timeout=10)


def run(args):
    base = f'http://127.0.0.1:{args.http}'
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        def spawn(*command):
            child = subprocess.Popen([sys.executable, '-B', *command], cwd=ROOT)
            stack.callback(close, child)
            return child

        peer_command = ['console/sim/robokit_peer.py', '--version', str(args.version)]
        peer = spawn(*peer_command, '--base', str(args.base), '--drop-reply',
                     *(['--slot', 'A', '--speed', '9'] if args.pair else []))
        if args.pair:
            other = spawn(*peer_command, '--base', str(args.base + 100), '--slot', 'B', '--speed', '9')

        def start_console():
            child = spawn('console/app.py', '--mode', 'field', '--port', str(args.http),
                          '--db', str(Path(folder) / 'console.db'), '--robokit-lab', str(args.base),
                          '--robokit-control', '--robokit-version', str(args.version),
                          *(['--robokit-pair', str(args.base + 100)] if args.pair else []))
            for _ in range(60):
                assert peer.poll() is None and child.poll() is None and (not args.pair or other.poll() is None)
                try:
                    with urllib.request.urlopen(base + '/api/health', timeout=1) as response:
                        assert json.load(response)['pid'] == child.pid
                        return child
                except OSError:
                    time.sleep(.1)
            raise TimeoutError('模拟控制台未启动')

        app = start_console()

        runner = stack.enter_context(sync_playwright())
        browser = runner.chromium.launch(channel=args.channel)
        stack.callback(browser.close)
        page = browser.new_page(viewport={'width': 1480, 'height': 960})
        page.set_default_timeout(6500)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('dialog', lambda dialog: dialog.accept())
        profile = 'robokit-pair' if args.pair else 'robokit'
        assert page.request.get(base + '/api/field/state').json()['profile'] == profile
        assert page.request.post(base + '/api/vehicles', data={'name': 'forbidden'}).status == 403
        try:
            if args.pair:
                assert page.request.post(base + '/api/field/tasks', data={'type': 'standby'}).status == 403
                page.goto(base + '/tasks/fleet')
                page.locator('#pair-demo').click()
                expect(page.locator('#pair-owner')).to_have_text('LAB-TCP-A')
                page.locator('[data-op=pause]').click()
                expect(page.locator('#pair-orders')).to_contain_text('已暂停')
                state = page.request.get(base + '/api/field/fleet').json()
                held = next(t for t in state['tasks'] if t['state'] == 'paused')
                assert held['send_phase'] == 'unconfirmed' and held['grant']['nodes'] == list('AMNC')
                page.goto('about:blank')
                close(app)
                start_console()
                page.goto(base + '/tasks')
                expect(page.locator('#pair-orders')).to_contain_text('等待 LAB-TCP-A 清场')
                tasks = page.request.get(base + '/api/field/fleet').json()['tasks']
                assert next(t for t in tasks if t['state'] == 'paused')['grant'] == held['grant']
                assert sum(t['state'] == 'queued' for t in tasks) == 1
                page.locator('[data-op=resume]').click()
                expect(page.locator('#pair-owner')).to_have_text('LAB-TCP-B', timeout=11000)
                expect(page.locator('#pair-owner')).to_have_text('空闲', timeout=11000)
                tasks = page.request.get(base + '/api/field/fleet').json()['tasks']
                assert len(tasks) == 2 and all(t['state'] == 'succeeded' for t in tasks)
                page.goto(base + '/')
                expect(page.locator('#field-map-overlay-state')).to_contain_text('双车共享路网')
                assert not errors, errors
                print('Pair browser OK: lost ACK, pause, process restart, held grant, sequential arrival, map, isolation')
                return

            def start(target):
                page.locator('#field-task-name').fill('TCP 到站 ' + target)
                page.locator('#field-task-target').select_option(target)
                page.locator('#field-task-submit').click()
                expect(page.locator('#field-task-detail')).to_contain_text('执行中')

            page.goto(base + '/tasks/navigation')
            expect(page.locator('#field-source')).to_contain_text('RoboKit')
            start('AP13')
            detail = page.locator('#field-task-detail')
            expect(detail).to_contain_text('LM7 → LM8 → AP13')
            page.locator('[data-lab-action="pause"]').click()
            expect(detail).to_contain_text('已暂停')
            page.locator('#field-task-filter').select_option('open')
            expect(page.locator('#field-task-list')).to_contain_text('已暂停')
            saved = page.request.get(base + '/api/field/state').json()['tasks'][0]
            assert saved['send_phase'] == 'unconfirmed'
            expect(detail).to_contain_text(saved['segments'][0]['task_id'])
            page.goto('about:blank')
            close(app)
            start_console()
            page.goto(base + '/tasks/navigation?task=' + saved['id'])
            expect(detail).to_contain_text('已暂停')
            restored = page.request.get(base + '/api/field/state').json()['tasks']
            assert len(restored) == 1 and restored[0]['segments'] == saved['segments']
            page.locator('[data-lab-action="resume"]').click()
            expect(detail).to_contain_text('终点和停稳已核实', timeout=14000)
            page.goto(base + '/vehicles')
            expect(page.locator('#field-vehicle-pose')).to_contain_text('AP13')
            page.goto(base + '/')
            expect(page.locator('#field-map-overlay-state')).to_contain_text('TCP 模拟车')
            page.goto(base + '/tasks')
            start('LM7')
            page.locator('[data-field-task-cancel]').click()
            expect(detail).to_contain_text('已取消')
            assert not errors, errors
            print('Browser OK:', args.version, 'lost ACK, pause, process restart, resume, arrival, vehicle, map, cancel, isolation')
        except Exception:
            print('Page errors:', errors, page.locator('body').inner_text()[:1100])
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', type=int, default=32104)
    parser.add_argument('--http', type=int, default=18647)
    parser.add_argument('--channel', default='msedge')
    parser.add_argument('--pair', action='store_true')
    parser.add_argument('--version', type=int, choices=(1, 2), default=2)
    run(parser.parse_args())
