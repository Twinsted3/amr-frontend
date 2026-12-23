"""Release only certified traversed prefixes and advance ordinary waiting lines."""
import math
import time
from field.robokit_evidence import measured_position, require
from field.robokit_policy import business_rank
from field.robokit_orders import EMPTY


class Following:
    def retire_driven(self, j, u, p, states):
        if (
            not self.cfg.get('zoning')
            or j['kind'] not in (*EMPTY, 'transport')
            or len(j['segments']) < 3
            or j.get('dependency')
            or j.get('yield_order')
            or j.get('windows')
            or j.get('cut')
            or j.get('exchange')
            or j.get('next_job')
            or (j.get('approach_stop') and not j['leg'])
            or 2 not in states
            or j.get('cancel')
            or j.get('change')
            or j['state'] == 'paused'
            or any(s.get('operation') for s in j['segments'])
        ):
            return
        # Keep the last *completed* edge as a buffer including its turn, and
        # all roads that the car can still reach under the current authority.
        count = states.index(2) - 1
        old = j.get('rearmost', {}).get('count', 0)
        if count <= old:
            return
        edges = j['legs'][j['leg']]
        critical = {'shared', 'work', 'turn', 'store', 'plug'}
        for i, (a, b) in enumerate(edges[:count]):
            if self.workshop_role(a) in critical or self.workshop_role(b) in critical:
                count = i
                break
        if count <= old:
            return
        ids = [s['task_id'] for s in j['segments']]
        require(states[: count + 1] == [4] * (count + 1), '连续终态不足，保留前车占用')
        self.check_intent(j, j['leg'], j['segments'])
        live = u.wire.call(1004)
        # Both independently read positions must be in the retained envelope.
        # A stale push, a delayed query or a deviation never opens another cell.
        if not measured_position(live) or not measured_position(p):
            return
        retained = self.route_area([edges[count:]])
        if any((round(s['x'] * 2), round(s['y'] * 2)) not in retained for s in (p, live)):
            return
        if math.hypot(p['x'] - live['x'], p['y'] - live['y']) > 0.4:
            return
        stamp = time.perf_counter_ns()
        j['rearmost'] = dict(
            grant=j['grant'],
            map_id=self.mid,
            vehicle=u.name,
            leg=j['leg'],
            count=count,
            last=ids[count - 1],
            buffer=ids[count],
            active=ids[states.index(2)],
            position=[live['x'], live['y']],
            push=p['create_on'],
            ns=stamp,
        )
        j.setdefault('road_releases', []).append(dict(j['rearmost']))

    def gate_queue(self, jobs):
        queue = [j for j in jobs if j['state'] == 'holding']
        if self.cfg.get('zoning'):
            stamp = time.time()
            # Never preempt a moving grant. Re-rank only stopped contenders,
            # preserving FIFO at equal effective priority and aging long waits.
            queue.sort(
                key=lambda j: (
                    business_rank(j, stamp, self.policy)[0][:2],
                    j.get('stopped_ns', 0),
                    j['received_ns'],
                )
            )
        return queue

    def next_clear_window(self, j, edges, areas, blockers, moving):
        if (
            not self.cfg.get('zoning')
            or j['kind'] not in ('move', 'return')
            or j.get('windows')
            or j.get('yield_order')
            or not blockers
            or not set(blockers) <= moving
            or j['leg'] >= 62
        ):
            return
        name = j['vehicle']
        granted = self.roads().approach(
            edges, self.cfg.get('holding_stations', []), self.routing_exclusions(name, areas), name
        )
        if not granted or self.blocking(name, granted[1], areas):
            return
        legs, mask = granted
        node = legs[0][-1][1]
        if node == j['gate'] or node in j['goals'] or node == j['start']:
            return
        return legs, mask, node
