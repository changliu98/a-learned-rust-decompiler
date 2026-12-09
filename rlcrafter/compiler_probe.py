"""The compiler probe (DESIGN.md 10.5): one Rust source, the pinned compiler, one view of what it made.

``probe(source, opt_level=, view=, item=, pass_name=, offset=, limit=)`` compiles one Rust source the
way the corpus builds its inputs and returns one view of the result as numbered text, filtered to one
function when ``item`` names one, paged by lines.  The build line is the corpus's own: it is made by
``datasets/prepare_rust_corpus.py``'s ``rustc()`` with its ``BINARY_FLAGS`` (that file is loaded, not
restated): ``rustup run <toolchain> rustc --edition 2021 --crate-name main --error-format=json -C
opt-level=N -C codegen-units=1 -C prefer-dynamic -C relocation-model=static -C link-arg=-no-pie
-C debuginfo=2 --remap-path-prefix=<dir>=/src ... <dir>/main.rs`` (DESIGN.md 5, item 2), a binary
crate as every corpus input is; debuginfo is in the line because it changes O0 code (DESIGN 18).  Overflow checks and debug assertions are rustc's default at the level unless the
caller sets them (``-C overflow-checks``, ``-C debug-assertions``).

The views (measured on rustc 1.81.0, 2026-10-07):

==============  ======================================================  =====================================
view            what it is                                              how
==============  ======================================================  =====================================
``expanded``    the source after macro expansion                        ``-Z unpretty=expanded``
``ast``         the expanded AST as a tree                              ``-Z unpretty=ast-tree,expanded``
``hir``         the HIR printed as Rust                                 ``-Z unpretty=hir``
``hir-tree``    the HIR as a tree                                       ``-Z unpretty=hir-tree``
``thir``        the THIR as a tree                                      ``-Z unpretty=thir-tree``
``thir-flat``   the THIR as its flat arrays                             ``-Z unpretty=thir-flat``
``mir``         the final MIR of the level                              ``-Z unpretty=mir``
``mir-cfg``     the MIR control-flow graphs (Graphviz)                  ``-Z unpretty=mir-cfg``
``mir-passes``  the MIR pass dumps, by phase, with before/after;        ``-Z dump-mir=<item|all>
                with ``pass_name`` that pass's MIR before and after     -Z dump-mir-dir=<dir> --emit=mir``
``llvm-ir``     LLVM IR after LLVM's pipeline at the level              ``--emit=llvm-ir``
``llvm-ir-raw`` LLVM IR as rustc hands it to LLVM, before its passes    ``--emit=llvm-ir -C no-prepopulate-passes``
``llvm-passes`` every LLVM pass that printed (IR and machine            ``--emit=asm -C llvm-args=-print-after-all``
                passes), numbered; with ``pass_name`` the dump after    (with ``item``: ``-C llvm-args=
                it                                                      -filter-print-funcs=<its symbols>``)
``asm``         the assembly rustc emits                                ``--emit=asm``
``machine``     the linked binary as the reader sees it: ``item``'s     the corpus build line, ``nm -S``,
                instructions as ``address: mnemonic operands`` lines,   ``strip --strip-all``,
                then the stripped binary's ``data_span`` rows           ``asm.capstone_input.load_capstone``
==============  ======================================================  =====================================

``RUSTC_BOOTSTRAP=1`` is set for the views that need ``-Z`` (``expanded`` through ``mir-passes``) and
only for them: the codegen views compile exactly as the corpus compiles, where a ``#![feature]`` gate is
refused.  Every rustc runs in ``unshare -rn`` (no network) when this node allows it; a result says so
when it does not.

``item`` filters every view whose text names its functions -- all of them: the Rust-like views by
``fn <item>`` and its body's braces, the trees by their item and owner blocks, THIR and MIR by their
bodies' def paths (closures and promoted constants of the item come with it), LLVM IR and assembly by
symbol (legacy-demangled), the pass views through ``-Z dump-mir=`` and ``-filter-print-funcs=``.  A view
whose text this module cannot divide into functions is returned whole with a note saying so.  ``machine``
needs ``item``.

Limits: a fresh temporary directory per call, removed afterwards (``RLCRAFTER_PROBE_ROOT`` chooses
where); a time limit for the whole call (60 s, ``RLCRAFTER_PROBE_SECONDS`` or ``timeout_seconds=``); a
complete source and complete output by default. An explicit nonzero
``RLCRAFTER_PROBE_OUTPUT_BYTES`` or ``output_bytes=`` is an optional diagnostic ceiling;
if reached, the result says the view was cut and where. Pagination never truncates compilation input.

Diagnostics are rustc's ``--error-format=json``, decoded by ``oracle_rust.decode_rustc`` exactly as the
oracle decodes a candidate's (``part`` is ``source`` for a line of the source), so a compile error
returns decoded errors and never raw stderr.  Refusals are by name (``ProbeResult.refused``):
``unknown_view``, ``unknown_pass``, ``ambiguous_pass``, ``item_not_found`` (listing what the view
holds), ``source_too_large``, ``timeout``, ``bad_argument``, ``environment``.  Nothing here repairs a
source, and nothing it returns is written anywhere but its own temporary directory.

By hand::

    PYTHONPATH=. python -m rlcrafter.compiler_probe gcd.rs --view mir --opt-level 0 [--item gcd] [--pass ...]
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
import html
import importlib.util
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Iterable, Mapping, Sequence

from .oracle.rust import RustDiagnostic, decode_rustc
from .oracle.harness import HarnessText, code_view

VIEWS: tuple[str, ...] = (
    "expanded", "ast", "hir", "hir-tree", "thir", "thir-flat", "mir", "mir-cfg", "mir-passes",
    "llvm-ir", "llvm-ir-raw", "llvm-passes", "asm", "machine", "type-sizes", "check",
)
VIEW_DESCRIPTIONS: Mapping[str, str] = types.MappingProxyType({
    "expanded": "the source after macro expansion (-Z unpretty=expanded)",
    "ast": "the expanded AST as a tree (-Z unpretty=ast-tree,expanded)",
    "hir": "the HIR printed as Rust (-Z unpretty=hir)",
    "hir-tree": "the HIR as a tree (-Z unpretty=hir-tree)",
    "thir": "the THIR as a tree (-Z unpretty=thir-tree)",
    "thir-flat": "the THIR as its flat arrays (-Z unpretty=thir-flat)",
    "mir": "the final MIR of the level (-Z unpretty=mir)",
    "mir-cfg": "the MIR control-flow graphs in Graphviz (-Z unpretty=mir-cfg)",
    "mir-passes": "the MIR pass dumps by phase, or one pass's MIR before and after (-Z dump-mir)",
    "llvm-ir": "LLVM IR after LLVM's pipeline at the level (--emit=llvm-ir)",
    "llvm-ir-raw": "LLVM IR as rustc hands it to LLVM (--emit=llvm-ir -C no-prepopulate-passes)",
    "llvm-passes": "every LLVM pass that printed, or the dump after one (-C llvm-args=-print-after-all)",
    "asm": "the assembly rustc emits (--emit=asm)",
    "machine": "the stripped binary's instructions of the item as the reader decodes them, and its data_span rows",
    "type-sizes": "the size, alignment and field offsets of every type the crate lays out, std instantiations "
                  "included (-Z print-type-sizes); item= keeps the types whose name contains it",
    "check": "the compiler's diagnostics alone, as it prints them, without codegen (--emit=metadata)",
})
REFUSALS: tuple[str, ...] = (
    "unknown_view", "unknown_pass", "ambiguous_pass", "item_not_found", "timeout",
    "bad_argument", "environment",
)
DEFAULT_SECONDS = 60.0
DEFAULT_OUTPUT_BYTES = 0  # no artifact-size ceiling unless explicitly requested
DEFAULT_LIMIT = 200
MAX_PAGE_LINES = 2000  # the most lines one page of the learner's compile_rust may ask for
SECONDS_VARIABLE = "RLCRAFTER_PROBE_SECONDS"
OUTPUT_VARIABLE = "RLCRAFTER_PROBE_OUTPUT_BYTES"
ROOT_VARIABLE = "RLCRAFTER_PROBE_ROOT"

_UNPRETTY = {
    "expanded": "expanded", "ast": "ast-tree,expanded", "hir": "hir", "hir-tree": "hir-tree",
    "thir": "thir-tree", "thir-flat": "thir-flat", "mir": "mir", "mir-cfg": "mir-cfg",
}
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_CORPUS_SCRIPT = Path(__file__).resolve().parents[1] / "datasets" / "prepare_rust_corpus.py"
_ENVIRONMENT_FAILURE = re.compile(r"toolchain '[^']*' is not installed|error: no such command|"
                                  r"could not exec the linker|linker `[^`]*` not found")


class ProbeError(Exception):
    """The probe's own machinery could not be set up (never a fault of the source)."""


# --------------------------------------------------------------------------
# The result.


