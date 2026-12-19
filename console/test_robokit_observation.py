"""Fresh independent telemetry must identify precisely one controller operation."""
import base64
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from field.robokit_capabilities import validate_device
from field.robokit_devices import validate_recognition, validate_tag_page
from field.robokit_observation import confirm, read_observer, projection_bytes, check_region
from field.robokit_tcp import check_reply, unpack_body


def reading(**changes):
    r = dict(
        boot='0' * 24, vehicle='V1', device='d1', api=1901, sequence=7,
        generation=5, sample=31, applied_sample=30, battery=True, battery_sample=0.81, battery_updates=6,
        indicator=False, indicator_updates=0, indicator_output=None, shelf='', goods='',
        projection=[], trace='idle', frames=0, played=0, window=[],
    )
    return dict(r, **changes)


def unit(*rows):
    wire = SimpleNamespace(ports={1900: 19204}, call=Mock(side_effect=[dict(equipment_v1=r) for r in rows] + [{}]))
    return SimpleNamespace(wire=wire, row=dict(equipment_feedback=True, device='d1'), name='V1',
                           identify=Mock(), owned=Mock(return_value=True))


class EquipmentTest(unittest.TestCase):
    def test_config_is_typed_local_and_has_no_automatic_fallback(self):
        validate_device(dict(interfaces=['io'], equipment_feedback=True), True)
        for row in (
            dict(interfaces=[], equipment_feedback=True),
            dict(interfaces=['io'], equipment_feedback=1),
            dict(interfaces=['diagnostics', 'resources'], raw_index_reply=11675),
            dict(interfaces=['diagnostics', 'resources'], raw_index_reply=1000),
            dict(interfaces=['diagnostics', 'resources'], raw_index_reply=19301),
            dict(interfaces=['diagnostics', 'resources'], raw_index_reply=None),
            dict(interfaces=['recognition'], projection_reply=11676),
            dict(interfaces=['recognition'], recognition_reply=11676),
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                validate_device(row, True)
        for row in (
            dict(interfaces=['io'], equipment_feedback=True),
            dict(interfaces=['draft_recognition'], recognition_reply=11676),
            dict(interfaces=['recognition'], projection_reply=11672),
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                validate_device(row, False)
        check_reply((7, 11676, {}), 7, 1676, variants={1676: 11676})
        self.assertRaises(ValueError, check_reply, (7, 11675, {}), 7, 1676, variants={1676: 11676})
        self.assertRaises(ValueError, check_reply, (8, 11676, {}), 7, 1676, variants={1676: 11676})

    def test_messages_with_same_number_do_not_substitute_for_each_other(self):
        query = dict(type='getRecoFilesName', fileExtension='pcd')
        ok = dict(type=query['type'], filesName=['sample.pcd'])
        validate_recognition(query, ok)
        for r in (dict(ok, imageBase64='AQ=='), dict(ok, filesName=['sample.jpg']),
                  dict(ok, type='getImage'), dict(ok, filesName=[None]), {}):
            self.assertRaises(ValueError, validate_recognition, query, r)
        request = dict(type='setPoints', fileName='pallet/local.pallet')
        image = base64.b64encode(b'image').decode()
        self.assertEqual(projection_bytes(image, request), b'image')
        self.assertRaises(ValueError, projection_bytes, image, dict(request, type='getImage'))
        self.assertRaises(ValueError, projection_bytes, dict(request, imageBase64=image, results=''), request)
        self.assertRaises(ValueError, projection_bytes, dict(request, imageBase64='?'), request)

    def test_tag_map_shapes_and_header(self):
        point = dict(tagValue=7, className='3DTAG', x=0, y=1, z=0.2)
        shape = dict(header=dict(mapName='M'), tagPosList=[point])
        nested = json.dumps(json.dumps(shape)).encode()
        self.assertEqual(unpack_body(nested, 11665), shape)
        self.assertRaises(ValueError, unpack_body, nested, 11000)
        self.assertEqual(validate_tag_page(shape, 4, 1, 'M')['next'], 5)
        alt = dict(header=dict(map_name='M'), tag_pos_list=[dict(class_name='3DTAG', tag_value=7, x=0, y=1, z=2)])
        self.assertEqual(validate_tag_page(alt, 0, 1, 'M')['count'], 1)
        for other in (
            {}, dict(shape, header=None), dict(shape, header={'mapName': 'wrong'}),
            dict(shape, tag_pos_list=[]), dict(shape, tagPosList=[point, point]),
            dict(shape, tagPosList=[dict(point, x=False)]), dict(shape, tagPosList=[dict(point, tagValue=True)]),
            dict(shape, tagPosList=[dict(point, className='2DTAG')]),
        ):
            self.assertRaises(ValueError, validate_tag_page, other, 0, 1, 'M')

    def test_observation_requires_explicit_vehicle_identity_and_types(self):
        for changes in (
            dict(vehicle='V2'), dict(device='wrong'), dict(api=True), dict(sequence=7.0),
            dict(battery=1), dict(indicator='false'), dict(sample=1), dict(played=1),
            dict(boot=''), dict(window=['2','1']), dict(frames=1, first_frame=[True,0,0,0]),
        ):
            self.assertRaises(ValueError, read_observer, unit(reading(**changes)))
        u = unit(reading())
        u.row.clear()
        self.assertRaises(ValueError, read_observer, u)
        u.wire.call.assert_not_called()

    @patch('field.robokit_observation.time.sleep', return_value=None)
    def test_first_sample_during_stop_may_still_be_the_old_output(self, _):
        prior = reading(sample=31, battery_updates=2)
        transition = reading(api=1902, generation=6, sample=32, applied_sample=32,
                             battery=False, battery_sample=0.81, battery_updates=3)
        new = dict(transition, sample=33, battery_sample=None)
        u = unit(transition, new, dict(new, sample=34))
        proof = confirm(u, dict(op=1902, parameters={}, before=prior), 7, {})
        self.assertEqual((proof['first']['sample'], proof['after']['sample']), (33, 34))

    @patch('field.robokit_observation.time.sleep', return_value=None)
    def test_stale_restarted_or_nonadvancing_never_verify(self, _):
        before = reading(generation=4, sample=29, applied_sample=26, battery=False, battery_updates=4)
        first = reading()
        last = reading(sample=32, battery_updates=7)
        intent = dict(op=1901, parameters={}, before=before)
        for update in (
            dict(boot='1'*24), dict(generation=6), dict(api=1903), dict(sequence=8),
            dict(applied_sample=25), dict(battery_updates=6), dict(battery_sample=True), dict(indicator=True),
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                confirm(unit(first, dict(last, **update)), intent, 7, {})
        lost = unit(first, last)
        lost.owned.return_value = False
        self.assertRaises(ValueError, confirm, lost, intent, 7, {})
        self.assertEqual(confirm(unit(first, last), intent, 7, {})['via'], 1900)

    def test_missing_contour_is_not_evidence_of_removal(self):
        u = unit()
        for r in ({}, dict(goods_region={}), dict(goods_region=dict(name='', point=None)),
                  dict(goods_region=dict(name='remaining', point=[]))):
            u.wire.call = Mock(return_value=r)
            self.assertRaises(ValueError, check_region, u, '')
        u.wire.call = Mock(return_value=dict(goods_region=dict(name='', point=[])))
        self.assertEqual(check_region(u, '')['point'], [])
