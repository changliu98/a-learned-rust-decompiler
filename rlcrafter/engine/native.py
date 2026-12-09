"""Functions the rule base defines in Rust: compiled, loaded and called here.

A :class:`~rlcrafter.engine.engine.FunctionClause` is one ``.code rust`` block of a
rule file whose ``pub fn`` is a computed term of the rule language.  Under
the FlowLog backend the engine compiles that block itself, inside the
program's generated ``.code rust`` section (``flowlog_interp_backend``).
Everything that evaluates terms in THIS process -- the reference evaluator,
the witness re-join behind ``trace_fact``, the translation's folding of
variable-free terms, and staging's own check that a function compiles --
goes through this module instead: the same source, compiled by the same
rustc with the same flags into a small shared library, called over the same
i64 cells.  One definition, one native body, two hosts; a function cannot
mean one thing per backend.

What crosses the boundary is the engine's cell encoding
(:mod:`rlcrafter.engine.provenance`): an integer below 2**61 in magnitude is its own
cell, everything else is an opaque handle in [2**62, 2**63).  A result must
be an integer in that range or one of the call's own input cells handed
back; anything else is refused by name, because a value in the handle range
that no process ever encoded would be misread as an interned value.

A panic inside the function -- a division by zero, an index past a slice --
is caught at the boundary and comes back as a :class:`FunctionError` naming
the function and the line of its own definition, never as a process abort
and never as a raw Rust envelope (recurring lesson 2).

The lint (:func:`lint_function`) is policy, not a sandbox: a function is a
pure computation over its cells, and the block may not reach for files,
the clock, the environment, threads, global mutable state or unsafe code.
The literal floor is the anti-enumeration guard in this language: an
integer literal in [2**32, 2**63) is where minted identities and interned
handles live, so one written into a body is a fact of one program restated
as code.
"""

from __future__ import annotations

from ..limits import get as get_limit
from ..pipeline import budget

import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from .engine import FunctionClause, FunctionError
from .provenance import _SELF_INT_BOUND, Scalar, scalar_cell

# Bumped whenever the generated wrapper or the calling convention changes: it
# is part of every library's cache digest.
_ABI = "ink-function-abi-v1-i64-bool"

# The block's first line sits this many lines below the top of the generated
# file (the crate attribute and the ``mod`` line), so a rustc or panic line
# minus this is a line of the function as the author wrote it.
_BODY_LINE_OFFSET = 2

_CRATE_HEAD = (
    "#![allow(dead_code, unused_imports, unused_variables, unused_mut, "
    "unused_parens, non_snake_case, non_upper_case_globals, unused_assignments)]\n"
    "mod u {\n"
)

_WRAPPER = r"""
}
use std::cell::RefCell;
thread_local! {
    static INK_LAST_PANIC: RefCell<String> = RefCell::new(String::new());
}
static INK_HOOK: std::sync::Once = std::sync::Once::new();
fn ink_install_hook() {
    INK_HOOK.call_once(|| {
        std::panic::set_hook(Box::new(|info| {
            let message = if let Some(text) = info.payload().downcast_ref::<&str>() {
                text.to_string()
            } else if let Some(text) = info.payload().downcast_ref::<String>() {
                text.clone()
            } else {
                String::from("panic")
            };
            let (line, column) = match info.location() {
                Some(at) => (at.line(), at.column()),
                None => (0, 0),
            };
            INK_LAST_PANIC.with(|last| {
                *last.borrow_mut() = format!("{}\u{1f}{}\u{1f}{}", line, column, message)
            });
        }));
    });
}
#[no_mangle]
pub extern "C" fn ink_call(arguments: *const i64, argument_count: usize, output: *mut i64) -> i32 {
    ink_install_hook();
    if argument_count != ARITY || (argument_count != 0 && arguments.is_null()) || output.is_null() {
        return 2;
    }
    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let a: &[i64] = if argument_count == 0 {
            &[]
        } else {
            unsafe { std::slice::from_raw_parts(arguments, argument_count) }
        };
        let value: i64 = RESULT;
        unsafe { output.write(value) };
    }));
    if outcome.is_ok() { 0 } else { 1 }
}
#[no_mangle]
pub extern "C" fn ink_panic_message(buffer: *mut u8, capacity: usize) -> usize {
    INK_LAST_PANIC.with(|last| {
        let text = last.borrow();
        let bytes = text.as_bytes();
        let count = bytes.len().min(capacity);
        if count > 0 && !buffer.is_null() {
            unsafe { std::ptr::copy_nonoverlapping(bytes.as_ptr(), buffer, count) };
        }
        bytes.len()
    })
}
"""