@dataclass(frozen=True)
class ProbeResult:
    """One view of one compiled source, one page of it.

    ``lines`` is the page; ``total_lines`` the whole view's line count (after the item filter);
    ``offset`` the page's first line (0-based) and ``next_offset`` where the next page starts, None
    at the end.  ``item`` and ``pass_name`` are what the view was resolved to (None: not filtered,
    no pass).  ``command`` is the rustc line that made the view, ``commands`` every command the call
    ran.  ``compiled`` is False when rustc reported errors (``diagnostics`` holds them decoded, with
    any warnings), None when the call was refused before anything compiled.  ``refusal`` says why a
    call was refused and ``refused`` names the refusal (one of ``REFUSALS``).  ``truncated`` is set
    when the view reached the output cap or a page cut a line; ``notes`` says which.  ``details``
    carries what a view knows beyond its text (the machine view's symbol, address and size; the pass
    views' counts).
    """

    view: str
    lines: tuple[str, ...] = ()
    total_lines: int = 0
    offset: int = 0
    next_offset: int | None = None
    item: str | None = None
    pass_name: str | None = None
    opt_level: int | None = None
    overflow_checks: bool | None = None
    debug_assertions: bool | None = None
    crate_type: str = "bin"
    command: str = ""
    commands: tuple[str, ...] = ()
    compiled: bool | None = None
    diagnostics: tuple[RustDiagnostic, ...] = ()
    refusal: str = ""
    refused: str = ""
    notes: tuple[str, ...] = ()
    truncated: bool = False
    details: Mapping[str, object] = field(default_factory=dict)
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return not self.refused

    @property
    def errors(self) -> tuple[RustDiagnostic, ...]:
        return tuple(row for row in self.diagnostics if row.level == "error")

    @property
    def warnings(self) -> tuple[RustDiagnostic, ...]:
        return tuple(row for row in self.diagnostics if row.level == "warning")

    @property
    def header(self) -> str:
        """``view=mir item=gcd pass=- level=O0 lines 1-44 of 44``, and what else the page needs said."""

        level = f"O{self.opt_level}" if self.opt_level is not None else "-"
        head = f"view={self.view} item={self.item or '-'} pass={self.pass_name or '-'} level={level}"
        if self.refused:
            return f"{head} refused ({self.refused})"
        if self.compiled is False:
            return f"{head} compile error: {len(self.errors)} error(s), no view"
        if self.lines:
            span = f"lines {self.offset + 1}-{self.offset + len(self.lines)} of {self.total_lines}"
        else:
            span = f"lines 0 of {self.total_lines}"
        tail = f"; next offset={self.next_offset}" if self.next_offset is not None else ""
        return f"{head} {span}" + (" (truncated)" if self.truncated else "") + tail

    @property
    def text(self) -> str:
        return "\n".join((self.header, *self.lines))


def _refused(view: str, kind: str, message: str, **fields) -> ProbeResult:
    if kind not in REFUSALS:
        raise ProbeError(f"unknown refusal {kind!r}")
    return ProbeResult(view=view, refused=kind, refusal=message, **fields)


# --------------------------------------------------------------------------
# The corpus's own build recipe, loaded rather than restated.

_recipe_lock = threading.Lock()
_recipe: types.ModuleType | None = None


def corpus_recipe() -> types.ModuleType:
    """``datasets/prepare_rust_corpus.py``, loaded once: its ``rustc()``, ``BINARY_FLAGS`` and ``input_program()``."""

    global _recipe
    with _recipe_lock:
        if _recipe is None:
            spec = importlib.util.spec_from_file_location("rlcrafter_corpus_recipe", _CORPUS_SCRIPT)
            if spec is None or spec.loader is None:
                raise ProbeError(f"the corpus build recipe {_CORPUS_SCRIPT} cannot be loaded")
            module = importlib.util.module_from_spec(spec)
            # Registered before it runs, as importlib's own recipe does: its dataclasses look
            # their module up in sys.modules while the class statements execute.
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
            except Exception as error:  # noqa: BLE001 - reported by name, with the file
                sys.modules.pop(spec.name, None)
                raise ProbeError(f"the corpus build recipe {_CORPUS_SCRIPT} does not load: "
                                 f"{type(error).__name__}: {error}") from error
            for name in ("rustc", "BINARY_FLAGS", "input_program", "sections", "SOURCE_NAME", "REMAPPED",
                         "TOOLCHAIN"):
                if not hasattr(module, name):
                    raise ProbeError(f"the corpus build recipe {_CORPUS_SCRIPT} defines no {name}")
            _recipe = module
        return _recipe


def corpus_program(source: str, name: str) -> str:
    """The program the corpus compiles from a record's source: ``input_program`` of the corpus script.

    The function ``name`` is kept out of line with ``#[inline(never)]`` and a minimal ``main`` takes
    its address (``std::hint::black_box(name as usize)``).  ``ValueError`` when the source does not
    define exactly one top-level ``fn name``.
    """

    unit = types.SimpleNamespace(text=source, name=name, source_id=name)
    return corpus_recipe().input_program(unit)


# --------------------------------------------------------------------------
# Running tools: one call's directory, deadline and output cap.

_namespace_lock = threading.Lock()
_namespace: tuple[str, ...] | None = None


def _network_namespace() -> tuple[str, ...]:
    """``("unshare", "-rn")`` when this node lets an unprivileged process drop its network, else ()."""

    global _namespace
    with _namespace_lock:
        if _namespace is None:
            found: tuple[str, ...] = ()
            if shutil.which("unshare"):
                try:
                    done = subprocess.run(("unshare", "-rn", "true"), capture_output=True, timeout=10,
                                          stdin=subprocess.DEVNULL)
                    if done.returncode == 0:
                        found = ("unshare", "-rn")
                except (OSError, subprocess.SubprocessError):
                    found = ()
            _namespace = found
        return _namespace


@dataclass
class _Done:
    """One command's end: its exit status (None: did not finish or could not start) and its output."""

    code: int | None
    stdout: Path
    stderr: Path
    timed_out: bool = False
    capped: bool = False
    failure: str = ""  # could not start


def _size(path: Path) -> int:
    try:
        if path.is_dir():
            return sum(entry.stat().st_size for entry in os.scandir(path) if entry.is_file())
        return path.stat().st_size
    except OSError:
        return 0


def _read(path: Path, cap: int) -> str:
    try:
        with open(path, "rb") as stream:
            data = stream.read(cap if cap else -1)
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


class _Run:
    """One probe call: its temporary directory, its deadline, every command it ran."""

    def __init__(self, directory: Path, seconds: float, output_bytes: int, level: int,
                 checks: tuple[str, ...], source_lines: int, crate_type: str = "bin"):
        self.directory = directory
        self.seconds = seconds
        self.deadline = time.monotonic() + seconds
        self.output_bytes = output_bytes
        self.level = level
        self.checks = checks
        self.source_lines = source_lines
        self.crate_type = crate_type
        self.commands: list[str] = []
        self.rustc_stderr: list[Path] = []  # every rustc's stderr, for the call's diagnostics
        self.notes: list[str] = []
        self._decoded: dict[Path, tuple[list[RustDiagnostic], list[str]]] = {}
        self.recipe = corpus_recipe()
        self.source = directory / self.recipe.SOURCE_NAME
        self.source_path = f"{self.recipe.REMAPPED}/{self.recipe.SOURCE_NAME}"
        self.namespace = _network_namespace()
        if not self.namespace:
            from .training_isolation import MARKER, require_training_runtime
            if MARKER.is_file():
                require_training_runtime()
                self.notes.append("rustc inherits the verified offline training container and its training-only filesystem")
            else:
                self.notes.append("no additional network namespace was created (unshare -rn is unavailable); "
                                  "the caller's container or host network policy applies")

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def rustc_argv(self, flags: Sequence[str]) -> list[str]:
        """The corpus's build line at this call's level, with the view's ``flags``."""

        recipe = self.recipe
        return [str(part) for part in recipe.rustc(
            self.directory, f"o{self.level}", (*recipe.BINARY_FLAGS, *self.checks),
            ["--crate-type", self.crate_type, *flags])]

    def rustc(self, flags: Sequence[str], *, bootstrap: bool, watch: Iterable[Path] = ()) -> _Done:
        environment = {"RUSTC_BOOTSTRAP": "1"} if bootstrap else {}
        done = self.command((*self.namespace, *self.rustc_argv(flags)), environment=environment, watch=watch)
        self.rustc_stderr.append(done.stderr)
        return done

    def command(self, argv: Sequence[str], *, environment: Mapping[str, str] | None = None,
                watch: Iterable[Path] = ()) -> _Done:
        index = len(self.commands)
        stdout = self.directory / f".command-{index}.stdout"
        stderr = self.directory / f".command-{index}.stderr"
        prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in sorted((environment or {}).items()))
        self.commands.append((prefix + " " if prefix else "") + shlex.join(argv))
        watched = (stdout, stderr, *watch)
        if self.remaining() <= 0:
            stdout.touch()
            stderr.touch()
            return _Done(None, stdout, stderr, timed_out=True)
        with open(stdout, "wb") as out, open(stderr, "wb") as err:
            try:
                process = subprocess.Popen(
                    tuple(argv), cwd=self.directory, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    env={**os.environ, **(environment or {})}, start_new_session=True,
                )
            except OSError as error:
                return _Done(None, stdout, stderr, failure=f"{argv[0]} could not be started: {error}")
            poll, timed_out, capped = 0.02, False, False
            while True:
                try:
                    code = process.wait(timeout=min(poll, max(self.remaining(), 0.01)))
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self.remaining() <= 0:
                    timed_out = True
                elif self.output_bytes and sum(_size(path) for path in watched) > self.output_bytes:
                    capped = True
                if timed_out or capped:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)  # the whole group: rustup, rustc, the linker
                    except OSError:
                        process.kill()
                    process.wait()
                    code = None
                    break
                poll = min(poll * 1.5, 0.25)
        # A command that finishes between two polls can still have written past the cap; what is read
        # back stops at the cap either way, so say so.
        capped = capped or bool(self.output_bytes and sum(_size(path) for path in watched) > self.output_bytes)
        return _Done(code, stdout, stderr, timed_out=timed_out, capped=capped)

    def decode(self, stderr: Path, *, failed: bool) -> tuple[list[RustDiagnostic], list[str]]:
        """One rustc's JSON diagnostics, decoded as the oracle decodes them, and its lines that were not JSON.

        ``failed``: rustc exited non-zero, so when no error was decoded the first lines it printed
        become one ``toolchain`` error (an internal compiler error, a linker that could not start).
        """

        if stderr not in self._decoded:
            # rustc's JSON diagnostics are whole lines beginning {"$message_type"; every other line (an
            # LLVM dump, a panic) is kept exactly as printed, blank lines included.
            lines = _read(stderr, self.output_bytes).split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            diagnostics = [line for line in lines if line.startswith('{"$message_type"')]
            raw = [line for line in lines if not line.startswith('{"$message_type"')]
            layout = HarnessText("", self.source_lines, 0, -1)
            decoded, _undecoded = decode_rustc("\n".join(diagnostics), crate=self.source_path, layout=layout,
                                               failed=False)
            rows = [replace(row, part="source") if row.part == "candidate" else row for row in decoded]
            self._decoded[stderr] = (rows, raw)
        rows, raw = self._decoded[stderr]
        rows = list(rows)
        if failed and not any(row.level == "error" for row in rows):
            excerpt = [line for line in raw if line.strip()][:12]
            text = "\n".join(excerpt) or "rustc failed and printed nothing"
            rows.append(RustDiagnostic("error", "", excerpt[0] if excerpt else text, 0, 0, text, "toolchain", "rustc"))
        return rows, raw


