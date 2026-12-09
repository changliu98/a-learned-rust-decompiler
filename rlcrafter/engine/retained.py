"""Lossless paging of completed function knowledge, never of active evaluation.

The learner still sees every function of a draw. Each completed graph is an
exact private snapshot; a process-wide LRU bounds resident graphs across draws.
Oracle evidence written after evaluation is retained on eviction as well.
These files are process-local caches, not reader formats or restart checkpoints.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from itertools import islice
import os
from pathlib import Path
import pickle
import tempfile
import threading
import time
import weakref

from ..limits import get as get_limit
from .engine import (Atom, Call, EngineError, Expression, FunctionClause,
                     KnowledgeBase, Rule, Variable)
from .provenance import Derivation, FactRef, fact_id


class _Unpickler(pickle.Unpickler):
    """Only the closed set of types in a trusted KnowledgeBase snapshot.

    The rule-language classes are plain frozen data: a base keeps the clauses
    that derive its on-request rows, so a reloaded graph can still answer a
    witness request (DESIGN 2.11).
    """

    def find_class(self, module, name):
        allowed = {(c.__module__, c.__name__): c
                   for c in (KnowledgeBase, FactRef, Derivation, defaultdict, list, int,
                             Rule, Atom, Variable, Expression, Call, FunctionClause)}
        try:
            return allowed[module, name]
        except KeyError:
            raise EngineError(f"retained knowledge contains an unsupported type: {module}.{name}") from None


@dataclass
class _Resident:
    owner: weakref.ReferenceType
    base: KnowledgeBase | None
    dirty: bool = False
    # The graph's measured bytes (DESIGN 20.37): its evaluation's last sample
    # when it was captured, or a measurement when it was read back from disk.
    measured: int | None = None
    users: int = 0
    evicting: bool = False
    forgotten: bool = False
    lock: object = field(default_factory=threading.RLock)


class _Cache:
    def __init__(self, capacity):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('resident knowledge capacity must be a positive integer')
        self.capacity = capacity
        self.entries = OrderedDict()
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        from ..pipeline import collection
        collection.register_reclaimer(self)

    def reclaim(self):
        """Page out idle graphs, preserving dirty evidence and every pinned graph."""
        with self.changed:
            paths = tuple(self.entries)
        evicted = 0
        for path in paths:
            with self.changed:
                entry = self.entries.get(path)
                if entry is None or entry.users or entry.evicting:
                    continue
                entry.evicting = True
            self._evict(path, entry)
            evicted += 1
        return evicted

    def _pin(self, graph):
        """Reserve residency before loading; only this graph's users share its lock."""
        key = graph.path
        while True:
            victim = None
            with self.changed:
                entry = self.entries.get(key)
                if entry is not None:
                    if not entry.evicting:
                        entry.users += 1
                        self.entries.move_to_end(key)
                        return entry
                elif len(self.entries) < self.capacity:
                    entry = _Resident(weakref.ref(graph.store), None, users=1)
                    self.entries[key] = entry
                    return entry
                else:
                    victim = next(((path, item) for path, item in self.entries.items()
                                   if not item.users and not item.evicting), None)
                    if victim is not None:
                        path, entry = victim
                        entry.evicting = True
                if victim is None:
                    self.changed.wait(.1)
            if victim is None:
                # An eviction may have removed the entry while we waited.
                # Drop our last reference after releasing the metadata lock.
                del entry
                continue
            # The slot stays reserved through dirty writeback. Readers of other
            # resident graphs and completed captures never wait for this I/O.
            self._evict(path, entry)
            del entry, victim

    def _evict(self, path, entry):
        try:
            owner = entry.owner()
            if entry.dirty and owner is not None:
                owner.write(path, entry.base)
        except BaseException:
            with self.changed:
                entry.evicting = False
                if entry.forgotten:
                    self.entries.pop(path, None)
                self.changed.notify_all()
            raise
        else:
            with self.changed:
                self.entries.pop(path)
                self.changed.notify_all()
        finally:
            if entry.forgotten:
                path.unlink(missing_ok=True)

    @contextmanager
    def borrow(self, graph):
        entry = self._pin(graph)
        try:
            with entry.lock:
                if entry.base is None:
                    started = time.monotonic()
                    base = graph.store.read(graph.path)
                    read_at = time.monotonic()
                    measured = _measured(base)
                    entry.base, entry.measured = base, measured
                    from ..pipeline import phase
                    phase.note('retained_graph_loaded', graph=graph.path.name,
                               read_seconds=read_at - started,
                               measure_seconds=time.monotonic() - read_at)
                yield entry
        finally:
            with self.changed:
                entry.users -= 1
                if not entry.users and (entry.base is None or entry.forgotten):
                    self.entries.pop(graph.path, None)
                self.changed.notify_all()
            if entry.forgotten:
                graph.path.unlink(missing_ok=True)

    def adopt(self, store, path, base, measured=None):
        """Keep a just-captured graph resident: no reload on its first read.

        Its snapshot is already on disk. If every slot is busy or dirty, leave
        it paged instead of delaying a finishing function behind an evidence
        read. A later read loads it normally, within the same residency bound.
        """
        if measured is None:
            measured = _measured(base)
        discarded = None
        with self.changed:
            if path in self.entries:
                self.entries.move_to_end(path)
                return True
            if len(self.entries) >= self.capacity:
                victim = next(((key, entry) for key, entry in self.entries.items()
                               if not entry.users and not entry.evicting and not entry.dirty), None)
                if victim is None:
                    return False
                old, discarded = victim
                del self.entries[old]
            self.entries[path] = _Resident(weakref.ref(store), base, measured=measured)
            self.changed.notify_all()
        # Releasing a large graph can itself take time; never do it while
        # holding the cache metadata lock.
        del discarded
        return True

    def summary(self):
        """The resident graphs: how many, their facts and their measured bytes.

        Loading and evicting entries still occupy a slot; their I/O holds no
        metadata lock. Memory samples retain their nonblocking fallback.
        """
        if not self.lock.acquire(timeout=0.05):
            return dict(getattr(self, '_last_summary', None) or dict(graphs=None, capacity=self.capacity),
                        stale=True)
        try:
            entries = list(self.entries.values())
        finally:
            self.lock.release()
        facts = sum(int(getattr(entry.base, 'fact_count', 0) or 0) for entry in entries)
        held = sum(int(entry.measured or 0) for entry in entries)
        self._last_summary = dict(graphs=len(entries), capacity=self.capacity, facts=facts, bytes=held,
                                  unmeasured=sum(1 for entry in entries if entry.measured is None),
                                  loading=sum(entry.base is None for entry in entries),
                                  pinned=sum(bool(entry.users) for entry in entries))
        return dict(self._last_summary)

    def forget(self, path):
        # The last view of this exact graph was released. No result can read
        # it again, so neither its snapshot nor its resident copy is needed.
        with self.changed:
            entry = self.entries.get(path)
            if entry is not None and (entry.users or entry.evicting):
                entry.forgotten = True
                return
            removed = self.entries.pop(path, None)
            self.changed.notify_all()
        path.unlink(missing_ok=True)
        del removed


