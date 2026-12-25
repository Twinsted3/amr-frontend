"""Loopback protocol and restart checks. No ROS, field configuration or external services."""

from contextlib import redirect_stderr
from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import random
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app import claim_database, main
from common.dispatch import Dispatch
from common.telemetry import HEADER
from field.robokit_lab import LabOperations, statuses
from field.robokit_tcp import STATUS, check_reply, frame, receive
from field.site_execution import lock_site_database
from sim.robokit_peer import Lab


class WireTests(unittest.TestCase):
    def test_vectors_partial_and_coalesced(self):
        self.assertEqual(frame(1, 1, 1000), bytes.fromhex('5A0100010000000003E8000000000000'))
        self.assertEqual(frame(1, 1, 1110), bytes.fromhex('5A010001000000000456000000000000'))
        data = bytes.fromhex('5A0100010000000E330A0BFA000000007B227265745F636F6465223A307D')
        self.assertEqual(frame(2, 65535, 4005, {'nick_name': '测试'})[4:8],
                         len(br'{"nick_name":"\u6d4b\u8bd5"}').to_bytes(4, 'big'))
        a, b = socket.socketpair()
        with a, b:
            a.sendall(data[:5])
            thread = threading.Timer(.03, a.sendall, (data[5:] + data,))
            thread.start()
            for _ in range(2):
                reply = receive(b, threading.Event(), time.monotonic() + 1, 1)
                self.assertEqual(check_reply(reply, 1, 3066), {'ret_code': 0})
            thread.join()

    def test_reject_bad_packets_and_mismatches(self):
        for raw in (b'\x5a', bytes(16), frame(1, 0, 1000), HEADER.pack(90, 2, 0, 2000001, 19301, bytes(6)),
                    HEADER.pack(90, 2, 0, 0, 19301, b'\0\0\1\0\0\0'),
                    HEADER.pack(90, 2, 0, 0, 19301, b'\0\0\0\0\1\0'),
                    HEADER.pack(90, 2, 0, 9, 19301, bytes(6)) + b'{"x":NaN}'):
            a, b = socket.socketpair()
            with a, b:
                a.sendall(raw)
                a.shutdown(socket.SHUT_WR)
                with self.assertRaises((OSError, ValueError)):
                    receive(b, threading.Event(), time.monotonic() + .5, 2)
        for reply in ((1, 13066, {}), (2, 19301, {}), (2, 13066, {'ret_code': 40020})):
            with self.assertRaises(ValueError):
                check_reply(reply, 2, 3066)
        with self.assertRaises(ValueError):
            frame(2, 0, 3066, {'invalid': float('inf')})

    def test_status_formats(self):
        row = dict(task_id='one', status=404)
        package = {'task_status_list': [row]}
        self.assertEqual(statuses(package), {'one': 404})
        self.assertEqual(statuses(dict(task_status_package=package)), statuses(package))
        for bad in ({}, dict(task_status_list=[row, row]), dict(task_status_list=[], task_status_package=package),
                    dict(task_status_list=[dict(task_id='one', status=True)])):
            with self.assertRaises(ValueError):
                statuses(bad)

    def test_deployment_boundaries(self):
        for args in (['--robokit-control'], ['--robokit-lab', '19204'],
                     ['--robokit-lab', '30104', '--mode', 'sim'],
                     ['--robokit-lab', '30104', '--field-site-config', 'none'],
                     ['--robokit-lab', '30104', '--debug-target', 'REAL', '8767']):
            with patch('sys.argv', ['app.py', *args]), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'lab.db'
            claim_database(path, 'robokit-lab')
            with self.assertRaises(ValueError):
                claim_database(path, 'field-site')
            with lock_site_database(path), self.assertRaises(ValueError):
                lock_site_database(path)


class LabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        for _ in range(10):
            self.base = random.randint(23000, 44000)
            try:
                self.lab = Lab(self.base, speed=5)
                break
            except OSError:
                continue
        else:
            self.fail('No available loopback port group')
        self.addCleanup(self.lab.close)
        self.peer = self.lab.peer
        self.site = None
        self.addCleanup(self.stop_site)
        self.order = dict(id='test-1', type='standby', name='去终点', target='AP13', map_id=1)

    def stop_site(self):
        if self.site:
            self.site.close()
            self.db.db.close()
            self.site = None

    def start(self, writable=True, wait=True):
        self.db = Dispatch(self.path, None, local_executor=False)
        self.site = LabOperations(self.db, self.base, writable=writable)
        if wait:
            self.until(lambda s: s['capabilities']['navigate'] if writable else s['vehicle']['online'])

    def until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.site.snapshot()
            if condition(state):
                return state
            time.sleep(.04)
        self.fail(state)

    def task(self, status):
        return self.until(lambda s: s['tasks'][0]['state'] == status)['tasks'][0]

    def test_read_only_and_maps(self):
        self.start(False)
        self.assertEqual(self.site.snapshot()['active_map_name'], 'tcp-lab-v1')
        with self.assertRaises(ValueError):
            self.site.create(self.order)
        with self.assertRaises(ValueError):
            self.site.adapter.call(4005, {'nick_name': 'unexpected'})
        with self.assertRaises(ValueError):
            self.site.adapter.configure_push(100)
        self.stop_site()
        self.assertFalse(set(self.peer.calls) - set(STATUS))
        self.assertTrue(set(STATUS) <= set(self.peer.calls))

    def test_push_config_interleaved_and_query_semantics(self):
        self.start()
        wire = self.site.adapter
        with self.site.operations_lock:
            wire.sequence = 65535
            self.assertEqual(wire.call(1000)['vehicle_id'], 'LAB-TCP-01')
            self.assertEqual(wire.sequence, 0)
            wire.configure_push(80, excluded=['unused'])
            self.assertTrue(wire.configured.wait(2))
            with self.assertRaises(ValueError):
                wire.configure_push(100, included=['x'], excluded=['y'])
            self.assertEqual(wire.latest()[0]['vehicle_id'], 'LAB-TCP-01')
            self.assertEqual(statuses(wire.call(1110, dict(task_ids=['nothing']))), {'nothing': 404})
            self.peer.history['old'] = 4
            self.peer.finished = 'old'
            self.assertEqual(statuses(wire.call(1110)), {'old': 4})
            self.assertEqual(statuses(wire.call(1110, dict(task_ids=[]))), {})

    def test_interlocks(self):
        self.start()
        for values, key, value in ((self.peer.identity, 'vehicle_id', 'WRONG'),
                                   (self.peer.identity, 'current_map_md5', 'other'),
                                   (self.peer.fork, 'fork_auto_flag', False),
                                   (self.peer.alarms, 'warnings', [{'54025': 1}]),
                                   (self.peer.emergency, 'driver_emc', True)):
            with self.subTest(key=key), patch.dict(values, {key: value}), self.assertRaises(ValueError):
                self.site.create(self.order)
        for attr, val in [('blocked', True), ('loadmap_status', 2), ('reloc_status', 0)]:
            with patch.object(self.peer, attr, val), self.assertRaises(ValueError):
                self.site.create(self.order)
        self.assertEqual(self.peer.calls[3066], 0)
        self.assertFalse(self.site.snapshot()['tasks'])

    def test_double_segment_idempotency_and_stop(self):
        self.start()
        with self.assertRaises(ValueError):
            self.site.create({**self.order, 'target': 'X1'})
        with self.assertRaises(ValueError):
            self.site.create({**self.order, 'map_id': 2})
        t = self.site.create(self.order)
        self.assertNotEqual(t['state'], 'succeeded')
        self.assertEqual([s['id'] for s in t['segments']], ['LM8', 'AP13'])
        self.assertEqual(self.site.create(self.order)['segments'], t['segments'])
        with self.assertRaises(ValueError):
            self.site.create({**self.order, 'target': 'LM8'})
        self.peer.sliding = True
        self.until(lambda s: self.peer.finished == t['segments'][1]['task_id'])
        self.assertNotEqual(self.site.snapshot()['tasks'][0]['state'], 'succeeded')
        self.peer.sliding = False
        self.assertEqual(self.task('succeeded')['segment_states'], [4, 4])
        self.assertEqual(self.peer.calls[3066], 1)
        self.stop_site()
        self.assertEqual(self.peer.calls[4006], 1)

    def test_pause_resume_cancel(self):
        self.peer.speed = 1
        self.start()
        t = self.site.create(self.order)
        self.site.action(t['id'], 'pause')
        self.task('paused')
        paused_x = self.peer.x
        time.sleep(.25)
        self.assertEqual(self.peer.x, paused_x)
        self.site.action(t['id'], 'resume')
        self.task('executing')
        self.site.cancel(t['id'])
        self.assertEqual(self.task('cancelled')['segment_states'], [6, 6])
        self.assertEqual([self.peer.calls[k] for k in (3001, 3002, 3067)], [1, 1, 1])
        self.assertFalse(self.site.snapshot()['capabilities']['navigate'])

    def test_lost_ack_and_server_restart(self):
        self.peer.drop_reply = True
        self.start()
        t = self.site.create(self.order)
        self.assertEqual(t['send_phase'], 'unconfirmed')
        self.stop_site()
        self.start(wait=False)
        self.assertEqual(self.task('succeeded')['segments'], t['segments'])
        self.assertEqual(len(self.peer.history), 2)
        self.assertEqual(self.peer.calls[3066], 1)

    def test_lost_status_and_recovery(self):
        self.start()
        self.site.create(self.order)
        self.peer.push_enabled = False
        self.until(lambda s: not s['vehicle']['online'] and s['tasks'][0]['state'] == 'unknown')
        with self.assertRaises(ValueError):
            self.site.create({**self.order, 'id': 'second'})
        time.sleep(.8)
        self.peer.push_enabled = True
        self.task('succeeded')
        self.assertEqual(self.peer.calls[3066], 1)

    def test_missing_history_keeps_occupancy(self):
        self.start()
        self.site.create(self.order)
        with self.peer.lock:
            self.peer.queue.clear()
            self.peer.history.clear()
        self.task('unknown')
        self.stop_site()
        self.start(wait=False)
        self.until(lambda s: '404' in s['tasks'][0]['detail'])
        with self.assertRaises(ValueError):
            self.site.create({**self.order, 'id': 'second'})
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(self.peer.calls[4005], 1)

    def test_foreign_control(self):
        self.start()
        t = self.site.create(self.order)
        self.peer.owner = (('127.0.0.1', 90), 'other')
        self.task('unknown')
        with self.assertRaises(ValueError):
            self.site.cancel(t['id'])
        self.assertEqual(self.peer.calls[3067], 0)
        self.assertEqual(self.peer.calls[4005], 1)
        self.stop_site()
        self.assertEqual(self.peer.calls[4006], 0)

    def test_foreign_tail_is_never_cleared(self):
        self.start()
        self.site.create(self.order)
        with self.peer.lock:
            self.peer.enqueue([dict(source_id='AP13', id='LM8', task_id='foreign')])
        self.task('unknown')
        with self.assertRaises(ValueError):
            self.site.cancel(self.order['id'])
        self.assertEqual(self.peer.calls[3067], 0)

    def test_failure_needs_complete_tail_and_stop(self):
        self.start()
        t = self.site.create(self.order)
        a, b = [s['task_id'] for s in t['segments']]
        with self.peer.lock:
            self.peer.history[a] = 5
            self.peer.queue.pop(0)
        self.task('unknown')
        with self.peer.lock:
            self.peer.history[b] = 6
            self.peer.queue.clear()
            self.peer.finished = b
        self.assertEqual(self.task('failed')['segment_states'], [5, 6])
        self.assertEqual(self.peer.calls[3066], 1)

    def test_simultaneous_clicks_use_one_list(self):
        self.start()
        with ThreadPoolExecutor(max_workers=4) as executor:
            receipts = list(executor.map(self.site.create, [self.order] * 4))
        self.assertTrue(all(r['segments'] == receipts[0]['segments'] for r in receipts))
        self.assertEqual(self.peer.calls[3066], 1)
        self.assertEqual(len(self.site.snapshot()['tasks']), 1)

    def test_wrong_version_never_acquires(self):
        self.db = Dispatch(self.path, None, local_executor=False)
        self.site = LabOperations(self.db, self.base, version=1, writable=True)
        self.until(lambda s: '帧头' in s['vehicle'].get('fault', ''))
        self.assertEqual(self.peer.calls[4005], 0)

    def test_prepared_but_unsent(self):
        self.start()
        with self.site.operations_lock, patch.object(self.site, '_submit_goal', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.site.create(self.order)
            self.site.stop.set()
        self.stop_site()
        self.start(wait=False)
        self.assertEqual(self.task('rejected')['send_phase'], 'not_sent')
        self.assertEqual(self.peer.calls[3066], 0)

    def test_database_failure_before_write(self):
        self.start()
        with self.site.operations_lock:
            self.db.db.execute('PRAGMA query_only=ON')
            with self.assertRaises(sqlite3.OperationalError):
                self.site.create(self.order)
            self.db.db.execute('PRAGMA query_only=OFF')
        self.assertFalse(self.site.snapshot()['tasks'])
        self.assertEqual(self.peer.calls[3066], 0)


if __name__ == '__main__':
    unittest.main()
