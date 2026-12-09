"""Packed edit trees over the immutable operation sequence in RULES.log.

RULES.history.jsonl records named, contiguous groups. Leaves remain the original
operations: packing changes their presentation, never their numbers or replay.
Groups may nest; crossing ranges and duplicate identities are refused.
"""
from __future__ import annotations

import json
from pathlib import Path


class HistoryError(ValueError):
    pass


def validate_groups(groups: list[dict], sequence: int) -> None:
    fields = {"version", "id", "title", "track", "created_at", "first_sequence", "last_sequence"}
    seen = set()
    for group in groups:
        if not isinstance(group, dict) or set(group) != fields or type(group["version"]) is not int or group["version"] != 1:
            raise HistoryError("invalid packed edit record")
        if not all(isinstance(group[key], str) and group[key].strip()
                   for key in ("id", "title", "track", "created_at")):
            raise HistoryError("packed edit metadata must be nonempty text")
        if group["id"] in seen:
            raise HistoryError(f"duplicate packed edit id {group['id']!r}")
        seen.add(group["id"])
        first, last = group["first_sequence"], group["last_sequence"]
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= sequence:
            raise HistoryError(f"packed edit {group['id']!r} is outside the operation history")
    stack = []
    for group in sorted(groups, key=lambda row: (row["first_sequence"], -row["last_sequence"])):
        while stack and group["first_sequence"] > stack[-1]["last_sequence"]:
            stack.pop()
        if stack:
            parent = stack[-1]
            if (group["last_sequence"] > parent["last_sequence"] or
                    (group["first_sequence"], group["last_sequence"]) ==
                    (parent["first_sequence"], parent["last_sequence"])):
                raise HistoryError(f"packed edits {parent['id']!r} and {group['id']!r} have overlapping ranges without nesting")
        stack.append(group)


def load_groups(path: Path, sequence: int) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as error:
        raise HistoryError(f"cannot read packed edit history: {error}") from error
    groups = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            groups.append(json.loads(line))
        except ValueError as error:
            raise HistoryError(f"packed edit history line {number} is not valid JSON: {error}") from error
    validate_groups(groups, sequence)
    return groups


def edit_tree(entries, groups: list[dict], *, since: int = 0, track: str | None = None,
              include_source: bool = False) -> dict:
    """A cursor-filtered tree; a cursor inside a pack returns its remaining leaves."""
    validate_groups(groups, len(entries))
    starts = {}
    for group in sorted(groups, key=lambda row: (row["first_sequence"], -row["last_sequence"])):
        starts.setdefault(group["first_sequence"], []).append(group)
    tree, stack = [], []
    operations = by_peers = total_edits = 0
    for entry in entries:
        while stack and entry.sequence > stack[-1][0]:
            stack.pop()
        for group in starts.get(entry.sequence, ()):
            children = []
            count = max(0, group["last_sequence"] - max(since, group["first_sequence"] - 1))
            row = {key: value for key, value in group.items() if key != "version"}
            row.update(operation="pack", sequence=group["last_sequence"], operations=count,
                       total_operations=group["last_sequence"] - group["first_sequence"] + 1,
                       partial=since >= group["first_sequence"], children=children)
            if not stack:
                total_edits += 1
            if count:
                (stack[-1][1] if stack else tree).append(row)
            stack.append((group["last_sequence"], children))
        if not stack:
            total_edits += 1
        if entry.sequence <= since:
            continue
        row = dict(entry.summary(), created_at=entry.created_at)
        if include_source:
            row.update(rule_id=entry.edit.rule_id or None, source=entry.edit.source or None)
        if track is not None:
            row["yours"] = entry.track == track
            by_peers += int(not row["yours"])
        (stack[-1][1] if stack else tree).append(row)
        operations += 1
    result = dict(since=since, now=len(entries), operations=operations,
                  edits=len(tree), total_edits=total_edits, changed=tree)
    if track is not None:
        result["by_peers"] = by_peers
    return result
