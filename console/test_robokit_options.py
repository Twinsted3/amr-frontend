"""Operation-level tests that do not turn a real address into a local device."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from field.robokit_capabilities import capabilities
from field.robokit_contract import RPC
from field.robokit_devices import encode_device, firmware
from field.robokit_site import configuration, same_map
from sim.robokit_wire import CHANNELS


class OptionsTest(unittest.TestCase):
    def test_cargo_confirmation_is_after_the_matching_detector_reply(self):
        from unittest.mock import Mock, patch
        from field.robokit_cargo import CargoOperations

        sample = dict(fork_pressure_actual=250, fork_auto_flag=True, fork_height=0.22)
        task = dict(id='handover', kind='transport', leg=0, phases=['pickup'], goals=['P'],
                    spec={}, exchange={'tag': 1001}, grant='g', segments=[{'task_id': 'pickup'}])
        unit = SimpleNamespace(name='V1', caps=SimpleNamespace(capacity=1000, height=lambda h: True))
        replies = [sample, {'rfids': [1001]}]
        service = CargoOperations()
        timer = Mock()
        timer.perf_counter_ns.return_value = 100

        def observation(*args):
            self.assertNotIn('custody', task)
            timer.perf_counter_ns.return_value = 300
            return 123

        with patch('field.robokit_cargo.time', timer):
            unit.wire = Mock()
            unit.wire.call.side_effect = replies
            service.bin_state = Mock(side_effect=ValueError('pending'))
            with self.assertRaisesRegex(ValueError, 'pending'):
                service.cargo_after(task, unit, dict(fork=sample))
            self.assertNotIn('_cargo_record', task)
            self.assertNotIn('custody', task)
            unit.wire.call.side_effect = replies
            service.bin_state = Mock(side_effect=observation)
            service.cargo_after(task, unit, dict(fork=sample))
            service.bin_state.assert_called_once_with(unit, 'P', False)
        for record in (task['_cargo_record'], task['custody']):
            self.assertEqual((record['at_ns'], record['verified_ns'], record['detection']), (100, 300, 123))

    def test_projection_points_preserve_only_numeric_decimal_coordinates(self):
        template = dict(fileName='pallet/local.pallet', type='setPoints')
        last = [dict(x=2, y='0'), dict(x=2, y=2)]
        for x, text in ((0, '0'), (-0.125, '-0.125'), (' .5 ', '.5'), ('1e-2', '1e-2'), ('+1.', '+1.')):
            with self.subTest(x=x):
                params = dict(template, points=[dict(x=x, y='1')] + last)
                payload, attachment = encode_device(1675, params, None, None)
                self.assertIsNone(attachment)
                self.assertEqual(payload['points'], [
                    dict(x=text, y='1'), dict(x='2', y='0'), dict(x='2', y='2'),
                ])
                self.assertEqual(params['points'][0]['x'], x)
        self.assertRaises(ValueError, encode_device, 1675, template, None, None)
        bad = [None, [], ['x', 'y'], 'xy', {}, {'x': 1, 'y': 2, 'z': 3}]
        for value in (True, False, None, {}, [], 'True', '0_1', '１', '1e999', '1e-2000', 'NaN',
                      10**360, -1_000_000_001, '1000000000.0000001', '1e-999999999999999999999999'):
            bad.extend([dict(x=value, y=1), dict(x=1, y=value)])
        for point in bad:
            with self.subTest(point=point), self.assertRaises(ValueError):
                encode_device(1675, dict(template, points=last + [point]), None, None)
        self.assertRaises(ValueError, encode_device, 1675, dict(template, type='getImage', points=last), None, None)

    def test_register_addresses_and_peripheral_batch_identifiers(self):
        for addresses in ([110, 199], ['110', '199'], [111, '122']):
            data = {'4x': addresses}
            self.assertEqual(encode_device(1071, data, None, None), (data, None))
        for address in ('0110', '１１０', ' 110', '1_10', '+110', 109, 200, 110.0, True):
            with self.subTest(address=address):
                self.assertRaises(ValueError, encode_device, 1071, {'4x': [address]}, None, None)
                self.assertRaises(ValueError, encode_device, 6086, {'4x': {str(address): 1}}, None, None)
        output = dict(peripheral_data=[dict(id=0, data=0), dict(id=15, data=65535)])
        self.assertEqual(encode_device(6049, output, None, None), (output, None))
        for second in (dict(id=1, data=0), dict(id=1, data=1), ['id', 'data'], None, {}):
            with self.subTest(second=second), self.assertRaises(ValueError):
                encode_device(6049, dict(peripheral_data=[dict(id=1, data=0), second]), None, None)

    def test_output_feedback_rejects_ambiguous_or_mistyped_evidence(self):
        from field.robokit_devices import expected_feedback
        from unittest.mock import Mock

        item = dict(id=1, status=True)
        virtual = dict(item, valid=True, source='virtual')
        cases = [
            (6001, item, 1013, {'DO': [item]}, [
                {'DO': [None]}, {'DO': [dict(item, id=True)]},
                {'DO': [dict(item, status=False), item]}, {'DO': [dict(item, status=1)]},
            ]),
            (6002, [item], 1013, {'DO': [item]}, [{'DO': [dict(item, id=1.0)]}, {}]),
            (6020, item, 1013, {'DI': [virtual]}, [
                {'DI': [dict(virtual, id=True)]}, {'DI': [dict(virtual, valid=False)]},
                {'DI': [dict(virtual, source='normal')]}, {'DI': [virtual, virtual]},
            ]),
            (6086, {'4x': {'110': 1}}, 1071, {'4x': {'110': 1}}, [
                {'4x': {'110': True}}, {'4x': {'110': 1.0}}, {'4x': []}, {}, {'4x': {'111': 1}},
            ]),
            (6049, dict(id=0, data=0), 1100, {'peripheral_data': [0]}, [
                {'peripheral_data': []}, {'peripheral_data': [False]}, {'peripheral_data': None}, {},
            ]),
            (6900, {'signal': {'gate': [True, {'event': 2}]}}, 1900,
             {'signal': {'gate': [True, {'event': 2}]}}, [{'signal': {'gate': [1, {'event': 2}]}}]),
            (4151, {'motor_name': 'drive'}, 1040, {'motor_info': [{'motor_name': 'drive', 'error_code': 0}]}, [
                {'motor_info': [{'motor_name': 'other', 'error_code': 0}]},
                {'motor_info': [{'motor_name': 'drive', 'error_code': 0, 'err': True}]},
                {'motor_info': [{'motor_name': 'drive', 'error_code': False}]},
                {'motor_info': [None]},
            ]),
            (6000, dict(name='a', loop=True), 1850, dict(status=1, sound_name='a', loop=True), [
                dict(status=True, sound_name='a'), dict(status=1, sound_name='other'),
                dict(status=1, sound_name='a', loop=False),
            ]),
        ]
        for op, params, read, good, mismatches in cases:
            for expected, rows in ((True, [good]), (False, mismatches)):
                for reply in rows:
                    with self.subTest(op=op, reply=reply):
                        query = Mock(return_value=reply)
                        unit = SimpleNamespace(wire=SimpleNamespace(call=query))
                        confirmed, _ = expected_feedback(op, params, unit)
                        self.assertIs(confirmed, expected)
                        self.assertEqual(query.call_count, 1)
                        self.assertEqual(query.call_args.args[0], read)

    def test_bin_reports_require_an_unambiguous_fresh_observation(self):
        from field.robokit_devices import expected_feedback
        from unittest.mock import Mock

        sample = dict(binId='BIN-P', status=0, filled=True)
        matches = dict(header=dict(seq=1), bins=[sample])
        for reply in (matches, dict(matches, header=dict(seq=True)), dict(matches, header=[]),
                      dict(matches, bins=[sample, sample]), dict(matches, bins=[None]),
                      dict(matches, bins=[dict(sample, status=False)]), dict(matches, bins=[dict(sample, status=1)]),
                      dict(matches, bins=[dict(sample, filled=1)]), dict(matches, bins=[dict(sample, binId='')])):
            with self.subTest(reply=reply):
                call = Mock(return_value=reply)
                unit = SimpleNamespace(wire=SimpleNamespace(call=call))
                confirmed, _ = expected_feedback(6901, dict(seq=1), unit)
                self.assertIs(confirmed, reply is matches)
                call.assert_called_once_with(1803)

    def test_handover_rejects_incomplete_or_ambiguous_bin_reports(self):
        from unittest.mock import Mock, patch
        from field.robokit_cargo import CargoOperations

        station = dict(point_name='P', instance_name='BIN-P')
        location = dict(stations={'P': dict(bin_locations=[station])})
        row = dict(binId='BIN-P', filled=True, status=0)
        sample = dict(header=dict(seq=100), bins=[row])
        for bad in (
            {}, dict(stations=[]), dict(stations={'P': None}),
            dict(stations={'P': dict(bin_locations=[None])}),
            dict(stations={'P': dict(bin_locations=[dict(station, instance_name='')])}),
            dict(stations={'P': dict(bin_locations=[station, station])}),
        ):
            with self.subTest(location=bad):
                client = Mock()
                client.wire.call.return_value = bad
                self.assertRaises(ValueError, CargoOperations.bin_state, None, client, 'P', True)
                client.wire.call.assert_called_once_with(1310, {'stations': ['P']})
        with patch('field.robokit_cargo.time.perf_counter_ns', return_value=100000):
            for result in (
                sample, {}, dict(sample, header=None), dict(sample, header=[]),
                dict(sample, header=dict(seq=99)), dict(sample, header=dict(seq=100.0)),
                dict(sample, bins=[None]), dict(sample, bins=[row, row]),
                dict(sample, bins=[dict(row, filled=1)]), dict(sample, bins=[dict(row, status=False)]),
                dict(sample, bins=[dict(row, status=1)]), dict(sample, bins=[dict(row, binId='BIN-X')]),
            ):
                with self.subTest(reply=result):
                    client = Mock()
                    client.wire.call.side_effect = [location, {}, result]
                    if result is sample:
                        self.assertEqual(CargoOperations.bin_state(None, client, 'P', True), 100)
                    else:
                        self.assertRaises(ValueError, CargoOperations.bin_state, None, client, 'P', True)
                    self.assertEqual([call.args[0] for call in client.wire.call.call_args_list], [1310, 6901, 1803])

    def test_camera_read_has_three_distinct_parameter_shapes(self):
        for params in (
            dict(type='2D_image'),
            dict(type='2D_recognition', tag='pallet/local.pallet'),
            dict(type='recognize_all', tag='chargerspot/fork.chargerspot'),
            dict(type='recognize_all', tag='shelf/standard.shelf'),
        ):
            self.assertEqual(encode_device(1668, params, None, None), (params, None))
            self.assertRaises(ValueError, encode_device, 1668, params, 'AQ==', None)
        for params in (
            {}, dict(type='2D_image', tag='pallet/local.pallet'), dict(type='2D_image', path='X'),
            dict(type='2D_recognition'), dict(type='recognize_all', tag=''),
            dict(type='recognize_all', tag='../outside'), dict(type='recognize_all', tag=['a']),
            dict(type='recognize_all', tag='shelf/unlisted.shelf'), dict(type=[]),
        ):
            self.assertRaises(ValueError, encode_device, 1668, params, None, None)
        self.assertEqual(encode_device(1509, {}, None, None), (None, None))
        self.assertRaises(ValueError, encode_device, 1509, dict(calib_type=1), None, None)

    def test_inventory_and_image_do_not_supply_actuation_evidence(self):
        from unittest.mock import Mock
        from field.robokit_devices import DeviceOperations

        query = Mock()
        unit = SimpleNamespace(wire=SimpleNamespace(call=query, exchange=(1509, 7, 1),
                                                   ports={1509: 19204, 1668: 19204}, writable=False))
        read = DeviceOperations().device
        sample = dict(calib_type=1, device_name='laser', is_calibrated=False, available=True)
        for value in (dict(calib_list=[]), dict(calib_list=[sample]), dict(calib_list=[{'device_name': 'scan'}])):
            query.return_value = value
            response = read(unit, dict(action='calibration_devices'))
            self.assertEqual(response['result'], value)
            self.assertNotIn('confirmed', response)
        for malformed in (
            {}, dict(calib_list=None), dict(calib_list=['a']), dict(calib_list=[{}]),
            dict(calib_list=[dict(sample, is_calibrated=0)]), dict(calib_list=[dict(sample, is_auto=1)]),
            dict(calib_list=[dict(sample, calib_type=True)]), dict(calib_list=[dict(sample, available='true')]),
            dict(calib_list=[dict(sample, priority_type='0')]), dict(calib_list=[dict(sample, device_name=7)]),
        ):
            query.return_value = malformed
            self.assertRaises(ValueError, read, unit, dict(action='calibration_devices'))
        for bad in (b'', b'{}', b' {"err_msg":"unsupported"}', {'ret_code': 0}, [], 'img'):
            query.return_value = bad
            self.assertRaises(ValueError, read, unit, dict(action='camera_image', parameters={'type': '2D_image'}))

    def test_relay_feedback_requires_boolean_readback_and_matching_fresh_push(self):
        from unittest.mock import Mock
        from field.robokit_devices import expected_feedback

        for target in (True, False):
            for active, push, expected in [
                ({}, dict(electric=target), None),
                (dict(electric=target), {}, True),
                (dict(electric=target), dict(electric=target), True),
                (dict(electric=not target), dict(electric=target), False),
                (dict(electric=target), dict(electric=not target), False),
                (dict(electric=int(target)), {}, False),
                (dict(electric=target), dict(electric=int(target)), False),
                (dict(electric=None), {}, False),
                (dict(electric=str(target)), {}, False),
            ]:
                with self.subTest(target=target, active=active, push=push):
                    query = Mock(side_effect=lambda code: {1012: active, 1060: 'local'}[code])
                    unit = SimpleNamespace(
                        wire=SimpleNamespace(call=query),
                        identify=Mock(),
                        owned=lambda lock: lock == 'local',
                        observe=Mock(side_effect=[
                            dict(create_on='before', electric=not target, current_lock='local'),
                            dict(create_on='after', current_lock='local', **push),
                        ]),
                    )
                    confirmed, proof = expected_feedback(6003, dict(status=target), unit)
                    self.assertIs(confirmed, expected)
                    self.assertIs(proof['reported'], 'electric' in active)
                    self.assertEqual(proof['api'], 1012)
                    self.assertEqual(sum(c.args == (1012,) for c in query.call_args_list), 1)
                    if expected:
                        unit.identify.assert_called_once_with()
                        self.assertEqual(unit.observe.call_count, 2)

    def test_relay_old_sample_or_lost_ownership_is_not_confirmation(self):
        from unittest.mock import Mock, patch
        from field.robokit_devices import expected_feedback

        for fresh, owner in [(False, 'local'), (True, 'other')]:
            sample = dict(create_on='before', electric=True, current_lock='local')
            unit = SimpleNamespace(
                wire=SimpleNamespace(call=lambda code: {1012: dict(electric=True), 1060: 'local'}[code]),
                identify=Mock(),
                owned=lambda lock: lock == 'local',
                observe=Mock(side_effect=[sample, dict(sample, create_on='after', current_lock=owner) if fresh else sample]),
            )
            with patch('field.robokit_devices.time.monotonic', side_effect=[0, 0, 3]), patch(
                'field.robokit_devices.time.sleep'
            ):
                confirmed, proof = expected_feedback(6003, dict(status=True), unit)
                self.assertIsNot(confirmed, True)
                self.assertIn('reason', proof)

    def test_general_relay_is_not_an_emergency_or_charging_relay(self):
        from sim.robokit_controller import Controller

        peer = Controller(1, 2, 1.0)
        self.assertNotIn('electric', peer.status()[1012])
        peer.relay_feedback = 'reported'
        for target in (True, False):
            peer.equipment.write(peer, 6003, dict(status=target))
            self.assertIs(peer.status()[1012]['electric'], target)
            self.assertIs(peer.push()['electric'], target)
            self.assertNotIn('electric', peer.emergency)
            self.assertFalse(any(peer.emergency.values()))
            self.assertFalse(peer.charging)
            self.assertFalse(peer.attached)
        peer.unsupported.add(6003)
        self.assertNotIn('electric', peer.status()[1012])
        self.assertNotIn('electric', peer.push())

    def test_shape_profiles_require_exclusive_current_loopback_evidence(self):
        from field.robokit_devices import require_shape_profile

        goods = dict(name='loopback.4356.goods', active=True)
        shelf = dict(name='loopback.4356.shelf', active=True)
        for target, feature in [('goods', goods), ('shelf', shelf)]:
            require_shape_profile(target, [feature])
            require_shape_profile(target, [dict(name='other', active=True), feature])
        for target, claims in [
            ('other', [dict(name='loopback.4356.other', active=True)]),
            ('goods', None),
            ('goods', {}),
            ('goods', []),
            ('goods', ['loopback.4356.goods']),
            ('goods', [shelf]),
            ('shelf', [goods]),
            ('goods', [goods, shelf]),
            ('goods', [goods, goods]),
            ('goods', [goods, dict(shelf, active=False)]),
            ('goods', [goods, dict(shelf, name='LOOPBACK.4356.SHELF')]),
            ('goods', [dict(goods, active=1)]),
            ('goods', [dict(goods, active=False)]),
            ('goods', [dict(goods, expiry_date='2099-01-01')]),
            ('goods', [dict(name=goods['name'])]),
            ('goods', [dict(name='other', active=True)]),
        ]:
            with self.subTest(target=target, claims=claims), self.assertRaisesRegex(ValueError, '4356'):
                require_shape_profile(target, claims)

    def test_shape_write_rechecks_identity_after_guard_before_ticket(self):
        from unittest.mock import Mock
        from field.robokit_devices import DeviceOperations

        service = SimpleNamespace(
            writable=True, mid=2, revision=1, pending=None, scan=None, fork_request=None,
            device_intent=None, fence=Mock(), cfg={'mode': 'loopback'},
        )
        device = SimpleNamespace(
            name='V1', row=dict(shape_target='shelf'), caps=SimpleNamespace(enabled={'maintenance'}),
            wire=SimpleNamespace(ports={4356}, writable=True, call=Mock()),
            info=dict(features=[dict(name='loopback.4356.shelf', active=True)]),
        )

        def guard(**kwargs):
            device.info = dict(features=[dict(name='loopback.4356.goods', active=True)])
            return {}

        device.guard = guard
        request = dict(
            action='clear_shape', parameters=dict(object='shelf'), confirm=True,
            ticket='shape-before', map_id=2, revision=1,
        )
        with self.assertRaisesRegex(ValueError, '4356'):
            DeviceOperations.device(service, device, request)
        service.fence.assert_called_once_with()
        device.wire.call.assert_not_called()

    def test_calibration_status_selection_preserves_source_and_is_never_a_permit(self):
        from field.robokit_devices import calibration_status

        old = dict(status=2, desc='laser1')
        new = dict(status=3, desc='laser2')
        both = dict(calib_status=old, calib2_status=new)
        self.assertEqual(calibration_status(1510, both), dict(field='calib_status', **old))
        self.assertEqual(calibration_status(1023, both), dict(field='calib2_status', **new))
        self.assertEqual(calibration_status(1023, dict(calib_status=old))['status'], 2)
        self.assertEqual(both['calib_status'], old)
        for bad in (None, {}, {'status': True}, {'status': '0'}, {'status': 0, 'desc': 2}):
            self.assertRaises(ValueError, calibration_status, 1023, dict(calib_status=old, calib2_status=bad))
            self.assertRaises(ValueError, calibration_status, 1510, dict(calib_status=bad))
        for bad in (-1, 4):
            self.assertRaises(ValueError, calibration_status, 1510, dict(calib_status={'status': bad}))
        self.assertRaises(ValueError, calibration_status, 1510, dict(calib2_status=new))
        for op in (1023, 1510):
            self.assertEqual(encode_device(op, {}, None, None), (None, None))
            self.assertRaises(ValueError, encode_device, op, {'start': True}, None, None)

    def test_separate_protocol_registers(self):
        # Completeness only. The protocol trial also checks actual accepted byte streams.
        entries = {op: (port, response) for port, table in CHANNELS.items() for op, response in table.items()}
        self.assertEqual(entries, {op: (spec.channel, spec.reply) for op, spec in RPC.items()})
        self.assertEqual(len(set(r.name for r in RPC.values())), len(RPC))
        for blocked in (4130, 4451, 4140, 4200, 6201, 4400):
            self.assertNotIn(blocked, RPC)

    def test_real_profile_cannot_elevate(self):
        row = dict(id='unit', device='serial', model='fixture', host='192.0.2.5', base=19204, version=2)
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'read-only.json'

            def parse(r):
                file.write_text(
                    json.dumps(dict(mode='field', warehouse='TEST', vehicles=[r])), encoding='utf8'
                )
                return configuration(file)

            profile = capabilities(parse(row)['vehicles'][0], 'field')
            self.assertEqual(profile.enabled, frozenset())
            for extra in [
                dict(features=['multi']),
                dict(interfaces=['signals']),
                dict(interfaces=['routes']),
                dict(interfaces=['robot_calibration']),
                dict(interfaces=['calibration_inventory']),
                dict(interfaces=['camera_images']),
                dict(interfaces=['draft_shape'], shape_target='shelf'),
                dict(push_id=9301),
                dict(max_height=9.5),
                dict(capacity_kg=True),
                dict(reach_limit_m=0.2),
                dict(host='127.0.0.1'),
            ]:
                with self.assertRaises(ValueError):
                    parse(dict(row, **extra))
            with self.assertRaises(ValueError):
                capabilities(dict(row, base=24004), 'loopback')

    def test_reach_requires_explicit_profile_and_consistent_feedback(self):
        from field.robokit_forks import verify_reach, fork_attributes

        base = dict(id='V1', device='sim', model='test', host='127.0.0.1', base=25004, version=2)
        for limit in (True, None, 0, 1, float('inf'), -0.1, 0.009):
            with self.assertRaises(ValueError):
                capabilities(dict(base, reach_limit_m=limit), 'loopback')
        with self.assertRaises(ValueError):
            capabilities(dict(base, reach_limit_m=0.12, features=['chain_options']), 'loopback')
        fixed = capabilities(base, 'loopback')
        movable = capabilities(dict(base, reach_limit_m=0.16), 'loopback')
        verify_reach(fixed, {})
        operational = dict(forward_val=0.15, forward_in_place=True)
        verify_reach(movable, operational, 0.15)
        for bad in (
            {},
            dict(operational, forward_in_place=1),
            dict(operational, forward_in_place=False),
            dict(operational, forward_val=True),
            dict(operational, forward_val=0.1),
        ):
            with self.assertRaises(ValueError):
                verify_reach(movable, bad, 0.15)
        with self.assertRaises(ValueError):
            verify_reach(fixed, operational)
        with self.assertRaises(ValueError):
            fork_attributes(dict(operation='ForkForward', fork_dist=True))

    def test_firmware_and_resource_boundaries(self):
        self.assertEqual(firmware('v3.4.7.1002'), (3, 4, 7, 1002))
        self.assertLess(firmware('3.4.7.9'), firmware('3.4.7.1002'))
        u = SimpleNamespace(row={'shape_target': 'shelf'})
        for op, message, raw in [
            (1799, dict(file_path='../maps/a.smap'), 'YXNk'),
            (1799, dict(file_path='maps/a.py'), 'YXNk'),
            (1799, dict(file_path='maps/a.smap', type='app'), 'YXNk'),
            (1800, dict(file_path='C:/app/secret'), None),
            (6002, [dict(id=0, status=True), dict(id=0, status=False)], None),
            (6001, dict(id=True, status=True), None),
            (6049, dict(id=16, data=1), None),
            (6086, {'4x': {'111': -1}}, None),
            (4356, dict(object='goods'), None),
            (4091, dict(interval=100, included_fields=['x']), None),
            (9300, dict(interval=100, excluded_fields=['fork']), None),
            (3106, dict(name='go'), None),
        ]:
            with self.subTest(op=op), self.assertRaises(ValueError):
                encode_device(op, message, raw, u)
        self.assertEqual(encode_device(4356, dict(object='shelf'), None, u), (None, None))

    def test_immutable_map_comparison(self):
        points = [dict(instanceName='P', x=0.0), dict(instanceName='Q', x=1.0)]
        doc = dict(advancedPointList=points, unknown=dict(extension=[1, 2, 3]))
        self.assertTrue(same_map(doc, dict(doc, advancedPointList=points[::-1])))
        self.assertFalse(same_map(doc, dict(doc, advancedPointList=[points[0]] * 2)))
        self.assertFalse(same_map(doc, dict(doc, unknown=dict(extension=[3, 2, 1]))))
        self.assertFalse(same_map(doc, dict(doc, advancedPointList=[dict(points[0], x=False), points[1]])))
        self.assertFalse(same_map(doc, dict(doc, unknown={})))
