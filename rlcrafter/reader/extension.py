"""Reader clauses: the agent's own readers of the stripped binary (DESIGN 14).

A :class:`~rlcrafter.engine.engine.ReaderClause` is one ``.code python``
block of a rule file.  Chang, 2026-10-07: "provide a capstone interface and
allow llms to add initial fact, they can add loaded info with capstone with
stripped binary as much as they want, as long as it is from stripped
binary."  This module is the trusted side of that interface:

* :func:`lint_reader` is the policy, read off the Python's syntax tree
  before anything runs: the block imports only the modules the interface
  names (``capstone``, ``struct``, ``re`` and the pure stdlib helpers), never
  reaches for files, the environment, processes, the interpreter's own
  internals or dunder attributes, and writes no integer literal that looks
  like one program's address -- the anti-enumeration guard in this language.
* :func:`check_reader` adds what the lint cannot see: a relation name that a
  step, a contract or the reader already owns is refused by name.
* :func:`run_reader` runs the block once per binary in a sandbox
  (``extension_runner.py``): in a container of the toolchain image when one
  can be started here (``toolchain_sandbox``, the sandbox the agent's shell
  uses too: the binary and the runner read-only, no network, no other file;
  DESIGN 17), else under bubblewrap when it works here (the interpreter's
  prefix read-only, a scratch directory holding a copy of the binary, no
  network, no other file), or through Landlock inside the verified training
  container, with only the stripped input and common runtime files readable.
  No unisolated process fallback is permitted. The level is reported in every
  receipt.  The block sees ``image`` (sections, bytes, the entries the read
  was rooted at, a Capstone decoder) and ``cs`` (the capstone module),
  nothing else.
* :func:`reader_facts` turns the rows into frontend facts beside the
  reader's own, cached per (clause, binary).

Every refusal names the clause and the row or line it rejected.
"""
from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from ..engine.provenance import Derivation

_RUNNER = Path(__file__).with_name("extension_runner.py")
ALLOWED_MODULES = frozenset({
    "capstone", "struct", "re", "collections", "itertools", "functools", "math", "bisect",
    "enum", "dataclasses", "typing", "operator", "string", "heapq", "array", "binascii",
})
FORBIDDEN_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars", "getattr",
    "setattr", "delattr", "input", "breakpoint", "exit", "quit", "memoryview",
})
# Relation families trusted code and the steps own; a reader clause names none of them.
RESERVED_PREFIXES = (
    "capstone_", "data_", "library_", "oracle_", "rust_", "ty_", "adt_",
    "asm_", "llvm_", "mir_", "thir_", "hir_", "ast_", "rewrite_", "next_", "restructure_",
    "machine_", "lir_",
)
LITERAL_FLOOR = 1 << 20


class ReaderError(Exception):
    """A reader clause refused by name: what, where, and the rule it broke."""

    def __init__(self, message, *, diagnostics=None):
        self.diagnostics = diagnostics or {}
        super().__init__(message + ('\n' + json.dumps(self.diagnostics, ensure_ascii=False)
                                    if self.diagnostics else ''))


def _text(value):
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else (value or '')


def _plain(value: int) -> bool:
    """A size or a mask, not an address: a power of two or one less than it."""
    return value & (value - 1) == 0 or (value + 1) & value == 0


def lint_reader(clause) -> str | None:
    """The reader policy over the block's syntax tree; the sentence of the first fault, else None."""
    body = clause.body
    from ..limits import get as get_limit
    identity_guard = get_limit('learning.staging_guard')
    try:
        tree = ast.parse(body)
    except SyntaxError as error:
        return f"reader clause {clause.identifier}: not Python: {error.msg} at line {error.lineno} of the block"
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        where = f"line {line} of the block" if line else "the block"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for name in names:
                root = name.split(".")[0]
                if root not in ALLOWED_MODULES:
                    return (f"reader clause {clause.identifier} imports {name!r} at {where}; a reader reads the "
                            f"stripped binary through image and cs only, and may import "
                            f"{', '.join(sorted(ALLOWED_MODULES))}")
            if isinstance(node, ast.ImportFrom) and node.level:
                return f"reader clause {clause.identifier}: a relative import at {where}; there is no package to import from"
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            return (f"reader clause {clause.identifier} names {node.id!r} at {where}; a reader has no file, "
                    "process, environment or interpreter access -- the stripped binary arrives as image")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return (f"reader clause {clause.identifier} reaches for {node.attr!r} at {where}; dunder attributes "
                    "are the interpreter's own")
        elif identity_guard and isinstance(node, ast.Constant) and type(node.value) is int and node.value >= LITERAL_FLOOR and not _plain(node.value):
            return (f"reader clause {clause.identifier} writes the integer {node.value} ({node.value:#x}) at {where}, "
                    "which looks like one program's address; compute addresses from the image (a size or a mask "
                    "written as 1 << 20 or 0xffff is fine)")
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and any(n in FORBIDDEN_NAMES for n in node.names):
            return f"reader clause {clause.identifier}: global {', '.join(node.names)} at {where}"
    return None


