"""Check independent sampling without changing the machine clock or network settings."""
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import os

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_resources import clock_report, connection_counts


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
