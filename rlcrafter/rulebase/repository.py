"""One shared staged rule base for parallel workers.

Every worker learns into the same rule base: the immutable shipped tree plus
one ordered, append-only log of staged clause operations, shared by every worker
in the pool. Named groups in RULES.history.jsonl pack contiguous operations into
one edit-history node, retaining the original operations as children. Operation
numbers, snapshots and replay are unchanged. A rule staged by the worker on
``ls`` is part of the base the worker on ``wc`` evaluates on its very next read.

Appending is the only way the base changes, and it is serialized. Candidate
construction and validation run outside the pool lock. The commit rechecks the
exact prefix under that lock; a changed base retries validation or refuses a
conflict. Slow validation therefore leaves unrelated reads and tools runnable.

What a worker owns alone is its track: the chat session it restarts from, and
the exclusive hold that stops two workers sharing one track. Tracks live under
``tracks/<name>/`` and hold no rules. Applying and validating operations belongs
to :mod:`rlcrafter.rulebase.overlay`; this module only serializes, replays, and persists.
"""

from __future__ import annotations

from ..limits import get as get_limit

from collections.abc import Iterator, Mapping, Sequence
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from ..engine import Program, RuleSyntaxError, load_program, load_program_sources
from ..engine.engine import CODE_OPEN
from .overlay import (
    RuleEdit,
    RuleOverlay,
    RuleOverlayError,
    apply_rule_edit,
    replay_rule_edits,
)
from ..steps import SubstepError, interface_patch, interface_step
from .history import HistoryError, edit_tree, load_groups, validate_groups



def _past(operation: object) -> str:
    """The operation as a past participle, for a refusal that reads as a sentence."""

    word = str(operation or "change")
    return {"delete": "deleted", "replace": "replaced", "edit": "edited", "add": "added",
            "interface": "patched"}.get(word, word + "ed")

# A log tail shorter than this is read on the calling thread: a publication's own
# operations, where starting threads would cost more than the read.
_PARALLEL_REPLAY_CHARACTERS = 8 << 20


# How many prefixes keep the running state of their digest (``_prefix_digest``): the head, the
# base a publication was prepared against and the revisions a comparison pins.
_DIGEST_STATES = 8


def _log_stamp(state: os.stat_result) -> tuple[int, ...]:
    """Which file a rule log is and whether it changed: device, inode, size, modification time."""

    return (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)


class RepositoryError(Exception):
    """The shared staged rule base is invalid or cannot advance."""


@dataclass(frozen=True)
class StagedRule:
    """One staged clause operation in the shared log, and who staged it."""

    sequence: int
    track: str
    created_at: str
    edit: RuleEdit
    # Known only on the append that created this entry: the base revision it
    # produced, and the identity an add or edit landed under. Replaying the log
    # does not reconstruct them, and nothing downstream needs them to.
    revision: str = ""
    rule_id: str = ""
    # The shipped revision the op was staged under -- the routing contract of
    # the stage interfaces at that moment (rlcrafter.steps.interface_contract).  A
    # RECORD, not a gate: replay re-validates every op against the interfaces
    # as they stand now and refuses the one that no longer applies BY NAME
    # (_attribute_replay_failure).  Until 2026-09-03 this field was instead
    # compared for equality at line 1 and any mismatch refused the whole log
    # with "start a fresh pool" -- a vaguer answer than replay already gives,
    # blind to the semantics that actually live in Python (the frontend, the
    # engine, the emitter are not in any hash), and it fired on a prose edit.
    # A pool whose ops span several values here is a mixed artifact in the
    # same sense as one whose tracks are not all worker_* -- status.sh counts
    # both, and neither is enforced by refusing to run.
    base_revision: str = ""

    def snapshot(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "track": self.track,
            "created_at": self.created_at,
            "edit": self.edit.snapshot(),
        }

    def summary(self) -> dict[str, object]:
        """Name the operation without repeating its clause text."""

        result: dict[str, object] = {
            "sequence": self.sequence,
            "track": self.track,
            "operation": self.edit.operation,
        }
        if self.edit.rule_id:
            result["rule_id"] = self.edit.rule_id
        if self.edit.file:
            result["file"] = self.edit.file
        return result


# A staging hold suspends every peer's ability to publish, so its ceiling is
# about one evaluation rather than about how long the holder would like to
# think.  The pool's own measured evaluations ran 5-15 minutes; 900s covers the
# long end of a dry run plus the promote behind it and no more.
_MAX_HOLD_SECONDS = get_limit("feedback.hold_seconds")

# How many past hold reports to keep.  A worker needs to know what the last few
# holds concluded; the log is where history lives, and this is not history.
_MAX_BROADCASTS = get_limit("feedback.hold_reports")

# The materialized replay of a log prefix, kept on disk between processes.  It is
# restart state and not a second rule store: it holds no operation the log does
# not hold, nothing reads it but the replay, and deleting it costs time only.
_PREFIX_VERSION = 1

# How far the on-disk prefix is allowed to fall behind the log before the next
# replay refreshes it.  A restart replays at most this many operations, and the
# write costs one atomic file write per this many appends.
_PREFIX_STRIDE = 32

# One line of free text a worker may hang on its claim.  Bounded because it
# rides in every peer's roster read, and a roster is a place to say where you
# are, not a place to publish a clause.
_MAX_NOTE = get_limit("feedback.claim_note_chars")
# A design note is a working document, not a broadcast: it is carried once per
# round in its own track's trigger and nowhere else, so it may be pages where
# the note is a line.  The cap is a refusal, never a truncation -- a design cut
# mid-sentence reads as complete and wrong.
_MAX_DESIGN = get_limit("feedback.design_note_chars")
_MAX_TRIAL_ERROR = get_limit("feedback.trial_error_chars")


