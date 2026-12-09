"""Pool-shared memos beside the rule log: what a bare evaluation of a
base did, and what the oracle said about a candidate."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping
from ..rulebase.repository import RuleRepository


# --------------------------------------------------------------- base health

# How many bare evaluations the shared memo keeps.  Short on purpose: it answers
# "is this base known to run" and "what did the pool just hit", and neither is
# served by a history longer than the pool's own working window.
_BASE_HEALTH_KEEP = 8


# An in-flight evaluation older than the pipeline's own budget has been
# killed by it, so it expires rather than being cleaned up by anyone.
_IN_FLIGHT_MAX = 7200


# A digit run this long is an identity -- a uuid node id, a fact id, a position
# -- and two workers hitting the same fault name different ones.  Masking them
# is what makes "the same error" a comparable string rather than 1,190 unique
# ones.
_IDENTIFIER_DIGITS = re.compile(r"\d{5,}")


def _normalized_failure(text: object) -> str:
    """One evaluation failure, whole, in the form two workers' copies compare equal."""

    flattened = " ".join(str(text or "").split())
    return _IDENTIFIER_DIGITS.sub("#", flattened)


def _ordinal(value: int) -> str:
    """1 -> '1st'.  A refusal that names an index has to say what it counts from."""

    if 10 <= value % 100 <= 20:
        return f"{value}th"
    return f"{value}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(value % 10, 'th') }"


def _age_seconds(at: object) -> int | None:
    try:
        recorded = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - recorded).total_seconds()))