# --------------------------------------------------------------------------
# What a view produced, before paging.


@dataclass
class _View:
    lines: list[str]
    item: str | None = None
    pass_name: str | None = None
    notes: list[str] = field(default_factory=list)
    truncated: bool = False
    details: dict[str, object] = field(default_factory=dict)
    compiled: bool = True


@dataclass
class _Stop:
    """The call ends without a view: a refusal, or rustc's errors."""

    kind: str  # a refusal name, or "compile_error"
    message: str = ""
    diagnostics: list[RustDiagnostic] = field(default_factory=list)


@dataclass(frozen=True)
class _Unit:
    """One function-like unit of a view's text: its path as the view spells it and its lines (inclusive)."""

    path: str
    first: int
    last: int


# --------------------------------------------------------------------------
# Paths and names.

_CRATE_SEGMENT = re.compile(r"main\[[0-9a-f]+\]\Z")  # the corpus crate in a def path: main[225d]


def path_segments(path: str) -> tuple[str, ...]:
    """A Rust path's segments at bracket depth 0, without a def path's leading crate (``main[225d]``).

    MIR, the trees and the Rust-like views spell local paths without their crate; THIR and the HIR
    tree's def paths carry it with its hash; ``symbol_path`` drops it from a demangled symbol.
    """

    text = path.strip()
    parts: list[str] = []
    depth, start, index = 0, 0, 0
    while index < len(text):
        character = text[index]
        if character in "<([{":
            depth += 1
        elif character in ">)]}":
            depth = max(depth - 1, 0)
        elif depth == 0 and text.startswith("::", index):
            parts.append(text[start:index])
            index += 2
            start = index
            continue
        index += 1
    parts.append(text[start:])
    parts = [part.strip() for part in parts if part.strip()]
    if len(parts) > 1 and _CRATE_SEGMENT.fullmatch(parts[0]):
        parts = parts[1:]
    return tuple(parts)


def names_item(path: str, item: str) -> bool:
    """Whether a unit's path belongs to ``item``: the item is one of its segments."""

    return item in path_segments(path)


def _display(path: str) -> str:
    return "::".join(path_segments(path)) or path


_V0_NAMES: dict[str, str] = {}


