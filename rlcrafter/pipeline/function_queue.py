"""Shared, fair function tasks; evaluation requests only submit and await results.

One process owns the training evaluator. Other local CLI processes still share
the crash-safe NodeSlots gate in perfunction. The queue width and that gate use
the same function_slots setting, never a separate evaluation-count limit.
"""
from collections import Counter, OrderedDict, deque
from concurrent.futures import Future, CancelledError
from contextlib import contextmanager
from contextvars import Context, ContextVar
import itertools
import threading
import time


_request = ContextVar('function_request', default=None)
_queues = {}
_lock = threading.Lock()
_ids = itertools.count()


def current_request():
    return dict(_request.get() or {})


@contextmanager
def request_scope(**metadata):
    token = _request.set(metadata)
    try:
        yield
    finally:
        _request.reset(token)


class FunctionQueue:
    def __init__(self, width):
        self.width = width
        self.changed = threading.Condition()
        self.pending = OrderedDict()
        self.active = {}
        self.threads = []
        self.peak = self.completed = 0

    def submit(self, owner, compute, *, name, stopped=None):
        from . import phase
        future = Future()
        metadata = current_request()
        task = (next(_ids), future, compute, stopped, metadata, name,
                time.monotonic(), phase.current_round())
        with self.changed:
            self.pending.setdefault(owner, deque()).append(task)
            needed = min(self.width, len(self.active) + sum(map(len, self.pending.values())))
            while len(self.threads) < needed:
                thread = threading.Thread(target=self._worker, daemon=True,
                                          name=f'rlcrafter-function-{len(self.threads)}')
                self.threads.append(thread)
                thread.start()
            self.changed.notify_all()
        return future

    def _take(self):
        running = Counter(item['track'] for item in self.active.values())
        # Round-robin requests within priority and per-track running count.
        # A single request may fill every slot; a newly arriving peer shares
        # subsequent admissions instead of sitting behind an entire batch.
        owner = min(self.pending, key=lambda key: (
            self.pending[key][0][4].get('priority', 1),
            running[self.pending[key][0][4].get('track', '')]))
        tasks = self.pending.pop(owner)
        task = tasks.popleft()
        if tasks:
            self.pending[owner] = tasks
        identifier, _future, _compute, _stopped, metadata, name, queued, _round = task
        self.active[identifier] = dict(track=metadata.get('track', ''),
                                       request=metadata.get('request'), function=name,
                                       queue_seconds=time.monotonic() - queued)
        self.peak = max(self.peak, len(self.active))
        return task

    def _worker(self):
        while True:
            with self.changed:
                while not self.pending:
                    self.changed.wait()
                task = self._take()
            identifier, future, compute, stopped, metadata, name, queued, round_number = task
            try:
                if future.set_running_or_notify_cancel():
                    if stopped is not None and stopped():
                        raise CancelledError('stopped before function task admission')

                    def run():
                        from . import phase
                        with request_scope(**metadata), phase.round_scope(round_number):
                            phase.note('function_task_started', function=name,
                                       request=metadata.get('request'), track=metadata.get('track'),
                                       function_queue_seconds=time.monotonic() - queued)
                            return compute()

                    # Each task starts without a previous task's budget/GC lease.
                    future.set_result(Context().run(run))
            except BaseException as error:
                future.set_exception(error)
            finally:
                with self.changed:
                    self.active.pop(identifier, None)
                    self.completed += 1
                    self.changed.notify_all()
                # An idle long-lived worker must not retain its last graph,
                # request closure, or error traceback.
                task = compute = future = None

    def snapshot(self):
        with self.changed:
            return dict(function_slots=self.width, running=len(self.active),
                        queued=sum(map(len, self.pending.values())),
                        requests=len(self.pending), peak_running=self.peak,
                        completed=self.completed, active=list(self.active.values()))


def shared(width=None, directory=None):
    from .perfunction import NodeSlots, SlotUnavailable, slot_count
    gate = NodeSlots(slot_count() if width is None else width, directory)
    try:
        gate._ensure_directory()
        gate._agree_capacity()
    except SlotUnavailable:
        # The function's own acquire reports an unavailable gate by name.
        # It must not become a draw-wide error before any function runs.
        pass
    key = str(gate.directory.resolve())
    with _lock:
        found = _queues.get(key)
        if found is None:
            found = _queues[key] = FunctionQueue(gate.count)
        elif found.width != gate.count:
            raise ValueError('function slot capacity changed; restart the evaluator')
        return found


def results(futures):
    """Await in input order, draining active work if a request fails."""
    futures = tuple(futures)
    try:
        return tuple(future.result() for future in futures)
    except BaseException:
        # Shared computations belong to their other waiters too: never cancel
        # their futures when just this aggregation fails.
        for future in futures:
            try:
                future.result()
            except BaseException:
                pass
        raise
