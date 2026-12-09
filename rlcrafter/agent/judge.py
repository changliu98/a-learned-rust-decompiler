"""The one place anything asks the oracle about an emission (DESIGN.md 7.8).

The emitted Rust is judged separately for text assembly, compilation, the
function's native tests and readability. This
module asks those questions of one evaluation and returns one value that says
which state the run is in: judged, refused to be asked, or broken.

* The reference is the corpus's test record of the function in hand
  (``rlcrafter.oracle.records``): a function of the input is one variant
  ``<masked id>_o<N>``; its record gives the signature, the tests and the
  build flags of that level, and the entry address the recovered target is
  bound by.  The oracle's text is reported as it is (DESIGN 10.4): a case is
  named by its own function name, an assertion line quotes the record, and
  ``read_source`` returns the record itself.  Held-out functions never enter
  a learner's draw, so what the agent memorizes is measured there.
* Each emitted level of the bound target goes through
  :class:`rlcrafter.oracle.rust.RustOracle` under the variant's flags, and
  the function's emitted Rust levels, together, through Oxidizer-eval's own
  grading (:func:`rlcrafter.oracle.oxidizer_eval.score_levels`, DESIGN 18) against
  the record's ground truth for the level.
* What the oracle found is published into the function's own knowledge base
  under the oracle contract's relations (``oracle_compile``,
  ``oracle_compile_diagnostic``, ``oracle_instrument``, ``oracle_run``), so a
  fact id an issue cites resolves for ``trace_fact``.
* Run directories live under ``RLCRAFTER_ORACLE_RUST_ROOT``
  (``/tmp/rlcrafter-oracle-rust``), one subdirectory per track; the last
  ``RLCRAFTER_ORACLE_RUST_KEEP`` (20) finished ones of a track are kept, older
  ones removed, never one a check still holds: evaluations of every lane ask
  the oracle at once (DESIGN 20.56). The shared Cargo build cache and the
  target-test coverage beside them are not run directories and stay.
  Oxidizer-eval gradings are bounded node-wide by ``concurrency.oracle_jobs``.

``clean`` records Rust correctness; a warning never blocks. Episode rotation
uses separate readability and target-test pass-rate criteria. Coverage and all
quality measurements remain reported, without turning partial test success into
a correctness pass.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Sequence

from ..pipeline import phase
from ..toolchain import rust_toolchain
from ..oracle import inflight
from ..oracle.records import CorpusRecordError, RecordDirectory, TestRecord, variant_of
from ..emit import LEVELS, LevelEmission
from ..engine import EngineError
from ..engine.provenance import Derivation
from ..limits import get as get_limit
from ..oracle.oxidizer_eval import OxidizerEvalError, score_levels

READABLE_LEVELS: tuple[str, ...] = ("rust",)
GATE_LEVEL = "rust"
# ``levels=HIGHEST_RUST``: judge each function at its highest emitted
# Rust-language level only (try_oracle's default).
HIGHEST_RUST = "highest-rust"
KEEP_DEFAULT = 20
KEEP_VARIABLE = "RLCRAFTER_ORACLE_RUST_KEEP"
ROOT_VARIABLE = "RLCRAFTER_ORACLE_RUST_ROOT"
DEFAULT_ROOT = "/tmp/rlcrafter-oracle-rust"
# compile_in_context's own oracle root, under a judge's directory.
CONTEXT_PROBES = "context-probes"
# What a check names its run directory: the Cargo oracle's, or the standalone Rust oracle's.
RUN_DIRECTORY = re.compile(r"cargo-[0-9a-f]{12}|.+-(?:%s)-[0-9a-f]{12}" % "|".join(LEVELS))

_GRADINGS: threading.BoundedSemaphore | None = None
_GRADINGS_LOCK = threading.Lock()


def readability_slots() -> threading.BoundedSemaphore:
    """Oxidizer-eval gradings at once in this process, every lane's evaluations together.

    Oracle phases of different lanes run at once, each with its own pool, and the
    harness is the costly part of a phase; ``concurrency.oracle_jobs`` bounds the
    gradings node-wide, as it did while one phase ran at a time (DESIGN 20.56).
    """
    global _GRADINGS
    with _GRADINGS_LOCK:
        if _GRADINGS is None:
            _GRADINGS = threading.BoundedSemaphore(max(1, int(get_limit("concurrency.oracle_jobs"))))
        return _GRADINGS


def readability_threshold() -> float:
    """``learning.readability_threshold``, kept for the callers that read it; it gates nothing (DESIGN 18)."""

    return float(get_limit("learning.readability_threshold"))


def readability_gates(level: str, threshold: float) -> bool:
    """Whether readability is a condition of passing ``level``: never (DESIGN 18).

    A level is accepted on emit, compile and tests (DESIGN 10.1, decision 14).
    Readability is Oxidizer-eval's grading, nine metrics and the type
    recovery, each read against the source's own row with its direction; it
    is reported at every Rust level and decides nothing.  The old bar on a
    composite score is gone with the score.
    """

    return False


# --------------------------------------------------------------------------
# The readability instrument's failures, as a tool result says them.


def readability_failure(error: BaseException) -> str:
    """Why Oxidizer-eval graded nothing, reported as it is."""

    if isinstance(error, OSError):
        return f"the readability instrument (Oxidizer-eval) could not run on this node: {error}"
    return f"the readability instrument (Oxidizer-eval) did not grade this text: {error}"


def readability_unavailable(why: str) -> bool:
    """Whether a ``not_scored`` reason is the node's rather than the text's.

    ``readability_failure`` spells an instrument that could not run (an OSError)
    as "could not run on this node": that reading would differ on a node whose
    instrument is intact, so a check carrying it is not served to a restart
    (``agent/tools/evaluation._memoisable``).  "did not grade this text" -- a
    record with no Oxidizer-eval ground truth, a text the harness refused --
    repeats on every node and is a measurement like any other.  Until
    2026-10-18 every unscored level disqualified a check, so on a cohort whose
    records carry no ground truth no check was ever complete and each restart
    re-measured the whole cohort (698 s on HumanEval-16, DESIGN 20.30).
    """

    return "could not run on this node" in why


# --------------------------------------------------------------------------
# What one level of one function looked like, and what was found about it.


@dataclass(frozen=True)
class LevelReading:
    """One level of one function: emitted or refused or no rows, then the oracle's and the instrument's findings."""

    level: str
    state: str  # "no_rows" | "refused" | "emitted"
    language: str = ""
    symbol: str = ""
    function: object = None  # the recovered target the emission is of
    refusals: tuple[str, ...] = ()
    refusal_rows: tuple[tuple[str, tuple], ...] = ()
    text: str = ""
    counts: Mapping[str, float] = field(default_factory=dict)
    oracle: object | None = None  # RustOracleResult
    not_judged: str = ""  # why the oracle did not run at this level
    readability: object | None = None  # oxidizer_eval.OxidizerMetrics: the harness's numbers for this level
    not_scored: str = ""  # why readability was not graded here
    rust_reading: object | None = None  # rust_reading.RustReading: our counts beside the source's (DESIGN 18.5)
    fact_ids: tuple[str, ...] = ()  # the oracle rows published about this level
    optimization: Mapping[str, object] = field(default_factory=dict)
    function_plan: Mapping[str, object] = field(default_factory=dict)
    rust_items: Mapping[str, object] = field(default_factory=dict)

    @property
    def emitted(self) -> bool:
        return self.state == "emitted"

    @property
    def compiled(self) -> bool | None:
        if self.oracle is None:
            return None
        return bool(self.oracle.compiled)

    @property
    def tests_passed(self) -> bool:
        return self.oracle is not None and self.oracle.test_status == "pass"

    def passed(self, threshold: float) -> bool:
        """Emitted, compiled and every case passed.

        Acceptance is emit, compile, tests (DESIGN 10.1, decision 14):
        Oxidizer-eval's numbers are reported beside the verdict and decide
        nothing (DESIGN 18); ``threshold`` is accepted for the callers that
        pass it and gates nothing.
        """

        return bool(self.emitted and self.tests_passed)


@dataclass(frozen=True)
class FunctionReading:
    """One function of the input (a corpus variant), level by level."""

    function: str
    target: object = None  # the recovered target bound to the record's entry (or the only one)
    levels: Mapping[str, LevelReading] = field(default_factory=dict)
    record: str = ""  # the masked id of its test record, when one was read
    variant_level: str = ""  # o0 .. o3
    note: str = ""  # why nothing (or not everything) was judged
    targets: tuple[object, ...] = ()  # every recovered target of the program
    judged: bool = False  # whether the oracle was asked about this function

    def reading(self, level: str) -> LevelReading:
        return self.levels.get(level) or LevelReading(level, "no_rows")

    def highest_emitted(self) -> str | None:
        for level in reversed(LEVELS):
            if self.reading(level).emitted:
                return level
        return None

    def highest_passed(self, threshold: float) -> str | None:
        for level in reversed(LEVELS):
            if self.reading(level).passed(threshold):
                return level
        return None


@dataclass(frozen=True, eq=False)
class RustVerdict:
    """What the oracle found about one evaluation: per function, per level."""

    functions: Mapping[str, FunctionReading]
    directory: str = ""
    seconds: float = 0.0
    threshold: float = 0.0
    tool: str = ""
    # Kept for readers of the C oracle's result shape: nothing here is a
    # KLEE pair or a whole-binary contract.
    checks: tuple = ()
    binary_unit: object = None

    @property
    def verdict(self) -> str:
        judged = [reading for reading in self.functions.values() if reading.judged]
        if not judged:
            return "unjudged"
        if (len(judged) == len(self.functions)
                and all(reading.reading(GATE_LEVEL).passed(self.threshold) for reading in judged)):
            return "passed"
        return "not_passed"

    def function(self, name: str) -> FunctionReading | None:
        return self.functions.get(name)


# --------------------------------------------------------------------------
# Reading a run's emissions, before or without the oracle.


def _target_order(value: object) -> tuple[str, str]:
    return (type(value).__name__, repr(value))


def run_levels(run) -> Mapping[str, tuple[LevelEmission, ...]]:
    """Every level's emissions of one function program, whether it emitted or refused."""

    result = getattr(run, "result", None)
    if result is not None:
        return getattr(result, "levels", None) or {}
    return getattr(getattr(run, "error", None), "levels", None) or {}