class _BaseHealth:
    """What a bare evaluation of the shared base did, memoised per sequence.

    An evaluation with no pending clause and no scope is a pure function of the
    base and the input: same log prefix, same module text, same answer.  Nothing
    in the system said so.  Measured on the oxalpha archive: **86% of all failed
    evaluations -- 24.9 hours of them -- rediscovered a failure a peer had
    already paid for within thirty minutes**, and at 20:31:47 all eight workers
    spent a full evaluation arriving at the identical error.

    It sits beside the log because the fact is the pool's and not one worker's,
    and it is not a second rule store: it names no operation, holds no clause,
    and a worker that deletes it loses only the time to measure again.

    Serving is exact -- same sequence, same input digest -- because a peer's
    binary is a different sample and its result is not this worker's answer.
    What crosses inputs is the failure *text*, in the peer notice, as evidence
    that the base is broken and never as a verdict about this input.
    """

    def __init__(self, repository: RuleRepository):
        self.repository = repository
        # A repository-shaped object with no directory has nowhere to keep a
        # memo, and a memo is advisory: it reports nothing rather than picking
        # a path of its own.
        directory = getattr(repository, "directory", None)
        self.path: Path | None = (
            Path(directory) / "BASE_HEALTH.json" if directory is not None else None
        )

    def entries(self) -> list[dict[str, object]]:
        if self.path is None:
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, Mapping)]

    def latest(self) -> dict[str, object] | None:
        entries = self.entries()
        return entries[-1] if entries else None

    def find(
        self, sequence: int, digest: str, *, track: str = ""
    ) -> dict[str, object] | None:
        """The most recent measurement of exactly this base on exactly this input.

        A worker's own reading is preferred over a peer's when both exist.  The
        purity argument says they cannot disagree -- same base, same input, same
        answer -- and there is one class of exception it does not cover: a
        budget.  An evaluation stopped at the time or memory ceiling failed
        because of what else the machine was doing, so it is the one reading
        that is about the run rather than about the base, and a worker should
        not be handed a peer's.
        """

        matching = [
            item
            for item in self.entries()
            if item.get("sequence") == sequence and item.get("source_digest") == digest
        ]
        mine = [item for item in matching if item.get("track") == track] if track else []
        chosen = mine or matching
        return chosen[-1] if chosen else None

    def record(
        self,
        *,
        sequence: int,
        digest: str,
        ok: bool,
        seconds: float,
        track: str,
        tool: str,
        error: object = None,
        emitted: int | None = None,
        refused: int | None = None,
        functions: int | None = None,
    ) -> dict[str, object]:
        entry: dict[str, object] = {
            "sequence": int(sequence),
            "source_digest": str(digest),
            "ok": bool(ok),
            "seconds": round(float(seconds), 1),
            "track": str(track),
            "tool": str(tool),
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if not ok:
            entry["error"] = _normalized_failure(error)
        # What the draw did below the AND.  `ok` alone served a peer "the base
        # does not emit" at a sequence where 104 of 130 functions had spelled
        # (3 of 3 memo-served try_emit results in the 2026-09-02 journals), so
        # the counts travel with the verdict and a served reading repeats them.
        if functions is not None:
            entry["functions"] = int(functions)
        if emitted is not None:
            entry["emitted"] = int(emitted)
        if refused is not None:
            entry["refused"] = int(refused)
        if self.path is None:
            return entry
        # Under the same lock every append takes: two workers finishing an
        # evaluation in the same second must not lose one another's reading.
        # A repository-shaped object without one still records -- the memo is
        # advisory, and losing an entry costs a measurement, not correctness.
        lock = getattr(self.repository, "_pool_lock", None)
        with (lock() if callable(lock) else nullcontext()):
            entries = [
                item
                for item in self.entries()
                if not (
                    item.get("sequence") == entry["sequence"]
                    and item.get("source_digest") == entry["source_digest"]
                    and item.get("track") == entry["track"]
                )
            ]
            entries.append(entry)
            _write_json(
                self.path,
                {"version": 1, "entries": entries[-_BASE_HEALTH_KEEP:]},
            )
        return entry

    def begin(self, *, sequence: int, digest: str, track: str, tool: str) -> None:
        """Announce that this worker has started evaluating exactly this base.

        The memo serves a *finished* measurement, which is the wrong half of
        the problem when eight workers are handed the same broken base in the
        same minute.  Measured on the oxbeta pool 2026-08-24 across 331
        unserved evaluations totalling 12.7 hours: **199 of them re-measured a
        sequence a peer had already started, 4.9 hours -- 38% of the pool's
        whole evaluation budget -- and 142 of those 199 began BEFORE the
        earlier one finished**, so no memo written on completion could ever
        have caught them.  At sequence 1723 four workers each spent about 90
        seconds arriving at the same 472-violation graph, having all started
        within 25 seconds of one another.

        This reports and never waits.  Blocking on a peer's evaluation would
        couple a worker's turn to another process's liveness, and serving a
        peer's *verdict* to `check` is the decision this file still declines --
        the gate is the one thing that ends a round.  (`try_oracle`, the
        iteration tool, does serve a finished verdict since 2026-08-25: see
        `_OracleMemo`.)  What a worker gets here is the fact, in its peer
        notice, and the judgement stays its own -- the same shape as
        `served_from` and the `still` block.
        """

        self._flight(add={
            "sequence": int(sequence),
            "source_digest": str(digest),
            "track": str(track),
            "tool": str(tool),
            "at": datetime.now(timezone.utc).isoformat(),
        })

    def end(self, *, sequence: int, track: str) -> None:
        self._flight(drop=(int(sequence), str(track)))

    def _flight(self, *, add: dict | None = None, drop: tuple | None = None) -> list:
        """Read, expire and rewrite the in-flight list under the pool lock.

        Entries expire on read rather than being cleaned up by anyone, for the
        reason `hold_staging` expires on read: a worker that crashes mid
        evaluation must not leave the pool believing a run is in progress
        forever, and there must be nothing for an operator to clear by hand.
        The ceiling is the pipeline budget, because an evaluation that outlives
        that has been killed by it.
        """

        if self.path is None:
            return []
        lock = getattr(self.repository, "_pool_lock", None)
        with (lock() if callable(lock) else nullcontext()):
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                # No memo yet is not a failed read: this is the pool's first
                # announcement and there is nothing to preserve.
                raw = {}
            except (OSError, ValueError):
                # A read that failed says nothing about what the file holds, and
                # writing a default over it would take the recorded
                # measurements with it -- `entries` is the memo eight workers
                # are served from, and a transient read error must not be able
                # to empty it.  An announcement is advisory; the memo is not.
                return []
            if not isinstance(raw, dict):
                return []
            items = raw.get("in_flight")
            items = [dict(i) for i in items if isinstance(i, Mapping)] if isinstance(items, list) else []
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=_IN_FLIGHT_MAX)
            live = []
            for item in items:
                try:
                    when = datetime.fromisoformat(str(item.get("at")))
                except ValueError:
                    continue
                if when < cutoff:
                    continue
                if drop is not None and (item.get("sequence"), item.get("track")) == drop:
                    continue
                if add is not None and item.get("track") == add["track"]:
                    # One evaluation per worker: a worker that started a new one
                    # is no longer running the old one, whatever happened to it.
                    continue
                live.append(item)
            if add is not None:
                live.append(add)
            raw["in_flight"] = live
            raw.setdefault("version", 1)
            raw.setdefault("entries", [])
            try:
                _write_json(self.path, raw)
            except OSError:
                pass
            return live

    def evaluating(self, *, sequence: int, digest: str, track: str) -> list[dict[str, object]]:
        """Peers evaluating exactly this base right now, oldest first."""

        now = datetime.now(timezone.utc)
        out = []
        for item in self._flight():
            if item.get("track") == track:
                continue
            if item.get("sequence") != sequence or item.get("source_digest") != digest:
                continue
            try:
                began = datetime.fromisoformat(str(item.get("at")))
            except ValueError:
                continue
            out.append(
                {
                    "track": item.get("track"),
                    "tool": item.get("tool"),
                    "running_for_s": round((now - began).total_seconds(), 1),
                }
            )
        return sorted(out, key=lambda row: -row["running_for_s"])

    def failures_since(self, seen: str, *, track: str) -> list[dict[str, object]]:
        """Recent failures a peer paid for, deduplicated by what they say.

        The dedup key is the normalized error, not the sequence: the same broken
        clause fails identically at every sequence after it, and eight copies of
        one sentence is how a notice stops being read.
        """

        grouped: dict[str, dict[str, object]] = {}
        for item in self.entries():
            if item.get("ok") is not False:
                continue
            if item.get("track") == track:
                continue
            at = str(item.get("at") or "")
            if at <= seen:
                continue
            error = str(item.get("error") or "")
            group = grouped.setdefault(
                error,
                {"error": error, "sequences": [], "tracks": [], "at": at},
            )
            sequence = item.get("sequence")
            if sequence not in group["sequences"]:  # type: ignore[operator]
                group["sequences"].append(sequence)  # type: ignore[union-attr]
            if item.get("track") not in group["tracks"]:
                group["tracks"].append(item.get("track"))  # type: ignore[union-attr]
            group["at"] = max(str(group["at"]), at)
        reports = []
        for group in sorted(grouped.values(), key=lambda item: str(item["at"])):
            age = _age_seconds(group["at"])
            reports.append(
                {
                    "error": group["error"],
                    "at_sequences": group["sequences"],
                    "tracks": group["tracks"],
                    **({"seconds_ago": age} if age is not None else {}),
                    # The newest failure this group covers, so the caller can
                    # move its cursor by what it was actually handed instead of
                    # by a second read of every entry -- which advances past
                    # failures nobody was told about.  Removed by the notice
                    # before publication: `seconds_ago` beside it is what a
                    # worker reads, and the notice is the payload that repeats.
                    "at": str(group["at"]),
                }
            )
        return reports


