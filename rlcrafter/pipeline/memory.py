"""What one evaluation holds in memory, measured while it runs (DESIGN 20.37).

Chang, 2026-10-20: "we should allow to show what part of facts when the memory
limit exceed, to allow the agent to investigate", and, after the soft limit had
stopped six evaluations whose breakdowns named the wrong relations, "the agent
should be able to know if oom, how much memory each fact takes".

A whole-ELF evaluation keeps a ``Watch`` (one per ELF program, in the thread
that evaluates it).  A sample lists every relation of the program's knowledge
base, reader facts and derived relations alike: its rows, the bytes they hold,
those bytes per row by part (row key, fact reference, identifier, values,
provenance, indexes), its growth, and the substep that produces it.  Beside
them: the evaluating stage's own working relations, the stage and its hottest
rules, what the whole process holds (each running evaluation, the retained
knowledge graphs, child processes, the rest unaccounted) and the container's
memory.

**Measured, not estimated.**  A relation's bytes are the bytes of the objects
its rows hold, each object counted once: an object several holders share (the
tuple of parent fact ids every row of an imperative pass cites, a string many
rows hold) is divided among them by its reference count, as a page several
processes map is divided in their proportional set size.  Until 2026-10-20 a
relation's estimate was its rows times the deep size of its first eight, so
the one 39 MB parents tuple that 1,778 rows of ``bounded_output_call_pair``
shared read as 66 GiB (split O1, 17:54Z), and the relations that held the
memory were not the ones named.  Sizes are Python's own (``sys.getsizeof``)
plus the attribute values a CPython 3.13+ instance keeps after its header;
immortal objects (interned names, small integers, ``None``) count zero.  Every
row of a relation of up to ``_ROWS`` rows is measured, a larger one from
``_ROWS`` rows spread evenly over it, again whenever its count has doubled or
halved; a container of more than ``_SPREAD`` elements from ``_SPREAD_SAMPLE``
of them.

**Written as it runs, kept when it ends.**  A SIGKILL leaves no time to report,
so a sample is written at stage ends (at most every few seconds unless the
total grew) and at memory thresholds between them (``budget.check`` ticks the
watch).  Every evaluation keeps its final sample, finished or stopped, with
its peak, one file per evaluation (``memory/<run>-<elf>.json`` beside a small
``memory.json`` index) in the directory its caller names (``samples_into``: a
workspace job's artifacts, or a learner call's own directory); the learner
reads them through ``read_memory``.  No relation is left out (DESIGN 20.3.2):
a sample holds counts and bytes, not rows.

Three limits can end an evaluation for memory, and each writes a fresh sample
first: the per-pipeline ceiling of the Python evaluator (``pipeline.memory``),
FlowLog's own limit, and the container's soft limit here
(``pipeline.container_memory_fraction`` of the cgroup's ``memory.max``, read
against its working set, ``memory.current`` less the reclaimable inactive
file cache): past it, the evaluation holding the most stops at its next check
with ``MemoryExhausted``, so the others keep running and the kernel never has
to kill the native process.  What an evaluation holds is what its process
measures and the FlowLog process it waits on (``waiting_on``, DESIGN 20.63):
by default its own, one FlowLog process per evaluation and stage, or, on the
daemon path, its share of the stage's daemon that the evaluations of the stage
share.  That memory is the container's, not this process's.  On 2026-10-24 the
kernel killed the round twice while the FlowLog processes of the evaluations
held 55 to 61 GiB each and this process measured 3 GiB per evaluation; then,
at the team check of 19,971, the soft limit stopped o0/dd and o0/split (5.8 and
4.0 GiB in the process) while four FlowLog processes of dd O2/O3 held 250 GiB:
the first repair had counted daemons alone, and the campaign runs none.  The
wait on a FlowLog process ticks the watch about once a second, and a soft-limit
stop ends the process it was about.

Admission pauses at the soft limit and resumes once another half-margin is
free (90% and 85% with the normal policy). Victim selection is atomic: the
largest evaluation stops, the next waits for it to unwind and for 30 seconds
of settling, shortened to one second above 95%. Emergency pressure never
allows every checking thread to stop at once (DESIGN 20.79).

The container readers (``oom_kills``, ``cgroup_memory``, ``killed_by_oom``) and
``prefer_victim`` are the supervisor's too (``codex-sdk/relay_shared.py``).
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import dataclasses
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
import weakref

CGROUP = Path(os.environ.get('RLCRAFTER_CGROUP') or '/sys/fs/cgroup')
VICTIM_ENVIRONMENT = 'RLCRAFTER_OOM_SCORE_ADJ'
SAMPLE_SCHEMA = 'rlcrafter.evaluation-memory.v2'
INDEX = 'memory.json'
DIRECTORY = 'memory'
_TICK_SECONDS = 1.0      # the fastest a watch reads the process and the container between stage ends
_WRITE_SECONDS = 5.0     # a stage-end sample is written at most this often unless the total grew
_WRITE_GROWTH = 0.05     # ... by this fraction since the last written sample
_HISTORY = 64            # totals kept per evaluation, so the file stays small
_FLOWLOG_RUNS_KEPT = 12   # finished FlowLog runs kept per evaluation, the largest (DESIGN 20.65)
_CALLS_KEPT = 100        # a track's newest evaluation calls whose samples are kept
# Samples a limit takes as it stops an evaluation; one taken a moment ago is the
# evaluation's fresh breakdown (its growth is since the sample before it).
_LIMIT_REASONS = frozenset({'soft_limit', 'pipeline_memory', 'flowlog_memory'})
# After the soft limit stops one evaluation, the memory it releases takes a
# moment to leave the working set. Emergency pressure shortens the settling
# time but still elects one victim at a time (DESIGN 20.79).
_SETTLE_SECONDS = 30.0
_EMERGENCY_SETTLE_SECONDS = 1.0
_SOFT_STOPS: list[float] = []
_PRESSURE_LOCK = threading.Lock()
_ADMISSION_KEY = None
_ADMISSION_BLOCKED = False
_GiB = 1024 ** 3
_MiB = 1024 ** 2
READER = '(reader)'      # the producer of the trusted reader's own relations


# ------------------------------------------------------------ the process and the container

def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def oom_kills(cgroup: Path | None = None) -> int | None:
    """The container's out-of-memory kills so far (cgroup v2 ``memory.events``), or None where unreadable."""

    text = _read(Path(cgroup or CGROUP) / 'memory.events')
    if text is None:
        return None
    for line in text.splitlines():
        name, _, value = line.partition(' ')
        if name == 'oom_kill':
            try:
                return int(value)
            except ValueError:
                return None
    return None


def cgroup_memory(cgroup: Path | None = None) -> dict:
    """The container's memory in bytes (None where unknown or unlimited).

    ``memory_current`` counts the page cache too; ``working_set`` is it less the
    inactive file cache the kernel reclaims before it kills anything (the
    figure ``docker stats`` and the kubelet read), and ``anon`` the anonymous
    memory the processes hold.
    """

    root = Path(cgroup or CGROUP)
    result = {}
    for key, name in (('memory_max', 'memory.max'), ('memory_peak', 'memory.peak'), ('memory_current', 'memory.current')):
        text = (_read(root / name) or '').strip()
        result[key] = int(text) if text.isdigit() else None
    stat = {}
    for line in (_read(root / 'memory.stat') or '').splitlines():
        name, _, value = line.partition(' ')
        if name in ('anon', 'file', 'inactive_file', 'active_file', 'kernel', 'shmem',
                    'file_mapped', 'file_dirty', 'file_writeback', 'slab_reclaimable',
                    'slab_unreclaimable', 'unevictable') and value.strip().isdigit():
            stat[name] = int(value)
    result.update({key: stat.get(key) for key in (
        'anon', 'file', 'inactive_file', 'active_file', 'kernel', 'shmem',
        'file_mapped', 'file_dirty', 'file_writeback', 'slab_reclaimable',
        'slab_unreclaimable', 'unevictable')})
    current = result['memory_current']
    result['working_set'] = (None if current is None else
                             max(0, current - (stat.get('inactive_file') or 0)))
    return result


def resident_bytes(pid: int | str = 'self') -> int | None:
    """A process's resident size (this one's by default)."""

    text = _read(Path(f'/proc/{pid}/statm'))
    try:
        return int(text.split()[1]) * os.sysconf('SC_PAGE_SIZE') if text else None
    except (IndexError, ValueError, OSError):
        return None


