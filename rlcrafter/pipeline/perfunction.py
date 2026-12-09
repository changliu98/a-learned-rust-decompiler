"""Run the one sequence once per function, bounded by a node-wide slot count.

Chang, 2026-08-31, after the joint pool's first from-zero night: "each function
will run in its individual datalog program plus solver emit, and we do function
level parallel".

Why this exists.  A draw used to be one Datalog program over every function at
once: one evaluation, one emission.  That shares an address
space nothing asked to share.  Node identity is ``uuid(kind, A, B)`` over
values that are only unique *within* a function, so two functions' statements
can land on one id, and with a hundred and thirty of them in one graph the
emitter's coordinate checks are the first place anyone finds out.  Measured on
the ojoint pool that night: two workers built competing id schemes, the
collision surfaced as 270,492 missing ``c_ast_edge`` node references and
``coordinate (2000000000, 'item', 7) names both 7 and 3000000007``, and nearly
six hours went to arbitrating it.  One function per program cannot collide with
another function at all -- the whole class is gone by construction, not by a
rule the model has to learn.

It is also cheaper.  ``_scoped_module``'s own note measured one function at
7.3s against over six minutes for a hundred: join cost is superlinear in the
facts, so a hundred and thirty small programs beat one large one even before
the parallelism.

What this module does NOT do.  It is not a second evaluator and not a second
run sequence: every function goes through ``Decompiler._run_once`` exactly as
before, one program at a time.  This is the fan-out around that sequence and
nothing else.  Aggregation is deliberately dumb -- concatenation and per
function verdicts -- because deciding which function's failure *matters* is the
gate's job, not this module's.

Slots.  ``RLCRAFTER_FUNCTION_SLOTS`` (default 16) bounds how many function programs
are in flight at once, and the bound is **node-wide**, not per worker: eight
workers each fanning out sixteen would put well over a hundred evaluations on
one machine.
The counter is a directory of lock files under ``RLCRAFTER_FUNCTION_SLOT_DIR``
(default ``/tmp/rlcrafter-function-slots``), taken with ``flock``; /tmp is right here
because a pool is one Condor job on one node, and the leases must not outlive
it. A slot covers evaluation, complete evidence retention, and release of the
raw graph. Memory pressure pauses new admissions without lowering the slot cap.
"""

from __future__ import annotations

from ..limits import get as get_limit

from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import CancelledError, as_completed
from contextlib import ExitStack
import dataclasses
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import itertools
import os
import re
from pathlib import Path
import sys
import threading
import time
import traceback
from typing import TYPE_CHECKING

from . import budget, collection, phase, function_queue
from ..input_kind import FUNCTION_RELATION

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .decompiler import Decompiler, RunResult
    from ..reader.facts import AssemblyModule


DEFAULT_SLOTS = get_limit("concurrency.function_slots")
DEFAULT_SLOT_DIR = "/tmp/rlcrafter-function-slots"


def slot_count() -> int:
    return get_limit("concurrency.function_slots")


class SlotUnavailable(OSError):
    """The node-wide slot gate could not hand out a slot.

    Its own class so the fan-out can report it as one function's failure, with
    the reason already decoded, instead of letting a raw OSError out of
    ``acquire`` and past the caller's guard.
    """


class NodeSlots:
    """A counting semaphore shared by every worker process on this node.

    ``flock`` on one file per slot, because that is the one primitive that
    releases on process death: a worker killed mid-pipeline must not strand a
    slot, and no cleanup path can be trusted to run after ``kill -9``
    (CLAUDE.md, Operations).  Acquisition scans the slots in a rotating order
    so a stampede does not queue every worker behind slot 0.
    """

    def __init__(self, count: int, directory: str | os.PathLike[str] | None = None):
        self.count = count
        self.asked = count
        self.directory = Path(
            directory
            or os.environ.get("RLCRAFTER_FUNCTION_SLOT_DIR")
            or DEFAULT_SLOT_DIR
        )
        self._next = 0
        self._turn = threading.Lock()
        self._agreed = False

    def _agree_capacity(self) -> None:
        """Take the capacity from the node, not from this process's belief.

        The slot files are shared, but `count` was not: a process asking for
        96 takes slots 000-095 while one asking for 24 takes 000-023, so the
        node-wide cap was max() over every process's environment and any job
        that believed in a bigger number silently widened the gate for every
        other job on the machine.  Measured 2026-09-14: three jobs exporting
        96, 24 and 8 permitted ~128 concurrent containers, container startup
        passed the 180 s docker timeout, and 77% of samples died as
        infrastructure errors while the box sat at 31% cpu.

        The first process to reach a slot directory records the capacity
        there; every later one honours it and says so.  Deleting the file
        (or the directory) is how an operator changes the number, which is
        the same gesture that already clears stale slots.
        """

        if self._agreed:
            return
        self._agreed = True
        record = self.directory / "capacity"
        try:
            handle = os.open(record, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                agreed = int(record.read_text().split()[0])
            except (OSError, ValueError, IndexError):
                return
            if agreed > 0 and agreed != self.count:
                sys.stderr.write(
                    f"node slot gate {self.directory}: this process asked for "
                    f"{self.count} slots; the node agreed {agreed} when the gate "
                    f"was opened, and that is what applies. Delete "
                    f"{record} to change it.\n"
                )
                self.count = agreed
                self._next %= self.count
            return
        except OSError:
            return
        try:
            os.write(handle, f"{self.count} {os.getpid()}\n".encode())
        finally:
            os.close(handle)

    def _ensure_directory(self) -> None:
        # Created from `acquire`, not the constructor: the constructor runs in
        # `run_functions` before any function's try begins, so a read-only /tmp
        # or a slot directory owned by another uid escaped as a raw
        # PermissionError and killed the whole draw -- exactly the case
        # SlotUnavailable exists to scope to one function.  mkdir with
        # exist_ok is one stat once the directory exists.
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise SlotUnavailable(
                f"cannot take a function slot: the slot directory "
                f"{self.directory} could not be created "
                f"({errno.errorcode.get(error.errno, error.errno)}: "
                f"{error.strerror}). The slot directory is node-wide and "
                f"shared by every pool on this machine "
                f"(RLCRAFTER_FUNCTION_SLOT_DIR={self.directory}); it is not a "
                "fault in the rules or in this function"
            ) from error

    def _start(self) -> int:
        with self._turn:
            index = self._next
            self._next = (self._next + 1) % self.count
            return index

    def acquire(self, poll: float = 0.25, *, deadline: float | None = None,
                stopped: Callable[[], bool] | None = None) -> int:
        from .memory import admission_blocked
        self._ensure_directory()
        self._agree_capacity()
        start = self._start()
        waiting_memory = False
        while True:
            if stopped is not None and stopped():
                raise CancelledError("campaign stopped while waiting for a function slot")
            if deadline is not None and time.monotonic() >= deadline:
                raise SlotUnavailable("diagnostic deadline expired while waiting for a node slot")
            blocked = admission_blocked()
            if blocked != waiting_memory:
                phase.note('waiting_memory' if blocked else 'waiting_slot', slots=self.count)
                waiting_memory = blocked
            if blocked:
                collection.request('memory_pressure')
                time.sleep(min(poll, max(0.0, deadline - time.monotonic())) if deadline is not None else poll)
                continue
            for offset in range(self.count):
                index = (start + offset) % self.count
                path = self.directory / f"slot-{index:03d}"
                try:
                    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                except OSError as error:
                    # Opening the slot file is not the same as failing to take
                    # the lock, and only the second one means "busy, try the
                    # next".  The slot directory is shared by every pool on the
                    # node, so a leftover owned by another uid, a full or
                    # read-only /tmp, or a missing directory all arrive here --
                    # as a raw OSError outside this function's caller's try, so
                    # it killed the whole draw with a Python traceback and no
                    # subject (recurring lesson 2).
                    raise SlotUnavailable(
                        f"cannot take a function slot: {path} could not be "
                        f"opened ({errno.errorcode.get(error.errno, error.errno)}: "
                        f"{error.strerror}). The slot directory is node-wide and "
                        f"shared by every pool on this machine "
                        f"(RLCRAFTER_FUNCTION_SLOT_DIR={self.directory}); it is not a "
                        "fault in the rules or in this function"
                    ) from error
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(handle)
                    continue
                # The container may have filled while we scanned busy slots.
                if admission_blocked():
                    self.release(handle)
                    break
                return handle
            time.sleep(min(poll, max(0.0, deadline - time.monotonic())) if deadline is not None else poll)

    @staticmethod
    def release(handle: int) -> None:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


def keep_knowledge() -> bool:
    """Whether a draw keeps every function program's knowledge base.

    ``RLCRAFTER_DRAW_KEEP_KNOWLEDGE=0`` releases each program's graph as soon as the
    function is measured, keeping ``DroppedKnowledge`` in its place.  The
    default keeps it: a worker's reading tools serve one function's own base
    after the draw (``query_facts(function=)``, ``trace_fact``), and the judge
    publishes the oracle's evidence into it.
    """

    raw = (os.environ.get("RLCRAFTER_DRAW_KEEP_KNOWLEDGE") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _evidence_rows(outcomes, error=None) -> list[tuple[str, tuple]]:
    """The rows a check's reports resolve to fact ids: every level refusal's and every error's.

    Read off the program's results and refusals (``(result, refused)`` pairs) while
    its graph is still in memory, so the reports that finish the evaluation never
    reload a paged graph to name them (DESIGN 20.58).
    """
    rows: list[tuple[str, tuple]] = []

    def of_levels(levels) -> None:
        for emissions in (levels or {}).values():
            for emission in emissions:
                for refusal in getattr(emission, "refusals", ()):
                    rows.extend(refusal.rows)

    for result, refused in outcomes:
        for held in (result, refused):
            if held is not None:
                of_levels(getattr(held, "levels", None))
                rows.extend(getattr(held, "rows", ()) or ())
    if error is not None:
        of_levels(getattr(error, "levels", None))
        rows.extend(getattr(error, "rows", ()) or ())
    return rows


def _release_result(run: "RunResult") -> "RunResult":
    """One finished function's result, stripped to what the DRAW still reads.

    A draw keeps every finished run until it ends, so a process measuring a
    whole corpus grows by whatever each run retains.  Three fields are the
    reading tools' and nobody else's: ``c_lines`` and ``c_placements`` are
    what ``read_rust``/``trace_fact`` walk to put a fact under a line, and
    ``c_located`` was already published into the function's own graph during
    the run.

    What stays is what a check reads on the whole draw: every level's text and
    refusals (``levels``, each emission without its line attribution), the
    spelled counts and the fact count behind ``DroppedKnowledge``.
    """

    levels = {
        level: tuple(dataclasses.replace(emission, lines=()) for emission in emissions)
        for level, emissions in (getattr(run, "levels", None) or {}).items()
    }
    return dataclasses.replace(
        run,
        knowledge=DroppedKnowledge(run.knowledge),
        c_lines=(),
        c_placements=(),
        c_located=(),
        levels=levels,
    )


def _trim_allocator() -> None:
    """Release free allocator arenas after a draw drops its graphs."""
    collection.trim_allocator()


def _rss_mib() -> int:
    """This process's resident size, so a retention line can be read against it."""

    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") // 1048576
    except Exception:  # noqa: BLE001 - a missing /proc costs a number, not a run
        return -1


def _heap_note(index: int) -> None:
    """What the process is actually holding, by type, once in a long while.

    A cell over a whole corpus grew ~40 MB per function FINISHED while every
    run it kept measured 12 KB (2026-09-16), so the bytes are not in the
    runs and no amount of reading the draw's code finds them.  With
    ``RLCRAFTER_DRAW_HEAP_EVERY`` set, every Nth finished function walks the heap
    and writes the largest types by summed ``getsizeof`` beside the RSS.  The
    walk costs seconds and is never on by default.
    """

    every = os.environ.get("RLCRAFTER_DRAW_HEAP_EVERY")
    path = os.environ.get("RLCRAFTER_DRAW_RETENTION_LOG")
    if not every or not path:
        return
    try:
        step = int(every)
    except ValueError:
        return
    if step <= 0 or index % step:
        return
    try:
        import gc
        from collections import Counter

        # A debug sample must not stop peer functions inside their deadlines.
        # Ask the shared coordinator to collect when those functions drain;
        # this sample describes the currently tracked heap, including garbage.
        collection.request('heap_sample')
        sizes: "Counter[str]" = Counter()
        counts: "Counter[str]" = Counter()
        for obj in gc.get_objects():
            name = type(obj).__name__
            counts[name] += 1
            try:
                sizes[name] += sys.getsizeof(obj)
            except Exception:  # noqa: BLE001 - some objects refuse to be sized
                pass
        top = " ".join(
            "%s=%d/%.0fMB" % (name, counts[name], total / 1048576)
            for name, total in sizes.most_common(8)
        )
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s HEAP pid=%d i=%d rss=%dMiB tracked=%d | %s\n" % (
                time.strftime("%H:%M:%S"), os.getpid(), index, _rss_mib(),
                sum(counts.values()), top))
    except Exception:  # noqa: BLE001 - accounting never fails a function
        pass


