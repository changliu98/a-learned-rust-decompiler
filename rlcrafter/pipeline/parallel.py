"""Bounded, ordered Python work over one program's immutable input.

Workers inherit the caller's deadline; nested work stays on its current thread.
An error cancels queued jobs and cooperatively stops siblings before returning.
"""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import Event, Lock

from . import budget
from .collection import protected as gc_paused
from ..limits import get

_WORKER = ContextVar('rlcrafter_python_worker', default=False)


def width() -> int:
    return 1 if _WORKER.get() else get('concurrency.python_workers')


@contextmanager
def on_worker(cancelled: Event):
    """One explicitly scheduled helper thread of a function: the caller's deadline, nested work serial."""
    token = _WORKER.set(True)
    try:
        with budget.inherit(cancelled):
            yield
    finally:
        _WORKER.reset(token)


def ordered_map(function, items):
    items = list(items)
    workers = min(width(), len(items))
    if workers < 2:
        for item in items:
            budget.check()
            yield function(item)
        return
    cancelled, lock, errors = Event(), Lock(), []

    def run(item):
        token = _WORKER.set(True)
        try:
            with budget.inherit(cancelled):
                return function(item)
        except CancelledError:
            raise
        except BaseException as error:
            with lock:
                if not errors:
                    errors.append(error)
            cancelled.set()
            raise
        finally:
            _WORKER.reset(token)

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='rlcrafter-python')
    futures = []
    try:
        # The complete relation/function worklist is already materialized.
        # Queue its jobs independently of publication: a slow first relation
        # must not leave other workers idle after a short submission window.
        # Only `workers` jobs execute at once; results still publish in order.
        for item in items:
            context = copy_context()
            futures.append(pool.submit(context.run, run, item))
        for index, future in enumerate(futures):
            yield future.result()
            # Release private relation maps as soon as the caller merges them.
            futures[index] = None
    except BaseException:
        cancelled.set()
        if errors:
            raise errors[0]
        raise
    finally:
        cancelled.set()
        for future in futures:
            if future is not None:
                future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
