"""The Rust oracle: one level's emission compiled with the pinned rustc and run on its shipped tests.

DESIGN.md 7.8: every level of the ladder is judged by the same
measurements -- emit, compile, unit tests, readability -- and this module
answers the middle two for one :class:`~rlcrafter.emit.LevelEmission`.
It is a boundary around tools, as ``oracle.py`` is for C: ``rustup run
<toolchain> rustc`` of the one toolchain (``rlcrafter/toolchain.py``: the
image's, the same rustc that built the corpus; DESIGN 17), and for LLVM IR
the ``llvm-as`` and ``clang`` of the LLVM major that rustc bundles.

How a level is compiled:

* Rust (``mir``, ``thir``, ``hir``, ``ast``): the candidate text is the
  first lines of a crate, followed by the trusted harness
  (``oracle_rust_harness``), compiled once with the variant's
  ``-C opt-level``, ``-C overflow-checks`` (and ``-C debug-assertions`` when
  the reference records one) and ``--error-format=json``.  Its diagnostics
  are decoded from rustc's JSON into the candidate's own line numbers.
* ``machine``: the same, for a crate carrying the function in
  ``global_asm!``; the harness declares the symbol ``extern "Rust"`` with the
  original signature (re-assembled code has the original ABI), and an
  assembler error is mapped from rustc's ``<inline asm>`` line back to the
  candidate line that wrote it.
* ``lir``: the image's ``llvm-as`` (emit), ``clang -c -O<level>`` (an object), then
  the harness crate alone, declaring the symbol ``extern "C"`` from the
  module's ``define`` line and linked with the object.

What a result claims.  ``compiled``: the crate (with the candidate in it, or
linked to it) built; warnings never make it false (DESIGN decision 8), they
are listed beside the errors.  ``tests``: every ``pub fn test_*()`` of the
reference's test module, each in its own process under a per-case time
limit, each with its own status -- ``passed`` (returned), ``failed`` (an
assertion of the test module panicked; ``assert_eq!``'s operands are
decoded), ``crashed`` (the panic began inside the candidate, or the process
died: a signal, an abort, an early exit), ``timed_out`` (killed at the
limit), ``not_run`` (never started: the run was refused, did not compile,
or the check's budget ran out first).  A pass is concrete evidence about
those cases, nothing more.

Refusals are by name and say why (``cause``): ``not_emitted`` (the emission
has refusals or no text), ``context`` (the candidate carries a crate
attribute, a macro definition or a file inclusion, which
cannot share the trusted crate), ``missing_definition`` (it does not define
the symbol the harness calls), ``signature_mismatch`` (the original's
typed bridge is unsupported: ``oracle_rust_harness.call_problems``;
the candidate is still compiled, its cases are not run), ``harness`` (the
trusted part did not build: a reference problem, never the candidate's),
``environment`` (a tool could not run; advisory).  Trusted code never
repairs the candidate, and no raw rustc, clang or Python error reaches a
reader undecoded.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import subprocess
import time
from typing import Mapping, Sequence
import uuid

from ..emit import LevelEmission
from ..limits import get as get_limit
from . import harness as harness
from .harness import HarnessText, RustSignature
from .inflight import holding

from ..toolchain import llvm_bin as _llvm_bin, llvm_tool, rust_toolchain

TOOLCHAIN = rust_toolchain()
DEFAULT_ROOT = "/tmp/rlcrafter-oracle-rust"
CRATE = "candidate.rs"  # the crate whose first lines are the candidate (rust, machine)
LLVM_SOURCE = "candidate.ll"
LLVM_CRATE = "harness.rs"  # the harness crate an LLVM candidate's object is linked into
BINARY = "harness"
STATUSES = ("passed", "failed", "crashed", "timed_out", "not_run")
CALL_CONTRACT = "rlcrafter.rust-oracle.typed-calls.v1"
TEST_CONTRACT = "rlcrafter.behavioral-tests.v3"
VERDICTS = ("passed", "failed", "unfinished", "compile_error", "refused", "compiled")
CAUSES = ("not_emitted", "context", "missing_definition", "signature_mismatch", "harness", "environment")
_TAIL = 4_000
_OPT_LEVELS = ("0", "1", "2", "3", "s", "z")


class RustOracleError(Exception):
    """The caller handed the oracle something it cannot be asked about (a configuration error)."""


@dataclass(frozen=True)
class Reference:
    """The private original a candidate is judged against; nothing here reaches the candidate.

    ``signature`` is the original's header as Rust source (``fn gcd(a: u64,
    b: u64) -> u64``), ``name`` the name it is called by.  ``tests`` is a
    Rust module of ``pub fn test_*()`` functions calling ``name``
    (HumanEvalPack's ``mod tests { use super::*; ... }`` with the ``#[test]``
    attributes removed); each function is one case.  ``prelude`` is Rust
    placed beside the original in the harness (the imports and items the
    test module reads through ``use super::*``).  ``opt_level``,
    ``overflow_checks`` and, when not rustc's default for the level,
    ``debug_assertions`` are the variant's build (DESIGN 3.2: the candidate is
    compiled with the reference's flags).
    """

    signature: str
    name: str
    tests: str
    opt_level: str
    overflow_checks: bool
    prelude: str = ""
    debug_assertions: bool | None = None

    def __post_init__(self) -> None:
        level = str(self.opt_level)
        if level not in _OPT_LEVELS:
            raise ValueError(f"opt_level must be one of {_OPT_LEVELS}, not {self.opt_level!r}")
        object.__setattr__(self, "opt_level", level)
        if not isinstance(self.overflow_checks, bool):
            raise ValueError("overflow_checks must be a bool (the variant's -C overflow-checks)")
        if self.debug_assertions is not None and not isinstance(self.debug_assertions, bool):
            raise ValueError("debug_assertions must be a bool or None")
        parsed = harness.parse_signature(self.signature)
        if parsed.name != self.name:
            raise ValueError(f"the signature names {parsed.name!r}, the reference {self.name!r}")
        if parsed.type_parameters or parsed.asynchronous or any(
                re.search(r"\bimpl\b", kind) for kind in (*parsed.parameters, parsed.result)):
            raise ValueError(f"{self.name} is generic, async or takes `impl Trait`; the harness calls one "
                             "monomorphic function through one function-pointer type")
        module, names = harness.test_module(self.tests)
        if not names:
            raise ValueError(f"the test module `{module}` has no `pub fn test_*()` function")
        if len(set(names)) != len(names):
            raise ValueError(f"the test module `{module}` defines a test function twice")

    @property
    def original(self) -> RustSignature:
        return harness.parse_signature(self.signature)

    @property
    def cases(self) -> tuple[str, ...]:
        return harness.test_module(self.tests)[1]

    def flags(self) -> tuple[str, ...]:
        """The variant's codegen flags, as rustc takes them."""
        flags = ("-C", f"opt-level={self.opt_level}",
                 "-C", f"overflow-checks={'on' if self.overflow_checks else 'off'}")
        if self.debug_assertions is not None:
            flags += ("-C", f"debug-assertions={'on' if self.debug_assertions else 'off'}")
        return flags


