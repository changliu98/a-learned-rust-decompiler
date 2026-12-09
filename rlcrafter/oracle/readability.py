"""The Rust readability instrument (DESIGN.md 3.10, decision 6).

Three measurements, reported apart and combined only for the acceptance
score.  :func:`score` takes the candidate's text and its source's text; with
``function`` it measures one function item of each, otherwise each whole
text.  ``level`` (a ladder step) and ``rustc_level`` (the variant's
optimization level, 0-3) are recorded, not used: the metrics are read per
variant (DESIGN.md open issue 9), never adjusted.

1. **Fidelity to the source** (:class:`Fidelity`).  Every score is
   ``1 / (d + 1)`` with ``d = |candidate - source|``, the curve of
   :func:`rlcrafter.readability.fidelity`: 1.0 exactly at the source, the
   direction given and never the destination.  ``mean`` is the unweighted
   mean of nine fixed metrics (``MEAN_METRICS``, scored in ``metrics``),
   none ever dropped:

   - ``cyclomatic_complexity``, ``lines``, ``variables``, ``operators``
     (conciseness, Oxidizer-eval's four, defined natively below);
   - ``matched_strings``, ``matched_calls``, ``matched_macros``: the
     fraction of the source's items, by text or name with multiplicity
     (multiset intersection over the source's count), present in the
     candidate.  The source's own value is 1.0, so ``d = 1 - fraction`` and
     the score runs from 0.5 to 1.0, as R2I's proportions do.  A source with
     none of an item has nothing to match: the fraction is 1.0;
   - ``extraneous_calls``: the candidate's calls not in the source (multiset
     difference, by name); the source's value is 0;
   - ``constructs``, one aggregate for the construct histogram, where idiom
     is measured: ``d`` is the L1 distance ``construct_distance``, the sum of
     ``|candidate count - source count|`` over its entries.  The entries are
     ``construct:<kind>`` for each kind (``for``, ``while``, ``loop``,
     ``match``, ``if``, ``if_let``, ``while_let``, ``try``, ``closure``,
     ``let_mut``, ``return``, ``break_labeled``, ``continue_labeled``),
     ``construct:method_call:<name>`` for each method the source calls, and
     ``construct:method_call:*`` for the candidate's calls of methods the
     source never calls (source value 0); the method entries are fixed by
     the source, never by the candidate.

   ``scores`` keeps every underlying entry's own score (the eight plain
   metrics and each histogram entry), and ``differing`` names the entries
   where the two sides differ; both are for readers, not the mean.

   Why the mean is over a fixed nine: the histogram has one entry per kind
   and dominated both rules tried on the M4 check's pairs.  The mean of all
   entries, none dropped, scored the state-machine floor 0.639 against gcd,
   lifted by the kinds both sides hold at zero; the mean of the differing
   entries only, R2I's rule (:func:`rlcrafter.readability.index`), scored a
   gcd with needless ``let mut`` 0.233, below that floor at 0.338.  Gotos
   are zero by construction (Rust has none) and are not a metric.

2. **Lint density** (:class:`LintDensity`), no reference needed: warnings per
   line of the candidate (of the selected function: warnings whose primary
   span lies in it, over its lines).  rustc is ``rustup run <toolchain> rustc``
   with ``LINT_FLAGS``; clippy is the same toolchain's ``clippy-driver``
   with the same flags when that component is installed, else the
   ``clippy-driver`` on ``PATH``, and ``clippy_version`` records which.  The
   clippy run repeats rustc's lints, so only its ``clippy::`` diagnostics
   count there.  Compile errors never count (``errors`` records them); a
   ``clippy::`` lint that is deny-by-default (the correctness group) is a
   lint, not a compile error, and counts.  ``dead_code`` is excluded and
   listed apart: a function compiled alone as a library is never used,
   whatever it says.  ``total = rustc + clippy``.

3. **Floor counts** (``floor_counts``), the candidate's alone: ``unsafe``
   blocks and fns, raw dereferences, ``as`` casts, ``wrapping_*``,
   ``checked_*``, ``overflowing_*``, ``transmute`` and ``clone`` calls,
   labeled breaks, state-machine arms.

**Acceptance** is the fidelity mean discounted by lint density::

    acceptance = fidelity.mean * 1 / (1 + lint_density.total)

so a candidate identical to a lint-free source scores 1.0, one warning per
line halves the score, and the floor counts never enter it (they say what
the source-relative metrics cannot).  The bar it is held to is calibrated on
the corpus, as ``calibrate_r2i_bar.py`` did for C (DESIGN.md 3.10).

The measurements come from ``tools/rustmetrics`` (syn), built on first use
with ``cargo build --release --locked --offline`` from the crates vendored
in ``tools/rustmetrics/vendor/`` (its ``.cargo/config.toml`` replaces
crates.io), so neither the build nor the scoring needs the network.  Its
definitions, which this module restates and scores:

- cyclomatic complexity: 1 per function item, plus one per ``if`` (``if
  let``, ``else if``), ``while`` (``while let``), ``for``, ``loop``, ``&&``,
  ``||`` and ``?``, plus each ``match``'s arms beyond the first;
- lines: lines holding something other than whitespace and comments, from
  the signature (outer attributes and doc comments excluded) to the closing
  brace;
- variables: identifiers bound by ``let`` patterns plus by parameter
  patterns (``self`` is one); ``for``, closure, ``match``-arm and ``if let``
  bindings are not counted;
- operators: binary operators, compound assignments, ``=``, ``as`` casts and
  unary ``-``, ``!``, ``*`` (borrows, ranges, indexing and ``?`` are not);
- string literals: unescaped values of ``"..."`` and ``r"..."`` literals,
  macro arguments included; calls: a call's callee path's last segment and a
  method call's name; macros: the macro path's last segment;
- raw dereference: ``*`` applied, inside an ``unsafe`` block or ``unsafe
  fn``, to a path, a cast, or pointer arithmetic (``*p.add(i)``);
  state-machine arms: the arms of a ``match`` that is a ``loop``'s whole
  body, scrutinizes an identifier, and assigns it in its arms.

A text that does not parse, a function that is not there, or a toolchain
that does not run raises :class:`ReadabilityError` with a message naming
which; no raw tool output reaches the caller undecoded.
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import tempfile
import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..emit import LEVELS

__all__ = [
    "VERSION",
    "MEAN_METRICS",
    "CONSTRUCTS",
    "FLOOR",
    "LINT_FLAGS",
    "Fidelity",
    "LintDensity",
    "LintWarning",
    "Readability",
    "ReadabilityError",
    "measure",
    "measure_lints",
    "score",
]

VERSION = "rlcrafter-rust-readability-v1"

TOOL_DIRECTORY = Path(__file__).resolve().parents[2] / "tools" / "rustmetrics"
TOOL_TARGET = Path(os.environ.get("RLCRAFTER_RUSTMETRICS_TARGET", str(TOOL_DIRECTORY / "target")))
TOOL_BINARY = Path(os.environ["RLCRAFTER_RUSTMETRICS_BIN"]) if os.environ.get("RLCRAFTER_RUSTMETRICS_BIN") else TOOL_TARGET / "release" / "rustmetrics"
TOOL_SCHEMA = "rlcrafter.rustmetrics.v1"

from ..toolchain import rust_toolchain

RUSTC_TOOLCHAIN = rust_toolchain()
LINT_FLAGS: tuple[str, ...] = (
    "--edition",
    "2021",
    "--crate-type",
    "lib",
    "--emit=metadata",
    "-W",
    "warnings",
    "--error-format=json",
)
# Raised by any function compiled alone as a library, whatever it says.
EXCLUDED_LINTS = frozenset({"dead_code"})

CONCISENESS: tuple[str, ...] = ("cyclomatic_complexity", "lines", "variables", "operators")
# The nine metrics the fidelity mean is over, fixed and never dropped.
MEAN_METRICS: tuple[str, ...] = CONCISENESS + (
    "matched_strings",
    "matched_calls",
    "extraneous_calls",
    "matched_macros",
    "constructs",
)
CONSTRUCTS: tuple[str, ...] = (
    "for",
    "while",
    "loop",
    "match",
    "if",
    "if_let",
    "while_let",
    "try",
    "closure",
    "let_mut",
    "return",
    "break_labeled",
    "continue_labeled",
)
FLOOR: tuple[str, ...] = (
    "unsafe_blocks",
    "unsafe_fns",
    "raw_derefs",
    "as_casts",
    "wrapping_calls",
    "checked_calls",
    "overflowing_calls",
    "transmute_calls",
    "clone_calls",
    "labeled_breaks",
    "state_machine_arms",
)

_TOOL_TIMEOUT = 60
_COMPILER_TIMEOUT = 300
_BUILD_TIMEOUT = 1800


class ReadabilityError(RuntimeError):
    """The instrument could not measure, and the message says why."""


@dataclass(frozen=True)
class Fidelity:
    """``1 / (d + 1)`` against the source, and the mean of the nine metrics.

    ``metrics`` holds the nine scores of ``MEAN_METRICS`` and ``mean`` is
    their unweighted mean.  ``scores``, ``candidate`` and ``source`` hold every
    underlying entry (the eight plain metrics and each construct-histogram
    entry), ``differing`` the entries where the two sides differ, and
    ``construct_distance`` the L1 distance the ``constructs`` metric scores.
    """

    scores: Mapping[str, float]
    candidate: Mapping[str, float]
    source: Mapping[str, float]
    differing: tuple[str, ...]
    construct_distance: float
    metrics: Mapping[str, float]
    mean: float

    @property
    def costs(self) -> tuple[tuple[str, float], ...]:
        """The metrics below 1.0 with what each takes off the mean, worst first."""

        share = 1.0 / len(self.metrics)
        missed = [(name, share * (1.0 - value)) for name, value in self.metrics.items() if value < 1.0]
        return tuple(sorted(missed, key=lambda item: -item[1]))


@dataclass(frozen=True)
class LintWarning:
    """One counted (or excluded) diagnostic, decoded."""

    tool: str  # "rustc" or "clippy"
    code: str  # the lint name, e.g. "unused_mut" or "clippy::needless_range_loop"
    line: int  # 1-based line of the primary span in the candidate, 0 if none
    message: str


@dataclass(frozen=True)
class LintDensity:
    """Warnings per line of the candidate (or of the selected function)."""

    rustc: float
    clippy: float
    total: float
    lines: int
    warnings: tuple[LintWarning, ...]
    excluded: tuple[LintWarning, ...]
    errors: int
    rustc_version: str
    clippy_version: str


@dataclass(frozen=True)
class Readability:
    """The three measurements of DESIGN.md 3.10 and the acceptance score."""

    version: str
    level: str
    rustc_level: int
    function: str | None
    fidelity: Fidelity
    lint_density: LintDensity
    floor_counts: Mapping[str, int]
    acceptance: float
    # The tool's two JSON documents: {"candidate": ..., "source": ...}.
    details: Mapping[str, object] = field(repr=False)


# --- the measuring tool --------------------------------------------------------

_BUILD_LOCK = threading.Lock()


def _tool_is_stale() -> bool:
    if os.environ.get("RLCRAFTER_RUSTMETRICS_BIN"):
        return False
    built = TOOL_BINARY.stat().st_mtime
    inputs = [TOOL_DIRECTORY / "Cargo.toml", TOOL_DIRECTORY / "Cargo.lock"]
    inputs += sorted((TOOL_DIRECTORY / "src").glob("*.rs"))
    return any(path.is_file() and path.stat().st_mtime > built for path in inputs)


def _ensure_tool(*, current_sources: bool = False) -> Path:
    """The rustmetrics binary, built first if it is missing or older than its sources."""

    with _BUILD_LOCK:
        binary = TOOL_TARGET / "release" / "rustmetrics" if current_sources else TOOL_BINARY
        inputs = [TOOL_DIRECTORY / "Cargo.toml", TOOL_DIRECTORY / "Cargo.lock", *(TOOL_DIRECTORY / "src").glob("*.rs")]
        stale = (any(path.stat().st_mtime > binary.stat().st_mtime for path in inputs)
                 if current_sources and binary.is_file() else _tool_is_stale() if binary.is_file() else True)
        if binary.is_file() and not stale:
            return binary
        cargo = shutil.which("cargo")
        if cargo is None:
            raise ReadabilityError(
                "tools/rustmetrics is not built and no `cargo` is on PATH; build it from "
                "tools/rustmetrics with `cargo build --release --locked --offline`"
            )
        # From the tool's own directory: cargo finds .cargo/config.toml (crates.io
        # replaced by vendor/) by walking up from its working directory, never
        # from --manifest-path.  --offline: the vendored crates are the only source.
        command = [
            cargo,
            "build",
            "--release",
            "--locked",
            "--offline",
            "--quiet",
            "--manifest-path",
            str(TOOL_DIRECTORY / "Cargo.toml"),
            "--target-dir",
            str(TOOL_TARGET),
        ]
        try:
            built = subprocess.run(
                command, cwd=TOOL_DIRECTORY, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=_BUILD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise ReadabilityError(
                f"building tools/rustmetrics took longer than {_BUILD_TIMEOUT} s"
            ) from None
        if built.returncode != 0 or not binary.is_file():
            tail = "\n".join(built.stderr.strip().splitlines()[-15:])
            raise ReadabilityError(
                f"building tools/rustmetrics failed (cargo exit {built.returncode}):\n{tail}"
            )
        return binary


def measure(text: str, *, role: str = "text", current_sources: bool = False) -> dict:
    """The tool's JSON document for one Rust text (``role`` names it in errors)."""

    binary = _ensure_tool(current_sources=current_sources)
    try:
        run = subprocess.run(
            [str(binary), "-"], input=text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TOOL_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise ReadabilityError(f"rustmetrics took longer than {_TOOL_TIMEOUT} s on the {role}") from None
    if run.returncode != 0:
        raise ReadabilityError(
            f"rustmetrics failed on the {role} (exit {run.returncode}): {run.stderr.strip()[:500]}"
        )
    try:
        document = json.loads(run.stdout)
    except json.JSONDecodeError as error:
        raise ReadabilityError(f"rustmetrics printed no JSON document for the {role}: {error}") from None
    if not isinstance(document, dict) or document.get("schema") != TOOL_SCHEMA:
        raise ReadabilityError(
            f"rustmetrics answered for the {role} with schema "
            f"{document.get('schema') if isinstance(document, dict) else None!r}, "
            f"expected {TOOL_SCHEMA!r}; rebuild tools/rustmetrics"
        )
    problem = document.get("parse_error")
    if problem:
        raise ReadabilityError(
            f"the {role} does not parse as Rust (line {problem.get('line')}, "
            f"column {problem.get('column')}): {problem.get('message')}"
        )
    return document


def _select(document: Mapping, function: str | None, role: str) -> dict:
    """The measured unit: the named function item, or the whole text."""

    if function is None:
        whole = document["file"]
        return {
            "name": None,
            "item_start_line": whole["start_line"],
            "end_line": whole["end_line"],
            "metrics": whole["metrics"],
        }
    items = document["functions"]
    found = [item for item in items if item["qualified_name"] == function]
    if not found:
        found = [item for item in items if item["name"] == function]
    if len(found) == 1:
        return found[0]
    present = ", ".join(item["qualified_name"] for item in items) or "none"
    if not found:
        raise ReadabilityError(
            f"the {role} has no function item named {function!r}; its function items: {present}"
        )
    raise ReadabilityError(
        f"the {role} has {len(found)} function items named {function!r} "
        f"({', '.join(item['qualified_name'] for item in found)}); name one by its qualified name"
    )


# --- fidelity --------------------------------------------------------------------


def _matched_fraction(candidate: list, source: list) -> float:
    wanted = Counter(source)
    total = sum(wanted.values())
    if total == 0:
        return 1.0
    return sum((Counter(candidate) & wanted).values()) / total


def _extraneous(candidate: list, source: list) -> int:
    return sum((Counter(candidate) - Counter(source)).values())


def _fidelity(candidate: Mapping, source: Mapping) -> Fidelity:
    mine: dict[str, float] = {}
    target: dict[str, float] = {}
    for name in CONCISENESS:
        mine[name] = float(candidate[name])
        target[name] = float(source[name])
    mine["matched_strings"] = _matched_fraction(candidate["string_literals"], source["string_literals"])
    mine["matched_calls"] = _matched_fraction(candidate["calls"], source["calls"])
    mine["extraneous_calls"] = float(_extraneous(candidate["calls"], source["calls"]))
    mine["matched_macros"] = _matched_fraction(candidate["macros"], source["macros"])
    target.update(matched_strings=1.0, matched_calls=1.0, extraneous_calls=0.0, matched_macros=1.0)
    for kind in CONSTRUCTS:
        mine[f"construct:{kind}"] = float(candidate["constructs"][kind])
        target[f"construct:{kind}"] = float(source["constructs"][kind])
    # One entry per method the source calls, and `*` for the candidate's calls
    # of methods the source never calls: the metric set is the source's, never
    # the candidate's, however many stray methods it calls.
    theirs_methods = source["constructs"]["method_call"]
    mine_methods = candidate["constructs"]["method_call"]
    for method in sorted(theirs_methods):
        mine[f"construct:method_call:{method}"] = float(mine_methods.get(method, 0))
        target[f"construct:method_call:{method}"] = float(theirs_methods[method])
    mine["construct:method_call:*"] = float(
        sum(count for method, count in mine_methods.items() if method not in theirs_methods)
    )
    target["construct:method_call:*"] = 0.0
    scores = {name: 1.0 / (abs(mine[name] - target[name]) + 1.0) for name in mine}
    differing = tuple(name for name in mine if mine[name] != target[name])
    # The mean is over nine fixed metrics, the histogram as one of them (the
    # module docstring says why): its d is the L1 distance over the entries.
    distance = sum(abs(mine[name] - target[name]) for name in mine if name.startswith("construct:"))
    metrics = {name: scores[name] for name in MEAN_METRICS if name != "constructs"}
    metrics["constructs"] = 1.0 / (distance + 1.0)
    mean = sum(metrics.values()) / len(metrics)
    return Fidelity(
        scores=scores,
        candidate=mine,
        source=target,
        differing=differing,
        construct_distance=distance,
        metrics=metrics,
        mean=mean,
    )


# --- lint density ------------------------------------------------------------------


def _run(command: list[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None,
         timeout: int = _COMPILER_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


@functools.lru_cache(maxsize=1)
def _rustc() -> tuple[tuple[str, ...], str]:
    """``rustup run <toolchain> rustc`` and its version, or a refusal naming why not."""

    rustup = shutil.which("rustup")
    if rustup is None:
        raise ReadabilityError(f"no `rustup` on PATH; lint density needs `rustup run {RUSTC_TOOLCHAIN} rustc`")
    command = (rustup, "run", RUSTC_TOOLCHAIN, "rustc")
    probe = _run([*command, "--version"], timeout=120)
    version = probe.stdout.strip()
    if probe.returncode != 0 or not version.startswith(f"rustc {RUSTC_TOOLCHAIN}"):
        raise ReadabilityError(
            f"`rustup run {RUSTC_TOOLCHAIN} rustc --version` answered {version or probe.stderr.strip()[:300]!r}; "
            f"lint density needs the pinned {RUSTC_TOOLCHAIN} toolchain"
        )
    return command, version


@functools.lru_cache(maxsize=1)
def _clippy() -> tuple[tuple[str, ...] | None, str]:
    """The clippy-driver to use and what it is.

    The pinned toolchain's own driver when its ``clippy`` component is
    installed (``rustup which`` finds it in the toolchain; ``rustup run`` alone
    would fall back to whatever ``clippy-driver`` is on PATH), else the one on
    PATH, else none.
    """

    rustup = shutil.which("rustup")
    if rustup is not None:
        located = _run([rustup, "which", "--toolchain", RUSTC_TOOLCHAIN, "clippy-driver"], timeout=120)
        if located.returncode == 0 and located.stdout.strip():
            command = (rustup, "run", RUSTC_TOOLCHAIN, "clippy-driver")
            probe = _run([*command, "--version"], timeout=120)
            if probe.returncode == 0 and probe.stdout.startswith("clippy"):
                return command, f"{probe.stdout.strip()} (rustup run {RUSTC_TOOLCHAIN} clippy-driver)"
    driver = shutil.which("clippy-driver")
    if driver is not None:
        probe = _run([driver, "--version"], timeout=120)
        if probe.returncode == 0 and probe.stdout.startswith("clippy"):
            return (driver,), f"{probe.stdout.strip()} ({driver}; not the {RUSTC_TOOLCHAIN} toolchain's)"
    return None, f"unavailable: no clippy-driver in the {RUSTC_TOOLCHAIN} toolchain or on PATH"


def _diagnostics(stderr: str) -> list[dict]:
    found = []
    for line in stderr.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            diagnostic = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(diagnostic, dict) and diagnostic.get("$message_type", "diagnostic") == "diagnostic":
            found.append(diagnostic)
    return found


def _primary_line(diagnostic: Mapping, file_name: str) -> int:
    spans = diagnostic.get("spans") or []
    for span in spans:
        if not span.get("is_primary"):
            continue
        # A span inside a macro's expansion is walked out to the call site.
        while span.get("file_name") != file_name and span.get("expansion"):
            span = span["expansion"]["span"]
        if span.get("file_name") == file_name:
            return int(span["line_start"])
    for span in spans:
        if span.get("file_name") == file_name:
            return int(span["line_start"])
    return 0


def _compile(command: tuple[str, ...], name: str, workdir: str) -> list[dict]:
    """Diagnostics of one lint compile; a compiler that did not run is refused."""

    env = dict(os.environ)
    for variable in ("CLIPPY_ARGS", "CARGO_MANIFEST_DIR", "CARGO_PRIMARY_PACKAGE"):
        env.pop(variable, None)
    env["CLIPPY_CONF_DIR"] = workdir  # an empty directory: clippy's defaults
    try:
        run = _run([*command, *LINT_FLAGS, name], cwd=workdir, env=env)
    except subprocess.TimeoutExpired:
        raise ReadabilityError(f"`{' '.join(command)}` took longer than {_COMPILER_TIMEOUT} s") from None
    diagnostics = _diagnostics(run.stderr)
    compiled_or_refused = run.returncode == 0 or (
        run.returncode == 1 and any(item.get("level") == "error" for item in diagnostics)
    )
    if not compiled_or_refused:
        rest = "\n".join(line for line in run.stderr.splitlines() if not line.lstrip().startswith("{"))
        raise ReadabilityError(
            f"`{' '.join(command)}` did not run on the candidate (exit {run.returncode}): {rest.strip()[:500]}"
        )
    return diagnostics


def _warning(tool: str, diagnostic: Mapping, file_name: str) -> LintWarning:
    code = (diagnostic.get("code") or {}).get("code") or ""
    return LintWarning(tool, code, _primary_line(diagnostic, file_name), str(diagnostic.get("message", "")))


def measure_lints(candidate_text: str, *, lines: int, span: tuple[int, int] | None = None) -> LintDensity:
    """Lint density of ``candidate_text`` over ``lines`` lines.

    ``span`` (first and last line, 1-based) keeps only the warnings whose
    primary span lies in it, for one function item of a larger text.
    """

    rustc, rustc_version = _rustc()
    clippy, clippy_version = _clippy()
    name = "candidate.rs"
    with tempfile.TemporaryDirectory(prefix="rlcrafter-lints-") as workdir:
        Path(workdir, name).write_text(candidate_text, encoding="utf-8")
        from_rustc = _compile(rustc, name, workdir)
        from_clippy = _compile(clippy, name, workdir) if clippy is not None else []

    def inside(warning: LintWarning) -> bool:
        return span is None or span[0] <= warning.line <= span[1]

    counted: list[LintWarning] = []
    excluded: list[LintWarning] = []
    errors = 0
    for diagnostic in from_rustc:
        level = diagnostic.get("level")
        if level == "error":
            if not str(diagnostic.get("message", "")).startswith("aborting due to"):
                errors += 1
            continue
        if level != "warning" or not diagnostic.get("spans"):
            continue  # notes, and the "N warnings emitted" summary
        warning = _warning("rustc", diagnostic, name)
        if not inside(warning):
            continue
        (excluded if warning.code in EXCLUDED_LINTS else counted).append(warning)
    rustc_count = len(counted)
    for diagnostic in from_clippy:
        code = (diagnostic.get("code") or {}).get("code") or ""
        if not code.startswith("clippy::") or diagnostic.get("level") not in {"warning", "error"}:
            continue
        warning = _warning("clippy", diagnostic, name)
        if inside(warning):
            counted.append(warning)
    clippy_count = len(counted) - rustc_count
    denominator = max(int(lines), 1)
    return LintDensity(
        rustc=rustc_count / denominator,
        clippy=clippy_count / denominator,
        total=len(counted) / denominator,
        lines=int(lines),
        warnings=tuple(sorted(counted, key=lambda item: (item.line, item.tool, item.code))),
        excluded=tuple(excluded),
        errors=errors,
        rustc_version=rustc_version,
        clippy_version=clippy_version,
    )


# --- the score -----------------------------------------------------------------------


def score(
    candidate_text: str,
    source_text: str,
    *,
    level: str,
    function: str | None = None,
    rustc_level: int = 0,
) -> Readability:
    """Score ``candidate_text`` against ``source_text``; see the module docstring.

    ``function`` names one function item (``gcd``, or ``Type::method`` when
    the bare name is ambiguous) measured in each text; without it each whole
    text is measured.
    """

    if level not in LEVELS:
        raise ReadabilityError(f"unknown level {level!r}; levels are {', '.join(LEVELS)}")
    if isinstance(rustc_level, bool) or rustc_level not in (0, 1, 2, 3):
        raise ReadabilityError(f"rustc_level must be an optimization level 0-3, not {rustc_level!r}")
    if function is not None and (not isinstance(function, str) or not function):
        raise ReadabilityError(f"function must be a function item's name, not {function!r}")
    candidate_document = measure(candidate_text, role="candidate")
    source_document = measure(source_text, role="source")
    candidate = _select(candidate_document, function, "candidate")
    source = _select(source_document, function, "source")

    fidelity = _fidelity(candidate["metrics"], source["metrics"])
    lines = int(candidate["metrics"]["lines"])
    span = None if function is None else (int(candidate["item_start_line"]), int(candidate["end_line"]))
    lint_density = measure_lints(candidate_text, lines=lines, span=span)
    floor_counts = {name: int(candidate["metrics"]["floor"][name]) for name in FLOOR}
    acceptance = fidelity.mean * (1.0 / (1.0 + lint_density.total))
    return Readability(
        version=VERSION,
        level=level,
        rustc_level=rustc_level,
        function=function,
        fidelity=fidelity,
        lint_density=lint_density,
        floor_counts=floor_counts,
        acceptance=acceptance,
        details={"candidate": candidate_document, "source": source_document},
    )