def render_crate(function: FunctionClause) -> str:
    """The whole Rust source one function compiles to, wrapper included."""

    arguments = ", ".join(f"a[{index}]" for index in range(function.arity))
    invocation = f"u::{function.name}({arguments})"
    result = invocation if function.returns == "i64" else f"i64::from({invocation})"
    wrapper = _WRAPPER.replace("ARITY", str(function.arity)).replace("RESULT", result)
    return _CRATE_HEAD + function.body + "\n" + wrapper


# ------------------------------------------------------------------ the lint


# Comments and literals carry no code: the lint reads the rest.  Lifetimes
# (`'a`) are not char literals because the pattern wants the closing quote
# straight after one character.
_NOISE = re.compile(
    r"//[^\n]*"
    r"|/\*.*?\*/"
    r"|b?\"(?:\\.|[^\"\\])*\""
    r"|b?r#*\".*?\"#*"
    r"|'(?:\\.|[^'\\])'",
    re.S,
)

# (pattern over the de-noised body, what it reaches for).  Named by what the
# refusal has to say, not by every spelling that could reach it -- this is
# policy a worker reads, not a sandbox an adversary probes.
_DENIED: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bunsafe\b"), "unsafe code"),
    (re.compile(r"\bextern\b"), "foreign functions"),
    (re.compile(r"\b(?:global_)?asm\s*!"), "inline assembly"),
    (
        re.compile(r"\b(?:include|include_str|include_bytes|env|option_env)\s*!"),
        "files or the environment at compile time",
    ),
    (re.compile(r"\b(?:print|println|eprint|eprintln|dbg)\s*!"), "output"),
    (
        re.compile(
            r"\b(?:std|core|alloc)\s*::\s*(?:fs|process|net|env|io|thread|sync|os|"
            r"time|alloc|ptr|hint|intrinsics|arch|ffi|cell|panic|any|task|future)\b"
        ),
        "the operating system, the clock, threads, raw pointers or shared "
        "mutable state through std",
    ),
    (re.compile(r"\b(?:std|core)\s*::\s*mem\s*::\s*(?:transmute|forget|zeroed|uninitialized)\b"),
        "reinterpreting memory"),
    (re.compile(r"\bstatic\s+mut\b"), "global mutable state"),
    (re.compile(r"\bthread_local\s*!"), "thread-local state"),
    (
        re.compile(
            r"\b(?:RefCell|Cell|OnceCell|OnceLock|LazyLock|Lazy|Mutex|RwLock|"
            r"Atomic(?:Bool|I8|I16|I32|I64|Isize|U8|U16|U32|U64|Usize|Ptr))\b"
        ),
        "interior mutability, which is how state would survive between calls",
    ),
    (re.compile(r"\bBox\s*::\s*(?:leak|from_raw|into_raw)\b"), "leaked or raw allocations"),
)

_INTEGER_LITERAL = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:0x[0-9a-fA-F_]+|0o[0-7_]+|0b[01_]+|\d[\d_]*)"
    r"(?:[iu](?:8|16|32|64|128|size))?"
    r"(?![A-Za-z0-9_.])"
)
_LITERAL_FLOOR = 1 << 32
_LITERAL_CEILING = 1 << 63


def _literal_value(text: str) -> int | None:
    body = re.sub(r"[iu](?:8|16|32|64|128|size)$", "", text).replace("_", "")
    try:
        if body.startswith("0x"):
            return int(body[2:], 16)
        if body.startswith("0o"):
            return int(body[2:], 8)
        if body.startswith("0b"):
            return int(body[2:], 2)
        return int(body, 10)
    except ValueError:
        return None


