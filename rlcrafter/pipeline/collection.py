"""Collect cyclic garbage between timed work, never across its deadlines.

The free-threaded collector stops every Python thread in the process. Reader
children keep running, but their parents cannot drain pipes or service wall
deadlines. One process-wide coordinator protects function lifetimes and direct
reader/staging calls. When collection is due after a slot-width of admissions
(including admissions separated by idle gaps),
collection happens at the next idle boundary. With memory headroom, new roots
may refill slots while peers finish. Memory pressure closes admissions early;
existing work and helpers drain before collection. Reference counting remains
enabled.
"""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
import gc
import threading
import time
import weakref


_reclaimers = weakref.WeakSet()
_reclaimers_lock = threading.Lock()
_trim = None


def register_reclaimer(owner):
    """Register a reusable memory cache without extending its lifetime."""
    with _reclaimers_lock:
        _reclaimers.add(owner)


def trim_allocator():
    """Return free libc arenas where supported; Python's collector owns its heaps."""
    global _trim
    if _trim is None:
        try:
            import ctypes
            _trim = ctypes.CDLL('libc.so.6').malloc_trim
            _trim.argtypes = [ctypes.c_size_t]
            _trim.restype = ctypes.c_int
        except (OSError, AttributeError):
            _trim = False
    if _trim:
        _trim(0)


class _Ticket:
    def __init__(self):
        self.users = 1


class Coordinator:
    def __init__(self, admissions=None):
        self._condition = threading.Condition()
        self._current = ContextVar(f'rlcrafter_collection_{id(self)}', default=None)
        self._active = set()
        self._admissions = admissions
        self._window = 1
        self._admitted = 0
        self._was_enabled = False
        self._draining = False
        self._collecting = False
        self._reason = 'idle'
        self._collections = 0
        self._last_collection = float('-inf')
        self._reclaimed = {}

    @staticmethod
    def _due():
        threshold = gc.get_threshold()[0]
        return threshold > 0 and gc.get_count()[0] >= threshold

    @staticmethod
    def _pressure_due():
        from .memory import collection_pressure
        return collection_pressure()

    def snapshot(self):
        with self._condition:
            return dict(active=len(self._active), admitted=self._admitted,
                        draining=self._draining, collecting=self._collecting,
                        collections=self._collections, reclaimed=dict(self._reclaimed))

    def request(self, reason='memory_pressure'):
        """Drain active work or reclaim an idle heap, coalescing polling callers."""
        with self._condition:
            if self._collecting:
                return False
            if self._active and self._was_enabled:
                self._draining = True
                self._reason = reason
                return True
            if self._active or time.monotonic() - self._last_collection < 30:
                return False
            # No lease will leave an already idle process. Claim collection
            # here instead of waiting forever behind the admission latch.
            self._was_enabled = gc.isenabled()
            gc.disable()
            self._collecting = True
            admitted = self._admitted
        self._collect(reason, admitted)
        return True

    @contextmanager
    def protected(self, *, stopped=None):
        with self._condition:
            ticket = self._current.get()
            if stopped is not None and stopped():
                raise CancelledError('stopped while waiting for garbage collection')
            if ticket in self._active:
                # copy_context carries the lease to relation helpers. They
                # must finish even when new independent work is being held.
                ticket.users += 1
            else:
                if self._draining or self._collecting:
                    self._note('waiting_collection')
                while self._draining or self._collecting:
                    if stopped is not None and stopped():
                        raise CancelledError('stopped while waiting for garbage collection')
                    self._condition.wait(.1)
                if not self._active:
                    from ..limits import get
                    self._window = max(1, self._admissions if self._admissions is not None
                                       else get('concurrency.function_slots'))
                    self._was_enabled = gc.isenabled()
                    gc.disable()
                ticket = _Ticket()
                self._active.add(ticket)
                self._admitted += 1
            token = self._current.set(ticket)
        try:
            yield
        finally:
            self._current.reset(token)
            self._leave(ticket)

    def _restore(self, *, collected=False):
        if self._was_enabled:
            gc.enable()
        self._was_enabled = False
        # An idle gap is not a new batch. Otherwise a single paged read either
        # forces a full-heap sweep or can never reach the admission threshold.
        # Automatic GC may run while idle; active timed work still disables it.
        if collected:
            self._admitted = 0
        self._draining = False
        self._collecting = False
        self._reason = 'idle'
        self._condition.notify_all()

    def _leave(self, ticket):
        check_pressure = False
        with self._condition:
            ticket.users -= 1
            if ticket.users:
                return
            self._active.remove(ticket)
            due = self._was_enabled and self._admitted >= self._window and self._due()
            if self._active:
                check_pressure = due and not self._draining
                collect = False
            elif not self._was_enabled or not (due or self._draining):
                self._restore()
                return
            else:
                collect = self._collecting = True
                reason = self._reason if self._draining else 'allocation_threshold'
                admitted = self._admitted
        if not collect:
            # Read cgroup accounting outside the coordinator lock. An ordinary
            # batch should refill idle slots instead of waiting for its slowest
            # member when there is room for the next function's allocations.
            if check_pressure and self._pressure_due():
                self.request('memory_headroom')
            return
        self._collect(reason, admitted)

    def _collect(self, reason, admitted):
        started = time.monotonic()
        collected = None
        reclaimed = {}
        try:
            self._note('garbage_collection', reason=reason, admissions=admitted)
            if (reason in {'memory_pressure', 'memory_headroom'}
                    or (reason == 'released_report' and self._pressure_due())):
                with _reclaimers_lock:
                    owners = list(_reclaimers)
                for owner in owners:
                    name = type(owner).__module__ + '.' + type(owner).__qualname__
                    try:
                        reclaimed[name] = reclaimed.get(name, 0) + owner.reclaim()
                    except Exception as error:
                        self._note('memory_reclaim_failed', cache=name,
                                   error=f'{type(error).__name__}: {error}')
                owners.clear()
            collected = gc.collect()
            trim_allocator()
        finally:
            seconds = time.monotonic()-started
            # Keep admissions closed through reporting and restoration, even
            # if a collector callback raises or cancellation interrupts GC.
            try:
                self._note('garbage_collection_done', reason=reason, admissions=admitted,
                           seconds=round(seconds, 6), collected=collected, reclaimed=reclaimed)
            finally:
                with self._condition:
                    self._collections += 1
                    self._last_collection = time.monotonic()
                    self._reclaimed = reclaimed
                    self._restore(collected=True)

    @staticmethod
    def _note(name, **details):
        # Lazy to avoid the budget/phase imports owning this coordinator.
        from . import phase
        phase.note(name, **details)


_coordinator = Coordinator()


def protected(*, stopped=None):
    return _coordinator.protected(stopped=stopped)


def request(reason='memory_pressure'):
    return _coordinator.request(reason)
