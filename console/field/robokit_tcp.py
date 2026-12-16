"""RoboKit TCP subset. One in-flight RPC per channel, independent push reader."""

import json
import socket
import threading
import time

from common.telemetry import HEADER, MAX_FRAME, finite_float, invalid_constant, receive_exact

STATUS = (1000, 1004, 1005, 1006, 1007, 1012, 1021, 1022, 1028, 1050, 1060, 1110, 1300, 1301)
PORT = {**dict.fromkeys(STATUS, 19204), **dict.fromkeys((3001, 3002, 3066, 3067), 19206),
        4005: 19207, 4006: 19207, 9300: 19301}


MAP_LIMIT = 16_000_000
EXTRA = {1020:19204, 3055:19206, 3056:19206, 3058:19206, 3003:19206,1025: 19204, 1302: 19204, 4011: 19207, 4010: 19207,
         **dict.fromkeys((2000, 2002, 2003, 2004, 2010, 2022), 19205),
         **dict.fromkeys((6100, 6101, 6040, 6041, 6004, 6005), 19210)}


def frame(version, seq, kind, data=None):
    if version not in (1, 2) or (data is not None and not isinstance(data, dict)):
        raise ValueError('协议版本或数据区无效')
    body = b'' if data is None else json.dumps(data, ensure_ascii=False, allow_nan=False,
                                              separators=(',', ':')).encode()
    if len(body) > (MAP_LIMIT if kind == 4010 else MAX_FRAME):
        raise ValueError('请求超长')
    return HEADER.pack(0x5A, version, seq, len(body), kind, bytes(6)) + body


def receive(sock, stop, deadline, version, limit=MAX_FRAME):
    marker, actual, seq, size, kind, internal = HEADER.unpack(receive_exact(sock, 16, stop, deadline))
    if (marker != 0x5A or actual != version or size > limit or internal[2:5] != bytes(3)):
        raise ValueError('帧头、长度、路由或压缩格式不支持')
    body = receive_exact(sock, size, stop, deadline)
    data = json.loads(body.decode(), parse_constant=invalid_constant, parse_float=finite_float) if body else {}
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
        self.sequence = 0
        self.last_motion_ns = None
        self.sample_lock = threading.Lock()
        self.sample = None
        self.count = 0
        self.error = '等待 19301 推送'
        self.push_request = None
        self.configured = threading.Event()
        self.reader = threading.Thread(target=self._stream, daemon=True, name='robokit-push')
        self.reader.start()

    def _open(self, port):
        sock = socket.create_connection(self.address(port), timeout=.65)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def call(self, kind, data=None):
        if (self.stop.is_set() or kind not in self.ports or kind == 9300
                or (kind not in STATUS + (1020,1025, 1302, 4011) and not self.writable)):
            raise ValueError('当前连接不允许此请求')
        with self.lock:
            port = self.ports[kind]
            if port not in self.sockets:
                self.sockets[port] = self._open(port)
            sock = self.sockets[port]
            self.sequence = (self.sequence + 1) % 65536
            try:
                large = kind in (1025, 4010, 4011)
                sock.settimeout(8 if large else .65)
                sock.sendall(frame(self.version, self.sequence, kind, data))
                if kind == 3066:
                    self.last_motion_ns = time.perf_counter_ns()
                reply = receive(sock, self.stop, time.monotonic() + (10 if large else .8),
                                self.version, MAP_LIMIT if large else MAX_FRAME)
                return check_reply(reply, self.sequence, kind)
            except (ValueError, OSError, RecursionError) as exc:
                self.sockets.pop(port).close()
                raise ValueError(f'{kind} 通道异常，{exc}') from exc

    def owns(self, current):
        with self.lock:
            sock = self.sockets.get(19207)
            return (sock is not None and current.get('locked') is True
                    and (current.get('ip'), current.get('port')) == sock.getsockname())

    def configure_push(self, interval, *, included=None, excluded=None):
        """Queue a single 9300 on this push socket. Never write global 4091."""
        if (not self.writable or type(interval) is not int or not 50 <= interval <= 300
                or (included is not None and excluded is not None)):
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
                            deadline = time.monotonic() + .9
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
            except (ValueError, OSError, RecursionError) as exc:
                with self.sample_lock:
                    self.sample = None
                    self.push_request = None
                    self.configured.clear()
                    self.error = str(exc)
                self.stop.wait(.25)

    def latest(self):
        with self.sample_lock:
            if self.sample is None:
                raise ValueError(self.error)
            received, data = self.sample
            age = time.monotonic() - received
            if age > .65:
                raise ValueError('19301 推送过期')
            return data, age, self.count

    def close(self):
        self.stop.set()
        with self.lock:
            for sock in self.sockets.values():
                sock.close()
            self.sockets.clear()
        self.reader.join(timeout=2)