def _retention_note(outcome: "FunctionRun", index: int) -> None:
    """Write what one finished run still holds, field by field.

    A long draw's growth is decided by what a run retains, and guessing which
    field holds the bytes cost two restarts on 2026-09-15.  With
    ``RLCRAFTER_DRAW_RETENTION_LOG`` set, one run in every
    ``RLCRAFTER_DRAW_RETENTION_EVERY`` (64 by default) is measured by pickling each
    field on its own, so the next reading names the field instead of the
    process.  Measuring is never allowed to fail a function.
    """

    path = os.environ.get("RLCRAFTER_DRAW_RETENTION_LOG")
    if not path:
        return
    try:
        every = int(os.environ.get("RLCRAFTER_DRAW_RETENTION_EVERY") or 64)
    except ValueError:
        every = 64
    if every <= 0 or index % every:
        return
    import pickle

    def sized(value) -> int:
        try:
            return len(pickle.dumps(value, protocol=5))
        except Exception:  # noqa: BLE001 - measured, never raised
            pass
        try:  # a frozen default is a mappingproxy, which pickle refuses
            return len(pickle.dumps(dict(value), protocol=5))
        except Exception:  # noqa: BLE001 - an unmeasurable field reads as -1
            return -1

    try:
        parts = [f"pid={os.getpid()}", f"i={index}", f"fn={outcome.function}",
                 f"ok={int(outcome.ok)}"]
        parts.append(f"rss={_rss_mib()}MiB")
        result = outcome.result
        if result is not None:
            for field in (
                "c_source", "knowledge", "c_counts", "c_lines",
                "c_placements", "c_located", "offsets", "comments", "levels",
            ):
                parts.append(f"{field}={sized(getattr(result, field, None))}")
        parts.append(f"derived={sized(outcome.derived)}")
        parts.append(f"cost={sized(outcome.cost)}")
        parts.append(f"error={sized(outcome.error)}")
        parts.append(f"whole={sized(outcome)}")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%H:%M:%S ") + " ".join(parts) + "\n")
    except Exception:  # noqa: BLE001 - accounting never fails a function
        pass


def _release_frames(error: BaseException) -> None:
    """Clear the locals of every frame a refusal's traceback holds.

    A refused program's exception carries its traceback, and the traceback
    holds every frame of the failed run -- and those frames hold the engine
    and its whole graph, the same graph ``RLCRAFTER_DRAW_KEEP_KNOWLEDGE=0`` just
    declined to keep on the run.  The traceback stays printable; only the
    frames' variables go, chained causes and contexts included.  The frame
    still executing (the fan-out's own) refuses to be cleared and is nulled
    by hand at the call site.
    """

    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        pending.append(current.__cause__)
        pending.append(current.__context__)


