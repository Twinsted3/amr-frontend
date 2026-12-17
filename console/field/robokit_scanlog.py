"""Bounded observations of Message_MapLog on 17002 or a legacy loopback UDP channel.
Only the documented laser/point fields are summarized. No inferred map or motion permission.
"""
import math
import socket
import struct
import threading
import time

from field.robokit_evidence import require


def varint(buf, pos):
    result = 0
    for shift in range(0, 70, 7):
        require(pos < len(buf), 'Protobuf 数值被截断')
        octet = buf[pos]
        pos += 1
        if shift == 63:
            require(octet <= 1, 'Protobuf 数值溢出')
        result |= (octet & 127) << shift
        if not octet & 128:
            return result, pos
    raise ValueError('Protobuf 数值过长')


def fields(payload):
    """Yield field number, wire type, payload and original bytes to preserve unknown fields."""
    buf = memoryview(payload)
    pos = 0
    while pos < len(buf):
        start = pos
        code, pos = varint(buf, pos)
        number, wire = code >> 3, code & 7
        require(0 < number < 2**29 and wire in (0, 1, 2, 5), 'Protobuf 字段或类型无效')
        if wire == 0:
            _, end = varint(buf, pos)
        elif wire == 2:
            size, pos = varint(buf, pos)
            end = pos + size
        else:
            end = pos + (4 if wire == 5 else 8)
        require(end <= len(buf), 'Protobuf 字段被截断')
        yield number, wire, buf[pos:end], buf[start:end]
        pos = end


def numbers(data, wire, kind):
    width = struct.calcsize(kind)
    require(wire in (2, 1 if width == 8 else 5) and len(data) % width == 0, '点云数组格式无效')
    for (value,) in struct.iter_unpack('<' + kind, data):
        require(math.isfinite(value), '无效点云坐标')
        yield value


def interpret(payload, *, limit=2_000_000):
    require(0 < len(payload) <= limit, '扫图日志大小无效')
    name = ''
    beams = points = poses = raw = 0
    cloud = []
    for key, wire, data, _ in fields(payload):
        if key == 7:
            require(wire == 2 and len(data) <= 256, '激光名称无效')
            name = bytes(data).decode('utf8')
        if key == 6:
            require(wire == 2, '2D 测量结构无效')
            counts = [0, 0]
            for sub, typ, value, _ in fields(data):
                if sub in (4, 5):
                    counts[sub - 4] += sum(1 for _ in numbers(value, typ, 'd'))
                if sub in (1, 2, 3):
                    require(typ == 1 and math.isfinite(struct.unpack('<d', value)[0]), '里程数据损坏')
            require(counts[0] == counts[1], '距离和方向个数不一致')
            poses += 1
            beams += counts[0]
        if key == 10:
            require(wire == 2, '3D 测量结构无效')
            counts = [0, 0, 0]
            xyz = [[], [], []]
            remaining = 512 - len(cloud)
            for sub, typ, value, _ in fields(data):
                if sub in (2, 3, 4):
                    axis = sub - 2
                    for coord in numbers(value, typ, 'f'):
                        counts[axis] += 1
                        if len(xyz[axis]) < remaining:
                            xyz[axis].append(round(coord, 5))
                elif sub == 8:
                    require(typ == 2, '3D 原始数据类型无效')
                    raw += len(value)
            require(len(set(counts)) == 1, '三轴点云长度不一致')
            points += counts[0]
            cloud.extend(zip(*xyz))
    require(name or points or poses or raw, '未识别的扫图数据')
    return dict(laser=name, poses=poses, beams=beams, points3d=points, raw_bytes=raw, xyz=cloud)


class ScanLog:
    def __init__(self):
        self.lock = threading.Lock()
        self.listen = None
        self.worker = None
        self.reset()

    def reset(self):
        self.close()
        with self.lock:
            self.state = dict(received=0, invalid=0, protocol=None, bytes=0, beams=0, points3d=0)
            self.latest = b''

    def observe(self, packet, protocol):
        try:
            summary = interpret(packet)
        except (ValueError, ArithmeticError, struct.error) as exc:
            with self.lock:
                self.state['invalid'] += 1
                self.state['error'] = str(exc)[:160]
            return
        with self.lock:
            self.state['received'] += 1
            self.state['bytes'] += len(packet)
            self.state['beams'] += summary['beams']
            self.state['points3d'] += summary['points3d']
            self.state.update(protocol=protocol, latest=summary, at_ns=time.perf_counter_ns())
            self.latest = bytes(packet)

    def public(self):
        with self.lock:
            return dict(self.state)

    def subscribe(self, receiver, sender):
        require(receiver[0] == sender[0] == '127.0.0.1' and self.listen is None, 'UDP 扫图只用于隔离回环')
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            listener.bind(receiver)
            listener.settimeout(0.1)
        except OSError:
            listener.close()
            raise
        self.listen = listener

        def consume():
            while self.listen is listener:
                try:
                    payload, peer = listener.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    return
                if peer == sender and self.listen is listener:
                    self.observe(payload, 'UDP')

        self.worker = threading.Thread(target=consume, name='rk-udp-map-log', daemon=True)
        self.worker.start()

    def close(self):
        old = self.listen
        self.listen = None
        if old:
            old.close()
        if self.worker:
            self.worker.join(timeout=0.3)
            self.worker = None