def _reserved(relation: str) -> str:
    """Why a reader may not declare ``relation``, or an empty string."""
    for prefix in RESERVED_PREFIXES:
        if relation.startswith(prefix):
            return f"the {prefix}* family is reserved (contracts)"
    try:
        from ..steps import reserving_contract
    except Exception:  # the steps module is optional here; the reserved prefixes stand on their own
        return ""
    contract = reserving_contract(relation)
    if contract:
        return f"contracts/{contract}.yaml reserves it"
    return ""


def check_reader(clause) -> None:
    """Refuse a clause the policy rejects: the lint, then the relation names."""
    fault = lint_reader(clause)
    if fault:
        raise ReaderError(fault)
    for relation, columns in clause.relations:
        reason = _reserved(relation)
        if reason:
            raise ReaderError(f"reader clause {clause.identifier} declares {relation!r}: {reason}; a reader "
                              "relation takes a name of the agent's own")


def _limit(name: str, default):
    try:
        from ..limits import get as get_limit
        return get_limit(f"reader.{name}")
    except Exception:
        return default


@functools.lru_cache(maxsize=1)
def sandbox_level() -> str:
    """``docker`` when a container of the toolchain image can run the clause (the one sandbox the shell uses
    too, DESIGN 17), else ``bubblewrap`` when a bubblewrap sandbox runs the interpreter and Capstone here,
    else ``landlock`` inside the verified training container; otherwise refuse.
    ``RLCRAFTER_READER_SANDBOX`` names a level to hold to; the legacy process
    request also requires the training container and Landlock."""
    forced = os.environ.get("RLCRAFTER_READER_SANDBOX", "").strip()
    if forced == "process":
        from ..training_isolation import IsolationError, require_training_runtime
        try:
            require_training_runtime()
        except IsolationError as error:
            raise ReaderError(str(error)) from None
        return "landlock"
    if forced != "bubblewrap":
        from ..sandbox.container import sandbox_level as container_level
        if container_level()[0] == "docker":
            return "docker"
    if shutil.which("bwrap") is None:
        from ..training_isolation import IsolationError, require_training_runtime
        try:
            require_training_runtime()
        except IsolationError as error:
            raise ReaderError(str(error)) from None
        return "landlock"
    scratch = Path(tempfile.mkdtemp(prefix="rlcrafter-reader-probe-"))
    try:
        command = _bwrap_command(scratch) + [sys.executable, "-I", "-c", "import capstone; print(capstone.__version__)"]
        probe = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if probe.returncode == 0 and probe.stdout.strip():
            return "bubblewrap"
        raise ReaderError("bubblewrap could not isolate the reader; no process fallback is allowed here")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReaderError(f"reader isolation unavailable: {error}") from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _bwrap_command(scratch: Path) -> list[str]:
    command = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
               "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
               "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--setenv", "HOME", "/sandbox/work",
               "--dev", "/dev", "--tmpfs", "/tmp", "--proc", "/proc"]
    for directory in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ld.so.cache", "/etc/alternatives"):
        if Path(directory).exists():
            command += ["--ro-bind", directory, directory]
    prefix = Path(sys.prefix).resolve()
    if not str(prefix).startswith("/usr"):
        command += ["--ro-bind", str(prefix), str(prefix)]
    command += ["--ro-bind", str(_RUNNER), "/sandbox/runner.py", "--bind", str(scratch), "/sandbox/work",
                "--chdir", "/sandbox/work", "--"]
    return command


def run_reader(clause, binary: str | Path, *, entry: int | None, machine: str,
               entries: tuple[int, ...] = (), end: int | None = None,
               ranges: tuple[tuple[int, int], ...] = (), diagnostics=None) -> dict[str, list[list[object]]]:
    """Run one sandboxed reader without charging shared GC to its child deadline."""
    # Also protect callers outside a function evaluation. A completed child
    # must not be reported as exceeding 30 s because its parent was in GC.
    from ..pipeline.collection import protected
    with protected():
        return _run_reader(clause, binary, entry=entry, machine=machine, entries=entries,
                           end=end, ranges=ranges, diagnostics=diagnostics)


