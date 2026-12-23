"""Serial RoboKit RPCs and a separate unsolicited state stream."""
import json
import socket
import select
import threading
import time
import zlib

from common.telemetry import HEADER, MAX_FRAME, finite_float, invalid_constant, receive_exact
from field.robokit_contract import BINARY_REPLIES, GROUPS, LARGE, PUSH_PAGES, RPC, validate_variants
from field.robokit_scanlog import ScanLog

STATUS = (1000, 1004, 1005, 1006, 1007, 1012, 1021, 1022, 1028, 1050, 1060, 1110, 1300, 1301)
PORT = {k: RPC[k].channel for k in (*STATUS, 3001, 3002, 3066, 3067, 4005, 4006, 9300)}
EXTRA = {k: r.channel for k, r in RPC.items() if r.group == 'core' and k not in PORT}
MAP_LIMIT = 16_000_000
ARRAY_REQUESTS = (3059, 4350, 4351, 4352, 6002)
ROUTED_REQUESTS = (1799, 6034)


class Rejected(ValueError):
    """A matching reply with a nonzero application code, not a transport failure."""

    def __init__(self, kind, code, message):
        self.kind, self.code = kind, code
        self.message = message[:240] if isinstance(message, str) else ''
        super().__init__(f'{kind} 返回错误 {code} {self.message}'.rstrip())


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('JSON 含重复字段')
        obj[key] = value
    return obj


_local = threading.local()


def parse_json(body):
    # Decoder memo state belongs to one reader. Keep all original strict hooks.
    if not hasattr(_local, 'decoder'):
        _local.decoder = json.JSONDecoder(
            parse_constant=invalid_constant, parse_float=finite_float, object_pairs_hook=unique_object
        )
    return _local.decoder.decode(body.decode('utf-8'))


def frame(version, seq, kind, data=None, *, binary=None, compression=0):
    if (
        type(version) is not int
        or version not in (1, 2)
        or type(seq) is not int
        or not 0 <= seq <= 65535
        or type(kind) is not int
        or not 0 <= kind <= 65535
    ):
        raise ValueError('协议版本、序号或编号无效')
    length = 0
    if isinstance(data, bytes) and kind in (2025, 6030):
        body = data
    else:
        if data is not None and not (
            isinstance(data, dict) or (kind in ARRAY_REQUESTS and isinstance(data, list))
        ):
            raise ValueError('请求数据区类型无效')
        # Even map descriptions with non-ASCII text must be sent as ASCII JSON escapes.
        body = (
            b''
            if data is None
            else json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
        )
    if kind in ROUTED_REQUESTS or binary is not None:
        if (
            kind not in ROUTED_REQUESTS
            or not isinstance(data, dict)
            or not isinstance(binary, bytes)
            or not binary
            or not 0 < len(body) <= 65535
        ):
            raise ValueError('二进制载荷或路由不合法')
        length = len(body)
        body += binary
    limit = MAP_LIMIT if kind in LARGE else MAX_FRAME
    if len(body) > limit:
        raise ValueError('请求超长')
    if type(compression) is not int or compression not in (0, 1, 2, 101, 102, 201, 202):
        raise ValueError('未支持的压缩方式')
    if compression in (1, 2, 201, 202):
        codec = zlib.compressobj(wbits=31 if compression in (1, 201) else 15)
        body = codec.compress(body) + codec.flush()
    if len(body) > limit:
        raise ValueError('请求压缩后超长')
    reserved = b'\0\0' + length.to_bytes(2, 'big') + bytes([compression, 0])
    return HEADER.pack(0x5A, version, seq, len(body), kind, reserved) + body


def unpack_body(body, kind):
    if kind in BINARY_REPLIES:
        # A failed binary operation returns a JSON error, a successful one returns opaque bytes.
        if body.lstrip().startswith(b'{'):
            try:
                error = parse_json(body)
            except (UnicodeError, ValueError):
                error = None
            if isinstance(error, dict) and 'ret_code' in error:
                return error
        if not body:
            raise ValueError('二进制响应为空')
        return bytes(body)
    if kind == 13059 and body in (b'True', b'No disabled path.'):
        return body.decode('ascii')
    value = parse_json(body) if body else {}
    if kind == 11665 and isinstance(value, str):
        # Page 77 also describes a Message_Map serialized inside a JSON string.
        value = parse_json(value.encode('utf8'))
    if kind in (11675, 0x2D98) and isinstance(value, str):
        # Only setPoints may return just the encoded projection.
        return value
    if kind == 13059 and (
        value is True
        or isinstance(value, list)
        and all(isinstance(s, str) for s in value)
        or isinstance(value, str)
        and value in ('True', 'No disabled path.')
    ):
        return value
    if not isinstance(value, dict):
        raise ValueError('响应数据区不是对象')
    return value


