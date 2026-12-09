"""Evaluation results across the evaluator process boundary (DESIGN 20.107).

The evaluator process (``workspace/evaluator.py``) runs every function program
and every oracle reading; the learner process keeps the controllers, their
tools and the state those tools read.  Requests and results are pickled
between these two processes of one runtime over a private socket.  Two kinds of
object do not cross as themselves:

* A completed function graph (``RetainedKnowledge``) leaves the evaluator as a
  descriptor: a hard link of its snapshot into the learner process's import
  directory (the same filesystem) and the view's metadata -- relations, small
  cached rows, evidence answers and queued rows.  The learner process rebuilds
  the view on its own store; a read loads the linked snapshot exactly as a
  local view reloads a paged graph (no digest: the link is the same inode).  Each process unlinks only its own name: a later dirty writeback
  replaces that process's file and never the other's.  A graph referenced more
  than once in one value (a run's ``knowledge`` and its result's) crosses once
  and arrives as one view, as pickle memoizes any reduced object.
* An oracle request carries no graph (``drop``): judging reads emitted levels,
  targets and IR artifacts, never a knowledge base.

An exception whose own state cannot be pickled, or cannot be rebuilt by the
receiver, crosses as ``RemoteError``, naming its type and message.

Graphs are handled by ``reducer_override``, which pickle consults for class
instances only, never for the scalars, strings and containers that make up most
of a result; ``persistent_id`` would be called for every one of those.
"""
from __future__ import annotations

from contextvars import ContextVar
import io
import os
from pathlib import Path
import pickle
import threading
from types import MappingProxyType, SimpleNamespace
import uuid
import weakref

from ..engine.engine import KnowledgeBase
from ..engine.retained import KnowledgeStore, RetainedKnowledge, _shared_cache


class RemoteError(RuntimeError):
    """An exception raised in the evaluator process whose own state could not cross."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind, self.message = kind, message

    def __reduce__(self):
        return (RemoteError, (self.kind, self.message))


def export_view(view: RetainedKnowledge, directory: Path, links: list) -> dict:
    """One retained graph as a descriptor whose snapshot is linked into ``directory``."""

    store, path = view.store, view.path
    cache = store.cache
    with cache.changed:
        entry = cache.entries.get(path)
    if entry is not None and entry.dirty and entry.base is not None:
        # The resident graph changed after its snapshot was written: write it
        # back first, so the link names the content the view answers with.
        with entry.lock:
            if entry.dirty and entry.base is not None:
                store.write(path, entry.base)
                entry.dirty = False
    link = Path(directory) / f"{uuid.uuid4().hex}.pickle"
    os.link(path, link)
    links.append(link)
    with view._queue_lock:
        return dict(link=str(link), fact_count=view._fact_count,
                    max_facts=view.max_facts, max_derivations=view.max_derivations,
                    relations=tuple(view._relations), arities=dict(view._arities),
                    small=dict(view._small), answers=dict(view._answers),
                    queued=list(view._queued), queued_ids=dict(view._queued_ids),
                    queued_arities=dict(view._queued_arities),
                    capture_timing=getattr(view, "capture_timing", None))


def _forget(store, path: Path) -> None:
    store.cache.forget(path)


class Imports:
    """The learner process's views of graphs the evaluator retained, under one directory."""

    def __init__(self, directory: str | os.PathLike[str]):
        self.directory = Path(directory)
        store = KnowledgeStore.__new__(KnowledgeStore)
        # No private directory of its own: every snapshot here is a link the
        # evaluator made into this process's import directory.
        store.directory = SimpleNamespace(name=str(self.directory))
        store.cache = _shared_cache()
        store.timings, store.serial = {}, 0
        store._metadata_lock = threading.Lock()
        self.store = store

    def view(self, descriptor: dict) -> RetainedKnowledge:
        path = Path(descriptor["link"])
        if path.parent != self.directory:
            raise pickle.UnpicklingError(f"a retained graph arrived outside the import directory: {path}")
        store = self.store
        view = RetainedKnowledge.__new__(RetainedKnowledge)
        view.store, view.path = store, path
        view._queue_lock = threading.RLock()
        view._queued = list(descriptor["queued"])
        view._queued_ids = dict(descriptor["queued_ids"])
        view._queued_arities = dict(descriptor["queued_arities"])
        view._answers = dict(descriptor["answers"])
        view._fact_count = descriptor["fact_count"]
        view.max_facts = descriptor["max_facts"]
        view.max_derivations = descriptor["max_derivations"]
        view._relations = tuple(descriptor["relations"])
        view._arities = dict(descriptor["arities"])
        view._small = dict(descriptor["small"])
        if descriptor.get("capture_timing") is not None:
            view.capture_timing = dict(descriptor["capture_timing"])
        weakref.finalize(view, _forget, store, path)
        return view