@dataclass(frozen=True)
class RustDiagnostic:
    """One compiler diagnostic, decoded.

    ``line`` and ``column`` are the candidate's own (1-based, from the
    primary span; an error whose primary span is in trusted text but which
    points into the candidate takes the candidate span it points at), 0 when
    it is about no candidate line.  ``part`` says where it is: ``candidate``,
    ``tests`` or ``harness`` (the trusted text), ``link`` (the linker), or
    ``toolchain`` (no span at all).  ``rendered`` is the tool's own text,
    whole.
    """

    level: str  # error | warning
    code: str  # E0308, unused_mut, -Woverride-module, "" when the tool names none
    message: str
    line: int
    column: int
    rendered: str
    part: str = "candidate"
    tool: str = "rustc"  # rustc | llvm-as | clang | linker


@dataclass(frozen=True)
class RustCase:
    """How one test function ended."""

    name: str
    status: str  # passed | failed | crashed | timed_out | not_run
    # The panic message whole (the assertion's, or the candidate's own when
    # it crashed), or why the case did not run or how the process ended.
    message: str = ""
    # assert_eq!/assert_ne! operands as the panic message prints them (Debug).
    left: str | None = None
    right: str | None = None
    # Where the panic began: "candidate line 8, column 17", "test module line
    # 3, column 9", or a std location; `line` is the candidate's own line
    # when it began in the candidate, `assertion` the test module's source
    # line when it began there.
    location: str = ""
    line: int = 0
    assertion: str = ""
    stdout: str = ""  # tails, the harness's protocol lines removed
    stderr: str = ""
    exit_status: int | None = None
    signal: str = ""
    elapsed_ms: int = 0

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise RustOracleError(f"unknown case status {self.status!r}; one of {STATUSES}")


@dataclass(frozen=True)
class RustCommand:
    """One command the oracle ran, exactly."""

    argv: tuple[str, ...]
    cwd: str
    returncode: int | None  # None: it did not finish (timed out) or could not start
    elapsed_ms: int
    environment: tuple[tuple[str, str], ...] = ()  # variables set beyond the inherited environment
    timed_out: bool = False

    @property
    def text(self) -> str:
        prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in self.environment)
        return (prefix + " " if prefix else "") + shlex.join(self.argv)


@dataclass(frozen=True, eq=False)
class RustOracleResult:
    """What the oracle found about one level's emission of one function."""

    level: str
    language: str
    symbol: str
    verdict: str  # passed | failed | unfinished | compile_error | refused
    compiled: bool
    errors: tuple[RustDiagnostic, ...]
    warnings: tuple[RustDiagnostic, ...]
    tests: tuple[RustCase, ...]
    summary: Mapping[str, int]
    commands: tuple[RustCommand, ...]
    cause: str = ""  # set when verdict == "refused"
    reason: str = ""
    # Whether the candidate declares a signature other than the original's
    # (an explicit typed value adapter may be supported; this is not a binary ABI certificate).
    signature_differs: bool = False
    candidate_signature: str = ""
    original_signature: str = ""
    advisory: bool = False  # the refusal is the environment's, nothing a rule edit moves
    notes: tuple[str, ...] = ()
    directory: str = ""
    elapsed_ms: int = 0
    phase: str = ""
    timings_ms: Mapping[str, int] = field(default_factory=dict)
    test_evidence: Mapping[str, object] = field(default_factory=dict)

    @property
    def compile_status(self) -> str:
        """Lack of a completed compilation is not a compiler rejection."""
        if self.compiled:
            return "pass"
        if self.verdict == "compile_error":
            return "fail"
        if self.verdict == "unfinished":
            return "timed_out"
        return "unknown"

    @property
    def test_status(self) -> str:
        if (self.verdict == "passed" and self.compiled and self.tests
                and all(case.status == "passed" for case in self.tests)):
            return "pass"
        if any(case.status in ("failed", "crashed") for case in self.tests):
            return "fail"
        if self.verdict == "unfinished" or self.summary.get("timed_out"):
            return "timed_out"
        return "unknown"

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise RustOracleError(f"unknown verdict {self.verdict!r}; one of {VERDICTS}")
        if self.verdict == "refused" and self.cause not in CAUSES:
            raise RustOracleError(f"a refusal needs a cause from {CAUSES}, not {self.cause!r}")

    def by_status(self, status: str) -> tuple[RustCase, ...]:
        return tuple(case for case in self.tests if case.status == status)


# --------------------------------------------------------------------------
# Decoding compiler output.

def _resolve(span: Mapping | None, crate: str) -> Mapping | None:
    """The span itself when it is in the crate file, else the macro call it expanded from."""
    while span is not None:
        if span.get("file_name") == crate:
            return span
        expansion = span.get("expansion") or {}
        span = expansion.get("span")
    return None