def lint_function(function: FunctionClause) -> str | None:
    """The sentence refusing this body, or None when it is admissible."""

    if re.search(r"^\s*#!", function.body, re.M):
        return (
            f"function {function.name}: a crate-level attribute ('#![...]') is "
            "not admitted; the block is one module of a larger program, and "
            "item attributes ('#[inline]') are enough for a function"
        )
    code = _NOISE.sub(" ", function.body)
    for pattern, what in _DENIED:
        if pattern.search(code):
            return (
                f"function {function.name}: {what} is not admitted in a "
                "function body. A function is a pure computation over its "
                "integer cells: it reads no file, no clock and no environment, "
                "keeps no state between calls and runs no unsafe code, so "
                "that the same inputs give the same result on every engine "
                "and every round. Arithmetic, comparisons, loops, slices, "
                "Vec, HashMap, HashSet and the rest of the std collections "
                "are all admitted"
            )
    for match in _INTEGER_LITERAL.finditer(code):
        value = _literal_value(match.group())
        if value is not None and _LITERAL_FLOOR <= value < _LITERAL_CEILING:
            return (
                f"function {function.name}: the literal {match.group()} lies in "
                "[2**32, 2**63), the range where the engine keeps minted "
                "identities and interned values, so a body holding it is a "
                "fact of one program restated as code -- an id or a handle "
                "copied out of query_facts names nothing in the next program. "
                "Compute with the inputs instead. Masks at or above 2**63 "
                "(0xFFFF_FFFF_FFFF_FFFF) and named constants (i64::MAX) are "
                "not literals in that range and stay admitted"
            )
    return None


# ------------------------------------------------------------ the compiler


class NativeFunction:
    """One compiled, loaded function, callable over scalars."""

    def __init__(self, function: FunctionClause, library: ctypes.CDLL, path: Path):
        self.function = function
        self.path = path
        self._library = library
        self._call = library.ink_call
        self._call.argtypes = (
            ctypes.POINTER(ctypes.c_int64),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_int64),
        )
        self._call.restype = ctypes.c_int32
        self._message = library.ink_panic_message
        self._message.argtypes = (ctypes.c_char_p, ctypes.c_size_t)
        self._message.restype = ctypes.c_size_t

    def call(self, values: tuple[Scalar, ...]) -> Scalar:
        function = self.function
        if len(values) != function.arity:
            raise FunctionError(
                f"{function.name} takes {function.arity} argument(s) -- "
                f"{function.signature} -- and was called with {len(values)}"
            )
        cells = [scalar_cell(value) for value in values]
        arguments = (ctypes.c_int64 * max(len(cells), 1))(*cells)
        output = ctypes.c_int64(0)
        status = self._call(arguments, len(cells), ctypes.byref(output))
        if status == 1:
            raise FunctionError(self._panic_sentence())
        if status != 0:
            raise FunctionError(
                f"{function.name}: the native call boundary refused status "
                f"{status}; the compiled library and this process disagree about "
                "the function's arity, which is a fault in the harness's own code"
            )
        cell = output.value
        if function.returns == "bool":
            return bool(cell)
        if -_SELF_INT_BOUND < cell < _SELF_INT_BOUND:
            return cell
        for value, argument in zip(values, cells):
            if argument == cell:
                return value
        raise FunctionError(
            f"{function.name} returned {cell}, which is neither an integer in "
            "the engine's range (below 2**61 in magnitude) nor one of its own "
            "inputs handed back; a result outside that range would be misread "
            "as an interned value, so it is refused"
        )

    def _panic_sentence(self) -> str:
        length = self._message(None, 0)
        buffer = ctypes.create_string_buffer(length + 1)
        self._message(buffer, length)
        raw = buffer.raw[:length].decode("utf-8", errors="replace")
        line, _column, message = (raw.split("\x1f", 2) + ["", "", ""])[:3]
        try:
            number = int(line) - _BODY_LINE_OFFSET
        except ValueError:
            number = 0
        body_lines = self.function.body.count("\n") + 1
        where = (
            f" at line {number} of its definition"
            if 1 <= number <= body_lines
            else ""
        )
        return (
            f"function {self.function.name} panicked{where}: {message or 'panic'}. "
            "A panic refuses every row that reaches the call; guard the "
            "condition in the function or in the clause that calls it"
        )


