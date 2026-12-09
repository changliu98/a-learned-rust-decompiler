"""The Rust corpus's private test records, read and checked by name.

Milestone M5 writes one record per source function, ``<tests dir>/<masked
id>.json`` (``datasets/rust/<dataset>/tests/``), and this module is the one
reader of them.  A record has exactly these keys (the coordinator's M6
contract, 2026-10-06):

* ``name`` -- the original function's name, which the tests call;
* ``signature`` -- its ``fn`` header, no body;
* ``prelude`` -- Rust placed beside the original in the harness (``use``
  lines, the items the tests name);
* ``tests`` -- ``mod tests { use super::*; pub fn test_<name>_<k>() ... }``;
* ``source`` -- the original source without tests, the readability
  instrument's reference (DESIGN.md 3.10);
* ``levels`` -- keyed ``o0`` .. ``o3``, each exactly ``opt_level`` (0-3),
  ``overflow_checks``, ``debug_assertions``, ``entry`` (the target's entry
  address in that level's stripped build), ``elf`` and ``mir_text`` (paths); a
  ``reference_bitcode`` key from older preparations is tolerated and ignored.

A function of a learning input is one variant, named ``<masked id>_o<N>`` as
the C corpora name variants; a standalone ELF read straight from the corpus
tree (``elf/o<N>/<masked id>.elf``) carries the bare id and its level in its
directory.  :func:`variant_of` reads both.

A record is the training set's own label (DESIGN 10.4): the agent reads the
record of any function of its draw through ``read_source`` -- the source the
binary was built from, the program as built and the build line (both by the
corpus script's own ``input_program`` and ``rustc``, loaded once by
``rlcrafter.compiler_probe.corpus_recipe``), the signature, the prelude and the
test module -- and the oracle's text quotes the record's cases and names as
they are.  The entry address and the private paths (the stripped build, the
rustc's MIR) stay with the evaluator.  Held-out functions
never enter a learner's draw, so what the agent memorizes is measured there.
Records are refused by name, never repaired.
"""

from __future__ import annotations

import functools
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

LEVEL_NAMES: tuple[str, ...] = ("o0", "o1", "o2", "o3")
RECORD_KEYS = frozenset({"name", "signature", "prelude", "tests", "source", "levels"})
# The program text as built (datasets/prepare_rust_corpus.py input_program), present in records
# written from 2026-10-07; older records lack it and the corpus recipe restates it.
OPTIONAL_KEYS = frozenset({"program", "cargo"})
LEVEL_KEYS = frozenset({"opt_level", "overflow_checks", "debug_assertions", "entry", "elf", "mir_text"})
# The unstripped build the stripped elf was copied from (DESIGN 17, records written from
# 2026-10-07): the learning-time twin; a record without it names no twin.  reference_bitcode
# is a key of records prepared before 2026-11-02 (DESIGN 20.130); it is read by nothing.
OPTIONAL_LEVEL_KEYS = frozenset({"original", "oxidizer", "reference_bitcode"})
_VARIANT = re.compile(r"(?P<id>.+)_(?P<level>o[0-3])\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.\-]+\Z")


class CorpusRecordError(ValueError):
    """A record is absent, unreadable, or not in the contract's shape; the message says which."""


PREPARED_NAME = "PREPARED.json"


def corpus_receipt(records_directory: str | Path) -> tuple[Path, Mapping] | None:
    """The corpus receipt beside a records directory (``<dataset>/PREPARED.json``), or None for a
    fixture directory that has none."""

    path = Path(records_directory).resolve().parent / PREPARED_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise CorpusRecordError(f"{path}: {error}") from error
    try:
        document = json.loads(text)
    except ValueError as error:
        raise CorpusRecordError(f"{path}: not JSON: {error}") from error
    if not isinstance(document, Mapping):
        raise CorpusRecordError(f"{path}: a corpus receipt is an object")
    return path, document


@functools.lru_cache(maxsize=4)
def _running_release(toolchain: str) -> str:
    from ..toolchain import rustc_receipt

    return rustc_receipt().get("release", "")


def check_corpus_toolchain(records_directory: str | Path) -> str | None:
    """One toolchain builds the corpus, judges and probes (DESIGN 17): refuse, by name, records whose
    receipt names another rustc than this run's.  The release when they agree; None for a fixture
    directory without a receipt."""

    from ..toolchain import rust_toolchain, rustc_release

    found = corpus_receipt(records_directory)
    if found is None:
        return None
    path, document = found
    built = str(document.get("rustc") or "")
    if not built:
        return None
    release = rustc_release(built)
    toolchain = rust_toolchain()
    running = _running_release(toolchain)
    if running != release:
        raise CorpusRecordError(
            f"the corpus under {path.parent} was built by {built}; this run's toolchain is {toolchain} "
            f"(rustc {running or 'unreachable'}). One toolchain builds the corpus, compiles the emissions and "
            "answers the probe (DESIGN 17): rebuild the corpus in the image (toolchain/run.sh python "
            "datasets/prepare_rust_corpus.py build --force, then batch and witnesses) or run under the "
            "corpus's own rustc"
        )
    return release


