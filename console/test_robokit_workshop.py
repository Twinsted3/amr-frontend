"""Targeted contract tests for isolated map admission, real route continuation, and CAS CSV ingress."""
import copy
import json
import unittest
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from robokit_coil import pair_map, Workshop, SOURCE
from robokit_local import configuration
from field.robokit_continuation import sequence_ok
from field.robokit_intake import parse_row
from field.robokit_site import configuration as checked
from field.robokit_workshop import validate_workshop, WorkshopAccess
from sim.robokit_controller import Controller


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        u = self.u = Controller(1, 2, 1.8)
        u.maps['continuation'] = pair_map()
        u.load_map('continuation')
        u.reloc_status = 1
        u.station = 'A1'
        u.x, u.y = u.points['A1']
        self.first = [dict(task_id='a', source_id='A1', id='P0'), dict(task_id='b', source_id='P0', id='H')]
        self.next = [dict(task_id='c', source_id='H', id='Q0')]
        self.assertEqual(u.enqueue(self.first), {'ret_code': 0})
        u.advance(0.5)

    def test_append_preserves_actual_phase_and_head(self):
        u = self.u
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        saved = (list(u.queue), list(u.track), u.phase.copy(), u.x, u.y)
        u.append_routes = True
        for updates in [dict(source_id='B'), dict(id='E'), dict(task_id='b'), dict(operation='ForkHeight')]:
            self.assertNotEqual(u.enqueue([dict(self.next[0], **updates)])['ret_code'], 0)
            self.assertEqual((u.queue, list(u.track), u.phase, u.x, u.y), saved)
        self.assertEqual(u.enqueue(self.next), {'ret_code': 0})
        self.assertEqual(u.history, {'a': 2, 'b': 1, 'c': 1})
        self.assertEqual((u.queue[:-1], list(u.track), u.phase, u.x, u.y), saved)
        self.assertEqual(u.enqueue(self.next), {'ret_code': 0})
        self.assertEqual(len(u.queue), 3)
        u.advance(12)
        self.assertEqual(u.phase['name'], 'aligning')
        self.assertEqual(u.history['c'], 2)
        u.advance(4)
        self.assertEqual(u.history, dict(a=4, b=4, c=4))
        self.assertEqual(u.station, 'Q0')

    def test_tail_cancelled_by_failure(self):
        self.u.append_routes = True
        self.u.enqueue(self.next)
        self.u.fail_segment('fault')
        self.assertEqual(self.u.history, dict(a=5, b=6, c=6))
        self.assertFalse(self.u.queue)
        self.assertNotEqual(self.u.enqueue(self.next)['ret_code'], 0)

    def test_no_append_to_paused_occupied_or_faulted(self):
        u = self.u
        u.append_routes = True
        u.history['a'] = 3
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        u.history['a'] = 2
        u.load = True
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        u.load = False
        u.blocked = True
        self.assertNotEqual(u.enqueue(self.next)['ret_code'], 0)
        self.assertEqual(u.queue, self.first)

    def test_status_order_and_csv(self):
        for x in ([2, 1], [4, 4, 3, 1], [4, 4], [4, 5, 6], [6, 6]):
            self.assertTrue(sequence_ok(x))
        for x in ([4, 2, 2], [1, 4], [2, 5], [6, 4], [3, 2], [4, 404]):
            self.assertFalse(sequence_ok(x))
        self.assertEqual(parse_row(['K', '待命', '', '', 'W', '', '高', '12'])['wait_s'], 12)
        for x in (['K'], ['K', '待命', '', 'D', 'W', '', '中', '2'], ['K', '返程', '', '', 'W', '', '高', '1']):
            with self.assertRaises(ValueError):
                parse_row(x)

    def test_append_config_never_field(self):
        with tempfile.TemporaryDirectory() as path:
            config = configuration('pair', 36404)
            filename = Path(path) / 'config.json'
            filename.write_text(json.dumps(config), encoding='utf8')
            self.assertTrue(checked(filename)['append_routes'])
            config.update(
                mode='field',
                vehicles=[
                    dict(id='V1', device='1', model='SFL-CDD20-Y', host='192.0.2.1', base=19204, version=2)
                ],
            )
            filename.write_text(json.dumps(config), encoding='utf8')
            with self.assertRaises(ValueError):
                checked(filename)


@unittest.skipUnless(SOURCE.is_file(), 'Local CAD extract is private')
class WorkshopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Workshop(SOURCE)
        cls.plan = cls.shop.policy()

    def test_layout_access(self):
        counts = self.shop.audit()['roles']
        self.assertEqual((counts['work'], counts['home'], counts['wait'], counts['plug']), (24, 100, 20, 20))
        w = WorkshopAccess()
        w.cfg = dict(zoning=self.plan)
        w.validate_workshop_order(
            dict(robot='V1', pickup='BP09', target='BP10', type='transport', exit='BW05')
        )
        for spec in (
            dict(robot='V1', target='YW01'),
            dict(robot='V70', target='A41'),
            dict(target='BRED'),
            dict(type='transport', pickup='BP10', target='YP02'),
            dict(target='GT01'),
        ):
            with self.assertRaises(ValueError):
                w.validate_workshop_order(spec)
        self.assertFalse(w.workshop_match('V1', 'A2'))
        self.assertTrue(w.workshop_match('V1', 'A1'))
        self.assertEqual(self.shop.points['GIN']['role'], 'store')

    def test_reject_stripped_or_changed_authority(self):
        doc = self.shop.document()
        validate_workshop(doc, self.plan)
        for field in ('zone', 'role'):
            bad = copy.deepcopy(doc)
            bad['advancedPointList'][0].pop(field)
            with self.assertRaises(ValueError):
                validate_workshop(bad, self.plan)
        for bad in (dict(doc, coil=None), dict(doc, advancedCurveList=doc['advancedCurveList'][:-1])):
            with self.assertRaises(ValueError):
                validate_workshop(bad, self.plan)
        with self.assertRaises(ValueError):
            validate_workshop(doc, None)

    def test_turn_calibration(self):
        altered = Workshop(SOURCE, {'BP01': 4.2})
        self.assertEqual(altered.pos('BP01'), self.shop.pos('BP01'))
        self.assertNotEqual(altered.pos('BT01'), self.shop.pos('BT01'))
        with self.assertRaises(ValueError):
            Workshop(SOURCE, {'BP01': 0.2})


if __name__ == '__main__':
    unittest.main()
