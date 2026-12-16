"""Independent RoboKit commissioning peer. Only simulated appliances on loopback."""
import argparse
import hashlib
import json
import math
import select
import socketserver
import threading
import time
from pathlib import Path

if __package__:
    from .robokit_peer import Handler, Vehicle
else:
    from robokit_peer import Handler, Vehicle


def scan_map():
    points = [{'x': i / 10, 'y': y} for i in range(-20, 201) for y in (-3, 12)]
    points += [{'x': x, 'y': i / 10} for i in range(-30, 121) for x in (-2, 20)]
    return {'header': {'mapName': 'scan_01', 'version': '1.0.6', 'resolution': .05},
            'normalPosList': points, 'advancedPointList': [], 'advancedCurveList': []}


class Controller(Vehicle):
    def __init__(self, number, version, speed, drop_reply=False):
        super().__init__(speed, drop_reply)
        self.identity = {'id': f'DEV-{number}', 'vehicle_id': f'V{number}', 'model': 'SFL-CDD20-Y',
                         'version': f'3.{version+3}.0', 'netprotocol_version': 'v1.2.0',
                         'current_map': '', 'current_map_md5': ''}
        self.station = ''
        self.points, self.edges, self.maps = {}, set(), {}
        self.x = self.y = self.angle = 0.
        self.reloc_status = self.loadmap_status = 0
        self.scanning = False
        self.build_at = self.jog_until = 0.
        self.soc, self.charging, self.attached = .85, False, False
        self.fork.update(fork_pressure_actual=0., fork_height=.085)
        self.reverse=set()
        self.operations = []
        self.load = False
        self.delay = 0.

    def tasks(self, ids=None):
        reply = super().tasks(ids)
        if self.queue:
            reply.update(source_name=self.queue[0]['source_id'], target_name=self.queue[0]['id'])
        return reply

    def tick(self):
        now = time.monotonic()
        if self.charging:
            self.soc = min(1., self.soc + (now-self.last)*.12)
        if self.last < self.jog_until:
            dt = min(now, self.jog_until)-self.last
            self.angle += self.turn*dt
            self.x += self.velocity*dt*math.cos(self.angle)
            self.y += self.velocity*dt*math.sin(self.angle)
            self.station = ''
        pending = self.queue[:]
        if self.emergency['soft_emc'] or self.blocked:
            self.last = now
            return
        super().tick()
        if pending and (self.moving() or not self.queue):
            move=self.queue[0] if self.queue else pending[-1]
            if (move['source_id'],move['id']) in self.reverse:
                self.angle=math.remainder(self.angle+math.pi,math.tau)
        for segment in pending:
            if self.history[segment['task_id']] != 4:
                break
            self.soc = max(0, self.soc-.001)
            op = segment.get('operation')
            if op:
                self.operations.append((segment['task_id'], op))
                self.load = op == 'ForkLoad'
                self.fork.update(fork_height=segment['end_height'], fork_pressure_actual=250. if self.load else 0.)
            self.attached = self.types[segment['id']] == 'ChargePoint'

    def status(self):
        s = super().status()
        s[1300]['maps'] = list(self.maps)
        s[1301]['stations'] = [dict(id=k, x=x, y=y, r=self.angles[k]) for k, (x,y) in self.points.items()]
        s[1007].update(battery_level=self.soc, charging=self.charging, auto_charge=self.attached,
                       current=20. if self.charging else 0.)
        if self.jog_until > time.monotonic():
            s[1005].update(is_stop=False, vx=self.velocity, w=self.turn)
        s[1025] = {'slam_status': int(self.scanning)}
        return s

    def push(self):
        with self.lock:
            return dict(super().push(), slam_status=int(self.scanning))

    def enqueue(self, moves):
        if (not self.reloc_status or self.scanning or self.charging or self.emergency['soft_emc']
                or self.blocked or not isinstance(moves, list) or not moves or self.queue):
            return {'ret_code': 40001}
        start, seen, loaded = self.station, set(), self.load
        for m in moves:
            if not isinstance(m, dict):
                return {'ret_code': 40001}
            target, uid = m.get('id'), m.get('task_id')
            if (not isinstance(uid,str) or not uid or uid in seen or uid in self.history
                    or m.get('source_id') != start or (start,target) not in self.edges):
                return {'ret_code': 40001}
            if 'operation' in m:
                if (self.types[target] != 'ActionPoint' or m is not moves[-1]
                        or m['operation'] != ('ForkUnload' if loaded else 'ForkLoad')
                        or not .08 <= m.get('end_height', -1) <= 1.6):
                    return {'ret_code': 40001}
            start = target
            seen.add(uid)
        for m in moves:
            self.history[m['task_id']] = 1 if self.queue else 2
            self.queue.append(m)
        if self.drop_reply:
            self.drop_reply = False
            return None
        return {'ret_code': 0}

    def request(self, channel, op, data, address):
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.tick()
            if channel == 19204 and op == 1025:
                result = self.status()[1025]
                if data.get('return_resultmap'):
                    result['resultmap'] = (json.dumps(scan_map()) if self.build_at and
                                           time.monotonic() >= self.build_at else '')
                return result
            if channel == 19207 and op == 4011:
                return self.maps.get(data.get('map_name'), {'ret_code': 40051})
            if channel == 19204 or op in (4005, 4006) or channel == 19206:
                return super().request(channel, op, data, address)
            self.calls[op] += 1
            bad = {'ret_code': 40001}
            if not self.owner or self.owner[0][0] != address[0]:
                return {'ret_code': 40020}
            if channel == 19210 and op == 6004:
                self.emergency['soft_emc'] = data['status']
                self.jog_until = 0
                return {}
            if self.queue:
                return bad
            if channel == 19210 and op == 6100 and not self.scanning and data == {'slam_type': 1, 'real_time': False}:
                self.scanning, self.build_at = True, 0
            elif channel == 19210 and op == 6101 and self.scanning:
                self.scanning, self.build_at = False, time.monotonic()+.35
            elif channel == 19207 and op == 4010 and 'header' in data:
                name = data['header']['mapName']
                if self.scanning or name in self.maps:
                    return bad
                self.maps[name] = data
            elif channel == 19205 and op == 2022 and data.get('map_name') in self.maps:
                name = data['map_name']
                doc = self.maps[name]
                self.points = {p['instanceName']: (p['pos']['x'], p['pos']['y']) for p in doc['advancedPointList']}
                self.angles = {p['instanceName']: p.get('dir', 0) for p in doc['advancedPointList']}
                self.types = {p['instanceName']: p['className'] for p in doc['advancedPointList']}
                self.reverse={(e['startPos']['instanceName'],e['endPos']['instanceName'])
                              for e in doc['advancedCurveList'] if any(p.get('key')=='direction' and
                              p.get('int32Value')==1 for p in e.get('property',[]))}
                self.edges = {(e['startPos']['instanceName'], e['endPos']['instanceName'])
                              for e in doc['advancedCurveList']}
                self.identity.update(current_map=name, current_map_md5=hashlib.md5(
                    json.dumps(doc,sort_keys=True).encode(),usedforsecurity=False).hexdigest())
                self.station, self.loadmap_status, self.reloc_status = '', 1, 0
            elif channel == 19205 and op == 2002 and self.points:
                xy = (data.get('x', self.x), data.get('y', self.y))
                key = min(self.points, key=lambda k: math.dist(xy,self.points[k]))
                if math.dist(xy,self.points[key]) > .09:
                    return bad
                self.x, self.y = self.points[key]
                self.angle, self.station, self.reloc_status = data.get('angle', self.angles[key]), key, 1
            elif channel == 19205 and op == 2004:
                self.reloc_status = 0
            elif channel == 19205 and op == 2000:
                self.jog_until = 0
            elif channel == 19205 and op == 2010 and not self.emergency['soft_emc']:
                self.velocity, self.turn = data['vx'], data['w']
                self.jog_until = time.monotonic()+data['duration']/1000
            elif channel == 19210 and op == 6040 and .08 <= data.get('height',-1) <= 1.6:
                self.fork['fork_height'] = data['height']
            elif channel == 19210 and op == 6041:
                pass
            elif channel == 19210 and op == 6005 and self.attached:
                self.charging = data['status']
            else:
                return bad
            return {'ret_code': 0}


