"""Completed whole-ELF evaluations shared within one workspace runtime.

Only completed programs enter the LRU. Their graphs are retained views governed
by the existing resident-graph bound, never extra resident graph copies. Oracle
verdicts are deliberately outside this cache. Equal in-flight requests share
one computation without taking another binary slot.
"""
from collections import OrderedDict
from concurrent.futures import Future
import threading


class CompletedPrograms:
    def __init__(self, capacity, *, stopped=lambda: False):
        self.capacity = max(0, int(capacity))
        self.stopped = stopped
        self.lock = threading.Lock()
        self.completed = OrderedDict()
        self.running = {}
        from . import collection
        collection.register_reclaimer(self)

    def reclaim(self):
        """Drop reusable completed outputs; callers and running work keep theirs."""
        with self.lock:
            completed, self.completed = self.completed, OrderedDict()
        return len(completed)

    def submit(self, key, schedule):
        """Share a future before admission; duplicate requests occupy no worker.

        Only the owner calls schedule(), which submits the actual function to
        the shared queue. A failed or incomplete program is never cached.
        """
        if not self.capacity:
            return schedule(), 'computed'
        with self.lock:
            if key in self.completed:
                result = self.completed.pop(key)
                self.completed[key] = result
                future = Future()
                future.set_result(result)
                return future, 'cached'
            future = self.running.get(key)
            owner = future is None
            if owner:
                future = self.running[key] = Future()
        if not owner:
            return future, 'shared'

        def finished(work):
            try:
                result = work.result()
                if result and all((run.timing or {}).get('program_complete') for run in result):
                    with self.lock:
                        self.completed[key] = result
                        while len(self.completed) > self.capacity:
                            self.completed.popitem(last=False)
                future.set_result(result)
            except BaseException as error:
                future.set_exception(error)
            finally:
                with self.lock:
                    self.running.pop(key, None)

        try:
            schedule().add_done_callback(finished)
        except BaseException as error:
            with self.lock:
                self.running.pop(key, None)
            future.set_exception(error)
        return future, 'computed'