class DroppedKnowledge:
    """What a run keeps of its knowledge base once the base itself is released.

    A held-out cell measures every function of a corpus in one draw and reads
    none of the programs back: no reading tool asks for one, and the judge
    publishes into a base only where the run still holds one.  Keeping every
    program's graph until the draw ends is what took one cell of 757
    ExeBench functions to 49 GB, growing, on 2026-09-15 (the second host OOM
    that day).  Under ``RLCRAFTER_DRAW_KEEP_KNOWLEDGE=0`` each run keeps this
    instead: the fact count and the ``llvm_function`` rows, the two reads the
    report layer makes of a per-function result (``fact_count`` in the result
    report, ``_function_names``).  Every other relation reads as empty and no
    row resolves to a fact id.  It stays the run's ``facts``: the draw's own
    ``DrawKnowledge`` asks every function's base for the ``llvm_function``
    rows, and that mapping is what puts a NAME on each emitted count, which
    is what the R2I reference is looked up by.  Read it as absent and nothing
    is scored at all -- measured 2026-09-16, every function back as
    ``r2i: None`` on a base that scored 0.8588, 0.6287 and 0.6540 with the
    graphs kept.
    """

    __slots__ = ("fact_count", "_functions")

    def __init__(self, base) -> None:
        self.fact_count = int(getattr(base, "fact_count", 0) or 0)
        try:
            self._functions = tuple(base.rows(FUNCTION_RELATION) or ())
        except Exception:  # noqa: BLE001 - a base that cannot answer keeps no names
            self._functions = ()

    def rows(self, relation: str) -> tuple:
        return self._functions if relation == FUNCTION_RELATION else ()

    def relations(self) -> tuple:
        return ()

    def identifier(self, relation: str, values) -> None:
        return None

    def add(self, relation: str, *values, **_kwargs) -> bool:
        """Accept the oracle's verdict and keep nothing.

        The judge publishes each function's verdict into that function's own
        program so an issue's fact ids resolve for a reading tool.  This
        program is over and no tool will read it, but the judge must not
        raise on the way past: a base that refused the row would make the
        verdict itself the casualty of housekeeping.
        """

        return False

    def trace(self, identifier: str, **_kwargs) -> dict:
        raise LookupError(
            f"fact {identifier!r} belongs to a function program released after "
            "its measurement (RLCRAFTER_DRAW_KEEP_KNOWLEDGE=0); nothing in it is "
            "traceable"
        )


@dataclass(frozen=True)
class FunctionRun:
    """One function's own program: what it produced, or what it raised.

    ``error`` is kept as the exception object rather than a string so the
    caller can still read the evidence rows an ``_EvidenceError`` carries.  A
    failure here is one function's failure; it never speaks for the draw.
    """

    function: str
    result: "RunResult | None" = None
    error: BaseException | None = None
    seconds: float = 0.0
    # The id this function holds in the WHOLE module, carried so a report can
    # name it the way `query_facts('llvm_function')` does.  It is meaningful
    # only because a scoped import keeps the module's identities
    # (`function_identities`); without that every scoped run would say 0.
    function_id: int | None = None
    # The refused run's own knowledge base, present only on failure (a
    # successful run's lives on ``result``).  A refusal's evidence rows live
    # in the graph that refused, and the single-program path always let the
    # model query that graph after a failure; dropping it here would make
    # every refusal fact id a dead pointer.  The thread's decompiler is
    # discarded after a failure rather than reset, so this snapshot is never
    # wiped by the next function on the thread.
    knowledge: object | None = None
    # Rows each clause landed in THIS function's program, read off the engine
    # before the thread moves on.  ``Engine.reset`` rebuilds the stage
    # runtimes for the next function, so a counter read after the draw sees
    # only the last function each thread ran -- summing those reported a
    # draw-wide ``derived: 0`` for every clause that fired on the other 120.
    # None when the backend keeps no counters, which the caller must report
    # as "uncounted", never as zero.
    derived: Mapping[str, int] | None = None
    # This program's own per-stage and per-clause cost, read off the engine
    # before the thread moves on, for the same reason ``derived`` is: the
    # engine is reset for the next function.  A rule that proposed 2.16M rows
    # to land 1,001 spent 16 of one stage's 18 seconds, and the only place
    # that is visible is this report.
    cost: Mapping[str, object] | None = None
    # Exact scoped input and reference identity, captured before evaluation
    # so refusals and successful emissions share a measurement-history key.
    input_digest: str | None = None
    # The ELF program this label's run is a slice of (Chang, 2026-10-10: one
    # input is exactly one ELF).  Every label of one ELF shares one program,
    # so its knowledge, ``derived`` and ``cost`` are the program's, counted once
    # per program by whoever sums them (Aggregate, DrawKnowledge), never once
    # per label.  None on an entry-rooted program of its own.
    program: str | None = None
    # Wall time includes retaining evidence; pipeline cost is reported separately.
    timing: Mapping[str, object] | None = None
    # The source signature the rules predict for the function at this label's
    # entry (contracts/signature.yaml), read from the program's rows before its
    # knowledge base is released: kept here because a dropped base reads empty.
    # None where no ELF program read it (DESIGN 20.29).
    signature: Mapping[str, object] | None = None
    # What the program held in memory (DESIGN 20.37): its measured bytes, its
    # largest relations, what the process held beside it, whether a memory
    # limit stopped it, and where its whole breakdown is (``read_memory``).
    # The program's, shared by its labels; None where no watch was open.
    memory: Mapping[str, object] | None = None
    reader_diagnostics: tuple[dict, ...] = ()

    @property
    def ok(self) -> bool:
        return self.result is not None

    @property
    def facts(self) -> "object | None":
        """The run's knowledge base, whichever side of ok it lives on."""

        if self.result is not None:
            return self.result.knowledge
        return self.knowledge


def _reference_digest(llvm) -> str:
    """The module's reference text by digest, computed once per module object (it never changes)."""

    found = getattr(llvm, "_rlcrafter_reference_digest", None)
    if found is None:
        found = hashlib.sha256((llvm.reference_text or llvm.text).encode("utf-8")).hexdigest()
        try:
            object.__setattr__(llvm, "_rlcrafter_reference_digest", found)
        except (AttributeError, TypeError):
            pass
    return found


