"""Frozen training labels, each a separate function input (DESIGN 20.68).

A learning round presents one cumulative batch of the fixed shuffle at O0-O3
(DESIGN 20.147). The binary/program/cohort/function schedule helpers below are
deprecated historical inspection code; TrainingSet and the learning entry points
admit only the current batch inventory. Each label loads its function body and
selected binary context. Its facts, Datalog program, learned
Python execution, solve and Rust output are independent of the other labels.
Prepared artifacts name the original ELF and their function entry; internal
cache identities are computed from actual input content.

ElfInput is the historical public type name; it contains one body and one
label. Batch is a presentation container with no combined fact base.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
import hashlib
import json
import os
from pathlib import Path
import random
import re
import threading
from types import MappingProxyType
from typing import Iterable, Mapping

from .facts import AssemblyError, AssemblyFact, AssemblyModule

LEVELS = ("o0", "o1", "o2", "o3")
_NAME = re.compile(r"[A-Za-z0-9_.$-]+")


def label(function: str, level: str) -> str:
    """The name a binary answers to: its source function at one optimization level."""

    return f"{function}_{level}"


def read_training_set(path: str | Path) -> dict:
    """The frozen training set at ``path``, its rows checked for shape."""

    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise AssemblyError(f"{path}: cannot read the frozen training set: {error}") from error
    if not isinstance(document, dict) or document.get("split") != "train" or document.get("frontend") != "asm":
        raise AssemblyError(f"{path}: expected a frozen assembly training set (split 'train', frontend 'asm')")
    rows = document.get("objects")
    if not isinstance(rows, list) or not rows:
        raise AssemblyError(f"{path}: a frozen training set lists its binaries")
    seen: set[tuple[str, str]] = set()
    levels_of: dict[str, set[str]] = {}
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row.get(key)
                                                for key in ("name", "level", "module")):
            raise AssemblyError(f"{path}: every input names its function, level and module")
        if not _NAME.fullmatch(row["name"]) or not _NAME.fullmatch(row["level"]) or "_" in row["level"]:
            raise AssemblyError(f"{path}: binary names and levels must be plain identifiers")
        key = (row["name"], row["level"])
        if key in seen:
            raise AssemblyError(f"{path}: {label(*key)} is listed twice")
        seen.add(key)
        levels_of.setdefault(row["name"], set()).add(row["level"])
    # Optimized generic instances can appear or disappear at individual levels.
    # The preparation receipt retains those absences; never invent an entry
    # or discard the instance merely to make every group rectangular.
    return document


def is_training_set(path: str | Path) -> bool:
    path = Path(path)
    if path.suffix != ".json" or not path.is_file():
        return False
    try:
        read_training_set(path)
    except AssemblyError:
        return False
    return True


def module_path(training: str | Path, row: Mapping[str, object]) -> Path:
    """A row's fact file: a relative path is relative to the training set's directory."""

    path = Path(str(row["module"]))
    if not path.is_absolute():
        path = Path(training).parent / path
    return path.resolve()


def binary_schedule(training: str | Path, labels: Iterable[str] | None = None) -> list[dict]:
    """Partition every prepared target into complete, hash-bound ELF rounds.

    An optional label order preserves an existing cohort's ordering. It must
    cover the frozen set exactly; grouping never drops aliases or absent-level
    metadata, and never combines different files or optimization variants.
    """
    rows = read_training_set(training)["objects"]
    by_label = {label(row["name"], row["level"]): row for row in rows}
    ordered = list(labels) if labels is not None else list(by_label)
    if len(ordered) != len(set(ordered)) or set(ordered) != set(by_label):
        raise AssemblyError("binary schedule must cover every frozen target label exactly once")
    groups: dict[str, dict] = {}
    for name in ordered:
        row = by_label[name]
        path = str(module_path(training, row))
        group = groups.setdefault(path, {"module": path,
                                         "level": row["level"], "targets": []})
        if group["level"] != row["level"]:
            raise AssemblyError(f"inconsistent identity for scheduled binary {path}")
        group["targets"].append(name)
    return list(groups.values())


def validate_binary_round(training: str | Path, selected: Mapping[str, object]) -> tuple[str, ...]:
    """Refuse incomplete or mixed-binary rounds before starting a learner."""
    targets = selected.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(n, str) for n in targets):
        raise AssemblyError("a binary round needs its complete target-label list")
    expected = next((g for g in binary_schedule(training) if g["module"] == selected.get("module")), None)
    if (expected is None
            or selected.get("level") != expected["level"]
            or len(targets) != len(set(targets)) or set(targets) != set(expected["targets"])):
        raise AssemblyError("scheduled round must contain all and only the targets of one frozen ELF")
    return tuple(targets)


def validate_binary_schedule(training: str | Path, schedule: object) -> None:
    """Require a complete partition, including rounds that have not run yet."""
    if not isinstance(schedule, list) or not schedule or not all(isinstance(g, dict) for g in schedule):
        raise AssemblyError("a binary schedule needs complete ELF round records")
    expected = {g["module"]: g for g in binary_schedule(training)}
    modules = [g.get("module") for g in schedule]
    if any(not isinstance(p, str) for p in modules) or len(set(modules)) != len(modules) or set(modules) != set(expected):
        raise AssemblyError("binary schedule must include every frozen ELF exactly once")
    for group in schedule:
        reference = expected[group["module"]]
        targets = group.get("targets")
        if (not isinstance(targets, list) or not all(isinstance(t, str) for t in targets)
                or len(targets) != len(set(targets)) or set(targets) != set(reference["targets"])
                or group.get("level") != reference["level"]):
            raise AssemblyError("scheduled round must contain all and only the targets of one frozen ELF")


def program_schedule(training: str | Path, labels: Iterable[str] | None = None) -> list[dict]:
    """Present one prepared source program across all its optimization ELFs.

    Program identity is explicit preparation metadata, never inferred from a
    function spelling or a path prefix. Each variant remains an independent
    hash-bound ELF, read whole as one program; its targets are labels bound by entry.
    """
    rows = read_training_set(training)["objects"]
    by_label = {label(row["name"], row["level"]): row for row in rows}
    if any(not isinstance(row.get("program"), str) or not row["program"] for row in rows):
        raise AssemblyError("program presentation requires an explicit program identity on every prepared target")
    groups: dict[str, dict] = {}
    for variant in binary_schedule(training, labels):
        owners = {by_label[name]["program"] for name in variant["targets"]}
        if len(owners) != 1:
            raise AssemblyError("a prepared ELF cannot belong to multiple source programs")
        owner = owners.pop()
        group = groups.setdefault(owner, dict(program=owner, variants=[], targets=[]))
        if any(v["level"] == variant["level"] for v in group["variants"]):
            raise AssemblyError("a program must identify exactly one ELF per optimization level")
        group["variants"].append(variant)
        group["targets"].extend(variant["targets"])
    return list(groups.values())


def validate_program_round(training: str | Path, selected: Mapping[str, object]) -> tuple[str, ...]:
    """Refuse omitted variants, targets, aliases, or changed ELF identities."""
    expected = next((g for g in program_schedule(training) if g["program"] == selected.get("program")), None)
    targets, variants = selected.get("targets"), selected.get("variants")
    if (expected is None or not isinstance(targets, list) or not all(isinstance(t, str) for t in targets)
            or len(targets) != len(set(targets)) or set(targets) != set(expected["targets"])
            or not isinstance(variants, list) or not all(isinstance(v, dict) for v in variants)):
        raise AssemblyError("a program round must contain every prepared target at every listed optimization level")
    modules = [v.get("module") for v in variants]
    if (any(not isinstance(m, str) for m in modules) or len(set(modules)) != len(modules)
            or set(modules) != {v["module"] for v in expected["variants"]}):
        raise AssemblyError("a program round must contain all and only its prepared optimization ELFs")
    for variant in variants:
        validate_binary_round(training, variant)
    return tuple(targets)


def validate_program_schedule(training: str | Path, schedule: object) -> None:
    """Require exactly one complete presentation of each prepared program."""
    expected = {g["program"] for g in program_schedule(training)}
    if not isinstance(schedule, list) or not schedule or not all(isinstance(g, dict) for g in schedule):
        raise AssemblyError("a program schedule needs complete program round records")
    names = [g.get("program") for g in schedule]
    if any(not isinstance(n, str) for n in names) or len(names) != len(set(names)) or set(names) != expected:
        raise AssemblyError("program schedule must include every frozen program exactly once")
    for group in schedule:
        validate_program_round(training, group)


def cohort_name(training: str | Path) -> str:
    """The prepared cohort's own name, declared by preparation; never inferred."""

    document = read_training_set(training)
    name = document.get("cohort")
    if document.get("presentation") != "cohort" or not isinstance(name, str) or not name:
        raise AssemblyError("cohort presentation requires a training set prepared with presentation: cohort")
    return name


