"""Local traffic arbitration: no ROS or field devices. Exercise two real TCP server groups."""

from contextlib import ExitStack
from pathlib import Path
import random
import tempfile
import time
import unittest

from app import claim_database
from common.dispatch import Dispatch
from field.robokit_pair import PairLab
from sim.robokit_peer import Lab

A, B = 'LAB-TCP-A', 'LAB-TCP-B'


def order(uid, car, target, priority=0):
    return dict(id=uid, robot=car, target=target, priority=priority)


class PairTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'pair.db'
        claim_database(self.path, 'robokit-pair')
        for _ in range(15):
            base = random.randint(22000, 42000)
            try:
                with ExitStack() as listeners:
                    a = Lab(base, slot='A', speed=19)
                    listeners.callback(a.close)
                    b = Lab(base + 100, slot='B', speed=19)
                    listeners.callback(b.close)
                    stack.callback(listeners.pop_all().close)
                break
            except OSError:
                continue
        else:
            self.fail('No free loopback port groups')
        self.base = base
        self.a, self.b = a.peer, b.peer
        self.site = None
        self.addCleanup(self.close)

    def start(self, writable=True):
        self.db = Dispatch(self.path, None, local_executor=False)
        self.site = PairLab(self.db, self.base, self.base + 100, writable=writable)
        self.wait(lambda s: s['active_map_id'] and (not s['hold'] if writable else True))

    def close(self):
        if self.site:
            self.site.close()
            self.db.db.close()
            self.site = None

    def wait(self, ready, timeout=7):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            s = self.site.snapshot()
            self.assertFalse(s['error'], s['error'])
            if ready(s):
                return s
            time.sleep(.05)
        self.fail(s)

    def submit(self, *orders):
        return self.site.request(dict(orders=list(orders), map_id=1))

    def state(self, uid, name):
        data = self.wait(lambda s: any(t['id'] == uid and t['state'] == name for t in s['tasks']))
        return next(t for t in data['tasks'] if t['id'] == uid)

    def test_priority_fifo_and_exclusion(self):
        self.start()
        self.submit(order('one', A, 'C'), order('two', B, 'D', 100))
        t = self.state('two', 'executing')
        self.assertEqual(t['grant']['nodes'], list('BMND'))
        self.b.sliding = True
        self.wait(lambda s: self.b.station == 'D')
        time.sleep(.5)
        self.assertEqual(self.a.calls[3066], 0)
        self.b.sliding = False
        self.state('two', 'succeeded')
        self.state('one', 'succeeded')
        self.assertEqual((self.a.calls[3066], self.b.calls[3066]), (1, 1))

    def test_restart_paused_and_loss(self):
        self.a.drop_reply = True
        self.start()
        self.submit(order('first', A, 'C'), order('second', B, 'D'))
        self.state('first', 'executing')
        self.site.request(dict(operation='pause', id='first'))
        grant = self.state('first', 'paused')['grant']
        self.close()
        self.start()
        self.assertEqual(self.state('first', 'paused')['grant'], grant)
        self.a.push_enabled = False
        self.wait(lambda s: A in s['hold'])
        self.assertEqual(self.b.calls[3066], 0)
        with self.assertRaises(ValueError):
            self.site.request(dict(operation='resume', id='first'))
        self.a.push_enabled = True
        self.state('first', 'paused')
        self.site.request(dict(operation='resume', id='first'))
        self.state('first', 'succeeded')
        self.state('second', 'executing')
        self.assertEqual((self.a.calls[3066], self.b.calls[3066]), (1, 1))

    def test_cancel_in_corridor_fences_second(self):
        self.start()
        self.submit(order('one', A, 'C'), order('two', B, 'D'))
        self.wait(lambda s: 14 < self.a.x < 21)
        self.site.request(dict(operation='cancel', id='one'))
        self.state('one', 'cancelled')
        self.wait(lambda s: '清场' in s['hold'])
        self.close()
        self.db = Dispatch(self.path, None, local_executor=False)
        self.site = PairLab(self.db, self.base, self.base + 100, writable=True)
        self.wait(lambda s: all(c.get('online') for c in s['vehicles'].values()))
        time.sleep(.5)
        self.assertEqual(self.b.calls[3066], 0)
        self.state('two', 'queued')

    def test_atomic_batch_priority_and_cancel(self):
        self.start()
        with self.assertRaises(ValueError):
            self.submit(order('one', A, 'C'), order('invalid', B, 'M'))
        self.assertEqual(self.site.snapshot()['tasks'], [])
        with self.site.lock:
            orders = [order('one', A, 'C'), order('two', B, 'D'), order('three', A, 'B')]
            self.submit(*orders)
            self.site.request(dict(operation='priority', id='two', priority=100))
            self.site.request(dict(operation='cancel', id='three'))
            self.submit(*orders)
            with self.assertRaises(ValueError):
                self.submit(order('one', B, 'D'))
        self.state('two', 'executing')
        self.state('three', 'cancelled')
        self.assertEqual(self.a.calls[3066], 0)
        self.assertEqual(self.b.calls[3067], 0)
        with self.assertRaises(ValueError):
            self.site.request(dict(operation='priority', id='two', priority=0))

    def test_auto_assign_and_wait_cycle(self):
        self.start()
        self.submit(order('swap-a', A, 'B'), order('swap-b', B, 'A'))
        self.wait(lambda s: s['cycles'] == [[A, B]])
        self.assertEqual(self.a.calls[3066] + self.b.calls[3066], 0)
        self.submit(order('exit', None, 'C', -100))
        other = self.state('exit', 'executing')
        self.assertIn(other['vehicle_id'], (A, B))
        self.state('exit', 'succeeded')
        self.wait(lambda s: not s['cycles'] and sum(t['state'] == 'succeeded' for t in s['tasks']) == 3, 10)
        self.assertEqual((self.a.station, self.b.station), ('B', 'A'))

    def test_wrong_identity_blocks_both(self):
        self.b.identity['vehicle_id'] = A
        self.db = Dispatch(self.path, None, local_executor=False)
        self.site = PairLab(self.db, self.base, self.base + 100, writable=True)
        self.submit(order('one', A, 'C'))
        self.wait(lambda s: B in s['hold'])
        self.assertEqual(self.a.calls[3066], 0)
        self.assertEqual(self.b.calls[4005], 0)

    def test_other_vehicle_changes_after_authorization(self):
        self.start()
        car = self.site.cars[A]
        original = car.validate_grant

        def lose_permission(grant):
            self.b.emergency['emergency'] = True
            original(grant)

        car.validate_grant = lose_permission
        self.submit(order('test-last-check', A, 'C'))
        record = self.state('test-last-check', 'rejected')
        self.assertEqual(record['send_phase'], 'not_sent')
        self.assertEqual(self.a.calls[3066], 0)

    def test_isolation(self):
        self.start(False)
        with self.assertRaises(ValueError):
            self.submit(order('one', A, 'C'))
        with self.assertRaises(ValueError):
            claim_database(self.path, 'robokit-lab')
        self.assertEqual(self.a.calls[4005] + self.b.calls[4005], 0)


if __name__ == '__main__':
    unittest.main()