@dataclass(frozen=True)
class LevelBuild:
    """One optimization level's build of a source function."""

    level: str  # o0 .. o3
    opt_level: int
    overflow_checks: bool
    debug_assertions: bool
    entry: int
    elf: str
    mir_text: str
    original: str = ""  # the unstripped build, when the record carries it
    oxidizer: str = ""  # the Oxidizer-eval ground truth directory of this build (DESIGN 18), when prepared


@dataclass(frozen=True)
class TestRecord:
    """One source function's private record: its signature, tests, source and builds."""

    identifier: str  # the masked id, the record's file stem
    path: str
    name: str
    signature: str
    prelude: str
    tests: str
    source: str
    levels: Mapping[str, LevelBuild]
    program: str = ""  # the text rustc compiled, when the record carries it
    cargo: Mapping | None = None

    def build(self, level: str) -> LevelBuild:
        found = self.levels.get(level)
        if found is None:
            raise CorpusRecordError(
                f"record {self.identifier} has no build at level {level!r}; it has "
                f"{', '.join(sorted(self.levels))}"
            )
        return found

    def reference(self, level: str):
        """The oracle's :class:`~rlcrafter.oracle.rust.Reference` for one level's build."""

        from .rust import Reference

        build = self.build(level)
        if self.cargo is not None:
            if self.cargo.get('level_bindings'):
                return self.at_level(level).reference(level)
            from .cargo import CargoReference
            try:
                return CargoReference(self.name, self.signature, self.cargo, build.opt_level)
            except ValueError as error:
                raise CorpusRecordError(f'record {self.identifier}: invalid Cargo context: {error}') from error
        try:
            return Reference(
                signature=self.signature,
                name=self.name,
                tests=self.tests,
                opt_level=str(build.opt_level),
                overflow_checks=build.overflow_checks,
                prelude=self.prelude,
                debug_assertions=build.debug_assertions,
            )
        except ValueError as error:
            raise CorpusRecordError(
                f"record {self.identifier} at {level} does not make an oracle reference: {error}"
            ) from error

    def at_level(self, level: str):
        """A verified contextual definition, retaining the original input label."""
        from dataclasses import replace
        if self.cargo is None or not self.cargo.get('level_bindings'):
            return self
        context = dict(self.cargo['level_bindings'][level])
        signature = context.pop('signature')
        try:
            program = (Path(context['root']) / context['file']).read_text()
        except OSError as error:
            raise CorpusRecordError(f'{self.identifier}/{level}: verified source unavailable: {error}') from None
        return replace(self, signature=signature, source=context['original'], program=program,
                       tests='\n'.join('// ' + case for case in context['target_tests']), cargo=context)


def variant_of(name: str, source: str | Path | None = None) -> tuple[str, str] | None:
    """``(masked id, level)`` for one function of a learning input, or None.

    ``<id>_o<N>`` is the variant spelling of grouped batches and standalone
    batch labels.  A bare id is read with the level its corpus path names
    (``.../elf/o<N>/<id>.elf`` or ``.../facts/o<N>/<id>.json.gz``).
    """

    match = _VARIANT.fullmatch(str(name))
    if match is not None:
        return match["id"], match["level"]
    if source is not None:
        parent = Path(str(source)).parent.name
        if parent in LEVEL_NAMES:
            return str(name), parent
    return None


def _string(path: Path, document: Mapping, key: str, *, empty: bool = False) -> str:
    value = document.get(key)
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise CorpusRecordError(
            f"{path}: {key!r} must be {'a' if empty else 'a nonempty'} string, not {type(value).__name__}"
        )
    return value


def _level(path: Path, level: str, document: object) -> LevelBuild:
    if not isinstance(document, Mapping):
        raise CorpusRecordError(f"{path}: levels.{level} must be an object")
    if set(document) - OPTIONAL_LEVEL_KEYS != LEVEL_KEYS:
        missing = sorted(LEVEL_KEYS - set(document))
        extra = sorted(set(document) - LEVEL_KEYS - OPTIONAL_LEVEL_KEYS)
        raise CorpusRecordError(
            f"{path}: levels.{level} must have exactly {', '.join(sorted(LEVEL_KEYS))}"
            + (f"; missing {', '.join(missing)}" if missing else "")
            + (f"; unknown {', '.join(extra)}" if extra else "")
        )
    opt = document["opt_level"]
    if isinstance(opt, bool) or not isinstance(opt, int) or opt not in (0, 1, 2, 3):
        raise CorpusRecordError(f"{path}: levels.{level}.opt_level must be 0-3, not {opt!r}")
    if f"o{opt}" != level:
        raise CorpusRecordError(f"{path}: levels.{level} records opt_level {opt}")
    for key in ("overflow_checks", "debug_assertions"):
        if not isinstance(document[key], bool):
            raise CorpusRecordError(f"{path}: levels.{level}.{key} must be a boolean")
    entry = document["entry"]
    if isinstance(entry, bool) or not isinstance(entry, int) or not 0 < entry < 2**64:
        raise CorpusRecordError(f"{path}: levels.{level}.entry must be a positive address, not {entry!r}")
    for key in ("elf", "mir_text"):
        if not isinstance(document[key], str):
            raise CorpusRecordError(f"{path}: levels.{level}.{key} must be a path string")
    original = document.get("original", "")
    if not isinstance(original, str):
        raise CorpusRecordError(f"{path}: levels.{level}.original must be a path string when present")
    oxidizer = document.get("oxidizer", "")
    if not isinstance(oxidizer, str):
        raise CorpusRecordError(f"{path}: levels.{level}.oxidizer must be a path string when present")
    return LevelBuild(
        level=level,
        opt_level=opt,
        overflow_checks=document["overflow_checks"],
        debug_assertions=document["debug_assertions"],
        entry=entry,
        elf=document["elf"],
        mir_text=document["mir_text"],
        original=original,
        oxidizer=oxidizer,
    )


