"""Signals must not invalidate ROS while a callback or final stop is in flight."""
from contextlib import ExitStack, redirect_stdout
import io
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/warehouse_sim'))
from warehouse_sim.ros_process import run_node


class SimulationShutdownTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(ok=lambda: self.online)
        self.events = []
        self.online = False
        self.saved = {s: object() for s in (signal.SIGINT, signal.SIGTERM)}
        self.current = self.saved.copy()
        self.node = SimpleNamespace(
            owner=SimpleNamespace(close=lambda: self.events.append('unlock')),
            stop=self.stop,
            destroy_node=lambda: self.events.append('destroy'),
        )
        self.executor = SimpleNamespace(
            context=self.context,
            add_node=self.add,
            remove_node=lambda node: self.events.append('detach'),
            spin_once=self.callback,
        )
        self.handlers = SimpleNamespace(NO=object())
        self.ros = SimpleNamespace(
            init=self.init, try_shutdown=self.shutdown, get_global_executor=lambda: self.executor
        )
        modules = {'rclpy': self.ros, 'rclpy.signals': SimpleNamespace(SignalHandlerOptions=self.handlers)}
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, G4_SIM_STOP_FILE=""))
        stack.enter_context(patch.dict(sys.modules, modules))
        stack.enter_context(patch('signal.signal', self.install))
        self.stdout = io.StringIO()
        stack.enter_context(redirect_stdout(self.stdout))

    def install(self, sig, handler):
        before = self.current[sig]
        self.current[sig] = handler
        return before

    def init(self, signal_handler_options):
        self.assertIs(signal_handler_options, self.handlers.NO)
        self.events.append('init')
        self.online = True

    def factory(self):
        self.events.append('start')
        return self.node

    def add(self, node):
        self.assertIs(self.node, node)
        self.events.append('attach')
        return True

    def callback(self, timeout_sec):
        self.assertGreater(timeout_sec, 0)
        self.assertLessEqual(timeout_sec, .05)
        self.events.append('begin')
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.current[sig](sig, None)
            self.assertTrue(self.online)
        self.events.append('commit')

    def stop(self):
        self.assertTrue(self.online)
        self.events.append('stop')

    def shutdown(self, uninstall_handlers):
        self.assertFalse(uninstall_handlers)
        self.online = False
        self.events.append('shutdown')

    def test_finish_callback_and_stop_before_releasing_role(self):
        run_node(self.factory)
        self.assertEqual(self.events, ['init', 'start', 'attach', 'begin', 'commit',
                                       'detach', 'stop', 'destroy', 'unlock', 'shutdown'])
        self.assertEqual(self.current, self.saved)
        self.assertIn('Stopped simulation node', self.stdout.getvalue())

    def test_g4_stop_request_finishes_before_the_next_callback(self):
        with TemporaryDirectory() as work:
            marker = Path(work) / 'stop.request'

            def current_callback(timeout_sec):
                self.events.append('begin')
                marker.touch(exist_ok=False)
                self.assertTrue(self.online)
                self.events.append('commit')

            self.executor.spin_once = current_callback
            with patch.dict(os.environ, G4_SIM_STOP_FILE=str(marker)):
                run_node(self.factory)
            self.assertEqual(self.events, ['init', 'start', 'attach', 'begin', 'commit',
                                           'detach', 'stop', 'destroy', 'unlock', 'shutdown'])
            self.assertTrue(marker.is_file())
            self.assertEqual(self.current, self.saved)

    def test_callback_failure_is_not_reported_as_a_clean_signal(self):
        def fail(timeout_sec):
            self.callback(timeout_sec)
            raise RuntimeError('callback failed')

        self.executor.spin_once = fail
        with self.assertRaisesRegex(RuntimeError, 'callback failed'):
            run_node(self.factory)
        self.assertEqual(self.events[-5:], ['detach', 'stop', 'destroy', 'unlock', 'shutdown'])
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertEqual(self.current, self.saved)

    def test_cleanup_failure_propagates_and_releases_all_handles(self):
        def fail():
            self.stop()
            raise RuntimeError('failed to publish')

        self.node.stop = fail
        with self.assertRaisesRegex(RuntimeError, 'failed to publish'):
            run_node(self.factory)
        self.assertEqual(self.events[-4:], ['stop', 'destroy', 'unlock', 'shutdown'])
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertEqual(self.current, self.saved)

    def test_initialization_failure_restores_handlers(self):
        def fail():
            raise ValueError('invalid storage')

        with self.assertRaisesRegex(ValueError, 'invalid storage'):
            run_node(fail)
        self.assertEqual(self.events, ['init', 'shutdown'])
        self.assertEqual(self.current, self.saved)
        self.assertEqual(self.stdout.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