_CACHE = None
_CACHE_LOCK = threading.Lock()


def _shared_cache():
    global _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            _CACHE = _Cache(get_limit('pipeline.knowledge_resident_functions'))
        return _CACHE


def _measured(base):
    """A resident graph's bytes, measured as an evaluation's are (``pipeline.memory``); None if unreadable."""
    try:
        from ..pipeline.memory import measure_knowledge
        return int(measure_knowledge(base)['bytes'])
    except Exception:  # noqa: BLE001 - an accounting line never fails a read
        return None


def resident_summary():
    """What the process's resident graphs hold (DESIGN 20.37): count, facts, measured bytes."""
    from ..pipeline.memory import gib
    with _CACHE_LOCK:
        cache = _CACHE
    if cache is None:
        return dict(graphs=0, capacity=get_limit('pipeline.knowledge_resident_functions'), facts=0, bytes=0,
                    held=gib(0), unmeasured=0)
    found = cache.summary()
    found['held'] = gib(found.get('bytes'))
    return found


_FORMAT = 'rlcrafter.retained.v2'
_CHUNK = 65536


def _dump(base, stream):
    # Each fact is stored once as plain values. Both lookup indexes and the
    # FactRef objects are reconstructible; witness state and unknown metadata
    # are not. Preserve those verbatim, including shared parent tuples.
    started = time.monotonic()
    state = base.__getstate__()
    state.pop('_facts')
    relations = tuple(state.pop('_relations'))
    pickle.dump((_FORMAT, state, relations), stream, protocol=5)
    header_at = time.monotonic()
    references = iter(base._facts.values())
    while chunk := tuple(islice(references, _CHUNK)):
        pickle.dump(tuple((r.identifier, r.relation, r.values) for r in chunk), stream, protocol=5)
    pickle.dump(None, stream, protocol=5)
    return dict(header_seconds=header_at - started, facts_seconds=time.monotonic() - header_at)