def children() -> dict:
    """This process's descendants (FlowLog daemons, pass runners, the oracle's helpers) and their resident sizes.

    They are separate processes: the container holds their memory, the process's
    resident size does not.
    """

    parents: dict[int, int] = {}
    names: dict[int, str] = {}
    try:
        entries = [entry for entry in os.listdir('/proc') if entry.isdigit()]
    except OSError:
        return dict(processes=0, resident_bytes=None, largest=[])
    for entry in entries:
        text = _read(Path('/proc') / entry / 'stat')
        if not text or ')' not in text:
            continue
        head, _, tail = text.rpartition(')')
        fields = tail.split()
        try:
            parents[int(entry)] = int(fields[1])
        except (IndexError, ValueError):
            continue
        names[int(entry)] = head.partition('(')[2]
    mine, frontier = set(), {os.getpid()}
    while frontier:
        found = {pid for pid, parent in parents.items() if parent in frontier and pid not in mine}
        mine |= found
        frontier = found
    sized = sorted(((resident_bytes(pid) or 0, pid) for pid in mine), reverse=True)
    return dict(processes=len(sized), resident_bytes=sum(size for size, _ in sized),
                largest=[dict(pid=pid, name=names.get(pid), resident_bytes=size, resident=gib(size))
                         for size, pid in sized[:6]])


def killed_by_oom(returncode: int | None, before: int | None, after: int | None) -> bool:
    """A process ended by the kernel's out-of-memory killer: SIGKILL while the container's kill count rose.

    A SIGKILL alone is not evidence (an operator's ``kill -9`` looks the same), and
    a rising count alone is not either (a FlowLog child killed for memory is
    reported by name by its backend and leaves the native process running).
    """

    return returncode == -signal.SIGKILL and before is not None and after is not None and after > before


def prefer_victim(adjustment: int | str | None = None) -> int | None:
    """Raise this process's ``oom_score_adj`` so the kernel kills it before its supervisor.

    Raising the score is unprivileged and children inherit it; lowering is not,
    and is never attempted. The value is ``RLCRAFTER_OOM_SCORE_ADJ`` when not
    given. Returns the score now set, or None when nothing was asked or the
    kernel refused (the run continues either way).
    """

    value = os.environ.get(VICTIM_ENVIRONMENT) if adjustment is None else adjustment
    if value in (None, ''):
        return None
    try:
        wanted = max(-1000, min(1000, int(value)))
        path = Path('/proc/self/oom_score_adj')
        if wanted > int(path.read_text().strip()):
            path.write_text(str(wanted))
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def gib(count: int | float | None) -> str:
    if count is None:
        return 'unknown'
    if abs(count) >= _GiB:
        return f'{count / _GiB:.2f} GiB'
    if abs(count) >= _MiB:
        return f'{count / _MiB:.1f} MiB'
    return f'{count / 1024:.1f} KiB'


def soft_fraction() -> float:
    from ..limits import get as get_limit
    value = float(get_limit('pipeline.container_memory_fraction'))
    return value if 0 < value < 1 else 0.0


def admission_blocked() -> bool:
    """Pause new functions at the soft limit; refill after half a margin clears.

    The 0.9 policy pauses at 90% and resumes below 85%. Every evaluation job
    in this process shares the latch, so a newly created job cannot refill
    slots while older ones wait. Unavailable/unlimited cgroups retain the
    ordinary slot bound. This does not change the kernel or function limits.
    """
    global _ADMISSION_KEY, _ADMISSION_BLOCKED
    fraction = soft_fraction()
    container = cgroup_memory() if fraction else {}
    current, limit = container.get('working_set'), container.get('memory_max')
    key = (str(CGROUP), fraction, limit)
    with _PRESSURE_LOCK:
        if key != _ADMISSION_KEY:
            _ADMISSION_KEY, _ADMISSION_BLOCKED = key, False
        if current is None or not limit or not fraction:
            _ADMISSION_BLOCKED = False
        elif current >= fraction * limit:
            _ADMISSION_BLOCKED = True
        elif current < (fraction - min(fraction, 1 - fraction) / 2) * limit:
            _ADMISSION_BLOCKED = False
        return _ADMISSION_BLOCKED


def collection_pressure() -> bool:
    """Drain for cyclic GC at admission's recovery watermark, before its stop.

    With the normal policy this is 85%, leaving room before the 90% soft
    limit. Unknown memory headroom retains the bounded allocation-count drain.
    This reads pressure without changing the function admission latch.
    """
    fraction = soft_fraction()
    container = cgroup_memory() if fraction else {}
    current, limit = container.get('working_set'), container.get('memory_max')
    if current is None or not limit or not fraction:
        return True
    return current >= (fraction - min(fraction, 1 - fraction) / 2) * limit


# ------------------------------------------------------------ measuring objects

_INLINE_VALUES = 1 << 2        # Py_TPFLAGS_INLINE_VALUES (CPython 3.13+): attribute values kept after the header
_ROWS = 256                    # rows measured per relation; every row of a smaller one
_SPREAD = 4096                 # a container with more elements is measured from _SPREAD_SAMPLE of them
_SPREAD_SAMPLE = 1024
_DEPTH = 8
_LEAVES = frozenset({str, int, float, bool, bytes, complex, type(None)})
_IS_IMMORTAL = getattr(sys, '_is_immortal', None)


def _immortal(value) -> bool:
    if _IS_IMMORTAL is not None:
        return _IS_IMMORTAL(value)
    return sys.getrefcount(value) >= 1 << 30


_LAYOUTS = threading.local()


