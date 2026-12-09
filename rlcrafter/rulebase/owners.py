"""Which lane owns each declared substep: read off the base's own records, never configured (DESIGN 20.39).

Chang, 2026-10-20: "we should not hard code the types given to each agent, as the types may grow itself".
A substep belongs to the track that published its declaration (the first ``interface`` operation on
``interfaces/<substep>.yaml`` in ``RULES.log``, after any tombstone), unless a later handover recorded in
the shared ``OWNERS.jsonl`` (append-only: substep, track, by, at, reason) says otherwise.  A lane layout
names a focus and blocker categories only; the substeps a lane owns are these two records read together,
so a substep a session declares is its own the moment it exists, and a lane hands one over by a record,
with no list edited anywhere.  Operator tools load this module by path: it imports nothing of the package.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping

LOG = "RULES.log"
RECORD = "OWNERS.jsonl"
_PREFIX, _SUFFIX = "interfaces/", ".yaml"
_cache: dict[str, tuple[tuple, dict[str, str]]] = {}


def declarers(lines: Iterable[str]) -> dict[str, str]:
    """Each declared substep mapped to the track that published its declaration, in log order."""

    found: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        edit = entry.get("edit") if isinstance(entry, dict) else None
        if not isinstance(edit, dict) or edit.get("operation") != "interface":
            continue
        file = str(edit.get("file") or "")
        if not file.startswith(_PREFIX) or not file.endswith(_SUFFIX):
            continue
        name = file[len(_PREFIX):-len(_SUFFIX)]
        if _tombstone(str(edit.get("source") or "")):
            found.pop(name, None)       # a later declaration starts afresh
            continue
        found.setdefault(name, str(entry.get("track") or ""))
    return found


def _tombstone(source: str) -> bool:
    return any(line.strip().replace(" ", "") == "removed:true" for line in source.splitlines())


def transfers(path: Path) -> list[dict]:
    """The handovers recorded so far, oldest first; a malformed line is skipped, never read as a handover."""

    rows: list[dict] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("substep"), str) and isinstance(row.get("track"), str):
            rows.append(row)
    return rows


def owners(rules: Path | str) -> dict[str, str]:
    """substep -> owning track for the base under ``rules``, cached by the two records' sizes and times."""

    rules = Path(rules)
    log, record = rules / LOG, rules / RECORD
    key = tuple(((p.stat().st_size, p.stat().st_mtime_ns) if p.is_file() else None) for p in (log, record))
    cached = _cache.get(str(rules))
    if cached is not None and cached[0] == key:
        return dict(cached[1])
    result = declarers(log.read_text(encoding="utf-8").splitlines()) if log.is_file() else {}
    for row in transfers(record):
        result[row["substep"]] = row["track"]
    _cache[str(rules)] = (key, dict(result))
    return result


def lane_substeps(owned: Mapping[str, str], lanes: Iterable[Mapping[str, object]]) -> dict[str, list[str]]:
    """Each lane's track mapped to the substeps it owns, sorted; a track no lane carries keeps its own entry."""

    result: dict[str, list[str]] = {str(lane["track"]): [] for lane in lanes}
    for substep, track in sorted(owned.items()):
        result.setdefault(track, []).append(substep)
    return result


def append_transfer(rules: Path | str, *, substep: str, to: str, by: str, at: str, reason: str) -> dict:
    """Record one handover; the caller serialises writers (the repository's pool lock)."""

    row = dict(substep=str(substep), track=str(to), by=str(by), at=str(at), reason=" ".join(str(reason).split())[:300])
    path = Path(rules) / RECORD
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
    return row


__all__ = ["LOG", "RECORD", "append_transfer", "declarers", "lane_substeps", "owners", "transfers"]