def _targets_of(run, levels: Mapping[str, tuple[LevelEmission, ...]]) -> tuple[object, ...]:
    result = getattr(run, "result", None)
    found = tuple(getattr(result, "targets", ()) or ()) if result is not None else ()
    if found:
        return found
    seen = {emission.function for emissions in levels.values() for emission in emissions}
    return tuple(sorted(seen, key=_target_order))


def read_levels(function: str, run, *, entry: int | None = None, note: str = "") -> FunctionReading:
    """One function program's emissions as a :class:`FunctionReading` (no oracle findings).

    The subject is the recovered target whose entry is ``entry`` (the
    record's, which is how the oracle binds ``func_<hex>``); with no entry it
    is the program's only target, or its first.
    """

    levels = run_levels(run)
    targets = _targets_of(run, levels)
    subject = None
    if entry is not None:
        subject = entry if entry in targets else None
        if subject is None and targets:
            note = note or (
                "No recovered target's function id is this sample's entry address, so no "
                "level of it was judged: the oracle binds a test record to the recovered "
                "target whose function id is the address at which the original function "
                "starts. No nearest-address or signature fallback is used."
            )
    elif targets:
        subject = targets[0]
    readings: dict[str, LevelReading] = {}
    for level in LEVELS:
        emission = next(
            (item for item in levels.get(level, ()) if subject is not None and item.function == subject),
            None,
        )
        if emission is None:
            readings[level] = LevelReading(level, "no_rows")
            continue
        if emission.emitted:
            readings[level] = LevelReading(
                level, "emitted", emission.language, emission.symbol, emission.function,
                text=emission.text, counts=dict(emission.counts),
                optimization=dict(emission.optimization),
                function_plan=dict(emission.function_plan),
                rust_items=dict(emission.rust_items),
            )
        else:
            readings[level] = LevelReading(
                level, "refused", emission.language, emission.symbol, emission.function,
                refusals=tuple(refusal.message for refusal in emission.refusals),
                refusal_rows=tuple(row for refusal in emission.refusals for row in refusal.rows),
                function_plan=dict(emission.function_plan),
            )
    if not levels and getattr(run, "error", None) is not None and not note:
        note = "the function's program refused before any level emitted: " + _first_line(run.error)
    return FunctionReading(function, subject, readings, note=note, targets=targets)


