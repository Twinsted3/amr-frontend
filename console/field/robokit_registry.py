"""Revisioned local roster. Browsers never supply addresses or wire commands."""
import copy
import time
from http.client import HTTPConnection, HTTPException
from contextlib import closing
import struct

from common.telemetry import now
from field.robokit_evidence import load_matches, scan_state, require, stationary


class Registry:
    def load_registry(self, state):
        self.catalog = {r['id']: r for r in self.cfg['vehicles'] + self.cfg.get('reserve', [])}
        initial = {r['id']: dict(alias=r['id'], connected=True, enabled=True) for r in self.cfg['vehicles']}
        self.roster = state.setdefault('rk_roster', initial)
        self.revision = state.setdefault('rk_revision', 1)
        require(self.roster and set(self.roster) <= self.catalog.keys(), '车辆清单与受信配置不一致')
        require(self.lab or self.scope == 'workshop' or not self.motion or len(self.roster) == 1,
                '未核准的现场运动部署只允许单车清单')
        require(not self.scope or set(self.roster) == self.catalog.keys(), '现场清单与核准单不符')
        if self.cfg.get('reserve') or 'rk_reserve' in state:
            require(
                state.setdefault('rk_reserve', self.cfg.get('reserve', [])) == self.cfg.get('reserve', []),
                '备用设备清单与运行库不一致',
            )

    def roster_view(self):
        return dict(
            revision=self.revision, entries=copy.deepcopy(self.roster), catalog=list(self.catalog.values())
        )

    def manage(self, body):
        from field.robokit_site import Unit, idle_queue

        with self.lock:
            self.fence()
            require(not self.pending and not self.scan, '扫图或切图中不能改动车辆')
            require(
                set(body) <= {'op', 'id', 'alias', 'revision', 'profile'}
                and ('profile' not in body or body.get('op') in ('add', 'edit'))
                and type(body.get('revision')) is int
                and body['revision'] == self.revision,
                '清单已更新，请刷新后重试',
            )
            name = body.get('id')
            op = body.get('op')
            require(not self.scope or op not in ('add', 'remove'), '请按新车队重新核准设备清单')
            require(isinstance(name, str) and name in self.catalog, '设备不在本地受信清单')
            roster = copy.deepcopy(self.roster)
            unit = self.units.get(name)
            record = roster.get(name)
            replacement = None
            if op in ('add', 'edit'):
                alias = body.get('alias', name)
                require(
                    isinstance(alias, str)
                    and 0 < len(alias.strip()) <= 48
                    and not any(ord(c) < 32 for c in alias),
                    '车辆名称无效',
                )
                require(
                    not any(k != name and v['alias'] == alias.strip() for k, v in roster.items()), '车辆名称已存在'
                )
                if op == 'add':
                    require(not record and not self.mid, '仅可在首次应用地图前添加未登记的设备')
                    require(self.lab or not self.motion, '现场运动部署不可扩充车辆清单')
                    record = roster[name] = dict(connected=False, enabled=False)
                require(record, '未登记车辆')
                if 'profile' in body:
                    profile = body['profile']
                    require(
                        isinstance(profile, dict)
                        and set(profile) == {'brand', 'motor_brand', 'radar_brand'}
                        and all(
                            isinstance(v, str) and len(v) <= 120 and all(ord(c) >= 32 for c in v)
                            for v in profile.values()
                        ),
                        '车辆档案字段无效',
                    )
                    record['profile'] = {k: v.strip() for k, v in profile.items()}
                record['alias'] = alias.strip()
            elif op == 'connect':
                require(record and not unit, '车辆未登记或已连接')
                replacement = Unit(self.catalog[name], self.writable, self.cfg['mode'], self.site)
                record.update(connected=True, enabled=False)
            elif op == 'remove':
                require(
                    record and not unit and not self.mid and not record['enabled'] and len(roster) > 1,
                    '只可移除建图前已断开且未纳入调度的档案，至少保留一辆',
                )
                del roster[name]
            else:
                require(unit and op in ('include', 'exclude', 'disconnect'), '请先连接所选车辆')
                if op == 'include':
                    require(self.motion, '未授权自动调度')
                    p = unit.guard()
                    self.verify_map(unit, p)
                    require(
                        load_matches(p.get('fork'))
                        and p.get('current_station') in self.geometry['stations']
                        and self.at(p, p['current_station']),
                        '请先确认空载及停靠位置',
                    )
                    record['enabled'] = True
                elif op == 'exclude':
                    record['enabled'] = False
                else:
                    require(not record['enabled'], '请先退出调度')
                    try:
                        p = unit.observe()
                    except (ValueError, OSError):
                        require(not self.mid and not unit.wire.sockets, '离线或未确认控制权时保留当前连接')
                    else:
                        require(
                            stationary(p) and idle_queue(p) and unit.wire.call(1060).get('locked') is False,
                            '请先确认停稳、清队及释放控制权',
                        )
                    record['connected'] = False
            try:
                with self.dispatch.lock, self.db:
                    state = self.dispatch.state()
                    state.update(rk_revision=self.revision + 1, rk_roster=roster)
                    self.dispatch.store_state(state)
                    self.db.execute(
                        'INSERT INTO rk_events(at,vehicle,job,event,detail) VALUES(?,?,?,?,?)',
                        (now(), name, '', 'roster-' + op, str(self.revision + 1)),
                    )
            except Exception:
                if replacement:
                    replacement.wire.close()
                raise
            self.revision += 1
            self.roster = roster
            if replacement:
                self.units[name] = replacement
            if op == 'disconnect':
                self.units.pop(name).wire.close()
            return self.roster_view()

    def preview(self, name):
        # Only the fixed device endpoint. No proxy, redirect, user-supplied URL or authentication forwarding.
        with self.lock:
            require(self.cfg.get('scan_preview', self.lab), '本部署未启用扫图图像')
            require(self.scan.get('vehicle') == name and self.scan.get('state') == 'scanning', '没有正在进行的本车扫图')
            u = self.units[name]
            p = u.observe()
            require(u.owned(p.get('current_lock')) and scan_state(p) in (1, 2), '扫图或控制权未确认')
            row = u.row
            scan = self.scan
        try:
            with closing(
                HTTPConnection(row['host'], row['base'] + 9 if self.simulated else 9301, timeout=1.5)
            ) as client:
                client.request('GET', '/slam')
                response = client.getresponse()
                require(
                    response.status == 200 and response.headers.get_content_type() == 'image/png',
                    '未收到 PNG 图像',
                )
                data = response.read(4_000_001)
        except (OSError, HTTPException) as e:
            raise ValueError('预览通道不可用，请核对控制器的 HTTP 9301 服务') from e
        require(
            33 <= len(data) <= 4_000_000
            and data[:8] == bytes.fromhex('89504E470D0A1A0A')
            and data[12:16] == b'IHDR'
            and all(0 < n <= 4096 for n in struct.unpack('>II', data[16:24])),
            '扫图画面大小或格式错误',
        )
        with self.lock:
            require(self.scan is scan and scan.get('state') == 'scanning', '本次扫图已结束')
        return data
