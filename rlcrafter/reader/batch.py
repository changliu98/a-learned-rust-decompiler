"""Read retired batch metadata for oracle records; never load it as pipeline input."""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path

from .facts import AssemblyError

FORMAT = "ink.asm.batch.v1"


def read_manifest(path: str | Path) -> dict:
    """The batch manifest at ``path``, its build list checked for shape."""

    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise AssemblyError(f"{path}: expected a standalone batch manifest ({FORMAT})")
    builds = document.get("builds")
    if not isinstance(builds, list) or not builds:
        raise AssemblyError(f"{path}: a standalone batch manifest lists its builds")
    for row in builds:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row.get(key)
                                                for key in ("label", "function", "module")):
            raise AssemblyError(f"{path}: every build names its label, function and module")
    labels = [row["label"] for row in builds]
    if len(set(labels)) != len(labels):
        raise AssemblyError(f"{path}: standalone batch build labels must be distinct")
    return document


def is_manifest(path: str | Path) -> bool:
    path = Path(path)
    if path.suffix != ".json" or not path.is_file():
        return False
    try:
        read_manifest(path)
    except (AssemblyError, OSError, UnicodeError, ValueError):
        return False
    return True


def build_path(manifest: str | Path, row: dict) -> Path:
    path = Path(row["module"])
    return path if path.is_absolute() else Path(manifest).parent / path


@lru_cache(maxsize=64)
def _builds(path: str, size: int, mtime: int) -> dict[str, tuple[str, str]]:
    return {row["label"]: (str(build_path(path, row).resolve()), row["function"])
            for row in read_manifest(path)["builds"]}


def batch_builds(path: str | Path) -> dict[str, tuple[str, str]] | None:
    """label -> (standalone fact file, the build's own sample name), or None if not a manifest."""

    path = Path(path).resolve()
    if not is_manifest(path):
        return None
    stat = path.stat()
    return _builds(str(path), stat.st_size, stat.st_mtime_ns)