def run_functions(
    make_decompiler: Callable[[], "Decompiler"],
    llvm: "AssemblyModule",
    names: Sequence[str],
    *,
    slots: int | None = None,
    slot_dir: str | os.PathLike[str] | None = None,
    on_done: Callable[[FunctionRun], None] | None = None,
    reuse=None,
    reuse_key=None,
    stopped: Callable[[], bool] | None = None,
) -> tuple[FunctionRun, ...]:
    """Run one program per name and return the runs in ``names`` order.

    Each worker reuses its decompiler's program setup, releasing completed
    knowledge and stage runtimes before another function can take its slot.
    Queued work honors ``stopped`` independently of completed-result reuse.
    """

    from ..reader import module_identities, rescope_module
    from ..reader.contract import require_inputs
    from ..engine.evaluator import PipelineTimeout

    require_inputs(llvm)
    stopped = stopped or getattr(reuse, 'stopped', None)
    ordered = [str(name) for name in names]
    if not ordered:
        return ()
    groups = elf_groups(llvm, ordered)
    if groups is not None:
        return _run_programs(make_decompiler, llvm, ordered, groups,
                             slots=slots, slot_dir=slot_dir, on_done=on_done,
                             reuse=reuse, reuse_key=reuse_key, stopped=stopped)
    identities = module_identities(llvm)
    round_number = phase.current_round()
    reference_digest = _reference_digest(llvm)
    limit = slots if slots is not None else slot_count()
    gate = NodeSlots(limit, slot_dir)
    # The node slots are the one bound (DESIGN 20.33): an evaluation running
    # alone may fill them, and evaluations running together share them.
    queue = function_queue.shared(limit, slot_dir)
    keep = keep_knowledge()
    # Presentation width never requires every completed graph to remain in
    # RAM. Unlike DroppedKnowledge, these snapshots retain all rows and traces.
    from ..engine.retained import KnowledgeStore
    store = KnowledgeStore() if keep else None
    local = threading.local()
    finished = threading.Lock()
    completed = itertools.count(1)

    def own_decompiler() -> "Decompiler":
        existing = getattr(local, "decompiler", None)
        if existing is None:
            existing = make_decompiler()
            local.decompiler = existing
        return existing

    def evaluate_one(name: str, lease: ExitStack) -> FunctionRun:
        identity = identities.get(name)
        function_id = identity[0] if identity else None
        started = time.monotonic()
        acquired_at = None
        slot_acquired_at = None
        reused: list[float] = []  # what the stage answers reused in this window took when computed
        handle = None
        decompiler = None
        input_digest = None
        with phase.round_scope(round_number), phase.scope(function=name, function_id=function_id, source=llvm.source_name):
            try:
                phase.note("waiting_slot")
                handle = gate.acquire(stopped=stopped)
                lease.callback(gate.release, handle)
                slot_acquired_at = time.monotonic()
                lease.enter_context(collection.protected(stopped=stopped))
                acquired_at = time.monotonic()
                # Fresh even if the interpreter inherits the spawning thread's
                # ContextVars. Each function gets its budget after taking a slot.
                with budget.scope(function=name, source=llvm.source_name, fresh=True, reused=reused):
                    phase.note(
                        "preparing", slot_wait_seconds=round(acquired_at - started, 3),
                        function_slot_wait_seconds=round(slot_acquired_at - started, 3),
                        collection_wait_seconds=round(acquired_at - slot_acquired_at, 3)
                    )
                    scoped = rescope_module(llvm, (name,))
                    scoped_digest = getattr(scoped, "source_digest", None) or hashlib.sha256(scoped.text.encode("utf-8")).hexdigest()
                    input_digest = hashlib.sha256((scoped_digest + ":" + reference_digest).encode()).hexdigest()
                    budget.check()
                    decompiler = own_decompiler()
                    run = decompiler._run_once(scoped)
                    phase.note("summarizing")
                    derived = _derived_by_rule(decompiler)
                    budget.check()
                    cost = _cost_of(decompiler)
                    budget.check()
                    if not keep:
                        run = _release_result(run)
                    outcome = FunctionRun(
                        name, run, None, time.monotonic() - started,
                        function_id, None, derived, cost,
                        input_digest=input_digest,
                        reader_diagnostics=tuple(getattr(decompiler, 'reader_diagnostics', ())),
                    )
            except BaseException as error:  # noqa: BLE001 - reported, never swallowed
                # Keep bounded scalar cost snapshots after a timeout. Do not
                # walk partial facts or treat the unfinished graph as a result.
                held = decompiler
                timed_out = isinstance(error, PipelineTimeout)
                out_of_memory = type(error).__name__ == 'MemoryExhausted'
                knowledge = (
                    None if timed_out or out_of_memory or not keep else
                    getattr(getattr(held, "engine", None), "knowledge", None)
                )
                local.decompiler = None
                outcome = FunctionRun(
                    name, None, error, time.monotonic() - started, function_id,
                    knowledge,
                    derived=None if timed_out else _derived_by_rule(held),
                    cost=_cost_of(held, partial=timed_out),
                    input_digest=input_digest,
                    reader_diagnostics=tuple(getattr(held, 'reader_diagnostics', ())),
                )
                # The explicit outcome owns the evidence. Traceback locals
                # must never retain the evaluator, stage caches or input graph
                # for every refused target in a complete binary. Keep frames
                # printable and preserve the exception's evidence attributes.
                _release_frames(error)
                _reset_completed(held)
                held = decompiler = scoped = knowledge = None
            finally:
                finished_at = time.monotonic()
                _reset_completed(decompiler)
            retention_started = time.monotonic()
            retention = {}
            if store is not None and outcome.facts is not None:
                phase.note('retaining_knowledge', storage='private_snapshot')
                retained = store.capture(outcome.facts, evidence=_evidence_rows(
                    ((outcome.result, outcome.error),), outcome.error))
                retention = retained.capture_timing
                if outcome.result is not None:
                    outcome = dataclasses.replace(outcome, result=dataclasses.replace(outcome.result, knowledge=retained))
                    run = None
                else:
                    outcome = dataclasses.replace(outcome, knowledge=retained)
            timing = dict(slot_wait_seconds=(finished_at if acquired_at is None else acquired_at) - started,
                          function_slot_wait_seconds=(finished_at if slot_acquired_at is None else slot_acquired_at) - started,
                          collection_wait_seconds=(0 if slot_acquired_at is None else
                                                   (finished_at if acquired_at is None else acquired_at) - slot_acquired_at),
                          pipeline_seconds=None if acquired_at is None else finished_at - acquired_at,
                          retention_seconds=time.monotonic() - retention_started, retention=retention,
                          reused_seconds=sum(reused))
            # The recorded seconds are what the function costs to compute: this window plus what
            # its reused stage answers took when they were computed (DESIGN 20.222).
            wall = time.monotonic() - started
            outcome = dataclasses.replace(outcome, seconds=wall + timing['reused_seconds'], timing=timing)
            phase.note(
                "function_done",
                status=("timed_out" if isinstance(outcome.error, PipelineTimeout)
                        else "emitted" if outcome.ok else "refused"),
                seconds=round(wall, 3), reused_seconds=round(timing['reused_seconds'], 3),
                retention=retention,
                function_slot_wait_seconds=timing['function_slot_wait_seconds'],
                collection_wait_seconds=timing['collection_wait_seconds'],
                slot_wait_seconds=round(
                    (finished_at if acquired_at is None else acquired_at) - started, 3
                ),
                pipeline_seconds=(
                    None if acquired_at is None else round(finished_at - acquired_at, 3)
                ),
            )
        return outcome

    def one(name: str) -> FunctionRun:
        with ExitStack() as lease:
            try:
                outcome = evaluate_one(name, lease)
            except BaseException as error:
                _release_frames(error)
                raise
            if outcome.error is not None:
                _release_frames(outcome.error)
        index = next(completed)
        _retention_note(outcome, index)
        _heap_note(index)
        if not keep and index % 64 == 0:
            _trim_allocator()
        if on_done is not None:
            with finished:
                on_done(outcome)
        return outcome

    owner = object()
    return function_queue.results(queue.submit(owner, lambda name=name: one(name),
                                               name=name, stopped=stopped) for name in ordered)


def elf_groups(llvm, names: Sequence[str]) -> "list[tuple[object, list[str]]] | None":
    """The requested labels grouped by the ELF input each lives in, or None.

    None is an input that is not an ELF input of a training set (a standalone
    module, a fixture: one program of its own), which keeps its own
    one-program-per-label path.
    """

    from ..reader.training import Batch, ElfInput

    if isinstance(llvm, ElfInput):
        unknown = [name for name in names if name not in llvm.entries]
        if unknown:
            raise KeyError(f"unknown label(s) of {llvm.source_name}: {', '.join(unknown[:4])}")
        return [(llvm, list(names))]
    if isinstance(llvm, Batch):
        by_label = {binary.label: binary for binary in llvm.binaries}
        unknown = [name for name in names if name not in by_label]
        if unknown:
            raise KeyError(f"unknown label(s) of the presented batch: {', '.join(unknown[:4])}")
        groups: dict[int, tuple[object, list[str]]] = {}
        for name in names:
            target = by_label[name]
            groups.setdefault(id(target.input), (target.input, []))[1].append(name)
        return list(groups.values())
    return None


def _reset_completed(decompiler) -> None:
    """Keep the reusable engine, not the previous function's graph/runtimes.

    Outputs and scalar counters have already been detached by the caller.
    Reset while still holding the function slot; completed evidence is owned
    only by the result until its snapshot is captured below.
    """
    engine = getattr(decompiler, 'engine', None)
    reset = getattr(engine, 'reset', None)
    if callable(reset):
        reset()