def _first_line(error: object) -> str:
    text = next((line.strip() for line in str(error).splitlines() if line.strip()), "")
    return text or type(error).__name__


# --------------------------------------------------------------------------
# The judge the decompiler and the tools hold.


class RustJudge:
    """The Rust oracle in the loop: test records, the oracle, the readability instrument, retention."""

    # Readers of the C oracle ask these; the Rust gate has neither.
    binary_contract = None
    instruments: tuple = ()

    def __init__(
        self,
        records: str | Path | RecordDirectory | None = None,
        *,
        track: str = "",
        root: str | Path | None = None,
        keep: int | None = None,
        timeout_seconds: int | None = None,
        case_seconds: float | None = None,
        jobs: int | None = None,
        readability: bool = True,
        oracle=None,
    ):
        from ..oracle.rust import RustOracle

        if isinstance(records, RecordDirectory) or records is None:
            self.records = records
        else:
            self.records = RecordDirectory(records)
        self.track = _slug(track or "default")
        base = Path(root or os.environ.get(ROOT_VARIABLE) or DEFAULT_ROOT)
        self.directory = base / self.track
        if keep is None:
            raw = (os.environ.get(KEEP_VARIABLE) or "").strip()
            try:
                keep = int(raw) if raw else KEEP_DEFAULT
            except ValueError as error:
                raise ValueError(f"{KEEP_VARIABLE} must be a whole number, not {raw!r}") from error
        if keep < 1:
            raise ValueError(f"{KEEP_VARIABLE} must keep at least one run directory")
        self.keep = keep
        self.timeout = int(timeout_seconds or max(60, int(get_limit("tests.minimum_seconds"))))
        self.oracle = oracle or RustOracle(root=self.directory, case_seconds=case_seconds)
        self.jobs = max(1, int(jobs or get_limit("concurrency.oracle_jobs")))
        self.readability = readability
        self._prune_lock = threading.Lock()

    # -- what it is asked about --------------------------------------------------

    def fingerprint(self) -> str:
        """Every configured input, beyond the emission, that can change a verdict."""

        from ..oracle.rust import CALL_CONTRACT, TEST_CONTRACT, TOOLCHAIN
        from ..oracle.cargo import BINDING_CONTRACT

        records = self.records.fingerprint() if self.records is not None else "no-records"
        return "|".join((
            f"rustc={TOOLCHAIN}", f"call_contract={CALL_CONTRACT}", f"case_seconds={self.oracle.case_seconds}",
            f"cargo_binding={BINDING_CONTRACT}",
            f"test_contract={TEST_CONTRACT}",
            f"timeout={self.timeout}", f"readability={self.readability}",
            f"threshold={readability_threshold()}", f"records={records}",
        ))

    def variant(self, function: str, source: str | Path | None = None) -> tuple[TestRecord, str]:
        """The record and level of one input function, or :class:`CorpusRecordError` naming why not."""

        if self.records is None:
            raise CorpusRecordError(
                "no corpus test records are configured for this run (--corpus-records), so no "
                "function has a reference to be judged against"
            )
        return self.records.for_function(function, source)

    def entry_for(self, function: str, source: str | Path | None = None) -> int | None:
        try:
            record, level = self.variant(function, source)
        except CorpusRecordError:
            return None
        return record.build(level).entry

    # -- judging -----------------------------------------------------------------

    def judge_result(self, result, module) -> RustVerdict:
        """The single-program path (``Decompiler._run_once``): one result, one or more samples."""

        samples = tuple(getattr(result, "binary_samples", ()) or ())
        name = samples[0] if len(samples) == 1 else str(getattr(module, "source_name", "") or "input")
        run = _ResultRun(name, result)
        verdict = self.judge_runs((run,), source=getattr(module, "source_name", ""), tool="run")
        functions = {
            key: publish_reading(reading, getattr(result, "knowledge", None), verdict.directory)
            for key, reading in verdict.functions.items()
        }
        return replace(verdict, functions=MappingProxyType(functions))

    def judge_runs(
        self,
        runs: Sequence[object],
        *,
        source: str = "",
        tool: str = "",
        levels: Sequence[str] | None = None,
    ) -> RustVerdict:
        """Judge every function program of one evaluation; ``levels`` narrows which levels are asked."""

        started = time.monotonic()
        threshold = readability_threshold()
        highest_rust = levels == HIGHEST_RUST
        wanted = LEVELS if levels is None or highest_rust else tuple(levels)
        prepared: list[tuple[object, FunctionReading, TestRecord | None, str]] = []
        tasks: list[tuple[int, str]] = []
        for run in runs:
            name = str(getattr(run, "function", ""))
            try:
                record, level = self.variant(name, source)
            except CorpusRecordError as error:
                prepared.append((run, read_levels(name, run, note=f"not judged: {error}"), None, ""))
                continue
            entry = record.build(level).entry
            reading = read_levels(name, run, entry=entry)
            reading = replace(reading, record=record.identifier, variant_level=level)
            prepared.append((run, reading, record, level))
            if reading.target is None:
                continue
            index = len(prepared) - 1
            chosen = wanted
            if highest_rust:
                top = next(
                    (each for each in reversed(LEVELS)
                     if reading.reading(each).emitted and reading.reading(each).language == "rust"),
                    None,
                )
                chosen = (top,) if top is not None else ()
            for each in chosen:
                if reading.reading(each).emitted:
                    tasks.append((index, each))
        findings: dict[tuple[int, str], tuple[object, object, str]] = {}
        # Readability: Oxidizer-eval grades a function's Rust levels together (DESIGN 18).
        # It reads the emitted text of the levels asked, never the oracle's answer, so the
        # two run side by side (DESIGN 20.213); until 2026-11-17 grading began only after
        # the last build and test had ended.
        graded: dict[tuple[int, str], tuple[object | None, str]] = {}
        grading: list[tuple[int, FunctionReading, TestRecord, str, dict[str, str]]] = []
        asked = set(tasks)
        for index, (run, reading, record, level) in enumerate(prepared):
            if record is None or reading.target is None:
                continue
            texts = {each: reading.reading(each).text for each in READABLE_LEVELS
                     if (index, each) in asked and reading.reading(each).emitted
                     and reading.reading(each).language == "rust"}
            if not texts:
                continue
            grading.append((index, reading, record, level, texts))
        if tasks:
            phase.note("oracle", tool=tool, levels=len(tasks), source=source)
            if grading:
                phase.note("readability", tool=tool, functions=len(grading), source=source)
            with (ThreadPoolExecutor(max_workers=min(self.jobs, len(tasks)), thread_name_prefix="rlcrafter-oracle") as pool,
                  ThreadPoolExecutor(max_workers=min(self.jobs, max(1, len(grading))),
                                     thread_name_prefix="rlcrafter-oxidizer") as graders):
                futures = {
                    key: pool.submit(self._judge_level, prepared[key[0]][1], prepared[key[0]][2], prepared[key[0]][3], key[1])
                    for key in tasks
                }
                gradings = {index: graders.submit(self.grade_readability, reading, record, level, texts)
                            for index, reading, record, level, texts in grading}
                for key, future in futures.items():
                    findings[key] = future.result()
                for index, future in gradings.items():
                    for each, outcome in future.result().items():
                        graded[(index, each)] = outcome
        functions: dict[str, FunctionReading] = {}
        for index, (run, reading, record, level) in enumerate(prepared):
            if record is None or reading.target is None:
                functions[reading.function] = reading
                continue
            updated: dict[str, LevelReading] = {}
            source_text: str | None = None
            for each in LEVELS:
                item = reading.reading(each)
                found = findings.get((index, each))
                if found is not None:
                    oracle, _score, _not_scored = found
                    score, not_scored = graded.get((index, each), (None, ""))
                    item = replace(item, oracle=oracle, readability=score, not_scored=not_scored)
                    if each in READABLE_LEVELS and item.emitted and item.language == "rust":
                        # Our Rust reading beside the harness (DESIGN 18.5): taken for every emitted
                        # Rust level, ground truth or not; a fault in it is named, never a verdict.
                        from ..oracle import rust_reading as rust

                        try:
                            if source_text is None:
                                source_text = rust.source_function_text(record)
                            item = replace(item, rust_reading=rust.reading(item.text, source_text))
                        except Exception as error:  # noqa: BLE001 - the reading is a report, not a judgement
                            item = replace(item, rust_reading=rust.RustReading(
                                values={}, source={}, notes=(f"not taken: {type(error).__name__}: {error}",)))
                elif item.emitted:
                    item = replace(item, not_judged=f"{each} was not asked on this call")
                updated[each] = item
            functions[reading.function] = replace(reading, levels=updated, judged=True)
        verdict = RustVerdict(
            functions=MappingProxyType(functions),
            directory=str(self.directory),
            seconds=round(time.monotonic() - started, 1),
            threshold=threshold,
            tool=tool,
        )
        self.prune()
        return verdict

    def grade_readability(self, reading: FunctionReading, record: TestRecord, level_name: str,
                          texts: Mapping[str, str]) -> dict[str, tuple[object | None, str]]:
        """Grade the text in hand for both check and get_readability_score, without running an oracle.

        Both callers use the same prepared reference, Cargo fallback, instrument
        policy and named failures. The pinned harness still grades each call.
        """

        if not self.readability:
            return {each: (None, "the readability instrument is off for this run") for each in texts}

        build = record.build(level_name)
        symbol = next((reading.reading(each).symbol for each in texts if reading.reading(each).symbol), "")
        dataset = Path(record.path).resolve().parent.parent.name if record.path else "corpus"
        try:
            with readability_slots():
                ground_truth = build.oxidizer
                if not ground_truth and record.cargo is not None:
                    from ..oracle.cargo_readability import prepare
                    ground_truth = prepare(record,level_name,self.directory.parent/'oxidizer-reference')
                if not ground_truth:
                    raise OxidizerEvalError("the record names no Oxidizer-eval ground truth for this level "
                                            "(prepare_rust_corpus.py oxidizer writes it)")
                scored = score_levels(dict(texts), stripped=build.elf, ground_truth=ground_truth, entry=build.entry,
                                      symbol=symbol, tag=f"{dataset}-{level_name}")
        except (OxidizerEvalError, OSError) as error:
            why = readability_failure(error)
            return {each: (None, why) for each in texts}
        return {each: ((scored[each], "") if each in scored else (None, "the harness returned no grade for this level"))
                for each in texts}

    def _judge_level(self, reading: FunctionReading, record: TestRecord, level_name: str, level: str):
        """One level of one function: the oracle's result (readability is graded per function, after)."""

        from ..oracle.rust import RustOracleError

        item = reading.reading(level)
        emission = LevelEmission(
            level=level, language=item.language or "rust",
            function=item.function, text=item.text, counts=dict(item.counts), symbol=item.symbol,
            function_plan=dict(item.function_plan),
            rust_items=dict(item.rust_items),
        )
        try:
            oracle = self.oracle.check(emission, record.reference(level_name), level=level,
                                       timeout_seconds=self.timeout)
        except (RustOracleError, CorpusRecordError) as error:
            from ..oracle.rust import RustOracleResult

            oracle = RustOracleResult(
                level=level, language=emission.language, symbol=emission.symbol, verdict="refused",
                compiled=False, errors=(), warnings=(), tests=(), summary={"cases": 0},
                commands=(), cause="harness", reason=f"the oracle could not be asked: {error}",
            )
        return oracle, None, ""

    # -- run directories -----------------------------------------------------------

    def prune(self) -> list[str]:
        """Keep the newest ``keep`` finished run directories of this track; return what was removed.

        Any lane's evaluation may prune while others judge (DESIGN 20.56): only run
        directories are candidates, here and under the context probes' root, and one a
        check holds (``oracle/inflight.py``) is neither removed nor counted. The shared
        Cargo build cache and the target-test coverage stay.
        """

        removed: list[str] = []
        with self._prune_lock:
            for directory in (self.directory, self.directory / CONTEXT_PROBES):
                try:
                    entries = [path for path in directory.iterdir()
                               if path.is_dir() and RUN_DIRECTORY.fullmatch(path.name)]
                except OSError:
                    continue
                # Read after the listing: a directory created since is not a candidate.
                busy = inflight.held()
                entries = [path for path in entries if inflight.key(path) not in busy]
                entries.sort(key=lambda path: _mtime(path), reverse=True)
                for path in entries[self.keep:]:
                    # Held by a check of the other process (DESIGN 20.107): not a candidate.
                    claim = inflight.claim(path)
                    if claim is None:
                        continue
                    try:
                        shutil.rmtree(path)
                        removed.append(path.relative_to(self.directory).as_posix())
                    except OSError:
                        continue
                    finally:
                        inflight.release(path, claim)
        return removed


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("._") or "default"