def _part(line: int, layout: HarnessText) -> str:
    if 1 <= line <= layout.candidate_lines:
        return "candidate"
    if layout.tests_first <= line <= layout.tests_last:
        return "tests"
    return "harness"


def _summary_record(record: Mapping) -> bool:
    if record.get("level") == "failure-note":
        return True
    if record.get("spans") or record.get("code"):
        return False
    return bool(re.match(r"aborting due to|\d+ warnings? emitted|warning: \d+ warnings? emitted|"
                         r"For more information about", str(record.get("message", ""))))


def _link_command_note(note: str) -> bool:
    return note.startswith("LC_ALL=") or '"-o"' in note or note.startswith('"cc"')


def _inline_asm_place(record: Mapping, asm_lines: Sequence[tuple[str, int]], candidate: str) -> tuple[int, int] | None:
    """The candidate line and column an assembler error names through ``<inline asm>:L:C``."""
    spans = [span for child in record.get("children") or () for span in child.get("spans") or ()
             if span.get("file_name") == "<inline asm>"]
    for span in spans:
        index = int(span.get("line_start") or 0) - 1
        text = (span.get("text") or [{}])[0].get("text", "")
        column = int(span.get("column_start") or 1)
        entry = asm_lines[index] if 0 <= index < len(asm_lines) else None
        if entry is None or entry[0].rstrip() != text.rstrip() or not entry[1]:
            matches = [row for row in asm_lines if row[1] and row[0].rstrip() == text.rstrip()]
            entry = matches[0] if matches else None
        if entry is None:
            continue
        source = candidate.split("\n")[entry[1] - 1] if entry[1] - 1 < candidate.count("\n") + 1 else ""
        found = source.find(text.strip()) if text.strip() else -1
        offset = len(text) - len(text.lstrip())
        return entry[1], (found + 1 + max(column - 1 - offset, 0)) if found >= 0 else 1
    return None


def decode_rustc(
    stderr: str,
    *,
    crate: str,
    layout: HarnessText,
    candidate: str = "",
    asm_lines: Sequence[tuple[str, int]] = (),
    failed: bool,
) -> tuple[list[RustDiagnostic], list[str]]:
    """rustc's ``--error-format=json`` output as diagnostics, plus any line that was not JSON."""
    found: list[RustDiagnostic] = []
    raw: list[str] = []
    for line in stderr.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            raw.append(line)
            continue
        if not isinstance(record, dict) or record.get("$message_type", "diagnostic") != "diagnostic":
            continue
        if _summary_record(record):
            continue
        level = str(record.get("level") or "")
        level = "error" if level.startswith("error") else level
        if level not in ("error", "warning"):
            continue
        code = str((record.get("code") or {}).get("code") or "")
        message = str(record.get("message") or "")
        rendered = str(record.get("rendered") or message)
        spans = sorted(record.get("spans") or (), key=lambda span: not span.get("is_primary"))
        resolved = [span for span in (_resolve(span, crate) for span in spans) if span is not None]
        primary = resolved[0] if resolved else None
        part, tool, number, column = "toolchain", "rustc", 0, 0
        if primary is not None:
            part = _part(int(primary.get("line_start") or 0), layout)
            if part == "candidate":
                number, column = int(primary["line_start"]), int(primary.get("column_start") or 0)
            else:
                pointing = [span for span in resolved if _part(int(span.get("line_start") or 0), layout) == "candidate"]
                if pointing:  # e.g. an unclosed delimiter, or a name the candidate also defines
                    part = "candidate"
                    number, column = int(pointing[0]["line_start"]), int(pointing[0].get("column_start") or 0)
        elif message.startswith("linking with"):
            notes = [str(child.get("message") or "") for child in record.get("children") or ()
                     if child.get("level") == "note"]
            output = [note for note in notes if not _link_command_note(note)]
            joined = "\n".join(output)
            findings = []
            for kind in ("undefined reference to", "multiple definition of"):
                names = list(dict.fromkeys(re.findall(rf"{kind} [`']([^'`]+)'", joined)))
                if names:
                    findings.append(f"{kind} " + ", ".join(f"`{name}`" for name in names))
            if findings:
                message = f"{message}: {'; '.join(findings)}"
            rendered = f"error: {record.get('message')}\n" + "".join(
                "  = note: " + note.rstrip().replace("\n", "\n          ") + "\n" for note in output)
            part, tool, code = "link", "linker", code or "link"
        else:
            place = _inline_asm_place(record, asm_lines, candidate) if asm_lines else None
            if place is not None:
                part, tool = "candidate", "assembler"
                number, column = place
        found.append(RustDiagnostic(level, code, message, number, column, rendered, part, tool))
    if failed and not any(row.level == "error" for row in found):
        text = "\n".join(raw).strip() or "rustc failed and printed nothing"
        found.append(RustDiagnostic("error", "", text.splitlines()[0], 0, 0, text, "toolchain", "rustc"))
    return found, raw


_TOOL_LINE = re.compile(
    r"^(?:(?:[^\s:]*/)?(?:llvm-as|clang|llc)(?:-\d+)?: )?(?:(?P<file>[^:\n]+?):(?P<line>\d+):(?P<column>\d+): )?"
    r"(?P<level>fatal error|error|warning|note): (?P<message>.*?)(?: \[(?P<flag>-W[^\]]+)\])?$"
)


