"""One cooperative deadline for a function's complete decompilation.

The Datalog backends retain their own scopes for direct engine callers, but
must fit within this deadline when a function run owns one.  Python walks
check it as they work; blocking operations use the remaining time.  Expiry
unwinds the function normally, releasing its slot and any oracle lock.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from math import inf
import threading
from time import monotonic

from . import memory as _memory
from . import collection


@dataclass
class _Budget:
    deadline: float
    seconds: float
    thread: int
    function: str | None
    source: str | None
    phase: str = "preparing"
    operation: str = ""
    # The limit this window was opened under, so a refusal names the setting
    # and its environment variable: ``pipeline.seconds`` for one function.
    setting: str = "pipeline.seconds"
    # The seconds the stage answers reused in this window took when they were
    # computed (DESIGN 20.222): one list, shared with the copies of the window
    # that helper threads hold.
    reused: list = field(default_factory=list)


_CURRENT: ContextVar[_Budget | None] = ContextVar("ink_function_budget", default=None)
_CANCELLED: ContextVar[threading.Event | None] = ContextVar("rlcrafter_work_cancelled", default=None)


@contextmanager
def inherit(cancelled: threading.Event):
    """Use the same program window on an explicitly scheduled helper thread."""
    held = _CURRENT.get()
    token = _CURRENT.set(replace(held, thread=threading.get_ident()) if held else None)
    cancellation = _CANCELLED.set(cancelled)
    try:
        check()
        yield
        check()
    finally:
        _CANCELLED.reset(cancellation)
        _CURRENT.reset(token)


class StagingTimeout(RuntimeError):
    """Private stack construction expired; the saved stack is unchanged."""


def _current() -> _Budget | None:
    held = _CURRENT.get()
    # Free-threaded Python may inherit ContextVars into a newly started thread.
    # A child function must open its own window after taking its node slot.
    return held if held is not None and held.thread == threading.get_ident() else None


@contextmanager
def scope(*, function: str | None = None, source: str | None = None, fresh: bool = False,
          seconds: float | None = None, setting: str | None = None, reused: list | None = None):
    """Open a function window, or reuse the current function's nested scope.

    ``seconds`` sets a fresh window's length (0 disables it); omitted, it is the
    pipeline's per-function limit. The setting names this window in every
    refusal and engine deadline. Engines use the open deadline rather than
    applying a second, potentially smaller default inside it. ``reused`` is
    the caller's list for the seconds :func:`credit` notes in a fresh window.
    """

    held = _current()
    if held is not None and not fresh:
        check()
        yield
        check()
        return
    # Lazy import: the evaluator's public timeout type and setting remain the
    # single definitions, and the engine imports this module too.
    from ..engine.evaluator import _pipeline_timeout

    seconds = _pipeline_timeout() if seconds is None else (float(seconds) if seconds > 0 else inf)
    cancellation = _CANCELLED.get()
    with collection.protected(stopped=cancellation.is_set if cancellation is not None else None):
        token = _CURRENT.set(
            _Budget(monotonic() + seconds, seconds, threading.get_ident(), function, source,
                    setting=setting or "pipeline.seconds", reused=[] if reused is None else reused)
        )
        try:
            yield
            check()
        finally:
            _CURRENT.reset(token)


def phase(name: str) -> None:
    held = _current()
    if held is not None:
        held.phase = name


def credit(seconds: float) -> None:
    """Note what a reused stage answer took when it was computed (DESIGN 20.222).

    A function's recorded seconds are what its evaluation costs to compute, as
    they are for a program served whole from the completed programs: the wall
    time of this window plus these. A comparison of two evaluations then reads
    a change of cost, not which of the two found more answers in memory.
    """

    held = _CURRENT.get()
    if held is not None:
        held.reused.append(float(seconds))


@contextmanager
def staging():
    """Bound one private edit replay without starting a function's clock."""
    from ..limits import get
    seconds = get("pipeline.staging_seconds")
    held = _current()
    with collection.protected():
        deadline = min(monotonic() + seconds, held.deadline if held else inf)
        token = _CURRENT.set(_Budget(deadline, seconds, threading.get_ident(), None, None,
                                    phase="rule staging", operation="rule staging",
                                    setting="pipeline.staging_seconds"))
        try:
            yield
            check()
        finally:
            _CURRENT.reset(token)


def remaining() -> float:
    held = _current()
    return inf if held is None else max(0.0, held.deadline - monotonic())


def deadline() -> float | None:
    """The absolute (monotonic) end of this thread's open window, or None without one."""

    held = _current()
    return None if held is None else held.deadline


def variable_of(setting: str) -> str:
    """The environment variable of a limit, for a refusal that names both (``"" `` when none)."""

    from ..limits import _ENV

    names = _ENV.get(setting) or ()
    return names[0] if names else ""


def window() -> dict | None:
    """This thread's open program window: its length, the limit it came from and what is left."""

    held = _current()
    if held is None:
        return None
    return {
        "seconds": held.seconds, "setting": held.setting, "variable": variable_of(held.setting),
        "remaining": max(0.0, held.deadline - monotonic()), "function": held.function, "source": held.source,
    }


def describe(default_seconds: float, default_setting: str = "pipeline.seconds") -> str:
    """The window in force as ``"600s, pipeline.seconds, RLCRAFTER_PIPELINE_TIMEOUT"``.

    Without an open window the engine's own default is described, so a direct
    engine caller and a program under a window both see which limit ended them.
    """

    held = _current()
    seconds, setting = (held.seconds, held.setting) if held is not None else (default_seconds, default_setting)
    text = "no limit" if seconds == inf else f"{seconds:.0f}s"
    variable = variable_of(setting)
    return f"{text}, {setting}" + (f", {variable}" if variable else "")


def check() -> None:
    cancelled = _CANCELLED.get()
    if cancelled is not None and cancelled.is_set():
        from concurrent.futures import CancelledError
        raise CancelledError("parallel program work cancelled")
    held = _current()
    if held is None or monotonic() < held.deadline:
        # The memory watch of this thread's evaluation, if any (DESIGN 20.37):
        # a threshold sample, or the container's soft limit by name.
        _memory.tick()
        return
    if held.operation:
        raise StagingTimeout(
            f"rule staging exceeded its {held.seconds:g}s budget (pipeline.staging_seconds) "
            f"during {held.phase}; no pending edits or shared rules were changed"
        )
    from ..engine.evaluator import PipelineTimeout

    subject = f"function {held.function!r}" if held.function else "function program"
    source = f" in {held.source}" if held.source else ""
    variable = variable_of(held.setting)
    raise PipelineTimeout(
        f"{subject}{source} exceeded its {held.seconds:g}s pipeline budget "
        f"during {held.phase} ({held.setting}" + (f", {variable}" if variable else "") + "); "
        "this budget includes Datalog, emission and their measurements"
    )


def checked(items, *, check_deadline=None):
    """Check row walks, also honoring a direct backend evaluation's deadline."""

    if check_deadline is None and _current() is None and _CANCELLED.get() is None:
        yield from items
        return
    checkpoint = check if check_deadline is None else check_deadline
    checkpoint()
    for index, item in enumerate(items):
        if index % 256 == 0:
            checkpoint()
        yield item
    checkpoint()


@contextmanager
def locked(lock):
    """Wait for a shared lock without outliving this function's deadline."""

    while True:
        check()
        # Recheck cancellation even when there is no program deadline.
        if lock.acquire(timeout=min(remaining(), 0.1)):
            break
    try:
        check()
        yield
    finally:
        lock.release()