@dataclass(frozen=True)
class _ResultRun:
    """A single program's result in the shape of one fan-out run."""

    function: str
    result: object
    error: object = None
    function_id: int | None = None

    @property
    def facts(self):
        return getattr(self.result, "knowledge", None)


# --------------------------------------------------------------------------
# Publishing what was found into each function's own program.


def _derivation(reading: FunctionReading, directory: str, detail: str, parents: tuple[str, ...] = ()) -> Derivation:
    return Derivation("oracle", source=directory, parents=parents, detail=detail)


_INSTRUMENT_VERDICTS = {"passed": "pass", "failed": "fail", "unfinished": "unfinished",
                        "compile_error": "refused", "refused": "refused"}


def publish_reading(reading: FunctionReading, knowledge, directory: str) -> FunctionReading:
    """Land one function's findings in its own knowledge base; the readings carry the fact ids."""

    if knowledge is None:
        return reading
    updated: dict[str, LevelReading] = {}
    for level, item in reading.levels.items():
        oracle = item.oracle
        if oracle is None:
            updated[level] = item
            continue
        ids: list[str] = []
        status = "ok" if oracle.compiled else ("refused" if oracle.verdict == "refused" and not oracle.errors else "error")
        compiler = f"rustc {rust_toolchain()} ({level})"
        returncode = 0 if oracle.compiled else (None if status == "refused" else 1)
        crate = str(Path(oracle.directory) / "candidate.rs") if oracle.directory else ""
        compile_row = ("oracle_compile", status, compiler, returncode, "", crate)
        compile_id = _add(knowledge, compile_row, _derivation(reading, directory, oracle.reason or status))
        if compile_id:
            ids.append(compile_id)
        for index, diagnostic in enumerate((*oracle.errors, *oracle.warnings)):
            row = ("oracle_compile_diagnostic", index, diagnostic.level, f"{level}:{diagnostic.part}",
                   int(diagnostic.line), int(diagnostic.column), diagnostic.message, diagnostic.code)
            identifier = _add(knowledge, row, _derivation(reading, directory, diagnostic.message,
                                                          (compile_id,) if compile_id else ()))
            if identifier:
                ids.append(identifier)
        cases = int(oracle.summary.get("cases", 0) or 0)
        instrument_row = ("oracle_instrument", "shipped_tests", f"{reading.function}@{level}",
                          _INSTRUMENT_VERDICTS.get(oracle.verdict, "refused"), cases,
                          int(oracle.elapsed_ms), oracle.reason or oracle.verdict)
        identifier = _add(knowledge, instrument_row, _derivation(reading, directory, oracle.reason,
                                                                 (compile_id,) if compile_id else ()))
        if identifier:
            ids.append(identifier)
        run_row = ("oracle_run", oracle.verdict, f"{reading.function}@{level}", oracle.directory)
        identifier = _add(knowledge, run_row, _derivation(reading, directory, oracle.reason))
        if identifier:
            ids.append(identifier)
        updated[level] = replace(item, fact_ids=tuple(ids))
    return replace(reading, levels=updated)