def _run_reader(clause, binary: str | Path, *, entry: int | None, machine: str,
                entries: tuple[int, ...] = (), end: int | None = None,
                ranges: tuple[tuple[int, int], ...] = (), diagnostics=None) -> dict[str, list[list[object]]]:
    """Run one clause over one stripped binary in the sandbox; its rows per relation, validated.

    ``entry``, exclusive ``end`` and ``ranges`` describe the frozen target;
    the full stripped binary remains available for selectively loaded context.
    """
    binary = Path(binary)
    if not binary.is_file():
        raise ReaderError(f"reader clause {clause.identifier}: the stripped binary {binary} is not a file")
    seconds = float(_limit("extension_seconds", 30.0))
    job = {"entry": entry, "entries": list(entries), "end": end, "ranges": list(ranges),
           "machine": machine, "source": clause.body,
           "relations": {name: list(columns) for name, columns in clause.relations},
           "limits": {"memory_mib": int(_limit("extension_memory_mib", 2048))}}
    level = sandbox_level()
    if level == "docker":
        return _rows_of(clause, binary, _run_in_container(clause, binary, job, seconds), level, diagnostics)
    scratch = Path(tempfile.mkdtemp(prefix="rlcrafter-reader-"))
    try:
        shutil.copyfile(binary, scratch / "input.elf")
        if level == "bubblewrap":
            job["binary"] = "/sandbox/work/input.elf"
            command = _bwrap_command(scratch) + [sys.executable, "-I", "/sandbox/runner.py"]
            env = None
        else:
            job["binary"] = str(scratch / "input.elf")
            from ..training_isolation import IsolationError, reader_command
            try:
                command = reader_command(_RUNNER, scratch)
            except IsolationError as error:
                raise ReaderError(str(error)) from None
            env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(scratch)}
        try:
            completed = subprocess.run(command, input=json.dumps(job), capture_output=True, text=True,
                                       timeout=seconds, cwd=scratch, env=env)
        except subprocess.TimeoutExpired as error:
            raise ReaderError(f"reader clause {clause.identifier} ({clause.name}) exceeded {seconds:g} s on "
                              f"{binary.name} (reader.extension_seconds)",
                              diagnostics=dict(stdout=_text(error.stdout), stderr=_text(error.stderr))) from None
        except OSError as error:
            raise ReaderError(f"reader clause {clause.identifier}: the sandbox could not start: {error}") from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return _rows_of(clause, binary, completed, level, diagnostics)


def _run_in_container(clause, binary: Path, job: dict, seconds: float) -> subprocess.CompletedProcess:
    """The clause in a sibling container of the toolchain image: the binary and the runner read-only, the
    job on stdin, no network, no other file (toolchain_sandbox)."""
    from ..sandbox.container import SandboxError, run_in_container

    job["binary"] = "/sandbox/input.elf"
    try:
        code, stdout, stderr, timed_out = run_in_container(
            ["python3", "-I", "/sandbox/runner.py"],
            mounts=[(binary, "/sandbox/input.elf", True), (_RUNNER, "/sandbox/runner.py", True)],
            stdin=json.dumps(job), seconds=seconds, memory_mib=int(_limit("extension_memory_mib", 2048)),
            pids=64, cpus=1.0, prefix="rlcrafter-reader")
    except SandboxError as error:
        raise ReaderError(f"reader clause {clause.identifier} ({clause.name}): {error}") from None
    if timed_out:
        raise ReaderError(f"reader clause {clause.identifier} ({clause.name}) exceeded {seconds:g} s on "
                          f"{binary.name} (reader.extension_seconds)",
                          diagnostics=dict(stdout=_text(stdout), stderr=_text(stderr)))
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


def _rows_of(clause, binary: Path, completed: subprocess.CompletedProcess, level: str,
             diagnostics=None) -> dict[str, list[list[object]]]:
    """The runner's JSON result as validated rows per declared relation."""
    report = dict(reader=clause.identifier, sandbox=level, exit_code=completed.returncode,
                  stderr=_text(completed.stderr))
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        report['stdout'] = _text(completed.stdout)
        raise ReaderError(f"reader clause {clause.identifier} ({clause.name}) returned no result "
                          f"(exit {completed.returncode})", diagnostics=report) from None
    if not isinstance(result, dict):
        raise ReaderError(f'reader clause {clause.identifier}: invalid result',
                          diagnostics={**report, 'stdout': _text(completed.stdout)})
    report.update({key: value for key, value in result.items() if key != 'rows'})
    if diagnostics is not None:
        diagnostics.update(report)
    if 'error' in result or completed.returncode:
        raise ReaderError(f"reader clause {clause.identifier} ({clause.name}) on {binary.name}: "
                          f"{result.get('error', 'sandbox failed')}", diagnostics=report)
    declared = dict(clause.relations)
    rows = result.get("rows", {})
    if not isinstance(rows, dict):
        raise ReaderError(f'reader clause {clause.identifier}: rows must be a relation map', diagnostics=report)
    for relation, relation_rows in rows.items():
        if relation not in declared:
            raise ReaderError(f"reader clause {clause.identifier} returned rows of undeclared {relation!r}",
                              diagnostics=report)
        if not isinstance(relation_rows, list):
            raise ReaderError(f'reader clause {clause.identifier}: {relation} must contain rows', diagnostics=report)
        for row in relation_rows:
            if not isinstance(row, list):
                raise ReaderError(f'reader clause {clause.identifier}: invalid {relation} row {row!r}',
                                  diagnostics=report)
            if len(row) != len(declared[relation]):
                raise ReaderError(f"reader clause {clause.identifier}: a {relation} row has {len(row)} cells, "
                                  f"not {len(declared[relation])}", diagnostics=report)
    report['status'] = 'completed'
    report['row_counts'] = {relation: len(rows.get(relation, [])) for relation in declared}
    if diagnostics is not None:
        diagnostics.update(report)
    return {relation: rows.get(relation, []) for relation in declared}


