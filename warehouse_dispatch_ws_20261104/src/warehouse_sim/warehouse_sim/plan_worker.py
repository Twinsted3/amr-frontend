"""One speculative CPU worker. The authority alone changes jobs and issues commands."""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
import pickle
import time

from warehouse_sim import task_trace as trace
from warehouse_sim.fleet_core import Fleet
from warehouse_sim.rolling_plan import plan_jobs, queues


_graph = None


def initialize(graph):
    global _graph
    _graph = graph


def calculate(snapshot, ids, now, absent):
    fleet = object.__new__(Fleet)
    fleet.__dict__.update(pickle.loads(snapshot), graph=_graph, events=[])
    started = time.perf_counter_ns()
    token = trace.speculative.set(True)
    try:
        plan_jobs(fleet, [fleet.jobs[k] for k in ids], now, absent, fleet.rolling_policy, .09)
    finally:
        trace.speculative.reset(token)
    placements = {j.id:(j.next_robot,j.plan,j.admission) for j in fleet.jobs.values()
                  if j.state=='QUEUED' and (j.plan or j.id in ids)}
    return placements, time.perf_counter_ns()-started


def vehicle_version(fleet, name, chain, absent):
    r = fleet.robots[name]
    active = fleet.jobs.get(r.job)
    return (r.job, r.station, r.soc, r.model, r.payload_kg, tuple(sorted(r.performance.items())),
            r.blocked, r.dispatch_state, name in absent, name in fleet.unavailable,
            fleet.route_headings.get(name),
            (active.state, active.index, active.via_index, active.loaded) if active else None,
            tuple((j.id,j.plan['position'],j.promise.get('state')) for j in chain))


class PlanWorker:
    def __init__(self, graph):
        self.pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context('spawn'),
                                        initializer=initialize, initargs=(graph,))
        # Spawn and install the immutable map during ordinary service initialization.
        self.pool.submit(int,0)
        self.pending = None
        self.rejected = 0

    def start(self, fleet, jobs, now, absent):
        ids = [j.id for j in jobs if j.state=='QUEUED' and not j.next_robot and
               j.kind in ('move','transport','standby')]
        if self.pending or not ids or fleet.dispatch_paused:
            return
        began=time.perf_counter_ns()
        state = {k:v for k,v in vars(fleet).items() if k not in ('graph','events','jobs')}
        state['jobs'] = {k:j for k,j in fleet.jobs.items() if j.state not in ('DONE','FAILED','CANCELLED')}
        chains = queues(fleet)
        self.vehicles = {name:vehicle_version(fleet,name,chains[name],absent) for name in fleet.robots}
        self.inputs = {k:(j.request_fingerprint,j.priority,j.state,j.next_robot) for k,j in state['jobs'].items()}
        self.policy_version = fleet.policy_revision, fleet.dispatch_closed_edges
        snapshot_at=time.perf_counter_ns()
        payload=pickle.dumps(state)
        serialized_at=time.perf_counter_ns()
        self.pending = self.pool.submit(calculate,payload,ids,now,absent)
        if trace.stream:
            trace.record('worker_snapshot',start_ns=began,copy_ns=snapshot_at-began,
                         serialize_ns=serialized_at-snapshot_at,bytes=len(payload),jobs=ids)

    def collect(self, fleet, absent, supplied):
        if not self.pending or not self.pending.done():
            return
        review_at=time.perf_counter_ns()
        future, self.pending = self.pending, None
        placements, compute_ns = future.result()
        if fleet.dispatch_paused or self.policy_version != (fleet.policy_revision,fleet.dispatch_closed_edges):
            self.rejected += 1
            return
        chains = queues(fleet)
        changed = set()
        valid = {}
        for key,(name, plan, admission) in placements.items():
            j = fleet.jobs.get(key)
            current = (j.request_fingerprint,j.priority,j.state,j.next_robot) if j else None
            valid[key] = bool(j and current == self.inputs[key] and (j.kind!='transport' or key in supplied))
            if name and (not valid[key] or self.vehicles[name]!=vehicle_version(fleet,name,chains[name],absent)):
                changed.add(name)
        cross = {key for key,(name,_,_) in placements.items() if self.inputs[key][3] not in (None,name)}
        if cross and (changed or not all(valid.values())):
            self.rejected += len(cross)
            return
        for key,(name, plan, admission) in placements.items():
            if name in changed or not valid[key]:
                self.rejected += 1
                continue
            j = fleet.jobs[key]
            if name and name!=j.next_robot:
                fleet.book_next_vehicle(j,name)
            j.plan, j.admission = plan, admission
        if trace.stream:
            trace.record('worker_review',start_ns=review_at,compute_ns=compute_ns,discarded=len(changed))
        fleet.emit('plan_worker_finished', compute_ns=compute_ns, discarded_vehicles=sorted(changed))

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