def _rustc() -> str:
    return os.environ.get("RUSTC") or "rustc"


_VERSION_LOCK = threading.Lock()
_VERSION: dict[str, str] = {}


def rustc_version() -> str:
    """The compiler's own version line, or a refusal naming what is missing."""

    command = _rustc()
    with budget.locked(_VERSION_LOCK):
        cached = _VERSION.get(command)
        if cached is not None:
            return cached
        if shutil.which(command) is None:
            raise FunctionError(
                f"rustc is not available on this host ({command!r} is not on "
                "PATH), so a function written in Rust cannot be compiled here. "
                "Pools source toolchain/env-rust.sh; a bare run needs a rustc "
                "on PATH or RUSTC pointing at one"
            )
        try:
            completed = subprocess.run(
                [command, "--version"], capture_output=True, text=True,
                timeout=min(get_limit("pipeline.rust_version_seconds"), budget.remaining())
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            budget.check()
            raise FunctionError(f"cannot run {command} --version: {error}") from error
        if completed.returncode != 0:
            raise FunctionError(
                f"{command} --version failed: {completed.stderr.strip()[:400]}"
            )
        _VERSION[command] = completed.stdout.strip()
        return _VERSION[command]


def cache_root() -> Path:
    """Where compiled functions live: beside the engine's own call cache.

    ``RLCRAFTER_FUNCTION_CACHE_DIR`` names it outright; otherwise the engine's
    ``FLOWLOG_CALL_CACHE`` (which pools already place on execute-node
    scratch) gets a subdirectory, and a bare run falls back to the user's
    cache directory.  Content-addressed, so every process pointed at one
    directory shares every function it ever compiled.
    """

    named = os.environ.get("RLCRAFTER_FUNCTION_CACHE_DIR", "").strip()
    if named:
        return Path(named)
    engine = os.environ.get("FLOWLOG_CALL_CACHE", "").strip()
    if engine:
        return Path(engine) / "rlcrafter-functions"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg) / "rlcrafter" / "functions"
    home = os.environ.get("HOME", "").strip()
    if home:
        return Path(home) / ".cache" / "rlcrafter" / "functions"
    return Path(tempfile.gettempdir()) / "rlcrafter-functions"


