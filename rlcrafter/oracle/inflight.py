"""The oracle run directories a check is using now, across processes (DESIGN 20.56, 20.107).

Evaluations of different lanes ask the oracle at once and share a judge's run
directory. A check holds its run directory from before creating it to its end;
the judge's retention prune (``agent/judge.py``) lists the run directories
first and then removes only those no check holds, so a directory created after
the listing is never a candidate and one in use is never removed, whichever
lane's evaluation prunes.

Since the evaluator process (DESIGN 20.107) judges beside the learner process,
a hold is also a shared lock on the directory's sibling ``<directory>.hold``
file, and the prune removes a directory only while it holds that file
exclusively. A holder re-checks that the lock file it locked is still the one
at the path, so a prune that removed the file never strands a holder on an
unlinked one.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
import threading

_LOCK = threading.Lock()
_HELD: dict[str, int] = {}


def key(path) -> str:
    """How a run directory is named here: its absolute path, unresolved."""
    return os.path.abspath(os.fspath(path))


def _hold_file(name: str) -> str:
    return name + ".hold"


def _lock(name: str, mode: int) -> int | None:
    """An open descriptor of the directory's current hold file, locked in ``mode``; None if busy."""
    hold = _hold_file(name)
    while True:
        descriptor = os.open(hold, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
        try:
            fcntl.flock(descriptor, mode)
        except BlockingIOError:
            os.close(descriptor)
            return None
        except OSError:
            os.close(descriptor)
            raise
        try:
            if os.fstat(descriptor).st_ino == os.stat(hold).st_ino:
                return descriptor
        except FileNotFoundError:
            pass
        os.close(descriptor)   # a prune removed this file meanwhile: lock the current one


@contextmanager
def holding(path):
    """Hold ``path`` while a check uses it; enter before creating the directory."""
    name = key(path)
    with _LOCK:
        _HELD[name] = _HELD.get(name, 0) + 1
    descriptor = None
    try:
        try:
            descriptor = _lock(name, fcntl.LOCK_SH)
        except OSError:
            descriptor = None   # no writable parent: this process's own hold still applies
        yield
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with _LOCK:
            if _HELD[name] > 1:
                _HELD[name] -= 1
            else:
                del _HELD[name]


def held() -> frozenset[str]:
    """The run directories some check of this process holds now (``key`` of each)."""
    with _LOCK:
        return frozenset(_HELD)


def claim(path) -> int | None:
    """Exclusive use of ``path`` for removal; None while any process holds it."""
    name = key(path)
    if name in held():
        return None
    try:
        return _lock(name, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None


def release(path, descriptor: int) -> None:
    """End a removal claim: the hold file goes with the directory it guarded."""
    try:
        os.unlink(_hold_file(key(path)))
    except FileNotFoundError:
        pass
    finally:
        os.close(descriptor)
