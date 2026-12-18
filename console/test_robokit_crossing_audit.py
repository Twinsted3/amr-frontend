"""The first car may leave the shared aisle before its order is complete."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import robokit_trial_audit as audit


class CrossingAuditTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)
        self.options = dict(traffic='throat', motion_audit=True)
        self.config = dict(holding_stations=['H1', 'J1'], clearance_stations=['J1'])
        self.stop = dict(
            event='completed', vehicle='V1', task_id='exit', source='N0', target='J1', station='J1',
            ns=40, status=4, vx=0, queue=0, contact=False, cargo=None, kg=0,
        )
        self.events = [self.stop]
        self.windows = {0: [(12, 100, 'one', 0), (64, 130, 'two', 1)]}
        self.intents = {
            ('one', 0): ('V1', ['first', 'exit']),
            ('one', 1): ('V1', ['last']),
            ('two', 0): ('V2', ['approach']),
            ('two', 1): ('V2', ['next']),
        }
        self.received = {
            key: dict(accepted_ns=t) for key, t in [('first', 12), ('last', 60), ('approach', 21), ('next', 64)]
        }

        def send(leg, vehicle, task, commit):
            return dict(leg=leg, vehicle=vehicle, task_id=task, grant=vehicle + '-grant',
                        commit_ns=commit, output_ns=commit + 1)

        self.leader = dict(
            id='one', vehicle='V1', grant='V1-grant', kind='move', clearance='J1',
            cleared_ns=50, complete_ns=100, commit_ns=10, output_ns=11,
            legs=[[['M0', 'N0'], ['N0', 'J1']], [['J1', 'B1']]],
            wire_sends=[send(0, 'V1', 'first', 10), send(1, 'V1', 'last', 56)],
        )
        self.follower = dict(
            id='two', vehicle='V2', grant='V2-grant', kind='move', gate='H2',
            stopped_ns=30, crossing_ns=58, complete_ns=130, commit_ns=19, output_ns=20,
            legs=[[['A2', 'H2']], [['H2', 'M0'], ['M0', 'N0'], ['N0', 'J2']]],
            wire_sends=[send(0, 'V2', 'approach', 19), send(1, 'V2', 'next', 61)],
        )
        self.jobs = {'one': self.leader, 'two': self.follower}

    def verify(self):
        (self.folder / 'config.json').write_text(json.dumps(self.config), encoding='utf8')
        (self.folder / 'motion-0.jsonl').write_text(
            ''.join(json.dumps(e) + '\n' for e in self.events), encoding='utf8'
        )
        return audit.verify_crossings(
            self.folder, self.options, self.windows, self.jobs, self.intents, self.received
        )

    def test_confirmed_clearance_is_before_final_destination(self):
        self.verify()
        self.windows[0].reverse()
        self.verify()

    def test_no_early_commit_even_if_receiver_is_late(self):
        self.follower['crossing_ns'] = 47
        self.follower['wire_sends'][1].update(commit_ns=48, output_ns=49)
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.verify()

    def test_missing_or_duplicate_stop_is_not_clearance(self):
        for events in ([], [self.stop, self.stop]):
            self.events = events
            with self.subTest(count=len(events)), self.assertRaises(ValueError):
                self.verify()

    def test_clearance_requires_correct_stopped_vehicle_and_segment(self):
        for key, value in dict(
            station='J2', task_id='other', target='J2', source='M0', vehicle='V2', status=2,
            vx=0.3, queue=1, event='accepted', contact=True, cargo='box', kg=20, ns=51,
        ).items():
            self.events = [dict(self.stop, **{key: value})]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify()

    def test_boolean_flags_are_not_zero_readings(self):
        for key in ('queue', 'vx', 'kg'):
            self.events = [dict(self.stop, **{key: False})]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify()

    def test_merge_node_is_not_a_downstream_exit(self):
        self.config = dict(holding_stations=['N0'], clearance_stations=['N0'])
        self.leader['clearance'] = 'N0'
        self.leader['legs'] = [[['H1', 'M0'], ['M0', 'N0']], [['N0', 'J1']]]
        self.stop.update(source='M0', target='N0', station='N0')
        with self.assertRaisesRegex(ValueError, 'invalid clearance station'):
            self.verify()

    def test_clearance_requires_matching_grants_and_commit_times(self):
        for key, value in dict(
            vehicle='V3', grant='stale', leg=0, task_id='other', commit_ns=65, output_ns=44,
        ).items():
            send = self.follower['wire_sends'][1]
            old = send[key]
            send[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify()
            send[key] = old

    def test_no_release_at_unconfigured_station_or_before_stop(self):
        self.config['clearance_stations'] = []
        with self.assertRaises(ValueError):
            self.verify()
        self.config['clearance_stations'] = ['J1']
        self.leader['cleared_ns'] = 39
        with self.assertRaises(ValueError):
            self.verify()

    def test_whole_route_is_still_exclusive(self):
        del self.leader['clearance']
        self.leader.pop('cleared_ns')
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.verify()

    def test_unobserved_motion_cannot_shorten_exclusion(self):
        self.options['motion_audit'] = False
        with self.assertRaises(ValueError):
            self.verify()


if __name__ == '__main__':
    unittest.main()
