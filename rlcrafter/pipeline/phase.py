"""One journal line wherever a worker's phase changes, for monitors to read.

Every monitor written against this pool has tried to reconstruct a worker's
state from the outside -- ``ps`` fields, ``/proc``, CPU sampling -- and every
reconstruction returned a constant: a lifetime CPU average never describes the
present, an argv match is true forever, and work burning inside an oracle
container reads as 0% on the worker's own pid.  Measured on the
glm5.3flash-migrated pool 2026-08-27: worker_00's round 15 ran 3h23m as a
single ``START`` line in progress.log, 46% of it inside tool calls during
which every file a monitor could read was frozen.  The worker knew precisely
which of the four states it was in -- evaluating, in a backend child, in the
oracle container, waiting on the endpoint -- and published none of them.

So trusted code journals the phase at the transitions it already owns, and
monitors read the last line instead of guessing.  ``RLCRAFTER_PHASE_FILE`` names the
journal (run_worker.sh points it beside progress.log); unset means no journal
and no cost, which is every non-pool run.  ``RLCRAFTER_PHASE_ROUND`` rides along so
a line can be joined to progress.log without timestamp arithmetic.

The journal is append-only and the current state is the last line *plus* a
liveness check on its ``pid``: a process that dies mid-phase leaves the phase
it died in, which is exactly what an operator wants to read, and pairing it
with ``kill -0`` is the one /proc question that answers reliably.

Since the move to HTCondor a line also carries its ``host``.  A pool runs
inside a slot on an execute node while the operator reads the journal from the
submit node, so the ``kill -0`` above is only meaningful when the reader is on
the machine the line names -- and a pid tested on the wrong host answers
confidently and at random.  A reader off-host has ``condor_q`` for the job's
state and the line's own ``at`` for whether it is still moving.

A journal must never cost a round: an unwritable path warns once to stderr
(which lands in the round log) and stays silent after.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from . import budget

_warned = False
_DETAIL: ContextVar[tuple[int, dict] | None] = ContextVar("ink_phase_detail", default=None)
_ROUND = ContextVar("rlcrafter_phase_round", default=None)


def current_round():
    value = _ROUND.get()
    return value if value is not None else os.environ.get("RLCRAFTER_PHASE_ROUND", "")


@contextmanager
def round_scope(number):
    token = _ROUND.set(number)
    try:
        yield
    finally:
        _ROUND.reset(token)


@contextmanager
def scope(**detail: object):
    """Attach one function's identity to every phase in its fan-out thread."""

    token = _DETAIL.set((threading.get_ident(), detail))
    try:
        yield
    finally:
        _DETAIL.reset(token)


def note(phase: str, **detail: object) -> None:
    """Append one phase line if this process was given a journal."""

    budget.phase(phase)
    path = os.environ.get("RLCRAFTER_PHASE_FILE", "").strip()
    if not path:
        return
    entry: dict[str, object] = {
        # Local time with offset, the same clock progress.log's `date -Is`
        # writes, so the two journals join by eye.
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        # pid AND host: a pool now runs inside a Condor slot on an execute
        # node, so a bare pid names a process on a machine the reader is not
        # on, and "is 21883 alive?" answered locally is a coin toss.  The pair
        # is what makes a liveness check honest from the submit node.
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "phase": phase,
    }
    round_number = str(current_round()).strip()
    if round_number.isdigit():
        entry["round"] = int(round_number)
    held = _DETAIL.get()
    if held is not None and held[0] == threading.get_ident():
        entry.update(held[1])
        entry["thread"] = threading.get_native_id()
    entry.update(detail)
    global _warned
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as error:
        if not _warned:
            _warned = True
            print(
                f"rlcrafter: phase journal {path!r} is unwritable ({error}); "
                "continuing without one",
                file=sys.stderr,
            )


__all__ = ["note", "scope"]