class _OracleMemo(_BaseHealth):
    """A finished stable ``try_oracle`` verdict, memoised by its complete query.

    The caller's digest covers module text, candidate C, per-function ownership,
    harness policy/revision and the actual toolchain/sysroot; ``timeout`` stays
    as a separately inspectable key. Elapsed-time and transient-environment
    refusals are not recorded. On a shared base byte-identical complete queries
    are the ordinary case, not a coincidence. Measured twice on the oxbeta pool: 2026-08-24
    18:45, eight concurrent oracle runs held only three distinct
    ``candidate.bc`` digests, five of eight cores re-deriving a verdict a peer
    was deriving at that moment; confirmed 2026-08-25 01:26 on a base that
    worked, worker_01 and worker_02 opening KLEE campaigns eleven seconds
    apart on byte-identical ``680274edb965``.

    **``check`` never reads this memo.**  The gate is the one thing that ends
    a round, and serving it a peer's measurement would let a peer's campaign
    end this worker's round -- that decision is unchanged.  What is revised is
    the iteration tool only: ``try_oracle`` exists to be asked repeatedly
    while a candidate converges, which is exactly where re-deriving a known
    verdict burns the pool's cores, and ``force=true`` re-runs it.

    The in-flight half reuses ``_BaseHealth``'s machinery unchanged; the
    ``sequence`` slot of that protocol is pinned to 0 here, because this
    memo's key is the digest alone -- the staged sequence does not identify a
    candidate, the C does.
    """

    def __init__(self, repository: RuleRepository):
        super().__init__(repository)
        if self.path is not None:
            self.path = self.path.with_name("ORACLE_MEMO.json")

    def find_verdict(self, digest: str, timeout: int) -> dict[str, object] | None:
        matching = [
            item
            for item in self.entries()
            if item.get("source_digest") == digest
            and item.get("timeout") == int(timeout)
        ]
        return matching[-1] if matching else None

    def record_verdict(
        self,
        *,
        digest: str,
        timeout: int,
        track: str,
        seconds: float,
        outcome: Mapping[str, object],
    ) -> None:
        if self.path is None:
            return
        entry: dict[str, object] = {
            "source_digest": str(digest),
            "timeout": int(timeout),
            "track": str(track),
            "seconds": round(float(seconds), 1),
            "at": datetime.now(timezone.utc).isoformat(),
            "outcome": dict(outcome),
        }
        lock = getattr(self.repository, "_pool_lock", None)
        with (lock() if callable(lock) else nullcontext()):
            raw: dict[str, object] = {}
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, ValueError):
                pass
            entries = [
                item
                for item in self.entries()
                if not (
                    item.get("source_digest") == entry["source_digest"]
                    and item.get("timeout") == entry["timeout"]
                )
            ]
            entries.append(entry)
            raw["version"] = 1
            raw["entries"] = entries[-_BASE_HEALTH_KEEP:]
            raw.setdefault("in_flight", [])
            try:
                _write_json(self.path, raw)
            except OSError:
                pass