def _layout(kind: type) -> tuple[int, tuple[str, ...]]:
    """What ``sys.getsizeof`` leaves out of one type's instance, and the attributes a measure walks."""

    # A process-wide functools cache serializes its hits in free-threaded
    # Python. At 64 evaluations a 0.18 s memory sample took 130 s contending
    # on that lock (DESIGN 20.78). Type metadata belongs to each measuring
    # thread; samples still measure the objects and their current holders.
    layouts = getattr(_LAYOUTS, 'values', None)
    if layouts is None:
        layouts = _LAYOUTS.values = {}
    found = layouts.get(kind)
    if found is not None:
        return found
    names: tuple[str, ...] = ()
    if dataclasses.is_dataclass(kind):
        names = tuple(field.name for field in dataclasses.fields(kind))
    extra = 0
    if getattr(kind, '__flags__', 0) & _INLINE_VALUES:
        # The inline values: a prefix rounded to a word and one slot per
        # attribute and one more, as CPython sizes them once a class's shared
        # keys stop growing (measured against tracemalloc by the test).
        usable = (len(names) or len(getattr(kind, '__static_attributes__', ()) or ())) + 1
        extra = -(-usable // 8) * 8 + (usable + 1) * 8
    result = (extra, names)
    layouts[kind] = result
    return result


def object_bytes(value) -> int:
    """One object's own bytes: ``sys.getsizeof`` and its inline attribute values."""

    try:
        size = sys.getsizeof(value)
    except TypeError:
        return 0
    return size + _layout(type(value))[0]


class Measure:
    """One measuring pass over objects that do not change while it runs.

    ``held(value)`` is the bytes of ``value`` and of what it holds, each held
    object counted for the share of its references that ``value`` holds;
    ``share(value)`` divides ``held(value)`` among ``value``'s own holders.
    Containers are memoized for the pass, so an object many rows share is
    walked once.  ``extra`` names references the caller itself holds (a
    sampled item tuple) and ``mine`` how many of the holders are the caller's.
    """

    offset = 0

    def __init__(self, rule_sizes: dict | None = None):
        self.memo: dict[int, tuple[object, float]] = {}
        self.rule_sizes = rule_sizes
        self.rule_type = None
        if rule_sizes is not None:
            from ..engine.engine import Rule
            self.rule_type = Rule

    def holders(self, value, extra: int = 0) -> int:
        count = sys.getrefcount(value) - self.offset - extra
        if id(value) in self.memo:
            count -= 1
        return max(1, count)

    def share(self, value, depth: int = 0, *, extra: int = 0, mine: float = 1.0) -> float:
        if _immortal(value):
            return 0.0
        part = min(1.0, mine / self.holders(value, extra))
        return self.held(value, depth) * part

    def held(self, value, depth: int = 0) -> float:
        kind = type(value)
        if kind in _LEAVES:
            return float(object_bytes(value))
        found = self.memo.get(id(value))
        if found is not None:
            return found[1]
        # Witness tables in successive stages point to the same frozen clauses.
        # Reuse their internal sizes at this traversal depth. share() still
        # measures each clause's current owners, including concurrent evaluations.
        if kind is self.rule_type:
            cached = self.rule_sizes.get(id(value))
            if cached is not None and cached[1] == depth and cached[0]() is value:
                return cached[2]
        total = float(object_bytes(value))
        if depth < _DEPTH:
            if kind is tuple or kind is list:
                total += self._elements(value, depth + 1)
            elif isinstance(value, dict):
                total += self._items(value, depth + 1)
            elif isinstance(value, (set, frozenset)):
                total += self._elements(list(value), depth + 1, extra=1)
            else:
                for name in _layout(kind)[1]:
                    total += self.share(getattr(value, name, None), depth + 1)
        self.memo[id(value)] = (value, total)
        if kind is self.rule_type:
            self.rule_sizes[id(value)] = (weakref.ref(value), depth, total)
        return total

    def _elements(self, container, depth: int, extra: int = 0) -> float:
        count = len(container)
        total = 0.0
        if count <= _SPREAD:
            for index in range(count):
                total += self.share(container[index], depth, extra=extra)
            return total
        step = count / _SPREAD_SAMPLE
        for chosen in range(_SPREAD_SAMPLE):
            total += self.share(container[int(step * chosen + step / 2)], depth, extra=extra)
        return total * count / _SPREAD_SAMPLE

    def _items(self, mapping, depth: int) -> float:
        count = len(mapping)
        items = spread(mapping, _SPREAD if count <= _SPREAD else _SPREAD_SAMPLE)
        total = 0.0
        for item in items:
            total += self.share(item[0], depth, extra=1) + self.share(item[1], depth, extra=1)
        return total * count / len(items) if items else 0.0

    def _probe(self, value) -> int:
        return self.holders(value)


def spread(mapping, wanted: int) -> list[tuple]:
    """Up to ``wanted`` items of a mapping, spread evenly over its insertion order."""

    count = len(mapping)
    if count <= wanted:
        return list(mapping.items())
    step = count // wanted
    return list(itertools.islice(mapping.items(), step // 2, None, step))[:wanted]


def _calibrate() -> int:
    # A fresh runtime string held by exactly one tuple, read the way ``share``
    # reads every object: what ``sys.getrefcount`` adds is the offset.
    probe = Measure()
    holder = ('rlcrafter-memory-%d-%d' % (os.getpid(), threading.get_ident()),)
    return probe._probe(holder[0]) - 1


Measure.offset = _calibrate()


# ------------------------------------------------------------ measuring a knowledge base

_PARTS = ('key', 'reference', 'identifier', 'values', 'provenance')


def _fact_rows(measure: Measure, knowledge, table) -> tuple[int, dict[str, float]]:
    """How many rows of one relation were measured, and their mean bytes by part."""

    items = spread(table, _ROWS)
    derivations = getattr(knowledge, '_derivations', None) or {}
    omitted = getattr(knowledge, '_omitted_derivations', None) or {}
    sums = dict.fromkeys(_PARTS, 0.0)
    recorded = 0
    for item in items:
        # The row key: the relation table holds it (the sampled item too).
        sums['key'] += measure.share(item[0], 1, extra=1)
        # The fact reference: the relation table and the fact index hold it.
        reference_share = min(1.0, 2 / measure.holders(item[1], extra=1))
        sums['reference'] += object_bytes(item[1]) * reference_share
        sums['reference'] += measure.share(item[1].relation, 1, mine=reference_share)
        sums['values'] += measure.share(item[1].values, 1, mine=reference_share)
        identifier = item[1].identifier
        listed = derivations.get(identifier)
        keys = 1 + (listed is not None) + (identifier in omitted)
        del identifier
        # The identifier: the reference and the indexes' keys hold it.
        sums['identifier'] += measure.share(item[1].identifier, 1, mine=reference_share + keys)
        if listed is not None:
            recorded += 1
            del listed
            sums['provenance'] += measure.share(derivations.get(item[1].identifier), 1)
    measured = len(items)
    means = {part: (value / measured if measured else 0.0) for part, value in sums.items()}
    means['recorded'] = recorded / measured if measured else 0.0
    return measured, means


def _index_bytes(knowledge, name: str, rows: int, recorded: float) -> float:
    """The relation's own table, and its rows' entries in the fact and provenance indexes."""

    table = (getattr(knowledge, '_relations', None) or {}).get(name)
    total = float(object_bytes(table)) if table is not None else 0.0
    facts = getattr(knowledge, '_facts', None)
    if facts:
        total += object_bytes(facts) * rows / len(facts)
    derivations = getattr(knowledge, '_derivations', None)
    if derivations:
        total += object_bytes(derivations) * rows * recorded / len(derivations)
    return total


_CACHES = ('_cited_parents', '_requested', '_aggregate_witnesses', '_witness_index', '_witness_rules', '_witness_revisions')


def knowledge_caches(measure: Measure, knowledge) -> dict[str, int]:
    """The knowledge base's caches beside its rows (witness indexes, pending parents), by attribute."""

    found = {}
    for name in _CACHES:
        value = getattr(knowledge, name, None)
        if value is None:
            continue
        if name == '_witness_index':
            # (fact count, the witness search's rows and lazy indexes): its
            # tables, not the bound reader it keeps of the base itself.
            data = value[1] if isinstance(value, tuple) and len(value) > 1 else None
            del value
            held = sum(int(measure.share(getattr(data, field, None), 1))
                       for field in ('materialized', 'indexes', 'fact_ids'))
        else:
            del value
            held = int(measure.share(getattr(knowledge, name, None), 1))
        if held:
            found[name.lstrip('_')] = held
    return found


def measure_knowledge(knowledge, *, sized: dict | None = None, measure: Measure | None = None) -> dict:
    """Every relation of one knowledge base with its rows and measured bytes, and the base's total.

    ``sized`` keeps each relation's measurement (rows when measured, mean bytes
    per row by part) between calls: a relation is measured again only when its
    count has doubled or halved, so a watch's samples cost little after the
    first.  Returns ``relations`` (name, arity, rows, bytes, bytes per row by
    part, rows measured) sorted by bytes, ``caches`` and ``bytes``.
    """

    measure = measure or Measure()
    sized = {} if sized is None else sized
    tables = getattr(knowledge, '_relations', None)
    if not isinstance(tables, dict):
        tables = {}
    relations, total = [], 0
    for name, arity, count in knowledge.relations():
        kept = sized.get(name)
        if count and (kept is None or count >= 2 * kept[0] or count * 2 <= kept[0]):
            table = tables.get(name)
            if table is not None:
                measured, means = _fact_rows(measure, knowledge, table)
                sized[name] = kept = (count, means, measured)
        means = kept[1] if kept is not None and count else dict.fromkeys(_PARTS, 0.0)
        index = _index_bytes(knowledge, name, count, means.get('recorded', 0.0)) if count else 0.0
        per_row = {part: round(means.get(part, 0.0), 1) for part in _PARTS}
        per_row['index'] = round(index / count, 1) if count else 0.0
        size = int(index + count * sum(means.get(part, 0.0) for part in _PARTS))
        relations.append(dict(relation=name, arity=arity, rows=count, bytes=size,
                              bytes_per_row=round(size / count, 1) if count else 0.0, per_row=per_row,
                              measured_rows=kept[2] if kept is not None and count else 0))
        total += size
    relations.sort(key=lambda row: (-row['bytes'], row['relation']))
    caches = knowledge_caches(measure, knowledge)
    return dict(relations=relations, caches=caches, bytes=total + sum(caches.values()))


def _evaluator_rows(measure: Measure, relation, evaluator) -> tuple[int, float]:
    """The Python evaluator's working rows of one relation: measured rows and mean bytes per row."""

    rows = relation.rows
    items = spread(rows, _ROWS)
    total = 0.0
    for item in items:
        # The key holds the row's values (the evaluator's value table holds
        # them too, for the same row) and its type mask; three table slots.
        total += measure.share(item[0], 1, extra=1)
        total += measure.share(item[0][0], 1, mine=1.0) if type(item[0]) is tuple and item[0] else 0.0
        total += 3 * 8
    return len(items), (total / len(items) if items else 0.0)


def measure_evaluating(runtime, *, sized: dict | None = None, measure: Measure | None = None) -> dict:
    """The evaluating stage's own working relations (the Python evaluator's store), measured the same way."""

    evaluator = getattr(runtime, '_evaluator', None) if runtime is not None else None
    backend = getattr(evaluator, '_backend', None)
    stores = getattr(backend, '_relations', None)
    if not isinstance(stores, dict):
        return dict(relations=[], bytes=0)
    measure = measure or Measure()
    sized = {} if sized is None else sized
    relations, total = [], 0
    for name, relation in list(stores.items()):
        held = getattr(relation, 'rows', None)
        if not isinstance(held, dict):
            continue
        count = len(held)
        kept = sized.get(name)
        if count and (kept is None or count >= 2 * kept[0] or count * 2 <= kept[0]):
            measured, mean = _evaluator_rows(measure, relation, backend)
            sized[name] = kept = (count, mean, measured)
        size = float(object_bytes(held))
        for index in (getattr(relation, 'indexes', None) or {}).values():
            size += measure.held(index, 1) if isinstance(index, dict) else 0.0
        size += count * (kept[1] if kept is not None and count else 0.0)
        relations.append(dict(relation=name, rows=count, bytes=int(size),
                              bytes_per_row=round(size / count, 1) if count else 0.0))
        total += int(size)
    relations.sort(key=lambda row: (-row['bytes'], row['relation']))
    return dict(relations=relations, bytes=total)


# ------------------------------------------------------------ where samples go

_SINK: ContextVar[dict | None] = ContextVar('rlcrafter_memory_samples', default=None)
_LABEL: ContextVar[dict | None] = ContextVar('rlcrafter_memory_label', default=None)
_WATCH: ContextVar['Watch | None'] = ContextVar('rlcrafter_memory_watch', default=None)
_ACTIVE: dict[int, 'Watch'] = {}
_ACTIVE_LOCK = threading.Lock()
_INDEX_LOCKS: dict[str, threading.Lock] = {}
_INDEX_LOCKS_LOCK = threading.Lock()


class _Runs:
    """The evaluation runs of one directory, numbered after those already in its index."""

    def __init__(self, root: Path):
        self.lock = threading.Lock()
        index = _read(root / INDEX)
        try:
            entries = (json.loads(index).get('evaluations') or {}) if index else {}
        except ValueError:
            entries = {}
        self.last = max((int(entry.get('run') or 0) for entry in entries.values() if isinstance(entry, dict)),
                        default=0)

    def next(self) -> int:
        with self.lock:
            self.last += 1
            return self.last


@contextmanager
def samples_into(directory: str | os.PathLike[str], **evaluation):
    """Evaluations started in this context write their samples under ``directory``.

    ``evaluation`` names the caller (a job id, a call id, a track, an action) in
    every sample.  Read in the calling thread by ``pipeline.perfunction`` and
    handed to the threads that evaluate each ELF.
    """

    root = Path(directory)
    token = _SINK.set(dict(directory=root, evaluation=dict(evaluation), runs=_Runs(root)))
    try:
        yield
    finally:
        _SINK.reset(token)


@contextmanager
def evaluating(**fields):
    """Name what the evaluations started in this context measure (a revision, a side of a comparison)."""

    token = _LABEL.set({**(_LABEL.get() or {}), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _LABEL.reset(token)


def current_sink() -> dict | None:
    return _SINK.get()


def current_label() -> dict:
    return dict(_LABEL.get() or {})


def current_watch() -> 'Watch | None':
    return _WATCH.get()


def next_run(sink: dict | None) -> int | None:
    """The number of the next evaluation run under one sink: every ELF of one draw shares it."""

    return sink['runs'].next() if sink and sink.get('runs') is not None else None


def _atomic(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.{threading.get_ident()}.tmp')
    with temporary.open('w') as stream:
        try:
            stream.write(json.dumps(value, sort_keys=True, default=str))
        except MemoryError:
            # A final pressure report can still be written a chunk at a time.
            stream.seek(0)
            stream.truncate()
            json.dump(value, stream, sort_keys=True, default=str)
        stream.write('\n')
    temporary.replace(path)


def _key(elf: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '-', str(elf)).strip('-') or 'evaluation'


def read_index(directory: str | os.PathLike[str]) -> dict:
    """One directory's index: every evaluation's latest state, totals and largest relation, by key."""

    text = _read(Path(directory) / INDEX)
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def read_sample(directory: str | os.PathLike[str], key: str) -> dict | None:
    text = _read(Path(directory) / DIRECTORY / f'{_key(key)}.json')
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def read_samples(directory: str | os.PathLike[str]) -> list[dict]:
    """Every evaluation's latest sample under one directory (its index order)."""

    entries = read_index(directory).get('evaluations') or {}
    samples = []
    for name in sorted(entries):
        sample = read_sample(directory, name)
        if sample is not None:
            samples.append(sample)
    return samples


def prune_calls(track_root: str | os.PathLike[str], keep: int = _CALLS_KEPT) -> int:
    """Keep the samples of a track's newest ``keep`` evaluation calls; an evaluation still running stays."""

    root = Path(track_root)
    if not root.is_dir():
        return 0
    calls = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for call in calls[keep:]:
        if any(sample.get('state') == 'running' for sample in read_samples(call)):
            continue
        shutil.rmtree(call, ignore_errors=True)
        removed += 1
    return removed


def mark_killed(directory: str | os.PathLike[str], at: str) -> list[dict]:
    """After an out-of-memory kill: every sample still ``running`` under ``directory`` becomes ``killed``."""

    killed = {}
    entries = read_index(directory).get('evaluations') or {}
    for name in sorted(entries):
        sample = read_sample(directory, name)
        if sample is None or sample.get('state') != 'running':
            continue
        sample.update(state='killed', killed_at=at, stopped_by='killed')
        _atomic(Path(directory) / DIRECTORY / f'{name}.json', sample)
        killed[name] = sample
    if killed:
        _write_index(Path(directory), killed)
    return list(killed.values())


def _bytes(row: dict) -> int:
    value = row.get('bytes')
    return int(value if value is not None else row.get('estimated_bytes') or 0)


def largest_relation(sample: dict | None) -> dict:
    """The relation holding the most bytes in a sample, landed or still being derived."""

    if not sample:
        return {}
    working = [dict(row, evaluating=True) for row in (sample.get('evaluating') or {}).get('relations') or ()]
    rows = [*working, *(sample.get('relations') or ())]
    return max(rows, key=_bytes) if rows else {}


def _write_index(root: Path, updates: dict[str, dict]) -> None:
    with _INDEX_LOCKS_LOCK:
        lock = _INDEX_LOCKS.setdefault(str(root), threading.Lock())
    with lock:
        index = read_index(root)
        index.setdefault('schema', SAMPLE_SCHEMA + '.index')
        entries = index.setdefault('evaluations', {})
        for name, sample in updates.items():
            knowledge = sample.get('knowledge') or {}
            top = largest_relation(sample)
            evaluation = sample.get('evaluation') or {}
            held = int(knowledge.get('bytes') or 0) + int((sample.get('evaluating') or {}).get('bytes') or 0)
            entries[name] = dict(
                file=f'{DIRECTORY}/{name}.json', state=sample.get('state'), at=sample.get('at'),
                reason=sample.get('reason'), stopped_by=sample.get('stopped_by'), run=evaluation.get('run'),
                elf=evaluation.get('elf'), level=evaluation.get('level'), facts=knowledge.get('facts'),
                bytes=held, held=gib(held),
                peak_bytes=(sample.get('peak') or {}).get('bytes'),
                largest_relation=top.get('relation'), largest_bytes=_bytes(top) if top else None,
                stage=(sample.get('stage') or {}).get('name'),
                **{field: evaluation[field] for field in ('revision', 'sequence', 'side') if evaluation.get(field) is not None})
        index['updated_at'] = datetime.now(timezone.utc).isoformat()
        _atomic(root / INDEX, index)


# ------------------------------------------------------------ the whole process

def _retained() -> dict:
    try:
        from ..engine.retained import resident_summary
        return resident_summary()
    except Exception as failure:  # noqa: BLE001 - an accounting line never fails an evaluation
        return dict(graphs=None, unread=f'{type(failure).__name__}: {failure}')


def process_accounting(watch: 'Watch | None' = None, *, with_children: bool = True) -> dict:
    """What this process holds: each running evaluation, the retained knowledge graphs, the rest.

    ``unaccounted`` is the resident size less what is measured: the stage in
    hand's transient tables, engine and reader caches, and memory the allocator
    keeps after objects are freed.
    """

    resident = resident_bytes()
    with _ACTIVE_LOCK:
        active = list(_ACTIVE.values())
    # Ranked by what each holds in all (DESIGN 20.63): ``bytes`` and ``held``
    # stay this process's measured figure; the FlowLog process's share is beside them.
    ranked = sorted(((other, other.flowlog()) for other in active),
                    key=lambda pair: -((pair[0].measured or 0) + (pair[1]['share_bytes'] if pair[1] else 0)))
    evaluations = []
    for other, flowlog in ranked:
        evaluation = other.evaluation
        evaluations.append(dict(
            elf=evaluation.get('elf'), run=evaluation.get('run'), this=other is watch,
            by=evaluation.get('job') or evaluation.get('call'), track=evaluation.get('track'),
            action=evaluation.get('action') or evaluation.get('tool'),
            bytes=other.measured, held=gib(other.measured),
            stage=(other.stage_info or {}).get('label'),
            **({'flowlog': dict(pid=flowlog['pid'], kind=flowlog['kind'], stage=flowlog['stage'],
                                resident=flowlog['resident'], evaluations=flowlog['evaluations']),
                'flowlog_share_bytes': flowlog['share_bytes'],
                'held_with_flowlog': gib(other.measured + flowlog['share_bytes'])} if flowlog else {})))
    retained = _retained()
    measured = sum(e['bytes'] or 0 for e in evaluations) + int(retained.get('bytes') or 0)
    result = dict(resident_bytes=resident, resident=gib(resident), evaluations=evaluations,
                  evaluations_bytes=sum(e['bytes'] or 0 for e in evaluations),
                  flowlog_shares_bytes=sum(e.get('flowlog_share_bytes') or 0 for e in evaluations),
                  retained_knowledge=retained, measured_bytes=measured,
                  unaccounted_bytes=None if resident is None else resident - measured,
                  unaccounted=None if resident is None else gib(resident - measured))
    if with_children:
        result['children'] = children()
    return result


# ------------------------------------------------------------ one ELF evaluation

class Watch:
    """The memory samples of one ELF evaluation (DESIGN 20.37)."""

    def __init__(self, sink: dict | None, *, elf: str, level: str | None, labels, source: str | None,
                 run: int | None = None, label: dict | None = None):
        self.name = f'{run}-{_key(elf)}' if run is not None else _key(elf)
        self.root = Path(sink['directory']) if sink else None
        caller = dict((sink or {}).get('evaluation') or {})
        self.evaluation = dict(caller, **(label or {}), elf=elf, level=level, labels=list(labels), source=source,
                               run=run, key=self.name)
        self.knowledge = None
        self.runtime = None
        self.stage_info: dict | None = None
        self.producers: dict[str, str] = {}
        self.sized: dict[str, tuple] = {}            # relation -> (rows when measured, mean bytes by part, rows measured)
        self.rule_sizes: dict[int, tuple[weakref.ReferenceType, int, float]] = {}
        self.evaluating_sized: dict[str, tuple] = {}
        self.previous: dict[str, tuple[int, int]] = {}
        self.previous_evaluating: dict[str, tuple[int, int]] = {}
        # Where the stage in hand began: growth since then survives two samples taken a moment apart.
        self.stage_baseline: dict[str, tuple[int, int]] = {}
        self.history: list[dict] = []
        self.latest: dict | None = None
        self.latest_at = 0.0
        self.final: dict | None = None
        self.peak: dict | None = None
        self.measured = 0                             # the knowledge and the evaluating stage, in bytes
        self.knowledge_bytes: int | None = None
        self.state = 'running'
        self.written_at = 0.0
        self.written_bytes = 0
        self.next_tick = 0.0
        self.next_resident: int | None = None
        self.started = time.monotonic()
        # Only the thread that evaluates this ELF reads its knowledge base;
        # helper threads (``parallel.ordered_map`` copies the context) tick the
        # watch too, but only read what the owner last sampled.
        self.owner = threading.get_ident()
        self.sample_due = False
        self.stopped_by: str | None = None
        # The FlowLog process this evaluation is waiting on (``waiting_on``): a
        # separate process whose memory the container holds and this one's
        # resident size does not; its own, or a stage's shared daemon.
        self.flowlog_pid: int | None = None
        self.flowlog_stage: str | None = None
        self.flowlog_shared = False
        # What the FlowLog run a memory limit ended held, and where (DESIGN 20.64): set by the engine.
        self.flowlog_report: dict | None = None
        # The finished FlowLog runs of this evaluation, largest first (DESIGN 20.65): set by the engine.
        self.flowlog_runs: list[dict] = []

    # -- what is evaluated now

    def pipeline(self, runtimes) -> None:
        """Which substep produces each relation, read off every stage of the program before it runs."""

        for runtime in runtimes:
            try:
                stage = runtime.stage
                for member in (getattr(stage, 'members', ()) or (stage,)):
                    owner = member.name or '(base)'
                    program = member.program
                    names = [rule.head.relation for rule in program.rules]
                    names += [fact.relation for fact in program.facts]
                    names += [name for reader in getattr(program, 'readers', ()) for name in reader.relation_names]
                    substep = member.substep
                    if substep is not None:
                        names += [*substep.outputs, *substep.publishes, *substep.controls, *substep.optional]
                    for name in names:
                        self.producers.setdefault(name, owner)
            except Exception:  # noqa: BLE001 - bookkeeping never fails an evaluation
                continue

    def stage(self, runtime, index: int, total: int, knowledge) -> None:
        self.knowledge, self.runtime = knowledge, runtime
        self.previous_evaluating, self.evaluating_sized = {}, {}
        self.stage_baseline = dict(self.previous)
        try:
            stage = runtime.stage
            members = getattr(stage, 'members', ()) or (stage,)
            self.stage_info = dict(
                name=stage.name or '(base)', label=runtime.label, position=index + 1, of=total,
                steps=sorted({getattr(member.substep, 'step', '') for member in members if member.substep is not None} - {''}),
                substeps=[member.name or '(base)' for member in members],
                control=getattr(stage.substep, 'control', None) if stage.substep is not None else None,
                rules=len(stage.program.rules))
        except Exception as failure:  # noqa: BLE001 - bookkeeping never fails an evaluation
            self.stage_info = dict(position=index + 1, of=total, label=str(getattr(runtime, 'label', '?')),
                                   unread=f'{type(failure).__name__}: {failure}')

    def adopt(self, knowledge) -> None:
        if knowledge is not None:
            self.knowledge = knowledge

    # -- sampling

    def _relations(self, measure: Measure) -> tuple[list[dict], int, dict]:
        knowledge = self.knowledge
        if knowledge is None:
            return [], 0, {}
        measured = measure_knowledge(knowledge, sized=self.sized, measure=measure)
        relations = measured['relations']
        for row in relations:
            name, count, size = row['relation'], row['rows'], row['bytes']
            before_rows, before_bytes = self.previous.get(name, (0, 0))
            began_rows, began_bytes = self.stage_baseline.get(name, (0, 0))
            row.update(producer=self.producers.get(name, READER), growth_rows=count - before_rows,
                       growth_bytes=size - before_bytes, stage_growth_rows=count - began_rows,
                       stage_growth_bytes=size - began_bytes)
        return relations, measured['bytes'], measured['caches']

    def _evaluating(self, measure: Measure) -> tuple[list[dict], int]:
        measured = measure_evaluating(self.runtime, sized=self.evaluating_sized, measure=measure)
        relations = measured['relations']
        for row in relations:
            before_rows, before_bytes = self.previous_evaluating.get(row['relation'], (0, 0))
            row.update(growth_rows=row['rows'] - before_rows, growth_bytes=row['bytes'] - before_bytes,
                       stage_growth_rows=row['rows'], stage_growth_bytes=row['bytes'],
                       producer=self.producers.get(row['relation'], (self.stage_info or {}).get('name')))
        return relations, measured['bytes']

    def sample(self, reason: str, *, write: bool | None = None, error: BaseException | None = None) -> dict:
        # A sample never fails the evaluation it watches: a knowledge base it
        # cannot read is said in the sample instead.
        began = time.monotonic()
        measure = Measure(self.rule_sizes)
        unread = []
        try:
            relations, total, caches = self._relations(measure)
        except Exception as failure:  # noqa: BLE001 - reported in the sample
            relations, total, caches = [], 0, {}
            unread.append(f'knowledge: {type(failure).__name__}: {failure}')
        try:
            evaluating, evaluating_total = self._evaluating(measure)
        except Exception as failure:  # noqa: BLE001 - reported in the sample
            evaluating, evaluating_total = [], 0
            unread.append(f'evaluating stage: {type(failure).__name__}: {failure}')
        del measure
        measure_seconds = round(time.monotonic() - began, 3)
        self.knowledge_bytes, self.measured = total, total + evaluating_total
        now = time.monotonic()
        if write is None:
            write = (reason != 'stage_end' or now - self.written_at >= _WRITE_SECONDS
                     or self.measured >= self.written_bytes * (1 + _WRITE_GROWTH) + _GiB // 4)
        process = process_accounting(self, with_children=bool(write))
        container = cgroup_memory()
        hottest = crossed = None
        if self.runtime is not None:
            try:
                report = self.runtime.cost_report(8)
                hottest = report.get('hottest')
                # Clauses whose parts share no variable, sized on this input (FlowLog's view).
                crossed = report.get('cross_joins')
            except Exception:  # noqa: BLE001 - a cost report never fails an evaluation
                hottest = crossed = None
        sample = dict(
            schema=SAMPLE_SCHEMA, at=datetime.now(timezone.utc).isoformat(), reason=reason, state=self.state,
            seconds=round(now - self.started, 3), evaluation=self.evaluation, stage=self.stage_info,
            measured=('the bytes of the objects each relation\'s rows hold, every object counted once: one '
                      'several rows or relations hold is divided among its holders; per_row splits a row into its '
                      'key, fact reference, identifier, values, provenance (its derivations and their parents) '
                      'and its index entries; measured_rows of rows were measured (all of a relation of up to '
                      f'{_ROWS} rows)'),
            measure_seconds=measure_seconds,
            knowledge=dict(facts=getattr(self.knowledge, 'fact_count', None), relations=len(relations),
                           bytes=total, held=gib(total), caches=caches),
            process=process,
            container=dict(container, memory_current_text=gib(container.get('memory_current')),
                           working_set_text=gib(container.get('working_set')),
                           memory_max_text=gib(container.get('memory_max'))),
            grew_most=list(dict.fromkeys(
                r['relation'] for r in sorted([*evaluating, *relations], key=lambda r: -r['stage_growth_bytes'])
                if r['stage_growth_bytes'] > 0))[:5],
            growth=('growth_rows and growth_bytes: since the previous sample; stage_growth_rows and '
                    'stage_growth_bytes: since the stage in hand began; grew_most ranks the latter'),
            relations=relations,
            **({'evaluating': dict(stage=(self.stage_info or {}).get('label'), relations=evaluating,
                                   bytes=evaluating_total, held=gib(evaluating_total),
                                   note='the stage\'s own working relations, not yet landed in the knowledge base')}
               if evaluating else {}),
            **({'hottest_rules': hottest} if hottest else {}),
            **({'cross_joins': crossed} if crossed else {}),
            **({'flowlog_report': self.flowlog_report} if self.flowlog_report else {}),
            **({'flowlog_runs': list(self.flowlog_runs),
                'flowlog_runs_note': ('the finished FlowLog runs of this evaluation, largest peak resident size first '
                                      f'(at most {_FLOWLOG_RUNS_KEPT}; a run under a second is not read): each stage\'s '
                                      'own FlowLog process, the rules that sent the most rows in it, and cache: how many '
                                      'of its units the engine loaded from its stage cache and how many it computed (a '
                                      'run that loaded every unit measures loading, not deriving the stage)')}
               if self.flowlog_runs else {}),
            **({'unread': unread} if unread else {}),
            **({'stopped_by': self.stopped_by} if self.stopped_by else {}),
            **({'error': f'{type(error).__name__}: {error}'} if error is not None else {}),
        )
        self.history.append(dict(at=sample['at'], reason=reason, stage=(self.stage_info or {}).get('name'),
                                 facts=sample['knowledge']['facts'], bytes=self.measured,
                                 resident_bytes=process.get('resident_bytes'),
                                 container_bytes=container.get('memory_current'),
                                 working_set=container.get('working_set')))
        del self.history[:-_HISTORY]
        if self.peak is None or self.measured >= self.peak['bytes']:
            self.peak = dict(at=sample['at'], reason=reason, stage=(self.stage_info or {}).get('label'),
                             bytes=self.measured, held=gib(self.measured), facts=sample['knowledge']['facts'],
                             resident_bytes=process.get('resident_bytes'),
                             working_set=container.get('working_set'),
                             largest=[_brief(row) for row in _top(sample, 10)])
        sample['peak'] = self.peak
        sample['history'] = list(self.history)
        self.previous = {r['relation']: (r['rows'], r['bytes']) for r in relations}
        self.previous_evaluating = {r['relation']: (r['rows'], r['bytes']) for r in evaluating}
        self.latest, self.latest_at = sample, now
        if write and self.root is not None:
            try:
                _atomic(self.root / DIRECTORY / f'{self.name}.json', sample)
                _write_index(self.root, {self.name: sample})
                self.written_at, self.written_bytes = now, self.measured
            except OSError:
                pass  # a sample never fails an evaluation
        resident = process.get('resident_bytes')
        if resident is not None:
            self.next_resident = resident + _threshold_step(container)
        return sample

    # -- between stage ends

    def tick(self) -> None:
        now = time.monotonic()
        owner = threading.get_ident() == self.owner
        if owner and self.sample_due:
            self.sample_due = False
            self.sample('memory_threshold')
        if now < self.next_tick:
            return
        self.next_tick = now + _TICK_SECONDS
        fraction = soft_fraction()
        container = cgroup_memory() if fraction or self.next_resident is None else {}
        process = resident_bytes()
        if self.next_resident is None and process is not None:
            self.next_resident = process + _threshold_step(container)
        if process is not None and self.next_resident is not None and process >= self.next_resident:
            if owner:
                self.sample('memory_threshold')
            else:
                self.sample_due = True
                self.next_resident = process + _threshold_step(container)
        if not fraction:
            return
        current = container.get('working_set')
        if current is None:
            current = container.get('memory_current')
        limit = container.get('memory_max')
        if not current or not limit or current < fraction * limit:
            return
        # Claim one victim atomically, including in the emergency margin.
        # Previously all 64 threads could bypass both victim selection and
        # settling at 95%, then refill the slots their stops had just freed.
        stop_at = limit * (1 - (1 - fraction) / 2)
        settle = _EMERGENCY_SETTLE_SECONDS if current >= stop_at else _SETTLE_SECONDS
        with _PRESSURE_LOCK:
            if self.stopped_by is not None:
                return
            if now - (_SOFT_STOPS[-1] if _SOFT_STOPS else -1e18) < settle or not self._largest():
                return
            _SOFT_STOPS.append(now)
            del _SOFT_STOPS[:-8]
            self.stopped_by = 'soft_limit'
        # A helper thread raises with the owner's latest sample; the owner writes
        # a fresh one as the evaluation unwinds (``watching``).
        sample = self.sample('soft_limit', write=True) if owner else (self.latest or {})
        from ..engine.evaluator import MemoryExhausted
        error = MemoryExhausted(soft_limit_message(sample, current=current, limit=limit, fraction=fraction,
                                                   elf=self.evaluation.get('elf'), stage=self.stage_info))
        error.limit = 'soft_limit'
        error.breakdown = sample
        raise error

    def flowlog(self) -> dict | None:
        """The FlowLog process this evaluation waits on: its resident size, and this evaluation's share of it.

        An evaluation's own process (one per evaluation and stage, the default)
        is all its own; a stage's daemon serves every evaluation of the stage at
        once, so its memory is divided among the evaluations waiting on it, as a
        shared page is divided among the processes that map it.  One ``statm``
        read; no scan of ``/proc``.
        """

        pid = self.flowlog_pid
        if pid is None:
            return None
        resident = resident_bytes(pid)
        with _ACTIVE_LOCK:
            sharers = max(1, sum(1 for w in _ACTIVE.values() if w.flowlog_pid == pid))
        share = (resident or 0) // sharers
        return dict(pid=pid, kind='daemon' if self.flowlog_shared else 'process', stage=self.flowlog_stage,
                    resident_bytes=resident, resident=gib(resident), evaluations=sharers,
                    share_bytes=share, share=gib(share))

    def note_flowlog_run(self, run: dict) -> None:
        """Keep one finished FlowLog run of this evaluation: its stage, peak sizes and top rules (DESIGN 20.65)."""

        self.flowlog_runs.append(run)
        self.flowlog_runs.sort(key=lambda row: -int(row.get('peak_resident_bytes') or 0))
        del self.flowlog_runs[_FLOWLOG_RUNS_KEPT:]

    def held(self) -> int:
        """What this evaluation holds in all: its measured bytes and its share of the FlowLog process it waits on."""

        flowlog = self.flowlog()
        return self.measured + (flowlog['share_bytes'] if flowlog else 0)

    def _largest(self) -> bool:
        with _ACTIVE_LOCK:
            others = [w for w in _ACTIVE.values() if w is not self]
        # Let the previous victim finish unwinding before selecting another.
        if any(w.stopped_by == 'soft_limit' for w in others):
            return False
        mine = self.held()
        return all(mine >= other.held() for other in others if other.state == 'running')

    def close(self, state: str, error: BaseException | None = None) -> dict | None:
        self.state = state
        try:
            recent = (self.latest is not None and self.latest.get('reason') in _LIMIT_REASONS
                      and time.monotonic() - self.latest_at < 2.0)
            if recent:
                sample = dict(self.latest, state=state,
                              **({'error': f'{type(error).__name__}: {error}'} if error is not None else {}))
            else:
                sample = self.sample(state, write=False, error=error)
            if self.stopped_by:
                sample['stopped_by'] = self.stopped_by
            if self.flowlog_report:
                # Set after a tick's soft-limit sample, once the FlowLog run it ended was read (DESIGN 20.64).
                sample['flowlog_report'] = self.flowlog_report
            sample['reason'] = sample.get('reason') if recent else state
            self.final = sample
            if self.root is not None:
                _atomic(self.root / DIRECTORY / f'{self.name}.json', sample)
                _write_index(self.root, {self.name: sample})
            return sample
        except Exception:  # noqa: BLE001 - closing a watch never fails an evaluation
            return None
        finally:
            # The watch outlives its evaluation in results and tracebacks; it
            # never keeps the graph a memory stop is releasing.
            self.knowledge = self.runtime = None
            self.rule_sizes.clear()

    def summary(self, relations: int = 8) -> dict | None:
        """What a result says of this evaluation's memory: totals, the largest relations, where the rest is."""

        return summarize(self.final or self.latest, relations=relations, root=self.root)


def _threshold_step(container: dict) -> int:
    """How much the process grows between threshold samples: 2% of the container, at least 256 MiB."""
    limit = container.get('memory_max') if container else None
    return max(_GiB // 4, int(limit * 0.02)) if limit else 2 * _GiB


@contextmanager
def watching(sink: dict | None, *, elf: str, level: str | None, labels, source: str | None,
             run: int | None = None, label: dict | None = None):
    """Watch one ELF evaluation in this thread; its final sample says how it ended."""

    watch = Watch(sink, elf=elf, level=level, labels=labels, source=source, run=run, label=label)
    token = _WATCH.set(watch)
    with _ACTIVE_LOCK:
        _ACTIVE[id(watch)] = watch
    try:
        watch.sample('started', write=True)
        yield watch
    except BaseException as error:
        memory = type(error).__name__ == 'MemoryExhausted'
        if memory and watch.stopped_by is None:
            watch.stopped_by = getattr(error, 'limit', None) or 'memory_limit'
        fresh = watch.close('failed', error)
        if memory:
            # The owner thread's own sample, taken now that the evaluation unwound.
            error.breakdown = fresh or getattr(error, 'breakdown', None) or watch.latest
        raise
    else:
        watch.close('finished')
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(id(watch), None)
        _WATCH.reset(token)


def tick() -> None:
    """``budget.check``'s memory step: a threshold sample or the soft limit, for this thread's evaluation."""

    watch = _WATCH.get()
    if watch is not None:
        watch.tick()


def current_watch() -> 'Watch | None':
    """This thread's evaluation's watch, or None outside one."""

    return _WATCH.get()


@contextmanager
def waiting_on(pid: int | None, *, stage: str | None = None, shared: bool = False):
    """This thread's evaluation waits on a FlowLog process of ``stage`` until the block ends (DESIGN 20.63).

    By default the process is the evaluation's own (one FlowLog process per
    evaluation and stage); ``shared`` names a stage's daemon, which the
    evaluations of the stage share.  What the process holds counts as the
    evaluation's, divided among the evaluations waiting on it (``Watch.held``);
    a no-op outside an evaluation.
    """

    watch = _WATCH.get()
    if watch is None or pid is None:
        yield
        return
    watch.flowlog_pid, watch.flowlog_stage, watch.flowlog_shared = int(pid), stage, bool(shared)
    try:
        yield
    finally:
        watch.flowlog_pid, watch.flowlog_stage, watch.flowlog_shared = None, None, False


def sample_now(reason: str) -> dict | None:
    """A fresh sample of this thread's evaluation (a limit is about to end it), or None outside one.

    Only the evaluating thread samples its knowledge base; elsewhere the latest
    sample is returned, and the evaluation writes a fresh one as it unwinds.
    """

    watch = _WATCH.get()
    if watch is None:
        return None
    watch.stopped_by = watch.stopped_by or reason
    if threading.get_ident() != watch.owner:
        return watch.latest
    try:
        return watch.sample(reason, write=True)
    except Exception:  # noqa: BLE001 - a sample never fails an evaluation
        return watch.latest


# ------------------------------------------------------------ what a reader is told

def _top(sample: dict, count: int) -> list[dict]:
    working = [dict(row, evaluating=True) for row in (sample.get('evaluating') or {}).get('relations') or ()]
    return sorted([*working, *(sample.get('relations') or ())], key=lambda row: -_bytes(row))[:count]


def _brief(row: dict) -> dict:
    return dict(relation=row.get('relation'), rows=row.get('rows'), bytes=_bytes(row), held=gib(_bytes(row)),
                bytes_per_row=row.get('bytes_per_row'), producer=row.get('producer'),
                **({'evaluating': True} if row.get('evaluating') else {}))


def _process_brief(process: dict | None) -> dict:
    process = process or {}
    retained = process.get('retained_knowledge') or {}
    others = [e for e in process.get('evaluations') or () if not e.get('this')]
    this = next((e for e in process.get('evaluations') or () if e.get('this')), {})
    flowlog = this.get('flowlog') or {}
    return dict(resident=process.get('resident'), this_evaluation=this.get('held'),
                other_evaluations=len(others), other_evaluations_held=gib(sum(e.get('bytes') or 0 for e in others)),
                retained_graphs=retained.get('graphs'), retained_held=retained.get('held'),
                unaccounted=process.get('unaccounted'),
                **({'children_resident': gib((process.get('children') or {}).get('resident_bytes'))}
                   if (process.get('children') or {}).get('resident_bytes') else {}),
                # The FlowLog process this evaluation waits on, and its share of it (DESIGN 20.63).
                **({'this_flowlog_share': gib(this.get('flowlog_share_bytes')), 'this_flowlog_resident': flowlog.get('resident'),
                    'this_flowlog_evaluations': flowlog.get('evaluations'), 'this_flowlog_kind': flowlog.get('kind'),
                    'this_flowlog_stage': flowlog.get('stage')} if flowlog else {}))


def summarize(sample: dict | None, *, relations: int = 8, root: Path | None = None) -> dict | None:
    """A compact reading of one evaluation's memory for a tool result, and where its whole breakdown is."""

    if not sample:
        return None
    knowledge = sample.get('knowledge') or {}
    evaluation = sample.get('evaluation') or {}
    container = sample.get('container') or {}
    held = int(knowledge.get('bytes') or 0) + int((sample.get('evaluating') or {}).get('bytes') or 0)
    where = {k: evaluation[k] for k in ('job', 'call') if evaluation.get(k)}
    if where:
        where['elf'] = evaluation.get('key')
    result = dict(
        elf=evaluation.get('elf'), state=sample.get('state'), at=sample.get('at'),
        stage=(sample.get('stage') or {}).get('label'),
        facts=knowledge.get('facts'), bytes=held, held=gib(held),
        largest=[_brief(row) for row in _top(sample, relations)],
        process=_process_brief(sample.get('process')),
        container=dict(working_set=container.get('working_set_text'), memory_max=container.get('memory_max_text')),
        **({'stopped_by': sample['stopped_by']} if sample.get('stopped_by') else {}),
        **({'out_of_memory': True} if sample.get('stopped_by') or sample.get('state') == 'killed' else {}),
        **({'peak': {k: v for k, v in (sample.get('peak') or {}).items() if k != 'largest'}}
           if sample.get('peak') else {}),
        **({'flowlog': flowlog_brief(sample['flowlog_report'])} if sample.get('flowlog_report') else {}),
        **({'flowlog_runs': [{k: run.get(k) for k in ('stage', 'peak_resident', 'seconds')}
                             | ({'rule': run['rules'][0]} if run.get('rules') else {})
                             | ({'cache': cache_brief(run.get('cache'))} if run.get('cache') else {})
                             for run in sample['flowlog_runs'][:3]]} if sample.get('flowlog_runs') else {}),
        **({'read_memory': where} if where else {}),
    )
    return result


def cache_brief(cache: dict | None) -> str | None:
    """One finished FlowLog run's use of the stage cache in words (DESIGN 20.66)."""

    if not cache:
        return None
    if not cache.get('used'):
        return 'no stage cache: every unit computed'
    if not cache.get('loaded') and 'materialized_rows' in cache:
        # The engine without a stage cache (DESIGN 20.108): what it computed and how long it took.
        return (f"all {cache.get('units')} strata computed (no stage cache), {cache.get('rules_evaluated')} rules, "
                f"{int(cache.get('materialized_rows') or 0):,} rows settled in {cache.get('execution_s')} s "
                f"of {cache.get('total_s')} s")
    return (f"{cache.get('computed')} of {cache.get('units')} units computed, {cache.get('loaded')} loaded from the stage "
            f"cache ({int(cache.get('rows_loaded') or 0):,} rows loaded)")


def flowlog_brief(report: dict | None) -> dict | None:
    """A FlowLog memory report in brief (DESIGN 20.64): the limit that ended the run, the process's size, the
    relations and rules whose rows filled it, what the stage was given; the whole report is read_memory's."""

    if not report:
        return None
    process = report.get('process') or {}
    return dict(
        stage=report.get('stage'), ended_by=report.get('ended_by'), limit=report.get('limit'),
        **{k: report[k] for k in ('held', 'flowlog_limit', 'allocation_refused', 'address_space_backstop')
           if report.get(k)},
        **({'process': {k: process.get(k) for k in ('resident', 'peak_resident', 'mapped', 'seconds')}}
           if process else {}),
        relations=list(report.get('relations') or [])[:5],
        rules=[{k: row.get(k) for k in ('rule', 'source', 'source_line', 'head', 'operator_records')}
               for row in list(report.get('rules') or [])[:3]],
        active=list(report.get('active') or [])[:2],
        inputs={k: (report.get('inputs') or {}).get(k) for k in ('relations', 'rows')}
        | {'largest': list((report.get('inputs') or {}).get('largest') or [])[:3]})


def soft_limit_message(sample: dict, *, current: int, limit: int, fraction: float, elf: str | None,
                       stage: dict | None) -> str:
    knowledge = sample.get('knowledge') or {}
    process = _process_brief(sample.get('process'))
    top = '; '.join(_line(row) for row in _top(sample, 8))
    flowlog = ''
    if process.get('this_flowlog_share'):
        where = process.get('this_flowlog_stage') or (stage or {}).get('label') or 'its stage'
        sharers = process.get('this_flowlog_evaluations') or 0
        flowlog = (f", and {process['this_flowlog_share']} of the FlowLog daemon of stage {where} it was waiting on (the "
                   f"daemon held {process['this_flowlog_resident']}, shared by the {sharers} evaluation"
                   f"{'s' if sharers != 1 else ''} waiting on it)" if process.get('this_flowlog_kind') == 'daemon' else
                   f", and {process['this_flowlog_resident']} in its own FlowLog process of stage {where}, which the "
                   "stop ends")
    # The FlowLog processes and the other helpers beside it are the container's too (DESIGN 20.63).
    children = (f"; its child processes (FlowLog and the other helpers) hold {process['children_resident']} beside it"
                if process.get('children_resident') else '')
    return (
        f"out of memory: the container's working set reached {gib(current)} of its {gib(limit)} limit, past the "
        f"soft limit of {fraction:.0%} (pipeline.container_memory_fraction), and this evaluation of {elf} held the "
        f"most of the {process['other_evaluations'] + 1} evaluations running: {knowledge.get('held')} measured in "
        f"{knowledge.get('facts')} facts during {(stage or {}).get('label', 'its preparation')}{flowlog}. The process holds "
        f"{process['resident']}: this evaluation {process['this_evaluation']}, {process['other_evaluations']} other "
        f"evaluations {process['other_evaluations_held']}, retained knowledge {process['retained_held'] or '0'} in "
        f"{process['retained_graphs'] or 0} graphs, unaccounted {process['unaccounted']}{children}. Largest relations: "
        f"{top or 'none measured yet'}")


def _line(row: dict) -> str:
    return (f"{row['relation']}{' (evaluating)' if row.get('evaluating') else ''} {row.get('rows')} rows "
            f"{gib(_bytes(row))} ({row.get('bytes_per_row')} B/row, {row.get('producer') or '?'})")


def describe(sample: dict | None, *, relations: int = 12) -> str:
    """The lines a refusal quotes from a sample: what the process holds, the stage, the largest relations."""

    if not sample:
        return ''
    stage = sample.get('stage') or {}
    knowledge = sample.get('knowledge') or {}
    container = sample.get('container') or {}
    process = _process_brief(sample.get('process'))
    lines = [f"Memory at {sample.get('reason')} ({sample.get('at')}): this evaluation holds {knowledge.get('held')} "
             f"(measured) in {knowledge.get('facts')} facts of {knowledge.get('relations')} relations. The process "
             f"holds {process['resident']}: this evaluation {process['this_evaluation']}, "
             f"{process['other_evaluations']} other evaluations {process['other_evaluations_held']}, retained "
             f"knowledge {process['retained_held'] or '0'} in {process['retained_graphs'] or 0} graphs, unaccounted "
             f"{process['unaccounted']}. The container's working set is {container.get('working_set_text')} of "
             f"{container.get('memory_max_text')}."]
    if stage:
        lines.append(f"Stage {stage.get('position')} of {stage.get('of')}: {stage.get('label')} "
                     f"(steps {', '.join(stage.get('steps') or []) or '-'}; substeps {', '.join(stage.get('substeps') or [])}).")
    working = sample.get('evaluating') or {}
    if working:
        lines.append(f"Being derived in the stage (not yet landed): {working.get('held')}.")
        for row in working.get('relations', [])[:relations]:
            lines.append(f"  {row['relation']} (evaluating): {row['rows']} rows, {gib(row['bytes'])}, "
                         f"{row['bytes_per_row']} B/row ({row['growth_rows']:+d} rows since the previous sample)")
    for row in (sample.get('relations') or [])[:relations]:
        parts = row.get('per_row') or {}
        lines.append(f"  {row['relation']}/{row['arity']} ({row.get('producer')}): {row['rows']} rows, "
                     f"{gib(row['bytes'])}, {row['bytes_per_row']} B/row (values {parts.get('values')}, provenance "
                     f"{parts.get('provenance')}), {row['growth_rows']:+d} rows since the previous sample")
    if sample.get('grew_most'):
        lines.append('Grew most since the stage began: ' + ', '.join(sample['grew_most']) + '.')
    for rule in (sample.get('hottest_rules') or [])[:3]:
        lines.append(f"  hottest rule {rule.get('rule')} ({rule.get('source')}:{rule.get('line')}) head "
                     f"{rule.get('head')}: {rule.get('seconds')} s")
    lines.extend(describe_flowlog(sample.get('flowlog_report'), relations=relations))
    for run in (sample.get('flowlog_runs') or [])[:3]:
        top = (run.get('rules') or [{}])[0]
        cache = cache_brief(run.get('cache'))
        lines.append(f"  FlowLog run of stage {run.get('stage')}: peak {run.get('peak_resident')} resident, "
                     f"{run.get('seconds')} s" + (f" ({cache})" if cache else '')
                     + (f"; most rows sent by {top.get('rule')} ({top.get('source')}:"
                        f"{top.get('source_line')}, deriving {top.get('head')}): "
                        f"{int(top.get('operator_records') or 0):,}" if top else ''))
    return '\n'.join(lines)


def describe_flowlog(report: dict | None, *, relations: int = 12) -> list[str]:
    """The lines of a FlowLog memory report (DESIGN 20.64): the limit that ended the run, the process's size and
    growth, the rows each relation's rules sent, the rules sending the most, the rules running at the end, the
    stage's inputs."""

    if not report:
        return []
    process = report.get('process') or {}
    lines = [f"FlowLog run of stage {report.get('stage')}: ended by {report.get('ended_by')} (memory limit "
             f"{report.get('limit')}, address-space backstop {report.get('address_space_backstop')})"
             + (f"; FlowLog held {report['held']}" if report.get('held') else '')
             + (f"; an allocation of {report['allocation_refused']} was refused" if report.get('allocation_refused') else '')
             + '.']
    if process:
        growth = ', '.join(f"{row['seconds']} s {row['resident']}" for row in (process.get('growth') or [])[-6:])
        lines.append(f"  its process: {process.get('resident')} resident (peak {process.get('peak_resident')}), "
                     f"{process.get('mapped')} mapped, after {process.get('seconds')} s"
                     + (f"; resident by time: {growth}" if growth else ''))
    for row in (report.get('relations') or [])[:relations]:
        lines.append(f"  rows sent deriving {row['relation']}: {int(row['records']):,} by {row['rules']} rule"
                     f"{'s' if row['rules'] != 1 else ''}")
    for row in (report.get('rules') or [])[:5]:
        lines.append(f"  rule {row.get('rule')} ({row.get('source')}:{row.get('source_line')}) deriving "
                     f"{row.get('head')}: {int(row.get('operator_records') or 0):,} rows, {row.get('seconds')} s")
    for row in (report.get('active') or [])[:2]:
        lines.append(f"  running at the end: {row.get('rule')} ({row.get('source')}:{row.get('source_line')}) "
                     f"deriving {row.get('head')}")
    given = report.get('inputs') or {}
    if given:
        lines.append(f"  the stage was given {int(given.get('rows') or 0):,} rows in {given.get('relations')} "
                     "relations: " + ', '.join(f"{row['relation']} {int(row['rows']):,}"
                                              for row in (given.get('largest') or [])[:6]))
    for row in (report.get('cross_joins') or [])[:3]:
        lines.append(f"  clause whose parts share no variable: {row.get('rule')} ({row.get('source')}:"
                     f"{row.get('line')}) deriving {row.get('head')}, {int(row.get('combinations') or 0):,} combinations")
    if not report.get('relations') and not report.get('rules'):
        lines.append(f"  FlowLog's profile names no rule: {(report.get('profile') or {}).get('why') or 'none in it'}")
    return lines