def read_prefix(sock, stop, deadline, buffer):
    # A single bounded recv covers most status frames. Partial reads retain
    # their original deadline and coalesced push frames stay on this socket.
    if stop.is_set():
        raise InterruptedError
    if time.monotonic() >= deadline:
        raise TimeoutError('状态报文等待超时')
    if not buffer:
        while not stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('状态报文等待超时')
            sock.settimeout(min(0.5, remaining))
            try:
                data = sock.recv(8192)
            except socket.timeout:
                continue
            if not data:
                raise ConnectionError('车辆已关闭状态连接')
            buffer.extend(data)
            break
        else:
            raise InterruptedError
    if len(buffer) < 16:
        buffer.extend(receive_exact(sock, 16 - len(buffer), stop, deadline))
    header = HEADER.unpack_from(buffer)
    del buffer[:16]
    return header


def receive(
    sock,
    stop,
    deadline,
    version,
    limit=MAX_FRAME,
    *,
    allow_map_log=False,
    compression=0,
    on_map_log=None,
    buffer=None,
):
    marker, actual, seq, size, kind, internal = (
        HEADER.unpack(receive_exact(sock, 16, stop, deadline))
        if buffer is None
        else read_prefix(sock, stop, deadline, buffer)
    )
    codec = internal[4]
    if (
        marker != 0x5A
        or actual != version
        or size > limit
        or internal[2:4] != bytes(2)
        or codec != compression
        or codec not in (0, 1, 2)
    ):
        raise ValueError('帧头、长度、路由或压缩格式不支持')
    if buffer is None:
        body = receive_exact(sock, size, stop, deadline)
    else:
        body = buffer[:size]
        del buffer[:size]
        if len(body) < size:
            body.extend(receive_exact(sock, size - len(body), stop, deadline))
    if codec:
        stream = zlib.decompressobj(wbits=31 if codec == 1 else 15)
        try:
            body = stream.decompress(body, limit + 1)
        except zlib.error as exc:
            raise ValueError('响应压缩数据无效') from exc
        if len(body) > limit or not stream.eof or stream.unused_data:
            raise ValueError('压缩响应越界、截断或粘连')
    if allow_map_log and kind == 17002:
        if not body:
            raise ValueError('空扫图数据')
        if on_map_log:
            on_map_log(body)
        return None
    return seq, kind, unpack_body(body, kind)


def camera_payload(data):
    # Page 57 defines opaque image bytes or a JSON error. Even ret_code is optional in that error.
    if not isinstance(data, bytes) or not data.strip() or data.lstrip().startswith((b'{', b'[')):
        raise ValueError('1668 未收到有效的图像数据')
    return data


def check_reply(reply, seq, kind, *, raw_index_reply=None, variants=None):
    number, message, data = reply
    expected = RPC[kind].reply if kind in RPC else raw_index_reply if kind == 1780 else None
    if variants and kind in (1675, 1676):
        expected = variants.get(kind, expected)
    if expected is None or (number, message) != (seq, expected):
        raise ValueError(f'{kind} 响应序号或类型不匹配')
    if not isinstance(data, dict):
        if kind == 1675 and isinstance(data, str):
            return data
        if kind == 1668:
            return camera_payload(data)
        if kind == 3059 or (message in BINARY_REPLIES and isinstance(data, bytes)):
            return data
        raise ValueError(f'{kind} 响应类型无效')
    if kind == 6034 and 'ret_code' not in data:
        raise ValueError('6034 缺少上传结果码')
    code = data.get('ret_code', 0)
    if type(code) is not int:
        raise ValueError(f'{kind} 返回码类型无效')
    if code:
        raise Rejected(kind, code, data.get('err_msg'))
    if kind == 1668:
        raise ValueError('1668 返回了 JSON，未收到图像')
    if data.get('err_msg'):
        raise ValueError(f'{kind} 成功码与错误描述冲突')
    return data