def _add(knowledge, row: tuple, provenance: Derivation) -> str | None:
    relation, *values = row
    try:
        knowledge.add(relation, *values, provenance=provenance)
        return knowledge.identifier(relation, tuple(values))
    except (EngineError, TypeError, ValueError, AttributeError):
        return None


def _publish(verdict: RustVerdict, emission) -> RustVerdict:
    """Land each function's findings in the program it is about; the verdict carries the fact ids."""

    if verdict is None or emission is None:
        return verdict
    knowledge_of: dict[str, object] = {}
    for run in getattr(emission, "runs", ()) or ():
        base = getattr(run, "facts", None)
        if base is not None:
            knowledge_of[str(run.function)] = base
    if not knowledge_of and len(verdict.functions) == 1:
        only = next(iter(verdict.functions))
        knowledge_of[only] = getattr(emission.result, "knowledge", None)
    functions = {
        name: publish_reading(reading, knowledge_of.get(name), verdict.directory)
        for name, reading in verdict.functions.items()
    }
    return replace(verdict, functions=MappingProxyType(functions))


# --------------------------------------------------------------------------
# The boundary the tools call.


@dataclass(frozen=True)
class Judgement:
    """What asking the oracle about one emission produced."""

    # Whether the oracle was actually run.  False carries `reason`, and a
    # reason is never a verdict: "no oracle is configured" and "every case
    # passed" are opposite answers that a bare None cannot tell apart.
    asked: bool
    verdict: RustVerdict | None = None
    # The harness itself failing, already decoded into an engine error the
    # issue layer can report.  Never the candidate's fault, never a traceback.
    error: EngineError | None = None
    seconds: float = 0.0
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.verdict is not None and self.error is None