def _run_programs(
    make_decompiler: Callable[[], "Decompiler"],
    llvm,
    ordered: Sequence[str],
    groups: "Sequence[tuple[object, list[str]]]",
    *,
    slots: int | None,
    slot_dir: str | os.PathLike[str] | None,
    on_done: Callable[[FunctionRun], None] | None,
    reuse=None,
    reuse_key=None,
    stopped: Callable[[], bool] | None = None,
) -> tuple[FunctionRun, ...]:
    """Run each presented function independently, with its own window and graph."""

    from ..reader.contract import require_function
    for item, labels in groups:
        require_function(item)
        if len(labels) != 1:
            raise ValueError("a Datalog program has exactly one function label")

    from .decompiler import EmissionRefused
    from ..engine.evaluator import PipelineTimeout
    from ..reader import module_identities

    identities = module_identities(llvm)
    round_number = phase.current_round()
    all_labels = ({id(elf): names for elf, names in elf_groups(llvm, tuple(identities))}
                  if reuse is not None else {})
    reference_digest = _reference_digest(llvm)
    limit = slots if slots is not None else slot_count()
    gate = NodeSlots(limit, slot_dir)
    # One bound, the node slots (DESIGN 20.33), as in run_functions.
    queue = function_queue.shared(limit, slot_dir)
    keep = keep_knowledge()
    from ..engine.retained import KnowledgeStore
    # A label selects an output slice, never a smaller fact program. Even a
    # one-label inspection must use the shared resident-graph bound; keeping
    # its raw ELF graph lets each team member pin another complete copy.
    store = KnowledgeStore() if keep else None
    # Where each ELF evaluation writes its memory samples (DESIGN 20.37): the
    # caller's directory, read in this thread and handed to the program threads.
    # Every ELF of this draw is one run of that directory, so a job that
    # evaluates twice (a comparison's base and candidate) keeps both.
    from . import memory as memory_watch
    sink = memory_watch.current_sink()
    run_number = memory_watch.next_run(sink)
    label = memory_watch.current_label()
    local = threading.local()
    finished = threading.Lock()
    completed = itertools.count(1)
    runs: dict[str, FunctionRun] = {}

    def own_decompiler() -> "Decompiler":
        existing = getattr(local, "decompiler", None)
        if existing is None:
            existing = make_decompiler()
            local.decompiler = existing
        return existing

    def evaluate(group: "tuple[object, list[str]]", lease: ExitStack) -> tuple[FunctionRun, ...]:
        elf, names = group
        scoped = elf.scope(names)
        name_of_elf = f"{Path(elf.source_name).parent.name}/{Path(elf.source_name).name}"
        name_of_elf += f"@{elf.function_entry:x}"
        window = get_limit("pipeline.seconds")
        token = f"{name_of_elf}#{hashlib.sha256(os.urandom(16)).hexdigest()[:12]}"
        input_digest = hashlib.sha256((elf.source_digest + ":" + reference_digest).encode()).hexdigest()
        started = time.monotonic()
        acquired_at = None
        slot_acquired_at = None
        reused: list[float] = []  # what the stage answers reused in this window took when computed
        handle = None
        decompiler = None
        slices: dict[str, tuple[object, BaseException | None]] = {}
        knowledge = derived = cost = error = None
        reader_diagnostics = ()
        watch = None
        signatures: dict[str, Mapping[str, object]] = {}
        with phase.round_scope(round_number), phase.scope(function=name_of_elf, function_id=None, source=elf.source_name):
            try:
                phase.note("waiting_slot", labels=len(names))
                handle = gate.acquire(stopped=stopped)
                lease.callback(gate.release, handle)
                slot_acquired_at = time.monotonic()
                lease.enter_context(collection.protected(stopped=stopped))
                acquired_at = time.monotonic()
                level = re.search(r"(?:^|/)(o[0-3])(?:/|$)", str(elf.source_name))
                with budget.scope(function=name_of_elf, source=elf.source_name, fresh=True, seconds=window,
                                  setting="pipeline.seconds", reused=reused), \
                        memory_watch.watching(sink, elf=name_of_elf, level=level.group(1) if level else None,
                                              labels=names, source=elf.source_name, run=run_number,
                                              label=label) as watch:
                    phase.note("preparing", slot_wait_seconds=round(acquired_at - started, 3),
                               function_slot_wait_seconds=round(slot_acquired_at - started, 3),
                               collection_wait_seconds=round(acquired_at - slot_acquired_at, 3), labels=len(names))
                    decompiler = own_decompiler()
                    run = decompiler.run_program(scoped)
                    reader_diagnostics = run.reader_diagnostics
                    watch.adopt(run.knowledge)
                    phase.note("slicing", labels=len(names), targets=len(run.targets))
                    from ..oracle.signature import read_predictions
                    signatures = read_predictions(run.knowledge, {name: elf.entries[name] for name in names},
                                                  run.targets)
                    for name in names:
                        budget.check()
                        try:
                            slices[name] = (decompiler.target_result(run, scoped, name, elf.entries[name]), None)
                        except EmissionRefused as refused:
                            slices[name] = (None, refused)
                    phase.note("summarizing")
                    knowledge = run.knowledge
                    derived = _derived_by_rule(decompiler)
                    cost = _cost_of(decompiler)
            except BaseException as failure:  # noqa: BLE001 - reported, never swallowed
                # The program failed as a whole: every label it presents shares
                # the failure.  Keep bounded scalar cost after a timeout; never
                # walk partial facts or treat an unfinished graph as a result.
                error = failure
                held = decompiler
                reader_diagnostics = tuple(getattr(held, 'reader_diagnostics', ()))
                timed_out = isinstance(failure, PipelineTimeout)
                # A program a memory limit stopped releases what it held, as a
                # timed-out one does: retained, its partial graph kept the memory
                # its stop was to free, and on 2026-10-20 at 17:54Z the soft
                # limit went on to stop every evaluation running (DESIGN 20.37).
                # Its breakdown is in its memory samples.
                out_of_memory = type(failure).__name__ == "MemoryExhausted"
                knowledge = (None if timed_out or out_of_memory or not keep else
                             getattr(getattr(held, "engine", None), "knowledge", None))
                local.decompiler = None
                derived = None if timed_out else _derived_by_rule(held)
                cost = _cost_of(held, partial=timed_out)
                _release_frames(failure)
                _reset_completed(held)
                held = decompiler = None
            finally:
                finished_at = time.monotonic()
                _reset_completed(decompiler)
        if error is None and not keep and knowledge is not None:
            dropped = DroppedKnowledge(knowledge)
            slices = {name: ((None if result is None else dataclasses.replace(_release_result(result), knowledge=dropped)),
                             refused) for name, (result, refused) in slices.items()}
            knowledge = dropped
        retained = None
        retention_started = time.monotonic()
        if store is not None and knowledge is not None and not isinstance(knowledge, DroppedKnowledge):
            phase.note("retaining_knowledge", storage="private_snapshot", labels=len(names),
                       function=name_of_elf, source=elf.source_name)
            retained = store.capture(knowledge, measured=watch.knowledge_bytes if watch is not None else None,
                                     evidence=_evidence_rows(slices.values(), error))
        memory_read = watch.summary() if watch is not None else None
        # The recorded seconds are what the program costs to compute: this window plus what its
        # reused stage answers took when they were computed (DESIGN 20.222). ``wall`` is the window.
        wall = time.monotonic() - started
        seconds = wall + sum(reused)
        timing = dict(slot_wait_seconds=(finished_at if acquired_at is None else acquired_at) - started,
                      function_slot_wait_seconds=(finished_at if slot_acquired_at is None else slot_acquired_at) - started,
                      collection_wait_seconds=(0 if slot_acquired_at is None else
                                               (finished_at if acquired_at is None else acquired_at) - slot_acquired_at),
                      # A skipped pass may have hit a transient limit. Its
                      # fallback emission is usable, but must be measured again.
                      program_complete=error is None and not getattr(run, 'warnings', ()),
                      pipeline_seconds=None if acquired_at is None else finished_at - acquired_at,
                      retention_seconds=time.monotonic() - retention_started,
                      retention={} if retained is None else retained.capture_timing,
                      reused_seconds=sum(reused))
        outcomes: list[FunctionRun] = []
        for name in names:
            identity = identities.get(name)
            function_id = identity[0] if identity else None
            if error is not None:
                outcome = FunctionRun(name, None, error, seconds, function_id,
                                      retained if retained is not None else knowledge,
                                      derived=derived, cost=cost, input_digest=input_digest, program=token, timing=timing,
                                      signature=signatures.get(name), memory=memory_read,
                                      reader_diagnostics=reader_diagnostics)
            else:
                result, refused = slices[name]
                if result is not None and retained is not None:
                    result = dataclasses.replace(result, knowledge=retained)
                outcome = FunctionRun(name, result, refused, seconds, function_id,
                                      None if result is not None else (retained if retained is not None else knowledge),
                                      derived=derived, cost=cost, input_digest=input_digest, program=token, timing=timing,
                                      signature=signatures.get(name), memory=memory_read,
                                      reader_diagnostics=reader_diagnostics)
            outcomes.append(outcome)
        status = ("timed_out" if isinstance(error, PipelineTimeout) else "failed" if error is not None
                  else f"{sum(1 for item in outcomes if item.ok)}/{len(outcomes)} emitted")
        phase.note("program_done", function=name_of_elf, status=status, seconds=round(wall, 3),
                   reused_seconds=round(timing['reused_seconds'], 3),
                   labels=len(names), source=elf.source_name,
                   retention_seconds=timing['retention_seconds'], retention=timing['retention'],
                   pipeline_seconds=None if acquired_at is None else round(finished_at - acquired_at, 3))
        return tuple(outcomes)

    def complete(group):
        with ExitStack() as lease:
            try:
                outcomes = evaluate(group, lease)
            except BaseException as error:
                _release_frames(error)
                raise
            # Release the slot only after serialization and raw-frame cleanup.
            # This also releases it if snapshot writing itself fails.
            for outcome in outcomes:
                if outcome.error is not None:
                    _release_frames(outcome.error)
            return outcomes

    owner = object()
    pending = []
    for group in groups:
        elf, names = group
        started = time.monotonic()
        mode = 'computed'
        def schedule(group=group):
            return queue.submit(owner, lambda: complete(group), name=group[1][0], stopped=stopped)
        if reuse is None or not keep:
            future = schedule()
        else:
            # A label only selects an output slice. Capture every presented
            # label of this same ELF so another scope never reruns its program.
            labels = all_labels[id(elf)]
            key = (reuse_key, elf.source_digest, reference_digest, elf.source_name,
                   tuple((name, elf.entries[name], elf.functions[name], identities.get(name)) for name in labels))
            future, mode = reuse.submit(key, schedule)
        pending.append((group, future, mode, started))

    def finished_program(item, outcomes):
        group, _future, mode, started = item
        elf, names = group
        elapsed = time.monotonic() - started
        selected = {outcome.function: outcome for outcome in outcomes}
        if mode != 'computed':
            phase.note('program_reuse', source=elf.source_name, reuse=mode, seconds=round(elapsed, 3))
        for name in names:
            outcome = selected[name]
            if mode != 'computed':
                outcome = dataclasses.replace(outcome, timing={**(outcome.timing or {}),
                    'reuse': mode, 'reuse_seconds': elapsed, 'original_program': outcome.program})
            phase.note('function_done', function=name, function_id=outcome.function_id,
                       source=elf.source_name, reuse=mode, seconds=round(elapsed, 3),
                       status=('timed_out' if isinstance(outcome.error, PipelineTimeout)
                               else 'emitted' if outcome.ok else 'refused'),
                       slot_wait_seconds=(outcome.timing or {}).get('slot_wait_seconds') if mode == 'computed' else 0,
                       function_slot_wait_seconds=(outcome.timing or {}).get('function_slot_wait_seconds') if mode == 'computed' else 0,
                       collection_wait_seconds=(outcome.timing or {}).get('collection_wait_seconds') if mode == 'computed' else 0,
                       pipeline_seconds=(outcome.timing or {}).get('pipeline_seconds') if mode == 'computed' else 0)
            with finished:
                runs[name] = outcome
                if on_done is not None:
                    on_done(outcome)
        index = next(completed)
        _heap_note(index)
        if not keep:
            _trim_allocator()

    by_future = {}
    for item in pending:
        by_future.setdefault(item[1], []).append(item)
    try:
        for future in as_completed(by_future):
            for item in by_future[future]:
                finished_program(item, future.result())
    finally:
        # Preserve the request lifetime through all submitted/shared work.
        function_queue.results(by_future)
    return tuple(runs[name] for name in ordered)


