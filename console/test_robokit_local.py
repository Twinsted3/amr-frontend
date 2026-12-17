"""The documented local launcher must own its children, never take over another ledger."""
from pathlib import Path
import base64
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from robokit_local import check_settings, configuration


def loopback_ports(count=2):
    rng = random.Random()
    for _ in range(80):
        base = rng.randrange(22000, 44000)
        http = rng.randrange(13000, 17000)
        sockets = []
        try:
            for port in [http] + [base + 100 * n + i for n in range(count) for i in (0, 1, 2, 3, 6, 9, 97)]:
                s = socket.socket()
                sockets.append(s)
                s.bind(('127.0.0.1', port))
            return base, http
        except OSError:
            pass
        finally:
            for s in sockets:
                s.close()
    raise RuntimeError('no isolated fixture port set')


class LocalTest(unittest.TestCase):
    def test_templates_always_restrict_destination_and_permissions(self):
        cfg = dict(version=1, base=24004, http=18461, scenario='blank', speed=1.5, exercise_faults=False)
        self.assertEqual(cfg, check_settings(cfg))
        for patch in [
            dict(base=True),
            dict(host='192.0.2.1'),
            dict(speed=float('nan')),
            dict(scenario='field'),
            dict(http=80),
            dict(version=True),
        ]:
            with self.assertRaises(ValueError):
                check_settings({**cfg, **patch})
        for scenario in ('blank', 'plant', 'fleet'):
            profile = configuration(scenario, 24004)
            self.assertEqual(profile['mode'], 'loopback')
            for row in profile['vehicles'] + profile.get('reserve', []):
                self.assertEqual(row['host'], '127.0.0.1')
                self.assertNotIn('maintenance', row['interfaces'])

    def test_manual_fleet_starts_without_control_map_or_orders(self):
        base, http = loopback_ports(4)
        with tempfile.TemporaryDirectory() as storage:
            root = Path(storage) / 'manual-fleet'
            run = root / 'run-0001'
            cmd = [sys.executable, '-B', str(ROOT / 'tools/robokit_local.py'), str(root)]
            with subprocess.Popen(
                [*cmd, '--scenario', 'fleet', '--manual-setup', '--base', str(base), '--http', str(http)],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as launcher:
                try:
                    deadline = time.monotonic() + 45
                    while not (run / 'ready.json').exists():
                        if launcher.poll() is not None:
                            self.fail(launcher.stdout.read().decode(errors='replace'))
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.1)
                    state = json.loads((run / 'empty.json').read_text(encoding='utf8'))
                    self.assertEqual(set(state['vehicles']), {'V1', 'V2', 'V3', 'V4'})
                    self.assertFalse(state['active_map_id'])
                    self.assertFalse(state['tasks'])
                    self.assertTrue(all(v['online'] and not v['owned'] for v in state['vehicles'].values()))
                    subprocess.run([*cmd, '--stop'], cwd=ROOT, capture_output=True, timeout=40, check=True)
                    self.assertEqual(launcher.wait(timeout=8), 0)
                finally:
                    if launcher.poll() is None:
                        launcher.terminate()
                        launcher.wait(timeout=30)
            self.assertEqual(json.loads((run / 'stopped.json').read_text())['exit_codes'], [0, 0])
            with (run / 'wire.jsonl').open(encoding='utf8') as wire:
                ops = {
                    int.from_bytes(base64.b64decode(r['frame'])[8:10], 'big')
                    for r in map(json.loads, wire)
                    if r['direction'] == 'rx'
                }
            self.assertTrue(ops.isdisjoint({4005, 4006, 4010, 4011, 2002, 6100, 6101, 3066}), ops)

    @unittest.skipUnless(os.name == 'posix', 'isolated POSIX terminal group signal')
    def test_interrupt_preserves_the_last_snapshot_and_controller_checkpoints(self):
        base, port = loopback_ports()
        with tempfile.TemporaryDirectory() as storage:
            root = Path(storage) / 'interrupt'
            folder = root / 'run-0001'
            with subprocess.Popen(
                [
                    sys.executable,
                    '-B',
                    str(ROOT / 'tools/robokit_local.py'),
                    str(root),
                    '--http',
                    str(port),
                    '--base',
                    str(base),
                    '--scenario',
                    'plant',
                ],
                cwd=ROOT,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as child:
                try:
                    deadline = time.monotonic() + 18
                    ready = folder / 'ready.json'
                    while not ready.is_file() and child.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertIsNone(child.poll())
                    self.assertEqual(os.getpgid(child.pid), child.pid)
                    self.assertEqual(json.loads(ready.read_text())['pid'], child.pid)
                    os.killpg(child.pid, signal.SIGINT)
                    stdout = child.communicate(timeout=30)[0]
                    self.assertEqual(child.returncode, 0, stdout)
                    self.assertEqual(
                        json.loads((folder / 'stopped.json').read_text())['exit_codes'], [0, 0]
                    )
                    self.assertEqual(
                        json.loads((folder / 'end-state.json').read_text())['active_map_name'], 'plant'
                    )
                    self.assertTrue(all((root / 'appliances' / f'V{i}.json').is_file() for i in (1, 2)))
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=30)

    def test_launcher_owns_both_processes_and_preserves_disabled_roster(self):
        base, port = loopback_ports()
        with tempfile.TemporaryDirectory() as storage:
            root = Path(storage) / 'trial'
            cmd = [sys.executable, '-X', 'utf8', '-B', str(ROOT / 'tools/robokit_local.py'), str(root)]

            def http(path, body=None):
                data = json.dumps(body).encode() if body else None
                with urlopen(
                    Request(
                        f'http://127.0.0.1:{port}/api/' + path, data, {'Content-Type': 'application/json'}
                    ),
                    timeout=4,
                ) as resp:
                    return json.load(resp)

            def change(op):
                rev = http('field/state')['roster']['revision']
                http('field/roster', dict(id='V1', op=op, revision=rev))

            for session, options in enumerate(
                (['--http', str(port), '--base', str(base)], ['--resume']), 1
            ):
                folder = root / f'run-{session:04d}'
                child = subprocess.Popen(
                    [*cmd, *options], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
                )
                try:
                    end = time.monotonic() + 15
                    while (
                        not (folder / 'ready.json').is_file()
                        and child.poll() is None
                        and time.monotonic() < end
                    ):
                        time.sleep(0.05)
                    if not (folder / 'ready.json').is_file():
                        self.fail('isolated service failed to start')
                    info = json.loads((folder / 'ready.json').read_text(encoding='utf8'))
                    health = http('health')
                    self.assertEqual(health['pid'], info['server'])
                    self.assertEqual(health['online'], 2 - session)
                    if session == 1:
                        dupe = subprocess.run([*cmd, '--resume'], cwd=ROOT, capture_output=True, timeout=8)
                        self.assertNotEqual(dupe.returncode, 0)
                        self.assertFalse((root / 'run-0002').exists())
                        change('exclude')
                        change('disconnect')
                    else:
                        self.assertFalse(http('field/state')['vehicle']['online'])
                        change('connect')
                        self.assertFalse(http('field/state')['roster']['entries']['V1']['enabled'])
                    subprocess.run([*cmd, '--stop'], cwd=ROOT, capture_output=True, check=True, timeout=30)
                    self.assertEqual(child.wait(timeout=6), 0)
                    result = json.loads((folder / 'stopped.json').read_text(encoding='utf8'))
                    self.assertEqual(result['exit_codes'], [0, 0])
                finally:
                    if child.poll() is None:
                        child.terminate()
                    try:
                        output = child.communicate(timeout=12)[0]
                    except subprocess.TimeoutExpired:
                        child.kill()
                        output = child.communicate(timeout=5)[0]
                    if child.returncode:
                        print(output.decode('utf8', errors='replace'))
            self.assertTrue((root / 'appliances/V2.json').is_file())


if __name__ == '__main__':
    unittest.main()