def load_record(path: str | Path) -> TestRecord:
    """Read and check one record file; refuses by name anything off the contract."""

    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise CorpusRecordError(f"no test record at {path}") from error
    except (OSError, UnicodeError, ValueError) as error:
        raise CorpusRecordError(f"{path}: unreadable test record: {error}") from error
    if not isinstance(document, Mapping):
        raise CorpusRecordError(f"{path}: a test record is a JSON object")
    if not (RECORD_KEYS <= set(document) <= RECORD_KEYS | OPTIONAL_KEYS):
        missing = sorted(RECORD_KEYS - set(document))
        extra = sorted(set(document) - RECORD_KEYS - OPTIONAL_KEYS)
        raise CorpusRecordError(
            f"{path}: a test record has exactly {', '.join(sorted(RECORD_KEYS))}"
            + (f"; missing {', '.join(missing)}" if missing else "")
            + (f"; unknown {', '.join(extra)}" if extra else "")
        )
    levels = document["levels"]
    if not isinstance(levels, Mapping) or not levels or set(levels) - set(LEVEL_NAMES):
        raise CorpusRecordError(
            f"{path}: levels must be an object keyed by {', '.join(LEVEL_NAMES)}"
        )
    record = TestRecord(
        identifier=path.stem,
        path=str(path),
        name=_string(path, document, "name"),
        signature=_string(path, document, "signature"),
        prelude=_string(path, document, "prelude", empty=True),
        tests=_string(path, document, "tests"),
        source=_string(path, document, "source"),
        program=_string(path, document, "program") if "program" in document else "",
        cargo=document.get("cargo"),
        levels={level: _level(path, level, value) for level, value in sorted(levels.items())},
    )
    return record


class RecordDirectory:
    """The records of one tests directory, loaded on first use and cached by file state."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        # A corpus receipt beside the directory binds it to one rustc; a fixture directory has none.
        self.toolchain_release = check_corpus_toolchain(self.directory)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[tuple[int, int], TestRecord]] = {}

    def path_for(self, identifier: str) -> Path:
        if not _IDENTIFIER.fullmatch(identifier):
            raise CorpusRecordError(f"{identifier!r} is not a record id")
        return self.directory / f"{identifier}.json"

    def record(self, identifier: str) -> TestRecord:
        path = self.path_for(identifier)
        try:
            state = path.stat()
        except FileNotFoundError as error:
            raise CorpusRecordError(
                f"the corpus ships no test record for {identifier} (no {path.name} in {self.directory})"
            ) from error
        except OSError as error:
            raise CorpusRecordError(f"{path}: {error}") from error
        key = (state.st_mtime_ns, state.st_size)
        with self._lock:
            held = self._cache.get(identifier)
            if held is not None and held[0] == key:
                return held[1]
        loaded = load_record(path)
        with self._lock:
            self._cache[identifier] = (key, loaded)
        return loaded

    def for_function(self, name: str, source: str | Path | None = None) -> tuple[TestRecord, str]:
        """The record and level of one learning-input function (a variant)."""

        variant = variant_of(name, source)
        if variant is None:
            raise CorpusRecordError(
                f"{name!r} is not a corpus variant name (<masked id>_o<N>), and its input "
                "path names no o<N> level"
            )
        identifier, level = variant
        record = self.record(identifier)
        record.build(level)
        return record.at_level(level), level

    def fingerprint(self) -> str:
        """What a verdict over these records depends on: the directory and its files' states."""

        try:
            entries = sorted(
                (path.name, path.stat().st_size, path.stat().st_mtime_ns)
                for path in self.directory.glob("*.json")
            )
        except OSError as error:
            return f"{self.directory}:unreadable:{type(error).__name__}"
        return json.dumps([str(self.directory.resolve()), entries], separators=(",", ":"))


__all__ = [
    "CorpusRecordError",
    "LEVEL_KEYS",
    "LEVEL_NAMES",
    "LevelBuild",
    "RECORD_KEYS",
    "RecordDirectory",
    "TestRecord",
    "load_record",
    "variant_of",
]
