"""Check independent sampling without changing the machine clock or network settings."""
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import os

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_resources import clock_report, connection_counts, observe, process, sample


class TrialConnectTests(unittest.TestCase):
    """The trial client may repeat connect, but never replay a request with uncertain effects."""

    def setUp(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from robokit_trial import Trial

        self.received = threading.Event()
        self.posts = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers['Content-Length']))
                test.posts.append((self.path, json.loads(raw)))
                test.received.set()
                if test.drop:
                    self.close_connection = True
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        self.drop = False
        service = HTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(service.server_close)
        thread = threading.Thread(target=service.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(service.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.trial = Trial(Path(folder.name) / 'run', http=service.server_port)
        self.addCleanup(self.trial.log.close)
        self.evidence = self.trial.folder / 'connect-errors.jsonl'

    @staticmethod
    def resource_error():
        error = OSError(10055, 'induced loopback connect failure')
        error.winerror = 10055
        return error

    def locate(self):
        return self.trial.command('locate', 'V56', map_id=1, station='A56')

    def test_bounded_connect_retry_before_post(self):
        import json

        create = socket.create_connection
        errors = [self.resource_error(), self.resource_error()]

        def dial(addr, *args, **kwargs):
            self.assertEqual(addr[0], '127.0.0.1')
            if errors:
                raise errors.pop()
            return create(addr, *args, **kwargs)

        with patch('socket.create_connection', side_effect=dial) as attempts:
            self.assertTrue(self.locate()['ok'])
        self.assertEqual(attempts.call_count, 3)
        expected = dict(vehicle='V56', op='locate', map_id=1, station='A56')
        self.assertEqual(self.posts, [('/api/field/controller', expected)])
        rows = [json.loads(line) for line in self.evidence.read_text().splitlines()]
        self.assertEqual([(r['attempt'], r['winerror']) for r in rows], [(1, 10055), (2, 10055)])

    def test_connect_failure_limit_and_no_refusal_retry(self):
        from urllib.error import URLError

        for fault, count in ((self.resource_error(), 3), (ConnectionRefusedError(), 1)):
            with patch('socket.create_connection', side_effect=fault) as attempts:
                with self.assertRaises(URLError):
                    self.locate()
            self.assertEqual(attempts.call_count, count)
        self.assertFalse(self.posts)
        self.assertEqual(len(self.evidence.read_text().splitlines()), 3)

    def test_only_http_clients_do_not_need_to_launch_a_trial(self):
        from robokit_trial import Trial

        class Existing(Trial):
            def __init__(self, service):
                self.folder = service.folder
                self.url = service.url

        session = Existing(self.trial)
        self.assertTrue(session.command('locate', 'V56', map_id=1, station='A56')['ok'])
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.evidence.exists())

    def test_no_new_post_when_ack_is_lost(self):
        from http.client import RemoteDisconnected

        self.drop = True
        with self.assertRaises(RemoteDisconnected):
            self.locate()
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.evidence.exists())

    def test_no_new_post_when_write_reports_the_same_error(self):
        from http.client import HTTPConnection
        from urllib.error import URLError

        original = HTTPConnection.send

        def send(client, data):
            original(client, data)
            if data.startswith(b'{'):
                raise self.resource_error()

        self.drop = True
        with patch.object(HTTPConnection, 'send', send), self.assertRaises(URLError):
            self.locate()
        self.assertTrue(self.received.wait(2))
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.evidence.exists())


