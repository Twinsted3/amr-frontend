"""Disposable vehicle simulator for testing the deployed site contract on loopback."""

import argparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import threading
import time


ACTIVE = {'accepted', 'executing'}


class FixturePeer:
    def __init__(self, identity, warehouse, travel_seconds):
        if not isinstance(warehouse, str) or not warehouse or not 0.5 <= travel_seconds <= 120:
            raise ValueError('测试车端需要仓库和 0.5 至 120 秒行驶时间')
        self.identity, self.site, self.travel = identity, warehouse, travel_seconds
        self.lock = threading.Lock()
        self.online = self.safety = self.control = True
        self.pose, self.current, self.loaded = [6.0, 5.0, 0.0], None, None
        self.fail_activation, self.stage = 0, {}
        self.goals, self.goal_requests, self.activations = {}, 0, []

    def _advance(self):
        if self.current is None:
            return
        goal = self.goals[self.current]
        elapsed = time.monotonic() - goal['start_time']
        progress = min(1., elapsed / self.travel)
        self.pose = [a + (b - a) * progress for a, b in zip(goal['start_pose'], goal['target'])]
        goal['state'] = 'succeeded' if progress == 1. else 'executing'
        goal['feedback'] = {'distance_remaining': round(math.dist(self.pose[:2], goal['target'][:2]), 3)}
        if progress == 1.:
            self.current = None

    @staticmethod
    def _receipt(goal):
        return {key: goal[key] for key in ('task_id', 'warehouse', 'map_version', 'state', 'feedback') if key in goal}

    def call(self, action, body=None):
        body = body or {}
        with self.lock:
            self._advance()
            if action == 'snapshot':
                warehouse, version = self.loaded or (None, None)
                return {'id': self.identity, 'site_warehouse': self.site, 'warehouse': warehouse, 'map_version': version,
                        'online': self.online, 'age_s': 0.0, 'stopped': self.current is None,
                        'localization_valid': self.online and self.loaded is not None, 'pose': self.pose,
                        'control_owned': self.control, 'driver_ready': self.online, 'safety_ready': self.safety,
                        'accepts_commands': True, 'navigation_ready': True, 'map_service_ready': True,
                        'goal_task_id': self.current, 'namespace': '测试车端',
                        'driver_state': {'driver_started': self.online, 'motor_ready': self.online,
                                         'terminal_stop': not self.safety}, 'diagnostics': {}}
            if action == 'metrics':
                return {'goal_requests': self.goal_requests, 'activations': list(self.activations),
                        'current': self.current, 'loaded': self.loaded}
            if action == 'scenario':
                if self.current and any(key in body for key in ('warehouse', 'fail_activation')):
                    raise ValueError('请先等待测试车辆停稳')
                for key in ('online', 'safety', 'control'):
                    if key in body:
                        setattr(self, key, bool(body[key]))
                if 'warehouse' in body:
                    self.site = body['warehouse']
                    self.loaded = None
                if 'fail_activation' in body:
                    self.fail_activation = int(body['fail_activation'])
                return {'ok': True}
            task_id = body.get('task_id')
            goal = self.goals.get(task_id)
            if action == 'query':
                return self._receipt(goal) if goal else None
            if action == 'cancel':
                if goal is None:
                    raise ValueError('测试车端没有此任务')
                if goal['state'] in ACTIVE:
                    if self.current != task_id:
                        raise ValueError('测试车端任务归属不一致')
                    goal['state'] = 'cancelled'
                    self.current = None
                return self._receipt(goal)
            if not (self.online and self.safety and self.control):
                raise ValueError('测试车端控制条件未满足')
            key = body['warehouse'], body['map_version']
            if key[0] != self.site:
                raise ValueError('测试车辆物理仓库不符')
            if action == 'stage':
                self.stage[key] = body['document']['header']['mapName']
                return {'ok': True}
            if action == 'activate':
                if self.current or key not in self.stage:
                    raise ValueError('测试车端在途或候选地图未预装')
                if self.fail_activation > 0:
                    self.fail_activation -= 1
                    raise ValueError('注入地图激活失败')
                self.loaded = key
                self.activations.append(key)
                return {'ok': True}
            if action == 'send':
                self.goal_requests += 1
                if goal:
                    if (goal['warehouse'], goal['map_version'], goal['target']) != (*key, body['pose']):
                        raise ValueError('测试车端收到重复但不等价的任务')
                    return self._receipt(goal)
                if self.current or key != self.loaded:
                    raise ValueError('测试车端在途或地图未生效')
                goal = self.goals[task_id] = {'task_id': task_id, 'warehouse': key[0], 'map_version': key[1],
                                              'state': 'accepted', 'target': body['pose'], 'start_pose': self.pose[:],
                                              'start_time': time.monotonic()}
                self.current = task_id
                return self._receipt(goal)
            raise ValueError('未知测试车端操作')


class FixtureAdapter:
    def __init__(self, request):
        self.request = request

    def snapshot(self):
        return self.request('snapshot')

    def send_goal(self, task_id, pose, warehouse, map_version):
        return self.request('send', dict(task_id=task_id, pose=pose, warehouse=warehouse, map_version=map_version))

    def query_goal(self, task_id):
        return self.request('query', {'task_id': task_id})

    def cancel_goal(self, task_id):
        return self.request('cancel', {'task_id': task_id})

    def stage_map(self, warehouse, map_version, document):
        self.request('stage', dict(warehouse=warehouse, map_version=map_version, document=document))

    def activate_map(self, warehouse, map_version):
        self.request('activate', dict(warehouse=warehouse, map_version=map_version))

    def close(self):
        pass


def create_direct_adapter(identity, options):
    peer = FixturePeer(identity, options.get('warehouse', 'WH-A'), float(options.get('travel_seconds', 10)))
    return FixtureAdapter(peer.call)


def create_http_adapter(identity, options):
    port = options.get('port', 18199)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('测试车端端口无效')

    def request(action, body=None):
        conn = HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('POST', '/' + action, json.dumps(body or {}), {'Content-Type': 'application/json'})
            reply = conn.getresponse()
            data = json.loads(reply.read(1_000_000))
            if reply.status != 200:
                raise ValueError(data.get('error', '测试车端请求失败'))
            return data
        finally:
            conn.close()

    return FixtureAdapter(request)


class FixtureHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 24_000_000 or self.headers.get_content_type() != 'application/json':
                raise ValueError('无效 JSON 请求')
            body = json.loads(self.rfile.read(length))
            result = self.server.peer.call(self.path.removeprefix('/'), body)
            code = 200
        except (ValueError, TypeError, KeyError) as error:
            result, code = {'error': str(error)}, 409
        response = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_request(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description='本机现场联调测试车端')
    parser.add_argument('--port', type=int, default=18199)
    parser.add_argument('--vehicle', default='QA-01')
    parser.add_argument('--warehouse', default='WH-A')
    parser.add_argument('--travel-seconds', type=float, default=10)
    args = parser.parse_args()
    with ThreadingHTTPServer(('127.0.0.1', args.port), FixtureHandler) as server:
        server.peer = FixturePeer(args.vehicle, args.warehouse, args.travel_seconds)
        print(f'测试车端 {args.vehicle} · {args.warehouse} · 127.0.0.1:{args.port}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
