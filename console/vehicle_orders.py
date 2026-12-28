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
ADDITIONAL = 'other_business_receipts_v1'
QUEUE = 'business_queue_v1'
DEPTH = 3
POWER_CONDITIONS = ('charge', 'previous_charge')


def valid(test):
    if not test:
        raise ValueError('车辆业务单与当前设备、地图或队列不一致')


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value)


def task_key():
    return 'q' + uuid.uuid4().hex[1:]


class VehicleOrders:
    """One executing navigation plus a bounded chain of verified waiting orders."""

    def __init__(self):
        self.current = None
        self.others = []
        self.closed = {}

    def export(self):
        return dict(current=self.current, others=self.others, closed=self.closed)

    def restore(self, record, vehicle):
        current, closed, others = record['current'], record['closed'], record.get('others', [])
        valid(isinstance(closed, dict) and isinstance(others, list) and (current or not others))
        rows = [current, *others] if current else []
        valid(len({r['task_id'] for r in rows}) == len({r['order']['request'] for r in rows}) == len(rows))
        valid(sum(r['state']=='waiting' for r in rows) <= DEPTH)
        for row in rows:
            valid(row['order']['vehicle'] == vehicle and row['state'] in ('waiting', 'released', 'withdrawn'))
            valid(re.fullmatch(r'q[0-9a-f]{31}', row['task_id']))
            req = row['order']['request']
            valid((row['state'] == 'waiting') == (req not in closed))
            valid(req not in closed or closed[req] == row['task_id'])
        self.current, self.closed, self.others = current, closed, others

    def rows(self):
        return [self.current, *self.others] if self.current else []

    def waiting(self):
        return [r for r in self.rows() if r['state'] == 'waiting']

    def pending(self):
        return bool(self.waiting())

    def select(self, row):
        # Keep every live order, plus recent terminal receipts for recovery.
        # Older request IDs stay retired even after the full receipt ages out.
        other = [r for r in self.rows() if r is not row]
        terminal = [r for r in other if r['state'] != 'waiting'][:DEPTH]
        self.others = [r for r in other if r['state']=='waiting' or r in terminal]
        self.current = row

    @staticmethod
    def receipt(row):
        return deepcopy({k: row[k] for k in ('order', 'task_id', 'state', 'sequence', 'stored_ns')})

    def inventory(self, vehicle):
        """Explicitly attest even an empty queue; a missing relay field proves nothing."""
        return dict(vehicle=vehicle, waiting=[row['task_id'] for row in self.waiting()])

    def status(self):
        return self.receipt(self.current) if self.current else None

    def additional(self):
        return [self.receipt(row) for row in self.others]

    def receive(self, data, sequence, vehicle):
        """Consume a desired business record. A receipt is published only after checkpoint."""
        valid(type(sequence) is int and 0 <= sequence <= 65535)
        valid(isinstance(data, dict) and set(data) == {SUBMISSION})
        order = data[SUBMISSION]
        valid(isinstance(order, dict) and identifier(order.get('job')) and identifier(order.get('request')))
        valid(order.get('vehicle') == vehicle.identity['vehicle_id'])
        valid(order.get('map') and order['map'] == vehicle.identity['current_map_md5'])
        valid(type(order.get('map_id')) is int and order['map_id'] > 0)
        saved = next((r for r in self.rows() if r['order']['request'] == order['request']), None)
        if order.get('withdrawn') is True:
            valid(saved and order == dict(saved['order'], withdrawn=True, task_id=saved['task_id']))
            if saved['state'] == 'withdrawn':
                valid(saved is self.current)
                return False
            valid(saved['state']=='waiting' and saved['task_id'] not in vehicle.history)
            self.select(saved)
            self.finish('withdrawn')
            return True
        if saved:
            valid(saved['order'] == order and saved['state']=='waiting')
            return False
        waiting = self.waiting()
        valid(len(waiting) < DEPTH and order['request'] not in self.closed
              and all(r['order']['job'] != order['job'] for r in waiting))
        valid(set(order) == {'request', 'job', 'vehicle', 'map', 'map_id', 'kind', 'priority',
                             'pickup', 'target', 'exit', 'tag', 'predecessor', 'anchor',
                             'condition', 'origin', 'soc', 'pinned', 'first_goal'})
        valid(order['kind'] in ('move', 'return', 'transport'))
        valid(type(order['priority']) is int and order['priority'] in (-100, 0, 100))
        valid(type(order['pinned']) is bool)
        valid(type(order['soc']) in (float, int) and math.isfinite(order['soc']) and 0.20 <= order['soc'] <= 1)
        if waiting:
            # A later pinned empty move may rely only on the actual tail
            # receipt. It cannot take over the head's motion or its grant.
            previous = next((r for r in waiting if r['task_id'] == order['anchor']), None)
            valid(previous and order['pinned'] and order['condition'] == 'previous'
                  and order['kind'] in ('move', 'return') and previous['order']['pinned']
                  and previous['order']['kind'] in ('move', 'return')
                  and previous['order']['condition'] == 'previous'
                  and previous['order']['map_id'] == order['map_id'] and previous['order']['map'] == order['map']
                  and previous['order']['job'] == order['predecessor']
                  and previous['order']['target'] == order['origin']
                  and not any(r['order']['anchor'] == order['anchor'] for r in waiting))
            valid(vehicle.soc >= .2 + sum(r['order']['soc']-.2 for r in waiting) + (order['soc']-.2))
        elif order['anchor'] is None:
            valid(order['predecessor'] is None and order['condition'] == 'charge' and order['pinned']
                  and vehicle.station == order['origin'] and vehicle.soc < order['soc']
                  and not vehicle.queue and not vehicle.charging and not vehicle.attached
                  and not vehicle.load and vehicle.cargo is None and not vehicle.blocked)
        else:
            valid(identifier(order['predecessor']) and order['predecessor'] != order['job'])
            valid(identifier(order['anchor']) and vehicle.history.get(order['anchor']) in (1, 2, 3, 4))
            valid(order['anchor'] in vehicle.commands)
        valid(order['condition'] in (*POWER_CONDITIONS, 'previous', 'delivery'))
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
        if order['condition'] in POWER_CONDITIONS:
            valid(order['pinned'] and order['soc'] <= .90)
            if order['condition'] == 'previous_charge':
                valid(order['anchor'] and not vehicle.charging and not vehicle.attached)
        else:
            valid(vehicle.soc >= order['soc'])
        if order['condition'] == 'delivery':
            valid(order['kind'] == 'transport' and order['pickup'] == order['first_goal'])
        valid(not any(vehicle.emergency.values()) and not vehicle.alarms['fatals'] and not vehicle.alarms['errors'])
        valid(vehicle.loadmap_status == 1 and vehicle.reloc_status == 1 and not vehicle.scanning)
        self.select(dict(order=deepcopy(order), task_id=task_key(), state='waiting',
                         sequence=sequence, stored_ns=time.perf_counter_ns()))
        if order['condition'] == 'charge' and vehicle.charging and vehicle.attached:
            self.current['power_on'] = vehicle.soc
        return True

    def power(self, on, level, arrival=None):
        root = next((r for r in self.waiting() if r['order']['condition'] in POWER_CONDITIONS), None)
        if not root:
            return
        if on:
            root.setdefault('power_on', level)
            if arrival:
                root.setdefault('charge_arrival', arrival)
        elif root.get('power_on', 1.0) < level and level >= 0.9:
            root['power_off'] = level

    def permit(self, moves, vehicle):
        """Only an actual, matching motion batch can consume the waiting order."""
        keys = [m['task_id'] for m in moves]
        bound = [k for k in keys if re.fullmatch(r'q[0-9a-f]{31}', k)]
        if not bound:
            # An unrelated UUID must not bypass the vehicle-issued task ID
            # or append this waiting order to a moving predecessor.
            for waiting in self.waiting():
                order = waiting['order']
                same_route = (moves[0]['source_id'] == order['origin']
                              and moves[-1]['id'] == order['first_goal'])
                prior_unload = (order['condition'] == 'delivery' and vehicle.cargo == order['tag']
                                and moves[-1].get('operation') == 'ForkUnload')
                valid(not same_route or prior_unload)
            return False
        selected = next((r for r in self.waiting() if r['task_id'] == keys[0]), None)
        valid(selected and bound == [keys[0]])
        order = selected['order']
        valid(order['vehicle'] == vehicle.identity['vehicle_id'] and order['map'] == vehicle.identity['current_map_md5'])
        valid(not vehicle.queue and not vehicle.charging and not vehicle.attached and not vehicle.load)
        anchor = order['anchor'] or selected.get('charge_arrival')
        valid(anchor and vehicle.cargo is None and vehicle.soc >= order['soc'] and vehicle.history.get(anchor) == 4)
        valid(vehicle.station == moves[0]['source_id'] == order['origin'] and moves[-1]['id'] == order['first_goal'])
        if order['condition'] in POWER_CONDITIONS:
            valid(selected.get('power_off', 0.0) >= 0.90)
            if order['anchor'] is None or order['condition'] == 'previous_charge':
                # The preceding business trip, arrival at the plug and
                # actual return home must be distinct completed motions.
                arrival = selected.get('charge_arrival')
                valid(arrival and vehicle.history.get(arrival) == 4 and arrival != order['anchor'])
                valid(vehicle.finished not in (arrival, order['anchor'])
                      and vehicle.history.get(vehicle.finished) == 4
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
        self.select(selected)
        return True

    def finish(self, state):
        valid(self.current and self.current['state']=='waiting' and state in ('released', 'withdrawn'))
        self.current['state'] = state
        self.closed[self.current['order']['request']] = self.current['task_id']
