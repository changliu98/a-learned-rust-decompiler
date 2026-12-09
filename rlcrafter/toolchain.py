"""The toolchain, in one place: which rustc, which LLVM, which helper binaries.

Everything that compiles Rust or LLVM IR reads these.  There is one
toolchain, the image's (``toolchain/``; Chang, 2026-10-07: "we should make
everything consistent, all through docker"): the corpus is built by it, the
oracle compiles with it, the probe reads its dumps, the agent's shell runs
it.  Nothing here pins a version: the image names its own in
``/opt/TOOLCHAIN`` and in the variables its Dockerfile sets, and a run
outside the image names one the same way or is refused by name.

* ``RLCRAFTER_RUST_TOOLCHAIN``: the rustup toolchain name every ``rustup run``
  uses (the image sets it to its pinned mainstream stable).
* ``RLCRAFTER_LLVM_BIN``: the directory of ``llvm-as``, ``clang`` and ``llc`` of
  the LLVM major rustc bundles (``/usr/lib/llvm-<N>/bin`` in the image).  A
  tool is found under its plain name or its ``-<major>`` suffix.
* ``RLCRAFTER_FLOWLOG_INTERP_BIN``, ``RLCRAFTER_RUSTMETRICS_BIN``: prebuilt
  helper binaries, when the tree's own ``target/`` directories are not used.
"""
from __future__ import annotations

import functools
import os
import re
import subprocess
from pathlib import Path

MARKER = Path("/opt/TOOLCHAIN")  # the image's receipt: rust=, llvm=, python=, coreutils= lines
RUN_SCRIPT = "toolchain/run.sh"


class ToolchainError(RuntimeError):
    """No toolchain is named here; the message says how one is."""


@functools.lru_cache(maxsize=1)
def image_receipt() -> dict[str, str]:
    """The image's ``/opt/TOOLCHAIN`` as a mapping, or {} outside the image."""
    try:
        text = MARKER.read_text(encoding="utf-8")
    except OSError:
        return {}
    receipt: dict[str, str] = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() and value.strip():
            receipt[key.strip()] = value.strip()
    return receipt


def in_image() -> bool:
    return bool(image_receipt())


def rust_toolchain() -> str:
    """The rustup toolchain name: the variable, else the image's own; refused by name with neither."""
    named = os.environ.get("RLCRAFTER_RUST_TOOLCHAIN", "").strip()
    if named:
        return named
    pinned = image_receipt().get("rust", "")
    if pinned:
        return pinned
    raise ToolchainError(
        "no Rust toolchain is named: the framework runs in the toolchain image "
        f"({RUN_SCRIPT} <command>), which names its own; outside it, RLCRAFTER_RUST_TOOLCHAIN "
        "names a rustup toolchain and RLCRAFTER_LLVM_BIN its LLVM tools"
    )


def rustup_run(tool: str, *arguments: str) -> tuple[str, ...]:
    """``rustup run <toolchain> <tool> ...``."""
    return ("rustup", "run", rust_toolchain(), tool, *arguments)


def llvm_bin() -> Path:
    """The LLVM tools' directory: the variable, else the image's ``/usr/lib/llvm-<N>/bin``; refused by name."""
    named = os.environ.get("RLCRAFTER_LLVM_BIN", "").strip()
    if named:
        return Path(named)
    major = image_receipt().get("llvm", "")
    if major:
        candidate = Path(f"/usr/lib/llvm-{major}/bin")
        if candidate.is_dir():
            return candidate
    raise ToolchainError(
        "no LLVM tools directory is named: the toolchain image sets RLCRAFTER_LLVM_BIN "
        f"({RUN_SCRIPT} <command>); outside it, RLCRAFTER_LLVM_BIN names the directory of "
        "llvm-as, clang and llc of the LLVM major the toolchain's rustc bundles"
    )


def llvm_major() -> int:
    """The LLVM major rustc bundles (``rustc -vV``), else the image's receipt."""
    return _llvm_major_of(rust_toolchain())


@functools.lru_cache(maxsize=8)
def _llvm_major_of(toolchain: str) -> int:
    fallback = image_receipt().get("llvm", "")
    try:
        probe = subprocess.run(("rustup", "run", toolchain, "rustc", "-vV"), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        probe = None
    found = re.search(r"^LLVM version: (\d+)", probe.stdout, re.M) if probe is not None else None
    if found:
        return int(found.group(1))
    if fallback.isdigit():
        return int(fallback)
    raise ToolchainError(f"rustup run {toolchain} rustc -vV names no LLVM version, and no image receipt stands in")


def llvm_tool(name: str) -> str:
    """The path of an LLVM tool: ``<bin>/<name>``, else ``<bin>/<name>-<major>``, else the suffixed name on PATH."""
    directory = llvm_bin()
    for candidate in (directory / name, directory / f"{name}-{llvm_major()}"):
        if candidate.is_file() or candidate.is_symlink():
            return str(candidate)
    return f"{name}-{llvm_major()}"


def rustc_receipt() -> dict[str, str]:
    """``rustc -vV`` of the toolchain as a mapping (release, commit-hash, LLVM version, host)."""
    probe = subprocess.run(rustup_run("rustc", "-vV"), capture_output=True, text=True, timeout=60)
    receipt = {"toolchain": rust_toolchain()}
    for line in probe.stdout.splitlines():
        key, _, value = line.partition(": ")
        if value:
            receipt[key.strip()] = value.strip()
    return receipt


def rustc_release(verbose_line: str) -> str:
    """The release of a ``rustc -vV`` first line, ``rustc 1.99.0 (b940084d7 2026-09-28)`` -> ``1.99.0``."""
    parts = verbose_line.split()
    return parts[1] if len(parts) >= 2 and parts[0] == "rustc" else verbose_line.strip()


__all__ = ["MARKER", "RUN_SCRIPT", "ToolchainError", "image_receipt", "in_image", "llvm_bin", "llvm_major",
           "llvm_tool", "rust_toolchain", "rustc_receipt", "rustc_release", "rustup_run"]
