"""Concurrent dashboard polls may share a failed read, never an execution permission."""
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import patch

from sim.fleet import Fleet, SOURCE


class Simultaneous:
    """Arrange for the first lock attempt by every reader to overlap."""

    def __init__(self, lock, count):
        self.lock = lock
        self.gate = threading.Barrier(count, timeout=8)
        self.reader = threading.local()

    def __enter__(self):
        if not getattr(self.reader, 'entered', False):
            self.reader.entered = True
            self.gate.wait()
        return self.lock.__enter__()

    def __exit__(self, *args):
        return self.lock.__exit__(*args)


class DashboardPolls(unittest.TestCase):
    def setUp(self):
        self.fleet = Fleet('http://127.0.0.1:18632')

    def simultaneous_reads(self):
        count = 6
        with patch.object(self.fleet, 'lock', Simultaneous(self.fleet.lock, count)):
            with ThreadPoolExecutor(max_workers=count) as readers:
                return list(readers.map(lambda _: self.fleet.snapshot(), range(count)))

    @staticmethod
    def connected(session):
        state = dict(execution_adapter=dict(session=session), durability=dict(adapters_ready=True))
        return 200, dict(source=SOURCE, age_s=0.1, commands_ready=True, state=state)

    def test_waiting_readers_share_only_the_failed_request(self):
        with patch.object(self.fleet, 'call', side_effect=ConnectionError) as rpc:
            failed = self.simultaneous_reads()
            self.assertEqual(rpc.call_count, 1)
            self.assertTrue(all(not any(s[x] for x in ('connected', 'can_command', 'fresh')) for s in failed))
            self.assertEqual(len({id(row) for row in failed}), len(failed))
            failed[0]['can_command'] = True
            self.assertTrue(all(not s['can_command'] for s in failed[1:]))
            self.assertFalse(self.fleet.snapshot()['can_command'])
            self.assertEqual(rpc.call_count, 2)
        with patch.object(self.fleet, 'call', return_value=self.connected('back')) as rpc:
            self.assertTrue(self.fleet.snapshot()['can_command'])
            rpc.assert_called_once_with('/api/state')

    def test_successful_reads_are_never_replayed(self):
        answers = [self.connected(str(i)) for i in range(6)]
        with patch.object(self.fleet, 'call', side_effect=answers) as rpc:
            rows = self.simultaneous_reads()
            self.assertEqual(rpc.call_count, 6)
            self.assertEqual({r['session'] for r in rows}, {str(i) for i in range(6)})
        with patch.object(self.fleet, 'call', side_effect=ConnectionError) as rpc:
            self.assertFalse(self.fleet.snapshot()['connected'])
            rpc.assert_called_once_with('/api/state')

    def test_reconfiguration_and_command_check_use_current_connection(self):
        with patch.object(self.fleet, 'call', side_effect=ConnectionError):
            old = self.fleet.snapshot()
        current = self.fleet.configure('http://127.0.0.1:18633')
        self.assertNotEqual(old['connection'], current['connection'])
        with patch.object(self.fleet, 'call', side_effect=[self.connected('now'), ConnectionError]) as rpc:
            live = self.fleet.snapshot()
            self.assertTrue(live['can_command'])
            self.assertEqual(live['connection'], current['connection'])
            code, _ = self.fleet.command(dict(session='now', connection=live['connection'],
                                             request=dict(operation='pause', id='sample')))
            self.assertEqual(code, 503)
            self.assertEqual([call.args for call in rpc.call_args_list], [('/api/state',), ('/api/state',)])
