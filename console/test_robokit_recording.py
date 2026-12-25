"""The compressed witness must be exactly recoverable and must fail closed on damage."""
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest

from sim.robokit_recording import TraceArchive

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_archive_review import check_file, check_processes
from robokit_trial_audit import Ledger


class RecordingTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.logs = Path(work.name)
        self.tracks = self.logs / 'tracks'
        self.tracks.mkdir()
        self.motion = self.logs / 'motion-0.jsonl'
        self.vehicle = self.tracks / 'V1.bin'

    def record(self, mirror=False):
        archive = TraceArchive(self.tracks, self.motion, 1, 1, mirror)
        positions = archive.track(1)
        header = struct.pack('<4sI', b'RKT1', 1)
        positions.write(header)
        rows = [struct.pack('<Qdd', t, float(t) / 73, 0.1 - t) for t in range(1, 131)]
        for row in rows:
            positions.write(row)
        message = '{"event":"loaded","name":"测试"}'
        print(message, file=archive.motion, flush=True)
        archive.finish()
        catalog = json.loads((self.logs / 'archive-0.json').read_text(encoding='utf8'))
        self.assertEqual(catalog['mirror'], mirror)
        return catalog['streams'], header + b''.join(rows), (message + '\n').encode('utf8')

    def test_exact_expansion_and_comparison(self):
        streams, track, motion = self.record()
        self.assertFalse(self.vehicle.exists())
        for file, expected, key, number in (
            (self.vehicle, track, 'tracks/V1.bin', 1),
            (self.motion, motion, 'motion-0.jsonl', None),
        ):
            check_file(file, streams[key], False, number)
            self.assertEqual(file.read_bytes(), expected)
            check_file(file, streams[key], True, number)
            with self.assertRaises(FileExistsError):
                check_file(file, streams[key], False, number)
            self.assertEqual(file.read_bytes(), expected)

    def test_mirror_detects_different_bytes_with_same_length(self):
        streams, track, motion = self.record(mirror=True)
        self.assertEqual(self.vehicle.read_bytes(), track)
        self.assertEqual(self.motion.read_bytes(), motion)
        info = streams['tracks/V1.bin']
        check_file(self.vehicle, info, True, 1)
        self.vehicle.write_bytes(b'?' + track[1:])
        with self.assertRaises(AssertionError):
            check_file(self.vehicle, info, True, 1)
        self.assertEqual(self.vehicle.read_bytes(), b'?' + track[1:])

    def test_truncated_or_wrong_vehicle_cannot_be_published(self):
        streams, _, _ = self.record()
        info = streams['tracks/V1.bin']
        with self.assertRaises(AssertionError):
            check_file(self.vehicle, dict(info, records=129), False, 1)
        with self.assertRaises(AssertionError):
            check_file(self.vehicle, info, False, 2)
        self.assertFalse(self.vehicle.exists())
        packed = Path(str(self.motion) + '.gz')
        packed.write_bytes(packed.read_bytes()[:-3])
        info = dict(streams['motion-0.jsonl'], compressed=packed.stat().st_size)
        with self.assertRaises((OSError, EOFError)):
            check_file(self.motion, info, False)
        self.assertFalse(self.motion.exists())

    def test_unconfirmed_or_duplicate_processes_block_the_audit(self):
        cap = dict(server_pid=10, recorder_pids=[20, 21], server_exit=0, controller_exits=[0, 0])
        check_processes(cap, 24)
        for patch in (
            dict(server_exit=False),
            dict(controller_exits=[None, 0]),
            dict(controller_exits=[0, -1]),
            dict(controller_exits=[0]),
            dict(recorder_pids=[20, 20]),
            dict(recorder_pids=[10, 21]),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                check_processes(dict(cap, **patch), 24)

    def test_bad_record_cannot_be_sealed(self):
        archive = TraceArchive(self.tracks, self.motion, 1, 1, False)
        stream = archive.track(1)
        with self.assertRaises(ValueError):
            stream.write(struct.pack('<4sI', b'RKT1', 2))
        with self.assertRaises(OSError):
            archive.finish()
        self.assertFalse((self.logs / 'archive-0.json').exists())

    def test_incomplete_group_cannot_be_sealed(self):
        archive = TraceArchive(self.tracks, self.motion, 1, 2, False)
        print('{"event":"sample"}', file=archive.motion, flush=True)
        with self.assertRaises(ValueError):
            archive.track(3)
        with self.assertRaises(OSError):
            archive.finish()
        self.assertFalse((self.logs / 'archive-0.json').exists())

    def test_lazy_ledger_keeps_original_order_and_rereads_jobs(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE rk_jobs (seq INTEGER PRIMARY KEY,id TEXT UNIQUE,body TEXT)')
        db.executemany('INSERT INTO rk_jobs VALUES (?,?,?)', [(2, 'a', '{"n":2}'), (1, 'z', '{"n":1}')])
        jobs = Ledger(db)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(list(jobs), ['z', 'a'])
        self.assertEqual(jobs.keys() - {'z'}, {'a'})
        self.assertEqual(list(jobs.values()), [{'n': 1}, {'n': 2}])
        self.assertEqual(dict(jobs.items()), {'z': {'n': 1}, 'a': {'n': 2}})
        jobs['z']['n'] = 20
        self.assertEqual(jobs['z'], {'n': 1})
        with self.assertRaises(KeyError):
            jobs['missing']


if __name__ == '__main__':
    unittest.main()