class RuleRepository:
    """The one shared staged rule base, read and appended by every worker."""

    def __init__(
        self,
        directory: str | Path,
        shipped_rules: str | Path,
        *,
        track: str | None = None,
    ):
        self.directory = Path(directory)
        self.shipped_rules = Path(shipped_rules)
        self.track = _track_name(track)
        self._hold: int | None = None
        # The shared log is read on every tool call. Cache its parsed entries
        # by the log's own bytes and their length: a publication appends, so
        # only the operations after the bytes already read are new. The fourth
        # item names the file those bytes were read from (``_log_stamp``): while
        # the path still names that file, unchanged, the entries stand unread.
        self._entry_cache: tuple[str, tuple[StagedRule, ...], int, tuple[int, ...]] | None = None
        # The running digests of the newest prefixes ``_prefix_digest`` covered.
        self._digest_cache: tuple[tuple[tuple[StagedRule, ...], object], ...] | None = None
        self._digest_lock = threading.Lock()
        # Replaying every operation after a peer's append used to dominate
        # the cost, paid holding the
        # exclusive pool lock: measured 12.4s at 595 operations against an
        # arrival rate of 0.20 appends/s, so eight workers were queueing two and
        # a half deep on a lock whose service time grows with the log. The log
        # is append-only, so a replay that already covered a prefix never has to
        # cover that prefix again; this keeps the prefix it covered.
        self._replay_cache: (
            tuple[tuple[StagedRule, ...], dict[str, str], Program] | None
        ) = None
        self._snapshot_lock = threading.RLock()
        self._snapshots = OrderedDict()
        self._snapshot_base = None
        # That prefix dies with the process, and a worker restarts every round,
        # so every round paid the whole replay from zero: measured 296s at 3,365
        # operations on the archived oxalpha log, by every worker, growing with
        # the log forever.  The same prefix therefore also lives beside the log,
        # and this is how far the copy on disk had got when it was last read or
        # written -- 0.4s to load it, against 296s to rebuild it.
        self._prefix_written = -1
        # The evaluating engine's own verdict on a candidate rule base, asked
        # before anything is appended (DESIGN 20.28). None leaves publication
        # to the overlay's checks alone; a team on the native engine sets it.
        self.publication_check = None
        # One prepared candidate per repository, never a persisted result cache.
        # Only validators with an explicit identity opt into dry-run reuse.
        self._publication_lock = threading.RLock()
        self._prepared_publication = None
        if not self.shipped_rules.is_dir():
            raise RepositoryError(
                f"shipped rules must be a directory: {self.shipped_rules}"
            )
        if self.directory.resolve() == self.shipped_rules.resolve():
            raise RepositoryError(
                "the staged rule base must be separate from shipped rules"
            )

    # ----------------------------------------------------------------- layout

    @property
    def log_path(self) -> Path:
        """The one shared, append-only log of staged clause operations."""

        return self.directory / "RULES.log"

    @property
    def history_path(self) -> Path:
        """Named edit groups over the original operation log."""

        return self.directory / "RULES.history.jsonl"

    @property
    def lock_path(self) -> Path:
        return self.directory / "RULES.lock"

    @property
    def prefix_path(self) -> Path:
        """Where the replay of a log prefix is kept so the next process is spared it.

        This is restart state, exactly like the log itself, and it is not a
        second rule store: it names no operation the log does not name, it is
        keyed by the log's own content, and a worker that deletes it loses
        nothing but the time to replay again. Historical materializations live
        beside it in RULES.snapshots: workspace bases and comparisons still
        need them after this latest prefix advances (DESIGN 20.67).
        """

        return self.directory / "RULES.prefix.json"

    @property
    def claims_path(self) -> Path:
        """Where the pool records which worker is working on which substep.

        This is intention, not authority: a claim tells peers where someone is
        already looking so they can spend their turn somewhere else, and nothing
        here refuses an edit.  It lives beside the log rather than in it because
        the log is the rule base's history and a claim is not a rule.
        """

        return self.directory / "CLAIMS.json"

    @property
    def hold_path(self) -> Path:
        """Where a worker records that peers should not stage for a while.

        Unlike ``CLAIMS.json`` this one has authority: while it is held, an
        append from another track is refused.  It is still not a rule and not
        history, so it lives beside the log rather than in it, and it is a
        single file rather than a per-track one because there is at most one
        hold in a pool at a time -- that is the whole point of it.

        A hold suspends *staging*, not workers.  Every peer goes on reading,
        querying, tracing and dry-running throughout; what it cannot do is
        publish into the base the holder is measuring against.  Asked what cost
        them most, seven of eight workers of the 2026-08-23 pool named the race
        between a 5-15 minute evaluation and peers staging every 1-3 minutes,
        and one asked for exactly this: "evaluating base@N, hold promotes for M
        minutes".  Stopping the peers themselves would be strictly worse -- it
        would idle seven workers to unblock one.
        """

        return self.directory / "HOLD.json"

    def staging_hold(self) -> dict[str, object] | None:
        """The hold in force right now, or None if there is none or it expired.

        Expiry is evaluated on every read rather than by anything running on a
        timer, so a holder that died -- crashed, killed, restarted mid-round --
        stops blocking its peers without anyone clearing the file by hand.  A
        hold that outlives its holder would deadlock the whole pool, which is
        the one failure this must not have.
        """

        try:
            raw = json.loads(self.hold_path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or not raw.get("track"):
            return None
        until = str(raw.get("until") or "")
        try:
            expires = datetime.fromisoformat(until)
        except ValueError:
            return None
        if expires <= datetime.now(timezone.utc):
            return None
        remaining = (expires - datetime.now(timezone.utc)).total_seconds()
        return {**raw, "seconds_left": int(remaining)}

    def hold_staging(
        self,
        seconds: int,
        reason: str,
        *,
        track: str | None = None,
    ) -> dict[str, object]:
        """Ask peers to stop publishing for a bounded while.

        Serialized under the pool lock like an append, so two workers asking at
        the same moment cannot both believe they hold it.
        """

        owner = track or self.track
        if not owner:
            raise RepositoryError("a staging hold needs a track")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1:
            raise RepositoryError("a staging hold needs a positive whole number of seconds")
        if seconds > _MAX_HOLD_SECONDS:
            raise RepositoryError(
                f"a staging hold may last at most {_MAX_HOLD_SECONDS}s and "
                f"{seconds}s was asked for: it suspends every peer's ability to "
                "publish, so it is bounded by roughly one evaluation rather than "
                "by how long the holder would like to think"
            )
        if not str(reason).strip():
            raise RepositoryError(
                "a staging hold needs a reason: it is the only thing peers are "
                "told about why they cannot publish"
            )
        with self._pool_lock():
            current = self.staging_hold()
            if current is not None and current.get("track") != owner:
                raise RepositoryError(
                    f"track {current['track']} holds staging for another "
                    f"{current['seconds_left']}s: {current.get('reason')!r}. "
                    "Only one hold at a time; keep reading and dry-running, and "
                    "publish when it lapses"
                )
            now = datetime.now(timezone.utc)
            record = {
                "track": owner,
                "reason": str(reason).strip(),
                "at": now.isoformat(),
                "until": (now + timedelta(seconds=seconds)).isoformat(),
                "sequence": len(self.entries()),
                # Carried forward so a release can broadcast onto the same file
                # the peers already read.
                "broadcasts": (self._hold_broadcasts()),
            }
            _atomic_write(self.hold_path, json.dumps(record, indent=2, sort_keys=True))
        return {k: v for k, v in record.items() if k != "broadcasts"}

    def _hold_broadcasts(self) -> list[dict[str, object]]:
        try:
            raw = json.loads(self.hold_path.read_text())
        except (OSError, ValueError):
            return []
        items = raw.get("broadcasts") if isinstance(raw, dict) else None
        return [x for x in items if isinstance(x, dict)][-_MAX_BROADCASTS:] if isinstance(items, list) else []

    def release_staging(
        self,
        summary: str = "",
        *,
        track: str | None = None,
    ) -> dict[str, object]:
        """Give the hold back and tell peers what came of it.

        The summary may be empty, and an empty one is published rather than
        suppressed: "I held the base for eight minutes and concluded nothing"
        is exactly what a peer needs in order to stop waiting for a fix that is
        not coming.  A hold that ends silently teaches its peers to distrust the
        next one.
        """

        owner = track or self.track
        if not owner:
            raise RepositoryError("releasing a staging hold needs a track")
        with self._pool_lock():
            entries = self.entries()
            held = self.staging_hold()
            if held is not None and held.get("track") != owner:
                raise RepositoryError(
                    f"the staging hold belongs to {held['track']}, not {owner}"
                )
            broadcasts = self._hold_broadcasts()
            broadcasts.append(
                {
                    "track": owner,
                    "at": datetime.now(timezone.utc).isoformat(),
                    "summary": str(summary).strip(),
                    "from_sequence": (held or {}).get("sequence"),
                    "to_sequence": len(entries),
                }
            )
            _atomic_write(
                self.hold_path,
                json.dumps(
                    {"track": None, "broadcasts": broadcasts[-_MAX_BROADCASTS:]},
                    indent=2,
                    sort_keys=True,
                ),
            )
        return {"released": True, "broadcast": broadcasts[-1]}

    def hold_broadcasts(self) -> tuple[dict[str, object], ...]:
        """What holders reported when they gave the base back."""

        return tuple(self._hold_broadcasts())

    def substep_owners(self) -> dict[str, str]:
        """Which track owns each declared substep (DESIGN 20.39): its declarer, or the latest handover.

        Read off ``RULES.log`` and ``OWNERS.jsonl`` (``rulebase.owners``); nothing
        configures it, so a substep a session declares is its own at once.
        """

        from .owners import owners

        return owners(self.directory)

    def transfer_substep(self, substep: str, to: str, *, reason: str, track: str | None = None) -> dict:
        """Hand a substep to another track: the owner's, or the coordinator's, record of a handover."""

        from .owners import append_transfer

        owner = track or self.track
        if not owner:
            raise RepositoryError("a handover needs a track")
        name, target = str(substep or "").strip(), str(to or "").strip()
        if not name or not target:
            raise RepositoryError("a handover names a substep and the track that takes it")
        with self._pool_lock():
            current = self.substep_owners().get(name)
            if current is not None and current != owner and owner != "coordinator":
                raise RepositoryError(f"substep {name!r} is owned by {current}, not {owner}; only its owner hands it over")
            return append_transfer(self.directory, substep=name, to=target, by=owner,
                                   at=datetime.now(timezone.utc).isoformat(), reason=reason or "")

    def claims(self) -> dict[str, dict[str, object]]:
        """Every worker's current declared substep, keyed by track."""

        try:
            raw = self.claims_path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            loaded = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {
            str(track): dict(entry)
            for track, entry in loaded.items()
            if isinstance(entry, Mapping)
        }

    def claim_substep(
        self,
        substep: str,
        *,
        track: str | None = None,
        assigned: bool = False,
        note: str | None = None,
        pending_count: int | None = None,
        last_trial: Mapping[str, object] | None = None,
        design: str | None = None,
    ) -> dict:
        """Record this worker's declared substep and return the whole roster.

        Serialised under the pool lock like an append, so two workers declaring
        at the same moment cannot lose one another's claim.  A worker may
        redeclare whenever it likes; the last thing it said is what its peers
        see.

        ``assigned=True`` is the launcher's assignment at session start, and it
        does **not** overwrite a claim the worker has already made.  It used to:
        a worker restarts every round, so every round rewrote the roster back to
        the deal and erased where the pool had actually gone.  Measured on
        hev23full 2026-08-24: ``CLAIMS.json`` showed six workers neatly spread
        across six substeps while all six were staging into ``ast``.  A roster
        peers read and act on has to be capable of being wrong about the plan;
        it must not be capable of being wrong about the pool.  So both are kept
        -- ``assigned`` is what the launcher dealt, ``claimed`` is what the
        worker said, and the drift between them is the thing worth reading.

        ``note``, ``pending_count`` and ``last_trial`` are what a peer cannot
        otherwise observe: pending stacks are private, so "blocked" and
        "abandoned" look identical from outside, and 18-22% of all turns went on
        worrying about duplicate work.  ``last_trial`` carries whether the dry
        run ran and its error, never its clause -- a private clause stays
        private, and a roster is not a way to publish one.  Each is left alone
        when it is not passed, so a writer that knows a current value passes it
        every time rather than letting an old one stand.
        """

        owner = track or self.track
        if not owner:
            raise RepositoryError("a claim needs a track")
        declared = str(substep or "")
        with self._pool_lock():
            roster = self.claims()
            previous = roster.get(owner, {})
            entry = dict(previous)
            entry["at"] = datetime.now(timezone.utc).isoformat()
            if assigned:
                entry["assigned"] = declared
                # A prior claim survives its worker's restart; only a track that
                # has never said anything takes the assignment as its claim.  A
                # roster written before this distinction existed carries one
                # `substep` and no `claimed`, and that value is where the worker
                # was, so it is read as the claim rather than discarded.
                entry.setdefault(
                    "claimed",
                    str(previous.get("claimed") or previous.get("substep") or ""),
                )
            else:
                entry["claimed"] = declared
                entry["claimed_at"] = entry["at"]
                entry.setdefault("assigned", str(previous.get("assigned") or ""))
            # Kept so a reader written before any of this still finds the one
            # thing it asked for: where this worker is now, not where it was
            # sent.
            entry["substep"] = str(entry.get("claimed") or entry.get("assigned") or "")
            if note is not None:
                entry["note"] = _one_line(note, _MAX_NOTE)
            if pending_count is not None:
                if isinstance(pending_count, bool) or not isinstance(pending_count, int):
                    raise RepositoryError("a claim's pending count must be a whole number")
                if pending_count < 0:
                    raise RepositoryError("a claim's pending count cannot be negative")
                entry["pending_count"] = pending_count
            if last_trial is not None:
                # An empty mapping clears it, the way an empty `design` does.  A
                # trial verdict describes a pending stack, so one that outlives
                # its stack describes nothing -- and it is read, by the worker
                # itself, as a live fact about work it is still holding.
                if last_trial:
                    entry["last_trial"] = _trial_record(last_trial)
                else:
                    entry.pop("last_trial", None)
            if design is not None:
                # The design note is this track's cross-round working memory: a
                # round is a restart boundary, and before this the only carriers
                # of a multi-round design were a one-line claim note and the
                # pending stack itself.  It is private to its track -- the
                # trigger serves it back to its own worker and no peer payload
                # includes it -- so the one-line note stays the broadcast.
                text = str(design)
                if len(text) > _MAX_DESIGN:
                    raise RepositoryError(
                        f"a design note holds at most {_MAX_DESIGN} characters "
                        f"and this one has {len(text)}; keep the live design "
                        f"and drop what is already published or discarded"
                    )
                if text:
                    entry["design"] = text
                else:
                    entry.pop("design", None)
            roster[owner] = entry
            _atomic_write(self.claims_path, json.dumps(roster, indent=2, sort_keys=True))
        return roster

    def clear_claim(self, track: str | None = None) -> None:
        """Forget a track's claim, note and design: a new run starts clean (DESIGN 20.48)."""

        owner = track or self.track
        if not owner:
            return
        with self._pool_lock():
            roster = self.claims()
            if owner in roster:
                roster.pop(owner)
                _atomic_write(self.claims_path, json.dumps(roster, indent=2, sort_keys=True))

    @property
    def refs_path(self) -> Path:
        """Where this worker's own track state lives; it holds no rules."""

        if self.track is None:
            return self.directory
        return self.directory / "tracks" / self.track

    @property
    def session_path(self) -> Path:
        return self.refs_path / "SESSION.json"

    @property
    def journal_path(self) -> Path:
        """Where this track's turn-by-turn record accumulates.

        The session checkpoint is a snapshot: it is overwritten every turn and
        compaction discards the turns it summarised, so it answers "where do I
        resume" and cannot answer "what happened".  The journal is the second
        question, append-only, and nothing in the loop ever rewrites it.
        """

        return self.refs_path / "TURNS.jsonl"

    def record_turn(self, entry: Mapping[str, object]) -> None:
        """Append one turn to this track's journal; never fail the run over it."""

        try:
            self.refs_path.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, sort_keys=True, default=str)
            with open(self.journal_path, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except (OSError, TypeError, ValueError):
            # Observability must not be able to kill a learning session.
            return

    @property
    def transcript_path(self) -> Path:
        """Where this track's chat is kept whole, in the order it happened.

        The turn journal is for analysis: it abbreviates `read_rules` results,
        and a response that ended a round in prose never became a turn in it.
        The transcript is the record of what the model was shown and what it
        answered (Chang, 2026-09-24: "we should log everything like response
        tool calls"): every message as it entered the conversation, verbatim --
        prompts, triggers, responses with their reasoning and tool calls, tool
        results, the run's own notices -- every context a compaction or a
        restore put in the conversation's place, and each response's usage and
        finish reason.  Append-only, like the journal.
        """

        return self.refs_path / "TRANSCRIPT.jsonl"

    def record_transcript(self, entries: Sequence[Mapping[str, object]]) -> None:
        """Append transcript entries in order; never fail the run over it."""

        if not entries:
            return
        try:
            self.refs_path.mkdir(parents=True, exist_ok=True)
            text = "".join(json.dumps(entry, sort_keys=True, default=str) + "\n" for entry in entries)
            with open(self.transcript_path, "a", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
        except (OSError, TypeError, ValueError):
            # Observability must not be able to kill a learning session.
            return

    def pool_turns(self, *, completed: bool = False) -> int:
        """Read the durable pool total, or count one main LLM response.

        This is independent of session turn numbers, which reset on a new
        input or a clean check. The pool lock serializes concurrent workers;
        atomic replacement leaves the previous count intact on a failed write.
        Only the main provider response path increments it, before tools or
        compaction can end the round. A failed counter write must be reported:
        silently losing it would make the rotation optional.
        """

        path = self.directory / "POOL_TURNS.json"
        try:
            with self._pool_lock():
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    missing = False
                except FileNotFoundError:
                    # Import actual journalled turns once. Older controllers
                    # omitted some terminal prose responses; do not invent
                    # historical turns from restored session counters.
                    total = 0
                    journals = [self.directory / "TURNS.jsonl"]
                    journals.extend(sorted((self.directory / "tracks").glob("*/TURNS.jsonl")))
                    for journal in journals:
                        if not journal.exists():
                            continue
                        with journal.open(encoding="utf-8") as stream:
                            for line in stream:
                                if not line.strip() or not line.endswith("\n"):
                                    continue
                                entry = json.loads(line)
                                if entry.get("event") == "llm_response" or (
                                    entry.get("event") == "turn" and "pool_turn" not in entry
                                ):
                                    total += 1
                    value = {
                        "version": 1,
                        "turns": total,
                        "imported_journal_turns": total,
                    }
                    missing = True
                if (
                    not isinstance(value, dict)
                    or value.get("version") != 1
                    or type(value.get("turns")) is not int
                    or value["turns"] < 0
                ):
                    raise RepositoryError(f"invalid pool turn counter: {path}")
                if completed:
                    value["turns"] += 1
                if completed or missing:
                    _atomic_write(path, json.dumps(value, sort_keys=True) + "\n")
                return value["turns"]
        except (OSError, ValueError, AttributeError) as error:
            raise RepositoryError(f"cannot read or count pool turns in {path}: {error}") from error

    def for_track(self, track: str | None) -> "RuleRepository":
        """Open another worker's track over this same shared rule base."""

        return RuleRepository(self.directory, self.shipped_rules, track=track)

    def tracks(self) -> tuple[str, ...]:
        """Name every track that has state in this pool."""

        root = self.directory / "tracks"
        if not root.is_dir():
            return ()
        return tuple(sorted(entry.name for entry in root.iterdir() if entry.is_dir()))

    # ------------------------------------------------------------ shared log

    def entries(self) -> tuple[StagedRule, ...]:
        """Replay the shared log in the order it was staged."""

        # A publication replaces the log by one rename and nothing writes it in
        # place (``_append_lines``), so the file the path names holds the bytes
        # already read while its device, inode, size and modification time are
        # those recorded with them. Every call read and hashed the whole log
        # before: about 21 times per tool call of a learner, 464 MB each time,
        # some 6 s of every native call at sequence 15745 (DESIGN 20.222).
        try:
            stamp = _log_stamp(os.stat(self.log_path))
        except FileNotFoundError:
            return ()
        except OSError as error:
            raise RepositoryError(f"cannot read the staged rule log: {error}") from error
        cached = self._entry_cache
        if cached is not None and cached[3] == stamp:
            return cached[1]
        try:
            with open(self.log_path, "rb") as stream:
                # The stamp of the file these bytes come from, not of whatever
                # the path names after a publication between stat and open.
                stamp = _log_stamp(os.fstat(stream.fileno()))
                raw = stream.read()
        except FileNotFoundError:
            return ()
        except OSError as error:
            raise RepositoryError(f"cannot read the staged rule log: {error}") from error
        digest = hashlib.sha256(raw).hexdigest()
        cached = self._entry_cache
        if cached is not None and cached[0] == digest:
            # A peer/background call may replace the cache between these
            # two reads. Return the tuple whose identity we actually checked.
            self._entry_cache = (cached[0], cached[1], cached[2], stamp)
            return cached[1]
        staged: list[StagedRule] = []
        offset = 0
        if cached is not None:
            # The log only grows: an append republishes the old bytes as a
            # prefix (``_append_lines``). The operations already read stand
            # while those bytes, ending at a line, still open the file; only
            # the lines after them are read. Reading all 15,248 again after a
            # one-operation publication was 376 s of that publication's 467 s
            # (DESIGN 20.213). Anything else is read whole, as before.
            length = cached[2]
            if (0 < length < len(raw) and raw[length - 1:length] == b"\n"
                    and hashlib.sha256(memoryview(raw)[:length]).hexdigest() == cached[0]):
                staged, offset = list(cached[1]), length
        lines = [line for line in raw[offset:].decode("utf-8").splitlines() if line.strip()]
        staged.extend(self._entries(lines, len(staged)))
        result = tuple(staged)
        self._entry_cache = (digest, result, len(raw), stamp)
        return result

    def _entries(self, lines: Sequence[str], read: int) -> list[StagedRule]:
        """Read log lines numbered after the ``read`` operations before them.

        A process's first read replays the whole log, where each large
        interface costs about a second of YAML reading and source validation.
        Those lines are independent, so they are read on
        ``concurrency.replay_workers`` threads; results keep log order, and the
        first refused line is the one named, as in a serial read.
        """

        numbered = list(enumerate(lines, read + 1))
        workers = min(max(1, int(get_limit("concurrency.replay_workers"))), len(numbered))
        if workers < 2 or sum(map(len, lines)) < _PARALLEL_REPLAY_CHARACTERS:
            return [self._entry(line, number) for number, line in numbered]
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rlcrafter-replay")
        try:
            return list(pool.map(lambda item: self._entry(item[1], item[0]), numbered))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    def _entry(self, line: str, number: int) -> StagedRule:
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            raise RepositoryError(
                f"staged rule log line {number} is not valid JSON: {error}"
            ) from error
        if not isinstance(value, dict) or value.get("version") != 1:
            raise RepositoryError(f"unsupported staged rule log line {number}")
        allowed = {"version", "track", "created_at", "base_revision", "edit"}
        if set(value) != allowed:
            raise RepositoryError(f"staged rule log line {number} has unexpected fields")
        track = value.get("track")
        created_at = value.get("created_at")
        base_revision = value.get("base_revision")
        if not all(
            isinstance(item, str) and item
            for item in (track, created_at, base_revision)
        ):
            raise RepositoryError(f"staged rule log line {number} has invalid metadata")
        try:
            edit = RuleEdit.load(value.get("edit"))
        except RuleOverlayError as error:
            raise RepositoryError(
                f"staged rule log line {number} has an invalid operation: {error}"
            ) from error
        return StagedRule(
            number, str(track), str(created_at), edit, base_revision=str(base_revision)
        )

    def sequence(self) -> int:
        """How many operations the shared base currently holds."""

        return len(self.entries())

    def staged_edits(self) -> tuple[RuleEdit, ...]:
        return tuple(entry.edit for entry in self.entries())

    def since(self, sequence: int) -> tuple[StagedRule, ...]:
        """Return operations staged after ``sequence``, whoever staged them."""

        return tuple(entry for entry in self.entries() if entry.sequence > sequence)

    def edit_history(self, *, since: int = 0, track: str | None = None,
                     include_source: bool = False) -> dict[str, object]:
        """Read the edit tree with the same operation cursor used by snapshots."""

        if type(since) is not int or since < 0:
            raise RepositoryError("history cursor must be a nonnegative operation sequence")
        try:
            with self._pool_lock():
                entries = self.entries()
                groups = load_groups(self.history_path, len(entries))
            return edit_tree(entries, groups, since=since, track=track, include_source=include_source)
        except HistoryError as error:
            raise RepositoryError(str(error)) from error

    def pack_history(self, *, identifier: str, title: str, first_sequence: int,
                     last_sequence: int, track: str | None = None,
                     expect_sequence: int) -> dict[str, object]:
        """Record one edit parent, preserving its original operation leaves.

        This operator action changes only history presentation. It neither
        publishes rules nor rewrites the operation log or any checkpoint.
        A repeated request with the same identity and range is idempotent.
        """

        author = _track_name(track if track is not None else self.track) or "(default)"
        group = dict(version=1, id=identifier, title=title, track=author,
                     created_at=datetime.now(timezone.utc).isoformat(),
                     first_sequence=first_sequence, last_sequence=last_sequence)
        try:
            with self._pool_lock():
                sequence = len(self.entries())
                if type(expect_sequence) is not int or sequence != expect_sequence:
                    raise RepositoryError(f"history packing expected sequence {expect_sequence}, found {sequence}")
                groups = load_groups(self.history_path, sequence)
                validate_groups([group], sequence)
                for previous in groups:
                    if previous["id"] == identifier:
                        if all(previous[key] == value for key, value in group.items() if key != "created_at"):
                            return previous
                        raise RepositoryError(f"packed edit id {identifier!r} already names another edit")
                validate_groups([*groups, group], sequence)
                prior = self.history_path.read_bytes() if self.history_path.exists() else b""
                mode = self.history_path.stat().st_mode & 0o777 if self.history_path.exists() else 0o644
                separator = b"\n" if prior and not prior.endswith(b"\n") else b""
                line = json.dumps(group, sort_keys=True, separators=(",", ":")).encode("utf-8")
                _atomic_write(self.history_path, prior + separator + line + b"\n", mode=mode)
                return group
        except (HistoryError, OSError) as error:
            raise RepositoryError(f"cannot pack edit history: {error}") from error

    # -------------------------------------------------------- materializing

    def effective_program(self) -> Program:
        """The shared rule base: shipped rules plus every staged operation."""

        # One file read describes one complete publication. The replay cache
        # already retains this prefix's program; a second digest read could
        # associate it with a different publication arriving between reads.
        return self._program_from(self.entries())

    def effective_snapshot(self, *, at: int | None = None) -> tuple[int, Program]:
        """Return one coherent staged-rule position and its effective program.

        Reading :meth:`effective_program` and :meth:`sequence` separately can
        pair two different bases: a peer may append after the program is read
        and before the sequence is.  A dry run must be bound to the program it
        actually evaluated, so take the log snapshot while holding the same
        lock appenders use, then materialize that immutable prefix.

        The potentially expensive rule replay happens after releasing the
        lock.  Its input is already a complete immutable tuple, so an append
        after the read makes this snapshot stale (which the caller can detect)
        but cannot make the returned sequence and program disagree.
        """

        with self._pool_lock():
            entries = self.entries()
        if at is not None:
            if type(at) is not int or not 0 <= at <= len(entries):
                raise RepositoryError("snapshot sequence is outside the shared rule log")
            entries = entries[:at]
        return len(entries), self._program_from(entries)

    def working_program(self) -> Program:
        return self.effective_program()

    def _program_from(self, entries: Sequence[StagedRule]) -> Program:
        # A repository is read by its controller and background jobs at once.
        # Serialize materialization, not the shared publication lock. Distinct
        # tracks can load the same on-disk snapshot without replaying its log.
        with self._snapshot_lock:
            return self._materialize(tuple(entries))

    def _materialize(self, items: tuple[StagedRule, ...]) -> Program:
        base = program_base_revision(self.shipped_rules)
        if base != self._snapshot_base:
            self._snapshot_base = base
            self._snapshots.clear()
            self._replay_cache = None
            self._prefix_written = -1
        key = len(items)
        if key in self._snapshots and self._snapshots[key][0] == items:
            cached = self._snapshots.pop(key)
            self._snapshots[key] = cached
            return cached[2]
        digest = self._prefix_digest(items)
        path = self.directory / 'RULES.snapshots' / base / f'{len(items)}-{digest}.json'
        cached = self._load_prefix(items, path=path)
        if cached is not None:
            return self._remember_snapshot(key, cached)
        self._replay(items)
        cached = self._replay_cache
        self._save_snapshot(path, items, cached[1])
        return self._remember_snapshot(key, cached)

    def _remember_snapshot(self, key, cached):
        self._snapshots[key] = cached
        # Only parsed trees are evicted; the complete sources stay on disk.
        while len(self._snapshots) > get_limit('pipeline.rule_snapshots'):
            self._snapshots.popitem(last=False)
        return cached[2]

    def _replay(self, entries: Sequence[StagedRule]) -> Program:
        items = tuple(entries)
        start = 0
        sources: dict[str, str] | None = None
        program: Program | None = None
        candidates = [cached for cached in self._snapshots.values()
                      if len(cached[0]) <= len(items) and items[:len(cached[0])] == cached[0]]
        cached = max(candidates, key=lambda item: len(item[0]), default=self._replay_cache)
        if cached is None or len(cached[0]) > len(items):
            # Nothing replayed in this process yet, which is every round's first
            # read: this is the one call that used to pay the whole log.
            cached = self._load_prefix(items)
        if cached is not None:
            prefix, prefix_sources, prefix_program = cached
            # The log is append-only, so a cached prefix stays valid. Compare it
            # anyway rather than trusting that: a repository pointed at a log
            # that was rewritten under it must fall back to a full replay, not
            # serve a program the log no longer describes.
            if len(prefix) <= len(items) and items[: len(prefix)] == prefix:
                start, sources, program = len(prefix), prefix_sources, prefix_program
        if program is None or sources is None:
            program = load_program(self.shipped_rules)
            sources = dict(program.sources)
            start = 0
        tail = items[start:]
        if tail:
            try:
                sources, program = replay_rule_edits(
                    sources,
                    [entry.edit for entry in tail],
                    rule_directory=self.shipped_rules,
                )
            except RuleOverlayError:
                # The log should always replay; it is validated one operation at
                # a time as it is written. When it does not, pay the slow
                # per-operation path over the WHOLE log, not just the tail, so
                # the operation that broke is named even when the prefix that
                # made it invalid is the cached part.
                self._attribute_replay_failure(items)
                raise
        # Only after the tail validates: a refused operation must leave the
        # cache describing the base as it still stands.
        self._replay_cache = (items, sources, program)
        self._save_prefix(items, sources)
        return program

    # The replayed prefix, on disk -------------------------------------------
    #
    # A worker restarts every round and the in-process prefix goes with it, so
    # the whole log was replayed per worker per round -- 296s at 3,365
    # operations, and rising.  The log is append-only, so a replay that covered
    # a prefix never has to cover it again in ANY process; what was missing was
    # somewhere for the answer to live.  Measured on the same log: 296s to
    # 0.4s, or 5.0s when a stride of appends has landed since the prefix was
    # written.  It is invalidated by the only thing that can invalidate it --
    # the operations it claims to cover no longer being the operations the log
    # holds -- and an invalidation falls back to the full replay rather than
    # failing anything.

    def _prefix_digest(self, entries: Sequence[StagedRule]) -> str:
        """Bind a saved replay to the exact operations it was replayed from."""

        # The digest of a prefix is the first part of the digest of every log
        # that extends it, so the running state of the longest prefix already
        # digested is continued instead of serializing every operation again:
        # the whole log, 464 MB at sequence 15745, up to three times for each
        # revision materialized (DESIGN 20.222). A prefix counts as covered only
        # when its operations equal the ones digested; anything else starts over.
        items = tuple(entries)
        with self._digest_lock:
            known = list(self._digest_cache or ())
        digest, start = hashlib.sha256(), 0
        for covered, state in known:
            if start < len(covered) <= len(items) and items[: len(covered)] == covered:
                digest, start = state.copy(), len(covered)
        for entry in items[start:]:
            digest.update(
                json.dumps(
                    entry.snapshot(), sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            )
            digest.update(b"\n")
        if start < len(items):
            with self._digest_lock:
                kept = [row for row in (self._digest_cache or ()) if len(row[0]) != len(items)]
                self._digest_cache = (*kept[-(_DIGEST_STATES - 1):], (items, digest.copy()))
        return digest.hexdigest()

    def _load_prefix(
        self, items: Sequence[StagedRule], *, path: Path | None = None
    ) -> tuple[tuple[StagedRule, ...], dict[str, str], Program] | None:
        """Restore a replay a previous process already paid for, or nothing.

        Every failure here returns None and costs a full replay, which is what
        the caller did unconditionally before this existed.  A cache that can
        refuse a run is worse than no cache: this one cannot.
        """

        try:
            value = json.loads((path or self.prefix_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict) or value.get("version") != _PREFIX_VERSION:
            return None
        count = value.get("count")
        text = value.get("sources")
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count < 0
            or count > len(items)
            or (path is not None and count != len(items))
            or not isinstance(text, dict)
            or not all(
                isinstance(name, str) and isinstance(body, str)
                for name, body in text.items()
            )
        ):
            return None
        # The shipped tree is what the log was replayed onto, and a stage
        # interface that moved makes every saved source file describe a base
        # that no longer exists.  ``_entry`` records the base without comparing
        # it, and replay re-validates every operation against the current
        # interfaces, so a moved base skips this shortcut and replays in full.
        if value.get("base_revision") != program_base_revision(self.shipped_rules):
            return None
        covered = tuple(items[:count])
        if value.get("digest") != self._prefix_digest(covered):
            return None
        sources = {str(name): str(body) for name, body in text.items()}
        try:
            program = load_program_sources(sources, rule_directory=self.shipped_rules)
        except (RuleSyntaxError, SubstepError):
            return None
        if path is None:
            self._prefix_written = count
        return covered, sources, program

    def _save_prefix(
        self, items: Sequence[StagedRule], sources: Mapping[str, str]
    ) -> None:
        """Hand the replay to whatever process reads this log next.

        Written on a stride rather than on every append: the file is the whole
        materialized rule tree, and a restart that replays at most
        ``_PREFIX_STRIDE`` operations is already indistinguishable from one that
        replays none.  Two workers saving at once can leave the older prefix in
        place, which costs the next reader a few operations and nothing else, so
        no lock is taken for it.
        """

        count = len(items)
        if count - self._prefix_written < _PREFIX_STRIDE:
            return
        if self._save_snapshot(self.prefix_path, items, sources):
            self._prefix_written = count

    def _save_snapshot(self, path, items, sources):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(
                path,
                json.dumps(
                    {
                        "version": _PREFIX_VERSION,
                        "base_revision": program_base_revision(self.shipped_rules),
                        "count": len(items),
                        "digest": self._prefix_digest(items),
                        "sources": dict(sources),
                    },
                    sort_keys=True,
                ),
            )
        except OSError:
            # A pool that cannot write this still runs; it just pays the replay.
            return False
        return True

    def _attribute_replay_failure(self, entries: Sequence[StagedRule]) -> None:
        sources = dict(load_program(self.shipped_rules).sources)
        for entry in entries:
            try:
                sources, _program, _identifier = apply_rule_edit(
                    sources,
                    entry.edit,
                    rule_directory=self.shipped_rules,
                )
            except RuleOverlayError as error:
                raise RepositoryError(
                    f"staged rule {entry.sequence} from track {entry.track} no longer "
                    f"applies to the shared base: {error}"
                ) from error

    def overlay(self) -> RuleOverlay:
        """A validating view of the shared base with nothing pending."""

        return RuleOverlay(
            self.effective_program(),
            base_revision=program_base_revision(self.shipped_rules),
        )

    # ---------------------------------------------------------------- append

    def append(self, edit: RuleEdit, *, track: str | None = None) -> StagedRule:
        """Serialize one operation into the shared base, or refuse it."""

        return self.extend((edit,), track=track)[0]

    def extend(
        self,
        edits: Sequence[RuleEdit],
        *,
        track: str | None = None,
        expect_sequence: int | None = None,
        guards: Sequence[tuple[str, int]] = (),
        dry_run: bool = False,
    ) -> tuple[StagedRule, ...]:
        """Serialize operations into the shared base as one validated batch.

        ``dry_run`` runs every check below, the engine's included, and returns
        what would land without appending anything.

        Validation uses a captured immutable prefix, without holding the pool
        lock. The commit checks that prefix again under the lock; any change
        retries against the new head, preserving conflict checks. A batch either
        lands whole or changes nothing. An exact successful dry run may supply
        the prepared candidate when its validator and policy still match.

        ``expect_sequence`` is the base the batch was prepared against. Since
        2026-10-24 (DESIGN 20.61; Chang: "we should allow publish after other
        agent publish, because these are relatively seperated") what landed
        after it stands and the batch lands on top, validated against the base
        as it stands, unless an operation since changed what the batch changes
        too: a clause it deletes or edits, an interface it patches. That is
        refused, naming the operation. Before, any operation since refused the
        batch, and 50 of the 67 refused workspace publications of the Codex
        campaign to that date were refused only because a peer had published
        elsewhere. Checking it outside would be a check with a window: the pool
        lock is what makes "nothing since touches what this batch changes" and
        "these operations land" one event. A clause can still stage onto a base
        whose behaviour it was never evaluated on; its correctness reading
        measures the base it landed on.

        ``guards`` is the same promise made per clause instead of over the whole
        base: ``(rule_id, since_sequence)`` pairs, refused when a *peer* touched
        that clause after that sequence. It lives here for the reason
        ``expect_sequence`` does. The tool surface checked it before the append
        and then appended without it, which is precisely the check with a window
        the paragraph above rules out -- a peer landing between the read and the
        lock had its clause silently overwritten, which is the one thing
        ``edit_rule(expect_sequence=)`` exists to prevent. Applying cleanly is
        not the same as agreeing: an edit written against text a peer has since
        replaced still applies, and lands on top of theirs.
        """

        items = tuple(edits)
        if not items or not all(isinstance(item, RuleEdit) for item in items):
            raise RepositoryError("only RuleEdits can be staged")
        _refuse_rust(items)
        if expect_sequence is not None and (
            isinstance(expect_sequence, bool)
            or not isinstance(expect_sequence, int)
            or expect_sequence < 0
        ):
            raise RepositoryError("expected staged-rule sequence is invalid")
        author = _track_name(track if track is not None else self.track) or "(default)"
        # Serialize preparation for this repository only. Snapshot readers and
        # other tracks do not take this lock.
        with self._publication_lock:
            while True:
                base_revision = program_base_revision(self.shipped_rules)
                check = self.publication_check
                identity = getattr(check, 'identity', None)
                validation = identity() if identity is not None else None
                with self._pool_lock():
                    entries = self.entries()
                    self._publication_guards(entries, items, author, expect_sequence, guards)
                key = (base_revision, entries, items, check, validation)
                prepared = self._prepared_publication
                if validation is not None and prepared is not None and prepared[0] == key:
                    candidate, outcomes = prepared[1:]
                else:
                    # Never leave an older successful check available after a
                    # different or failed candidate was requested.
                    self._prepared_publication = None
                    overlay = RuleOverlay(self._program_from(entries), base_revision=base_revision)
                    try:
                        outcomes = overlay.stage_all(items)
                    except RuleOverlayError as error:
                        index = getattr(error, "index", None)
                        where = (
                            f"staged operation {index + 1} does not apply to the shared rule base"
                            if index is not None else
                            f"these {len(items)} operations do not apply to the shared rule base as one batch -- "
                            "the rules they produce together are what was refused, so reordering them will not help"
                        )
                        raise RepositoryError(f"{where}: {error}") from error
                    candidate = overlay.program
                    if check is not None:
                        from ..engine import EngineError
                        try:
                            check(candidate)
                        except (EngineError, SubstepError) as error:
                            raise RepositoryError(
                                f"the native engine refuses the rule base these {len(items)} operations produce, "
                                f"so nothing was staged and your drafts are unchanged: {error}"
                            ) from error
                    if validation is not None:
                        self._prepared_publication = key, candidate, outcomes
                # Preparation can outlive a publication or a policy change.
                # Never commit the candidate validated against an earlier one.
                with self._pool_lock():
                    current = self.entries()
                    self._publication_guards(current, items, author, expect_sequence, guards)
                    if (current != entries or program_base_revision(self.shipped_rules) != base_revision
                            or self.publication_check is not check
                            or (identity is not None and identity() != validation)):
                        continue
                    created_at = datetime.now(timezone.utc).isoformat()
                    staged = tuple(
                        StagedRule(len(entries) + offset + 1, author, created_at, edit,
                                   revision=candidate.revision, rule_id=str(outcome.get("rule_id", "")))
                        for offset, (edit, outcome) in enumerate(zip(items, outcomes))
                    )
                    if dry_run:
                        return staged
                    self._append_lines(
                        json.dumps({"version": 1, "track": item.track, "created_at": item.created_at,
                                    "base_revision": base_revision, "edit": item.edit.snapshot()},
                                   sort_keys=True, separators=(",", ":"))
                        for item in staged
                    )
                    self._prepared_publication = None
                    return staged

    def _publication_guards(self, entries, items, author, expect_sequence, guards):
        """Check the current hold and conflicts while the caller owns RULES.lock."""
        held = self.staging_hold()
        if held is not None and held.get("track") != author:
            raise RepositoryError(
                f"track {held['track']} holds staging for another "
                f"{held['seconds_left']}s so that it can measure against a "
                f"base that stands still: {held.get('reason')!r}. Nothing was "
                "staged and your operations are still yours to publish. This "
                "does not stop you working -- read_rules, query_facts, "
                "trace_fact, read_rust and try_emit all keep running -- it only "
                "defers publication until the hold lapses"
            )
        # Against the entries just re-read under the lock, so nothing can
        # land between the decision and the append.  The message is the one
        # the tool surface has always produced, down to handing back the
        # competing clause: workers mid-session act on its wording.
        for guarded_id, guarded_since in guards:
            if not guarded_id:
                continue
            competing = [
                entry
                for entry in entries
                if entry.sequence > guarded_since
                and entry.edit.rule_id == guarded_id
                and entry.track != author
            ]
            if not competing:
                continue
            latest = competing[-1]
            raise RepositoryError(
                f"clause {guarded_id} was {_past(latest.edit.operation)} by "
                f"{latest.track} at sequence {latest.sequence}, after the "
                f"sequence {guarded_since} you wrote against. Theirs is now "
                f"the base: "
                f"{' '.join((latest.edit.source or '(deleted)').split())[:240]}. "
                "Read it, then restage against the current text rather than "
                "over it. Nothing was staged."
            )
        if expect_sequence is not None and len(entries) < expect_sequence:
            raise RepositoryError(
                f"the shared base holds {len(entries)} operations, fewer than the "
                f"{expect_sequence} this batch was prepared against; nothing was staged"
            )
        if expect_sequence is not None and len(entries) > expect_sequence:
            # What landed since the batch's base stands, and the batch lands on top
            # of it unless an operation since changed what the batch changes too
            # (Chang, 2026-10-24: "we should allow publish after other agent
            # publish, because these are relatively seperated"; DESIGN 20.61).
            changes = {("clause", item.rule_id) for item in items
                       if item.operation in ("delete", "edit") and item.rule_id}
            changes |= {("interface", item.file) for item in items
                        if item.operation == "interface" and item.file}
            overlapping = [
                entry
                for entry in entries
                if entry.sequence > expect_sequence
                and (("clause", entry.edit.rule_id) in changes if entry.edit.rule_id
                     else ("interface", entry.edit.file) in changes)
            ]
            if overlapping:
                first = overlapping[0]
                what = (f"clause {first.edit.rule_id}" if first.edit.rule_id
                        else f"interface {first.edit.file}")
                raise RepositoryError(
                    f"{what} was {_past(first.edit.operation)} by {first.track} at "
                    f"sequence {first.sequence}, after the sequence {expect_sequence} "
                    f"this batch was prepared against, and this batch changes it too; "
                    f"nothing was staged. Theirs is now the base: "
                    f"{' '.join((first.edit.source or '(deleted)').split())[:240]}. "
                    "Read it, then restage against the current text. Every operation "
                    f"since on what this batch changes: {[e.summary() for e in overlapping]}"
                )

    def _append_lines(self, lines) -> None:
        payload = "".join(line + "\n" for line in lines).encode("utf-8")
        if not payload:
            return
        try:
            try:
                previous = self.log_path.read_bytes()
                mode = self.log_path.stat().st_mode & 0o777
            except FileNotFoundError:
                previous, mode = b"", 0o644
            # Keep the log byte-for-byte as a prefix, but publish the whole
            # batch with one rename under the separate RULES.lock. Readers
            # holding the old inode see the old complete log; later readers
            # see the new complete log. Short writes, ENOSPC and a killed
            # writer can only leave an unpublished temporary file, never half
            # a batch in the sole rule log. Its format and replay stay intact.
            _atomic_write(self.log_path, previous + payload, mode=mode)
        except OSError as error:
            raise RepositoryError(
                f"cannot publish the staged rule batch: {error}; "
                "the published rule log is unchanged"
            ) from error

    @contextmanager
    def _pool_lock(self) -> Iterator[None]:
        self.directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    # ----------------------------------------------------------- track holds

    @property
    def track_lock_path(self) -> Path:
        return self.refs_path / "LOCK"

    def track_holder(self) -> dict[str, object] | None:
        """Who holds this track right now, or None if it is free to take.

        Asking is not taking, and the answer is only true for the instant it
        describes -- a launcher that reads "free" and starts a worker can still
        lose the race.  It exists so the common case stops being a failure:
        measured on oxalpha, 119 of 844 rounds died in under a second on
        "already held by another worker" because the supervisor relaunched a
        worker that was alive and well, and each of those was logged, backed off
        and counted as a round that failed.  Relaunching a live worker is a
        no-op, and a no-op should read as one.

        The recorded pid is reported beside the hold because the two answers
        need different actions: a live pid means this launch is the duplicate,
        and a pid that is gone while the hold stands means a descriptor leaked
        into some surviving parent -- the kernel drops a dead process's flock,
        so that combination is never a crashed worker.
        """

        if self._hold is not None:
            return {"pid": os.getpid(), "alive": True, "self": True}
        path = self.track_lock_path
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
        except OSError:
            return None
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return {"self": False, **_recorded_holder(path)}
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return None
        finally:
            os.close(descriptor)

    def hold_track(self) -> None:
        """Take the exclusive hold on this worker's track.

        One track is one worker. The hold is an open file description, which the
        kernel drops when the worker dies, so a crashed worker never leaves a
        stale claim for the next one to clear by hand: a hold whose process is
        gone is already reclaimable and this call simply takes it.  Only a hold
        whose process is still running refuses, and the refusal names it.
        """

        if self._hold is not None:
            return
        self.refs_path.mkdir(parents=True, exist_ok=True)
        path = self.track_lock_path
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(descriptor)
            holder = _recorded_holder(path)
            pid = holder.get("pid")
            if holder.get("alive"):
                blame = f"worker pid {pid}, which is running"
            elif pid:
                blame = (
                    f"a descriptor whose recorded pid {pid} is gone; the kernel "
                    "drops a dead process's hold, so this is a descriptor a "
                    "surviving parent shell inherited rather than a crashed worker"
                )
            else:
                blame = "a worker that recorded no pid"
            raise RepositoryError(
                f"rule track {self.track or '(default)'} is already held by "
                f"{blame}: {path}"
            ) from error
        try:
            os.ftruncate(descriptor, 0)
            os.write(descriptor, f"{os.getpid()}\n".encode("utf-8"))
        except OSError:
            pass
        self._hold = descriptor

    def release_track(self) -> None:
        if self._hold is None:
            return
        descriptor, self._hold = self._hold, None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    # -------------------------------------------------------------- sessions

    def checkpoint_session(
        self,
        *,
        source_digest: str,
        staged_seen: int,
        messages: Sequence[Mapping[str, object]],
        turns: int,
        pending: Mapping[str, object] | None = None,
        cursor: Mapping[str, object] | None = None,
        feedback: Mapping[str, object] | None = None,
    ) -> None:
        """Atomically save one completed turn of this track for process restart.

        ``cursor`` is the one-function-at-a-time position (rlcrafter/agent/examples.py):
        which function of the round's list is in hand and what has been spent
        on it, so a restarted process presents the same function again.

        New checkpoints contain the chat, input cursor and measurements of
        published revisions. ``pending`` is accepted only for diagnosing old
        callers: unpublished clauses must be explicitly published or archived
        before using this workflow, never silently carried or discarded.
        """

        if not _is_digest(source_digest):
            raise RepositoryError("session source digest is invalid")
        if (
            isinstance(staged_seen, bool)
            or not isinstance(staged_seen, int)
            or staged_seen < 0
        ):
            raise RepositoryError("session staged-rule position is invalid")
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
            raise RepositoryError("session turn count is invalid")
        copied = [dict(message) for message in messages]
        if not copied or copied[0].get("role") != "system":
            raise RepositoryError("a session must begin with a system message")
        value = {
            "version": 1,
            "source_digest": source_digest,
            "staged_seen": staged_seen,
            "turns": turns,
            "messages": copied,
        }
        stack = _pending_payload(pending)
        if stack is not None:
            raise RepositoryError("private rule stacks are retired; publish or archive legacy edits before checkpointing")
        if cursor:
            value["cursor"] = dict(cursor)
        if feedback:
            value["feedback"] = dict(feedback)
        self.refs_path.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            self.session_path, json.dumps(value, indent=2, sort_keys=True) + "\n"
        )

    def restore_session(
        self, *, source_digest: str, allow_input_change: bool = False
    ) -> "RestoredSession | None":
        """Restore this track's checkpoint for the same input, ignoring stale ones.

        The shared base having moved is deliberately not a reason to discard the
        chat: peers stage constantly, and the controller reports what moved as an
        ordinary notification rather than throwing away the accumulated context.

        Legacy unpublished work is refused before input matching, so even an
        input change cannot silently abandon it. ``input_changed`` starts a
        fresh conversation; old measurements still describe their own input.
        """

        if not self.session_path.exists():
            return None
        value = _read_checkpoint(self.session_path)
        allowed = {
            "version",
            "source_digest",
            "staged_seen",
            "turns",
            "messages",
            "pending",
            "cursor",
            "feedback",
        }
        if not set(value) <= allowed or value.get("version") != 1:
            legacy = "base_head" in value or "rule_revision" in value
            raise RepositoryError(
                f"unsupported session checkpoint {self.session_path}"
                + (
                    "; it predates the shared rule base. Seed a pool with "
                    "learntrules/migrate_to_pool.py and remove the old "
                    "WORKTREE.json and SESSION.json."
                    if legacy
                    else ""
                )
            )
        pending = _pending_payload(value.get("pending"))
        if pending is not None:
            raise RepositoryError(
                f"legacy unpublished edits in {self.session_path}; stop the worker and "
                "explicitly publish or archive them before resuming. Nothing was applied.")
        input_changed = value.get("source_digest") != source_digest
        if input_changed and not allow_input_change:
            return None
        staged_seen = value.get("staged_seen")
        turns = value.get("turns")
        messages = value.get("messages")
        if (
            isinstance(staged_seen, bool)
            or not isinstance(staged_seen, int)
            or staged_seen < 0
        ):
            raise RepositoryError("session checkpoint has an invalid staged-rule position")
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
            raise RepositoryError("session checkpoint has an invalid turn count")
        if not isinstance(messages, list) or not messages:
            raise RepositoryError("session checkpoint has no messages")
        copied: list[dict[str, object]] = []
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get("role"), str):
                raise RepositoryError("session checkpoint contains an invalid message")
            copied.append(dict(message))
        if copied[0].get("role") != "system":
            raise RepositoryError("session checkpoint does not begin with a system message")
        cursor = value.get("cursor")
        return RestoredSession(
            copied, turns, staged_seen, pending, input_changed=input_changed,
            cursor=dict(cursor) if isinstance(cursor, dict) else None,
            source_digest=str(value.get("source_digest") or ""),
            feedback=value.get("feedback") if isinstance(value.get("feedback"), dict) else None,
        )

    def clear_session(self) -> None:
        try:
            self.session_path.unlink()
        except FileNotFoundError:
            return
        except OSError as error:
            raise RepositoryError(
                f"cannot remove {self.session_path}: {error}"
            ) from error


def _recorded_holder(path: Path) -> dict[str, object]:
    """Read the pid a track hold recorded, and whether that process still exists."""

    try:
        recorded = int(path.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return {"pid": None, "alive": False}
    try:
        os.kill(recorded, 0)
    except ProcessLookupError:
        return {"pid": recorded, "alive": False}
    except PermissionError:
        # It exists and belongs to someone else, which is still "it exists".
        return {"pid": recorded, "alive": True}
    except OSError:
        return {"pid": recorded, "alive": False}
    return {"pid": recorded, "alive": True}


def _one_line(value: object, limit: int) -> str:
    """Flatten free text to the one line a roster entry is."""

    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _trial_record(value: Mapping[str, object]) -> dict[str, object]:
    """A dry run's verdict, with nothing of the clause in it."""

    if not isinstance(value, Mapping):
        raise RepositoryError("a claim's last trial must be an object")
    unknown = sorted(set(value) - {"ran", "error"})
    if unknown:
        raise RepositoryError(
            "a claim's last trial reports whether it ran and its error, not: "
            + ", ".join(unknown)
        )
    ran = value.get("ran")
    if not isinstance(ran, bool):
        raise RepositoryError("a claim's last trial must say whether it ran")
    error = value.get("error")
    if error is not None and not isinstance(error, str):
        raise RepositoryError("a claim's last trial error must be text")
    return {
        "ran": ran,
        "error": _one_line(error, _MAX_TRIAL_ERROR) if error else None,
    }


class RestoredSession(tuple):
    """The restored chat and its durable cursor and published-revision feedback.

    The three values a restore has always returned stay the three elements of
    this tuple, and legacy checkpoint metadata rides as an attribute rather than as a
    fourth one.  Durability of the stack and the consumer that reads it land
    separately: growing the tuple would break the unpacking at the one call site
    the moment this was written, and a checkpoint that is not written yet is a
    checkpoint that is still losing work.
    """

    def __new__(
        cls,
        messages: list[dict[str, object]],
        turns: int,
        staged_seen: int,
        pending: dict[str, object] | None = None,
        *,
        input_changed: bool = False,
        cursor: dict[str, object] | None = None,
        source_digest: str = "",
        feedback: dict[str, object] | None = None,
    ) -> "RestoredSession":
        restored = super().__new__(cls, (messages, turns, staged_seen))
        restored.pending = pending
        restored.input_changed = input_changed
        # The saved example cursor and the digest of the input the chat was
        # about, for a controller that presents one function at a time and
        # decides itself whether the chat still describes what is in hand.
        restored.cursor = cursor
        restored.source_digest = source_digest
        restored.feedback = feedback
        return restored

    @property
    def messages(self) -> list[dict[str, object]]:
        return self[0]

    @property
    def turns(self) -> int:
        return self[1]

    @property
    def staged_seen(self) -> int:
        return self[2]


def _pending_payload(value: object) -> dict[str, object] | None:
    """Check the pending stack's shape without reading into its clauses.

    What a stack entry says is the loop's, not this module's: a clause form that
    changes there must not need a change here, so the entries travel as opaque
    JSON objects.  What is checked is what durability needs -- that it is JSON,
    that it names the base it was measured on, and that a crashed dry run's
    error survives the restart, because a stack restored without its
    ``_pending_error`` is a stack ``promote`` would publish.
    """

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RepositoryError("a pending stack must be an object")
    unknown = sorted(set(value) - {"clauses", "base", "error"})
    if unknown:
        raise RepositoryError(
            "a pending stack carries clauses, base and error, not: "
            + ", ".join(unknown)
        )
    clauses = value.get("clauses") or []
    if not isinstance(clauses, Sequence) or isinstance(clauses, (str, bytes)):
        raise RepositoryError("a pending stack's clauses must be a list")
    entries: list[dict[str, object]] = []
    for clause in clauses:
        if not isinstance(clause, Mapping):
            raise RepositoryError("every pending clause must be an object")
        entries.append(dict(clause))
    base = value.get("base")
    if base is not None and (
        isinstance(base, bool) or not isinstance(base, int) or base < 0
    ):
        raise RepositoryError("a pending stack's staged-rule position is invalid")
    error = value.get("error")
    if error is not None and not isinstance(error, str):
        raise RepositoryError("a pending stack's error must be text")
    if not entries and base is None and not error:
        return None
    payload: dict[str, object] = {"clauses": entries}
    if base is not None:
        payload["base"] = base
    if error:
        payload["error"] = error
    try:
        json.dumps(payload)
    except (TypeError, ValueError) as failure:
        raise RepositoryError(
            f"a pending stack must be JSON to survive a restart: {failure}"
        ) from failure
    return payload


def _read_checkpoint(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RepositoryError(f"cannot read session checkpoint: {error}") from error
    if not isinstance(value, dict):
        raise RepositoryError("session checkpoint is not an object")
    return value


def _atomic_write(path: Path, text: str | bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            remaining = memoryview(text if isinstance(text, bytes) else text.encode("utf-8"))
            while remaining:
                written = os.write(stream.fileno(), remaining)
                if written <= 0:
                    raise OSError(errno.EIO, "atomic write accepted no bytes")
                remaining = remaining[written:]
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _track_name(value: object) -> str | None:
    """Validate a track name as one path component of the pool."""

    if value is None:
        return None
    name = str(value)
    if not name or len(name) > 64:
        raise RepositoryError("a rule track name must be 1 to 64 characters")
    if name.startswith(".") or not all(
        character.isalnum() or character in "._-" for character in name
    ):
        raise RepositoryError(
            f"invalid rule track name {name!r}: use letters, digits, '.', '_', or "
            "'-' and do not begin with '.'"
        )
    return name


_NO_RUST = (
    "The rule base's implementation languages are Datalog and Python: write the "
    "computation as Datalog clauses or in a Python relation pass. Nothing was staged"
)
# Which interface documents are worth parsing again: only one with this line can declare a Rust pass.
_RUST_LANGUAGE = re.compile(r"^\s*language:\s*['\"]?rust['\"]?\s*$", re.MULTILINE)


def _refuse_rust(items: Sequence[RuleEdit]) -> None:
    """Refuse, by name, a publication that states Rust rule code (DESIGN 20.215).

    A publication states Datalog and Python only. Reading is unchanged: the
    loader and replay still accept the Rust the log already holds, so this
    looks at what is being published and never at what is being read.
    """

    for index, edit in enumerate(items, 1):
        if edit.operation in ("add", "edit"):
            if any(line.strip() == CODE_OPEN for line in edit.source.splitlines()):
                raise RepositoryError(
                    f"staged operation {index} defines a Rust computed function (a {CODE_OPEN} block). {_NO_RUST}"
                )
        elif edit.operation == "interface" and _RUST_LANGUAGE.search(edit.source):
            implementation = interface_patch(edit.source).get("implementation")
            if isinstance(implementation, Mapping) and implementation.get("language") == "rust":
                raise RepositoryError(
                    f"staged operation {index} declares a Rust relation pass for stage "
                    f"{interface_step(edit.file)} (language: rust). {_NO_RUST}"
                )


def program_base_revision(shipped_rules: str | Path) -> str:
    return load_program(shipped_rules).revision


def _is_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


__all__ = [
    "RepositoryError",
    "RestoredSession",
    "RuleRepository",
    "StagedRule",
]