def demangle_v0_symbols(symbols: Iterable[str]) -> None:
    """Demangle the v0 symbols (``_R...``, rustc 1.97 and later) not yet cached, in one run of the
    library's v0 demangler (rustfilt, else the toolchain's llvm-cxxfilt); a symbol the tool leaves as
    it is, or no tool at all, leaves the symbol to read as itself."""

    from .library.std_index import is_v0, v0_demangler

    wanted = [s for s in dict.fromkeys(symbols) if is_v0(s) and s not in _V0_NAMES]
    if not wanted:
        return
    demangler = v0_demangler()
    if demangler is None:
        return
    try:
        done = subprocess.run([demangler[0]], input="\n".join(wanted) + "\n", capture_output=True, text=True,
                              timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return
    names = done.stdout.splitlines()
    if len(names) != len(wanted):
        return
    for symbol, name in zip(wanted, names):
        if name and name != symbol:
            _V0_NAMES[symbol] = name


def symbol_path(symbol: str) -> str:
    """A symbol as a path: Rust mangling demangled (legacy with its hash dropped, v0 through
    demangle_v0_symbols), the corpus crate ``main::`` dropped, so ``_ZN4main3gcd17h..E`` and
    ``_RNvCs.._4main3gcd`` both read ``gcd``; anything else as it is."""

    from .library.std_index import demangle_legacy, is_v0

    bare = symbol[1:-1] if len(symbol) > 1 and symbol[0] == symbol[-1] == '"' else symbol
    demangled = demangle_legacy(bare)
    if demangled is None and is_v0(bare):
        demangle_v0_symbols([bare])
        demangled = _V0_NAMES.get(bare)
    if demangled is None:
        return bare
    return demangled[len("main::"):] if demangled.startswith("main::") else demangled


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


_LIBRARY_PATHS = ("std::", "core::", "alloc::", "hashbrown::", "<std::", "<core::", "<alloc::", "<hashbrown::")


def _listing(names: Sequence[str], limit: int = 60) -> str:
    """Names for a refusal: the crate's own first (library instances after them), at most ``limit``."""

    ordered = sorted(names, key=lambda name: name.startswith(_LIBRARY_PATHS) or name.startswith(("<&", "<*", "<[")))
    shown = ", ".join(ordered[:limit])
    return shown + (f", ... ({len(ordered) - limit} more)" if len(ordered) > limit else "")


# --------------------------------------------------------------------------
# Dividing each view's text into units.

_FN = re.compile(r"\bfn\s+(?:r#)?([A-Za-z_][A-Za-z0-9_]*)")


def rust_units(text: str) -> list[_Unit]:
    """``fn <name>`` items of Rust-like text (the expanded and hir views), with attributes and body."""

    view = code_view(text)
    closing: dict[int, int] = {}
    stack: list[int] = []
    for index, character in enumerate(view):
        if character == "{":
            stack.append(index)
        elif character == "}" and stack:
            closing[stack.pop()] = index
    starts = [0]
    starts.extend(index + 1 for index, character in enumerate(text) if character == "\n")

    def line_of(position: int) -> int:
        low, high = 0, len(starts) - 1
        while low < high:
            middle = (low + high + 1) // 2
            if starts[middle] <= position:
                low = middle
            else:
                high = middle - 1
        return low

    lines = text.split("\n")
    units: list[_Unit] = []
    for match in _FN.finditer(view):
        depth, index, end = 0, match.end(), -1
        while index < len(view):
            character = view[index]
            if character in "([":
                depth += 1
            elif character in ")]":
                depth -= 1
            elif depth == 0 and character == ";":
                end = index
                break
            elif depth == 0 and character == "{":
                end = closing.get(index, -1)
                break
            index += 1
        if end < 0:
            continue
        first = line_of(match.start())
        while first > 0 and lines[first - 1].strip().startswith(("#[", "///")):
            first -= 1
        units.append(_Unit(match.group(1), first, line_of(end)))
    return units


def tree_item_units(lines: Sequence[str]) -> list[_Unit]:
    """``Item { ... }`` blocks of the AST tree, named by the item's own ``ident:`` line: the first
    one inside the Item outside its ``attrs`` (rustc 1.81 writes it among the Item's fields,
    1.99 inside its ``kind``)."""

    units: list[_Unit] = []
    stack: list[list] = []  # [indent, first line, the opening text, ident]
    for index, line in enumerate(lines):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stack and stripped[:1] in ")]}" and indent == stack[-1][0]:
            entry = stack.pop()
            if entry[2] == "Item {" and entry[3]:
                units.append(_Unit(entry[3], entry[1], index))
            continue
        if stripped.startswith("ident: "):
            for position in range(len(stack) - 1, -1, -1):
                if stack[position][2] == "Item {":
                    if stack[position][3] is None and not any(e[2].startswith("attrs:") for e in stack[position + 1:]):
                        stack[position][3] = stripped[len("ident: "):].rstrip(",").rsplit("#", 1)[0]
                    break
        if stripped.endswith(("{", "(", "[")):
            stack.append([indent, index, stripped, None])
    return units


_OWNER_ID = re.compile(r"owner_id: DefId\(\d+:\d+ ~ (?P<path>.+)\),?\Z")
_OWNER_HEADER = re.compile(r"DefId\(\d+:\d+ ~ (?P<path>.+)\) => OwnerNodes \{\Z")


def owner_units(lines: Sequence[str]) -> list[_Unit]:
    """The HIR tree's owners, named by their def path: ``Owner( ... )`` blocks (rustc 1.81), or
    top-level ``DefId(..) => OwnerNodes {`` entries (rustc 1.99), each to the line before the next."""

    heads = [(index, match["path"]) for index, line in enumerate(lines) if (match := _OWNER_HEADER.fullmatch(line))]
    if heads:
        units = []
        for position, (index, path) in enumerate(heads):
            last = heads[position + 1][0] - 1 if position + 1 < len(heads) else len(lines) - 1
            while last > index and not lines[last].strip():
                last -= 1
            units.append(_Unit(path, index, last))
        return units
    units: list[_Unit] = []
    start = indent = None
    path: str | None = None
    for index, line in enumerate(lines):
        stripped = line.lstrip(" ")
        depth = len(line) - len(stripped)
        if start is None:
            if stripped == "Owner(":
                start, indent, path = index, depth, None
            continue
        if path is None:
            match = _OWNER_ID.search(stripped)
            if match:
                path = match["path"]
        if depth == indent and stripped.startswith(")"):
            if path:
                units.append(_Unit(path, start, index))
            start = None
    return units


_DEFID_HEADER = re.compile(r"DefId\(\d+:\d+ ~ (?P<path>.+)\):\Z")


def defid_units(lines: Sequence[str]) -> list[_Unit]:
    """The THIR views' bodies: each ``DefId(.. ~ path):`` header and what follows it."""

    heads = [(index, match["path"]) for index, line in enumerate(lines)
             if (match := _DEFID_HEADER.fullmatch(line))]
    units: list[_Unit] = []
    for position, (index, path) in enumerate(heads):
        last = heads[position + 1][0] - 1 if position + 1 < len(heads) else len(lines) - 1
        while last > index and not lines[last].strip():
            last -= 1
        units.append(_Unit(path, index, last))
    return units


def _item_path(text: str) -> str:
    """The path at the start of ``text``, up to a ``(`` or a lone ``:`` outside angle brackets."""

    depth, index = 0, 0
    while index < len(text):
        character = text[index]
        if character == "<":
            depth += 1
        elif character == ">":
            depth = max(depth - 1, 0)
        elif depth == 0 and text.startswith("::", index):
            index += 2
            continue
        elif depth == 0 and character in "(:":
            return text[:index].strip()
        index += 1
    return text.strip()


def mir_units(lines: Sequence[str]) -> list[_Unit]:
    """The MIR text's bodies (``fn``, ``const``, ``static``; allocations are not anyone's)."""

    units: list[_Unit] = []
    start: int | None = None
    path = ""
    for index, line in enumerate(lines):
        if start is None:
            if line and not line[0].isspace() and not line.startswith(("//", "}")) and line.rstrip().endswith("{"):
                start = index
                path = ""
                for prefix in ("fn ", "const ", "static mut ", "static "):
                    if line.startswith(prefix):
                        path = _item_path(line[len(prefix):])
                        break
            continue
        if line == "}":
            if path:
                units.append(_Unit(path, start, index))
            start = None
    return units


def cfg_units(lines: Sequence[str]) -> list[_Unit]:
    """The MIR graphs' subgraphs (or the one digraph), named by their ``label=<fn path(...)`` line."""

    def label_path(line: str) -> str | None:
        stripped = line.strip()
        if not stripped.startswith("label=<fn "):
            return None
        return _item_path(html.unescape(stripped[len("label=<fn "):]))

    units: list[_Unit] = []
    if lines and not lines[0].startswith("digraph __crate__"):
        for line in lines:
            path = label_path(line)
            if path:
                return [_Unit(path, 0, len(lines) - 1)]
        return []
    start: int | None = None
    path: str | None = None
    for index, line in enumerate(lines):
        if start is None:
            if line.startswith("subgraph ") and line.rstrip().endswith("{"):
                start, path = index, None
            continue
        if path is None:
            path = label_path(line)
        if line == "}":
            if path:
                units.append(_Unit(path, start, index))
            start = None
    return units


_LLVM_DEFINE = re.compile(r'@("[^"\n]*"|[-A-Za-z$._][-A-Za-z$._0-9]*)\s*\(')


def llvm_units(lines: Sequence[str]) -> list[_Unit]:
    """LLVM IR ``define`` blocks (with their ``; Function Attrs:`` line), named by demangled symbol."""

    units: list[_Unit] = []
    start: int | None = None
    path = ""
    for index, line in enumerate(lines):
        if start is None:
            if line.startswith("define "):
                match = _LLVM_DEFINE.search(line)
                start = index - 1 if index and lines[index - 1].startswith("; Function Attrs:") else index
                path = symbol_path(match.group(1)) if match else ""
            continue
        if line == "}":
            if path:
                units.append(_Unit(path, start, index))
            start = None
    return units


_ASM_TYPE = re.compile(r'\s*\.type\s+"?(?P<symbol>[^",\s]+)"?\s*,\s*@function')


def asm_units(lines: Sequence[str]) -> list[_Unit]:
    """Assembly functions: from their ``.section`` directive to ``.size`` (and ``.cfi_endproc``)."""

    units: list[_Unit] = []
    previous = -1
    for index, line in enumerate(lines):
        match = _ASM_TYPE.match(line)
        if match is None or index <= previous:
            continue
        symbol = match["symbol"]
        start, back = index, index - 1
        while back > previous and lines[back].lstrip().startswith(".") and not lines[back].lstrip().startswith(
                (".size", ".cfi_endproc", ".Lfunc_end")):
            start = back
            if lines[back].lstrip().startswith((".section", ".text")):
                break
            back -= 1
        size = re.compile(rf'\s*\.size\s+"?{re.escape(symbol)}"?\s*,')
        end = next((later for later in range(index + 1, len(lines)) if size.match(lines[later])), None)
        if end is None:
            end = next((later - 1 for later in range(index + 1, len(lines)) if _ASM_TYPE.match(lines[later])),
                       len(lines) - 1)
        elif end + 1 < len(lines) and lines[end + 1].strip() == ".cfi_endproc":
            end += 1
        units.append(_Unit(symbol_path(symbol), start, end))
        previous = end
    return units


_UNIT_READERS = {
    "expanded": lambda text, lines: rust_units(text),
    "hir": lambda text, lines: rust_units(text),
    "ast": lambda text, lines: tree_item_units(lines),
    "hir-tree": lambda text, lines: owner_units(lines),
    "thir": lambda text, lines: defid_units(lines),
    "thir-flat": lambda text, lines: defid_units(lines),
    "mir": lambda text, lines: mir_units(lines),
    "mir-cfg": lambda text, lines: cfg_units(lines),
    "llvm-ir": lambda text, lines: llvm_units(lines),
    "llvm-ir-raw": lambda text, lines: llvm_units(lines),
    "asm": lambda text, lines: asm_units(lines),
}


def _select(units: Sequence[_Unit], item: str) -> list[_Unit]:
    """The units of ``item``, outermost first, a unit inside a chosen one not repeated."""

    chosen: list[_Unit] = []
    for unit in sorted((unit for unit in units if names_item(unit.path, item)), key=lambda u: (u.first, -u.last)):
        if chosen and unit.first <= chosen[-1].last:
            continue
        chosen.append(unit)
    return chosen


def filter_view(view: str, text: str, item: str) -> tuple[list[str] | None, list[str], list[str]]:
    """``(lines of item's units, or None when the text holds none of them, every unit's name, notes)``.

    Lines are None and the names empty when the view's text could not be divided into functions at
    all; the caller then returns the whole text and says so.
    """

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    units = _UNIT_READERS[view](text, lines)
    names = _unique(_display(unit.path) for unit in units)
    if not units:
        return None, [], [f"the {view} view's text names no function this probe can find, so item= was not "
                          "applied: the whole view is returned"]
    chosen = _select(units, item)
    if not chosen:
        return None, names, []
    out: list[str] = []
    for unit in chosen:
        if out and out[-1].strip():
            out.append("")
        out.extend(lines[unit.first:unit.last + 1])
    if view == "mir-cfg" and lines and lines[0].startswith("digraph __crate__"):
        out = [lines[0], *out, "}"]
    notes = [f"filtered to {item}: " + ", ".join(_unique(_display(unit.path) for unit in chosen))]
    return out, names, notes


# --------------------------------------------------------------------------
# The views.


def _compile_failure(run: _Run, done: _Done, what: str) -> _Stop | None:
    """A stop when a rustc did not produce its output: a timeout, an environment fault, or its errors."""

    if done.failure:
        return _Stop("environment", done.failure)
    if done.timed_out:
        return _Stop("timeout", f"rustc did not finish {what} within {run.seconds:g} s (the probe's time "
                                "limit); nothing of the view is returned")
    if done.code is not None and done.code != 0:
        diagnostics, raw = run.decode(done.stderr, failed=True)
        found = _ENVIRONMENT_FAILURE.search("\n".join(raw[:200]))
        if found and not any(row.part == "source" for row in diagnostics):
            return _Stop("environment", f"rustc {run.recipe.TOOLCHAIN} or its linker could not run: "
                                        f"{found.group(0)}")
        return _Stop("compile_error", diagnostics=diagnostics)
    return None  # it finished, or was stopped at the output cap (the caller keeps what it wrote and says so)


def _tool_failure(run: _Run, done: _Done, tool: str) -> _Stop | None:
    """A stop when nm or strip did not do its part."""

    if done.failure:
        return _Stop("environment", done.failure)
    if done.timed_out:
        return _Stop("timeout", f"{tool} did not finish within the probe's time limit ({run.seconds:g} s)")
    if done.code != 0:
        return _Stop("environment", f"{tool} failed: {_read(done.stderr, 4000).strip() or f'exit {done.code}'}")
    return None


def _capped_note(run: _Run, view: str) -> str:
    return (f"the {view} output reached the probe's output cap ({run.output_bytes:,} bytes): the view holds "
            "what rustc wrote up to the cap (rustc is stopped there if still running; the last line may be cut)")


def _after_text(run: _Run, view: str, done: _Done, result: _View | _Stop) -> _View | _Stop:
    """A text view's result, with the output cap said where it cut the view."""

    if isinstance(result, _Stop):
        if result.kind == "item_not_found" and done.capped:
            result.message += (f"; the view was cut at the output cap ({run.output_bytes:,} bytes), so a "
                               "function after the cut is not listed")
        return result
    if done.capped:
        result.truncated = True
        result.notes.append(_capped_note(run, view))
    return result


def _codegen_hint(stop: _Stop, run: _Run, view: str) -> _Stop:
    """An item missing from a codegen view: say what the compiler does with such a function."""

    if stop.kind == "item_not_found":
        stop.message += (". A function nothing references is never emitted"
                         + (f", and at O{run.level} one may be inlined into its callers and removed"
                            if run.level else "")
                         + ("; llvm-ir-raw holds every function rustc emitted" if view != "llvm-ir-raw" else ""))
    return stop


def _unpretty_view(run: _Run, view: str, item: str | None) -> _View | _Stop:
    output = run.directory / f"{view}.out"
    done = run.rustc(("-Z", f"unpretty={_UNPRETTY[view]}", "-o", str(output)), bootstrap=True, watch=(output,))
    stop = _compile_failure(run, done, f"the {view} view")
    if stop is not None:
        return stop
    return _after_text(run, view, done, _text_view(view, _read(output, run.output_bytes), item))


def _text_view(view: str, text: str, item: str | None) -> _View | _Stop:
    if item is None:
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return _View(lines)
    filtered, names, notes = filter_view(view, text, item)
    if filtered is None and names:
        return _Stop("item_not_found", f"no function of the {view} view is {item!r}; its functions are: "
                                       + _listing(names))
    if filtered is None:
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return _View(lines, item=None, notes=notes)
    return _View(filtered, item=item, notes=notes)


def _llvm_view(run: _Run, view: str, item: str | None) -> _View | _Stop:
    output = run.directory / "main.ll"
    flags = ["--emit=llvm-ir", "-o", str(output)]
    if view == "llvm-ir-raw":
        flags += ["-C", "no-prepopulate-passes"]
    done = run.rustc(flags, bootstrap=False, watch=(output,))
    stop = _compile_failure(run, done, f"the {view} view")
    if stop is not None:
        return stop
    result = _text_view(view, _read(output, run.output_bytes), item)
    return _after_text(run, view, done, _codegen_hint(result, run, view) if isinstance(result, _Stop) else result)


def _type_sizes_view(run: _Run, item: str | None) -> _View | _Stop:
    """Every ``print-type-size`` block rustc printed; with ``item``, the blocks whose type names it."""
    output = run.directory / "main.o"
    done = run.rustc(("-Zprint-type-sizes", "--emit=obj", "-o", str(output)), bootstrap=True, watch=(output,))
    stop = _compile_failure(run, done, "the type-sizes view")
    if stop is not None:
        return stop
    lines = _read(done.stdout, run.output_bytes).split("\n")
    blocks: list[list[str]] = []
    for line in lines:
        if line.startswith("print-type-size type:"):
            blocks.append([line])
        elif line.startswith("print-type-size") and blocks:
            blocks[-1].append(line)
    if item is not None:
        blocks = [block for block in blocks if item in block[0]]
        if not blocks:
            return _Stop("item_not_found", f"no type of the type-sizes view names {item!r}")
    shown = [line for block in blocks for line in block]
    if not shown:
        return _View(["(rustc printed no type sizes)"], item=item)
    return _View(shown, item=item)


def _check_view(run: _Run) -> _View | _Stop:
    """What rustc says about the source, errors and warnings alike, in its own human rendering, without codegen."""
    output = run.directory / "main.rmeta"
    done = run.rustc(("--emit=metadata", "-o", str(output)), bootstrap=False, watch=(output,))
    if done.failure:
        return _Stop("environment", done.failure)
    diagnostics, raw = run.decode(done.stderr, failed=done.code is not None and done.code != 0)
    text = "\n".join([*(row.rendered for row in diagnostics), *raw])
    lines = [line for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    if done.timed_out:
        return _Stop("timeout", f"rustc did not finish the check within {run.seconds:g} s")
    verdict = "rustc accepted the source" if done.code == 0 else f"rustc refused the source (exit {done.code})"
    return _View([verdict + (": its diagnostics follow" if lines else " and printed no diagnostic"), *lines],
                 compiled=done.code == 0)


def _asm_view(run: _Run, item: str | None) -> _View | _Stop:
    output = run.directory / "main.s"
    done = run.rustc(("--emit=asm", "-o", str(output)), bootstrap=False, watch=(output,))
    stop = _compile_failure(run, done, "the asm view")
    if stop is not None:
        return stop
    result = _text_view("asm", _read(output, run.output_bytes), item)
    return _after_text(run, "asm", done, _codegen_hint(result, run, "asm") if isinstance(result, _Stop) else result)


# -- mir-passes ---------------------------------------------------------------

_PHASES = {1: "Built", 2: "Analysis(Initial)", 3: "Analysis(PostCleanup)", 4: "Runtime(Initial)",
           5: "Runtime(PostCleanup)", 6: "Runtime(Optimized)"}
_DUMP_FILE = re.compile(r"(?P<crate>[^.]+)\.(?P<body>.+?)\.(?P<number>\d{3}-\d{3}|\d-\d-\d{3}|-{7})\.(?P<rest>.+)\."
                        r"(?P<extension>mir|dot)\Z")


# rustc 1.99 numbers a dump <phase>-<subphase>-<pass> (1-1-007.SimplifyCfg-initial); the phase ordinals
# above are 1.81's <ordinal>-<pass> form (005-019.CopyProp).
_PHASE_ORDINAL = {(1, 1): 1, (2, 1): 2, (2, 2): 3, (3, 1): 4, (3, 2): 5, (3, 3): 6}


@dataclass
class _MirEntry:
    body: str  # the body's path, crate-qualified for other crates' shims
    number: str  # NNN-NNN (rustc 1.81), N-N-NNN (rustc 1.99), or ------- for borrowck's own dumps
    name: str
    files: dict[str, Path] = field(default_factory=dict)  # before | after | dump -> file

    @property
    def key(self) -> str:
        return f"{self.number}.{self.name}" if self.number[0].isdigit() else self.name

    @property
    def ordinal(self) -> int | None:
        """The phase's ordinal, 1 (Built) to 6 (Runtime(Optimized)); None for borrowck's own dumps."""
        if not self.number[0].isdigit():
            return None
        if re.fullmatch(r"\d{3}-\d{3}", self.number):
            return int(self.number[:3])
        phase, sub, _pass = self.number.split("-")
        return _PHASE_ORDINAL.get((int(phase), int(sub)), 10 * int(phase) + int(sub))

    @property
    def phase(self) -> str:
        ordinal = self.ordinal
        if ordinal is None:
            return "Analysis(Initial)"
        return _PHASES.get(ordinal, f"phase {self.number.rsplit('-', 1)[0]}")

    def order(self) -> tuple[int, float]:
        if not self.number[0].isdigit():
            # Borrowck dumps once it has the analysis-phase body (002-000) and before CleanupPostBorrowck
            # (002-001): renumber first, then nll and its region graphs.
            return 2, 0.25 if self.name == "renumber" else 0.5 if self.name == "nll" else 0.75
        return self.ordinal or 0, float(int(self.number.rsplit("-", 1)[1]))


def _mir_entries(directory: Path) -> list[_MirEntry]:
    entries: dict[tuple[str, str, str], _MirEntry] = {}
    for path in sorted(directory.iterdir()):
        match = _DUMP_FILE.fullmatch(path.name)
        if match is None:
            continue
        crate, body = match["crate"], match["body"].replace("-", "::")
        body = body if crate == "main" else f"{crate}::{body}"
        number, rest = match["number"], match["rest"]
        if number[0].isdigit():
            name, _, when = rest.rpartition(".")
            if when not in ("before", "after"):
                name, when = rest, "dump"
        else:
            name = re.sub(r"\.\d+(?=\.|\Z)", "", rest, count=1)
            when = "graphviz" if match["extension"] == "dot" else "dump"
        entry = entries.setdefault((body, number, name), _MirEntry(body, number, name))
        entry.files[when] = path
    ordered = sorted(entries.values(), key=lambda entry: (entry.body.startswith(("core::", "alloc::", "std::")),
                                                          entry.body, entry.order(), entry.name))
    return ordered


def _resolve_pass(entries: Sequence[_MirEntry], wanted: str) -> list[_MirEntry] | _Stop:
    """The entries ``wanted`` names, per body: a key (``005-019.CopyProp``), a number or a pass name."""

    text = wanted.strip()
    for exact in (True, False):
        def same(left: str, right: str) -> bool:
            return left == right if exact else left.lower() == right.lower()

        chosen = [entry for entry in entries
                  if same(entry.key, text) or same(entry.number, text) or same(entry.name, text)]
        if chosen:
            break
    else:
        names = _unique(entry.key for entry in entries)
        return _Stop("unknown_pass", f"no MIR pass dump is named {wanted!r}; the passes that dumped are: "
                                     + _listing(names, 120))
    per_body: dict[str, list[_MirEntry]] = {}
    for entry in chosen:
        per_body.setdefault(entry.body, []).append(entry)
    ambiguous = {body: found for body, found in per_body.items() if len(found) > 1}
    if ambiguous:
        body, found = next(iter(ambiguous.items()))
        return _Stop("ambiguous_pass", f"{wanted!r} names {len(found)} MIR pass dumps of {body}: "
                                       + ", ".join(entry.key for entry in found)
                                       + "; give one of those keys")
    return chosen


def _mir_passes_view(run: _Run, item: str | None, pass_name: str | None) -> _View | _Stop:
    dumps = run.directory / "mir-dump"
    dumps.mkdir()
    output = run.directory / "main.mir"
    done = run.rustc(("-Z", f"dump-mir={item or 'all'}", "-Z", f"dump-mir-dir={dumps}", "--emit=mir",
                      "-o", str(output)), bootstrap=True, watch=(dumps, output))
    stop = _compile_failure(run, done, "the MIR pass dumps")
    if stop is not None:
        return stop
    entries = _mir_entries(dumps)
    files = sum(len(entry.files) for entry in entries)
    if item is not None:
        entries = [entry for entry in entries if names_item(entry.body, item)]
        if not entries:
            bodies = _unique(_display(unit.path) for unit in mir_units(_read(output, run.output_bytes).split("\n")))
            return _Stop("item_not_found", f"no MIR body is {item!r}; the crate's bodies are: " + _listing(bodies))
        files = sum(len(entry.files) for entry in entries)
    bodies = len(_unique(entry.body for entry in entries))
    notes = [f"{files} dump files, {len(entries)} entries over {bodies} {'body' if bodies == 1 else 'bodies'}"]
    if done.capped:
        notes.append(_capped_note(run, "mir-passes"))
    details = {"files": files, "entries": len(entries), "bodies": _unique(entry.body for entry in entries)}
    if pass_name is None:
        lines: list[str] = []
        for body in _unique(entry.body for entry in entries):
            mine = [entry for entry in entries if entry.body == body]
            lines.append(f"body {body}: {len(mine)} passes, {sum(len(e.files) for e in mine)} files")
            for entry in mine:
                kinds = " ".join(when for when in ("before", "after", "dump", "graphviz") if when in entry.files)
                label = entry.name + (" (borrowck)" if not entry.number[0].isdigit() else "")
                lines.append(f"  {entry.number:<8} {entry.phase:<22} {label:<46} {kinds}")
        return _View(lines, item=item, notes=notes, truncated=done.capped, details=details)
    resolved = _resolve_pass(entries, pass_name)
    if isinstance(resolved, _Stop):
        return resolved
    lines = []
    for entry in resolved:
        for when in ("before", "after", "dump", "graphviz"):
            path = entry.files.get(when)
            if path is None:
                continue
            if lines:
                lines.append("")
            if when == "graphviz":
                lines.append(f"// {entry.body}: {path.name.split('.', 1)[1]} (Graphviz)")
            body = _read(path, run.output_bytes).split("\n")
            if body and body[-1] == "":
                body.pop()
            lines.extend(body)
        if "before" not in entry.files and entry.number[0].isdigit():
            notes.append(f"{entry.key} of {entry.body} has an after dump only: rustc writes {entry.name!r} once, "
                         f"as the body enters {entry.phase}" if entry.number.endswith("-000") else
                         f"{entry.key} of {entry.body} has no before dump")
    keys = _unique(entry.key for entry in resolved)
    details["pass"] = keys
    return _View(lines, item=item, pass_name=", ".join(keys), notes=notes, truncated=done.capped, details=details)


# -- llvm-passes ---------------------------------------------------------------

_NEW_PM_BANNER = re.compile(r"; \*\*\* IR Dump After (?P<pass>.+?) on (?P<unit>.+) \*\*\*\Z")
_MACHINE_BANNER = re.compile(r"# \*\*\* IR Dump After (?P<pass>.+?) \*\*\*:\Z")
_LEGACY_BANNER = re.compile(r"\*\*\* IR Dump After (?P<pass>.+?) \*\*\*\Z")
_MACHINE_FUNCTION = re.compile(r"# Machine code for function (?P<symbol>[^:\s]+):")


@dataclass
class _LlvmDump:
    ordinal: int
    kind: str  # ir | machine
    name: str
    unit: str
    first: int
    last: int

    @property
    def argument(self) -> str:
        match = re.search(r"\(([-a-z0-9.]+)\)\Z", self.name)
        return match.group(1) if match else ""


def _unit_display(unit: str) -> str:
    """A dump's unit with its symbols demangled: ``gcd``, ``main::main``, ``(a, b)``, ``[module]``."""

    if unit.startswith("(") and unit.endswith(")"):
        return "(" + ", ".join(_display(symbol_path(part.strip())) for part in unit[1:-1].split(",")) + ")"
    if unit.startswith(("[", "<", "loop ")) or " " in unit:
        return unit
    return _display(symbol_path(unit))


def _llvm_dumps(raw: Sequence[str]) -> list[_LlvmDump]:
    dumps: list[_LlvmDump] = []
    for index, line in enumerate(raw):
        if "IR Dump After" not in line:
            continue
        kind, name, unit = "", "", ""
        if (match := _NEW_PM_BANNER.fullmatch(line)) is not None:
            kind, name, unit = "ir", match["pass"], _unit_display(match["unit"])
        elif (match := _MACHINE_BANNER.fullmatch(line)) is not None:
            kind, name = "machine", match["pass"]
            following = raw[index + 1] if index + 1 < len(raw) else ""
            found = _MACHINE_FUNCTION.match(following)
            unit = _display(symbol_path(found["symbol"])) if found else "?"
        elif (match := _LEGACY_BANNER.fullmatch(line)) is not None:
            kind, name = "ir", match["pass"]
            unit = "?"
            for later in raw[index + 1:index + 400]:
                if later.startswith("; ModuleID"):
                    unit = "[module]"
                    break
                if later.startswith(("; Preheader:", "; Loop:")):
                    unit = "<loop>"  # a legacy loop pass prints the loop's blocks, not its function's name
                    break
                if later.startswith("define "):
                    found = _LLVM_DEFINE.search(later)
                    unit = _display(symbol_path(found.group(1))) if found else "?"
                    break
                if "IR Dump After" in later:
                    break
        else:
            continue
        if dumps:
            dumps[-1].last = index - 1
        dumps.append(_LlvmDump(len(dumps) + 1, kind, name, unit, index, len(raw) - 1))
    return dumps


def _resolve_dump(dumps: Sequence[_LlvmDump], wanted: str) -> _LlvmDump | _Stop:
    text = wanted.strip()
    number = text[1:] if text.startswith("#") else text
    if number.isdigit():
        ordinal = int(number)
        if 1 <= ordinal <= len(dumps):
            return dumps[ordinal - 1]
        return _Stop("unknown_pass", f"there is no LLVM dump #{ordinal}; this build printed {len(dumps)} "
                                     "(#1 to #%d)" % len(dumps))
    for exact in (True, False):
        def same(left: str) -> bool:
            return left == text if exact else left.lower() == text.lower()

        found = [dump for dump in dumps if same(dump.name) or (dump.argument and same(dump.argument))]
        if found:
            break
    else:
        names = _unique(dump.name for dump in dumps)
        return _Stop("unknown_pass", f"no LLVM pass that printed is named {wanted!r}; the passes are: "
                                     + _listing(names, 150))
    if len(found) > 1:
        shown = ", ".join(f"#{dump.ordinal} on {dump.unit}" for dump in found[:40])
        more = f", ... ({len(found) - 40} more)" if len(found) > 40 else ""
        return _Stop("ambiguous_pass", f"{wanted!r} printed {len(found)} times: {shown}{more}; give pass='#<n>' "
                                       "for one of them")
    return found[0]


def _llvm_passes_view(run: _Run, item: str | None, pass_name: str | None) -> _View | _Stop:
    notes: list[str] = []
    flags = ["--emit=asm", "-o", str(run.directory / "main.s"), "-C", "llvm-args=-print-after-all"]
    symbols: list[str] = []
    if item is not None:
        raw_ir = run.directory / "main.raw.ll"
        done = run.rustc(("--emit=llvm-ir", "-C", "no-prepopulate-passes", "-o", str(raw_ir)), bootstrap=False,
                         watch=(raw_ir,))
        stop = _compile_failure(run, done, "the IR that names the item's symbols")
        if stop is not None:
            return stop
        text = _read(raw_ir, run.output_bytes).split("\n")
        units = llvm_units(text)
        for unit in _select(units, item):
            define = next(line for line in text[unit.first:unit.last + 1] if line.startswith("define "))
            match = _LLVM_DEFINE.search(define)
            if match:
                symbols.append(match.group(1).strip('"'))
        if not symbols:
            return _Stop("item_not_found", f"rustc emitted no LLVM function for {item!r}; the functions it emitted "
                                           "are: " + _listing(_unique(_display(unit.path) for unit in units))
                                           + ". A function nothing references is never emitted")
        flags += ["-C", "llvm-args=-filter-print-funcs=" + ",".join(symbols)]
        notes.append(f"LLVM printed only {item}'s functions ({', '.join(symbols)}): its function passes, and "
                     "module and CGSCC passes showing those functions alone")
    done = run.rustc(flags, bootstrap=False)
    stop = _compile_failure(run, done, "the LLVM pass dumps")
    if stop is not None:
        return stop
    _diagnostics, raw = run.decode(done.stderr, failed=False)
    dumps = _llvm_dumps(raw)
    if done.capped:
        notes.append(_capped_note(run, "llvm-passes"))
    kinds = {kind: sum(1 for dump in dumps if dump.kind == kind) for kind in ("ir", "machine")}
    details = {"dumps": len(dumps), "ir_dumps": kinds["ir"], "machine_dumps": kinds["machine"],
               "symbols": symbols}
    notes.append(f"{len(dumps)} dumps: {kinds['ir']} of LLVM IR, {kinds['machine']} of machine code")
    if pass_name is None:
        lines = [f"#{dump.ordinal:<5} {dump.kind:<8} {dump.name} on {dump.unit}" for dump in dumps]
        return _View(lines, item=item, notes=notes, truncated=done.capped, details=details)
    resolved = _resolve_dump(dumps, pass_name)
    if isinstance(resolved, _Stop):
        return resolved
    lines = list(raw[resolved.first:resolved.last + 1])
    while lines and not lines[-1].strip():
        lines.pop()
    details["pass"] = f"#{resolved.ordinal} {resolved.name} on {resolved.unit}"
    return _View(lines, item=item, pass_name=f"#{resolved.ordinal} {resolved.name}", notes=notes,
                 truncated=done.capped, details=details)


# -- machine -------------------------------------------------------------------


def _compare_binaries(run: _Run, mine: Path, theirs: Path) -> tuple[bool, list[str], str]:
    """Whether two stripped binaries are byte-identical, and which sections differ (the corpus's ``sections()``)."""

    try:
        same = mine.read_bytes() == theirs.read_bytes()
    except OSError as error:
        return False, [], f"cannot read {theirs}: {error}"
    if same:
        return True, [], ""
    try:
        left, right = run.recipe.sections(mine), run.recipe.sections(theirs)
    except (OSError, ValueError) as error:
        return False, [], f"cannot read the section headers: {error}"
    return False, sorted(key for key in set(left) | set(right) if left.get(key) != right.get(key)), ""


def _machine_view(run: _Run, item: str, reference_binary: Path | None = None) -> _View | _Stop:
    binary = run.directory / "main"
    done = run.rustc(("-o", str(binary)), bootstrap=False, watch=(binary,))
    stop = _compile_failure(run, done, "the binary")
    if stop is not None:
        return stop
    if done.capped:
        return _Stop("environment", f"the linked binary passed the probe's output cap ({run.output_bytes:,} "
                                    "bytes)")
    nm, strip = shutil.which("nm"), shutil.which("strip")
    if not nm or not strip:
        return _Stop("environment", "GNU nm and strip are needed for the machine view: "
                                    + ", ".join(tool for tool, found in (("nm", nm), ("strip", strip)) if not found)
                                    + " not found on PATH")
    listed = run.command((nm, "-S", "--defined-only", str(binary)))
    stop = _tool_failure(run, listed, "nm")
    if stop is not None:
        return stop
    text_symbols: list[tuple[int, int, str, str]] = []
    for line in _read(listed.stdout, run.output_bytes).splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[2] in ("T", "t"):
            address, size = int(fields[0], 16), int(fields[1], 16)
            if size:
                text_symbols.append((address, size, fields[3], symbol_path(fields[3])))
    chosen = [entry for entry in text_symbols
              if path_segments(entry[3])[-1:] == (item,) or entry[2] == item]
    if not chosen:
        names = _unique(_display(entry[3]) for entry in sorted(text_symbols))
        return _Stop("item_not_found", f"the linked binary has no function {item!r} at O{run.level}; its text "
                                       "symbols are: " + _listing(names) + ". A function inlined into every "
                                       "caller, or one nothing references, has no body of its own in the binary; "
                                       "the corpus keeps each target with #[inline(never)] and a main that takes "
                                       "its address")
    stripped = run.directory / "main.stripped"
    removed = run.command((strip, "--strip-all", "-o", str(stripped), str(binary)))
    stop = _tool_failure(run, removed, "strip --strip-all")
    if stop is not None:
        return stop
    from .reader.capstone_input import load_capstone

    run.commands.append(f"rlcrafter.reader.capstone_input.load_capstone({str(stripped)!r})")
    try:
        module = load_capstone(stripped)
    except Exception as error:  # noqa: BLE001 - the reader refuses by raising; named, never raw
        return _Stop("environment", f"the reader could not decode the stripped binary: "
                                    f"{type(error).__name__}: {error}")
    instructions: dict[int, tuple[int, int]] = {}  # address -> (identity, size)
    texts: dict[int, tuple[str, str]] = {}
    undecoded: dict[int, str] = {}
    spans: list[tuple] = []
    for fact in module.facts:
        values = fact.values
        if fact.relation == "capstone_instruction":
            instructions[values[2]] = (values[1], values[3])
        elif fact.relation == "capstone_text":
            texts[values[0]] = (values[1], values[2])
        elif fact.relation == "capstone_undecoded":
            undecoded[values[1]] = values[2]
        elif fact.relation == "data_span":
            spans.append(values)
    lines: list[str] = []
    symbols: list[dict[str, object]] = []
    for address, size, symbol, demangled in sorted(chosen):
        inside = sorted(at for at in (*instructions, *undecoded) if address <= at < address + size)
        if len(chosen) > 1:
            lines.append(f"; {_display(demangled)} ({symbol}) at {address:#x}, {size} bytes")
        for at in inside:
            if at in instructions:
                mnemonic, operands = texts.get(instructions[at][0], ("", ""))
                lines.append(f"{at:#x}: {mnemonic} {operands}".rstrip())
            else:
                lines.append(f"{at:#x}: (undecoded) {undecoded[at]}")
        symbols.append({"symbol": symbol, "name": _display(demangled), "address": address, "size": size,
                        "instructions": sum(1 for at in inside if at in instructions)})
    for _binary, section, address, size, writable, initialized in spans:
        lines.append(f"data_span {section} {address:#x} size={size} writable={str(writable).lower()} "
                     f"initialized={str(initialized).lower()}")
    details: dict[str, object] = {"symbols": symbols, "data_spans": len(spans), "binary_bytes": _size(stripped)}
    first = symbols[0]
    notes = [f"{first['name']} at {first['address']:#x}, {first['size']} bytes, {first['instructions']} instructions "
             f"in the stripped binary; then its {len(spans)} data_span rows"]
    if reference_binary is not None:
        same, differing, problem = _compare_binaries(run, stripped, reference_binary)
        details["same_as_reference"] = same
        details["differing_sections"] = differing
        label = reference_binary.name
        if problem:
            notes.append(f"not compared with {label}: {problem}")
        elif same:
            notes.append(f"this stripped binary is byte-identical to {label}")
        else:
            notes.append(f"this stripped binary differs from {label} in "
                         + (", ".join(differing) if differing else "bytes outside its sections")
                         + ("; its .text is byte-identical" if differing and ".text" not in differing else ""))
    return _View(lines, item=item, notes=notes, details=details)


# --------------------------------------------------------------------------
# The entry point.


def _level(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 3 else None
    if isinstance(value, str) and value.strip() in ("0", "1", "2", "3"):
        return int(value.strip())
    return None


def _flag(value: object) -> bool | None | str:
    """A check setting: True, False, None (rustc's default), or the string that was not one."""

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("on", "true", "yes", "1"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("off", "false", "no", "0"):
        return False
    return str(value)


def _configured(value: float | int | None, variable: str, default: float) -> float:
    if value is not None:
        return float(value)
    raw = (os.environ.get(variable) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as error:
        raise ProbeError(f"{variable} must be a number, not {raw!r}") from error


def probe(
    source: str,
    *,
    opt_level: int,
    view: str,
    item: str | None = None,
    pass_name: str | None = None,
    offset: int = 0,
    limit: int | None = DEFAULT_LIMIT,
    overflow_checks: bool | None = None,
    debug_assertions: bool | None = None,
    timeout_seconds: float | None = None,
    output_bytes: int | None = None,
    page_chars: int | None = None,
    reference_binary: str | Path | None = None,
    crate_type: str = "bin",
) -> ProbeResult:
    """Compile ``source`` as the corpus builds its inputs at ``opt_level`` and return one page of ``view``.

    ``item`` filters the view to one function (required by ``machine``); ``pass_name`` picks one pass of
    ``mir-passes`` or ``llvm-passes``; ``offset`` and ``limit`` page the view by lines (``limit=None``:
    the rest), ``page_chars`` caps a page's characters.  ``overflow_checks`` and ``debug_assertions``
    override rustc's default at the level.  ``reference_binary`` (machine view): a stripped binary the
    result says this build is, or is not, byte-identical to, naming the sections that differ.  Never
    raises for anything about the call's arguments or the source: a refusal is a result.
    """

    started = time.monotonic()
    base = {"item": item, "pass_name": pass_name}

    def refuse(kind: str, message: str, **extra) -> ProbeResult:
        fields = {**base, "opt_level": _level(opt_level), **extra}
        return replace(_refused(str(view), kind, message, **fields),
                       elapsed_ms=int((time.monotonic() - started) * 1000))

    if not isinstance(view, str) or view not in VIEWS:
        return refuse("unknown_view", f"unknown view {view!r}; the views are: {', '.join(VIEWS)}")
    if crate_type not in ("bin", "lib"):
        return refuse("bad_argument", f"crate_type must be bin or lib, not {crate_type!r}")
    if crate_type == "lib" and view == "machine":
        return refuse("bad_argument", "machine reads a linked executable; use crate_type=bin and an explicit main")
    level = _level(opt_level)
    if level is None:
        return refuse("bad_argument", f"opt_level must be 0, 1, 2 or 3 (-C opt-level), not {opt_level!r}")
    if not isinstance(source, str):
        return refuse("bad_argument", f"source must be Rust text, not {type(source).__name__}")
    if item is not None and (not isinstance(item, str) or not _IDENTIFIER.fullmatch(item)):
        return refuse("bad_argument", f"item must be a function's name (an identifier), not {item!r}")
    if pass_name is not None and view not in ("mir-passes", "llvm-passes"):
        return refuse("bad_argument", f"pass= picks one pass of the mir-passes or llvm-passes view; the {view} "
                                      "view has no passes")
    if pass_name is not None and (not isinstance(pass_name, str) or not pass_name.strip()):
        return refuse("bad_argument", f"pass must be a pass's name or number, not {pass_name!r}")
    if view == "machine" and item is None:
        return refuse("bad_argument", "the machine view shows one function's instructions: give item=, the "
                                      "function's name")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return refuse("bad_argument", f"offset must be a line offset, 0 or more, not {offset!r}")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        return refuse("bad_argument", f"limit must be a number of lines, 1 or more, not {limit!r}")
    checks: tuple[str, ...] = ()
    for flag, value in (("overflow-checks", overflow_checks), ("debug-assertions", debug_assertions)):
        setting = _flag(value)
        if isinstance(setting, str):
            return refuse("bad_argument", f"{flag} must be on, off or unset (rustc's default), not {value!r}")
        if setting is not None:
            checks += ("-C", f"{flag}={'on' if setting else 'off'}")
    try:
        seconds = _configured(timeout_seconds, SECONDS_VARIABLE, DEFAULT_SECONDS)
        cap = int(_configured(output_bytes, OUTPUT_VARIABLE, DEFAULT_OUTPUT_BYTES))
    except ProbeError as error:
        return refuse("environment", str(error))
    if seconds <= 0 or cap < 0:
        return refuse("bad_argument", "the time limit must be positive; output_bytes must be nonnegative (0 has no cap)")
    overflow, debug = _flag(overflow_checks), _flag(debug_assertions)
    settings = {"opt_level": level, "overflow_checks": overflow, "debug_assertions": debug, "crate_type": crate_type}
    root = os.environ.get(ROOT_VARIABLE) or None
    try:
        if root:
            Path(root).mkdir(parents=True, exist_ok=True)
        holder = tempfile.TemporaryDirectory(prefix="rlcrafter-probe-", dir=root, ignore_cleanup_errors=True)
    except OSError as error:
        return refuse("environment", f"the probe could not make its temporary directory: {error}", **settings)
    with holder as name:
        directory = Path(name)
        try:
            run = _Run(directory, seconds, cap, level, checks, source.count("\n") + 1, crate_type)
        except ProbeError as error:
            return refuse("environment", str(error), **settings)
        run.source.write_text(source, encoding="utf-8", errors="surrogatepass")
        try:
            if view in _UNPRETTY:
                produced = _unpretty_view(run, view, item)
            elif view in ("llvm-ir", "llvm-ir-raw"):
                produced = _llvm_view(run, view, item)
            elif view == "asm":
                produced = _asm_view(run, item)
            elif view == "mir-passes":
                produced = _mir_passes_view(run, item, pass_name)
            elif view == "llvm-passes":
                produced = _llvm_passes_view(run, item, pass_name)
            elif view == "type-sizes":
                produced = _type_sizes_view(run, item)
            elif view == "check":
                produced = _check_view(run)
            else:
                produced = _machine_view(run, item, Path(reference_binary) if reference_binary else None)
            diagnostics = _final_diagnostics(run, produced)
        except OSError as error:
            produced, diagnostics = _Stop("environment", f"the probe could not use its directory: {error}"), []
        commands = tuple(run.commands)
        common = dict(settings, commands=commands, command=_view_command(commands),
                      elapsed_ms=int((time.monotonic() - started) * 1000))
        if isinstance(produced, _Stop) and produced.kind == "compile_error":
            return ProbeResult(view=view, compiled=False, diagnostics=tuple(produced.diagnostics),
                               notes=tuple(run.notes), **base, **common)
        if isinstance(produced, _Stop):
            return replace(_refused(view, produced.kind, produced.message, **base, **common),
                           diagnostics=tuple(diagnostics), notes=tuple(run.notes))
        chosen, cut = _page(produced.lines, offset, limit, page_chars)
        total = len(produced.lines)
        notes = [*run.notes, *produced.notes]
        if cut:
            notes.append(f"line {offset + 1} is longer than a page ({page_chars:,} characters); its start is shown")
        if offset >= total and total:
            notes.append(f"offset {offset} is past the end of the view ({total} lines)")
        following = offset + len(chosen)
        return ProbeResult(
            view=view, lines=tuple(chosen), total_lines=total, offset=offset,
            next_offset=following if following < total and chosen else None,
            item=produced.item, pass_name=produced.pass_name, compiled=produced.compiled, diagnostics=tuple(diagnostics),
            notes=tuple(notes), truncated=produced.truncated or cut,
            details=types.MappingProxyType(dict(produced.details)), **common,
        )


def _final_diagnostics(run: _Run, produced: _View | _Stop) -> list[RustDiagnostic]:
    """The warnings (and, on a compile error, the errors) every rustc of this call reported, decoded."""

    if isinstance(produced, _Stop) and produced.kind == "compile_error":
        return produced.diagnostics
    found: list[RustDiagnostic] = []
    seen: set[tuple] = set()
    for stderr in run.rustc_stderr:
        rows, _raw = run.decode(stderr, failed=False)
        for row in rows:
            key = (row.level, row.code, row.message, row.line, row.column)
            if key not in seen:
                seen.add(key)
                found.append(row)
    return found


def _view_command(commands: Sequence[str]) -> str:
    rustc = [command for command in commands if " rustc " in f" {command} "]
    return rustc[-1] if rustc else (commands[-1] if commands else "")


def _page(lines: Sequence[str], offset: int, limit: int | None, page_chars: int | None) -> tuple[list[str], bool]:
    chosen: list[str] = []
    used = 0
    window = lines[offset:] if limit is None else lines[offset:offset + limit]
    for line in window:
        if page_chars is not None and not chosen and len(line) > page_chars:
            return [line[:page_chars]], True
        if page_chars is not None and used + len(line) + 1 > page_chars:
            break
        chosen.append(line)
        used += len(line) + 1
    return chosen, False


# --------------------------------------------------------------------------
# By hand.


def _rendered(row: RustDiagnostic) -> str:
    where = f" (line {row.line}, column {row.column})" if row.line else f" ({row.part})"
    code = f"[{row.code}] " if row.code else ""
    return f"{row.level}: {code}{row.message}{where}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m rlcrafter.compiler_probe",
        description="Compile one Rust source as the corpus builds its inputs and print one view of it.",
    )
    parser.add_argument("source", help="a Rust source file (binary by default; --crate-type lib needs no main)")
    parser.add_argument("--view", required=True, choices=VIEWS)
    parser.add_argument("--crate-type", choices=("bin", "lib"), default="bin")
    parser.add_argument("--opt-level", default="0", help="0-3 (-C opt-level); default 0")
    parser.add_argument("--item", help="a function's name: filter the view to it (required by --view machine)")
    parser.add_argument("--pass", dest="pass_name", help="one pass of mir-passes or llvm-passes")
    parser.add_argument("--offset", type=int, default=0, help="the page's first line, 0-based")
    parser.add_argument("--limit", type=int, default=None, help="lines per page; default: the whole view")
    parser.add_argument("--overflow-checks", choices=("on", "off"), help="default: rustc's at the level")
    parser.add_argument("--debug-assertions", choices=("on", "off"), help="default: rustc's at the level")
    parser.add_argument("--timeout", type=float, default=None, help=f"seconds; default {DEFAULT_SECONDS:g} "
                                                                     f"or ${SECONDS_VARIABLE}")
    parser.add_argument("--quiet", action="store_true", help="print only the header and the page")
    arguments = parser.parse_args(argv)
    try:
        source = Path(arguments.source).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        print(f"compiler_probe: cannot read {arguments.source}: {error}", file=sys.stderr)
        return 2
    result = probe(source, opt_level=arguments.opt_level, view=arguments.view, item=arguments.item,
                   pass_name=arguments.pass_name, offset=arguments.offset, limit=arguments.limit,
                   overflow_checks=arguments.overflow_checks, debug_assertions=arguments.debug_assertions,
                   timeout_seconds=arguments.timeout, crate_type=arguments.crate_type)
    print(result.text)
    if not arguments.quiet:
        for row in result.diagnostics:
            print(_rendered(row), file=sys.stderr)
            if row.level == "error" and row.rendered:
                print("  " + row.rendered.rstrip().replace("\n", "\n  "), file=sys.stderr)
        if result.refusal:
            print(f"refused ({result.refused}): {result.refusal}", file=sys.stderr)
        for note in result.notes:
            print(f"note: {note}", file=sys.stderr)
        print(f"command: {result.command}", file=sys.stderr)
        print(f"elapsed: {result.elapsed_ms} ms", file=sys.stderr)
    if result.refused:
        return 2
    return 1 if result.compiled is False else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_PAGE_LINES",
    "ProbeError",
    "ProbeResult",
    "REFUSALS",
    "VIEWS",
    "VIEW_DESCRIPTIONS",
    "corpus_program",
    "corpus_recipe",
    "filter_view",
    "names_item",
    "path_segments",
    "probe",
    "symbol_path",
]