def decode_llvm_tool(stderr: str, *, source: str, tool: str, failed: bool) -> list[RustDiagnostic]:
    """llvm-as or clang output as diagnostics; a ``candidate.ll`` location is the candidate's own line."""
    blocks: list[tuple[re.Match[str], list[str]]] = []
    orphans: list[str] = []
    for line in stderr.splitlines():
        match = _TOOL_LINE.match(line)
        if match and match["level"] != "note":
            blocks.append((match, [line]))
        elif blocks:
            blocks[-1][1].append(line)
        elif line.strip() and not re.match(r"\d+ (?:warning|error)s? generated\.", line.strip()):
            orphans.append(line)
    found: list[RustDiagnostic] = []
    for match, lines in blocks:
        level = "warning" if match["level"] == "warning" else "error"
        in_source = bool(match["file"]) and Path(match["file"]).name == source
        found.append(RustDiagnostic(
            level, match["flag"] or "", match["message"],
            int(match["line"]) if in_source else 0, int(match["column"]) if in_source else 0,
            "\n".join(line for line in lines if not re.match(r"\d+ (?:warning|error)s? generated\.", line.strip())),
            "candidate" if in_source else "toolchain", tool,
        ))
    if failed and not any(row.level == "error" for row in found):
        text = "\n".join(orphans).strip() or f"{tool} failed and printed nothing"
        found.append(RustDiagnostic("error", "", text.splitlines()[0], 0, 0, text, "toolchain", tool))
    return found


# --------------------------------------------------------------------------
# Reading one case's process.

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", '"': '"', "'": "'"}
_OPERANDS = re.compile(
    r"\Aassertion `left (?P<relation>==|!=) right` failed(?::[\s\S]*?)?\n  left: (?P<left>[^\n]*)\n right: "
    r"(?P<right>[^\n]*)\Z"
)


def debug_string(text: str, start: int = 0) -> tuple[str, int] | None:
    """A Rust ``{:?}`` string literal at ``text[start]``: its value and the index after it."""
    if start >= len(text) or text[start] != '"':
        return None
    out: list[str] = []
    i = start + 1
    while i < len(text):
        character = text[i]
        if character == '"':
            return "".join(out), i + 1
        if character == "\\" and i + 1 < len(text):
            following = text[i + 1]
            if following == "u" and text.startswith("{", i + 2):
                close = text.find("}", i + 3)
                if close < 0:
                    return None
                try:
                    out.append(chr(int(text[i + 3:close], 16)))
                except ValueError:
                    return None
                i = close + 1
                continue
            out.append(_ESCAPES.get(following, following))
            i += 2
            continue
        out.append(character)
        i += 1
    return None


def assertion_operands(message: str) -> tuple[str, str] | None:
    """``assert_eq!``/``assert_ne!``'s left and right operands, when the panic message carries them."""
    match = _OPERANDS.match(message)
    return (match["left"], match["right"]) if match else None


def _seconds(value: float) -> str:
    return f"{value:.1f}".removesuffix(".0")


def _first_error(errors: Sequence[RustDiagnostic]) -> str:
    """The first error in a reason: where it is and what it says."""
    first = next((row for row in errors if row.part == "candidate"), errors[0] if errors else None)
    if first is None:
        return "no error was decoded"
    where = f"line {first.line}" if first.line else first.part
    code = f"[{first.code}] " if first.code and first.tool == "rustc" else ""
    return f"the first, {where}: {code}{first.message}"


def _tail(text: str) -> str:
    if len(text) <= _TAIL:
        return text
    return f"[... {len(text) - _TAIL} earlier characters]\n" + text[-_TAIL:]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# --------------------------------------------------------------------------
# The oracle.

_DOCKER_FAILURE = re.compile(r"Cannot connect to the Docker daemon|Unable to find image|docker: |"
                             r"permission denied while trying to connect to the Docker daemon")
_TOOLCHAIN_FAILURE = re.compile(r"toolchain '[^']*' is not installed|error: no such command|"
                                r"could not exec the linker|linker `[^`]*` not found")


class _Run:
    """One check in progress: its directory, its budget and every command it ran."""

    def __init__(self, emission: LevelEmission, reference: Reference, budget: float, started: float):
        self.emission = emission
        self.reference = reference
        self.budget = budget
        self.started = started
        self.deadline = started + budget
        self.directory: Path | None = None
        self.nonce = ""
        self.commands: list[RustCommand] = []
        self.notes: list[str] = []
        self.errors: list[RustDiagnostic] = []
        self.warnings: list[RustDiagnostic] = []
        self.compiled = False
        self.signature_differs = False
        self.candidate_signature = ""

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def command(
        self, argv: Sequence[str], *, limit: float, environment: Mapping[str, str] | None = None,
    ) -> tuple[int | None, str, str]:
        """Run one tool in the run directory; ``(returncode, stdout, stderr)``, None when it did not finish."""
        timeout = max(min(limit, self.remaining()), 1.0)
        env = dict(os.environ)
        env.update(environment or {})
        begin = time.monotonic()
        returncode: int | None = None
        stdout = stderr = ""
        timed_out = False
        try:
            completed = subprocess.run(
                tuple(argv), cwd=self.directory, capture_output=True, text=True, errors="replace",
                timeout=timeout, env=env, stdin=subprocess.DEVNULL,
            )
            returncode, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as expired:
            timed_out = True
            stdout, stderr = (part.decode(errors="replace") if isinstance(part, bytes) else part or ""
                              for part in (expired.stdout, expired.stderr))
            stderr += f"\n{argv[0]} did not finish within {timeout:.0f} s"
        except OSError as error:
            stderr = f"{argv[0]} could not be started: {error}"
        self.commands.append(RustCommand(
            tuple(argv), str(self.directory or ""), returncode, int((time.monotonic() - begin) * 1000),
            tuple(sorted((environment or {}).items())), timed_out,
        ))
        return returncode, stdout, stderr

    def result(self, verdict: str, *, cause: str = "", reason: str = "", cases: Sequence[RustCase] = (),
               advisory: bool = False) -> RustOracleResult:
        names = self.reference.cases
        if not cases:
            message = reason or "the candidate was not run"
            cases = tuple(RustCase(name, "not_run", message=message) for name in names)
        counts = Counter(case.status for case in cases)
        summary = {"cases": len(cases), **{status: counts.get(status, 0) for status in STATUSES}}
        return RustOracleResult(
            level=self.emission.level,
            language=self.emission.language,
            symbol=self.emission.symbol,
            verdict=verdict,
            compiled=self.compiled,
            errors=tuple(self.errors),
            warnings=tuple(self.warnings),
            tests=tuple(cases),
            summary=summary,
            commands=tuple(self.commands),
            cause=cause,
            reason=reason,
            signature_differs=self.signature_differs,
            candidate_signature=self.candidate_signature,
            original_signature=self.reference.original.spelled(),
            advisory=advisory,
            notes=tuple(self.notes),
            directory=str(self.directory or ""),
            elapsed_ms=int((time.monotonic() - self.started) * 1000),
        )

    def refused(self, cause: str, reason: str, *, advisory: bool = False) -> RustOracleResult:
        return self.result("refused", cause=cause, reason=reason, advisory=advisory)


