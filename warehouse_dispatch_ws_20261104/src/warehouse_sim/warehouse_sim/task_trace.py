"""Opt-in per-process JSONL spans. Monotonic intervals are local to one process."""
from collections import Counter
from contextvars import ContextVar
from functools import wraps
import json
import os
import sys
import threading
import time
import uuid

path = os.environ.get('AMR_TASK_TRACE')
stream = open(path.replace('{pid}', str(os.getpid())), 'x', encoding='utf-8') if path else None
process = uuid.uuid4().hex
lock = threading.Lock()
candidate = ContextVar('candidate', default=None)
speculative = ContextVar('speculative', default=False)


def record(stage, **fields):
    global stream
    if stream:
        row = dict(stage=stage, process=process, speculative=speculative.get(), mono_ns=time.perf_counter_ns(),
                   wall_ns=time.time_ns(), **fields)
        with lock:
            if stream:
                try:
                    stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
                except OSError as error:
                    stream = None
                    print(f'AMR task trace stopped: {error}', file=sys.stderr, flush=True)


def offers(method):
    if not stream:
        return method

    @wraps(method)
    def measured(self, job, now, *args, **kwargs):
        timing = {'route_ns': 0, 'eta_ns': 0}
        token = candidate.set(timing)
        start = time.perf_counter_ns()
        try:
            result = method(self, job, now, *args, **kwargs)
            if isinstance(result, tuple):
                bids, reasons = result
            else:
                bids, reasons = result, Counter(job.exclusions.values())
            record(method.__name__, job=job.id, model=now, start_ns=start, **timing,
                   count=len(bids), exclusions=dict(reasons))
            return result
        finally:
            candidate.reset(token)
    return measured


def eta_finished(start):
    timing = candidate.get()
    if timing is not None:
        timing['eta_ns'] += time.perf_counter_ns() - start


def route(method):
    if not stream:
        return method

    @wraps(method)
    def measured(*args, **kwargs):
        timing = candidate.get()
        if timing is None or timing.get('inside_route'):
            return method(*args, **kwargs)
        start = time.perf_counter_ns()
        timing['inside_route'] = True
        try:
            return method(*args, **kwargs)
        finally:
            timing['route_ns'] += time.perf_counter_ns() - start
            del timing['inside_route']
    return measured
