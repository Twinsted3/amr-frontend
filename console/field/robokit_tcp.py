"""RoboKit TCP subset. One in-flight RPC per channel, independent push reader."""

import json
import socket
import select
import threading
import time

from common.telemetry import HEADER, MAX_FRAME, finite_float, invalid_constant, receive_exact

STATUS = (1000, 1004, 1005, 1006, 1007, 1012, 1021, 1022, 1028, 1050, 1060, 1110, 1300, 1301)
PORT = {
    **dict.fromkeys(STATUS, 19204),
    **dict.fromkeys((3001, 3002, 3066, 3067), 19206),
    4005: 19207,
    4006: 19207,
    9300: 19301,
}


MAP_LIMIT = 16_000_000
EXTRA = {
    1020: 19204,
    3055: 19206,
    3056: 19206,
    3058: 19206,
    3003: 19206,
    1025: 19204,
    1302: 19204,
    4011: 19207,
    4010: 19207,
    **dict.fromkeys((2000, 2002, 2003, 2004, 2010, 2022), 19205),
    **dict.fromkeys((6100, 6101, 6040, 6041, 6004, 6005), 19210),
}


def frame(version, seq, kind, data=None):
    if version not in (1, 2) or (data is not None and not isinstance(data, dict)):
        raise ValueError('协议版本或数据区无效')
    body = (
        b''
        if data is None
        else json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    )
    if len(body) > (MAP_LIMIT if kind == 4010 else MAX_FRAME):
        raise ValueError('请求超长')
    return HEADER.pack(0x5A, version, seq, len(body), kind, bytes(6)) + body


def receive(sock, stop, deadline, version, limit=MAX_FRAME, *, allow_map_log=False):
    marker, actual, seq, size, kind, internal = HEADER.unpack(receive_exact(sock, 16, stop, deadline))
    if marker != 0x5A or actual != version or size > limit or internal[2:5] != bytes(3):
        raise ValueError('帧头、长度、路由或压缩格式不支持')
    body = receive_exact(sock, size, stop, deadline)
    if allow_map_log and kind == 17002:
        # Binary scan samples may share 19210. The preview uses HTTP /slam.
        return None
    data = (
        json.loads(body.decode(), parse_constant=invalid_constant, parse_float=finite_float) if body else {}
    )
    if not isinstance(data, dict):
        raise ValueError('响应数据区不是对象')
    return seq, kind, data


def check_reply(reply, seq, kind):
    number, message, data = reply
    if (number, message) != (seq, kind + 10000):
        raise ValueError(f'{kind} 响应序号或类型不匹配')
    code = data.get('ret_code', 0)
    if type(code) is not int or code:
        raise ValueError(f'{kind} 返回错误 {code}')
    return data


class Connection:
    """Serialize RPCs per vehicle. Never retry a write on a new socket."""

    def __init__(self, address, version, writable, *, commissioned=False):
        self.ports = {**PORT, **EXTRA} if commissioned else PORT
        self.address, self.version, self.writable = address, version, writable
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.sockets = {}
        self.control_endpoint = None
        self.sequence = 0
        self.last_motion_ns = None
        self.scan_reader = None
        self.scan_active = False
        self.sample_lock = threading.Condition()
        self.sample = None
        self.count = 0
        self.error = '等待 19301 推送'
        self.push_request = None
        self.configured = threading.Event()
        self.reader = threading.Thread(target=self._stream, daemon=True, name='robokit-push')
        self.reader.start()

    def _open(self, port):
        sock = socket.create_connection(self.address(port), timeout=0.65)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def call(self, kind, data=None):
        if (
            self.stop.is_set()
            or kind not in self.ports
            or kind == 9300
            or (kind not in STATUS + (1020, 1025, 1302, 4011) and not self.writable)
        ):
            raise ValueError('当前连接不允许此请求')
        with self.lock:
            port = self.ports[kind]
            if port not in self.sockets:
                self.sockets[port] = self._open(port)
                if port == 19207:
                    self.control_endpoint = self.sockets[port].getsockname()
            sock = self.sockets[port]
            self.sequence = (self.sequence + 1) % 65536
            try:
                large = kind in (1025, 4010, 4011)
                sock.settimeout(8 if large else 0.65)
                sock.sendall(frame(self.version, self.sequence, kind, data))
                if kind == 3066:
                    self.last_motion_ns = time.perf_counter_ns()
                deadline = time.monotonic() + (10 if large else 0.8)
                while True:
                    reply = receive(
                        sock,
                        self.stop,
                        deadline,
                        self.version,
                        MAP_LIMIT if large else MAX_FRAME,
                        allow_map_log=port == 19210,
                    )
                    if reply is not None:
                        value = check_reply(reply, self.sequence, kind)
                        if kind == 6100 and data and data.get('real_time'):
                            self.scan_active = True
                            if not self.scan_reader or not self.scan_reader.is_alive():
                                self.scan_reader = threading.Thread(
                                    target=self._scan_logs, daemon=True, name='rk-map-log'
                                )
                                self.scan_reader.start()
                        if kind == 6101:
                            self.scan_active = False
                        return value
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
                                sock, self.stop, time.monotonic() + 0.65, self.version, allow_map_log=True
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
            self.push_request = options

    def _stream(self):
        while not self.stop.is_set():
            try:
                with self._open(19301) as sock:
                    deadline = None
                    seq = 0
                    while not self.stop.is_set():
                        with self.sample_lock:
                            options = self.push_request
                        if options and deadline is None:
                            seq = (seq + 1) % 65536
                            sock.sendall(frame(self.version, seq, 9300, options))
                            deadline = time.monotonic() + 0.9
                        reply = receive(sock, self.stop, deadline or time.monotonic() + 1.2, self.version)
                        _, kind, data = reply
                        if kind == 19300 and deadline:
                            check_reply(reply, seq, 9300)
                            with self.sample_lock:
                                self.push_request = None
                                self.configured.set()
                            deadline = None
                            continue
                        if kind != 19301 or not data:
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
            for sock in self.sockets.values():
                sock.close()
            self.sockets.clear()
        self.reader.join(timeout=2)
        other = self.scan_reader
        if other:
            other.join(timeout=2)