def _binary_digest(path: Path) -> str:
    info = path.stat()
    return _binary_digest_of(str(path), info.st_size, info.st_mtime_ns)


@functools.lru_cache(maxsize=64)
def _binary_digest_of(path: str, size: int, modified: int) -> str:
    """The ELF's digest, once per file version: a reader clause's cache key, not a verification."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@functools.lru_cache(maxsize=4096)
def _cached_rows(identifier: str, body: str, relations: tuple, binary: str, digest: str, entry: int | None,
                 machine: str, entries: tuple[int, ...] = (),
                 end: int | None = None,
                 ranges: tuple[tuple[int, int], ...] = ()) -> tuple[tuple[tuple[str, tuple[object, ...]], ...], str]:
    class _Clause:  # the cache key carries the clause's content; the runner needs only these
        pass
    clause = _Clause()
    clause.identifier, clause.body, clause.relations, clause.name = identifier, body, relations, relations[0][0]
    diagnostics = {}
    rows = run_reader(clause, binary, entry=entry, machine=machine, entries=entries,
                      end=end, ranges=ranges, diagnostics=diagnostics)
    return (tuple((relation, tuple(_cell(value) for value in row)) for relation, relation_rows in rows.items()
                  for row in relation_rows), json.dumps(diagnostics))


def _cell(value: object) -> object:
    return value if value is None or type(value) in (int, str, bool) else str(value)


def reader_facts(readers: Sequence[object], module, *, diagnostics=None) -> tuple[tuple[str, tuple[object, ...], Derivation], ...]:
    """The rows of every reader clause of a program over ``module``'s stripped binary, as frontend facts."""
    if not readers:
        return ()
    from .contract import require_function
    try:
        require_function(module)
    except ValueError as error:
        raise ReaderError(str(error)) from error
    binary = str(getattr(module, "binary_path", "") or "")
    if not binary:
        raise ReaderError("reader clauses read the stripped binary, and this input names none "
                          "(a text assembly input or a cache without its binary binding)")
    path = Path(binary)
    if not path.is_file():
        raise ReaderError(f"reader clauses read the stripped binary, and {binary} is not a file")
    digest = _binary_digest(path)
    entries = tuple(sorted({int(f.values[1]) for f in module.facts if f.relation == "capstone_entry"}))
    entry = entries[0] if len(entries) == 1 else None
    machine = str(getattr(module, "machine", "") or "x86-64")
    end = module.function_end
    ranges = tuple(tuple(span) for span in module.code_ranges)
    facts: list[tuple[str, tuple[object, ...], Derivation]] = []
    for clause in readers:
        try:
            rows, report = _cached_rows(clause.identifier, clause.body, tuple(clause.relations), str(path), digest,
                                       entry, machine, entries, end, ranges)
        except ReaderError as error:
            if diagnostics is not None:
                diagnostics.append(dict(error.diagnostics, reader=clause.identifier, status='failed', error=str(error)))
            raise
        if diagnostics is not None:
            diagnostics.append(json.loads(report))
        provenance = Derivation("frontend", source=binary, detail=f"reader clause {clause.identifier} ({clause.name})")
        facts.extend((relation, values, provenance) for relation, values in rows)
    return tuple(facts)


def reader_receipt(readers: Sequence[object], module) -> dict[str, object]:
    """What ran, for a report: the clauses, their relations, the sandbox level and the row counts."""
    diagnostics = []
    facts = reader_facts(readers, module, diagnostics=diagnostics)
    counts: dict[str, int] = {}
    for relation, _values, _provenance in facts:
        counts[relation] = counts.get(relation, 0) + 1
    return {"sandbox": sandbox_level(), "clauses": [c.identifier for c in readers], "rows": counts,
            "diagnostics": diagnostics}