def _derived_by_rule(decompiler: "Decompiler") -> Mapping[str, int] | None:
    """One program's per-clause landed rows, or None when the backend keeps none."""

    read = getattr(getattr(decompiler, "engine", None), "derived_by_rule", None)
    if not callable(read):
        return None
    try:
        counted = read()
        if counted is None:
            return None
        return {str(rule): int(count) for rule, count in counted.items()}
    except Exception:  # noqa: BLE001 - a counter must not fail a function
        return None


def _cost_of(decompiler: "Decompiler", *, partial: bool = False) -> Mapping[str, object] | None:
    """One program's stage and clause cost, or None when the engine keeps none."""

    report = getattr(getattr(decompiler, "engine", None), "cost_report", None)
    if not callable(report):
        return None
    try:
        value = report(8)
        return {**value, "partial": True} if partial else value
    except Exception:  # noqa: BLE001 - a counter must not fail a function
        return None


def timeout_diagnostics(run: FunctionRun) -> dict[str, object] | None:
    """Bounded timing evidence only; no incomplete graph or correctness verdict."""
    report = run.cost
    if not isinstance(report, Mapping) or not report.get("partial"):
        return None
    fields = ("rule", "head", "source", "line", "source_line", "seconds",
              "witness_seconds", "native_operator_seconds", "recursive",
              "operator_records", "activations", "measurement")
    def compact(row):
        return {key: row[key] for key in fields if key in row}
    stages = []
    for stage in sorted(report.get("stages", ()),
                        key=lambda row: -float(row.get("seconds") or 0))[:3]:
        row = {key: stage.get(key) for key in ("stage", "seconds", "activity")}
        profile = stage.get("flowlog_profile")
        if isinstance(profile, Mapping):
            row["flowlog"] = {
                key: profile.get(key) for key in
                ("phase", "elapsed_seconds", "evaluation_complete",
                 "unattributed_operator_seconds", "note")
            }
            row["flowlog"]["hottest"] = [
                compact(x) for x in profile.get("hottest", ())[:3]
            ]
            row["flowlog"]["most_records"] = [
                compact(x) for x in profile.get("most_records", ())[:3]
            ]
            row["flowlog"]["last_observed_active"] = profile.get("last_observed_active", ())[:2]
        stages.append(row)
    crossed = [
        {key: row[key] for key in ("stage", "rule", "head", "source", "line", "parts",
                                   "combinations") if key in row}
        for row in report.get("cross_joins", ())[:3] if isinstance(row, Mapping)
    ]
    return {
        "partial": True,
        "stages": stages,
        "hottest": [compact(row) for row in report.get("hottest", ())[:5]],
        **({"cross_joins": crossed} if crossed else {}),
        "note": (
            "Partial cost evidence from this timed-out function. Completed "
            "operator intervals and provenance joins identify observed work; "
            "unfinished or buffered native work can be missing. Native shared "
            "operators are charged to their constructing rule. Record traffic "
            "is not a distinct fact count. Use rule IDs with read_rules; these "
            "diagnostics provide no completed C or correctness verdict."
            + (" `cross_joins` names clauses whose body parts share no "
               "variable, so the engine forms every combination of them; a "
               "head this run never produced counts as 1 row."
               if crossed else "")
        ),
    }


def first_line(error: object, limit: int | None = None) -> str:
    """The first non-empty line of an error's text, or its type name.

    ``str(AssertionError())`` and ``str(MemoryError())`` are empty, and
    ``"".splitlines()[0]`` raised IndexError out of the aggregation of every
    other function's result -- one function's failure destroying the draw,
    which is the one thing this module exists to prevent.  The type name
    stands in for an empty message.  One spelling for every reader of a
    refused function's error: the C comment, the draw block, the grouped
    refusal issue and the base-health memo all read this.
    """

    line = next(
        (part.strip() for part in str(error).splitlines() if part.strip()), ""
    )
    if not line and isinstance(error, BaseException):
        line = type(error).__name__
    # Whole by default: it is what a refused function shows in the draw, the
    # C comment and the base-health memo.  A caller that needs a grouping key
    # shorter than the line asks for one.
    return line if limit is None else line[:limit]


def _comment_reason(error: BaseException) -> str:
    """``first_line``, safe inside one C comment.

    A ``*/`` inside the message would end the comment early and put the rest
    of it into the unit as C, charged to whichever function precedes it, so it
    is broken up; a ``/*`` inside is broken up too, since clang's -Wcomment
    would otherwise report it.
    """

    return first_line(error).replace("*/", "* /").replace("/*", "/ *")


def concatenate(runs: Iterable[FunctionRun]) -> tuple[str, dict[str, int], dict[str, int]]:
    """One translation unit from the functions that emitted, and their offsets.

    Functions that refused contribute nothing but are named in a comment, so
    reading the C never leaves the impression the draw is complete when it is
    not.  The second value maps each emitting function to the number of lines
    that precede its own first line, which is what ``rebase`` needs: a
    function's ``c_lines`` are 1-based inside its own emission, and every
    consumer of them (``trace_fact(line=)``, ``emit_count_at``) reads absolute
    lines of the text this returns.  The third maps each *refused* function
    to the line its comment occupies, which is what keeps that line from
    being attributed to whichever function happens to precede it.
    """

    parts: list[str] = []
    offsets: dict[str, int] = {}
    comments: dict[str, int] = {}
    line = 0
    for run in runs:
        if run.result is not None and run.result.c_source.strip():
            text = run.result.c_source.rstrip()
            offsets[run.function] = line
        else:
            reason = "no emission" if run.error is None else _comment_reason(run.error)
            text = f"/* {run.function}: {reason} */"
            # A refused function still occupies a line, and that line is its
            # own.  It is kept apart from `offsets`, which means "where this
            # function's own emitted lines begin" and is what a coverage count
            # and every line rebase read; a refused function has no emitted
            # lines to rebase.
            comments[run.function] = line
        parts.append(text)
        # +1 for the blank line the join puts between parts.
        line += len(text.splitlines()) + 1
    return "\n\n".join(parts) + "\n", offsets, comments


def function_at(
    offsets: dict[str, int], line: int, comments: dict[str, int] | None = None
) -> str | None:
    """Which function owns ``line`` of the concatenated unit.

    The oracle and clang both report against the whole translation unit, so
    their line numbers are the one place a per-function reading has to be
    recovered rather than carried.  This is what lets a compile diagnostic
    reach the model already saying which function it is about.

    ``comments`` names the single line each refused function occupies.  Without
    it those lines fell to the nearest preceding *emitting* function, so a
    diagnostic on a refusal comment was stamped with a function that had nothing
    to do with it.  Optional, so a caller that has no such map reads exactly as
    before.
    """

    for function, start in (comments or {}).items():
        if start == line - 1:
            return function
    owner = None
    best = -1
    for function, start in (offsets or {}).items():
        if start <= line - 1 and start > best:
            owner, best = function, start
    return owner


