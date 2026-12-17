"""Standalone loopback RoboKit lab vehicle. No dispatch imports or shared ledger."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import select
import socket
import socketserver
import struct
import threading
import time


class Vehicle:
    def __init__(self, speed=1., drop_reply=False, slot=None):
        raw = Path(__file__).with_name('robokit_bridge.smap' if slot else 'robokit_lab.smap').read_bytes()
        doc = json.loads(raw)
        self.points = {p['instanceName']: (p['pos']['x'], p['pos']['y']) for p in doc['advancedPointList']}
        self.edges = {(c['startPos']['instanceName'], c['endPos']['instanceName']) for c in doc['advancedCurveList']}
        self.lock = threading.RLock()
        self.speed, self.drop_reply = speed, drop_reply
        self.station = slot or 'LM7'
        self.x, self.y = self.points[self.station]
        self.angle = 0.
        self.last = time.monotonic()
        self.owner = None
        self.history, self.queue = {}, []
        self.finished = None
        self.calls = Counter()
        self.identity = dict(id='lab-device-' + (slot or '01'), vehicle_id='LAB-TCP-' + (slot or '01'), version='3.5-lab',
                             model='loopback-fork', current_map=doc['header']['mapName'],
                             current_map_md5=hashlib.md5(raw, usedforsecurity=False).hexdigest())
        self.alarms = dict(fatals=[], errors=[], warnings=[], notices=[])
        self.fork = dict(fork_height=.05, fork_auto_flag=True)
        self.emergency = dict(emergency=False, driver_emc=False, soft_emc=False)
        self.blocked = False
        self.loadmap_status = self.reloc_status = 1
        self.push_enabled = True
        self.sliding = False

    def moving(self):
        return bool(self.queue and self.history[self.queue[0]['task_id']] == 2 and not self.blocked)

    def tick(self):
        now = time.monotonic()
        distance = self.speed * (now - self.last)
        self.last = now
        while distance > 0 and self.moving():
            current = self.queue[0]
            x, y = self.points[current['id']]
            remaining = math.hypot(x - self.x, y - self.y)
            self.angle = math.atan2(y - self.y, x - self.x)
            if distance < remaining:
                self.station = ''
                self.x += (x - self.x) * distance / remaining
                self.y += (y - self.y) * distance / remaining
                break
            self.x, self.y, self.station = x, y, current['id']
            distance -= remaining
            self.finished = self.queue.pop(0)['task_id']
            self.history[self.finished] = 4
            if self.queue:
                self.history[self.queue[0]['task_id']] = 2

    def tasks(self, ids=None):
        if ids is None:
            ids = ([self.finished] if self.finished else []) + [t['task_id'] for t in self.queue]
        return {'task_status_list': [{'task_id': uid, 'status': self.history.get(uid, 404)} for uid in ids]}

    def station_rows(self):
        return [dict(id=k, x=x, y=y, r=0) for k, (x, y) in self.points.items()]

    def status(self):
        current = dict(locked=False)
        if self.owner:
            (host, port), name = self.owner
            current = dict(locked=True, ip=host, port=port, nick_name=name)
        moving = self.moving() or self.sliding
        return {
            1000: self.identity,
            1004: dict(x=self.x, y=self.y, angle=self.angle, confidence=.99, current_station=self.station),
            1005: dict(vx=self.speed if moving else 0, vy=0, w=0, is_stop=not moving),
            1006: dict(blocked=self.blocked, slowed=False),
            1007: dict(battery_level=.87, charging=False, manual_charge=False, auto_charge=False),
            1012: self.emergency, 1021: dict(reloc_status=self.reloc_status),
            1022: dict(loadmap_status=self.loadmap_status), 1028: self.fork, 1050: self.alarms,
            1060: current, 1300: {k: self.identity[k] for k in ('current_map', 'current_map_md5')},
            1301: dict(stations=self.station_rows()),
        }

    def push(self):
        with self.lock:
            self.tick()
            state = self.status()
            data = dict(vehicle_id=self.identity['vehicle_id'], current_lock=state[1060], loc_state=0,
                        task_status_package=self.tasks(), fork=self.fork,
                        create_on=datetime.now(timezone.utc).isoformat(timespec='milliseconds'))
            for kind in (1004, 1005, 1006, 1007, 1012, 1021, 1022, 1050, 1300):
                data.update(state[kind])
            return data

    def enqueue(self, moves):
        if not isinstance(moves, list) or not moves:
            return dict(ret_code=40001)
        start = self.queue[-1]['id'] if self.queue else self.station
        seen = set()
        for move in moves:
            if not isinstance(move, dict) or set(move) != {'id', 'source_id', 'task_id'}:
                return dict(ret_code=40001)
            uid, end = move['task_id'], move['id']
            if (not isinstance(uid, str) or not uid or uid in seen or uid in self.history
                    or not isinstance(end, str) or move['source_id'] != start or (start, end) not in self.edges):
                return dict(ret_code=40001)
            start = end
            seen.add(uid)
        for move in moves:
            self.history[move['task_id']] = 1 if self.queue else 2
            self.queue.append(move)
        if self.drop_reply:
            self.drop_reply = False
            return None  # Lose 13066 after accepting the complete list.
        return dict(ret_code=0)

    def request(self, channel, op, data, address):
        with self.lock:
            self.calls[op] += 1
            self.tick()
            if channel == 19204:
                if op == 1110:
                    return dict(task_status_package=self.tasks(data.get('task_ids')))
                return self.status().get(op, dict(ret_code=40001))
            if channel == 19207:
                if op == 4005 and self.owner is None and data.get('nick_name'):
                    self.owner = address, data['nick_name']
                    return dict(ret_code=0)
                if op == 4006 and self.owner and self.owner[0] == address and not self.queue:
                    self.owner = None
                    return dict(ret_code=0)
            if channel == 19206 and self.owner and self.owner[0][0] == address[0]:
                if op == 3066:
                    return self.enqueue(data.get('move_task_list'))
                if self.queue:
                    uid = self.queue[0]['task_id']
                    if op == 3067:
                        for entry in self.queue:
                            self.history[entry['task_id']] = 6
                        self.finished = self.queue[-1]['task_id']
                        self.queue.clear()
                    elif op == 3001 and self.history[uid] == 2:
                        self.history[uid] = 3
                    elif op == 3002 and self.history[uid] == 3:
                        self.history[uid] = 2
                    else:
                        return dict(ret_code=40001)
                    return dict(ret_code=0)
            return dict(ret_code=40020)


class Handler(socketserver.StreamRequestHandler):
    def send(self, seq, op, data, request=0):
        body = json.dumps(data, separators=(',', ':'), allow_nan=False).encode()
        self.wfile.write(struct.pack('>BBHIHHI', 90, self.server.version, seq, len(body), op, request, 0) + body)

    def stream(self, peer):
        seq, interval, options = 0, .1, {}
        while not self.server.stop.is_set():
            if peer.push_enabled:
                data = {k: v for k, v in peer.push().items()
                        if ('included_fields' not in options or k in options['included_fields'])
                        and k not in options.get('excluded_fields', [])}
                self.send(seq, 19301, data)
                seq = (seq + 1) & 65535
            if not select.select([self.connection], [], [], interval)[0]:
                continue
            raw = self.rfile.read(16)
            if len(raw) != 16:
                return
            marker, version, number, size, op, reserved = struct.unpack('>BBHIH6s', raw)
            if (marker, version, op, reserved) != (90, self.server.version, 9300, bytes(6)) or size > 8192:
                return
            options = json.loads(self.rfile.read(size))
            if (not isinstance(options, dict) or 'included_fields' in options and 'excluded_fields' in options
                    or not 50 <= options.get('interval', 100) <= 300):
                return
            peer.calls[9300] += 1
            interval = options.get('interval', 100) / 1000
            # A push already in flight can precede the config response.
            self.send(seq, 19301, peer.push())
            seq = (seq + 1) & 65535
            self.send(number, 19300, {'ret_code': 0}, op)

    def handle(self):
        peer = self.server.peer
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            if self.server.channel == 19301:
                self.stream(peer)
                return
            while not self.server.stop.is_set():
                raw = self.rfile.read(16)
                if len(raw) != 16:
                    break
                marker, version, seq, size, op, reserved = struct.unpack('>BBHIH6s', raw)
                limit = 16_000_000 if op == 4010 and self.server.channel == 19207 else 2_000_000
                if (marker, version, reserved) != (90, self.server.version, bytes(6)) or size > limit:
                    break
                data = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(data, dict):
                    break
                result = peer.request(self.server.channel, op, data, self.client_address)
                if result is None:
                    break
                if self.server.channel==19210 and op==6100 and data.get('real_time'):
                    # Binary data can race with the JSON reply on this port.
                    self.wfile.write(struct.pack('>BBHIH6s',90,version,0,3,17002,bytes(6))+bytes((255,0,13)))
                self.send(seq, op + 10000, result, op)
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        finally:
            with peer.lock:
                if self.server.channel == 19207 and peer.owner and peer.owner[0] == self.client_address:
                    peer.owner = None


class Lab:
    def __init__(self, base=29204, version=2, speed=1., drop_reply=False, slot=None):
        if not 20000 <= base <= 65438 or not 0 < speed <= 20 or version not in (1, 2):
            raise ValueError('模拟车参数无效')
        self.peer = Vehicle(speed, drop_reply, slot)
        self.peer.identity.update(netprotocol_version=str(version), version=f'3.{version+3}-lab')
        self.servers = []
        try:
            for channel in (19204, 19206, 19207, 19301):
                server = socketserver.ThreadingTCPServer(('127.0.0.1', base + channel - 19204), Handler)
                server.daemon_threads = True
                server.peer, server.stop = self.peer, threading.Event()
                server.channel, server.version = channel, version
                threading.Thread(target=server.serve_forever, args=(.05,), daemon=True).start()
                self.servers.append(server)
        except OSError:
            self.close()
            raise

    def close(self):
        for server in self.servers:
            server.stop.set()
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='独立 TCP 模拟车，仅监听 127.0.0.1')
    parser.add_argument('--base', type=int, default=29204)
    parser.add_argument('--slot', choices=('A', 'B'), help='双车共享路网中的车号和起始站')
    parser.add_argument('--version', type=int, default=2, choices=(1, 2))
    parser.add_argument('--speed', type=float, default=1.)
    parser.add_argument('--drop-reply', action='store_true', help='首单入队后断开导航连接，模拟丢失 13066')
    lab = Lab(**vars(parser.parse_args()))
    print(lab.peer.identity['vehicle_id'], 'ready', [s.server_address for s in lab.servers], flush=True)
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        pass
    finally:
        lab.close()