def _load(stream):
    from ..pipeline.parallel import gc_paused
    header = _Unpickler(stream).load()
    if type(header) is KnowledgeBase:  # Existing process-local snapshots.
        return header
    if not isinstance(header, tuple) or len(header) != 3 or header[0] != _FORMAT:
        raise EngineError('retained function evidence is not a knowledge base')
    _, state, relations = header
    base = KnowledgeBase.__new__(KnowledgeBase)
    base.__setstate__(state)
    base._relations = {name: {} for name in relations}
    base._facts = {}
    with gc_paused():
        while (chunk := _Unpickler(stream).load()) is not None:
            for identifier, relation, values in chunk:
                reference = FactRef(identifier, relation, values)
                base._facts[identifier] = reference
                base._relations[relation][base._row_key(values)] = reference
    if len(base._facts) != base.fact_count or stream.read(1):
        raise EngineError('retained function evidence has an invalid fact count or trailing data')
    return base


class KnowledgeStore:
    """Private snapshots live exactly as long as their retained graph views."""

    def __init__(self, *, cache=None):
        self.directory = tempfile.TemporaryDirectory(prefix='rlcrafter-knowledge-')
        self.cache = _shared_cache() if cache is None else cache
        self.timings = {}
        self.serial = 0
        self._metadata_lock = threading.Lock()

    def write(self, path, base):
        temporary = path.with_suffix('.pending')
        started = time.monotonic()
        cpu_started = time.thread_time()
        try:
            # A private snapshot of this process (or a link the evaluator made
            # for it): written whole and replaced atomically, never hashed or
            # verified (Chang, 2026-10-31: no integrity hashing unless necessary).
            with temporary.open('wb') as stream:
                writing = time.monotonic()
                encoding = _dump(base, stream)
                stream_write_seconds = time.monotonic() - writing
                flushing = time.monotonic()
                stream.flush()
                flush_seconds = time.monotonic() - flushing
            committing = time.monotonic()
            os.replace(temporary, path)
            commit_seconds = time.monotonic() - committing
            with self._metadata_lock:
                self.timings[path] = dict(write_seconds=time.monotonic() - started,
                                          write_cpu_seconds=time.thread_time() - cpu_started,
                                          stream_write_seconds=stream_write_seconds,
                                          stream_flush_seconds=flush_seconds,
                                          commit_seconds=commit_seconds,
                                          bytes=path.stat().st_size,
                                          format=_FORMAT, **encoding)
        except (OSError, pickle.PickleError, TypeError) as error:
            temporary.unlink(missing_ok=True)
            raise EngineError(f'cannot retain completed function evidence: {error}') from error

    def read(self, path):
        try:
            with path.open('rb') as stream:
                base = _load(stream)
            if type(base) is not KnowledgeBase:
                raise EngineError('retained function evidence is not a knowledge base')
            return base
        except (OSError, pickle.PickleError, EOFError, KeyError, TypeError, ValueError) as error:
            raise EngineError(f'cannot read retained function evidence: {error}') from error

    def capture(self, base, measured=None, evidence=()):
        """Retain a completed graph; ``evidence`` names the rows its reports will resolve to fact ids."""
        if type(base) is not KnowledgeBase:
            raise EngineError('only completed native knowledge bases can be retained')
        # The graph is complete and still owned by its evaluator. Reserve a
        # unique path briefly; serializing a new, unpublished graph does not
        # need the global lock protecting resident graphs and dirty eviction.
        with self._metadata_lock:
            path = Path(self.directory.name) / f'{self.serial}.pickle'
            self.serial += 1
        started = time.monotonic()
        self.write(path, base)
        # The completed graph is already in memory and on disk: keep it resident
        # (Chang, 2026-10-10: keep a round's whole-ELF graphs in memory), so a
        # reading tool never reloads the snapshot of the graph it just measured.
        adopting = time.monotonic()
        resident = self.cache.adopt(self, path, base, measured)
        adopted = time.monotonic()
        retained = RetainedKnowledge(self, path, base, evidence)
        retained.capture_timing = dict(self.timings[path], adopt_seconds=adopted - adopting,
                                       adopted_resident=resident,
                                       metadata_seconds=time.monotonic() - adopted,
                                       seconds=time.monotonic() - started)
        return retained


