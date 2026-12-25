"""Fixture laser samples using explicit protobuf tags. No service dependencies."""
import io
import json
import math
import struct
import time
import zipfile


def block(number, value):
    n = len(value)
    if n >= 16384:
        raise ValueError('fixture packet too large')
    encoded = bytes([n]) if n < 128 else bytes([128 + n % 128, n // 128])
    return bytes([8 * number + 2]) + encoded + value


def returns_3d():
    # A local range fixture: walls around the sensor and two rows of shelves.
    segments = [(-8, -6, 8, -6, 3), (8, -6, 8, 6, 3), (8, 6, -8, 6, 3), (-8, 6, -8, -6, 3)]
    for sign in (-1, 1):
        for start, end in ((-6, -2), (1, 6)):
            height = 1.4 if start < 0 else 0.75
            segments.append((start, sign * 3, end, sign * 3, height))
            for x in (start, end):
                segments.append((x, sign * 3, x, sign * 4.5, height))
    for height in (0.55, 1.12, 1.75):
        for i in range(160):
            a = i * math.tau / 160
            vx, vy = math.cos(a), math.sin(a)
            nearest = 20.0
            for x, y, u, v, h in segments:
                if h < height:
                    continue
                det = vx * (v - y) - vy * (u - x)
                if abs(det) < 1e-8:
                    continue
                length = (x * (v - y) - y * (u - x)) / det
                fraction = (x * vy - y * vx) / det
                if 0 < length < nearest and 0 <= fraction <= 1:
                    nearest = length
            yield vx * nearest, vy * nearest, height


def sample(peer, *, stream=False):
    if peer.scan_type in (3, 4):
        row = b'\x09' + struct.pack('<d', time.time())
        axes = list(zip(*returns_3d())) if stream else [(1.0, 2.0, 3.0), (-1.0, 0.0, 2.0), (0.25, 0.3, 1.1)]
        for index, values in enumerate(axes, 2):
            row += block(index, struct.pack(f'<{len(values)}f', *values))
        return b'\x3a\x05lidar' + block(10, row)
    pose = b''.join(
        bytes((8 * i + 1,)) + struct.pack('<d', val) for i, val in enumerate((peer.x, peer.y, peer.angle), 1)
    )
    return (
        block(
            6,
            pose + block(4, struct.pack('<3d', 2.0, 3.1, 2.5)) + block(5, struct.pack('<3d', -0.3, 0.0, 0.3)),
        )
        + b'\x3a\x05laser'
    )


def recordings(peer):
    title = time.strftime('robokit_%Y-%m-%d_%H-%M-%S')
    items = {}
    for n in range(2):
        stem = title + '.' + str(n)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(stem + '.rawmap', sample(peer))
        items[stem + '.zip'] = buf.getvalue()
    return items


def inspect_archive(payload):
    # Independent acceptance rules. No filesystem extraction.
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if sorted(archive.namelist()) != ['0.3dsmap', '0.smap', 'info.json']:
            raise ValueError('wrong entries')
        if any(x.file_size > 16_000_000 or x.flag_bits & 1 for x in archive.infolist()):
            raise ValueError('invalid map payload')
        if not json.loads(archive.read('info.json'))['zipName']:
            raise ValueError('zipName missing')
        doc = json.loads(archive.read('0.smap'))
        data = archive.read('0.3dsmap')
        if len(data) < 4 or b'\x12' not in data or doc['header']['mapName'].encode() not in data:
            raise ValueError('3D header not bound')
        return doc