def _digest(function: FunctionClause, version: str) -> str:
    hasher = hashlib.sha256()
    for part in (_ABI, version, function.name, ",".join(function.parameters), function.returns, function.body):
        hasher.update(part.encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def _library_name(digest: str) -> str:
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    return f"libink_fn_{digest[:16]}{suffix}"


_LOADED: dict[str, NativeFunction] = {}
_LOAD_LOCK = threading.Lock()
_COMPILE_LOCKS: dict[str, threading.Lock] = {}


def compile_function(function: FunctionClause) -> NativeFunction:
    """The loaded native body of ``function``, compiling it on first sight.

    Content-addressed on disk (ABI, rustc version, signature, body) and
    memoised in this process; concurrent compiles of one digest serialise
    on a per-digest lock, and a library is published by rename so a killed
    compiler never leaves a half-written one behind.
    """

    budget.check()
    version = rustc_version()
    digest = _digest(function, version)
    with _LOAD_LOCK:
        loaded = _LOADED.get(digest)
        if loaded is not None:
            return loaded
        lock = _COMPILE_LOCKS.setdefault(digest, threading.Lock())
    with budget.locked(lock):
        with _LOAD_LOCK:
            loaded = _LOADED.get(digest)
            if loaded is not None:
                return loaded
        directory = cache_root() / digest
        library_path = directory / _library_name(digest)
        if not library_path.is_file():
            _compile(function, digest, directory, library_path)
        try:
            library = ctypes.CDLL(str(library_path))
        except OSError:
            # A damaged cache entry must not poison this digest for good:
            # rebuild beside it and load that.
            _compile(function, digest, directory, library_path)
            try:
                library = ctypes.CDLL(str(library_path))
            except OSError as error:
                raise FunctionError(
                    f"function {function.name}: the compiled library at "
                    f"{library_path} cannot be loaded: {error}"
                ) from error
        native = NativeFunction(function, library, library_path)
        with _LOAD_LOCK:
            _LOADED[digest] = native
        return native


def _compile(function: FunctionClause, digest: str, directory: Path, library_path: Path) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise FunctionError(
            f"cannot create the function cache {directory}: {error}"
        ) from error
    unique = f"{os.getpid()}.{threading.get_ident()}"
    source_path = directory / f"module.{unique}.rs"
    temporary = directory / f"library.{unique}.tmp"
    source_path.write_text(render_crate(function), encoding="utf-8")
    command = [
        _rustc(),
        "--edition=2021",
        "--crate-type=cdylib",
        "-C", "opt-level=3",
        "-C", "panic=unwind",
        "--crate-name", f"ink_fn_{digest[:16]}",
        str(source_path),
        "-o", str(temporary),
    ]
    try:
        budget.check()
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=min(get_limit("pipeline.rust_compile_seconds"), budget.remaining()))
    except (OSError, subprocess.TimeoutExpired) as error:
        temporary.unlink(missing_ok=True)
        budget.check()
        raise FunctionError(f"cannot run rustc for function {function.name}: {error}") from error
    if completed.returncode != 0:
        temporary.unlink(missing_ok=True)
        source_path.unlink(missing_ok=True)
        raise FunctionError(decode_rustc(function, completed.stderr))
    try:
        os.replace(temporary, library_path)
        os.replace(source_path, directory / "module.rs")
    except OSError as error:
        raise FunctionError(
            f"cannot publish the compiled library for {function.name}: {error}"
        ) from error


_LOCATION = re.compile(r"^\s*-->\s*(?P<path>[^:\n]+):(?P<line>\d+):(?P<column>\d+)\s*$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def decode_rustc(function: FunctionClause, stderr: str) -> str:
    """rustc's diagnostics as one sentence about the function as written.

    Locations are re-based onto the block's own lines, the generated wrapper
    is never named, and the ``error: aborting`` tail is dropped: what a
    reader needs is which line of their function and what the compiler said
    about it.
    """

    text = _ANSI.sub("", stderr)
    body_lines = function.body.count("\n") + 1
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            blocks.append("\n".join(current).rstrip())
            current.clear()

    for line in text.splitlines():
        if re.match(r"^(error|warning)(\[[A-Z0-9]+\])?:", line):
            flush()
            if line.startswith("error: aborting") or "generated" in line and "warning" in line:
                continue
            current.append(line)
            continue
        if not current:
            continue
        located = _LOCATION.match(line)
        if located is not None:
            number = int(located.group("line")) - _BODY_LINE_OFFSET
            where = (
                f"line {number} of the function"
                if 1 <= number <= body_lines
                else "the generated wrapper around the function"
            )
            current.append(f"  --> {where}, column {located.group('column')}")
            continue
        current.append(line)
    flush()
    errors = [block for block in blocks if block.startswith("error")]
    shown = "\n".join(errors[:3]) if errors else "\n".join(blocks[:3])
    if len(shown) > 1800:
        shown = shown[:1800] + "\n  ..."
    more = f" ({len(errors) - 3} more errors not shown)" if len(errors) > 3 else ""
    return (
        f"function {function.name} does not compile{more}. rustc says, with "
        f"lines counted inside the block you wrote:\n{shown}"
    )


def check_function(function: FunctionClause) -> NativeFunction:
    """Refuse an inadmissible or uncompilable function, else hand back its body."""

    refusal = lint_function(function)
    if refusal is not None:
        raise FunctionError(refusal)
    return compile_function(function)


def call_function(function: FunctionClause, values: tuple[Scalar, ...]) -> Scalar:
    """Compute one call of a defined function over scalars."""

    return compile_function(function).call(values)


__all__ = [
    "NativeFunction",
    "cache_root",
    "call_function",
    "check_function",
    "compile_function",
    "decode_rustc",
    "lint_function",
    "render_crate",
    "rustc_version",
]
