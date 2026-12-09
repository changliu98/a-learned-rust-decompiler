"""Compiler support beside compile_rust (DESIGN 15).

Chang, 2026-10-07: "add tool calls to let agent take notes and compiler
related support".  Tools over the pinned toolchain and the text the
agent already has:

* ``demangle`` -- Rust symbols, legacy and v0, as a reader clause reads them
  out of the stripped binary's tables.
* ``explain_error`` -- ``rustc --explain`` for one diagnostic code.
* ``read_std`` and ``search_std`` -- the toolchain's standard library source
  (the ``rust-src`` component), paged and searched: how a body the agent
  sees monomorphized in a binary was written.
* ``read_attributes`` -- parsed attribute tokens, source spans and scopes,
  without assigning semantic or recovery labels.

Every refusal names what was asked and what exists instead.
"""
from __future__ import annotations

import functools
import re
import subprocess
from pathlib import Path

from ..errors import LLMError
from ...toolchain import rust_toolchain, rustup_run

_ERROR_CODE = re.compile(r"E\d{4}\Z")
_CRATES = ("core", "alloc", "std")
_STD_PAGE_DEFAULT, _STD_PAGE_MAX = 200, 2000
_SEARCH_DEFAULT, _SEARCH_MAX = 50, 500


@functools.lru_cache(maxsize=4)
def _sysroot(toolchain: str) -> Path | None:
    try:
        done = subprocess.run([*rustup_run("rustc"), "--print", "sysroot"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def _library_root() -> Path:
    sysroot = _sysroot(rust_toolchain())
    root = (sysroot / "lib" / "rustlib" / "src" / "rust" / "library") if sysroot else None
    if root is None or not root.is_dir():
        raise LLMError(
            f"the standard library source is not installed for the pinned toolchain {rust_toolchain()} "
            f"(rustup component add rust-src --toolchain {rust_toolchain()}); the image has it"
        )
    return root


def _page(lines: list[str], offset: object, limit: object, default: int, most: int) -> tuple[list[str], int, int | None]:
    if offset is None:
        offset = 0
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise LLMError(f"offset= is a line offset, 0 or more, not {offset!r}")
    count = default if limit is None else limit
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise LLMError(f"limit= is a number of lines, 1 or more, not {limit!r}")
    count = min(count, most)
    chosen = lines[offset:offset + count]
    following = offset + len(chosen)
    return chosen, offset, (following if following < len(lines) and chosen else None)


class CompilerTools:
    """Compiler experiments, source inspection and decoded diagnostics."""

    def read_attributes(self, source: str, offset: object = 0, limit: object = 100) -> dict[str, object]:
        """Parse attribute syntax with syn; report no guessed recovery or binary evidence."""
        from ...oracle.readability import ReadabilityError, measure

        if not isinstance(source, str):
            raise LLMError("read_attributes takes Rust source text")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise LLMError("read_attributes: offset is a nonnegative integer and limit is 1 to 500")
        try:
            # An older installed image may carry the metrics-only binary. Build
            # the checked-out parser offline with the image's compiler instead
            # of interpreting a missing field as an empty attribute collection.
            document = measure(source, role="attribute source", current_sources=True)
        except ReadabilityError as error:
            raise LLMError(str(error)) from error
        rows = document.get("attributes")
        if document.get("attributes_schema") != "rlcrafter.rust-attributes.v1" or not isinstance(rows, list):
            raise LLMError("the attribute parser did not return rlcrafter.rust-attributes.v1")
        end = min(offset + limit, len(rows))
        return {"ok": True, "schema": document["attributes_schema"],
                "attributes": rows[offset:end], "total": len(rows), "offset": offset,
                "next_offset": end if end < len(rows) else None,
                "note": "Syntax before macro expansion, with attachment scopes, one-based lines and character columns, "
                        "and exclusive span ends. "
                        "cfg_attr and unsafe wrappers retain their tokens. No claim of compiler acceptance, "
                        "binary identifiability, original-attribute recovery, or attribute effects is made."}

    def demangle(self, symbols: object = None) -> dict[str, object]:
        """Each symbol's demangled path (legacy or v0), or null when it is no Rust symbol."""

        from ...library.std_index import demangle_legacy, demangle_v0, v0_demangler

        if isinstance(symbols, str):
            symbols = [symbols]
        if not isinstance(symbols, (list, tuple)) or not symbols or not all(isinstance(s, str) for s in symbols):
            raise LLMError("demangle takes symbols=[...]: a list of symbol names as strings (at most 500)")
        if len(symbols) > 500:
            raise LLMError(f"demangle takes at most 500 symbols at once; this call gave {len(symbols)}")
        result: dict[str, object] = {}
        schemes: dict[str, str] = {}
        pending_v0: list[str] = []
        for symbol in symbols:
            text = symbol.strip()
            if text.startswith("_ZN"):
                result[symbol] = demangle_legacy(text)
                schemes[symbol] = "legacy"
            elif text.startswith("_R"):
                pending_v0.append(symbol)
                schemes[symbol] = "v0"
            else:
                result[symbol] = text if text else None
                schemes[symbol] = "plain"
        tool = None
        if pending_v0:
            mapping, tool = demangle_v0([s.strip() for s in pending_v0])
            for symbol in pending_v0:
                result[symbol] = mapping.get(symbol.strip())
        unresolved = [s for s in symbols if result.get(s) is None and schemes[s] != "plain"]
        note = "Legacy symbols are demangled by the framework's own reader; v0 symbols by " + (
            f"{tool}" if tool else "no demangler, which is not installed here (rustfilt or llvm-cxxfilt)")
        return {"ok": True, "demangled": result, "schemes": schemes, "unresolved": unresolved, "note": note + "."}

    def explain_error(self, code: str = "", offset: object = None, limit: object = None) -> dict[str, object]:
        """rustc --explain for one error code, paged by lines."""

        if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code.strip().upper()):
            raise LLMError(f"explain_error takes code=E followed by four digits, such as E0308, not {code!r}")
        code = code.strip().upper()
        try:
            done = subprocess.run([*rustup_run("rustc"), "--explain", code], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LLMError(f"rustc --explain {code} could not run: {error}") from None
        if done.returncode != 0:
            raise LLMError(f"rustc {rust_toolchain()} has no explanation for {code}: {done.stderr.strip()[:200]}")
        lines = done.stdout.rstrip("\n").split("\n")
        chosen, start, following = _page(lines, offset, limit, _STD_PAGE_DEFAULT, _STD_PAGE_MAX)
        return {"ok": True, "code": code, "toolchain": rust_toolchain(), "lines": chosen, "offset": start,
                "total_lines": len(lines), "next_offset": following}

    def read_std(self, path: str = "", offset: object = None, limit: object = None) -> dict[str, object]:
        """One page of one file of the standard library source, relative to library/."""

        root = _library_root()
        if not isinstance(path, str) or not path.strip():
            crates = sorted(p.name for p in root.iterdir() if p.is_dir())
            raise LLMError(f"read_std takes path=<a file under library/>, e.g. core/src/num/mod.rs; the crates are {crates}")
        relative = Path(path.strip())
        if relative.is_absolute() or ".." in relative.parts:
            raise LLMError("path= is relative to library/ and may not climb out of it")
        target = (root / relative)
        if target.is_dir():
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())[:200]
            return {"ok": True, "path": str(relative), "directory": entries, "toolchain": rust_toolchain(),
                    "note": "a directory: its entries, for a path= that names a file"}
        if not target.is_file():
            parent = target.parent if target.parent.is_dir() else root
            nearby = sorted(p.name for p in parent.iterdir())[:40]
            raise LLMError(f"{relative} is no file of the standard library source; {parent.relative_to(root) or '.'} holds {nearby}")
        lines = target.read_text(encoding="utf-8", errors="replace").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        chosen, start, following = _page(lines, offset, limit, _STD_PAGE_DEFAULT, _STD_PAGE_MAX)
        numbered = [f"{start + i + 1}: {line}" for i, line in enumerate(chosen)]
        return {"ok": True, "path": str(relative), "toolchain": rust_toolchain(), "lines": numbered, "offset": start,
                "total_lines": len(lines), "next_offset": following}

    def search_std(self, pattern: str = "", crate: str = "all", limit: object = None) -> dict[str, object]:
        """Lines of the standard library source matching a regular expression."""

        root = _library_root()
        if not isinstance(pattern, str) or not pattern:
            raise LLMError("search_std takes pattern=<a regular expression>")
        try:
            expression = re.compile(pattern)
        except re.error as error:
            raise LLMError(f"pattern= is not a regular expression: {error}") from None
        if crate not in (*_CRATES, "all"):
            raise LLMError(f"crate= is one of {', '.join(_CRATES)} or all, not {crate!r}")
        count = _SEARCH_DEFAULT if limit is None else limit
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise LLMError("limit= is a number of matches, 1 or more")
        count = min(count, _SEARCH_MAX)
        crates = _CRATES if crate == "all" else (crate,)
        matches: list[dict[str, object]] = []
        scanned = 0
        for name in crates:
            for file in sorted((root / name / "src").rglob("*.rs")):
                scanned += 1
                try:
                    text = file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for number, line in enumerate(text.split("\n"), 1):
                    if expression.search(line):
                        matches.append({"path": str(file.relative_to(root)), "line": number, "text": line.strip()[:240]})
                        if len(matches) > count:
                            break
                if len(matches) > count:
                    break
            if len(matches) > count:
                break
        truncated = len(matches) > count
        return {"ok": True, "pattern": pattern, "crates": list(crates), "files_scanned": scanned,
                "matches": matches[:count], "truncated": truncated,
                "note": "read_std(path=, offset=line-1) opens a match in place." + (" More matched than shown; narrow the pattern." if truncated else "")}