class Station:
    def __init__(self, base, number=1, version=2, speed=1., drop_reply=False):
        if not 20000 <= base <= 65438 or not 0 < speed <= 20 or version not in (1,2):
            raise ValueError('模拟车参数无效')
        self.peer = Controller(number, version, speed, drop_reply)
        self.servers = []
        self.stop = threading.Event()
        try:
            for port in (19204,19205,19206,19207,19210,19301):
                s = socketserver.ThreadingTCPServer(('127.0.0.1',base + port-19204), Handler)
                s.daemon_threads = True
                s.peer, s.stop, s.channel, s.version = self.peer, self.stop, port, version
                s.timeout = .15
                self.servers.append(s)
            self.listener=threading.Thread(target=self.serve,daemon=True)
            self.listener.start()
        except Exception:
            self.close()
            raise

    def serve(self):
        while not self.stop.is_set():
            for server in select.select(self.servers,[],[],.15)[0]:
                server.handle_request()

    def close(self):
        self.stop.set()
        if hasattr(self,'listener'):
            self.listener.join()
        for server in self.servers:
            server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='隔离环境无图 TCP 控制器')
    parser.add_argument('--base', type=int, default=24004)
    parser.add_argument('--first',type=int,default=1)
    parser.add_argument('--count', type=int, default=1)
    parser.add_argument('--version', type=int, choices=(1,2), default=2)
    parser.add_argument('--speed', type=float, default=1.)
    parser.add_argument('--drop-reply', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.count <= 100:
        parser.error('车辆数须为 1 至 100')
    peers = [Station(args.base+100*i, args.first+i, args.version, args.speed, args.drop_reply)
             for i in range(args.count)]
    print(f'{len(peers)} controllers ready on loopback', flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        for peer in peers:
            peer.close()