# The importer of the value being unpickled now, for ``_import_view``.
_IMPORTING: ContextVar[Imports | None] = ContextVar("rlcrafter_handoff_imports", default=None)
_NO_IMPORTER = object()


def _import_view(descriptor: dict) -> RetainedKnowledge:
    """A graph's descriptor, unpickled: the receiver's view of the linked snapshot."""
    imports = _IMPORTING.get()
    if imports is None:
        raise pickle.UnpicklingError("a retained graph arrived where none is accepted")
    return imports.view(descriptor)


def _dropped() -> None:
    """A graph a request does not carry."""
    return None


def _mapping_proxy(value: dict) -> MappingProxyType:
    return MappingProxyType(value)


class _Pickler(pickle.Pickler):
    def __init__(self, stream, *, directory, store, drop, convert_errors, links):
        super().__init__(stream, protocol=pickle.HIGHEST_PROTOCOL)
        self.directory, self.store, self.drop = directory, store, drop
        self.convert_errors, self.links = convert_errors, links

    def reducer_override(self, obj):
        if isinstance(obj, RetainedKnowledge):
            if self.drop:
                return (_dropped, ())
            return (_import_view, (export_view(obj, self.directory, self.links),))
        if type(obj) is KnowledgeBase:
            if self.drop:
                return (_dropped, ())
            # A raw completed graph: retain it like any finished program, then export the view.
            view = self.store().capture(obj)
            return (_import_view, (export_view(view, self.directory, self.links),))
        if type(obj) is MappingProxyType:
            # Read-only views (a result's offsets) cross as the same read-only view of a copy.
            return (_mapping_proxy, (dict(obj),))
        if self.convert_errors and isinstance(obj, BaseException) and type(obj) is not RemoteError:
            return (RemoteError, (type(obj).__name__, str(obj)))
        return NotImplemented


_STORE_LOCK = threading.Lock()
_STORE = None


def _raw_store() -> KnowledgeStore:
    """The store that retains raw graphs found while exporting (evaluator side)."""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = KnowledgeStore()
        return _STORE


def dumps(value, *, directory: str | os.PathLike[str] | None = None, drop: bool = False) -> bytes:
    """Pickle ``value``; graphs become linked descriptors under ``directory``, or nothing when ``drop``."""

    if not drop and directory is None:
        raise ValueError("exporting retained graphs needs the importer's directory")
    for convert_errors in (False, True):
        links: list[Path] = []
        stream = io.BytesIO()
        try:
            _Pickler(stream, directory=None if directory is None else Path(directory), store=_raw_store,
                     drop=drop, convert_errors=convert_errors, links=links).dump(value)
            return stream.getvalue()
        except (pickle.PicklingError, TypeError, AttributeError, RecursionError):
            for link in links:
                link.unlink(missing_ok=True)
            if convert_errors:
                raise
    raise AssertionError("unreachable")


def dumps_error(error: BaseException) -> bytes:
    """Pickle an exception so that the receiver can rebuild it; one it could not becomes ``RemoteError``.

    Pickling succeeds for any exception whose state pickles, but rebuilding it
    calls its class with ``args``, which a constructor of another shape refuses;
    the receiver would then fail while reading the answer instead of seeing the
    error by name.  So the round trip is tried here, where the original is still
    in hand.
    """

    try:
        data = dumps(error, drop=True)
        rebuilt = loads(data)
        if not isinstance(rebuilt, BaseException):
            raise TypeError(f"rebuilt as {type(rebuilt).__name__}")
        return data
    except Exception:  # noqa: BLE001 - whatever failed, the receiver gets the error by name
        return dumps(RemoteError(type(error).__name__, str(error)), drop=True)


def loads(data: bytes, *, imports: Imports | None = None):
    """Unpickle a value from the other process; graphs become views in ``imports``."""

    token = _IMPORTING.set(imports)
    try:
        return pickle.loads(data)
    finally:
        _IMPORTING.reset(token)


__all__ = ["Imports", "RemoteError", "dumps", "dumps_error", "export_view", "loads"]
