"""Conservative import of an in-flight load from a ledger that predates cargo custody."""

import json
import time

from field.robokit_cargo import needs_load, phases
from field.robokit_evidence import require, statuses


class PreviousCargo:
    def previous_pickup(self, j):
        """Only an original, simple transport grant. Damaged current evidence must never qualify."""
        if (
            j.get('kind') != 'transport'
            or 'phases' in j
            or 'custody' in j
            or 'selection' in j
            or not j.get('vehicle')
            or not j.get('leg')
            or any(
                j.get(k)
                for k in (
                    'cancel',
                    'exchange',
                    'blocked_send',
                    'cut',
                    'gate',
                    'dock_steps',
                    'rejected_api',
                    'missing',
                    'legacy_review',
                )
            )
        ):
            return None
        prior = j.get('completed_legs', [])
        if len(prior) != j['leg'] or not all(prior):
            return None
        pickup = prior[0][-1]
        if pickup.get('operation') == 'ForkLoad' and pickup.get('id') == j['spec']['pickup'] == j['goals'][0]:
            return pickup['task_id']

    def previous_intents(self, j, u, pickup):
        spec = j['spec']
        work = spec.get('work', {})
        require(
            j['goals'] == [spec['pickup'], *work.get('via', []), spec['target'], spec['exit']]
            and not set(spec).intersection(('additional', 'handover', 'recfile')),
            '仅允许核实旧版单次取卸流程',
        )
        groups = [*j['completed_legs'], j['segments']]
        with self.dispatch.lock:
            intents = self.db.execute(
                'SELECT leg,vehicle,map_id,segments FROM rk_intents WHERE job=? AND grant_id=? ORDER BY leg',
                (j['id'], j['grant']),
            ).fetchall()
            registered = self.db.execute(
                'SELECT 1 FROM rk_cargo WHERE job=? AND grant_id=?', (j['id'], j['grant'])
            ).fetchone()
        require(
            not registered
            and len(intents) == len(groups)
            and all(
                (leg, vehicle, mid) == (i, u.name, self.mid) and json.loads(raw) == steps
                for i, ((leg, vehicle, mid, raw), steps) in enumerate(zip(intents, groups))
            ),
            '旧授权的车号、图版、前序动作或本段意图不一致',
        )
        for k, segments in enumerate(groups):
            stage = phases(j)[k]
            op = {'pickup': 'ForkLoad', 'dropoff': 'ForkUnload'}.get(stage)
            require(
                segments
                and [[s['source_id'], s['id']] for s in segments] == j['legs'][k]
                and segments[-1]['id'] == j['goals'][k]
                and segments[0]['source_id'] == (j['goals'][k - 1] if k else j['start'])
                and all(a['id'] == b['source_id'] for a, b in zip(segments, segments[1:]))
                and all(not step.get('operation') for step in segments[:-1])
                and segments[-1].get('operation') == op,
                '旧授权路线或取卸动作不一致',
            )
        ids = [s['task_id'] for steps in groups for s in steps]
        require(len(ids) == len(set(ids)) and groups[0][-1]['task_id'] == pickup, '旧授权段号重复或不符')
        return ids[: -len(j['segments'])]

    def review_previous_load(self, j, body):
        self.require_current(j, body)
        pickup = self.previous_pickup(j)
        note = body.get('note')
        ended = j.get('legacy_stopped') is True
        require(
            pickup
            and j['state'] == ('unknown' if ended else 'paused')
            and body.get('task_id') == pickup
            and self.supports('redispatch', j['vehicle'])
            and self.supports('transport', j['vehicle'])
            and isinstance(note, str)
            and 1 <= len(note.strip()) <= 160,
            '须先核实旧版取货段、原车与实物归属并记录复核说明',
        )
        u = self.units[j['vehicle']]
        task_ids = self.previous_intents(j, u, pickup)
        loaded = phases(j)[j['leg']] == 'travel' if ended else needs_load(j)
        holder = u.name if loaded else j['spec']['target']
        require(body.get('holder') == holder, '旧单实物归属须与已确认的取卸阶段一致')
        work = j['spec'].get('work', {})
        expected = (
            work.get('travel', j['completed_legs'][0][-1]['end_height'])
            if loaded
            else work.get('down', 0.085)
        )
        with u.serial:

            def inspect():
                p = u.guard(idle=ended, paused=not ended)
                self.verify_map(u, p)
                states = self.read_segments(u, j, p)
                require(
                    states == j['progress']
                    and (
                        self.at(p, j['goals'][j['leg']])
                        if ended
                        else 3 in states and p.get('current_station') != j['spec']['target']
                    ),
                    '当前段或卸货位置待核实',
                )
                require(
                    statuses(u.wire.call(1110, {'task_ids': task_ids})) == {k: 4 for k in task_ids},
                    '未取得原取货及中间段的完整成功记录',
                )
                actual = self.stopped_readings(j, u, p, states, completed=ended)
                mass = actual['fork_pressure_actual']
                require(
                    mass == p['fork']['fork_pressure_actual']
                    and abs(expected - actual['fork_height']) < 0.005,
                    '旧单当前叉高或实测载荷未核实',
                )
                return p, actual

            first, one = inspect()
            require(u.wire.wait_sample(u.wire.count, time.monotonic() + 0.6), '等待原车新反馈')
            latest, two = inspect()
            require(
                first['create_on'] != latest['create_on']
                and one['fork_pressure_actual'] == two['fork_pressure_actual']
                and abs(one['fork_height'] - two['fork_height']) < 0.005
                and all(abs(first[key] - latest[key]) < 0.005 for key in ('x', 'y', 'angle')),
                '旧单停稳与载态未取得两次独立一致反馈',
            )
        # Record only what was just confirmed, never a fictitious historical mass or timestamp.
        review = dict(
            job=j['id'],
            grant=j['grant'],
            leg=0,
            vehicle=u.name,
            stage='legacy_load_review',
            station=latest.get('current_station') or '在途停车',
            pickup=j['spec']['pickup'],
            segment=pickup,
            verified_segments=task_ids + ([s['task_id'] for s in j['segments']] if ended else []),
            holder=holder,
            map_id=self.mid,
            active_leg=j['leg'],
            device=u.info['id'],
            position=[latest['x'], latest['y'], latest['angle']],
            height=two['fork_height'],
            mass=two['fork_pressure_actual'],
            note=note.strip(),
            at_ns=time.perf_counter_ns(),
            observed=[first['create_on'], latest['create_on']],
            source='operator_and_controller',
        )
        j['_cargo_record'] = review
        self.save(
            j,
            'checking' if ended else 'paused',
            '已复核旧版货物归属，仍需另行确认继续',
            legacy_hold=ended,
            legacy_review=review,
            custody=dict(review, state='aboard' if loaded else 'at_station'),
        )
        return dict(id=j['id'], grant=j['grant'], state=j['state'], holder=holder)

    def approve_previous_step(self, j, body):
        """An explicit second decision. Normal settlement and preflight still run before any next leg."""
        self.require_current(j, body)
        review = j.get('legacy_review')
        require(
            j.get('legacy_hold')
            and j.get('legacy_stopped')
            and review
            and j['state'] == 'unknown'
            and review['segment'] == body.get('task_id')
            and review['holder'] == body.get('holder')
            and self.supports('redispatch', j['vehicle'])
            and self.supports('transport', j['vehicle']),
            '请先复核旧单和原车的实际货物归属',
        )
        u = self.units[j['vehicle']]
        with self.dispatch.lock:
            recorded = self.db.execute(
                'SELECT evidence FROM rk_cargo WHERE grant_id=? AND job=? AND leg=0', (j['grant'], j['id'])
            ).fetchone()
        require(recorded and json.loads(recorded[0]) == review, '未找到原复核记录')
        with u.serial:
            p = u.guard()
            self.verify_map(u, p)
            states = self.read_segments(u, j, p)
            actual = self.stopped_readings(j, u, p, states, completed=True)
            ids = review['verified_segments']
            require(
                states == j['progress']
                and self.at(p, review['station'])
                and u.info['id'] == review['device']
                and actual['fork_pressure_actual'] == review['mass']
                and statuses(u.wire.call(1110, {'task_ids': ids})) == {k: 4 for k in ids},
                '复核后车辆、位置、货物或执行记录已变化',
            )
        j.pop('legacy_stopped')
        self.save(j, 'checking', '已确认旧单续办，等待核验在车段终态', legacy_hold=False)
        return dict(id=j['id'], state=j['state'])