class RetainedKnowledge:
    """The same knowledge API, with exact evidence loaded only when needed.

    Finishing an evaluation reads no paged graph (DESIGN 20.58). The oracle's
    findings, added after the graph was captured, are queued here and land in
    order the next time anything reads the graph; the ids of queued rows, and of
    the evidence rows the evaluation's reports resolve (``evidence``, looked up
    while the graph was still in memory), are answered without it. Everything
    else reads the graph, reloading it if it was paged out.
    """

    _READS = frozenset({'reference', 'references', 'derivations',
                       'trace', 'snapshot', 'to_json', 'uuid_origin'})
    _WRITES = frozenset({'add_many'})

    def __init__(self, store, path, base, evidence=()):
        self.store, self.path = store, path
        self._queue_lock = threading.RLock()
        self._queued = []        # (relation, values, provenance), in the order added
        self._queued_ids = {}    # fact id -> relation, one entry per distinct queued row
        self._queued_arities = {}
        # The answer of base.identifier for each evidence row: its id when the graph holds it.
        self._answers = {}
        for relation, values in evidence:
            try:
                values = tuple(values)
                self._answers[fact_id(relation, values)] = base.identifier(relation, values) is not None
            except (TypeError, ValueError):
                continue
        self._metadata(base)
        weakref.finalize(self, store.cache.forget, path)

    def _metadata(self, base):
        relations = base.relations()
        # Tiny relations used by reports need no graph reload. This is a cache
        # only: larger relations still return their complete exact rows.
        small = {}
        remaining = 2048
        for name, _arity, count in relations:
            if count <= min(128, remaining):
                small[name] = base.rows(name)
                remaining -= count
        with self._queue_lock:
            self._fact_count = base.fact_count
            self.max_facts = base.max_facts
            self.max_derivations = base.max_derivations
            self._relations = relations
            self._arities = {name: arity for name, arity, _count in relations}
            self._small = small

    @property
    def fact_count(self):
        # A queued row counts as a new fact until it lands; then the graph's own count.
        with self._queue_lock:
            return self._fact_count + len(self._queued_ids)

    def relations(self):
        with self._queue_lock:
            queued = list(self._queued_ids.values())
            arities = dict(self._queued_arities)
            relations = self._relations
        if not queued:
            return relations
        merged = {name: [arity, count] for name, arity, count in relations}
        for name in queued:
            merged.setdefault(name, [arities[name], 0])[1] += 1
        return tuple((name, arity, count) for name, (arity, count) in sorted(merged.items()))

    def rows(self, relation):
        # Immutable cached rows need neither residency nor GC admission. The
        # local lock keeps queued/landing evidence and metadata consistent.
        with self._queue_lock:
            if not any(queued[0] == relation for queued in self._queued):
                if relation in self._small:
                    return self._small[relation]
                if relation not in self._arities:
                    return ()
        return self._through_graph('rows', relation)

    def add(self, relation, *values, provenance=None):
        """Queue one row added after evaluation; it lands at the graph's next read.

        Checked as the graph checks it: hashable values, the relation's arity, and
        every parent its witness cites, which must be a row queued before it. A row
        citing anything else lands through the graph now, as does one that could
        reach the base's fact ceiling (queued rows count as new until they land).
        """
        values = tuple(values)
        try:
            hash(values)
        except TypeError as error:
            raise EngineError(f"facts must contain hashable scalar values: {values!r}") from error
        parents = getattr(provenance, 'parents', ()) or ()
        with self._queue_lock:
            queueable = ((not self.max_facts or self.fact_count < self.max_facts)
                         and all(parent in self._queued_ids for parent in parents))
            if queueable:
                arity = self._arities.get(relation, self._queued_arities.get(relation, len(values)))
                if arity != len(values):
                    raise EngineError(f"relation {relation!r} has inferred arity {arity}, not {len(values)}")
                identifier = fact_id(relation, values)
                new = identifier not in self._queued_ids
                self._queued.append((relation, values, provenance))
                self._queued_ids.setdefault(identifier, relation)
                self._queued_arities.setdefault(relation, len(values))
                return new
        return self._through_graph('add', relation, *values, provenance=provenance)

    def identifier(self, relation, values):
        values = tuple(values)
        identifier = fact_id(relation, values)
        with self._queue_lock:
            if identifier in self._queued_ids:
                return identifier
            held = self._answers.get(identifier)
            if held is not None:
                return identifier if held else None
        return self._through_graph('identifier', relation, values)

    def _land(self, entry):
        """Land the queued rows in the resident graph, in the order they were added."""
        with self._queue_lock:
            queued, self._queued = self._queued, []
            landed, self._queued_ids = self._queued_ids, {}
            self._queued_arities = {}
        if not queued:
            return
        entry.dirty = True
        try:
            for index, (relation, values, provenance) in enumerate(queued):
                try:
                    entry.base.add(relation, *values, provenance=provenance)
                except BaseException:
                    # The graph refuses this row by name; the rows after it stay queued.
                    with self._queue_lock:
                        self._queued[:0] = queued[index + 1:]
                        for later, later_values, _ in queued[index + 1:]:
                            self._queued_ids.setdefault(fact_id(later, later_values), later)
                            self._queued_arities.setdefault(later, len(later_values))
                    raise
            self._answers.update(dict.fromkeys(landed, True))
        finally:
            self._metadata(entry.base)

    def _through_graph(self, name, *args, **kwargs):
        from ..pipeline.collection import protected
        with protected(), self.store.cache.borrow(self) as entry, self._queue_lock:
            self._land(entry)
            if name == 'add' or name in self._WRITES:
                # KnowledgeBase can land evidence before refusing a bad
                # parent. Keep that same state even on an exceptional exit.
                entry.dirty = True
                self._answers = {} if name != 'add' else self._answers
                try:
                    found = getattr(entry.base, name)(*args, **kwargs)
                    if name == 'add':
                        self._answers[fact_id(args[0], tuple(args[1:]))] = True
                    return found
                finally:
                    self._metadata(entry.base)
            return getattr(entry.base, name)(*args, **kwargs)

    def __getattr__(self, name):
        if name not in self._READS | self._WRITES:
            raise AttributeError(name)

        def call(*args, **kwargs):
            return self._through_graph(name, *args, **kwargs)
        return call