def judge(
    oracle,
    module,
    emission,
    *,
    tool: str,
    source_name: str = "",
    diagnostic: bool = False,
    diagnose_all: bool = False,
    levels: Sequence[str] | None = None,
) -> Judgement:
    """Ask the configured judge about one emission, and decode every answer.

    ``levels`` narrows the levels asked (``try_oracle(level=)``); by default
    every level that emitted is asked.  ``diagnostic`` and ``diagnose_all``
    are the C oracle's diagnosis switches and change nothing here.
    """

    del diagnostic, diagnose_all
    if oracle is None:
        return Judgement(False, reason="no oracle is configured for this run")
    if emission is None:
        return Judgement(False, reason="nothing emitted, so there is no candidate for the oracle to judge")
    judge_runs = getattr(oracle, "judge_runs", None)
    if not callable(judge_runs):
        return Judgement(
            False,
            reason=f"the configured oracle ({type(oracle).__name__}) does not judge per-level emissions",
        )
    runs = tuple(getattr(emission, "runs", ()) or ())
    if not runs:
        result = emission.result
        samples = tuple(getattr(result, "binary_samples", ()) or ())
        name = samples[0] if len(samples) == 1 else str(source_name or getattr(module, "source_name", "") or "input")
        runs = (_ResultRun(name, result),)
    started = time.monotonic()
    try:
        verdict = judge_runs(runs, source=source_name or getattr(module, "source_name", ""), tool=tool, levels=levels)
    except (OSError, RuntimeError, ValueError) as error:
        # The harness's own environment, not a verdict and not the candidate.
        return Judgement(
            True,
            error=EngineError(
                f"oracle: the harness could not run on this node: {type(error).__name__}: {error}. "
                "This is the oracle's own environment (its run directory, its toolchain), not a "
                "statement about the emitted text and not something a rule edit can move."
            ),
            seconds=round(time.monotonic() - started, 1),
        )
    verdict = _publish(verdict, emission)
    return Judgement(True, verdict=verdict, seconds=round(time.monotonic() - started, 1))


