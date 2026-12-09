"""write_note, read_notes, forget_note: the agent's own notebook (DESIGN 15).

Chang, 2026-10-07: "add tool calls to let agent take notes".  A round
restarts the session; the rule base and its comments were the only memory.
The notebook is one append-only file beside the shared rule log
(``<rules>/NOTES.jsonl``), so it persists across rounds and restarts, is
shared by every worker of the pool (each note names its track), and is
versioned with nothing but itself: it carries no rule and no fact, and
nothing in the framework reads it except these tools.  A note is the
agent's words -- a plan, a finding, a dead end -- stamped with the track,
the time and the shared base's position when it was written.  Forgetting a
note appends a tombstone; the file is never rewritten, so two workers may
append at once under the file lock.
"""
from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..errors import LLMError

NOTES_FILE = "NOTES.jsonl"
NOTE_CHARS = 4000  # one note
NOTES_MAX = 5000  # the file; past it the notebook refuses new notes until some are forgotten
READ_DEFAULT = 20
READ_MAX = 200


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entries(stream) -> list[dict]:
    entries = []
    for line in stream:
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # Preserve a torn historical line without making it a live note.
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _live(entries: list[dict]) -> list[dict]:
    forgotten = {entry["forget"] for entry in entries if "forget" in entry}
    return [entry for entry in entries if "id" in entry and entry["id"] not in forgotten]


def _append(stream, entry: dict) -> None:
    stream.seek(0, 2)
    separator = b""
    if stream.tell():
        stream.seek(-1, 2)
        if stream.read(1) != b"\n":
            separator = b"\n"  # Leave a torn historical record on its own line.
    stream.write(separator + (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
    stream.flush()


class NoteTools:
    """The notebook: write_note, read_notes, forget_note."""

    def _notes_path(self) -> Path:
        directory = Path(self.repository.directory)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / NOTES_FILE

    def _notes_entries(self) -> list[dict]:
        path = self._notes_path()
        if not path.is_file():
            return []
        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            try:
                return _entries(stream)
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _notes_live(self) -> list[dict]:
        return _live(self._notes_entries())

    @contextmanager
    def _notes_transaction(self):
        """Read, allocate identities and append under one shared-file lock."""
        with self._notes_path().open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                stream.seek(0)
                yield stream, _entries(stream)
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def write_note(self, text: str = "", topic: str = "") -> dict[str, object]:
        """Append one note: your words, stamped with your track, the time and the base's position."""

        if not isinstance(text, str) or not text.strip():
            raise LLMError("write_note needs text=<the note>: a plan, a finding, a dead end, in your own words")
        if len(text) > NOTE_CHARS:
            raise LLMError(f"a note holds at most {NOTE_CHARS} characters; this one is {len(text)}. Split it, or "
                           "write the conclusion and leave the working out")
        if topic is not None and not isinstance(topic, str):
            raise LLMError("topic= is a short label, a string")
        topic = (topic or "").strip()[:80]
        sequence = self.repository.sequence() if hasattr(self.repository, "sequence") else None
        with self._notes_transaction() as (stream, entries):
            live = _live(entries)
            if len(live) >= NOTES_MAX:
                raise LLMError(f"the notebook holds {NOTES_MAX} notes; forget_note(id=) some before writing more")
            number = 1 + max((int(str(e["id"]).split(":")[1]) for e in entries if "id" in e), default=0)
            entry = {"id": f"note:{number}", "track": str(getattr(self, "track", "") or ""), "topic": topic,
                     "text": text, "at": _utc(), "staged_rules": sequence,
                     "function": str(getattr(self, "focus", "") or "")}
            _append(stream, entry)
        return {"ok": True, "note": entry, "notes": len(live) + 1,
                "note_text": "Written. read_notes() lists the notebook, newest last; forget_note(id=) retires one."}

    def read_notes(self, topic: str = "", track: str = "", since: object = None, limit: object = None,
                   find: str = "") -> dict[str, object]:
        """The notebook, oldest first: filter by topic=, track= (yours by default is 'all'), since= (a note number),
        find= (a substring); limit= the most recent N (default 20, at most 200)."""

        all_live = self._notes_live()
        live = all_live
        total = len(live)
        if topic:
            live = [e for e in live if str(e.get("topic", "")) == str(topic)]
        if track:
            live = [e for e in live if str(e.get("track", "")) == str(track)]
        if since is not None:
            try:
                floor = int(str(since).removeprefix("note:"))
            except ValueError:
                raise LLMError(f"since= is a note number or id, not {since!r}") from None
            live = [e for e in live if int(e["id"].split(":")[1]) > floor]
        if find:
            needle = str(find).lower()
            live = [e for e in live if needle in str(e.get("text", "")).lower() or needle in str(e.get("topic", "")).lower()]
        count = READ_DEFAULT if limit is None else limit
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise LLMError("limit= is a number of notes, 1 or more")
        count = min(count, READ_MAX)
        chosen = live[-count:]
        topics: dict[str, int] = {}
        for entry in all_live:
            label = str(entry.get("topic", "")) or "(no topic)"
            topics[label] = topics.get(label, 0) + 1
        return {"ok": True, "notes": chosen, "shown": len(chosen), "matching": len(live), "total": total,
                "topics": dict(sorted(topics.items())),
                "note_text": ("The shared notebook persists across episodes and runs. Every live note "
                              "is readable until explicitly forgotten; each note names its author and revision.")}

    def forget_note(self, id: str = "") -> dict[str, object]:
        """Retire one note by id; the file keeps its history, read_notes stops showing it."""

        if not isinstance(id, str) or not id.startswith("note:"):
            raise LLMError("forget_note needs id='note:N', as read_notes lists them")
        with self._notes_transaction() as (stream, entries):
            live = _live(entries)
            if not any(entry["id"] == id for entry in live):
                raise LLMError(f"{id} is no live note; read_notes() lists them")
            _append(stream, {"forget": id, "by": str(getattr(self, "track", "") or ""), "at": _utc()})
            remaining = sum(entry["id"] != id for entry in live)
        return {"ok": True, "forgotten": id, "notes": remaining}