class HealthLedger:
    """One worker's handle on the base-health memo: its input, its track.

    The memo is keyed by (sequence, input digest, track) and every caller used
    to pass all three by hand from four different tool classes, through three
    private helpers that swallowed ``OSError`` each in their own way.  The
    ledger binds the two that never change for a worker and keeps the rule the
    helpers shared: a memo is advisory and a courtesy, so nothing here raises
    -- a pool whose rules directory is read-only still has to run.
    """

    def __init__(self, memo: _BaseHealth, *, digest: str, track: str):
        self.memo = memo
        self.digest = digest
        self.track = track

    def begin(self, sequence: int, tool: str) -> list[dict[str, object]]:
        """Announce a bare evaluation; return the peers already running one."""

        try:
            already = self.memo.evaluating(
                sequence=sequence, digest=self.digest, track=self.track
            )
            self.memo.begin(
                sequence=sequence, digest=self.digest, track=self.track, tool=tool
            )
            return already
        except OSError:
            return []

    def end(self, sequence: int) -> None:
        try:
            self.memo.end(sequence=sequence, track=self.track)
        except OSError:
            pass

    def record(
        self,
        sequence: int,
        *,
        ok: bool,
        seconds: float,
        tool: str,
        error: object = None,
        emitted: int | None = None,
        refused: int | None = None,
        functions: int | None = None,
    ) -> dict[str, object] | None:
        """Publish what a bare evaluation did, and end its announcement."""

        try:
            recorded = self.memo.record(
                sequence=sequence,
                digest=self.digest,
                ok=ok,
                seconds=seconds,
                track=self.track,
                tool=tool,
                error=error,
                emitted=emitted,
                refused=refused,
                functions=functions,
            )
        except OSError:
            return None
        # Outside `record`, because `_flight` takes the same pool lock and
        # nothing promises it is reentrant.
        self.end(sequence)
        return recorded

    def find(self, sequence: int) -> dict[str, object] | None:
        try:
            return self.memo.find(sequence, self.digest, track=self.track)
        except (OSError, ValueError):
            return None

    def latest(self) -> dict[str, object] | None:
        try:
            return self.memo.latest()
        except (OSError, ValueError):
            return None

    def evaluating(self, sequence: int) -> list[dict[str, object]]:
        try:
            return self.memo.evaluating(
                sequence=sequence, digest=self.digest, track=self.track
            )
        except OSError:
            return []

    def failures_since(self, seen: str) -> list[dict[str, object]]:
        try:
            return self.memo.failures_since(seen, track=self.track)
        except (OSError, ValueError):
            return []


