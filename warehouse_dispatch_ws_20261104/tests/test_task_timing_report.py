"""Use the same ordering as the two simulation submitters. No live controller."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from task_timing_report import summarize


def event(stage, ms, **fields):
    return dict(stage=stage, mono_ns=ms * 10**6, process='fixture', **fields)


class TaskTimingReport(unittest.TestCase):
    def check_trace(self, *events):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'trace.jsonl'
            path.write_text(''.join(json.dumps(row) + '\n' for row in events), encoding='utf8')
            return summarize(path)

    def test_preallocation_commits_before_request_validated(self):
        report = self.check_trace(
            event('created', 12, job='A'),
            event('next_vehicle_reserved', 14, job='A', robot='V1'),
            event('commit', 17, jobs=['A', 'B'], start_ns=15 * 10**6),
            event('request_validated', 18, jobs=['A', 'B'], received_ns=10**7, model=21),
            event('enqueued', 19, jobs=['A', 'B'], admissions={'A': {'mode': 'rolling'}, 'B': {}}),
            event('assigned', 1010, job='A', robot='V2'),
            event('commit', 1011, jobs=['A']),
            event('sim_send', 1012, job='A'),
            event('sim_command_received', 1014, job='A', robot='V2'),
            event('completed', 2000, job='A'),
        )
        a, b = report['tasks']
        self.assertEqual(a['first_committed_vehicle_ms'], 7)
        self.assertEqual(a['next_vehicle_reserved_commit_ms'], 7)
        self.assertEqual(a['assigned_commit_ms'], 1001)
        self.assertEqual(a['created_ms'], 2)
        self.assertEqual(a['next_vehicle_reserved_robot'], 'V1')
        self.assertEqual(a['assigned_robot'], 'V2')
        self.assertEqual(a['sim_command_received_ms'], 1004)
        self.assertNotIn('first_committed_vehicle_ms', b)
        for name in ('sim_send_ms', 'sim_command_received_ms', 'assigned_commit_ms'):
            self.assertEqual(report['stats'][name]['over_1s'], 1)
            self.assertEqual(report['stats'][name]['missing'], 1)
        self.assertEqual(report['stats']['first_committed_vehicle_ms']['over_1s'], 0)

    def test_candidate_header_has_no_model_and_retry_preserves_first_request(self):
        report = self.check_trace(
            event('assigned', 20, job='x', robot='V3'),
            event('commit', 21, jobs=['x']),
            event('request_validated', 23, jobs=['x'], received_ns=17 * 10**6),
            event('request_validated', 29, jobs=['x'], received_ns=27 * 10**6),
        )
        self.assertEqual(report['count'], 1)
        self.assertIsNone(report['tasks'][0]['received_tick'])
        self.assertEqual(report['tasks'][0]['assigned_commit_ms'], 4)

    def test_speculation_prior_history_and_late_log_rows_are_not_authority(self):
        report = self.check_trace(
            event('request_validated', 22, jobs=['x'], received_ns=20 * 10**6, model=0),
            event('next_vehicle_reserved', 9, job='x'),
            event('assigned', 21, job='x', speculative=True),
            event('commit', 23, jobs=['x']),
            event('assigned', 24, job='y'),
            event('commit', 26, jobs=['x'], start_ns=21 * 10**6),
            event('commit', 27, jobs=['x'], speculative=True),
            event('commit', 28, jobs=['y']),
            event('commit', 1020, jobs=['x'], start_ns=1019 * 10**6),
            event('assigned', 25, job='x', robot='V8'),
            event('assigned', 24, job='x', robot='V4'),
        )
        (row,) = report['tasks']
        self.assertEqual(row['assigned_robot'], 'V4')
        self.assertNotIn('next_vehicle_reserved_commit_ms', row)
        self.assertEqual(row['assigned_commit_ms'], 1000)
        self.assertEqual(report['stats']['assigned_commit_ms']['over_1s'], 0)

    def test_no_commit_no_reservation_and_different_process_rejected(self):
        first = event('request_validated', 20, jobs=['r'], received_ns=10**7, model=0)
        report = self.check_trace(first, event('assigned', 24, job='r'))
        self.assertEqual(report['stats']['first_committed_vehicle_ms']['missing'], 1)
        with self.assertRaises(ValueError):
            self.check_trace(first, {**event('commit', 26, jobs=['r']), 'process': 'different'})

    def test_early_costs_count_but_not_speculative_or_later_planning(self):
        bid = dict(job='R', start_ns=5 * 10**6, route_ns=2000000, eta_ns=500000, exclusions={'energy': 1})
        report = self.check_trace(
            event('reservation_offers', 9, **bid),
            event('pre_match', 11, jobs=['R'], start_ns=4 * 10**6),
            event('request_validated', 13, jobs=['R'], received_ns=2 * 10**6, model=1),
            event('assigned', 16, job='R', robot='V1'),
            event('bids', 14, speculative=True, **bid),
            event('bids', 19, **bid),
        )
        (job,) = report['tasks']
        self.assertEqual(job['candidates_ms'], 4)
        self.assertEqual(job['route_ms'], 2)
        self.assertEqual(job['eta_ms'], 0.5)
        self.assertEqual(job['window_solve_ms'], 7)
        self.assertEqual(job['top_exclusions'], [('energy', 1)])
        self.assertEqual(report['stats']['sim_send_ms']['missing'], 1)
        with self.assertRaises(ValueError):
            self.check_trace(event('request_validated', 1, jobs=['R'], received_ns=10**7))
