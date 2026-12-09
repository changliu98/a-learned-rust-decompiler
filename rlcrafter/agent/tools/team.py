"""Durable coordination for native workers sharing one published rule log.

Messages are evidence and assignments, never rules or publication approvals.
The pool lock serializes message IDs and stamps the published-rule position.
Each worker reads its inbox and its own sends with an explicit global cursor.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re

from ...rulebase.repository import RepositoryError, _atomic_write


MESSAGES_FILE = "TEAM_MESSAGES.jsonl"
MESSAGE_CHARS = 16000
PAGE_DEFAULT = 20
PAGE_MAX = 100


def _integer(value: object, name: str, *, minimum: int, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bound = f"{minimum}..{maximum}" if maximum is not None else f"at least {minimum}"
        raise RepositoryError(f"team messages: {name} must be an integer {bound}")
    return value


class TeamTools:
    """Native messages between the configured main and helper tracks."""

    def _team_members(self, *, required: bool = True) -> list[dict[str, object]]:
        path = Path(self.repository.directory).parent / "TEAM.json"
        if not path.exists():
            if not required:
                return []
            raise RepositoryError("team messages: this pool has no TEAM.json roster")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RepositoryError(f"team messages: cannot read TEAM.json: {error}") from error
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
            raise RepositoryError("team messages: TEAM.json must use version 1")
        members = value.get("members")
        if not isinstance(members, list) or not members:
            raise RepositoryError("team messages: TEAM.json members must be a nonempty list")
        tracks: set[str] = set()
        for member in members:
            if not isinstance(member, dict):
                raise RepositoryError("team messages: each TEAM.json member must be an object")
            track = member.get("track")
            if (not isinstance(track, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", track)
                    or track in {"all", "main"} or track in tracks):
                raise RepositoryError(f"team messages: invalid or duplicate TEAM.json track {track!r}")
            tracks.add(track)
            if member.get("role") not in {"main", "helper"}:
                raise RepositoryError(f"team messages: track {track!r} needs role main or helper")
        if sum(member["role"] == "main" for member in members) != 1:
            raise RepositoryError("team messages: TEAM.json must name exactly one main track")
        if self.track not in tracks:
            raise RepositoryError(f"team messages: current track {self.track!r} is absent from TEAM.json")
        return members

    def _team_entries(self) -> list[dict[str, object]]:
        """Read under the caller's pool lock; a corrupt history is never skipped."""
        path = Path(self.repository.directory) / MESSAGES_FILE
        if not path.exists():
            return []
        entries: list[dict[str, object]] = []
        try:
            with path.open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    try:
                        entry = json.loads(line)
                    except ValueError as error:
                        raise RepositoryError(
                            f"team messages: {MESSAGES_FILE} line {number} is invalid JSON; history was not changed"
                        ) from error
                    if (not isinstance(entry, dict) or type(entry.get("id")) is not int
                            or entry["id"] != number or type(entry.get("version")) is not int
                            or entry["version"] != 1
                            or not isinstance(entry.get("from"), str)
                            or not isinstance(entry.get("to"), list) or not entry["to"]
                            or any(not isinstance(track, str) for track in entry["to"])
                            or not isinstance(entry.get("message"), str)
                            or not isinstance(entry.get("at"), str)
                            or type(entry.get("staged_rules")) is not int):
                        raise RepositoryError(
                            f"team messages: {MESSAGES_FILE} line {number} has invalid metadata; history was not changed"
                        )
                    entries.append(entry)
        except OSError as error:
            raise RepositoryError(f"team messages: cannot read {MESSAGES_FILE}: {error}") from error
        return entries

    def team_message(self, to: str, message: str) -> dict[str, object]:
        """Append an addressed message, visible to its recipients on their next turn."""
        if not isinstance(to, str) or not to:
            raise RepositoryError("team_message needs to=<native track>, 'main', or 'all'")
        if not isinstance(message, str) or not message.strip():
            raise RepositoryError("team_message needs a nonempty message string")
        if len(message) > MESSAGE_CHARS:
            raise RepositoryError(
                f"team_message holds at most {MESSAGE_CHARS} characters; received {len(message)}. "
                "Split the message explicitly; nothing was sent."
            )
        with self.repository._pool_lock():
            members = self._team_members()
            tracks = [str(member["track"]) for member in members]
            if to == "all":
                recipients = tracks
            elif to == "main":
                recipients = [str(member["track"]) for member in members if member["role"] == "main"]
            elif to in tracks:
                recipients = [to]
            else:
                raise RepositoryError(
                    f"team_message recipient {to!r} is not in TEAM.json; use "
                    + ", ".join([*tracks, "main", "all"])
                    + ". Nothing was sent."
                )
            entries = self._team_entries()
            entry = dict(version=1, id=len(entries) + 1, **{"from": self.track, "to": recipients},
                         message=message, at=datetime.now(timezone.utc).isoformat(),
                         staged_rules=self.repository.sequence())
            path = Path(self.repository.directory) / MESSAGES_FILE
            try:
                previous = path.read_bytes() if path.exists() else b""
                payload = (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                # Publish a complete new line while keeping every historical
                # byte intact. A failed write cannot leave a torn final message.
                _atomic_write(path, previous + payload)
            except OSError as error:
                raise RepositoryError(
                    f"team messages: could not finish writing {MESSAGES_FILE}: {error}. "
                    "Read the message history before retrying; a write may already have taken effect."
                ) from error
        return {"sent": entry, "note": "Shared message saved. This does not edit rules or approve publication."}

    def _team_message_count(self) -> int:
        """How many messages the log holds: a run's messages are the ones after it (DESIGN 20.48)."""
        with self.repository._pool_lock():
            return len(self._team_entries())

    def _team_page(self, *, after: int, limit: int, incoming_only: bool = False) -> dict[str, object]:
        after = _integer(after, "after", minimum=0)
        limit = _integer(limit, "limit", minimum=1, maximum=PAGE_MAX)
        # The caller's stable global cursor owns the view. Process/run restarts
        # must not hide earlier messages from an explicit history read.
        with self.repository._pool_lock():
            members = self._team_members()
            entries = self._team_entries()
            if after > len(entries):
                raise RepositoryError(
                    f"team messages: after={after} is past the latest message {len(entries)}; "
                    "use a cursor from this pool"
                )
            matching = [entry for entry in entries[after:]
                        if (self.track in entry["to"] and entry["from"] != self.track)
                        or (not incoming_only and entry["from"] == self.track)]
            page = matching[:limit]
            more = len(matching) > len(page)
            next_after = int(page[-1]["id"]) if more else len(entries)
        return {"you_are": self.track, "members": members, "messages": page,
                "shown": len(page), "matching": len(matching), "after": after,
                "next_after": next_after, "has_more": more, "latest_id": len(entries),
                "note": ("Messages addressed to you and your own sends after the requested cursor, oldest first. "
                         "Continue with read_team_messages(after=next_after) when has_more is true. "
                         "after=0 includes earlier runs; message IDs are stable. "
                         "staged_rules is the published-rule position when sent, not a correctness verdict.")}

    def read_team_messages(self, after: int = 0, limit: int = PAGE_DEFAULT) -> dict[str, object]:
        """Read a complete page; never acknowledge messages beyond the returned page."""
        page = self._team_page(after=after, limit=limit)
        seen = getattr(self, "_team_messages_seen", 0)
        if after <= seen:
            self._team_messages_seen = max(seen, int(page["next_after"]))
        return page

    def _team_notice(self) -> dict[str, object] | None:
        if not self._team_members(required=False):
            return None
        shared = Path(self.repository.directory).parent
        pool = shared if self.track == 'worker_00' else shared / 'workers' / self.track
        inbox = pool / 'SDK_INBOX.json'
        if inbox.exists():
            # The SDK delivers these messages independently of native tool
            # calls and owns their persistent cursor. Avoid a second delivery
            # in native notices; explicit read_team_messages stays available.
            record = json.loads(inbox.read_text())
            if record.get('owner') == 'codex_sdk' and record.get('track') == self.track:
                return None
        page = self._team_page(after=getattr(self, "_team_messages_seen", 0),
                               limit=PAGE_DEFAULT, incoming_only=True)
        self._team_messages_seen = int(page["next_after"])
        if not page["messages"]:
            return None
        page["note"] = ("New incoming team messages. Follow next_after while has_more is true. "
                        "Assignments are advisory and every worker publishes directly to the shared rule base.")
        return page
