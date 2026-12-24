"""Wire contracts from independently written examples, not field captures."""
import errno
import json
import random
import socket
import struct
import threading
import time
import unittest
import zlib

from field.robokit_contract import RPC, GROUPS
from field.robokit_tcp import Connection, Rejected, check_reply, frame, receive
from sim.robokit_controller import Station


class ControllerTraceTests(unittest.TestCase):
    def test_transient_peer_maps_are_independent_across_upload_read_and_removal(self):
        from sim.robokit_controller import CompactMaps, Controller

        a, b = Controller(1, 2, 1.0), Controller(2, 2, 1.0)
        a.maps, b.maps = CompactMaps(), CompactMaps()
        doc = dict(
            header=dict(mapName='store', version='1.0.6'),
            advancedPointList=[dict(instanceName='A', pos=dict(x=1.5, y=-2), className='LocationMark')],
            advancedCurveList=[],
            extension=[None, True, {'site': '甲区'}],
        )
        a.maps['store'] = doc
        b.maps.update({'store': dict(doc, extension=['乙区'])})
        a.load_map('store')
        b.load_map('store')
        self.assertEqual(a.points, b.points)
        self.assertNotEqual(a.maps['store'], b.maps['store'])
        actual = a.maps.get('store')
        self.assertEqual(actual, doc)
        doc['advancedPointList'].clear()
        actual['extension'][2]['site'] = 'changed'
        self.assertEqual(a.maps['store']['extension'][2]['site'], '甲区')
        a.load_map('store')
        self.assertEqual(a.points, {'A': (1.5, -2)})
        with self.assertRaises(ValueError):
            a.maps['store'] = {'invalid': float('nan')}
        self.assertEqual(len(a.maps), 1)
        self.assertEqual(a.maps.pop('store')['header']['mapName'], 'store')
        self.assertIsNone(a.maps.get('store'))
        self.assertEqual(list(b.maps), ['store'])
        self.assertEqual(b.maps['store']['extension'], ['乙区'])

    @staticmethod
    def stream():
        from io import StringIO
        from types import SimpleNamespace
        from sim.robokit_wire import Handler

        handler = Handler.__new__(Handler)
        peer = SimpleNamespace(identity={'vehicle_id': 'V1'}, trace_output=StringIO())
        handler.server = SimpleNamespace(peer=peer, channel=19204, version=2)
        handler.client_address = ('127.0.0.1', 48123)
        return handler, peer.trace_output

    def test_response_trace_brackets_successful_write(self):
        import base64
        from unittest.mock import Mock, patch

        handler, log = self.stream()
        with patch('sim.robokit_wire.time.perf_counter_ns', side_effect=[100, 130, 280]):
            handler.wfile = Mock()
            handler.wfile.write.side_effect = lambda data: self.assertEqual(time.perf_counter_ns(), 130)
            handler.send(128, 11061, {'ret_code': 40000}, request=1061)
        row = json.loads(log.getvalue())
        self.assertEqual((row['tx_begin_ns'], row['time_ns']), (100, 280))
        self.assertEqual(base64.b64decode(row['frame']), handler.wfile.write.call_args.args[0])
        self.assertEqual((row['client'], row['port'], row['direction']), (48123, 19204, 'tx'))

    def test_failed_response_write_never_yields_a_transmit_record(self):
        from unittest.mock import Mock

        handler, log = self.stream()
        handler.wfile = Mock()
        handler.wfile.write.side_effect = BrokenPipeError()
        with self.assertRaises(BrokenPipeError):
            handler.send(128, 11061, {'ret_code': 40000}, request=1061)
        self.assertEqual(log.getvalue(), '')
        handler.trace('rx', b'request')
        self.assertNotIn('tx_begin_ns', json.loads(log.getvalue()))