class RustOracle:
    """Compile one level's emission with the pinned rustc and run the reference's tests on it.

    ``root`` holds one directory per check (sources, outputs);
    the harness binary is removed after its cases run unless
    ``keep_binaries``.  ``case_seconds`` is each case's own time limit,
    ``jobs`` how many cases run at once, ``memory_kib`` and ``output_bytes``
    the address-space and output-file limits each case process sets on
    itself.
    """

    def __init__(
        self,
        *,
        root: str | Path | None = None,
        case_seconds: float | None = None,
        jobs: int | None = None,
        memory_kib: int | None = None,
        output_bytes: int | None = None,
        command_seconds: float | None = None,
        toolchain: str = TOOLCHAIN,
        llvm_bin: str | Path | None = None,
        keep_binaries: bool = False,
    ):
        self.root = Path(root or os.environ.get("RLCRAFTER_ORACLE_RUST_ROOT") or DEFAULT_ROOT)
        self.case_seconds = float(case_seconds if case_seconds is not None else get_limit("tests.case_seconds"))
        self.jobs = max(1, int(jobs if jobs is not None else min(8, os.cpu_count() or 1)))
        self.memory_bytes = int(memory_kib if memory_kib is not None else get_limit("tests.memory_kib")) * 1024
        self.output_bytes = int(output_bytes if output_bytes is not None else get_limit("tests.output_bytes"))
        self.command_seconds = float(command_seconds if command_seconds is not None
                                     else get_limit("oracle.command_seconds"))
        self.toolchain = toolchain
        self.llvm_bin = Path(llvm_bin) if llvm_bin else _llvm_bin()
        self.keep_binaries = keep_binaries
        if self.case_seconds <= 0:
            raise RustOracleError("case_seconds must be positive")

    # -- the one entry point -------------------------------------------------

    def check(
        self,
        emission: LevelEmission,
        reference: Reference,
        *,
        level: str,
        timeout_seconds: int = 60,
    ) -> RustOracleResult:
        """Judge one emission: compile it, then run every case of the reference's tests on it.

        ``level`` must be the emission's own (it is checked, not chosen).
        ``timeout_seconds`` is the whole check's wall-clock budget: each
        command gets what remains of it, each case ``min(case_seconds,
        remaining)``, and a case that cannot start before it runs out is
        ``not_run``.
        """
        if not isinstance(emission, LevelEmission):
            raise RustOracleError(f"expected a LevelEmission, not {type(emission).__name__}")
        from .cargo import CargoReference, check_cargo
        if isinstance(reference, CargoReference):
            if level != emission.level or timeout_seconds <= 0:
                raise RustOracleError('Cargo oracle level and positive budget must match the requested emission')
            return check_cargo(emission, reference, root=self.root, timeout_seconds=timeout_seconds,
                               case_seconds=self.case_seconds)
        if not isinstance(reference, Reference):
            raise RustOracleError(f"expected a Reference, not {type(reference).__name__}")
        if level != emission.level:
            raise RustOracleError(f"level {level!r} is not the emission's own level {emission.level!r}")
        if (emission.level == "lir") != (emission.language == "llvm"):
            raise RustOracleError(f"a {emission.level} emission in {emission.language!r} is not one the ladder "
                                  "makes (lir is LLVM IR, every other level Rust)")
        if timeout_seconds <= 0:
            raise RustOracleError("timeout_seconds must be positive")
        run = _Run(emission, reference, float(timeout_seconds), time.monotonic())
        try:
            return self._judge(run)
        except OSError as error:
            return run.refused("environment", f"the oracle could not use its run directory: {error}", advisory=True)
        finally:
            if run.directory is not None and not self.keep_binaries:
                try:
                    (run.directory / BINARY).unlink(missing_ok=True)
                except OSError:
                    pass

    # -- dispatch --------------------------------------------------------------

    def _judge(self, run: _Run) -> RustOracleResult:
        emission = run.emission
        if not emission.emitted:
            if emission.refusals:
                return run.refused("not_emitted", f"the {emission.level} emission carries {len(emission.refusals)} "
                                                  "refusal(s); there is no text to compile")
            return run.refused("not_emitted", f"the {emission.level} emission has no text to compile")
        if not harness.IDENTIFIER.fullmatch(emission.symbol or ""):
            return run.refused("missing_definition", f"the emission names no symbol the harness can call "
                                                     f"({emission.symbol!r} is not an identifier)")
        self.root.mkdir(parents=True, exist_ok=True)
        run.directory = self.root / f"{emission.symbol}-{emission.level}-{uuid.uuid4().hex[:12]}"
        # Held while the check uses it: no lane's retention prune removes it (DESIGN 20.56).
        with holding(run.directory):
            run.directory.mkdir()
            if emission.language == "llvm":
                return self._judge_llvm(run)
            return self._judge_rust(run)

    # -- Rust: mir, thir, hir, ast, and machine's global_asm! crate ------------

    def _judge_rust(self, run: _Run) -> RustOracleResult:
        emission, reference = run.emission, run.reference
        text = emission.text
        (run.directory / "candidate_unit.rs").write_text(text, encoding="utf-8")
        problems = harness.context_problems(text)
        if problems:
            return run.refused("context", "; ".join(f"line {line}: your Rust carries {reason}"
                                                    for line, reason in problems))
        original = reference.original
        mismatch: tuple[str, ...] = ()
        asm_lines = harness.global_asm_lines(text)
        if emission.level == "machine":
            abi = re.search(r'"([^"]*)"', original.abi).group(1) if original.abi else "Rust"
            declaration = harness.extern_block(abi, emission.symbol, original.parameters, original.result)
            symbol_path = emission.symbol
            callee = original
        else:
            found = harness.find_function(text, emission.symbol)
            if found is None:
                return run.refused("missing_definition", f"your Rust defines no crate-level `fn {emission.symbol}`, "
                                                         "the function the harness calls")
            if isinstance(found, str):
                return run.refused("missing_definition", f"the header of `fn {emission.symbol}` cannot be read: "
                                                         f"{found}")
            run.candidate_signature = found.spelled()
            run.signature_differs = harness.signature_differs(original, found)
            mismatch = harness.call_problems(original, found, emission.symbol)
            if found.type_parameters or found.asynchronous:
                # Its address cannot be taken as one function: nothing to compile the call against.
                return run.refused("signature_mismatch", "; ".join(mismatch))
            declaration, symbol_path = "", f"super::{emission.symbol}"
            callee = found
        layout = self._harness(run, candidate=text, symbol_path=symbol_path, declaration=declaration, callee=callee)
        run.notes.append("call contract: compiler-checked typed call; equal-width signed/unsigned integer "
                         "views are explicit casts. No function-pointer transmute and no claim of binary ABI equivalence.")
        (run.directory / CRATE).write_text(layout.text, encoding="utf-8")
        refusal = self._compile(run, CRATE, layout, candidate=text, asm_lines=asm_lines)
        if refusal is not None:
            return refusal
        if mismatch:
            return run.result("refused", cause="signature_mismatch", reason="; ".join(mismatch))
        cases = self._run_cases(run, layout)
        return self._finish(run, cases)

    # -- LLVM IR: lir ----------------------------------------------------------

    def _judge_llvm(self, run: _Run) -> RustOracleResult:
        emission, reference = run.emission, run.reference
        text = emission.text
        (run.directory / LLVM_SOURCE).write_text(text, encoding="utf-8")
        code, _out, err = run.command(
            (self._llvm_tool("llvm-as"), LLVM_SOURCE, "-o", "candidate.bc"),
            limit=self.command_seconds,
        )
        refusal = self._environment(run, code, err, docker=True)
        if refusal is not None:
            return refusal
        if code != 0:
            run.errors.extend(decode_llvm_tool(err, source=LLVM_SOURCE, tool="llvm-as", failed=True))
            return run.result("compile_error", reason="llvm-as rejected the module: " + _first_error(run.errors))
        found = harness.find_llvm_function(text, emission.symbol)
        if found is None:
            return run.refused("missing_definition", f"your module defines no function @{emission.symbol}, the "
                                                     "symbol the harness calls")
        if isinstance(found, str):
            return run.refused("missing_definition", found)
        if found.linkage:
            return run.refused("missing_definition", f"your module defines @{emission.symbol} with {found.linkage} "
                                                     f"linkage (line {found.line}), which the linker does not "
                                                     "export to the harness")
        run.candidate_signature = found.spelled()
        code, _out, err = run.command(
            (self._llvm_tool("clang"), "-c", f"-O{reference.opt_level}", "-Wno-override-module",
             "candidate.bc", "-o", "candidate.o"),
            limit=self.command_seconds,
        )
        refusal = self._environment(run, code, err, docker=True)
        if refusal is not None:
            return refusal
        decoded = decode_llvm_tool(err, source=LLVM_SOURCE, tool="clang", failed=code != 0)
        run.warnings.extend(row for row in decoded if row.level == "warning")
        if code != 0:
            run.errors.extend(row for row in decoded if row.level == "error")
            return run.result("compile_error", reason="clang could not compile the module to an object: "
                                                      + _first_error(run.errors))
        original = reference.original
        run.signature_differs = harness.signature_differs(original, found)
        mismatch = harness.call_problems(original, found, emission.symbol)
        parameters, result = found.rust_parameters(), found.rust_result()
        if parameters is None or result is None:  # no Rust spelling: name the symbol for its address only
            parameters, result = (), ""
        declaration = harness.extern_block("C", emission.symbol, parameters, result)
        callee = harness.RustSignature(emission.symbol, parameters, result, abi='extern "C"', unsafe=True)
        if harness.typed_call(original, callee, emission.symbol) is None:
            mismatch += ("no typed adapter to the LLVM object's declared Rust-facing signature; "
                         "aggregate, pointer and argument-count bridges are not inferred from register counts",)
        layout = self._harness(run, candidate="", symbol_path=emission.symbol, declaration=declaration, callee=callee)
        (run.directory / LLVM_CRATE).write_text(layout.text, encoding="utf-8")
        refusal = self._compile(run, LLVM_CRATE, layout, link=str(run.directory / "candidate.o"))
        if refusal is not None:
            return refusal
        if mismatch:
            return run.result("refused", cause="signature_mismatch", reason="; ".join(mismatch))
        return self._finish(run, self._run_cases(run, layout))

    # -- building ----------------------------------------------------------------

    def _harness(self, run: _Run, *, candidate: str, symbol_path: str, declaration: str,
                 callee: harness.RustSignature | None = None) -> HarnessText:
        reference = run.reference
        module, names = harness.test_module(reference.tests)
        run.nonce = secrets.token_hex(16)
        return harness.harness_source(
            candidate=candidate,
            original=reference.original,
            symbol_path=symbol_path,
            tests=reference.tests,
            test_names=names,
            test_module_name=module,
            nonce=run.nonce,
            output_bytes=self.output_bytes,
            memory_bytes=self.memory_bytes,
            prelude=reference.prelude,
            declaration=declaration,
            callee=callee,
        )

    def _llvm_tool(self, name: str) -> str:
        """An LLVM tool of rustc's own LLVM major under ``llvm_bin``, plain or suffixed (``rlcrafter.toolchain``)."""
        import os
        saved = os.environ.get("RLCRAFTER_LLVM_BIN")
        os.environ["RLCRAFTER_LLVM_BIN"] = str(self.llvm_bin)
        try:
            return llvm_tool(name)
        finally:
            if saved is None:
                os.environ.pop("RLCRAFTER_LLVM_BIN", None)
            else:
                os.environ["RLCRAFTER_LLVM_BIN"] = saved

    def _rustc(self) -> tuple[str, ...]:
        return ("rustup", "run", self.toolchain, "rustc")

    def _environment(
        self, run: _Run, code: int | None, stderr: str, *, docker: bool = False,
    ) -> RustOracleResult | None:
        """A refusal when the tool itself could not run (never the candidate's fault)."""
        if code is None and "did not finish" not in stderr:
            return run.refused("environment", stderr.strip(), advisory=True)
        if docker and code is not None and (code >= 125 or _DOCKER_FAILURE.search(stderr)):
            return run.refused("environment", f"the LLVM 18 container could not run: {stderr.strip()}", advisory=True)
        if not docker and code not in (0, None) and _TOOLCHAIN_FAILURE.search(stderr):
            return run.refused("environment", f"rustc {self.toolchain} or its linker could not run: "
                                              f"{_TOOLCHAIN_FAILURE.search(stderr).group(0)}", advisory=True)
        return None

    def _compile(
        self, run: _Run, crate: str, layout: HarnessText, *, candidate: str = "",
        asm_lines: Sequence[tuple[str, int]] = (), link: str | None = None,
    ) -> RustOracleResult | None:
        """Build the harness binary; a result when it did not build, None when it did."""
        argv = self._rustc() + ("--edition", "2021") + run.reference.flags() + ("-C", "codegen-units=1",
                                                                               "--error-format=json")
        if run.emission.level == "machine":
            # Re-assembled code keeps the input's absolute addressing (`mov edi,
            # offset data_<hex>`), so it links the way the corpus was built
            # (DESIGN.md 5, item 2): static relocation model, no PIE.
            argv += ("-C", "relocation-model=static", "-C", "link-arg=-no-pie")
        if link:
            argv += ("-C", f"link-arg={link}")
        argv += ("-o", BINARY, crate)
        code, _out, err = run.command(argv, limit=self.command_seconds)
        refusal = self._environment(run, code, err)
        if refusal is not None:
            return refusal
        if code is None:
            message = err.strip().splitlines()[-1]
            run.errors.append(RustDiagnostic("error", "", message, 0, 0, message, "toolchain", "rustc"))
            return run.result("compile_error", reason=message)
        decoded, _raw = decode_rustc(err, crate=crate, layout=layout, candidate=candidate, asm_lines=asm_lines,
                                     failed=code != 0)
        for row in decoded:
            if row.level == "warning" and row.part != "candidate":
                run.notes.append(f"a warning outside the candidate ({row.part}): {row.message}")
            elif row.level == "warning":
                run.warnings.append(row)
            else:
                run.errors.append(row)
        if code == 0:
            run.compiled = True
            return None
        symbol = run.emission.symbol
        if any(row.part == "link" and re.search(rf"undefined reference to [`']{re.escape(symbol)}'", row.rendered)
               for row in run.errors):
            return run.refused("missing_definition", f"your {'crate' if crate == CRATE else 'module'} defines no "
                                                     f"symbol `{symbol}` for the harness to call (the linker "
                                                     "reports it undefined)")
        if any(row.part in ("candidate", "link", "toolchain") for row in run.errors):
            return run.result("compile_error", reason=f"rustc reported {len(run.errors)} error(s); "
                                                      + _first_error(run.errors))
        return run.refused("harness", "the trusted harness did not build beside this candidate: " + "; ".join(
            f"{row.part} line {row.line or '?'}: {row.message}" for row in run.errors))

    # -- running ---------------------------------------------------------------

    def _run_cases(self, run: _Run, layout: HarnessText) -> tuple[RustCase, ...]:
        names = run.reference.cases
        binary = run.directory / BINARY
        crate_lines = layout.text.split("\n")
        # The cases run in an empty directory, away from the crate source that
        # spells the nonce (defence in depth; the harness is not a sandbox).
        (run.directory / "work").mkdir(exist_ok=True)
        with ThreadPoolExecutor(max_workers=min(self.jobs, len(names))) as pool:
            futures = [pool.submit(self._run_case, run, binary, index, name, layout, crate_lines)
                       for index, name in enumerate(names)]
            outcomes = [future.result() for future in futures]
        run.commands.extend(command for _case, command in outcomes if command is not None)  # in case order
        return tuple(case for case, _command in outcomes)

    def _run_case(
        self, run: _Run, binary: Path, index: int, name: str, layout: HarnessText, crate_lines: list[str],
    ) -> tuple[RustCase, RustCommand | None]:
        remaining = run.remaining()
        if remaining <= 0.05:
            return RustCase(name, "not_run", message=f"the check's {_seconds(run.budget)} s budget ran out before "
                                                     "this case started"), None
        limit = min(self.case_seconds, remaining)
        stdout_path = run.directory / f"case-{index}.stdout"
        stderr_path = run.directory / f"case-{index}.stderr"
        argv = (str(binary), str(index))
        environment = {"RUST_BACKTRACE": "0"}
        begin = time.monotonic()
        timed_out = False
        returncode: int | None = None
        with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
            try:
                process = subprocess.Popen(argv, cwd=run.directory / "work", stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=err, env={**os.environ, **environment}, start_new_session=True)
            except OSError as error:
                return RustCase(name, "not_run", message=f"the harness binary could not start: {error}"), None
            try:
                returncode = process.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)  # the case's whole process group (its own session)
                except OSError:
                    process.kill()
                process.wait()
        elapsed = int((time.monotonic() - begin) * 1000)
        command = RustCommand(argv, str(run.directory / "work"), returncode, elapsed,
                              tuple(sorted(environment.items())), timed_out)
        return self._read_case(run, name, layout, crate_lines, _read(stdout_path), _read(stderr_path),
                               returncode, timed_out, limit, elapsed), command

    def _read_case(
        self, run: _Run, name: str, layout: HarnessText, crate_lines: list[str], stdout: str, stderr: str,
        returncode: int | None, timed_out: bool, limit: float, elapsed: int,
    ) -> RustCase:
        protocol = re.compile(rf"^(CASE|PANIC) {re.escape(run.nonce)} (.*)$")
        reported: tuple[str, str] | None = None  # (kind, message)
        panics: list[tuple[str, str]] = []  # (location, message)
        kept: list[str] = []
        for line in stdout.split("\n"):
            match = protocol.match(line)
            if match is None:
                kept.append(line)
                continue
            if kept and kept[-1] == "":
                kept.pop()  # the newline the harness wrote ahead of its own line
            rest = match.group(2)
            if match.group(1) == "PANIC":
                location = debug_string(rest)
                message = debug_string(rest, location[1] + 1) if location else None
                if location and message:
                    panics.append((location[0], message[0]))
                continue
            case_name, _, outcome = rest.partition(" ")
            if case_name != name:
                continue
            kind, _, detail = outcome.partition(" ")
            decoded = debug_string(detail) if detail else None
            reported = (kind, decoded[0] if decoded else detail)
        stdout_tail = _tail("\n".join(kept).rstrip("\n"))
        stderr_tail = _tail(stderr.rstrip("\n"))
        signal_name = ""
        if returncode is not None and returncode < 0:
            try:
                signal_name = signal.Signals(-returncode).name
            except ValueError:
                signal_name = f"signal {-returncode}"
        location, line, assertion = self._locate(panics[-1][0] if panics else "", layout, crate_lines)
        common = dict(stdout=stdout_tail, stderr=stderr_tail, exit_status=returncode, signal=signal_name,
                      elapsed_ms=elapsed)
        if timed_out:
            return RustCase(name, "timed_out", message=f"did not finish within {_seconds(limit)} s; the process was "
                                                       "killed", **common)
        if reported is not None and reported[0] == "PASS" and returncode == 0:
            return RustCase(name, "passed", **common)
        if reported is not None and reported[0] == "FAIL":
            operands = assertion_operands(reported[1])
            return RustCase(name, "failed", message=reported[1], left=operands[0] if operands else None,
                            right=operands[1] if operands else None, location=location, line=line,
                            assertion=assertion, **common)
        if reported is not None and reported[0] == "CRASH":
            return RustCase(name, "crashed", message=f"the candidate panicked: {reported[1]}", location=location,
                            line=line, **common)
        if reported is not None and reported[0] == "PASS":
            how = f"was killed by {signal_name}" if signal_name else f"exited with status {returncode}"
            return RustCase(name, "crashed", message=f"the case passed, then the process {how}", **common)
        if signal_name:
            how = {"SIGXFSZ": f"wrote more than {self.output_bytes} bytes of output"}.get(signal_name,
                                                                                         f"was killed by {signal_name}")
        else:
            how = f"exited with status {returncode}"
        message = f"the process {how} before the harness reported the case"
        if panics:
            message += f"; it had panicked: {panics[-1][1]}"
            if line:
                message += f" (at candidate line {line})"
        return RustCase(name, "crashed", message=message, location=location, line=line, assertion=assertion,
                        **common)

    @staticmethod
    def _locate(location: str, layout: HarnessText, crate_lines: list[str]) -> tuple[str, int, str]:
        """A panic location in the reader's terms: (description, candidate line, test source line)."""
        match = re.fullmatch(r"(?P<file>.*):(?P<line>\d+):(?P<column>\d+)", location)
        if match is None:
            return location, 0, ""
        number, column = int(match["line"]), int(match["column"])
        if Path(match["file"]).name not in (CRATE, LLVM_CRATE):
            return location, 0, ""
        part = _part(number, layout)
        if part == "candidate":
            return f"candidate line {number}, column {column}", number, ""
        if part == "tests":
            source = crate_lines[number - 1].strip() if number - 1 < len(crate_lines) else ""
            return f"test module line {number - layout.tests_first + 1}, column {column}", 0, source
        return f"harness line {number}", 0, ""

    def _finish(self, run: _Run, cases: tuple[RustCase, ...]) -> RustOracleResult:
        if not cases:
            return run.result("refused", cause="harness", reason="no native test cases completed")
        counts = Counter(case.status for case in cases)
        total = len(cases)
        if counts["failed"] or counts["crashed"]:
            verdict = "failed"
        elif counts["timed_out"] or counts["not_run"]:
            verdict = "unfinished"
        else:
            verdict = "passed"
        pieces = [f"{counts['passed']} of {total} cases passed"]
        for status in ("failed", "crashed", "timed_out", "not_run"):
            if counts[status]:
                pieces.append(f"{status.replace('_', ' ')}: " + ", ".join(c.name for c in cases if c.status == status))
        if run.signature_differs:
            pieces.append(f"typed value adapter from {run.reference.original.spelled()} to "
                          f"{run.candidate_signature}; binary ABI equivalence is not asserted")
        return run.result(verdict, reason="; ".join(pieces), cases=cases)


__all__ = [
    "CAUSES",
    "Reference",
    "RustCase",
    "RustCommand",
    "RustDiagnostic",
    "RustOracle",
    "RustOracleError",
    "RustOracleResult",
    "STATUSES",
    "TOOLCHAIN",
    "VERDICTS",
    "assertion_operands",
    "debug_string",
    "decode_llvm_tool",
    "decode_rustc",
]