def cohort_schedule(training: str | Path, labels: Iterable[str] | None = None) -> list[dict]:
    """Present every prepared program of the cohort in ONE round (Chang, 2026-10-16).

    The round is the union of the complete program presentations: each program
    keeps exactly one ELF per optimization level, each ELF stays one whole-binary
    input and ELFs never share facts. Only the round boundary changes.
    """

    programs = program_schedule(training, labels)
    return [dict(cohort=cohort_name(training), programs=programs,
                 variants=[v for g in programs for v in g["variants"]],
                 targets=[t for g in programs for t in g["targets"]])]


def validate_cohort_round(training: str | Path, selected: Mapping[str, object]) -> tuple[str, ...]:
    """Refuse a cohort round that omits or adds a program, ELF or target."""

    expected = cohort_schedule(training)[0]
    programs = selected.get("programs")
    if (selected.get("cohort") != expected["cohort"] or not isinstance(programs, list)
            or not all(isinstance(p, dict) for p in programs)):
        raise AssemblyError("a cohort round names its prepared cohort and lists its program presentations")
    names = [p.get("program") for p in programs]
    if len(names) != len(set(names)) or set(names) != {p["program"] for p in expected["programs"]}:
        raise AssemblyError("a cohort round must present every prepared program exactly once")
    targets: list[str] = []
    for program in programs:
        targets.extend(validate_program_round(training, program))
    if (selected.get("targets") != targets
            or [v.get("module") for v in selected.get("variants") or ()] != [v["module"] for p in programs for v in p["variants"]]):
        raise AssemblyError("a cohort round's targets and variants must be exactly its programs' presentations")
    return tuple(targets)


def validate_cohort_schedule(training: str | Path, schedule: object) -> None:
    """A cohort schedule is exactly one complete cohort round."""

    if not isinstance(schedule, list) or len(schedule) != 1 or not isinstance(schedule[0], dict):
        raise AssemblyError("a cohort schedule holds exactly one round: every prepared program together")
    validate_cohort_round(training, schedule[0])


def function_schedule(training: str | Path) -> list[dict]:
    """A complete deterministic O3 inventory, with one target per episode."""
    document = read_training_set(training)
    if (document.get('presentation') != 'function'
            or document.get('input_protocol') != 'rlcrafter.function-input.v1'):
        raise AssemblyError('function episodes require a prepared demand-input inventory')
    rows = document['objects']
    if not rows or any(row.get('level') != 'o3' for row in rows):
        raise AssemblyError('function episodes admit O3 inputs only')
    result = []
    for row in sorted(rows, key=lambda r: label(r['name'], r['level'])):
        if type(row.get('entry')) is not int or type(row.get('end')) is not int or not 0 <= row['entry'] < row['end']:
            raise AssemblyError('each function episode requires its frozen start and exclusive end')
        result.append(dict(function=label(row['name'], row['level']), level='o3',
                           module=str(module_path(training, row)), entry=row['entry'], end=row['end'],
                           targets=[label(row['name'], row['level'])]))
    if len({r['function'] for r in result}) != len(result):
        raise AssemblyError('duplicate function in O3 inventory')
    return result