class Connection:
    """Serialize RPCs per vehicle. Never retry a write on a new socket."""

    def __init__(
        self,
        address,
        version,
        writable,
        *,
        commissioned=False,
        groups=(),
        push_id=19301,
        raw_index_reply=None,
        recognition_reply=None,
        projection_reply=None,
        legacy_udp=False,
    ):
        groups = frozenset(groups)
        if not groups <= GROUPS or (groups and not commissioned) or push_id not in PUSH_PAGES:
            raise ValueError('控制器能力或推送版本无效')
        self.ports = {**PORT, **EXTRA} if commissioned else PORT.copy()
        self.ports.update((k, r.channel) for k, r in RPC.items() if r.group in groups)
        local = commissioned and address(19204)[0] == '127.0.0.1'
        if (legacy_udp or push_id == 9301) and not local:
            raise ValueError('早期推送或 UDP 扫图只在回环验证')
        validate_variants(recognition_reply, projection_reply, raw_index_reply, groups, local)
        self.variants = {
            op: v for op, v in ((1676, recognition_reply), (1675, projection_reply)) if v is not None
        }
        self.raw_index_reply = raw_index_reply
        self.legacy_udp = legacy_udp
        self.scan_log = ScanLog()
        self.push_id = push_id
        self.log_count = self.log_bytes = 0
        self.last_log = b''
        self.exchange = None
        self.address, self.version, self.writable = address, version, writable
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.sockets = {}
        self.control_endpoint = None
        self.sequence = 0
        self.last_motion_ns = self.motion_begin_ns = None
        self.motion_sequence = None
        self.scan_reader = None
        self.scan_active = False
        self.sample_lock = threading.Condition()
        self.sample = None
        self.count = 0
        self.error = f'等待 {push_id} 推送'
        self.push_request = None
        self.push_reply = None
        self.push_failure = None
        self.push_sequence = None
        self.configured = threading.Event()
        self.reader = threading.Thread(target=self._stream, daemon=True, name='robokit-push')
        self.reader.start()

    def _open(self, port):
        sock = socket.create_connection(self.address(port), timeout=0.65)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def _map_log(self, payload):
        self.log_count += 1
        self.log_bytes += len(payload)
        self.last_log = bytes(payload)
        self.scan_log.observe(payload, 'TCP 17002')

    def retire_dead_channels(self):
        """Check old sockets after push loss; a healthy lock must survive a push-only outage."""
        with self.lock:
            for port, sock in list(self.sockets.items()):
                try:
                    if not select.select([sock], [], [], 0)[0] or sock.recv(1, socket.MSG_PEEK):
                        continue
                except OSError:
                    pass
                if port == 19207:
                    self.control_endpoint = None
                self.sockets.pop(port).close()

    def begin_session(self):
        """Called only after 1060 confirms no owner. No new write is sent here."""
        with self.lock:
            if self.control_endpoint is None and not any(k in self.sockets for k in (19205, 19206, 19210)):
                return
            self.control_endpoint = None
            self.scan_active = False
            for sock in self.sockets.values():
                sock.close()
            self.sockets.clear()

    def call(self, kind, data=None, *, binary=None, compression=0):
        if (
            self.stop.is_set()
            or (kind not in self.ports and not (kind == 1780 and self.raw_index_reply is not None))
            or kind == 9300
            or (
                kind != 1780
                and RPC[kind].writes
                and not self.writable
                and not (kind == 3059 and data == ['getDisablePath'])
            )
        ):
            raise ValueError('当前连接不允许此请求')
        with self.lock:
            port = 19204 if kind == 1780 else self.ports[kind]
            if self.stop.is_set():
                raise ValueError('连接已停止')
            self.sequence = (self.sequence + 1) % 65536
            packet = frame(self.version, self.sequence, kind, data, binary=binary, compression=compression)
            streaming = (
                kind == 6100
                and isinstance(data, dict)
                and (data.get('real_time') or data.get('slam_type') == 4)
            )
            if port not in self.sockets:
                self.sockets[port] = self._open(port)
                if port == 19207:
                    self.control_endpoint = self.sockets[port].getsockname()
            sock = self.sockets[port]
            if kind == 6100:
                self.scan_log.reset()
                if self.legacy_udp and streaming:
                    self.scan_log.subscribe(self.address(19301), self.address(19210))
            try:
                large = kind in LARGE
                sock.settimeout(8 if large else 0.65)
                if kind == 3066:
                    self.motion_begin_ns = time.perf_counter_ns()
                sock.sendall(packet)
                self.exchange = (kind, self.sequence, time.perf_counter_ns())
                if kind == 3066:
                    self.last_motion_ns = self.exchange[2]
                    self.motion_sequence = self.sequence
                deadline = time.monotonic() + (10 if large else 0.8)
                # 19210 can interleave asynchronous map logs, including during idle intervals.
                buffer = None if port == 19210 else bytearray()
                while True:
                    reply = receive(
                        sock,
                        self.stop,
                        deadline,
                        self.version,
                        MAP_LIMIT if large else MAX_FRAME,
                        allow_map_log=port == 19210,
                        compression=compression % 100 if compression < 200 else 0,
                        on_map_log=self._map_log,
                        buffer=buffer,
                    )
                    if buffer:
                        raise ValueError('请求通道收到未请求的额外响应')
                    if reply is not None:
                        value = check_reply(
                            reply, self.sequence, kind, raw_index_reply=self.raw_index_reply, variants=self.variants
                        )
                        if streaming and not self.legacy_udp:
                            self.scan_active = True
                            if not self.scan_reader or not self.scan_reader.is_alive():
                                self.scan_reader = threading.Thread(
                                    target=self._scan_logs, daemon=True, name='rk-map-log'
                                )
                                self.scan_reader.start()
                        if kind == 6101:
                            self.scan_active = False
                            self.scan_log.close()
                        return value
            except Rejected:
                if kind == 6100:
                    self.scan_log.close()
                # A protocol refusal is a complete answer. Closing 19207 would relinquish ownership.
                raise
            except (ValueError, OSError, RecursionError) as exc:
                if port == 19207:
                    self.control_endpoint = None
                self.sockets.pop(port).close()
                raise ValueError(f'{kind} 通道异常，{exc}') from exc

    def _scan_logs(self):
        while not self.stop.wait(0.01):
            with self.lock:
                if not self.scan_active:
                    return
                sock = self.sockets.get(19210)
                if not sock:
                    self.scan_reader = None
                    return
                try:
                    for _ in range(8):
                        if not select.select([sock], [], [], 0)[0]:
                            break
                        if (
                            receive(
                                sock,
                                self.stop,
                                time.monotonic() + 0.65,
                                self.version,
                                allow_map_log=True,
                                on_map_log=self._map_log,
                            )
                            is not None
                        ):
                            raise ValueError('非预期扫图消息')
                except (ValueError, OSError, RecursionError):
                    self.sockets.pop(19210).close()
                    self.scan_reader = None
                    return

    def owns(self, current):
        # Immutable peer endpoint observed without waiting for an unrelated status RPC.
        endpoint = self.control_endpoint
        return (
            not self.stop.is_set()
            and endpoint is not None
            and current.get('locked') is True
            and (current.get('ip'), current.get('port')) == endpoint
        )

    def configure_push(self, interval, *, included=None, excluded=None):
        """Queue a single 9300 on this push socket. Never write global 4091."""
        if (
            not self.writable
            or type(interval) is not int
            or not 50 <= interval <= 300
            or (included is not None and excluded is not None)
        ):
            raise ValueError('不允许的推送配置')
        options = {'interval': interval}
        for key, fields in (('included_fields', included), ('excluded_fields', excluded)):
            if fields is not None:
                if not isinstance(fields, list) or not all(isinstance(s, str) for s in fields):
                    raise ValueError('推送字段配置无效')
                options[key] = fields.copy()
        with self.sample_lock:
            if self.sample is None or self.push_request is not None:
                raise ValueError('无有效推送或配置正在处理')
            self.configured.clear()
            self.push_reply = self.push_failure = self.push_sequence = None
            self.push_request = options

    def verify_push(self, device, settings, *, fresh_connection):
        """Observe a new subscription for global changes or the existing one for 9300."""
        begin = time.monotonic()
        deadline = begin + 2.4
        times = []
        stamps = []
        keys = []
        channel = self._open(19301) if fresh_connection else None
        try:
            seen = self.count
            while len(times) < 5:
                if channel:
                    _, kind, data = receive(channel, self.stop, deadline, self.version)
                    if kind != self.push_id:
                        raise ValueError('推送编号不符')
                    at = time.monotonic()
                else:
                    if not self.wait_sample(seen, deadline):
                        raise ValueError('未收到更新的推送')
                    with self.sample_lock:
                        if self.sample is None:
                            raise ValueError('状态流中断')
                        seen = self.count
                        at, data = self.sample
                if (
                    data.get('vehicle_id') != device
                    or not isinstance(data.get('current_lock'), dict)
                    or not self.owns(data['current_lock'])
                    or not isinstance(data.get('create_on'), str)
                ):
                    raise ValueError('推送设备、时间或控制权不符')
                keys.append(set(data))
                stamps.append(data['create_on'])
                times.append(at)
        finally:
            if channel:
                channel.close()
        excluded = set(settings.get('excluded_fields', []))
        included = settings.get('included_fields')
        fields = all(
            not excluded.intersection(row) and (included is None or row <= set(included)) for row in keys
        )
        intervals = [round((b - a) * 1e3, 3) for a, b in zip(times, times[1:])]
        target = settings['interval']
        middle = sorted(intervals)[1:3]
        ok = (
            fields
            and len(set(stamps)) == len(stamps)
            and abs(sum(middle) / 2 - target) <= max(20, target * 0.25)
        )
        return ok, dict(
            interval_ms=intervals,
            requested_ms=target,
            matched_fields=fields,
            frames=len(times),
            source='new' if channel else 'session',
            persisted_after_restart=None,
        )

    def _stream(self):
        while not self.stop.is_set():
            try:
                with self._open(19301) as sock:
                    deadline = None
                    buffer = bytearray()
                    seq = 0
                    while not self.stop.is_set():
                        with self.sample_lock:
                            options = self.push_request
                        if options and deadline is None:
                            seq = (seq + 1) % 65536
                            sock.sendall(frame(self.version, seq, 9300, options))
                            deadline = time.monotonic() + 0.9
                        reply = receive(
                            sock, self.stop, deadline or time.monotonic() + 1.2, self.version, buffer=buffer
                        )
                        _, kind, data = reply
                        if kind == 19300 and deadline:
                            error = None
                            try:
                                checked = check_reply(reply, seq, 9300)
                            except Rejected as exc:
                                checked, error = None, exc
                            with self.sample_lock:
                                self.push_reply, self.push_failure, self.push_sequence = checked, error, seq
                                self.push_request = None
                                self.configured.set()
                            deadline = None
                            continue
                        if kind != self.push_id or not isinstance(data, dict) or not data:
                            raise ValueError('推送类型或数据区错误')
                        with self.sample_lock:
                            self.sample = time.monotonic(), data
                            self.count += 1
                            self.sample_lock.notify_all()
            except (ValueError, OSError, RecursionError) as exc:
                with self.sample_lock:
                    self.sample = None
                    self.push_request = None
                    self.configured.clear()
                    self.error = str(exc)
                self.retire_dead_channels()
                self.stop.wait(0.25)

    def wait_sample(self, count, deadline):
        # A wake-up is only a scheduling hint. Observe and verify fresh data again before acting.
        with self.sample_lock:
            return self.sample_lock.wait_for(
                lambda: self.count != count or self.stop.is_set(), timeout=max(0, deadline - time.monotonic())
            )

    def latest(self):
        with self.sample_lock:
            if self.sample is None:
                raise ValueError(self.error)
            received, data = self.sample
            age = time.monotonic() - received
            if age > 0.65:
                raise ValueError('19301 推送过期')
            return data, age, self.count

    def close(self):
        self.stop.set()
        with self.lock:
            self.scan_log.close()
            for sock in self.sockets.values():
                sock.close()
            self.sockets.clear()
        self.reader.join(timeout=2)
        other = self.scan_reader
        if other:
            other.join(timeout=2)
