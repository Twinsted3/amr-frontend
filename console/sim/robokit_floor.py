"""An optional fixture-side shared pallet rack. No planner or service connection."""
import json
from pathlib import Path
import threading


class PalletRack:
    def __init__(self, filename, zone=None):
        self.lock = threading.Lock()
        self.contents = json.loads(Path(filename).read_text(encoding='utf8'))
        if zone:
            self.contents = {k: v for k, v in self.contents.items() if k.startswith(zone)}
        self.revision = 0
        if (
            not isinstance(self.contents, dict)
            or not self.contents
            or any(
                not key or type(tag) is not int or not 0 < tag <= 2**31 - 1
                for key, tag in self.contents.items()
            )
            or len(set(self.contents.values())) != len(self.contents)
        ):
            raise ValueError('虚拟库位须配置唯一的正整数 RFID')
        self.initial = dict(self.contents)

    def snapshot(self):
        with self.lock:
            return dict(initial=self.initial, revision=self.revision, contents=dict(self.contents))

    def restore(self, saved):
        with self.lock:
            if saved['initial'] != self.initial or (
                saved['revision'] == self.revision and self.contents != saved['contents']
            ):
                raise ValueError('原始库位配置或货物记录与恢复数据不符')
            if saved['revision'] > self.revision:
                self.contents = saved['contents']
                self.revision = saved['revision']

    def verify(self, peers):
        tags = list(self.contents.values())
        for peer in peers:
            if peer.load != (peer.cargo is not None):
                raise ValueError('虚拟车货叉和标签不一致')
            if peer.load:
                tags.append(peer.cargo)
        if sorted(tags) != sorted(self.initial.values()):
            raise ValueError('虚拟车重启后标签重复或丢失，禁止启动')

    def contains(self, node):
        with self.lock:
            return node in self.contents

    def collect(self, node):
        with self.lock:
            if node in self.contents:
                self.revision += 1
            return self.contents.pop(node, None)

    def deposit(self, node, tag):
        with self.lock:
            if node in self.contents or tag in self.contents.values() or type(tag) is not int:
                return False
            self.contents[node] = tag
            self.revision += 1
            return True