def validate_function_round(training, selected):
    expected = next((row for row in function_schedule(training) if row['function'] == selected.get('function')), None)
    if expected is None or selected != expected:
        raise AssemblyError('function episode must name exactly one complete prepared O3 target')
    return tuple(expected['targets'])


def validate_function_schedule(training, schedule):
    expected = function_schedule(training)
    if not isinstance(schedule, list) or schedule != expected:
        raise AssemblyError('function schedule must retain the complete ordered O3 inventory')


BATCH_PRESENTATION = "batch"


def _level_index(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else len(LEVELS)


def batch_order(training: str | Path) -> list[dict]:
    """The frozen order of a batch inventory's source functions: one fixed shuffle (DESIGN 20.140).

    Chang, 2026-11-03: "Do not fix data by batch ..., just shuffle them in a fixed way (so even we
    reboot, when batch size same, train data is same)". The order is
    ``random.Random(shuffle_seed).shuffle`` of the sorted source-function names, the seed recorded
    by preparation in ``train.json``; every function is prepared at every listed optimization
    level. Batches are consecutive slices of this order taken at runtime (``batch_round``) with
    ``learning.batch_functions``; no batch is stored.
    """
    document = read_training_set(training)
    if (document.get("presentation") != BATCH_PRESENTATION
            or document.get("input_protocol") != "rlcrafter.function-input.v1"):
        raise AssemblyError("batch episodes require a prepared batch inventory of demand function inputs")
    seed = document.get("shuffle_seed")
    if type(seed) is not int:
        raise AssemblyError("a batch inventory records its integer shuffle_seed")
    levels = document.get("optimization_levels")
    if levels != ['o0', 'o1', 'o2', 'o3']:
        raise AssemblyError("batch learning requires every optimization level in order: o0, o1, o2, o3")
    levels = sorted(levels, key=_level_index)
    functions: dict[str, dict[str, dict]] = {}
    for row in document["objects"]:
        if type(row.get("entry")) is not int or type(row.get("end")) is not int or not 0 <= row["entry"] < row["end"]:
            raise AssemblyError(f"{label(row['name'], row['level'])}: each input requires its frozen start and exclusive end")
        if row["level"] not in levels:
            raise AssemblyError(f"{label(row['name'], row['level'])}: level outside the inventory's optimization levels")
        functions.setdefault(row["name"], {})[row["level"]] = row
    incomplete = sorted(name for name, found in functions.items() if set(found) != set(levels))
    if incomplete:
        raise AssemblyError("every function of a batch inventory is prepared at every listed level; incomplete: "
                            + ", ".join(incomplete[:4]))
    names = sorted(functions)
    random.Random(seed).shuffle(names)
    return [dict(function=name, targets=[label(name, level) for level in levels]) for name in names]


def batch_schedule(training: str | Path) -> list[dict]:
    """What a runtime's ``RUN.json`` records: the shuffled order, one entry per source function."""
    return batch_order(training)


def validate_batch_schedule(training: str | Path, schedule: object) -> None:
    if not isinstance(schedule, list) or schedule != batch_order(training):
        raise AssemblyError("batch schedule must retain the complete shuffled order of the prepared inventory")


def batch_size(size: int | None = None) -> int:
    """Source functions per batch: ``learning.batch_functions`` unless given."""
    if size is None:
        from ..limits import get as get_limit
        size = get_limit("learning.batch_functions")
    if type(size) is not int or size < 1:
        raise AssemblyError("learning.batch_functions must be a positive integer")
    return size


def batch_count(order: list[dict], size: int) -> int:
    return -(-len(order) // size)


def batch_round(order: list[dict], size: int, position: int) -> dict:
    """Batch ``position + 1``: its new functions together with every earlier batch's, at every level.

    Chang, 2026-11-03: "when it finish function batch 1, move to 2, then learned 2's artifact
    should also work on function batch 1 and 2 (4 opt) at the same time". ``targets`` is the
    cumulative label list in presentation order: batch by batch, each function's levels O0-O3.
    """
    count = batch_count(order, size)
    if type(position) is not int or not 0 <= position < count:
        raise AssemblyError(f"batch {position + 1 if type(position) is int else position} is outside the {count} "
                            f"batch(es) of {len(order)} functions in batches of {size}")
    start, stop = position * size, min((position + 1) * size, len(order))
    cumulative = order[:stop]
    return dict(batch=position + 1, batches=count, batch_functions=size, functions_total=len(order),
                functions=[entry["function"] for entry in cumulative],
                new_functions=[entry["function"] for entry in order[start:stop]],
                earlier_functions=[entry["function"] for entry in order[:start]],
                targets=[target for entry in cumulative for target in entry["targets"]])


def inventory(training: str | Path) -> list[dict]:
    """Every label of the frozen inventory as a one-label episode, in presentation order.

    Regression checks and inventory evaluations visit these; a batch inventory lists each
    function's levels in the shuffled order, an O3 function inventory its labels in label order.
    """
    document = read_training_set(training)
    if document.get("presentation") != BATCH_PRESENTATION:
        return function_schedule(training)
    order = batch_order(training)
    size = batch_size()
    rows = {label(row["name"], row["level"]): row for row in document["objects"]}
    result = []
    for index, entry in enumerate(order):
        for target in entry["targets"]:
            row = rows[target]
            result.append(dict(function=target, source_function=entry["function"], level=row["level"],
                               module=str(module_path(training, row)), entry=row["entry"], end=row["end"],
                               targets=[target], batch=index // size + 1))
    return result


@lru_cache(maxsize=16)
def _rows(path: str, size: int, mtime: int) -> dict[str, str]:
    return {label(row["name"], row["level"]): str(module_path(path, row))
            for row in read_training_set(path)["objects"]}


def training_rows(path: str | Path) -> dict[str, str] | None:
    """label -> that binary's own fact file, or None when ``path`` is not a frozen training set."""

    path = Path(path).resolve()
    if not is_training_set(path):
        return None
    stat = path.stat()
    return _rows(str(path), stat.st_size, stat.st_mtime_ns)


# What fixes the rows a read of an ELF produces, besides the ELF's own bytes and the entries.
_READER_FILES = ("reader/capstone_input.py", "reader/facts.py", "reader/machine.py", "reader/loader.py", "reader/elf.py")


@lru_cache(maxsize=1)
def reader_identity() -> str:
    """The reader's own identity: its cache format, its Capstone and its code.

    A read of an ELF is a pure function of these, the binary's bytes and the
    entries it is rooted at (none for the whole read), so a
    digest of them and of the ELF names the same rows a fact-by-fact digest
    names, at a cost that does not grow with the binary (dd O0: 22.3M rows).
    """

    import capstone
    from .capstone_input import CACHE_FORMAT

    digest = hashlib.sha256(f"{CACHE_FORMAT}\0capstone {capstone.__version__}\0".encode())
    package = Path(__file__).resolve().parent.parent
    for name in _READER_FILES:
        digest.update(name.encode() + b"\0" + (package / name).read_bytes() + b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class ElfInput(AssemblyModule):
    """One independently evaluated input and its label bindings.

    Each input contains one body and one label; combined ELF reads are refused.
    The function entry and read mode participate in every measurement key.
    """

    level: str = field(default="", kw_only=True)
    elf_sha256: str = field(default="", kw_only=True)
    facts_sha256: str = field(default="", kw_only=True)
    entries: Mapping[str, int] = field(default_factory=dict, kw_only=True)
    functions: Mapping[str, str] = field(default_factory=dict, kw_only=True)
    # The label's declared interface (contracts/declared.yaml), when one was prepared: trusted
    # rows beside the reader's facts, the document they came from and its sha256.
    declared: tuple = field(default=(), kw_only=True, repr=False, compare=False)
    declared_source: str = field(default="", kw_only=True, compare=False)
    declared_sha256: str = field(default="", kw_only=True)
    # Shared by every scope of this ELF (``replace`` carries the same dict):
    # what is computed once per ELF, never per evaluation (``fact_identifiers``).
    _memo: dict = field(default_factory=dict, kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Built only from a module the reader already validated (TrainingSet.load_elf):
        # every row was checked once at the read, and an ELF read whole is millions of
        # rows, so a scope must not walk them again.
        if not isinstance(self.facts, tuple) or not self.facts:
            raise AssemblyError("an ELF input holds the reader's facts")
        if not self.entries or list(self.entries) != list(self.functions):
            raise AssemblyError("an ELF input names its presented labels, each with an entry and a function")
        if any(type(entry) is not int or entry < 0 for entry in self.entries.values()):
            raise AssemblyError("a presented label's entry is a non-negative address")
        if not self.level or not re.fullmatch(r"[0-9a-f]{64}", self.elf_sha256):
            raise AssemblyError("an ELF input names its level and its ELF's sha256")
        if self.function_entry is None or (len(self.entries) != 1
                or tuple(self.entries.values()) != (self.function_entry,)
                or self.read_entries != (self.function_entry,) or self.unread_entries):
            raise AssemblyError("one function input has one label and one matching entry row")
        if self.read_entries:
            absent = sorted(entry for entry in set(self.entries.values()) if entry not in self.read_entries)
            if absent:
                raise AssemblyError("a presented label's entry is one of the capstone_entry rows its ELF was read "
                                    "from; " + ", ".join(f"{entry:#x}" for entry in absent[:4]) + " is none")
        object.__setattr__(self, "entries", MappingProxyType(dict(self.entries)))
        object.__setattr__(self, "functions", MappingProxyType(dict(self.functions)))

    def _read(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """The entries the read was rooted at, and those of them the sweep holds no instruction at.

        Computed once per ELF and shared by its scopes (``_memo``): the
        ``capstone_entry`` rows lead the reader's stream, the instruction rows
        are walked once for the entries' addresses.
        """

        with _MEMO_LOCK:
            lock = self._memo.setdefault("lock", threading.Lock())
        with lock:
            read = self._memo.get("read")
            if read is None:
                entries: list[int] = []
                for fact in self.facts:
                    if fact.relation == "capstone_entry":
                        entries.append(int(fact.values[1]))
                    elif fact.relation != "capstone_binary":
                        break
                wanted = set(entries)
                found = {fact.values[2] for fact in self.facts
                         if fact.relation == "capstone_instruction" and fact.values[2] in wanted}
                read = self._memo["read"] = (tuple(sorted(wanted)), tuple(sorted(wanted - found)))
        return read

    @property
    def read_entries(self) -> tuple[int, ...]:
        """Every entry this ELF was read from, in address order (one ``capstone_entry`` row each); none for a whole read."""

        return self._read()[0]

    @property
    def input_read(self) -> str:
        """The sole supported execution read."""

        return "function"

    @property
    def unread_entries(self) -> tuple[int, ...]:
        """The entries at which the sweep holds no instruction: their row is published, no body roots at them."""

        return self._read()[1]

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self.entries)

    @property
    def function_identities(self) -> dict[str, tuple[int, int]]:
        # Dispatch identities by presentation position, never a recovered function's.
        return {name: (index, 0) for index, name in enumerate(self.entries)}

    @cached_property
    def raw_disassembly(self) -> bool:
        return True

    @cached_property
    def source_digest(self) -> str:
        """The input's identity: ELF bytes, reader, its opaque binary header and the entries read from.

        The presented labels are no part of it: the entries are the frozen set's
        for this ELF, not the presentation's, so a label's measurements key the
        same under a scoped evaluation and a whole check.
        """

        digest = hashlib.sha256(b"rlcrafter.function-input.v4\0")
        if self.demand_binary:
            digest.update(f'demand:{self.function_end}\0'.encode())
        digest.update(f"{self.elf_sha256}\0{reader_identity()}\0".encode())
        digest.update((self.input_read + "\0").encode())
        digest.update((self.facts_sha256 + "\0").encode())
        if self.declared_sha256:
            # Only an input that has a declared interface binds it; every other identity is unchanged.
            digest.update(f"declared:{self.declared_sha256}\0".encode())
        if self.function_entry is not None:
            digest.update(json.dumps(self.code_ranges, separators=(",", ":")).encode() + b"\0")
        # The reader includes path.stem in capstone_binary. Renaming equal ELF
        # bytes can therefore change rule inputs; this header is at the front
        # of a reader stream, so binding it needs no full row-hash walk.
        header = next((fact.values for fact in self.facts if fact.relation == "capstone_binary"), None)
        digest.update(json.dumps(header, separators=(",", ":")).encode() + b"\0")
        digest.update(("entries:" + ",".join(str(entry) for entry in self.read_entries) + "\0").encode())
        digest.update(hashlib.sha256(self.reference_text.encode()).digest())
        return digest.hexdigest()

    def fact_identifiers(self) -> tuple[str, ...]:
        """Every fact's stable identity (``fact_id``), computed once per ELF and shared by its scopes.

        An ELF input is evaluated again at every check, trial and feedback
        measurement, and its rows never change: dd O0's 22.3 M identities took
        about ten minutes to hash per evaluation, single-threaded.  They are
        hashed once, in parallel, and handed to the knowledge base
        (``KnowledgeBase.add_many(identifiers=)``); a sample is re-derived on
        every use, so a stale or misaligned memo is refused, never served.
        """

        with _MEMO_LOCK:
            lock = self._memo.setdefault("lock", threading.Lock())
        with lock:
            identifiers = self._memo.get("fact_identifiers")
            if identifiers is None:
                identifiers = self._memo["fact_identifiers"] = _identities(self.facts)
        _check_identities(self.facts, identifiers)
        return identifiers

    def scope(self, functions: Iterable[str]) -> AssemblyModule:
        """Select this input's sole label without changing its function facts."""

        requested = {str(name) for name in functions}
        unknown = requested - set(self.entries)
        if unknown:
            raise AssemblyError("unknown label(s) of this ELF: " + ", ".join(sorted(unknown)))
        if not requested or requested == set(self.entries):
            return self
        kept = [name for name in self.entries if name in requested]
        return replace(self, entries={name: self.entries[name] for name in kept},
                       functions={name: self.functions[name] for name in kept})

    def snapshot(self) -> dict[str, object]:
        return {**super().snapshot(), "kind": "function" if self.function_entry is not None else "elf",
                "function_entry": self.function_entry, "read": self.input_read, "level": self.level,
                "read_entries": list(self.read_entries), "unread_entries": list(self.unread_entries),
                "labels": [{"label": name, "function": self.functions[name], "entry": entry}
                           for name, entry in self.entries.items()]}


_MEMO_LOCK = threading.Lock()


def _identities(facts: tuple[AssemblyFact, ...]) -> tuple[str, ...]:
    """``fact_id`` of every fact, in order; large inputs hashed by several threads."""

    from ..engine.provenance import fact_id

    total = len(facts)
    workers = min(8, os.cpu_count() or 1)
    if total < 200_000 or workers < 2:
        return tuple(fact_id(fact.relation, fact.values) for fact in facts)
    step = -(-total // workers)

    def chunk(start: int) -> list[str]:
        return [fact_id(fact.relation, fact.values) for fact in facts[start:start + step]]

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rlcrafter-ids") as pool:
        parts = list(pool.map(chunk, range(0, total, step)))
    return tuple(identifier for part in parts for identifier in part)


def _check_identities(facts: tuple[AssemblyFact, ...], identifiers: tuple[str, ...]) -> None:
    """Re-derive a spread sample of a memo's identities; refuse it whole on any mismatch."""

    from ..engine.provenance import fact_id

    total = len(facts)
    if len(identifiers) != total:
        raise AssemblyError(f"the cached fact identities name {len(identifiers)} facts, not {total}; refusing them")
    for index in {0, total - 1, *range(0, total, max(1, total // 64))}:
        fact = facts[index]
        if fact_id(fact.relation, fact.values) != identifiers[index]:
            raise AssemblyError(f"the cached identity of fact {index} ({fact.relation}) does not match it; "
                                "refusing the whole memo")


@dataclass(frozen=True)
class TrainingTarget:
    """One presented label: a source function at one level, judged inside its ELF input."""

    label: str
    function: str
    level: str
    entry: int
    input: ElfInput = field(repr=False, compare=False)

    @property
    def source_name(self) -> str:
        return self.input.source_name

    def snapshot(self) -> dict[str, object]:
        return {"label": self.label, "function": self.function, "level": self.level, "entry": self.entry,
                "elf": self.input.source_name}


def distinct_inputs(targets: Iterable[TrainingTarget]) -> tuple[ElfInput, ...]:
    """The ELF inputs a set of presented labels lives in, in first-presented order."""

    seen: dict[int, ElfInput] = {}
    for target in targets:
        seen.setdefault(id(target.input), target.input)
    return tuple(seen.values())


@dataclass(frozen=True)
class Batch(AssemblyModule):
    """The labels a round presents, over their ELF inputs.  Never one fact base.

    ``binaries`` holds one ``TrainingTarget`` per presented label; ``inputs`` are
    their independent function inputs, one Datalog program each.  ``source_name`` is the frozen training
    set they were drawn from; ``draw`` is the receipt the round journals.
    """

    binaries: tuple[TrainingTarget, ...] = field(default=(), kw_only=True)
    draw: dict = field(default_factory=dict, kw_only=True)

    @classmethod
    def of(cls, source_name: str, binaries: Iterable[TrainingTarget], draw: Mapping[str, object]) -> "Batch":
        binaries = tuple(binaries)
        if not binaries:
            raise AssemblyError("a batch needs at least one presented label")
        inputs = distinct_inputs(binaries)
        listing = "\n".join(f"{binary.label}: {binary.source_name}" for binary in binaries)
        how = describe_read(inputs[0].input_read)
        description = (f"{len(binaries)} prepared targets, presented together as {len(inputs)} independent "
                       f"inputs; each {how}")
        return cls(
            source_name,
            f"{description}:\n{listing}",
            # No single fact base: ids collide across binaries. Each ELF's facts are its own input's.
            (),
            "\n".join(item.reference_text for item in inputs),
            machine=inputs[0].machine,
            binaries=binaries,
            draw=dict(draw),
        )

    def _validate(self) -> None:
        labels = [binary.label for binary in self.binaries]
        if not labels or len(set(labels)) != len(labels):
            raise AssemblyError("the labels of a batch must be distinct")
        if any(binary.input.machine != self.machine for binary in self.binaries):
            raise AssemblyError("a batch mixes machines")
        if any(binary.input.entries.get(binary.label) != binary.entry for binary in self.binaries):
            raise AssemblyError("a presented label's ELF input does not bind it to its entry")
        if self.facts:
            raise AssemblyError("a batch holds no facts of its own; each ELF input keeps its own")

    @property
    def inputs(self) -> tuple[ElfInput, ...]:
        return distinct_inputs(self.binaries)

    @property
    def input_read(self) -> str:
        """The mandatory function read shared by this cohort's independent inputs."""

        reads = {item.input_read for item in self.inputs}
        return reads.pop() if len(reads) == 1 else "mixed"

    @property
    def function_identities(self) -> dict[str, tuple[int, int]]:
        # Dispatch identities, by position: each ELF's own ids stay inside its own program.
        return {binary.label: (index, 0) for index, binary in enumerate(self.binaries)}

    @cached_property
    def raw_disassembly(self) -> bool:
        return True

    @cached_property
    def source_digest(self) -> str:
        digest = hashlib.sha256()
        for binary in self.binaries:
            digest.update(f"{binary.label}\0{binary.entry}\0{binary.input.source_digest}\0".encode())
        return digest.hexdigest()

    @property
    def key(self) -> str:
        """One name for this draw, stable across a restart of the same round."""

        return str(self.draw.get("key") or f"draw_{self.source_digest[:12]}")

    def groups(self) -> dict[str, dict[str, str]]:
        """function -> level -> label, in the order the binaries were loaded."""

        groups: dict[str, dict[str, str]] = {}
        for binary in self.binaries:
            groups.setdefault(binary.function, {})[binary.level] = binary.label
        return groups

    def binary(self, name: str) -> TrainingTarget:
        for binary in self.binaries:
            if binary.label == name:
                return binary
        raise AssemblyError(f"unknown binary label: {name}")

    def scope(self, functions: Iterable[str]) -> AssemblyModule:
        requested = set(str(name) for name in functions)
        labels = {binary.label for binary in self.binaries}
        if requested - labels:
            raise AssemblyError("unknown binary label(s): " + ", ".join(sorted(requested - labels)))
        chosen = tuple(binary for binary in self.binaries if not requested or binary.label in requested)
        if len(chosen) == len(self.binaries):
            return self
        inputs = distinct_inputs(chosen)
        if len(inputs) == 1:
            # Labels of one ELF are that ELF's own whole input, presenting just
            # them: a program runs on its facts, never on this container's
            # empty fact base.
            return inputs[0].scope(binary.label for binary in chosen)
        return Batch.of(self.source_name, chosen, {**self.draw, "kind": "subset", "binaries": [b.label for b in chosen]})

    def with_facts(self, facts: Iterable[AssemblyFact]) -> AssemblyModule:
        raise AssemblyError("a batch has no single fact base; add facts to one ELF input")

    def snapshot(self) -> dict[str, object]:
        return {"frontend": "asm", "kind": "training_batch", "source": self.source_name, "machine": self.machine,
                "draw": dict(self.draw), "binaries": [binary.snapshot() for binary in self.binaries],
                "inputs": [item.snapshot() for item in self.inputs]}


def describe_read(read: str) -> str:
    """How an ELF was read, for a receipt or a message."""

    if read != "function":
        raise AssemblyError("only independent function inputs are supported")
    return "one function body, one entry, no callee bodies"


@dataclass(frozen=True)
class TrainingSet:
    """The frozen TRAIN set: independent, hash-bound function/level inputs."""

    path: Path
    document: dict
    sha256: str
    read: str = "function"
    _inputs: dict = field(default_factory=dict, compare=False, repr=False)
    _digests: dict = field(default_factory=dict, compare=False, repr=False)
    _input_lock: object = field(default_factory=threading.RLock, compare=False, repr=False)

    @property
    def cached_inputs(self):
        with self._input_lock:
            return sum(f.done() and f.exception() is None for f in self._inputs.values())

    def _remember(self, cache, key, read):
        # One decode per immutable input, even when two comparisons first ask
        # for it concurrently. Failed reads are retriable, never cached facts.
        with self._input_lock:
            future = cache.get(key)
            owner = future is None
            if owner:
                future = cache[key] = Future()
        if owner:
            try:
                future.set_result(read())
            except BaseException as error:
                future.set_exception(error)
                with self._input_lock:
                    cache.pop(key, None)
        return future.result()

    def __post_init__(self) -> None:
        if self.read != "function" or any(self.document.get(key, "function") != "function"
                                           for key in ("input_unit", "input_read")):
            raise AssemblyError(f"{self.path}: only independent function inputs are supported; "
                                "reprepare legacy combined inputs")
        presentation = self.document.get('presentation')
        if (self.document.get('input_protocol') != 'rlcrafter.function-input.v1'
                or presentation != BATCH_PRESENTATION
                or self.document.get('optimization_levels') != ['o0', 'o1', 'o2', 'o3']
                or any(row.get('level') not in LEVELS for row in self.document['objects'])):
            raise AssemblyError('function-context learning requires a frozen inventory of demand function inputs: '
                                'cumulative O0-O3 batch episodes only; serial function, binary, program and '
                                'cohort learning are deprecated')

    @classmethod
    def load(cls, path: str | Path, *, read: str | None = None) -> "TrainingSet":
        from ..limits import TRAINING_READS, get as get_limit

        path = Path(path).resolve()
        document = read_training_set(path)
        read = str(read or get_limit("reader.training_read"))
        if read not in TRAINING_READS:
            raise AssemblyError(f"{path}: the training read is one of {', '.join(TRAINING_READS)}, not {read!r}")
        tests = document.get("tests")
        directory = tests.get("directory") if isinstance(tests, dict) else None
        if isinstance(directory, str) and directory:
            from ..oracle.records import CorpusRecordError, check_corpus_toolchain
            try:
                check_corpus_toolchain(directory)
            except CorpusRecordError as error:
                raise AssemblyError(f"{path}: {error}") from error
        return cls(path, document, hashlib.sha256(path.read_bytes()).hexdigest(), read)

    @cached_property
    def functions(self) -> dict[str, dict[str, dict]]:
        """function -> level -> row, levels in O0-O3 order."""

        functions: dict[str, dict[str, dict]] = {}
        for row in self.document["objects"]:
            functions.setdefault(row["name"], {})[row["level"]] = row
        order = {level: index for index, level in enumerate(LEVELS)}
        return {name: dict(sorted(levels.items(), key=lambda item: (order.get(item[0], len(order)), item[0])))
                for name, levels in sorted(functions.items())}

    @cached_property
    def rows(self) -> dict[str, dict]:
        return {label(name, level): row for name, levels in self.functions.items() for level, row in levels.items()}

    @property
    def levels(self) -> tuple[str, ...]:
        present = {level for variants in self.functions.values() for level in variants}
        return tuple(sorted(present, key=lambda level: (LEVELS.index(level) if level in LEVELS else 9, level)))

    def row(self, name: str) -> dict:
        row = self.rows.get(name)
        if row is None:
            known = len(self.rows)
            raise AssemblyError(f"the frozen training set lists no binary {name!r} ({known} binaries, "
                                f"named <function>_<level>)")
        return row

    def load_elf(self, path: Path, rows: Iterable[Mapping[str, object]]) -> ElfInput:
        """Load exactly one frozen function label."""

        rows = list(rows)
        stat = path.stat()
        identity = (str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size,
                    stat.st_mtime_ns, stat.st_ctime_ns)
        key = (identity, json.dumps(rows, sort_keys=True))
        return self._remember(self._inputs, key, lambda: self._read_elf(path, rows, identity))

    def _read_elf(self, path, rows, identity):

        from .loader import load_asm

        rows = list(rows)
        if not rows:
            raise AssemblyError(f"{path}: an ELF input presents at least one label")
        sha256 = self._remember(self._digests, identity, lambda: hashlib.sha256(path.read_bytes()).hexdigest())
        levels = {row["level"] for row in rows}
        if len(levels) != 1:
            raise AssemblyError(f"{path}: one ELF is one optimization level, not {', '.join(sorted(levels))}")
        missing = [label(row["name"], row["level"]) for row in rows
                   if type(row.get("entry")) is not int or row["entry"] < 0]
        if missing:
            raise AssemblyError(f"{path}: the frozen row(s) {', '.join(missing[:4])} name no entry address, "
                                "which binds a label's tests to the recovered target at that address")
        if len(rows) != 1:
            raise AssemblyError(f"{path}: one function input requires exactly one prepared label")
        # The training identity is an external alias, not the ELF filename or the
        # reader's own sample name: the read is validated by the reader, and
        # ElfInput then binds that one binary to the labels it presents.
        function_entry = int(rows[0]["entry"])
        demand = self.document.get('input_protocol') == 'rlcrafter.function-input.v1'
        artifact = None if demand else rows[0].get("facts")
        source = Path(str(artifact)) if artifact else path
        if not source.is_absolute():
            source = self.path.parent / source
        artifact_key = hashlib.sha256(source.read_bytes()).hexdigest() if artifact else ""
        if demand:
            from .loader import load_input
            module = load_input(path, function_entry, rows[0].get('end'), ranges=rows[0].get('code_ranges'))
        else:
            module = load_asm(source, function_entry=function_entry)
        if artifact and Path(module.binary_path).resolve() != path.resolve():
            raise AssemblyError(f"{source}: function facts are bound to a different ELF")
        from .declared import DeclaredError, artifact as declared_artifact, load as load_declared
        name = label(rows[0]["name"], rows[0]["level"])
        interface = declared_artifact(self.path, name)
        declared, declared_key = (), ""
        if interface.is_file():
            try:
                declared, declared_key = load_declared(interface, label=name, entry=function_entry)
            except DeclaredError as error:
                raise AssemblyError(str(error)) from error
        return ElfInput(str(path), module.text, module.facts, module.reference_text,
                        machine=module.machine, binary_path=module.binary_path,
                        function_entry=module.function_entry,
                        function_end=module.function_end, demand_binary=module.demand_binary,
                        level=levels.pop(), elf_sha256=sha256, facts_sha256=artifact_key,
                        declared=declared, declared_source=str(interface) if declared else "",
                        declared_sha256=declared_key,
                        entries={label(row["name"], row["level"]): row["entry"] for row in rows},
                        functions={label(row["name"], row["level"]): row["name"] for row in rows})

    def load_binary(self, name: str) -> ElfInput:
        """One label's ELF, read as the set's ``read`` says, presenting that label alone."""

        row = self.row(name)
        return self.load_elf(module_path(self.path, row), [row])

    def _batch(self, names: Iterable[str], receipt: dict) -> Batch:
        names = list(dict.fromkeys(str(name) for name in names))
        rows = {name: self.row(name) for name in names}
        by_elf: dict[tuple[str, str], list[dict]] = {}
        def input_key(name):
            return (str(module_path(self.path, rows[name])), name)
        for name in names:
            by_elf.setdefault(input_key(name), []).append(rows[name])
        # Each label is read independently; the source decode and immutable
        # data can share a memo, but executable facts stay in separate inputs.
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(by_elf))),
                                thread_name_prefix="rlcrafter-elf") as pool:
            inputs = dict(zip(by_elf, pool.map(lambda item: self.load_elf(Path(item[0][0]), item[1]),
                                               by_elf.items())))
        binaries = tuple(
            TrainingTarget(name, rows[name]["name"], rows[name]["level"], rows[name]["entry"],
                           inputs[input_key(name)])
            for name in names
        )
        screen = self.path.parent / "TARGET_TESTS.json"
        if screen.is_file():
            # Preparation's target-test screen (DESIGN 20.22): how many prepared
            # labels this set presents and how many it excluded as untestable.
            try:
                applied = json.loads(screen.read_text()).get("applied") or {}
            except (OSError, ValueError):
                applied = {}
            if applied and applied.get("presented") == len(self.rows):
                receipt = {**receipt, "target_tests": {k: applied[k] for k in ("presented", "excluded", "prepared")}}
        receipt = {
            "training_set": str(self.path),
            "population_functions": len(self.functions), "population_binaries": len(self.rows),
            **receipt,
            "binaries": names,
            "inputs": [{"elf": key[0], "function_entry": item.function_entry,
                        "level": item.level, "labels": len(item.entries),
                        "entries": len(item.read_entries), "unread_entries": [f"{entry:#x}" for entry in item.unread_entries]}
                       for key, item in inputs.items()],
            "input_unit": "function",
            "input_read": self.read,
            "functions": sorted({binary.function for binary in binaries}),
            "levels": sorted({binary.level for binary in binaries}, key=lambda level: (LEVELS.index(level) if level in LEVELS else 9, level)),
        }
        receipt.setdefault("key", "draw_" + hashlib.sha256(("\0".join(names) + "\0" + str(receipt.get("seed", ""))).encode()).hexdigest()[:12])
        return Batch.of(str(self.path), binaries, receipt)

    def draw(self, *, functions: int, seed: int) -> Batch:
        """``functions`` source functions at random, every level of each, each ELF read once.

        Chang, 2026-10-06: "if batch size is 10, each time get 10 from the training
        data".  The seed is the caller's (a worker passes its track and round), so a
        restart of the same round presents the same binaries; across rounds it moves.
        """

        if type(functions) is not int or functions < 1:
            raise AssemblyError("a batch draws at least one source function")
        names = sorted(self.functions)
        if functions > len(names):
            raise AssemblyError(f"a batch of {functions} source functions exceeds the {len(names)} the training set holds")
        chosen = sorted(random.Random(seed).sample(names, functions))
        return self._batch(
            (label(name, level) for name in chosen for level in self.functions[name]),
            {"kind": "random_train_draw", "seed": int(seed), "batch_functions": functions,
             "rule": f"random.Random(seed).sample(sorted TRAIN functions, {functions}), every level of each; "
                     "each input evaluated independently (input_read says how)"},
        )

    def select(self, names: Iterable[str]) -> Batch:
        """Exactly the named binaries (``<function>_<level>``), for an explicit run."""

        names = list(dict.fromkeys(str(name) for name in names))
        if not names:
            raise AssemblyError("name at least one binary to select")
        receipt = {"kind": "explicit_selection",
                   "rule": "the named targets, each evaluated independently (input_read says how)"}
        if self.document.get('presentation') == BATCH_PRESENTATION:
            # A round's batch episode (DESIGN 20.140) is the cumulative label set of one batch; any other
            # selection (a regression or inventory evaluation of single labels) is an explicit selection.
            order, size = batch_order(self.path), batch_size()
            chosen = {self.row(name)['name'] for name in names}
            position = -(-len(chosen) // size) - 1
            if 0 <= position < batch_count(order, size):
                episode = batch_round(order, size, position)
                if set(episode['targets']) == set(names) and len(episode['targets']) == len(names):
                    bounds = {target: self.row(target) for target in episode['targets']}
                    episode['inputs'] = {target: dict(elf=str(module_path(self.path, row)), level=row['level'],
                                                      entry=row['entry'], end=row['end'])
                                         for target, row in bounds.items()}
                    receipt.update(kind='batch_episode', presentation_unit='batch', episode=episode,
                                   key=f"batch_{episode['batch']}",
                                   rule=('one batch of source functions together with every earlier batch, each '
                                         'function at every prepared optimization level; every label is its own '
                                         'input; binary context available on demand'))
                    return self._batch(episode['targets'], receipt)
            return self._batch(names, receipt)
        if self.document.get('presentation') == 'function':
            if len(names) != 1:
                raise AssemblyError('function presentation selects exactly one O3 target; regressions iterate the inventory')
            episode = next(r for r in function_schedule(self.path) if r['function'] == names[0])
            receipt.update(kind='function_episode', presentation_unit='function', episode=episode,
                           rule='one complete O3 function; binary context available on demand')
            return self._batch(names, receipt)
        if self.document.get("presentation") == "cohort":
            cohort = cohort_schedule(self.path)[0]
            if set(cohort["targets"]) == set(names) and len(cohort["programs"]) > 1:
                receipt.update(kind="complete_cohort", presentation_unit="cohort", cohort=cohort,
                               rule="all prepared targets of every program of the cohort at all their optimization "
                                    "levels, presented together; each function variant is an independent program")
                return self._batch(names, receipt)
        if all(row.get("program") for row in self.document["objects"]):
            program = next((g for g in program_schedule(self.path) if set(g["targets"]) == set(names)), None)
            if program is not None:
                receipt.update(kind="complete_program", presentation_unit="program", program=program,
                               rule="all prepared targets and optimization variants of one program, presented together; "
                                    "each function variant is an independent program")
                return self._batch(names, receipt)
        complete = next((group for group in binary_schedule(self.path)
                         if set(group["targets"]) == set(names)), None)
        if complete is not None:
            receipt.update(kind="complete_binary", presentation_unit="binary", binary=complete,
                           rule="all prepared targets from one frozen ELF, presented together as independent function inputs")
        return self._batch(names, receipt)


__all__ = ["BATCH_PRESENTATION", "batch_count", "batch_order", "batch_round", "batch_schedule", "batch_size",
           "inventory", "validate_batch_schedule", "Batch", "ElfInput", "TrainingTarget", "describe_read", "distinct_inputs", "reader_identity", "LEVELS", "TrainingSet", "is_training_set", "label", "read_training_set",
           "training_rows", "binary_schedule", "validate_binary_round", "validate_binary_schedule",
           "program_schedule", "validate_program_round", "validate_program_schedule",
           "cohort_name", "cohort_schedule", "validate_cohort_round", "validate_cohort_schedule"]
