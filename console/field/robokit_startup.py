"""Operator-triggered, stationary fleet commissioning. Never steer or set poses here."""
from dataclasses import asdict
import math
import time
from field.robokit_evidence import matching_position, require


class FleetStartup:
    def deployment_view(self):
        if self.site:
            return dict(scope=self.scope, purpose=self.site.purpose, reference=self.site.reference,
                        maps=list(self.site.maps), orders=bool(self.cfg.get('business_orders')),
                        energy=asdict(self.energy_limits) if self.scope == 'workshop' else None,
                        warehouse=self.cfg['warehouse'], map_id=self.mid, pending=self.pending,
                        motion=self.motion, revision=self.revision)
        if not self.writable:
            return dict(scope='observe', purpose='rehearsal' if self.simulated else 'field',
                        warehouse=self.cfg['warehouse'], map_id=self.mid, pending=self.pending,
                        motion=False, revision=self.revision, maps=[], orders=False)

    def reload_maps(self, body):
        from field.robokit_deployment import SiteConfig, canonical
        from field.robokit_site import read_config, same_map

        with self.lock:
            self.fence()
            require(self.scope == 'workshop' and not self.pending and not self.scan
                    and set(body) == {'deployment', 'confirm'} and body['confirm'] is True
                    and canonical(body['deployment']) == canonical(self.deployment_view()),
                    '核准单、图版或切图状态已变化')
            # The browser can request a re-read, never choose a file, sign off
            # an approval, retire a map or change the active operating envelope.
            updated = SiteConfig(dict(self.site), read_config(self.site.source))
            require(updated.scope == self.scope and updated.purpose == self.site.purpose
                    and updated.reference != self.site.reference
                    and updated.maps.keys() > self.site.maps.keys()
                    and all(same_map(updated.maps[n], old) for n, old in self.site.maps.items()),
                    '仅可按新核准单新增图名，禁止替换现有地图、车辆或参数')
            self.event('*', 'map-approval', dict(previous=self.site.reference, current=updated.reference,
                                                added=sorted(updated.maps.keys() - self.site.maps.keys())))
            self.site.reference = updated.reference
            self.site.maps = updated.maps
            return self.deployment_view()

    def location_request(self, unit, station=None, pose=None):
        """Journal the request before 2002 or 2004. A retry only reads the original placement."""
        cancel = station is None
        if self.location and not cancel:
            require(self.location['station'] == station, '本车有未核实的原定位，不允许改站')
            return self.check_location(unit)
        if self.location and self.location['cancel']:
            return self.check_location(unit)
        p = unit.guard(loaded=False)
        self.verify_map(unit, p, loc=False)
        pending = dict(vehicle=unit.name, map_id=self.mid, token=self.tokens[unit.name],
                       station=station, pose=pose, cancel=cancel, sample=p['create_on'])
        self.persist(rk_location=pending)
        self.location = pending
        self.event(unit.name, 'cancel_loc' if cancel else 'locate', pose or {})
        try:
            if cancel:
                unit.wire.call(2004)
            else:
                unit.wire.call(2002, pose)
        except (ValueError, OSError) as exc:
            self.event(unit.name, 'location-unverified', str(exc))
            raise ValueError('定位指令应答未确认，保留原请求，请在原车复核定位') from exc
        return self.check_location(unit)

    def check_location(self, unit):
        item = self.location
        require(item and item['vehicle'] == unit.name and item['map_id'] == self.mid
                and item['token'] == self.tokens[unit.name], '请回到原车及原图版复核定位')
        deadline = time.monotonic() + 1.5
        while True:
            count = unit.wire.count
            p = unit.guard(loaded=False)
            self.verify_map(unit, p, loc=False)
            code = unit.wire.call(1021).get('reloc_status')
            expected = 0 if item['cancel'] else 1
            ok = (p.get('create_on') != item['sample'] and type(code) is int and code == expected
                  and type(p.get('reloc_status')) is int and p['reloc_status'] == expected)
            actual = None
            if ok and not item['cancel']:
                live = unit.wire.call(1004)
                pose = item['pose']
                actual = [live.get(k) for k in ('x', 'y', 'angle')]
                ok = (matching_position(p, live) and p['current_station'] == item['station']
                      and math.dist(actual[:2], [pose['x'], pose['y']]) < 0.08
                      and abs(math.remainder(pose['angle']-actual[2], math.tau)) < 0.1)
                if ok:
                    self.verify_map(unit, p)
                    self.verify_active(unit)
            if ok:
                self.persist(rk_location={})
                self.location = {}
                self.event(unit.name, 'location-cancelled' if item['cancel'] else 'location-verified',
                           item['station'] or '')
                return dict(confirmed=True, readback=not item['cancel'], pose=actual, reloc_status=code,
                            detail='推送与主动回读一致')
            if time.monotonic() >= deadline or not unit.wire.wait_sample(count, deadline):
                return dict(confirmed=False, readback=False, reloc_status=code, pose=actual,
                            detail='等待车端定位、停稳和图版一致。可按原请求复核，不重发')

    def check_waiting_orders(self, unit, jobs):
        if not self.site:
            return
        from field.robokit_onboard import capable, check_waiting_inventory
        if self.cfg.get('business_orders') or capable(unit.info):
            require('io' in unit.caps.interfaces and capable(unit.info), '须先在原车核对车端业务队列能力')
            check_waiting_inventory(unit.wire.call(1900), unit.name, jobs)

    def check_controller(self, name):
        unit = self.units.get(name)
        if not unit:
            return dict(id=name, ready=False, detail='本车已断开')
        with unit.serial:
            try:
                p = unit.guard(own=False, loaded=False)
                self.check_waiting_orders(unit, ())
                lock = unit.wire.call(1060)
                owned = unit.owned(lock) and unit.owned(p.get('current_lock'))
                free = lock.get('locked') is False and p.get('current_lock', {}).get('locked') is False
                require(owned or free, '已有控制方或推送与查询不一致')
                return dict(id=name, ready=True, owned=owned, version=unit.info['version'],
                            station=p.get('current_station'), detail='本服务持有' if owned else ('可申请控制权' if self.writable else '未占用，本站只读'))
            except (ValueError, OSError, AttributeError, TypeError, KeyError) as error:
                return dict(id=name, ready=False, version=unit.info.get('version'),
                            detail=str(error)[:200] or '状态回读失败')

    def startup(self, body):
        with self.lock:
            op = body.get('op')
            require((self.site or op == 'inspect' and not self.writable)
                    and not self.error and not self.stop.is_set(), '本部署未启用整队核对')
            require(op in ('inspect', 'acquire', 'release') and set(body) == (
                {'op'} if op == 'inspect' else {'op', 'deployment', 'confirm'}
            ), '只允许核对、明确申请或释放本车队控制权')
            require(not self.busy and not self.open_jobs() and not self.scan and not self.fork_request
                    and not self.device_intent and not self.road_holds, '存在在途任务、扫图或未决控制，禁止整队调试')
            if op != 'inspect':
                self.fence()
                from field.robokit_deployment import canonical
                require(self.scope == 'workshop' and body['confirm'] is True
                        and canonical(body['deployment']) == canonical(self.deployment_view()),
                        '须在最新核准单和车辆清单上确认操作')
            # Read the whole fleet before the first 4005/4006. A foreign owner or
            # an unhealthy device prevents every write, including to healthy peers.
            rows = list(self.pool.map(self.check_controller, self.roster))
            passed = all(row['ready'] for row in rows)
            changed = []
            if op != 'inspect' and passed:
                for row in rows:
                    name = row['id']
                    if row['owned'] == (op == 'acquire'):
                        continue
                    try:
                        # Re-use the normal per-vehicle control path. Never steal
                        # ownership or retry an indeterminate write.
                        check = self.check_controller(name)
                        require(check['ready'] and check['owned'] == row['owned'], '控制权或车辆状态已变化')
                        reply = self._operate(dict(op=op, vehicle=name))
                        require(reply.get('owned') is (op == 'acquire'), '控制权回读不符')
                        row.update(owned=reply['owned'], detail='已确认持有' if reply['owned'] else '已确认释放')
                        changed.append(name)
                    except (ValueError, OSError, TypeError, KeyError) as error:
                        row.update(ready=False, detail='停止后续操作，请重新核对。' + str(error)[:200])
                        passed = False
                        break
            if op != 'inspect':
                self.event('*', 'fleet-' + op, dict(confirmed=changed, complete=passed))
            return dict(op=op, complete=passed, changed=changed, rows=rows)