class WireRig(unittest.TestCase):
    def connect(self, *, version=2, write=True, groups=GROUPS, push_id=19301):
        for attempt in range(15):
            self.base = random.randrange(20000, 32000)
            try:
                station = Station(self.base, version=version, speed=10)
                break
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, 10048) or attempt == 14:
                    raise
        self.addCleanup(station.close)
        self.peer = station.peer
        self.peer.push_id = push_id
        self.wire = Connection(
            lambda p: ('127.0.0.1', self.base + p - 19204),
            version,
            write,
            commissioned=True,
            groups=groups,
            push_id=push_id,
        )
        self.addCleanup(self.wire.close)
        self.assertTrue(self.wire.wait_sample(0, time.monotonic() + 3))
        return self.wire.call


class ChannelTests(WireRig):
    def test_route_query_does_not_rewrite_a_snapshot_but_both_switches_are_durable(self):
        import tempfile
        from unittest.mock import patch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        call = self.connect()
        with self.peer.lock:
            self.peer.restore(tmp.name, False)
            self.peer.edge_names[('a', 'b')] = 'a-b'
        call(4005, dict(nick_name='verified-owner'))
        path = self.peer.state_file
        expected = path.read_bytes()
        with patch.object(self.peer, 'checkpoint', wraps=self.peer.checkpoint) as save:
            self.assertEqual(call(3059, ['getDisablePath']), 'No disabled path.')
            self.assertEqual(path.read_bytes(), expected)
            save.assert_not_called()
            self.assertEqual(call(3059, {'disablePath': {'id':'a-b'}}), 'True')
            save.assert_called_once_with(True)
            closed = path.read_bytes()
            self.assertEqual(json.loads(closed)['disabled'], ['a-b'])
            save.reset_mock()
            self.assertEqual(call(3059, ['getDisablePath']), ['a-b'])
            self.assertEqual(path.read_bytes(), closed)
            save.assert_not_called()
            self.assertEqual(call(3059, {'enablePath': {'id':'a-b'}}), 'True')
            self.assertEqual(json.loads(path.read_bytes())['disabled'], [])
            save.assert_called_once_with(True)
            self.assertEqual(call(3059, ['getDisablePath']), 'No disabled path.')
            save.assert_called_once_with(True)

    def test_camera_and_sensor_inventory_are_explicit_read_only_features(self):
        call = self.connect(write=False, groups={'calibration_inventory', 'camera_images'})
        self.assertRaises(ValueError, call, 1510)
        self.assertRaises(ValueError, call, 1675)
        rows = call(1509)['calib_list']
        self.assertEqual({item['is_calibrated'] for item in rows}, {True, False})
        self.assertRaises(Rejected, call, 1509, {'set': True})
        images = [
            call(1668, dict(type='2D_image')),
            call(1668, dict(type='2D_recognition', tag='pallet/local.pallet'), compression=1),
            call(1668, dict(type='recognize_all', tag='chargerspot/fork.chargerspot'), compression=2),
        ]
        self.assertEqual(len(set(images)), 3)
        self.assertTrue(all(data.startswith(b'\x89PNG\r\n\x1a\n') for data in images))
        for bad in ({}, {'type': '2D_image', 'tag': 'extra'}, {'type': '2D_recognition'},
                    {'type': 'recognize_all', 'tag': '../file'}):
            with self.assertRaises(Rejected) as denied:
                call(1668, bad)
            self.assertIn('40003', str(denied.exception))
        for op in (1509, 1668):
            self.peer.unsupported.add(op)
            self.assertRaises(Rejected, call, op, None if op == 1509 else dict(type='2D_image'))
        self.assertFalse(self.peer.calls[6110])
        self.assertFalse(self.peer.calls[1675])
        self.assertFalse(self.peer.owner)

    def test_camera_and_inventory_header_examples(self):
        self.connect(write=False, groups={'robot_calibration', 'recognition'})
        self.assertRaises(ValueError, self.wire.call, 1509)
        self.assertRaises(ValueError, self.wire.call, 1668, dict(type='2D_image'))
        with socket.create_connection(('127.0.0.1', self.base), 1) as sock:
            # Pages 52 and 57, port 19204. Use literal requests and a separate reply parser.
            def read(n):
                data = bytearray()
                while len(data) < n:
                    chunk = sock.recv(n - len(data))
                    self.assertTrue(chunk)
                    data.extend(chunk)
                return bytes(data)

            def transact(packet, seq, expected):
                sock.sendall(packet)
                header = read(16)
                self.assertEqual(header[:4], b'\x5a\x02' + seq.to_bytes(2, 'big'))
                self.assertEqual(int.from_bytes(header[8:10], 'big'), expected)
                return read(int.from_bytes(header[4:8], 'big'))

            info = transact(bytes.fromhex('5A0212340000000005E5000000000000'), 0x1234, 11509)
            self.assertTrue(json.loads(info)['calib_list'])
            bare = bytes.fromhex('5A021235000000130684000000000000') + b'{"type":"2D_image"}'
            image = transact(bare, 0x1235, 11668)
            self.assertTrue(image.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertRaises(ValueError, check_reply, (11, 11510, {}), 11, 1509)
        self.assertRaises(ValueError, check_reply, (11, 11675, b'image'), 11, 1668)
        self.assertRaises(Rejected, check_reply, (11, 11668, {'ret_code': 40003}), 11, 1668)
        for value in (b'', b' ', b'{}', b' {"err_msg": "unsupported"}', {'ret_code': 0}, {'create_on': 'now'}):
            self.assertRaises(ValueError, check_reply, (11, 11668, value), 11, 1668)

    def test_robot_calibration_is_a_distinct_empty_read_on_status_port(self):
        call = self.connect(write=False, groups={'robot_calibration'})
        self.assertEqual(call(1510)['calib_status'], {'status': 0, 'desc': ''})
        self.assertRaises(ValueError, call, 1023)
        self.assertRaises(ValueError, check_reply, (19, 11023, {}), 19, 1510)
        # Page 53, sequence 0x1234, empty 1510 payload. No server encoder here.
        with socket.create_connection(('127.0.0.1', self.base), 1) as sock:
            sock.sendall(bytes.fromhex('5A0212340000000005E6000000000000'))
            seq, op, status = receive(sock, threading.Event(), time.monotonic() + 1, 2)
            self.assertEqual((seq, op), (0x1234, 11510))
            self.assertEqual(status['calib_status'], {'status': 0, 'desc': ''})
            sock.sendall(bytes.fromhex('5A0212350000000205E60000000000007B7D'))
            self.assertEqual(
                receive(sock, threading.Event(), time.monotonic() + 1, 2),
                (0x1235, 11510, {'ret_code': 40002}),
            )
        self.peer.unsupported.add(1510)
        self.assertRaises(Rejected, call, 1510)
        self.assertFalse(self.peer.calls[1023])

    def test_unsolicited_duplicate_reply_is_not_a_future_permission(self):
        self.connect()

        class Extra:
            closed = False

            def settimeout(self, n):
                pass

            def sendall(self, data):
                self.seq = int.from_bytes(data[2:4], 'big')

            def recv(self, size):
                return b''.join(
                    struct.pack('!BBHIH6s', 90, 2, seq, 2, 11000, bytes(6)) + b'{}'
                    for seq in (self.seq, self.seq + 1)
                )

            def close(self):
                self.closed = True

        channel = Extra()
        self.wire.sockets[19204] = channel
        with self.assertRaisesRegex(ValueError, '额外响应'):
            self.wire.call(1000)
        self.assertTrue(channel.closed)
        self.assertNotIn(19204, self.wire.sockets)
        self.assertEqual(self.wire.call(1000)['id'], 'DEV-1')

    def test_buffered_reader_split_coalesced_push_and_no_cross_socket_state(self):
        class Chunks:
            def __init__(self, data):
                self.chunks = list(data)

            def settimeout(self, seconds):
                assert 0 < seconds <= 0.5

            def recv(self, n):
                if not self.chunks:
                    return b''
                data = self.chunks.pop(0)
                if len(data) > n:
                    self.chunks.insert(0, data[n:])
                return data[:n]

        x = bytes.fromhex('5a020001000000024b65000000000000') + b'{}'
        y = bytes.fromhex('5a020002000000084b65000000000000') + b'{"vx":0}'
        for chunks in ([x + y], [x[:8], x[8:] + y], [x + y[:7], y[7:]], [x[:17], x[17:], y]):
            stream = Chunks(chunks)
            pending = bytearray()
            for expected in ((1, 19301, {}), (2, 19301, {'vx': 0})):
                self.assertEqual(
                    receive(stream, threading.Event(), time.monotonic() + 0.5, 2, buffer=pending), expected
                )
            self.assertEqual(pending, b'')
        for raw in (x[:13], x[:-1]):
            with self.assertRaises(ConnectionError):
                receive(Chunks([raw]), threading.Event(), time.monotonic() + 0.5, 2, buffer=bytearray())
        with self.assertRaises(TimeoutError):
            receive(Chunks([x]), threading.Event(), time.monotonic() - 0.01, 2, buffer=bytearray(y))

    def test_explicit_responses_and_ambiguous_number(self):
        self.assertEqual(RPC[1676].reply, 11675)
        with self.assertRaises(ValueError):
            check_reply((7, 11676, {}), 7, 1676)
        self.assertEqual(check_reply((7, 11675, {}), 7, 1676), {})
        self.assertRaises(ValueError, check_reply, (1, 11000, {'ret_code': False}), 1, 1000)
        self.assertRaises(ValueError, check_reply, (1, 11000, {'err_msg': 'fault'}), 1, 1000)

    def test_routing_bytes_and_ascii(self):
        data = frame(2, 37, 1799, {'type': 'users', 'file_path': 'bins/a'}, binary=b'\xff\x00')
        meta = b'{"type":"users","file_path":"bins/a"}'
        self.assertEqual(data[:4], b'\x5a\x02\x00\x25')
        self.assertEqual(int.from_bytes(data[4:8], 'big'), len(meta) + 2)
        self.assertEqual(data[8:12], b'\x07\x07\x00\x00')
        self.assertEqual(int.from_bytes(data[12:14], 'big'), len(meta))
        self.assertEqual(data[14:], b'\0\0' + meta + b'\xff\x00')
        self.assertEqual(frame(1, 0, 4010, {'desc': '工位'})[16:], br'{"desc":"\u5de5\u4f4d"}')
        self.assertRaises(ValueError, frame, 1, 2, 1799, {'type': 'users'})
        self.assertRaises(ValueError, frame, 1, 2, 3066, {}, binary=b'x')
        self.assertRaises(ValueError, frame, True, 2, 1000)
        self.assertRaises(ValueError, frame, 1, 65536, 1000)

    def test_wrong_port_and_duplicate_json_rejected_without_execution(self):
        self.connect()
        with socket.create_connection(('127.0.0.1', self.base), 1) as sock:
            sock.sendall(bytes.fromhex('5A020001000000000BFA000000000000'))
            self.assertEqual(
                receive(sock, threading.Event(), time.monotonic() + 1, 2), (1, 13066, {'ret_code': 40000})
            )
            body = b'{"task_ids":[],"task_ids":["x"]}'
            sock.sendall(struct.pack('!BBHIH6s', 90, 2, 2, len(body), 1110, bytes(6)) + body)
            self.assertEqual(
                receive(sock, threading.Event(), time.monotonic() + 1, 2), (2, 11110, {'ret_code': 40002})
            )
        self.assertFalse(self.peer.calls[3066])
        self.assertFalse(self.peer.calls[1110])

    def test_compressed_response_limits_and_duplicate_fields(self):
        bad = b'{"ret_code":1,"ret_code":0}'
        for data, codec in (
            (bad, 0),
            (zlib.compress(b' ' * 1024 + b'{}'), 2),
            (zlib.compress(b'{}')[:-1], 2),
            (zlib.compress(b'{}') + b'x', 2),
        ):
            a, b = socket.socketpair()
            with a, b:
                a.sendall(struct.pack('!BBHIH4sBB', 90, 2, 1, len(data), 11000, bytes(4), codec, 0) + data)
                with self.assertRaises(ValueError):
                    receive(b, threading.Event(), time.monotonic() + 1, 2, limit=128, compression=codec)

    def test_serialization_compression_and_recovery(self):
        call = self.connect()
        self.wire.sequence = 65534
        for codec in (0, 1, 2, 101, 102, 201, 202):
            self.assertEqual(
                call(1110, {'task_ids': ['A']}, compression=codec)['task_status_package']['task_status_list'],
                [{'task_id': 'A', 'status': 404}],
            )
        self.assertEqual(self.wire.sequence, 5)
        self.assertRaises(ValueError, call, 1000, compression=255)
        self.assertEqual(call(1000)['id'], 'DEV-1')

    def test_binary_queries_return_immutable_bytes_and_report_errors(self):
        call = self.connect()
        frame_data = call(1105, {'sensors': {'depth_cameras': ['camera']}})
        self.assertIs(type(frame_data), bytes)
        self.assertEqual(frame_data, b'\x0a\x06camera')
        self.assertEqual(call(1513), b'\x08\x01\x10\x01')
        with self.assertRaises(Rejected) as error:
            call(1800, dict(type='users', file_path='maps/missing.smap'))
        self.assertEqual(error.exception.code, 40055)

    def test_rejection_does_not_close_lock_and_binary_log_coexists(self):
        call = self.connect()
        call(4005, {'nick_name': 'tester'})
        with self.assertRaises(Rejected) as error:
            call(4011, {'map_name': 'missing'})
        self.assertEqual(error.exception.code, 40051)
        self.assertTrue(self.wire.owns(call(1060)))
        call(6100, {'slam_type': 2, 'real_time': True})
        self.assertEqual((self.wire.log_count, self.wire.log_bytes), (1, 7))
        self.assertEqual(self.wire.last_log, b'\x3a\x05laser')
        call(6101)
        call(4006)
        self.assertIs(call(1060)['locked'], False)

    def test_uncommissioned_optional_status_and_writes(self):
        call = self.connect(write=False, groups={'resources'})
        for op in (1011, 1799, 4009, 1901, 9300, 4451):
            with self.assertRaises(ValueError):
                call(op)
            self.assertFalse(self.peer.calls[op])

    def test_legacy_push_on_explicitly_selected_channel(self):
        self.connect(version=1, push_id=9301)
        self.assertEqual(self.wire.latest()[0]['vehicle_id'], 'V1')
        self.wire.configure_push(120, included=['vehicle_id', 'create_on'])
        self.assertTrue(self.wire.configured.wait(2))
        time.sleep(0.25)
        self.assertEqual(set(self.wire.latest()[0]), {'vehicle_id', 'create_on'})
        self.assertFalse(self.peer.calls[4091])

    def test_push_rejection_is_not_reported_as_a_successful_stream_change(self):
        call = self.connect()
        call(4005, {'nick_name': 'tester'})
        self.peer.unsupported.add(9300)
        self.wire.configure_push(80, excluded=['maps'])
        self.assertTrue(self.wire.configured.wait(2))
        self.assertIsInstance(self.wire.push_failure, Rejected)
        self.assertIsNone(self.wire.push_reply)
        self.assertTrue(self.wire.owns(call(1060)))
        self.peer.unsupported.remove(9300)
        self.wire.configure_push(100, excluded=['maps'])
        self.assertTrue(self.wire.configured.wait(2))
        self.assertIsNone(self.wire.push_failure)
        self.assertEqual(self.wire.push_sequence, 2)
        ok, measure = self.wire.verify_push(
            'V1', dict(interval=100, excluded_fields=['maps']), fresh_connection=False
        )
        self.assertTrue(ok, measure)
        mismatch, _ = self.wire.verify_push(
            'V1', dict(interval=100, excluded_fields=['maps']), fresh_connection=True
        )
        self.assertFalse(mismatch)
