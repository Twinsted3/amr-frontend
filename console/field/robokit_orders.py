"""Revision-checked changes to a job, and read-only authorization history."""
from datetime import datetime, timezone
import json
import re
import time

from field.operations import TASK_ID
from field.robokit_evidence import require, load_matches, stationary
from field.site_operations import finite

EMPTY = ('move', 'return', 'standby')


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def public_order(job):
    """Hide an unverified holder from older ledgers without rewriting their evidence."""
    custody = job.get('custody')
    if custody and custody.get('state') in ('pickup_pending', 'mismatch') and custody.get('holder') is not None:
        return dict(job, custody=dict(custody, holder=None))
    return job


def received_by_current_vehicle(job):
    """A retired or replaced member's reply is not a receipt for the current vehicle."""
    return bool(job.get('grant') and job.get('vehicle') and any(
        s.get('grant') == job['grant'] and s.get('vehicle') == job['vehicle']
        and (s.get('reply_ns') or (
            s.get('feedback_ns') and s.get('feedback_states')
            and all(k in (1, 2, 3, 4) for k in s['feedback_states'])
        )) for s in job.get('wire_sends', ())
    ))


def summary_order(raw):
    """Read-only CAS list row. Keep large wire, grant and path evidence in the detail view."""
    job = public_order(json.loads(raw))
    keep = (
        'id', 'kind', 'state', 'created', 'vehicle', 'priority', 'start', 'auto_park', 'detail',
        'custody', 'successor', 'bypassed_parking', 'from_clearance', 'receipt', 'rounds_done',
    )
    summary = {k: job[k] for k in keep if k in job}
    return dict(
        summary,
        archived=True,
        spec={k: v for k, v in job.get('spec', {}).items() if k in ('pickup', 'target', 'robot', 'exit', 'work')},
        system_task='补能' if job.get('energy') else '腾位' if job.get('yield_order') or job.get('relocation') else None,
        confirmed=received_by_current_vehicle(job),
        selection=dict(reason=(job.get('selection') or {}).get('reason')),
    )