class SamplerTests(unittest.TestCase):
    def test_backward_forward_and_long_collection(self):
        rows = [
            dict(
                ns=i * 2_000_000_000, taken_ns=spent, at_ns=3_000_000_000 + i * 2_000_000_000 + shift + spent
            )
            for i, (shift, spent) in enumerate(
                [(0, 10), (0, 400_000_000), (-500_000_000, 300), (200_000_000, 500)]
            )
        ]
        report = clock_report(rows)
        self.assertEqual((report['backward'], report['forward']), (1, 1))
        self.assertEqual([e['wall_minus_monotonic_ms'] for e in report['steps']], [-500, 700])
        self.assertEqual(report['steps'][0]['begin_ns'], 2_400_000_000)

    def test_child_exits_while_reading_io(self):
        # The first stat succeeds. Access to io may then be denied before /proc drops the PID.
        for final in ('missing', 'zombie', 'changed', 'delayed'):
            with self.subTest(final=final), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                base = root / '14'
                base.mkdir()
                stat = base / 'stat'
                live = '14 (python) S ' + '0 ' * 18 + '81 0 0\n'
                stat.write_text(live)
                (base / 'cmdline').write_bytes(b'python\0console/sim/robokit_controller.py\0')
                original = Path.read_text

                def read(path, *args, **kwargs):
                    if path == base / 'io':
                        if final == 'missing':
                            stat.unlink()
                        if final == 'zombie':
                            stat.write_text(live.replace(') S', ') Z'))
                        if final == 'changed':
                            stat.write_text(live.replace('81 ', '82 '))
                        raise PermissionError('io')
                    return original(path, *args, **kwargs)

                with (
                    patch('robokit_resources.Path', return_value=root),
                    patch.object(Path, 'read_text', read),
                    patch('robokit_resources.time.sleep', side_effect=lambda _: stat.unlink()),
                    self.assertRaises(ProcessLookupError),
                ):
                    process(14)

    def test_live_denial_is_not_a_disappearing_process(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = root / '14'
            base.mkdir()
            (base / 'stat').write_text('14 (python) S ' + '0 ' * 18 + '81 0 0\n')
            (base / 'cmdline').write_bytes(b'python\0console/app.py\0')
            original = Path.read_text

            def read(path, *args, **kwargs):
                if path == base / 'io':
                    raise PermissionError('io denied')
                return original(path, *args, **kwargs)

            with (
                patch('robokit_resources.Path', return_value=root),
                patch.object(Path, 'read_text', read),
                patch('robokit_resources.time.sleep'),
                self.assertRaisesRegex(PermissionError, 'io denied'),
            ):
                process(14)

    def test_socket_scan_denied_during_exit_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = root / '14'
            stat = base / 'stat'
            (base / 'fd').mkdir(parents=True)
            (base / 'fd/8').touch()
            (root / 'net').mkdir()
            (root / 'net/tcp').write_text('')
            with patch('robokit_resources.os.readlink', side_effect=PermissionError('readlink denied')):
                stat.write_text('14 (python) Z ' + '0 ' * 18 + '81 0 0\n')
                self.assertEqual(connection_counts({'server': [14]}, root)['server']['listening'], 0)
                stat.write_text('14 (python) S ' + '0 ' * 18 + '81 0 0\n')
                with patch('robokit_resources.time.sleep'), self.assertRaisesRegex(PermissionError, 'readlink denied'):
                    connection_counts({'server': [14]}, root)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc lifecycle')
    def test_exiting_linux_child_and_surviving_parent(self):
        import subprocess

        # Force the exit between stat and io using the real child PID, without changing user permissions.
        original = Path.read_text
        with subprocess.Popen([sys.executable, '-I', '-S', '-c', 'input()'], stdin=subprocess.PIPE) as child:
            child_io = Path('/proc') / str(child.pid) / 'io'

            def read(path, *args, **kwargs):
                if path == child_io:
                    child.communicate(b'\n', timeout=5)
                    self.assertEqual(child.returncode, 0)
                    raise PermissionError('exiting io')
                return original(path, *args, **kwargs)

            with tempfile.TemporaryDirectory() as folder, patch.object(Path, 'read_text', read):
                row = sample(os.getpid(), Path(folder))
            self.assertIn(os.getpid(), row['pids']['client'])
            self.assertFalse(any(child.pid in group for group in row['pids'].values()))
            self.assertEqual(child.returncode, 0)

    def test_missing_counter_does_not_end_a_live_observation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = root / '12'
            base.mkdir()
            stat = base / 'stat'
            stat.write_text('12 (python) S ' + '0 ' * 18 + '70 0 0\n')
            (base / 'cmdline').write_bytes(b'python\0tools/robokit_shift.py\0')
            with (
                patch('robokit_resources.Path', return_value=root),
                patch('robokit_resources.sample', side_effect=FileNotFoundError('host statistic')),
                self.assertRaisesRegex(FileNotFoundError, 'host statistic'),
            ):
                observe(12, root, root / 'missing.jsonl', 0.1)

            def exit_during_sample(*args, **kwargs):
                stat.unlink()
                raise ProcessLookupError('exited')

            with (
                patch('robokit_resources.Path', return_value=root),
                patch('robokit_resources.sample', exit_during_sample),
            ):
                observe(12, root, root / 'exiting.jsonl', 0.1)
            self.assertEqual((root / 'exiting.jsonl').read_bytes(), b'')

    def test_new_driver_pid_is_never_written_to_the_old_log(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = root / '12'
            base.mkdir()
            stat = base / 'stat'
            start = '12 (test) driver) S ' + '0 ' * 18 + '70 0 0\n'
            stat.write_text(start)
            (base / 'cmdline').write_bytes(b'python\0tools/robokit_shift.py\0')

            def reuse(*args, **kwargs):
                stat.write_text(start.replace('70 ', '71 '))
                return dict(pid=12)

            with (
                patch('robokit_resources.Path', return_value=root),
                patch('robokit_resources.sample', reuse),
                patch('robokit_resources.time.sleep', side_effect=AssertionError('PID was reused')),
            ):
                observe(12, root, root / 'changed.jsonl', 0.1)
            self.assertEqual((root / 'changed.jsonl').read_bytes(), b'')

    def test_counts_only_owned_loopback_and_handles_deleted_fd(self):
        with tempfile.TemporaryDirectory() as area:
            p = Path(area)
            (p / 'net').mkdir()
            (p / 'net/tcp').write_text(
                '  sl  local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid\n'
                '  0: 0100007F:00A1 0100007F:FFFC 01 0 0 0 0 0 121\n'
                '  1: 0100007F:00A2 00000000:0000 0A 0 0 0 0 0 122\n'
                '  2: 00000000:00A3 00000000:0000 0A 0 0 0 0 0 123\n'
                '  3: 0100007F:00A4 0100007F:FFFD 01 0 0 0 0 0 124\n'
                '  4: 0100007F:00A5 0100007F:FFFE 08 0 0 0 0 0 125\n',
                encoding='ascii',
            )
            fd = p / '31/fd'
            fd.mkdir(parents=True)
            for n in (121, 122, 123, 125, 126):
                (fd / str(n)).touch()

            def link(path):
                if path.name == '126':
                    raise FileNotFoundError()
                return f'socket:[{path.name}]'

            with patch('robokit_resources.os.readlink', link):
                counts = connection_counts({'server': [31, 32]}, p)
            self.assertEqual(counts['server'], dict(established=1, listening=1, other=1))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc socket tables')
    def test_listening_and_connected_loopback_pair(self):
        def counts():
            return connection_counts(dict(server=[os.getpid()]))['server']

        before = counts()
        with socket.socket() as local:
            local.bind(('127.0.0.1', 0))
            local.listen()
            with socket.create_connection(local.getsockname(), timeout=1):
                with local.accept()[0]:
                    current = counts()
                    self.assertEqual(current['listening'], before['listening'] + 1)
                    self.assertEqual(current['established'], before['established'] + 2)
