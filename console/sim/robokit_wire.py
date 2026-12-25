"""Controller-side TCP implementation. Does not import the client or dispatch rules."""
from collections import defaultdict
import gzip
import base64
import threading
import json
import select
import socket
import socketserver
import struct
import time
import zlib

if __package__:
    from .robokit_laser import sample
else:
    from robokit_laser import sample

# Separate from the service register. Each port has its own request table.
CHANNELS = {
    19204: {
        1000: 11000,
        1001: 11001,
        1002: 11002,
        1004: 11004,
        1005: 11005,
        1006: 11006,
        1007: 11007,
        1008: 11008,
        1009: 11009,
        1011: 11011,
        1012: 11012,
        1013: 11013,
        1014: 11014,
        1015: 11015,
        1016: 11016,
        1017: 11017,
        1018: 11018,
        1019: 11019,
        1020: 11020,
        1021: 11021,
        1022: 11022,
        1023: 11023,
        1024: 11024,
        1025: 11025,
        1026: 11026,
        1028: 11028,
        1031: 11031,
        1040: 11040,
        1050: 11050,
        1060: 11060,
        1061: 11061,
        1071: 11071,
        1100: 11100,
        1101: 11101,
        1102: 11102,
        1105: 11105,
        1110: 11110,
        1300: 11300,
        1301: 11301,
        1302: 11302,
        1303: 11303,
        1310: 11310,
        1400: 11400,
        1500: 11500,
        1506: 11506,
        1507: 11507,
        1508: 11508,
        1509: 11509,
        1510: 11510,
        1513: 11513,
        1665: 11665,
        1668: 11668,
        1675: 11675,
        1676: 11675,
        1760: 11760,
        1761: 11761,
        1798: 11798,
        1799: 11799,
        1800: 11800,
        1803: 11803,
        1850: 11850,
        1900: 11900,
        1901: 11901,
        1902: 11902,
        1903: 11903,
        1904: 11904,
    },
    19205: {2000: 12000, 2002: 12002, 2003: 12003, 2004: 12004, 2010: 12010, 2022: 12022, 2025: 12025},
    19206: {
        3001: 13001,
        3002: 13002,
        3003: 13003,
        3051: 13051,
        3053: 13053,
        3055: 13055,
        3056: 13056,
        3058: 13058,
        3059: 13059,
        3066: 13066,
        3067: 13067,
        3068: 13068,
        3101: 13101,
        3106: 13106,
        3115: 13115,
    },
    19207: {
        4005: 14005,
        4006: 14006,
        4009: 14009,
        4010: 14010,
        4011: 14011,
        4012: 14012,
        4091: 14091,
        4151: 14151,
        4350: 14350,
        4351: 14351,
        4352: 14352,
        4353: 14353,
        4356: 14356,
        4357: 14357,
        4800: 14800,
        4801: 14801,
        4802: 14802,
        4803: 14803,
    },
    19210: {
        6000: 16000,
        6001: 16001,
        6002: 16002,
        6003: 16003,
        6004: 16004,
        6005: 16005,
        6010: 16010,
        6011: 16011,
        6012: 16012,
        6020: 16020,
        6030: 16030,
        6031: 16031,
        6033: 16033,
        6034: 16034,
        6040: 16040,
        6041: 16041,
        6049: 16049,
        6080: 16080,
        6086: 16086,
        6100: 16100,
        6101: 16101,
        6801: 16801,
        6802: 16802,
        6803: 16803,
        6804: 16804,
        6900: 16900,
        6901: 16901,
        6910: 16910,
    },
    19301: {9300: 19300},
}
REPLIES = {op: reply for table in CHANNELS.values() for op, reply in table.items()}
LIMIT = 16_000_000
TRACE_LOCK = threading.Lock()


def invalid(value):
    raise ValueError('non-finite JSON')


def object_of(items):
    value = dict(items)
    if len(items) != len(value):
        raise ValueError('duplicate key')
    return value


def decode(op, data, route):
    if op in (1023, 1509, 1510) and data:
        raise ValueError('calibration query must be empty')
    if op in (1799, 6034):
        if not 0 < route < len(data):
            raise ValueError('missing route')
        return (decode(0, data[:route], 0), data[route:])
    if route:
        raise ValueError('unexpected route')
    if op == 6030 or op == 2025 and data.startswith(b'PK'):
        return data
    payload = (
        json.loads(data.decode('ascii'), parse_constant=invalid, object_pairs_hook=object_of) if data else {}
    )
    if isinstance(payload, list) and op in (3059, 4350, 4351, 4352, 6002):
        return payload
    if not isinstance(payload, dict):
        raise ValueError('expected object')
    return payload