def coverage(verdict: RustVerdict, *, emitted: int, total: int, refused: int) -> dict[str, object]:
    """What the oracle looked at, beside what it found: per level, how many functions got how far."""

    if not isinstance(verdict, RustVerdict):
        return {"note": "no per-level verdict"}
    per_level: dict[str, dict[str, int]] = {}
    for level in LEVELS:
        counts = {"emitted": 0, "refused": 0, "no_rows": 0, "compiled": 0, "tests_passed": 0,
                  "readability_scored": 0, "passed": 0}
        for reading in verdict.functions.values():
            item = reading.reading(level)
            counts[item.state] = counts.get(item.state, 0) + 1
            if item.compiled:
                counts["compiled"] += 1
            if item.tests_passed:
                counts["tests_passed"] += 1
            if item.readability is not None:
                counts["readability_scored"] += 1
            if item.passed(verdict.threshold):
                counts["passed"] += 1
        per_level[level] = counts
    judged = [reading for reading in verdict.functions.values() if reading.judged]
    highest: dict[str, int] = {}
    for reading in judged:
        top = reading.highest_passed(verdict.threshold) or "none"
        highest[top] = highest.get(top, 0) + 1
    return {
        "functions_emitted": emitted,
        "functions_total": total,
        "functions_refused": refused,
        "functions_judged": len(judged),
        "per_level": per_level,
        "highest_level_passed": highest,
        "readability_threshold": verdict.threshold,
        "note": (
            f"{len(judged)} of {total} function(s) had a test record to be judged against. A level "
            "passes when it emitted, compiled (warnings never block) and every unit-test case "
            "passed. Readability is reported for Rust and "
            + (f"is a condition where this run's bar is {verdict.threshold}"
               if verdict.threshold > 0 else "is a condition nowhere: this run sets no bar")
            + ". Clean is decided from the Rust verdict; episode rotation uses the function goal."
        ),
    }


__all__ = [
    "FunctionReading",
    "GATE_LEVEL",
    "HIGHEST_RUST",
    "Judgement",
    "LevelReading",
    "READABLE_LEVELS",
    "RustJudge",
    "RustVerdict",
    "coverage",
    "judge",
    "publish_reading",
    "read_levels",
    "readability_gates",
    "readability_threshold",
    "run_levels",
]
