"""Check independent data-channel samples, map containers and negative capability branches."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from field.robokit_site import configuration
from field.robokit_scanlog import interpret, ScanLog
from field.robokit_spatial import decode_spatial, revise
from field.robokit_tcp import check_reply

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from robokit_maplog_trial import model, bundle
from robokit_trial import roster


class MappingTests(unittest.TestCase):
    def test_check_early_scan_sample_and_all_frames_before_finish(self):
        from robokit_maplog_trial import check_stream

        sizes = [7, 88, 88, 88, 88, 88]
        first = dict(protocol='TCP 17002', invalid=0, received=4, bytes=271, beams=9, points3d=0)
        end = dict(first, received=6, bytes=447, beams=15)
        check_stream('current', sizes, first, end)
        check_stream('current', sizes[:4], first, first)
        for a, b in (
            (first, first),
            (dict(first, bytes=270), end),
            (dict(first, received=1), end),
            (first, dict(end, invalid=1)),
            (first, dict(end, received=7)),
            (first, dict(end, bytes=448)),
            (first, dict(end, protocol='UDP')),
            (first, dict(end, beams=9)),
        ):
            self.assertRaises(AssertionError, check_stream, 'current', sizes, a, b)
        udp = dict(first, protocol='UDP')
        check_stream('legacy', sizes, udp, dict(end, protocol='UDP'))
        self.assertRaises(AssertionError, check_stream, 'legacy', sizes, first, end)

    def test_offline_scan_does_not_use_a_preview_and_spatial_frames_are_all_counted(self):
        from robokit_maplog_trial import check_stream

        none = dict(protocol=None, invalid=0, received=0, bytes=0, beams=0, points3d=0)
        check_stream('offline', [], none, none)
        self.assertRaises(AssertionError, check_stream, 'offline', [9], none, none)
        self.assertRaises(AssertionError, check_stream, 'current', [], none, none)
        a = dict(none, protocol='TCP 17002', received=4, bytes=23152, points3d=1920)
        b = dict(a, received=5, bytes=28940, points3d=2400)
        for case in ('realtime', 'attachment', 'wrong-reply'):
            check_stream(case, [5788] * 5, a, b)
            self.assertRaises(AssertionError, check_stream, case, [5788] * 5, a, a)
            self.assertRaises(AssertionError, check_stream, case, [5788] * 5, a, dict(b, points3d=1920))

    def test_unconfirmed_reply_cannot_be_guessed(self):
        with self.assertRaises(ValueError):
            check_reply((44, 11780, {'list': []}), 44, 1780)
        with self.assertRaises(ValueError):
            check_reply((44, 11780, {'list': []}), 44, 1780, raw_index_reply=50178)
        self.assertEqual(
            {'list': []}, check_reply((44, 50178, {'list': []}), 44, 1780, raw_index_reply=50178)
        )

    def test_bad_samples_do_not_pollute_cloud(self):
        collector = ScanLog()
        for raw in (b'', b'\x80', b'\0\0', b'\x52\x06\x12\x04\0\0\0\0', b'\x52\x07\x22'):
            with self.assertRaises(ValueError):
                interpret(raw)
            collector.observe(raw, 'UDP')
        self.assertEqual(collector.public()['received'], 0)
        self.assertEqual(collector.public()['invalid'], 5)
        collector.observe(b'\x3a\x05laser', 'TCP 17002')
        self.assertEqual(collector.public()['received'], 1)
        collector.reset()
        self.assertFalse(collector.public()['invalid'])
        self.assertFalse(collector.latest)

    def test_original_and_derived_names_cannot_diverge(self):
        original = bundle(model())
        doc, meta = decode_spatial(original)
        self.assertEqual(meta['points'], 1)
        broken = bundle(model(header='another'))
        with self.assertRaises(ValueError):
            decode_spatial(broken)
        with self.assertRaises(ValueError):
            revise(original, {**doc, 'other': {}}, doc)
        after = {**doc, 'header': {**doc['header'], 'mapName': 'another'}}
        new = revise(original, doc, after)
        self.assertEqual(decode_spatial(new)[0], after)
        self.assertEqual(decode_spatial(original)[0], doc)

    def test_no_trial_extension_on_field_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'isolated.json'
            cfg = roster(1)
            cfg['mode'] = 'field'
            cfg['vehicles'][0].update(host='192.0.2.11', base=19204, version=1)
            for extras in (
                dict(legacy_scan_udp=True),
                dict(raw_index_reply=50178),
                dict(features=['spatial_maps']),
            ):
                sample = {**cfg, 'vehicles': [dict(cfg['vehicles'][0], **extras)]}
                path.write_text(json.dumps(sample))
                with self.assertRaises(ValueError):
                    configuration(path)