# ------------------------------------------------------- held-out rule yield


class _HeldOutDerived:
    """Per-rule rows landed on the last judged run, shared with the pool.

    The judged draw is the generalization gate, and its verdict was all that
    came back: a worker was told the run was worse, never which clause fit its
    own sample.  This memo carries the one attribution the withheld run can
    safely publish -- for each rule id, how many rows it landed over the
    held-out functions.  A count is a scalar of the same class as the shape
    deltas and the R2I ``costs`` that already cross the boundary: no function
    name, no fact, no text travels with it.  A rule with rows on the worker's
    own sample and zero here is measured-fitted to that sample; a rule with
    zero on both is inert cargo, and deleting it is a trial away.

    One recording, newest base wins.  The counts describe the shared base's
    clauses, so the pool needs the latest measurement, not a history; it sits
    beside the log because any worker's check measures the same shared
    clauses, and losing the file costs one check's worth of attribution, not
    correctness.
    """

    def __init__(self, repository: RuleRepository):
        self.repository = repository
        directory = getattr(repository, "directory", None)
        self.path: Path | None = (
            Path(directory) / "HELD_OUT_DERIVED.json"
            if directory is not None
            else None
        )

    def read(self) -> dict[str, object] | None:
        """The newest recording, or None before any judged run landed one."""

        if self.path is None:
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        counts = raw.get("counts")
        try:
            sequence = int(raw.get("sequence"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        if not isinstance(counts, Mapping):
            return None
        cleaned: dict[str, int] = {}
        for identifier, value in counts.items():
            try:
                cleaned[str(identifier)] = int(value)
            except (TypeError, ValueError):
                continue
        result: dict[str, object] = {
            "sequence": sequence,
            "track": str(raw.get("track", "")),
            "at": str(raw.get("at", "")),
            "counts": cleaned,
        }
        try:
            result["functions"] = int(raw.get("functions"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
        return result

    def record(
        self,
        *,
        sequence: int,
        track: str,
        functions: int,
        counts: Mapping[str, object],
    ) -> None:
        if self.path is None:
            return
        lock = getattr(self.repository, "_pool_lock", None)
        with (lock() if callable(lock) else nullcontext()):
            existing = self.read()
            # Never replace a newer base's measurement with an older one: a
            # slow check finishing after a peer's fresher one would otherwise
            # roll the pool's attribution backwards.  At the same sequence a
            # later draw's reading is as good as the one it replaces.
            if existing is not None and int(existing["sequence"]) > int(sequence):  # type: ignore[arg-type]
                return
            try:
                _write_json(
                    self.path,
                    {
                        "version": 1,
                        "sequence": int(sequence),
                        "track": str(track),
                        "functions": int(functions),
                        "at": datetime.now(timezone.utc).isoformat(),
                        "counts": {
                            str(key): int(value)  # type: ignore[arg-type]
                            for key, value in counts.items()
                        },
                    },
                )
            except (OSError, TypeError, ValueError):
                pass


def _write_json(path: Path, value: object) -> None:
    """Replace one small shared file atomically; a torn read is a lost memo."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
