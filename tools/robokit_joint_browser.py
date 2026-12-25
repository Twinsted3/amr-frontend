"""Edge on Windows against a fresh local deployment or its same-port SSH loopback forward."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright, expect
from robokit_commission_browser import exercise, business
from robokit_order_trial import Orders
from robokit_orders_browser import FleetPage
from robokit_trial import wait


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf8')


class BrowserSession(Orders):
    """Only the HTTP methods of Orders. No access to a remote database or fixture."""

    def __init__(self, folder, port, pid, stage):
        self.folder = folder.resolve()
        self.folder.mkdir(parents=True)
        if not 1024 <= port < 20000 or pid < 1:
            raise ValueError('仅接受本机转发的试验 HTTP 端口及预期进程号')
        self.url = f'http://127.0.0.1:{port}'
        self.stage = stage
        health = self.api('health')
        state = self.state()
        if (
            health.get('mode') != 'field'
            or health.get('pid') != pid
            or not health.get('ready')
            or state.get('profile') != 'rk'
            or state.get('simulated') is not True
            or not state.get('writable')
        ):
            raise RuntimeError('部署与指定的隔离试验进程不符，未执行')
        expected = 4 if stage in ('fleet', 'line', 'line-resume') else 1
        if set(state['vehicles']) != {f'V{i+1}' for i in range(expected)} or not all(
            v.get('online') for v in state['vehicles'].values()
        ):
            raise ValueError('核实本次隔离场景和车辆在线状态')
        self.mid = state.get('active_map_id')
        if stage not in ('resume', 'line-resume') and state['tasks']:
            raise ValueError('请使用独立空白场景，禁止复用既有工单')
        if stage in ('blank', 'line'):
            assert not self.mid and not any(v['owned'] for v in state['vehicles'].values())
        elif stage == 'line-resume':
            assert self.mid and not any(v['owned'] for v in state['vehicles'].values())
            assert len(state['tasks']) == 13
            assert sum(j['kind'] == 'chain' and j['state'] == 'unknown' for j in state['tasks']) == 1
        elif stage == 'resume':
            assert self.mid and not state['vehicle']['owned'] and len(state['tasks']) == 5
        else:
            assert self.mid and all(
                v.get('owned') and v['station'] == 'A' + k[1:] for k, v in state['vehicles'].items()
            )
        save(self.folder / 'initial.json', dict(health=health, state=state))


def acquire(page, t, vehicle):
    page.goto(t.url + '/vehicles')
    page.get_by_role('link', name='调试 ' + vehicle, exact=True).click()
    page.locator('[data-rk="acquire"]:visible').first.click()
    expect(page.locator('#rk-result')).to_contain_text('已核实本服务持有控制权')
    wait(lambda: t.state()['vehicles'][vehicle]['owned'])


def stop_chain(page, t):
    page.goto(t.url + '/tasks')
    page.locator('[data-cas-kind=chain]').click()
    page.locator('#cas-task-new').click()
    page.locator('[name=chainName]').fill('preserve-grant')
    page.locator('[name=chainJson]').fill(
        json.dumps([dict(source_id='B1', id='A1', maxSpeed=0.65, operation='ForkHeight', end_height=0.18)])
    )
    page.locator('#cas-task-save').click()
    row = page.locator('tbody tr').filter(has_text='preserve-grant')
    row.locator('[data-cas-action=execute]').click()
    wait(lambda: not t.state()['vehicle'].get('station'))
    row.locator('[data-cas-action=pause]').click()
    expect(row).to_contain_text('已暂停')
    job = next(j for j in t.state()['tasks'] if j['kind'] == 'chain')
    assert job['state'] == 'paused' and job['grant'] and len(job['segments']) == 1
    expect(row.locator('[data-cas-action=cancel]')).to_be_disabled()
    page.screenshot(path=t.folder / 'before-restart.png', full_page=True)


def recover_chain(page, t):
    prior = next(j for j in t.state()['tasks'] if j['kind'] == 'chain')
    assert prior['state'] == 'unknown'
    acquire(page, t, 'V1')
    held = t.task(prior['id'], 'paused')
    assert held['grant'] == prior['grant'] and held['segments'] == prior['segments']
    page.goto(t.url + '/tasks')
    page.locator('[data-cas-kind=chain]').click()
    row = page.locator('tbody tr').filter(has_text='preserve-grant')
    expect(row).to_contain_text('已暂停')
    row.locator('[data-cas-action=resume]').click()
    expect(row).to_contain_text('已完成', timeout=30000)
    page.screenshot(path=t.folder / 'after-restart.png', full_page=True)
    done = t.task(prior['id'], 'succeeded')
    assert done['grant'] == prior['grant'] and done['segments'] == prior['segments']
    assert (
        t.state()['vehicle']['station'] == 'A1'
        and abs(t.state()['vehicle']['fork']['fork_height'] - 0.18) < 0.005
    )


def exercise_fleet(app):
    t = app.test
    app.open()
    app.create('east', 'move', 'V3', 'B3')
    wait(lambda: not t.state()['vehicles']['V3']['owned'])
    unknown = t.task('east', 'unknown')
    app.create('west', 'move', 'V4', 'B4')
    blocked = t.task('west', 'queued')
    assert not blocked.get('grant') and not blocked.get('output_ns')
    app.capture('lock-lost')
    acquire(app.page, t, 'V3')
    restored = t.task('east', 'paused')
    assert restored['grant'] == unknown['grant'] and restored['segments'] == unknown['segments']
    app.open()
    app.action('east', 'resume')
    a = app.settled('east')
    b = app.settled('west')
    assert b['output_ns'] >= a['complete_ns']
    app.capture('opposing')
    app.enter('pallet', 'transport', 'V1', 'D')
    app.select('pick', 'P')
    app.select('exit', 'B2')
    app.item('recfile').fill('shelf/standard.shelf')
    app.select('transfer', 'handover')
    app.select('handover', 'X')
    app.select('first-exit', 'B1')
    app.select('second', 'V2')
    app.item('tag').fill('1001')
    app.capture('handover')
    app.click('submit')
    completed = app.settled('pallet')
    assert completed['custody']['holder'] == 'D' and completed['custody']['cleared'] == 'B2'
    app.trace('pallet')
    app.enter('multiple', 'transport', 'V1', 'X')
    app.select('pick', 'Q')
    app.select('exit', 'B1')
    app.select('transfer', 'more')
    app.item('extra').fill('D,P')
    app.item('recfile').fill('shelf/standard.shelf')
    app.click('submit')
    completed = app.settled('multiple')
    assert completed['custody']['holder'] == 'P' and completed['custody']['cleared'] == 'B1'
    app.enter('power', 'charge', 'V1', 'CP1')
    app.select('exit', 'B1')
    app.click('submit')
    charged = app.settled('power')
    assert charged['charged_soc'] >= 0.9 and charged['charged_soc'] > charged['initial_soc']
    app.capture('completed')
    assert t.state()['vehicles']['V1']['station'] == 'B1'


def scenario(t):
    if t.stage == 'blank':
        exercise(t.url, t.folder)
    else:
        if t.stage == 'plant':
            business(t, precommissioned=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge')
            page = browser.new_page(viewport={'width': 1536, 'height': 960})
            op = FleetPage(t, page)
            try:
                if t.stage == 'plant':
                    stop_chain(page, t)
                elif t.stage == 'resume':
                    recover_chain(page, t)
                else:
                    exercise_fleet(op)
                assert not op.errors, op.errors
            except Exception:
                op.capture('failure')
                print(op.errors, page.locator('body').inner_text()[-900:])
                raise
            finally:
                save(t.folder / 'browser.json', dict(posts=op.evidence, errors=op.errors))
                browser.close()
    current = t.state()
    save(t.folder / 'final.json', current)
    print(t.stage, [(j['id'], j['state']) for j in current['tasks']], flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--stage', choices=['blank', 'plant', 'resume', 'fleet'], required=True)
    p.add_argument('--port', type=int, required=True)
    p.add_argument('--server-pid', type=int, required=True)
    a = p.parse_args()
    scenario(BrowserSession(a.folder, a.port, a.server_pid, a.stage))