def per_program(runs: "Sequence[FunctionRun]") -> "list[FunctionRun]":
    """One run per program: the labels of one ELF program share its cost and counts.

    A run with no ``program`` is its own program (a standalone program per
    label); runs sliced from one ELF program are represented once.
    """

    seen: set[str] = set()
    kept: list[FunctionRun] = []
    for run in runs:
        if run.program is not None:
            if run.program in seen:
                continue
            seen.add(run.program)
        kept.append(run)
    return kept


@dataclass(frozen=True)
class Aggregate:
    """What the function programs say together -- as a list, not as a blend.

    There is deliberately **no merged knowledge base here**.  Merging was the
    only thing that ever needed function ids to be unique across programs, and
    it rebuilt in the reporting layer exactly the shared namespace the split
    removed from the evaluation layer (Chang, 2026-08-31: "why we merge?" --
    the honest answer was "to avoid changing the tool surface", which is not a
    design reason).  Each function keeps its own run, its own knowledge base
    and its own verdict; a caller that wants one function's facts asks for that
    function.

    So the only fields here are ones that are honestly whole-draw: the
    concatenated text, the wall clock, and counts that were per-function
    tuples to begin with.  ``iterations`` is the deepest single fixpoint, not a
    sum -- summing 130 pass counts under the name a one-program run used would
    be a different quantity wearing the same label.
    """

    runs: tuple[FunctionRun, ...]
    c_source: str
    seconds: float
    offsets: dict = None  # function -> first line in c_source
    # function -> the one line its refusal comment occupies in c_source.
    comments: dict = None
    iterations: int = 0
    c_counts: tuple = ()

    def of(self, function: str) -> "FunctionRun | None":
        """One function's run, by name -- the way everything reads this."""

        for run in self.runs:
            if run.function == function:
                return run
        return None

    @property
    def emitted(self) -> tuple[FunctionRun, ...]:
        return tuple(run for run in self.runs if run.ok)

    @property
    def refused(self) -> tuple[FunctionRun, ...]:
        return tuple(run for run in self.runs if not run.ok)

    @property
    def ran(self) -> bool:
        """Every function emitted.

        An AND, never a majority: the base-health memo this feeds is served to
        peers without re-running, so "the base is healthy" must not survive one
        function's refusal.
        """

        return bool(self.runs) and not self.refused

    @property
    def cost(self) -> dict[str, object] | None:
        """The draw's cost, summed over its function programs.

        Per stage: seconds and facts added up, ``evaluated`` true if any
        program evaluated it.  Per clause: seconds and rows added up, then
        re-ranked.  A hundred and thirty small programs each spend a little in
        the same clause, so only the sum names the join that is actually
        expensive -- and with no single evaluating engine any more, the sum is
        the only place that number exists at all.
        """

        stages: dict[str, dict[str, object]] = {}
        rules: dict[str, dict[str, object]] = {}
        crossed: dict[tuple[str, str], dict[str, object]] = {}
        seconds = 0.0
        facts = 0
        seen = False
        programs = per_program(self.runs)
        for run in programs:
            report = run.cost
            if not isinstance(report, Mapping):
                continue
            seen = True
            seconds += float(report.get("seconds") or 0.0)
            facts += int(report.get("facts") or 0)
            # A disconnected join is a property of the clause on each input;
            # keep its largest product and how many programs formed one.
            for row in report.get("cross_joins") or ():
                if not isinstance(row, Mapping):
                    continue
                key = (str(row.get("stage")), str(row.get("rule")))
                held = crossed.get(key)
                count = 1 + (int(held["programs"]) if held else 0)
                if held is None or int(row.get("combinations") or 0) > int(held.get("combinations") or 0):
                    crossed[key] = {**row, "programs": count}
                else:
                    held["programs"] = count
            for stage in report.get("stages") or ():
                if not isinstance(stage, Mapping):
                    continue
                name = str(stage.get("stage"))
                entry = stages.setdefault(
                    name,
                    {
                        "stage": name,
                        "evaluated": False,
                        "seconds": 0.0,
                        "facts": 0,
                        "rules": int(stage.get("rules") or 0),
                        "programs": 0,
                    },
                )
                entry["evaluated"] = bool(entry["evaluated"]) or bool(
                    stage.get("evaluated")
                )
                entry["seconds"] = round(
                    float(entry["seconds"]) + float(stage.get("seconds") or 0.0), 3
                )
                entry["facts"] = int(entry["facts"]) + int(stage.get("facts") or 0)
                entry["programs"] = int(entry["programs"]) + 1
                cache = stage.get("stratum_cache")
                if isinstance(cache, Mapping):
                    merged = entry.setdefault("stratum_cache", {"programs": 0})
                    merged["programs"] += 1
                    # Counters and elapsed engine times add across functions.
                    # Cache occupancy is a sampled gauge; shared daemons can
                    # report the same occupancy many times, so take its max.
                    for key, value in cache.items():
                        if not isinstance(value, (int, float)) or isinstance(value, bool):
                            continue
                        if key == "resident_mib":
                            merged[key] = max(float(merged.get(key, 0)), value)
                        else:
                            merged[key] = merged.get(key, 0) + value
                            if isinstance(value, float):
                                merged[key] = round(float(merged[key]), 3)
                    if "contribution_hits" in cache:
                        merged["contribution_programs"] = merged.get("contribution_programs", 0) + 1
            # The same clause can appear in both rankings. It contributes
            # once per function, even when it is both hot and wide.
            counted_rules: set[tuple[str, str]] = set()
            for key in ("hottest", "widest"):
                for row in report.get(key) or ():
                    if not isinstance(row, Mapping):
                        continue
                    rule = str(row.get("rule") or "")
                    if not rule:
                        continue
                    identity = (str(row.get("stage")), rule)
                    if identity in counted_rules:
                        continue
                    counted_rules.add(identity)
                    entry = rules.setdefault(
                        rule,
                        {
                            "stage": row.get("stage"),
                            "rule": rule,
                            "source": row.get("source"),
                            "seconds": 0.0,
                            "derived": None,
                            "proposed": None,
                        },
                    )
                    entry["seconds"] = round(
                        float(entry["seconds"]) + float(row.get("seconds") or 0.0), 3
                    )
                    for field in ("derived", "proposed"):
                        if row.get(field) is not None:
                            entry[field] = int(entry[field] or 0) + int(row[field])
        if not seen:
            return None
        ranked = list(rules.values())
        hottest = sorted(ranked, key=lambda row: -float(row["seconds"]))[:6]
        widest = sorted(
            (row for row in ranked
             if row["derived"] is not None and row["proposed"] is not None),
            key=lambda row: -(
                float(row["proposed"]) / max(1, int(row["derived"]))
            ),
        )[:6]
        return {
            "seconds": round(seconds, 3),
            "facts": facts,
            "programs": len(programs),
            "partial": any(bool((run.cost or {}).get("partial")) for run in programs),
            "partial_programs": sum(bool((run.cost or {}).get("partial")) for run in programs),
            "stages": [stages[name] for name in sorted(stages)],
            "hottest": hottest,
            "widest": [
                {
                    **row,
                    "proposed_per_landed": round(
                        float(row["proposed"]) / max(1, int(row["derived"])), 1
                    ),
                }
                for row in widest
            ],
            "note": (
                "Summed over every program of this draw, once per program (the "
                "labels of one ELF program share it). `hottest` is "
                "where the clause time went; `widest` is rows offered per row "
                "landed, which is the number that names a join unconstrained "
                "in one of its variables. A stage's `seconds` is the total "
                "across the programs that ran it, and `programs` is how many "
                "are represented, including functions that refused. "
                "`stratum_cache` sums completed engine executions and engine "
                "times; its `programs` counts functions with engine "
                "measurements. The engine keeps no stage cache: `hits` is 0 and "
                "`misses` counts the strata computed. `total_s` is the whole "
                "native run: `planning_s`, `compile_s` (the embedded Rust "
                "block), `build_s` (the dataflow), `execution_s` and `settle_s`; "
                "`peak_memory_mib` is the engine's own peak and "
                "`materialized_rows` the rows its dataflows settled. "
                "`rules_evaluated` counts FlowLog clauses after "
                "rule translation. The semantic gate is judged separately."
                + (
                    " `cross_joins` names clauses whose positive body atoms "
                    "fall into parts that share no variable: the engine forms "
                    "every combination of the parts before any comparison or "
                    "computed filter runs. Each part lists its relations' rows "
                    "on the largest input; `combinations` is the product of "
                    "each part's largest relation (a head a timed-out run never "
                    "produced counts as 1), and `programs` how many programs "
                    "formed it. An equality that computes one part's column "
                    "from another part is already evaluated as a key; a join "
                    "listed here has none."
                    if crossed else ""
                )
            ),
            **({"cross_joins": sorted(
                crossed.values(), key=lambda row: -int(row.get("combinations") or 0)
            )[:6]} if crossed else {}),
        }

    @property
    def derived(self) -> dict[str, int] | None:
        """Rows each clause landed, summed over every program of the draw.

        "Rows this rule landed on this input" keeps meaning what it meant when
        the input was one program.  None when any program's backend kept no
        counters: an all-zeros reading served anyway would say "nothing
        derives", which is an attribution.
        """

        counted: dict[str, int] = {}
        for run in per_program(self.runs):
            if run.derived is None:
                if run.ok:
                    return None
                continue
            for rule, landed in run.derived.items():
                counted[rule] = counted.get(rule, 0) + int(landed)
        return counted


