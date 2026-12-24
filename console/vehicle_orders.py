"""On-vehicle business queue, independent of route planning and simulator state.

Integration points: accept a business document through RoboKit transparent
data, expose the durable receipt to 1900, and interlock the first 3066
movement with the vehicle-issued ID. No timer or data write starts motion.
The controller owns this record and checkpoints it with its physical queue.
"""
from copy import deepcopy
import math
import re
import time
import uuid


FEATURE = 'business-order.v1'
SUBMISSION = 'business_order_v1'
RECEIPT = 'business_receipt_v1'


def valid(test):
    if not test:
        raise ValueError('车辆业务单与当前设备、地图或队列不一致')


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value)


def task_key():
    return 'q' + uuid.uuid4().hex[1:]


class VehicleOrders:
    """One independent waiting order in addition to the executing route."""

    def __init__(self):
        self.current = None
        self.closed = {}

    def export(self):
        return dict(current=self.current, closed=self.closed)

    def restore(self, record, vehicle):
        current, closed = record['current'], record['closed']
        valid(isinstance(closed, dict))
        if current is not None:
            valid(current['order']['vehicle'] == vehicle and current['state'] in ('waiting', 'released', 'withdrawn'))
            valid(re.fullmatch('q[0-9a-f]{31}', current['task_id']))
            valid((current['state'] == 'waiting') == (current['order']['request'] not in closed))
        self.current, self.closed = current, closed

    def pending(self):
        return bool(self.current and self.current['state'] == 'waiting')

    def status(self):
        if not self.current:
            return None
        return deepcopy({k: self.current[k] for k in ('order', 'task_id', 'state', 'sequence', 'stored_ns')})

    def receive(self, data, sequence, vehicle):
        """Consume a desired business record. A receipt is published only after checkpoint."""
        valid(type(sequence) is int and 0 <= sequence <= 65535)
        valid(isinstance(data, dict) and set(data) == {SUBMISSION})
        order = data[SUBMISSION]
        valid(isinstance(order, dict) and identifier(order.get('job')) and identifier(order.get('request')))
        valid(order.get('vehicle') == vehicle.identity['vehicle_id'])
        valid(order.get('map') and order['map'] == vehicle.identity['current_map_md5'])
        valid(type(order.get('map_id')) is int and order['map_id'] > 0)
        if order.get('withdrawn') is True:
            valid(self.current and order == dict(self.current['order'], withdrawn=True, task_id=self.current['task_id']))
            if self.current['state'] == 'withdrawn':
                return False
            valid(self.pending() and self.current['task_id'] not in vehicle.history)
            self.finish('withdrawn')
            return True
        if self.current and self.current['order']['request'] == order['request']:
            valid(self.current['order'] == order and self.pending())
            return False
        valid(not self.pending() and order['request'] not in self.closed)
        valid(set(order) == {'request', 'job', 'vehicle', 'map', 'map_id', 'kind', 'priority',
                             'pickup', 'target', 'exit', 'tag', 'predecessor', 'anchor',
                             'condition', 'origin', 'soc', 'pinned', 'first_goal'})
        valid(order['kind'] in ('move', 'return', 'transport'))
        valid(type(order['priority']) is int and order['priority'] in (-100, 0, 100))
        valid(type(order['pinned']) is bool)
        valid(type(order['soc']) in (float, int) and math.isfinite(order['soc']) and 0.20 <= order['soc'] <= 1)
        if order['anchor'] is None:
            valid(order['predecessor'] is None and order['condition'] == 'charge' and order['pinned']
                  and vehicle.station == order['origin'] and vehicle.soc < order['soc']
                  and not vehicle.queue and not vehicle.charging and not vehicle.attached
                  and not vehicle.load and vehicle.cargo is None and not vehicle.blocked)
        else:
            valid(identifier(order['predecessor']) and order['predecessor'] != order['job'])
            valid(identifier(order['anchor']) and vehicle.history.get(order['anchor']) in (1, 2, 3, 4))
            valid(order['anchor'] in vehicle.commands)
        valid(order['condition'] in ('charge', 'previous', 'delivery'))
        for goal in (order['origin'], order['target'], order['first_goal']):
            valid(identifier(goal) and vehicle.point_zones.get(goal) == vehicle.zone)
        valid(order['origin'] != order['first_goal'])
        if order['kind'] == 'transport':
            valid(type(order['tag']) is int and order['tag'] > 0)
            valid(order['pickup'] in vehicle.docks and order['target'] in vehicle.docks)
            valid(order['pickup'] != order['target'] and order['exit'] in vehicle.points)
            valid(all(vehicle.point_zones.get(k) == vehicle.zone for k in (order['pickup'], order['exit'])))
        else:
            valid(order['pickup'] is None and order['tag'] is None and order['exit'] is None)
            valid(order['first_goal'] == order['target'] and order['target'] not in vehicle.docks)
        if order['condition'] == 'charge':
            valid(order['pinned'])
        else:
            valid(vehicle.soc >= order['soc'])
        if order['condition'] == 'delivery':
            valid(order['kind'] == 'transport' and order['pickup'] == order['first_goal'])
        valid(not any(vehicle.emergency.values()) and not vehicle.alarms['fatals'] and not vehicle.alarms['errors'])
        valid(vehicle.loadmap_status == 1 and vehicle.reloc_status == 1 and not vehicle.scanning)
        self.current = dict(order=deepcopy(order), task_id=task_key(), state='waiting',
                            sequence=sequence, stored_ns=time.perf_counter_ns())
        if order['condition'] == 'charge' and vehicle.charging and vehicle.attached:
            self.current['power_on'] = vehicle.soc
        return True

    def power(self, on, level, arrival=None):
        if not self.pending() or self.current['order']['condition'] != 'charge':
            return
        if on:
            self.current.setdefault('power_on', level)
            if arrival:
                self.current.setdefault('charge_arrival', arrival)
        elif self.current.get('power_on', 1.0) < level and level >= 0.9:
            self.current['power_off'] = level

    def permit(self, moves, vehicle):
        """Only an actual, matching motion batch can consume the waiting order."""
        keys = [m['task_id'] for m in moves]
        bound = [k for k in keys if re.fullmatch(r'q[0-9a-f]{31}', k)]
        if not bound:
            # An unrelated UUID must not bypass the vehicle-issued task ID
            # or append this waiting order to a moving predecessor.
            if self.pending():
                order = self.current['order']
                same_route = (moves[0]['source_id'] == order['origin']
                              and moves[-1]['id'] == order['first_goal'])
                prior_unload = (order['condition'] == 'delivery' and vehicle.cargo == order['tag']
                                and moves[-1].get('operation') == 'ForkUnload')
                valid(not same_route or prior_unload)
            return False
        valid(self.pending() and bound == [keys[0]] and self.current['task_id'] == keys[0])
        order = self.current['order']
        valid(order['vehicle'] == vehicle.identity['vehicle_id'] and order['map'] == vehicle.identity['current_map_md5'])
        valid(not vehicle.queue and not vehicle.charging and not vehicle.attached and not vehicle.load)
        anchor = order['anchor'] or self.current.get('charge_arrival')
        valid(anchor and vehicle.cargo is None and vehicle.soc >= order['soc'] and vehicle.history.get(anchor) == 4)
        valid(vehicle.station == moves[0]['source_id'] == order['origin'] and moves[-1]['id'] == order['first_goal'])
        if order['condition'] == 'charge':
            valid(self.current.get('power_off', 0.0) >= 0.90)
            if order['anchor'] is None:
                valid(vehicle.history.get(vehicle.finished) == 4
                      and vehicle.commands.get(vehicle.finished, {}).get('id') == order['origin'])
        if order['condition'] == 'delivery':
            valid(vehicle.commands.get(vehicle.finished, {}).get('source_id') == order['pickup'])
            valid(vehicle.history.get(vehicle.finished) == 4)
            valid(vehicle.rack.snapshot()['contents'].get(order['pickup']) == order['tag'])
            valid(moves[-1].get('operation') == 'ForkLoad')
        if order['kind'] == 'transport':
            if order['first_goal'] == order['pickup']:
                valid(moves[-1].get('operation') == 'ForkLoad' and not any(m.get('operation') for m in moves[:-1]))
            else:
                valid(not any(m.get('operation') for m in moves))
        else:
            valid(not any(m.get('operation') for m in moves))
        return True

    def finish(self, state):
        valid(self.pending() and state in ('released', 'withdrawn'))
        self.current['state'] = state
        self.closed[self.current['order']['request']] = self.current['task_id']
