"""Save vehicle connection profiles and track each independent status feed."""

import sqlite3
from uuid import uuid4
from .telemetry import Telemetry, tcp_address


class Vehicles:
    vehicle_types = ('潜伏式', '叉车式', '牵引式')
    profile_query = '''
        SELECT v.id, v.vehicle_id, v.name, v.host, v.port,
            p.vehicle_type, p.brand, p.motor_brand, p.radar_brand, p.gateway_id, p.gateway_backed
        FROM vehicles v LEFT JOIN vehicle_profiles p ON p.id = v.id
    '''
    connection_modes = ('tcp',)
    table_sql = '''
        CREATE TABLE IF NOT EXISTS vehicles (
            id INTEGER PRIMARY KEY,
            vehicle_id TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            host TEXT,
            port INTEGER,
            CHECK ((host IS NULL) = (port IS NULL)),
            UNIQUE(host, port)
        )
    '''

    def __init__(self, dispatch):
        self.db = dispatch.db
        self.lock = dispatch.lock
        self.feeds = {}
        self.senders = {}
        with self.lock, self.db:
            self.db.execute(self.table_sql)
            self.db.execute('CREATE TABLE IF NOT EXISTS vehicle_sequence (id INTEGER PRIMARY KEY CHECK(id=1), last_id INTEGER NOT NULL)')
            self.db.execute('INSERT OR IGNORE INTO vehicle_sequence SELECT 1, COALESCE(MAX(id),0) FROM vehicles')
            self.db.execute('''
                CREATE TABLE IF NOT EXISTS vehicle_profiles (
                    id INTEGER PRIMARY KEY,
                    vehicle_type TEXT NOT NULL,
                    brand TEXT NOT NULL,
                    motor_brand TEXT NOT NULL,
                    radar_brand TEXT NOT NULL,
                    gateway_id TEXT,
                    gateway_backed INTEGER NOT NULL CHECK (gateway_backed IN (0, 1))
                )
            ''')

    @staticmethod
    def profile(row):
        profile = dict(zip(('id', 'vehicle_id', 'name', 'host', 'port'), row[:5]))
        if len(row) > 5 and row[5] is not None:
            profile.update(zip(('vehicle_type', 'brand', 'motor_brand', 'radar_brand', 'gateway_id', 'gateway_backed'), row[5:]))
        return profile

    def get_profile(self, vehicle):
        row = self.db.execute(self.profile_query + ' WHERE v.id=?', (vehicle,)).fetchone()
        return self.profile(row) if row else None

    @staticmethod
    def text(body, key, label, *, required=False):
        value = body.get(key, '')
        if not isinstance(value, str) or len(value.strip()) > 120 or (required and not value.strip()):
            raise ValueError(f'{label}须为 1 至 120 个字符' if required else f'{label}最多 120 个字符')
        return value.strip()

    def cas_profile(self, body):
        vehicle_type = body.get('vehicle_type')
        if vehicle_type not in self.vehicle_types:
            raise ValueError('请选择车辆类型')
        return (
            self.text(body, 'name', '车辆名称', required=True),
            vehicle_type,
            self.text(body, 'brand', '品牌', required=True),
            self.text(body, 'motor_brand', '电机品牌'),
            self.text(body, 'radar_brand', '雷达品牌'),
        )

    def address_gateway(self, host, port):
        return None

    def start_configured_feed(self, profile):
        return None

    def stop_feed(self, vehicle):
        feed = self.feeds.pop(vehicle, None)
        if feed is not None:
            feed.select('stopped')
        sender = self.senders.pop(vehicle, None)
        if sender:
            sender.close()

    def edit(self, vehicle, body):
        name, vehicle_type, brand, motor_brand, radar_brand = self.cas_profile(body)
        try:
            with self.lock:
                previous = self.get_profile(vehicle)
                if previous is None:
                    raise ValueError('车辆未登记')
                original_address = (previous['host'], previous['port'])
                if body.get('host') is None and body.get('port') is None and original_address == (None, None):
                    host, port = original_address  # keep older identity-bound ROS records editable
                elif body.get('host') == original_address[0] and body.get('port') == original_address[1]:
                    host, port = original_address  # preserve legacy simulation sample endpoint
                else:
                    host, port = tcp_address(body.get('host'), body.get('port'))
                gateway_id = self.address_gateway(host, port)
                bound_id = previous.get('gateway_id')
                # Legacy records that already used a configured gateway keep the original target.
                bound_id = bound_id or self.previous_gateway(previous)
                if bound_id and gateway_id and gateway_id != bound_id:
                    raise ValueError('该地址绑定了另一台车，车辆编号不可更换')
                with self.db:
                    self.db.execute('UPDATE vehicles SET name=?, host=?, port=? WHERE id=?',
                                    (name, host, port, vehicle))
                    self.db.execute('''
                        INSERT INTO vehicle_profiles VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET vehicle_type=excluded.vehicle_type, brand=excluded.brand,
                            motor_brand=excluded.motor_brand, radar_brand=excluded.radar_brand, gateway_id=excluded.gateway_id
                    ''', (vehicle, vehicle_type, brand, motor_brand, radar_brand, bound_id or gateway_id,
                          previous.get('gateway_backed', int(original_address == (None, None)))))
                if (host, port) != original_address:
                    self.stop_feed(vehicle)
                current = self.get_profile(vehicle)
                self.start_configured_feed(current)
                return current
        except sqlite3.IntegrityError as error:
            raise ValueError('该连接地址已登记') from error

    def previous_gateway(self, profile):
        return None

    def address(self, identity, body):
        return tcp_address(body.get('host'), body.get('port'))

    def prepare_sample(self, mode, profile):
        return None

    def add(self, body):
        metadata = self.cas_profile(body) if 'vehicle_type' in body else None
        if metadata:
            name, *attributes = metadata
            host, port = tcp_address(body.get('host'), body.get('port'))
            identity = f'AMR-{uuid4().hex}'
        else:
            name = self.text(body, 'name', '车辆名称', required=True)
            identity = self.text(body, 'vehicle_id', '车辆编号', required=True)
            host, port = self.address(identity, body)
        try:
            with self.lock:
                with self.db:
                    self.db.execute('UPDATE vehicle_sequence SET last_id=last_id+1 WHERE id=1')
                    vehicle = self.db.execute('SELECT last_id FROM vehicle_sequence WHERE id=1').fetchone()[0]
                    self.db.execute('INSERT INTO vehicles(id,vehicle_id,name,host,port) VALUES(?,?,?,?,?)',
                                    (vehicle, identity, name, host, port))
                    if metadata:
                        self.db.execute('INSERT INTO vehicle_profiles VALUES (?,?,?,?,?,?,?)',
                                        (vehicle, *attributes, self.address_gateway(host, port), 1))
                profile = self.get_profile(vehicle)
                self.start_configured_feed(profile)
                return profile
        except sqlite3.IntegrityError as error:
            raise ValueError('车辆编号或连接地址已登记') from error

    def command(self, vehicle, operation, mode='tcp'):
        if operation == 'connect' and mode not in self.connection_modes:
            raise ValueError('当前部署不支持该连接方式')
        with self.lock:
            profile = self.get_profile(vehicle)
            if profile is None:
                if operation == 'remove':
                    return {'id': vehicle, 'removed': True}
                raise ValueError('车辆未登记')
            if operation == 'remove':
                with self.db:
                    self.db.execute('DELETE FROM vehicle_profiles WHERE id=?', (vehicle,))
                    self.db.execute('DELETE FROM vehicles WHERE id=?', (vehicle,))
                self.stop_feed(vehicle)
                return {'id': vehicle, 'removed': True}
            feed = self.feeds.get(vehicle)
            if feed is None:
                feed = self.feeds[vehicle] = Telemetry()
            if operation == 'connect':
                sender = self.prepare_sample(mode, profile)
                feed.select('stopped')
                old=self.senders.pop(vehicle,None)
                if old:old.close()
                if sender:
                    self.senders[vehicle]=sender.start()
                    feed.select(mode, '127.0.0.1', sender.port, profile['vehicle_id'])
                else:feed.select('tcp', profile['host'], profile['port'], profile['vehicle_id'])
            else:
                feed.select('stopped')
                sender=self.senders.pop(vehicle,None)
                if sender:sender.close()
            return {**profile, 'telemetry': feed.snapshot()}

    def snapshot(self):
        with self.lock:
            rows = self.db.execute(self.profile_query + ' ORDER BY v.id').fetchall()
            return [{**self.profile(row), 'telemetry': self.feeds[row[0]].snapshot() if row[0] in self.feeds else None}
                    for row in rows]

    def exists(self, vehicle):
        with self.lock:
            return self.db.execute('SELECT 1 FROM vehicles WHERE id=?', (vehicle,)).fetchone() is not None

    def online(self, vehicle):
        with self.lock:
            feed = self.feeds.get(vehicle)
            return feed is not None and feed.snapshot()['online']

    def close(self):
        with self.lock:
            for feed in self.feeds.values():
                feed.stop.set()
            for sender in self.senders.values():sender.close()
            self.senders.clear()