def push_options(data):
    include, exclude = 'included_fields', 'excluded_fields'
    if not isinstance(data, dict) or (include in data and exclude in data):
        return False
    if set(data) - {'interval', include, exclude, 'persistent'}:
        return False
    if type(data.get('persistent', False)) is not bool:
        return False
    for key in include, exclude:
        value = data.get(key, [])
        if not isinstance(value, list) or any(not isinstance(s, str) or not s for s in value):
            return False
    interval = data.get('interval', 100)
    return type(interval) is int and 10 <= interval <= 60000


class Handler(socketserver.StreamRequestHandler):
    def trace(self, direction, packet, *, tx_begin_ns=None):
        peer = self.server.peer
        output = getattr(peer, 'trace_output', None)
        if output:
            row = {
                'time_ns': time.perf_counter_ns(),
                'port': self.server.channel,
                'vehicle': peer.identity['vehicle_id'],
                'client': self.client_address[1],
                'direction': direction,
                'frame': base64.b64encode(packet).decode('ascii'),
            }
            if tx_begin_ns is not None:
                row['tx_begin_ns'] = tx_begin_ns
            with TRACE_LOCK:
                print(json.dumps(row), file=output, flush=True)

    # Avoid reading bytes from the next request into a private buffer before select().
    rbufsize = 0

    def read_bytes(self, length):
        buf = bytearray()
        while len(buf) < length:
            block = self.request.recv(length - len(buf))
            if not block:
                raise EOFError
            buf.extend(block)
        return bytes(buf)

    def send(self, seq, op, data, request=0, codec=0):
        body = (
            data
            if isinstance(data, bytes)
            else json.dumps(data, separators=(',', ':'), allow_nan=False).encode()
        )
        if codec == 1:
            body = gzip.compress(body)
        elif codec == 2:
            body = zlib.compress(body)
        packet = (
            struct.pack('>BBHIHHHBB', 90, self.server.version, seq, len(body), op, request, 0, codec, 0)
            + body
        )
        # A client may process a reply before this thread runs again. Publish the
        # interval only after write succeeds, retaining time_ns as the log timestamp.
        tracing = getattr(self.server.peer, 'trace_output', None) is not None
        begin = time.perf_counter_ns() if tracing else None
        self.wfile.write(packet)
        if tracing:
            self.trace('tx', packet, tx_begin_ns=begin)
        return packet

    def read_request(self):
        header = self.read_bytes(16)
        marker, version, seq, size, op, _, route, codec, _ = struct.unpack('>BBHIHHHBB', header)
        limit = LIMIT if op in (1799, 2025, 4010, 6030, 6034) else 2_000_000
        if (
            marker != 90
            or version != self.server.version
            or size > limit
            or codec not in (0, 1, 2, 101, 102, 201, 202)
        ):
            raise EOFError
        raw = self.read_bytes(size)
        if op in (6900, 1900) and getattr(self.server.peer, 'order_log', None):
            self.business_packet = header + raw
        if getattr(self.server.peer, 'trace_output', None):
            self.trace('rx', header + raw)
        if codec in (1, 2, 201, 202):
            inflater = zlib.decompressobj(31 if codec % 100 == 1 else 15)
            raw = inflater.decompress(raw, limit + 1)
            if len(raw) > limit or not inflater.eof or inflater.unused_data:
                raise EOFError
        try:
            data = decode(op, raw, route)
        except (UnicodeError, ValueError, RecursionError):
            data = None
        return seq, op, data, (codec % 100 if codec < 200 else 0)

    def stream(self, peer):
        seq, session = 0, None
        while not self.server.stop.is_set():
            options = session if session is not None else getattr(peer, 'push_options', {})
            push_id = getattr(peer, 'push_id', 19301)
            if peer.push_enabled:
                raw = peer.push()
                if getattr(peer, 'incident', None):
                    raw = peer.incident.delivery(peer, self.client_address, raw)
                if 'included_fields' in options or 'excluded_fields' in options:
                    raw = {
                        k: v
                        for k, v in raw.items()
                        if ('included_fields' not in options or k in options['included_fields'])
                        and k not in options.get('excluded_fields', [])
                    }
                self.send(seq, push_id, raw)
                seq = (seq + 1) & 65535
            if not select.select([self.connection], [], [], options.get('interval', 100) / 1000)[0]:
                continue
            number, op, data, codec = self.read_request()
            if op != 9300:
                return
            if 9300 in getattr(peer, 'unsupported', ()):
                self.send(number, 19300, {'ret_code': 40000}, op, codec)
                continue
            if not push_options(data) or 'persistent' in data:
                self.send(number, 19300, {'ret_code': 40003}, op, codec)
                continue
            peer.calls[9300] += 1
            # An older push may be in flight at the time of a configuration write.
            self.send(seq, push_id, peer.push())
            seq = (seq + 1) & 65535
            self.send(number, 19300, {'ret_code': 0}, op, codec)
            session = data

    def handle(self):
        peer = self.server.peer
        channel = self.server.channel
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with peer.lock:
            if not hasattr(peer, 'clients'):
                peer.clients = defaultdict(set)
            peer.clients[channel].add(self.client_address)
        subscription = False
        udp = None
        due = 0.0

        def scan_packet(payload):
            nonlocal udp, due
            if getattr(peer, 'legacy_scan_udp', False):
                host, port = self.server.server_address
                if udp is None:
                    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    udp.bind((host, port))
                udp.sendto(payload, (self.client_address[0], port + 91))
                self.trace('udp', payload)
            else:
                self.send(0, 17002, payload)
            due = time.monotonic() + 0.1

        try:
            if channel == 19301:
                self.stream(peer)
                return
            while not self.server.stop.is_set():
                if (
                    subscription
                    and peer.scanning
                    and not select.select([self.request], [], [], max(0.0, due - time.monotonic()))[0]
                ):
                    with peer.lock:
                        if peer.scanning:
                            scan_packet(sample(peer, stream=True))
                    continue
                seq, op, data, codec = self.read_request()
                received_ns = time.perf_counter_ns()
                special = op == 1780 and getattr(peer, 'raw_index_reply', None)
                if op not in REPLIES and not special:
                    return
                if (op not in CHANNELS[channel] and not (special and channel == 19204)) or op in getattr(
                    peer, 'unsupported', ()
                ):
                    result = {'ret_code': 40000}
                elif data is None:
                    result = {'ret_code': 40002}
                else:
                    try:
                        if op == 6900 and getattr(peer, 'order_log', None):
                            result = peer.request(channel, op, data, self.client_address, sequence=seq,
                                                  order_frame=base64.b64encode(self.business_packet).decode('ascii'))
                        elif getattr(getattr(peer, 'equipment', None), 'observer', None) or getattr(peer, 'business', None):
                            result = peer.request(channel, op, data, self.client_address, sequence=seq)
                        else:
                            result = peer.request(channel, op, data, self.client_address)
                    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
                        result = {'ret_code': 40003}
                if result is None:
                    return
                if (
                    op == 6100
                    and isinstance(data, dict)
                    and (data.get('real_time') or data.get('slam_type') == 4)
                    and not result.get('ret_code')
                ):
                    subscription = True
                    scan_packet(b'\x3a\x05laser' if data.get('slam_type') == 2 else sample(peer, stream=True))
                if op == 6101 and not result.get('ret_code'):
                    subscription = False
                reply_id = special or getattr(peer, 'image_replies', {}).get(op) or REPLIES[op]
                start_ns = time.perf_counter_ns()
                response = self.send(seq, reply_id, result, op, codec)
                end_ns = time.perf_counter_ns()
                if (getattr(peer, 'order_log', None) and isinstance(result, dict)
                        and ((op == 6900 and isinstance(data, dict) and 'business_order_v1' in data)
                             or (op == 1900 and result.get('business_receipt_v1')))):
                    peer.order_event('wire', op=op, reply=reply_id, seq=seq, received_ns=received_ns,
                                     rx=base64.b64encode(self.business_packet).decode('ascii'),
                                     tx=base64.b64encode(response).decode('ascii'), channel=channel,
                                     start_ns=start_ns, sent_ns=end_ns, ret_code=result.get('ret_code', 0),
                                     submitted=data.get('business_order_v1'), receipt=result.get('business_receipt_v1'),
                                     others=result.get('other_business_receipts_v1', []))
                if getattr(peer, 'replies', None) and op in (3066, 1110) and isinstance(data, dict):
                    rows = result.get('task_status_package', result).get('task_status_list', [])
                    ids = ([x.get('task_id') for x in data.get('move_task_list', []) if isinstance(x, dict)]
                           if op == 3066 else [r['task_id'] for r in rows])
                    if ids:
                        proof = dict(vehicle=peer.identity['vehicle_id'], op=op, seq=seq, reply=reply_id,
                                     received_ns=received_ns, start_ns=start_ns, sent_ns=end_ns,
                                     wall_ns=time.time_ns(), ids=ids, ret_code=result.get('ret_code', 0),
                                     states=[r['status'] for r in rows])
                        peer.replies.write(json.dumps(proof, separators=(',', ':')) + '\n')
                        peer.replies.flush()
                # The next read may block indefinitely on an otherwise idle channel.
                del data, result, response
        except (EOFError, OSError, ValueError, TypeError, RecursionError, zlib.error):
            pass
        finally:
            if udp:
                udp.close()
            with peer.lock:
                peer.clients[channel].discard(self.client_address)
                if channel == 19207 and peer.owner and peer.owner[0] == self.client_address:
                    if hasattr(peer, 'note_unlock'):
                        peer.note_unlock()
                    peer.owner = None