def gather(runs: Sequence[FunctionRun], *, seconds: float) -> Aggregate:
    """Collect per-function runs into one reading of the draw.

    Collect, not merge: nothing here folds two functions' rows together.  The
    only cross-function work is concatenating the C (so the oracle can compare
    the whole unit against the whole module's IR, which is how it pairs
    functions by name) and carrying the per-function ``c_counts`` forward,
    which were already keyed by function before this module existed.
    """

    text, offsets, comments = concatenate(runs)
    counts: list[tuple] = []
    deepest = 0
    for run in runs:
        if run.result is None:
            continue
        deepest = max(deepest, int(run.result.iterations or 0))
        counts.extend(run.result.c_counts or ())
    return Aggregate(
        runs=tuple(runs),
        c_source=text,
        seconds=seconds,
        offsets=offsets,
        comments=comments,
        iterations=deepest,
        c_counts=tuple(counts),
    )


class DrawKnowledge:
    """Name and id lookups over every function program of a draw, read-only.

    NOT a merged knowledge base: nothing here is queryable, traceable or
    writable, and the reading tools keep serving one function's own base
    (chosen by ``function=``).  What a whole-draw reader needs is exactly
    three reads -- how many facts, the ``llvm_function`` id-to-name rows, and
    resolving a row to a fact id -- and each is answered by asking every
    function's own base in turn.  The per-function ids are the module's own
    (``function_identities``), so the rows never collide.

    ``trace`` refuses rather than being absent: a reader that reaches it has
    a fact id and needs to be told which function's program to ask, not to
    meet an AttributeError from inside a report (recurring lesson 2).
    """

    def __init__(self, runs: "Sequence[FunctionRun]"):
        # `facts` rather than `result.knowledge`: a refused function keeps its
        # graph on the run, and a refusal's evidence rows resolve only there.
        self._by_function = {run.function: run.facts for run in runs if run.facts is not None}
        # The labels of one ELF program share its one base: ask it once.
        bases: dict[int, object] = {}
        for run in runs:
            if (base := run.facts) is not None:
                bases.setdefault(id(base), base)
        self._bases = tuple(bases.values())

    def for_function(self, function: str):
        """The exact owner's graph, without searching other input namespaces."""
        return self._by_function.get(function)

    @property
    def fact_count(self) -> int:
        return sum(getattr(base, "fact_count", 0) for base in self._bases)

    def rows(self, relation: str) -> tuple:
        out: list = []
        for base in self._bases:
            try:
                out.extend(base.rows(relation) or ())
            except Exception:  # noqa: BLE001 - a lookup must not fail a report
                continue
        return tuple(out)

    def relations(self) -> tuple:
        """Every relation some function program holds, with summed row counts."""

        merged: dict[str, list[int]] = {}
        for base in self._bases:
            read = getattr(base, "relations", None)
            if not callable(read):
                continue
            try:
                listed = read()
            except Exception:  # noqa: BLE001
                continue
            for name, arity, count in listed:
                entry = merged.setdefault(str(name), [int(arity), 0])
                entry[1] += int(count)
        return tuple(
            (name, arity, count) for name, (arity, count) in sorted(merged.items())
        )

    def identifier(self, relation: str, values) -> str | None:
        for base in self._bases:
            try:
                found = base.identifier(relation, values)
            except (TypeError, ValueError):
                found = None
            if found is not None:
                return found
        return None

    def trace(self, identifier: str, **_kwargs) -> dict:
        raise LookupError(
            f"fact {identifier!r} belongs to one function's own program, and "
            "this is the whole draw. Trace it with trace_fact(function=...), "
            "naming the function the issue carrying this id is about"
        )


def as_run_result(
    draw: "Aggregate", oracle: object | None = None
) -> "RunResult":
    """The whole draw shaped as one result, for every reader of a result.

    A real ``RunResult`` rather than a stand-in: the reporting layer, the
    oracle boundary and the readability scorer all take one, and handing them
    an impersonation is what let a genuine result reach the same code with no
    ``offsets`` and be refused whole (see ``RunResult.offsets``).

    ``c_lines`` is empty on purpose: line-level tracing is per function,
    through ``trace_fact(function=)``, and the offsets say where each
    function's own numbering starts inside this text.
    """

    from .decompiler import RunResult

    sources = {run.result.source_name for run in draw.emitted}
    def key(run, function):
        # Recovered IDs, like addresses, may repeat in independent raw ELFs.
        # Namespace only this reporting view; each program and its fact traces
        # retain exactly the identities selected by the rules.
        return f"{run.function}::{function}" if run.result.binary_samples else function

    return RunResult(
        c_source=draw.c_source,
        knowledge=DrawKnowledge(draw.runs),
        iterations=draw.iterations,
        oracle=oracle,
        c_lines=(),
        c_placements=(),
        c_counts=tuple((key(run, function), metric, value) for run in draw.emitted
                       for function, metric, value in run.result.c_counts),
        c_located=(),
        offsets=dict(draw.offsets or {}),
        comments=dict(draw.comments or {}),
        functions_total=len(draw.runs),
        readability_inputs={
            str(key(run, function)): digest
            for run in draw.emitted
            for function, digest in getattr(run.result, "readability_inputs", {}).items()
        },
        c_function_names={str(key(run, function)): value for run in draw.emitted
                          for function, value in run.result.c_function_names.items()},
        c_function_samples={str(key(run, function)): value for run in draw.emitted
                            for function, value in run.result.c_function_samples.items()},
        binary_samples=tuple(dict.fromkeys(sample for run in draw.emitted
                                          for sample in run.result.binary_samples)),
        source_name=next(iter(sources)) if len(sources) == 1 else "",
        # Every function program's emissions, level by level, in draw order;
        # each LevelEmission names its own recovered function.
        levels={
            level: tuple(
                emission
                for run in draw.emitted
                for emission in ((getattr(run.result, "levels", None) or {}).get(level, ()))
            )
            for level in dict.fromkeys(
                level for run in draw.emitted for level in (getattr(run.result, "levels", None) or {})
            )
        },
        targets=tuple(
            target for run in draw.emitted for target in (getattr(run.result, "targets", ()) or ())
        ),
        # One program's stage diagnostics once, however many labels share it.
        warnings=tuple(dict.fromkeys(
            message for run in per_program(draw.emitted) for message in (getattr(run.result, "warnings", ()) or ())
        )),
        reader_diagnostics=tuple(
            dict(report, function=run.function) for run in per_program(draw.emitted)
            for report in getattr(run.result, 'reader_diagnostics', ())
        ),
    )


def attribute(payload: dict, run: "FunctionRun", *, source: str | None = None) -> dict:
    """Stamp a result or an error with the function and binary it is about.

    Chang, 2026-08-31: "when you present the error or info, attach the binary
    or function id".  With one program per function, an unattributed message is
    ambiguous in a way it never was before -- "the emitter refused" now has 130
    possible subjects, and a worker that guesses wrong edits a rule for the
    wrong function.  Every payload leaving a per-function run goes through
    here, so the attribution is not something a call site can forget.
    """

    stamped = dict(payload)
    stamped["function"] = run.function
    if run.function_id is not None:
        stamped["function_id"] = run.function_id
    if source:
        stamped["object"] = source
    return stamped