class OrderOperations:
    def history(self, query):
        require(
            query.keys() <= {'before', 'limit', 'id', 'state', 'view'}
            and all(len(v) == 1 and v[0] for v in query.values()),
            '未知或重复的任务查询条件',
        )
        params = {k: v[0] for k, v in query.items()}
        for key in ('before', 'limit'):
            require(re.fullmatch(r'[1-9][0-9]{0,17}', params.get(key, '1')), '翻页参数无效')
        limit = int(params.get('limit', 25))
        require(limit <= 100, '每页最多 100 条')
        if 'view' in params:
            require(params['view'] == 'tasks' and params.keys() <= {'view', 'limit','before'}, '摘要仅限最近已结订单')
            # Same rowid walk as the legacy snapshot fallback. Never load all closed jobs
            # into every control-page poll. Decode outside the dispatch lock.
            sql = "SELECT seq,body FROM rk_jobs NOT INDEXED WHERE state IN ('cancelled','succeeded','failed','rejected')"
            args = []
            if 'before' in params:
                sql += ' AND seq<?'
                args.append(int(params['before']))
            with self.dispatch.lock:
                rows = self.db.execute(sql+' ORDER BY seq DESC LIMIT ?', (*args,limit+1)).fetchall()
            return dict(jobs=[summary_order(r[1]) for r in rows[:limit]], more=len(rows)>limit,
                        before=rows[limit-1][0] if len(rows)>limit else None)
        clauses = []
        values = []
        if 'before' in params:
            clauses.append('seq<?')
            values.append(int(params['before']))
        for key in ('id', 'state'):
            if key in params:
                require(re.fullmatch(TASK_ID, params[key]), '单号或状态无效')
                clauses.append(key + '=?')
                values.append(params[key])
        sql = 'SELECT seq,body FROM rk_jobs' + (' WHERE ' + ' AND '.join(clauses) if clauses else '')
        with self.dispatch.lock:
            rows = self.db.execute(sql + ' ORDER BY seq DESC LIMIT ?', (*values, limit + 1)).fetchall()
            jobs = [public_order(dict(seq=seq, **json.loads(data))) for seq, data in rows[:limit]]
            result = dict(jobs=jobs, before=jobs[-1]['seq'] if len(rows) > limit else None)
            if 'id' in params and jobs:
                job = jobs[0]
                bind = (job['id'],)
                cleared = self.db.execute('SELECT body FROM rk_road_holds WHERE job=?', bind).fetchone()
                if cleared:
                    result['clearance'] = json.loads(cleared[0])
                result.update(
                    intents=[
                        dict(grant=g, leg=k, vehicle=v, map_id=m, segments=json.loads(s))
                        for g, k, v, m, s in self.db.execute(
                            'SELECT grant_id,leg,vehicle,map_id,segments FROM rk_intents WHERE job=? ORDER BY rowid',
                            bind,
                        )
                    ],
                    cargo=[
                        json.loads(row[0])
                        for row in self.db.execute(
                            'SELECT evidence FROM rk_cargo WHERE job=? ORDER BY rowid', bind
                        )
                    ],
                    events=[
                        dict(seq=i, at=t, vehicle=v, event=e, detail=d)
                        for i, t, v, e, d in self.db.execute(
                            'SELECT seq,at,vehicle,event,detail FROM rk_events WHERE job=? ORDER BY seq DESC LIMIT 500',
                            bind,
                        )
                    ],
                )
            return result

    def require_current(self, j, body):
        require(
            self.can_run()
            and body.get('confirm') is True
            and type(body.get('map_id')) is int
            and body['map_id'] == j['map_id'] == self.mid
            and type(body.get('revision')) is int
            and j.get('revision', 0) == body['revision']
            and j.get('grant') == body.get('grant')
            and j.get('vehicle') == body.get('robot'),
            '当前状态、授权、车辆、任务修订或地图版本已变化',
        )

    def propose_change(self, j, body):
        self.require_current(j, body)
        operation = body['operation']
        queued = j['state'] == 'queued'
        spec = j['spec']
        source = j.get('vehicle') or spec.get('robot') or j.get('onboard', {}).get('order', {}).get('vehicle')
        require(
            not j.get('change')
            and not j.get('cut')
            and not j.get('cancel')
            and not j.get('energy')
            and not j.get('yield_order')
            and not j.get('exchange')
            and not j.get('clearance')
            and (queued or j['state'] in ('paused', 'holding')),
            '仅可变更排队单、确认停稳的普通中间段或停车等待线',
        )
        if operation == 'expedite':
            require(
                queued and self.supports('priority_change', source) and not j.get('urgent'),
                '仅可将未插队的排队任务提至紧急队列',
            )
            escalated = timestamp()
            if j.get('onboard') and self.amend_waiting(j, dict(priority=100, urgent=escalated)):
                return j
            self.save(j, 'queued', '已插入紧急队列，保留既有授权', priority=100, urgent=escalated)
            self.arrival.set()
            return j
        require(
            self.supports('transfer', source)
            and (j['kind'] in EMPTY or (queued and operation == 'reassign' and j['kind'] == 'transport')),
            '工艺段或已授权作业不允许直接转派或替换',
        )
        if operation == 'reassign':
            target = body.get('new_robot')
            require(
                isinstance(target, str)
                and target != source
                and target in self.units
                and self.roster[target]['enabled']
                and self.supports('transfer', target)
                and not any(r['vehicle'] == target for r in j.get('retired', [])),
                '新车号无效或未核准转派',
            )
            # A placeholder home is used solely to validate the initial route.
            # Rebind an automatic return before applying normal zoning checks.
            # Never rewrite a user-selected exit or a handover.
            bound = self.workshop_job(j, target) if queued and j.get('auto_park') else j
            replacement = dict(bound['spec'], robot=target)
            require(
                not self.qualified(target, replacement) and self.dock_capable(target, j), '接续车车型、能力或载荷不匹配'
            )
        else:
            target = body.get('target')
            require(
                isinstance(target, str) and target in self.roads().transit and target != spec['target'],
                '替换目标须为本地图不同的普通停车站',
            )
            replacement = dict(spec, target=target)
        self.validate_workshop_order(replacement)
        if self.cfg.get('zoning') and operation == 'replace':
            require(self.cfg['zoning']['stations'][target][0] == self.cfg['zoning']['stations'][spec['target']][0],
                    '替换不得越过原任务区域')
        change = dict(
            operation=operation, before=spec, after=replacement, at=timestamp(), revision=body['revision']
        )
        if queued:
            if not j.get('onboard') or not self.amend_waiting(j, dict(change=change)):
                self.apply_change(j, change)
        elif j['state'] == 'holding':
            p = self.confirm_gate(j)
            if operation == 'replace':
                self.path(p['current_station'], target)
            self.apply_change(j, change, j['progress'], j['gate'])
        else:
            self.cut_order(j, body, change)
        return j

    def cut_order(self, j, body, change=None):
        require(
            j['state'] == 'paused'
            and j['kind'] in EMPTY
            and not any(j.get(k) for k in ('cut', 'gate', 'clearance', 'change', 'yield_order', 'cancel'))
            and j['grant'] == body.get('grant')
            and self.supports('truncation', j['vehicle']),
            '只可截断本授权已停稳的普通调度单',
        )
        u = self.units[j['vehicle']]
        require('routes' in u.caps.interfaces, '未配置按段截停')
        p = u.guard(idle=False)
        self.verify_map(u, p)
        self.verify_active(u)
        self.verify_roads(u)
        require(
            stationary(p)
            and stationary(u.wire.call(1005))
            and load_matches(p['fork'])
            and load_matches(u.wire.call(1028)),
            '截停需要确认停车及空载',
        )
        states = self.read_segments(u, j, p)
        idx = next((i for i, s in enumerate(j['segments']) if s['task_id'] == body.get('task_id')), None)
        require(
            idx is not None
            and idx < len(states) - 1
            and states[idx] in (1, 3)
            and 3 in states
            and not any(s.get('operation') for s in j['segments']),
            '只可选本车未结束的中间移动段',
        )
        seg = j['segments'][idx]
        require(seg['id'] in self.roads().transit, '截停点不是普通站')
        if self.cfg.get('zoning'):
            require(states[idx]==1 and self.workshop_role(seg['id']) in ('stop','gate','wait'),
                    '请在下一段尚未启动的同色核准停点截停，不能停在路口、共享段或工位入口')
        if change and change['operation'] == 'replace':
            self.path(seg['id'], change['after']['target'])
        self.save(
            j,
            'checking',
            '已请求截停，继续保留全段授权，核实暂停后再继续至截停点',
            cut=dict(index=idx, target=seg['id'], task_id=seg['task_id']),
            change=change,
        )
        u.wire.call(3068, {'task_id': seg['task_id']})
        return j

    def apply_change(self, j, change, states=None, parked=None):
        j.setdefault('original_spec', j['spec'])
        if states is not None:
            if 'windows' in j:
                change.update(windows=j['windows'], cleared_windows=j.get('cleared_windows', []))
            change.update(
                vehicle=j['vehicle'],
                grant=j['grant'],
                segments=j['segments'],
                statuses=states,
                cut=j.get('cut'),
                parked=parked,
                retired_at=timestamp(),
            )
            for key in (
                'vehicle',
                'grant',
                'segments',
                'progress',
                'legs',
                'leg',
                'start',
                'completed_legs',
                'change',
                'cut',
                'cancel',
                'gate',
                'store_approach',
                'gate_receipt',
                'windows',
                'cleared_windows',
                'advances',
                'rearmost',
                'crossing_ns',
                'stopped_ns',
                'reserve_soc',
                'replayed',
                'missing',
            ):
                j.pop(key, None)
        if j.get('conflict'):
            change['conflict'] = j.pop('conflict')
        self.conflicts.pop(j['id'], None)
        j.setdefault('changes', []).append(change)
        j['spec'] = change['after']
        if j['kind'] in EMPTY:
            j['goals'] = [j['spec']['target']]
        elif j.get('auto_park') and change['operation'] == 'reassign':
            j['goals'] = [*j['goals'][:-1], j['spec']['exit']]
        self.save(j, 'queued', '已记录变更，等待重新选车和申请路权')
        self.arrival.set()

    def parked_proof(self, j, u):
        p = u.guard()
        self.verify_map(u, p)
        self.verify_active(u)
        live = u.wire.call(1004)
        require(
            self.at(p, j['goals'][0])
            and self.at(live, j['goals'][0])
            and finite(live.get('confidence'))
            and 0.8 <= live['confidence'] <= 1
            and load_matches(p.get('fork'))
            and load_matches(u.wire.call(1028)),
            '未核实待命位置或空载',
        )
        if j.get('segments'):
            require(all(code == 4 for code in self.read_segments(u, j, p)), '待命到站缺少终态')
        return p

    def start_standby(self, j, u):
        self.parked_proof(j, u)
        self.save(j, 'standby', '待命中，确认停稳后方可结束', parked_at=time.time(), progress=[4] * len(j['segments']))

    def finish_standby(self, j, u, manual=False):
        self.parked_proof(j, u)
        self.save(
            j,
            'succeeded',
            '人工结束待命' if manual else '待命时间已到',
            end=timestamp(),
            complete_ns=time.perf_counter_ns(),
            woken=manual,
        )
        return j
