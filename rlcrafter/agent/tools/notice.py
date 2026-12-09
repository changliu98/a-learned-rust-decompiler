from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping, Sequence
from ..trigger import _boxes
from ...engine import assemble_pipeline


class PeerNoticeTools:
    """What the rest of the pool did, reported before this worker acts."""

    def _live_claims(self) -> dict:
        """The claims of the team's lanes: a track out of the roster claims nothing (DESIGN 20.48)."""
        claims = self.repository.claims()
        read_members = getattr(self, "_team_members", None)
        try:
            members = {str(member["track"]) for member in read_members(required=False)} if callable(read_members) else set()
        except Exception:
            members = set()
        return {track: entry for track, entry in claims.items() if not members or track in members}

    def peer_notice(self) -> dict[str, object] | None:
        """Report what peers did since this worker last looked.

        A live staging hold and the reports of finished ones travel here rather
        than waiting to be discovered: a worker that learns about a hold by
        having its own publication refused has been handed an error where it
        should have been handed a protocol, and a hold report nobody reads is a
        peer's investigation thrown away.  So this returns a notice when there
        is a hold or an unseen broadcast even if no operation landed at all.

        A peer's *failed* evaluation travels here for the same reason and a
        larger one: 86% of the oxalpha pool's failed evaluations, 24.9 hours of
        them, rediscovered an error a peer had already hit within half an hour.
        Only the failure text crosses -- the sample is this worker's own -- and
        each is reported once.
        """

        arrived = self.repository.since(self.staged_seen)
        # Advanced by what was actually read, never by a second read of the
        # log.  `since` and `sequence` each re-open the file, so a peer append
        # landing between them moved this cursor past an operation that is not
        # in `arrived` -- and the cursor only goes forward, so that operation
        # was never reported to this worker at all.  Sequences are the log's own
        # line numbers and contiguous, so the largest one read is the position.
        if arrived:
            self.staged_seen = max(item.sequence for item in arrived)
        peers = [item for item in arrived if item.track != self.track]
        # Read through getattr: a notice is assembled from whatever the
        # repository can answer, and a repository-shaped object that predates
        # the hold should still produce peer operations rather than an
        # AttributeError from the middle of a report.
        read_hold = getattr(self.repository, "staging_hold", None)
        hold = read_hold() if callable(read_hold) else None
        if hold is not None and hold.get("track") == self.track:
            hold = None
        read_reports = getattr(self.repository, "hold_broadcasts", None)
        reports = list(read_reports() if callable(read_reports) else ())
        broadcasts = [
            item
            for item in reports
            if item.get("track") != self.track
            and str(item.get("at") or "") > self._broadcasts_seen
        ]
        if broadcasts:
            self._broadcasts_seen = max(str(item.get("at") or "") for item in broadcasts)
        lapsed = self._lapsed_hold(hold, reports)
        failures = self.health.failures_since(self._failures_seen)
        if failures:
            # The same correction as `staged_seen` above, and it had a second
            # fault: the cursor was taken from a fresh read of EVERY entry, so
            # a peer's success with a later timestamp -- or a failure that
            # landed while the filter above was running -- carried it past
            # failures this worker was never handed.  Each group reports the
            # newest failure it covers; that is the position, and it is dropped
            # before publication because `seconds_ago` beside it is what a
            # worker reads and this notice is re-sent on every later turn.
            reported = [str(group.pop("at", "") or "") for group in failures]
            newest = max(reported) if reported else ""
            if newest:
                self._failures_seen = newest
        # Who is measuring this exact base right now.  A finished measurement is
        # served by the memo; this is the other half, and it is the larger half:
        # of 199 duplicated evaluations on the oxbeta pool 2026-08-24, 142 began
        # before the earlier one had finished, so nothing written on completion
        # could have reached them.
        # Through getattr for the reason the hold above it is: a notice is
        # assembled from whatever can be answered, and an LLMTools built
        # without a module has no digest to compare against.  A report that
        # raises from its own middle is worse than a report missing a field.
        in_flight = self.health.evaluating(self.repository.sequence())
        read_team = getattr(self, "_team_notice", None)
        team_messages = read_team() if callable(read_team) else None
        if (
            not peers
            and hold is None
            and not broadcasts
            and not lapsed
            and not failures
            and not in_flight
            and team_messages is None
        ):
            return None
        claims = self._live_claims()
        roster = {
            track: entry.get("substep") for track, entry in sorted(claims.items())
        }
        notice: dict[str, object] = {
            "you_are": self.track,
            "peer_rules_staged": len(peers),
            "by": sorted({item.track for item in peers}),
            "declared_substeps": roster,
            "workers": self._roster_detail(claims),
            "substeps": self._substep_coverage(claims),
            "operations": [item.summary() for item in peers],
            "note": (
                "Other workers publish directly into the same rule base you do. These "
                "operations are already active for you; read_rules returns the "
                "base including them."
            ),
        }
        if team_messages is not None:
            notice["team_messages"] = team_messages
        if hold is not None:
            notice["staging_held_by_peer"] = {
                "track": hold.get("track"),
                "reason": hold.get("reason"),
                "seconds_left": hold.get("seconds_left"),
                "note": (
                    "Rule-base writes are deferred until this lapses; "
                    "everything else -- read_rules, query_facts, trace_fact, "
                    "read_rust, try_emit -- is unaffected, so keep working and "
                    "publish after."
                ),
            }
        if broadcasts:
            notice["hold_reports"] = broadcasts
        if lapsed is not None:
            notice["hold_lapsed"] = lapsed
        if failures:
            notice["peer_failures"] = {
                "recent": failures,
                "note": (
                    "A peer's evaluation of the shared base failed with this. "
                    "An evaluation is a pure function of "
                    "the base and the input, so a failure that names no "
                    "function of yours is very likely yours too -- read it "
                    "before paying for the same measurement. Fault ids and "
                    "positions are masked so two copies of one error compare "
                    "equal."
                ),
            }
        if in_flight:
            notice["peers_evaluating_this_base"] = {
                "runs": in_flight,
                "note": (
                    "A peer is evaluating the base you hold, on the same input, "
                    "right now. An evaluation with no "
                    "scope is a pure function of the base and the input, so a "
                    "bare try_emit of your own will spend minutes arriving "
                    "where that one is already going -- and the memo cannot "
                    "serve you until it lands. A reading of another revision, a "
                    "scoped try_emit, or a check you intend to end the round on "
                    "are all different questions and are worth running anyway. "
                    "This states a fact; which case you are in is yours to "
                    "judge."
                ),
            }
        return notice

    def _roster_detail(
        self, claims: Mapping[str, Mapping[str, object]]
    ) -> list[dict[str, object]]:
        """Each worker's claim with what it is holding, and never its clauses.

        The roster carries current intent and activity. Legacy private-stack
        counters and trial verdicts are not part of the direct-edit workflow.
        """

        detail: list[dict[str, object]] = []
        for track, entry in sorted(claims.items()):
            row: dict[str, object] = {
                "track": track,
                "substep": entry.get("substep"),
                "yours": track == self.track,
            }
            if entry.get("assigned") and entry.get("assigned") != entry.get("substep"):
                # The drift between the deal and where the worker went is the
                # thing worth reading; equal values would only be noise.
                row["assigned"] = entry.get("assigned")
            for field_name in ("note", "at"):
                if entry.get(field_name) not in (None, ""):
                    row[field_name] = entry[field_name]
            detail.append(row)
        return detail

    def _substep_coverage(
        self, claims: Mapping[str, Mapping[str, object]]
    ) -> dict[str, object]:
        """Which declared substeps have a worker, and which have none.

        Arithmetic over data already in this payload, stated instead of left to
        be inferred.  ``maxsmt`` sat unowned for 38 minutes while every
        evaluation in the pool died on exactly that stage; two workers reasoned
        their way to "nobody is on maxsmt" from the roster and neither acted,
        because a conclusion a worker derived itself is not a statement it can
        rely on when acting costs a peer's turn.  Trusted code knows it, so
        trusted code says it.
        """

        declared = sorted(
            stage.name
            for stage in assemble_pipeline(self.overlay.program)
            if stage.name
        )
        owners: dict[str, list[str]] = {}
        for track, entry in sorted(claims.items()):
            for name in _boxes(entry.get("substep")):
                owners.setdefault(name, []).append(track)
        # A claim of `all` (the single worker's assignment) owns every
        # declared substep, including the ones not declared yet.
        everything = any(name.lower() == "all" for name in owners)
        return {
            "unowned": [] if everything else [name for name in declared if name not in owners],
            "owners": {name: len(tracks) for name, tracks in sorted(owners.items())},
            "note": (
                "Counted off the roster. An unowned substep publishes whatever "
                "its scaffolding publishes and that becomes the shape of the "
                "output; a claim is advisory, so nothing stops you working one. "
                "Two workers on one substep is duplicated effort, not a "
                "conflict."
            ),
        }

    def _lapsed_hold(
        self, hold: object, reports: Sequence[Mapping[str, object]]
    ) -> dict[str, object] | None:
        """Say once when a hold this worker was told about ended with no summary.

        `release_staging` broadcasts what a hold established, and an empty
        summary is published rather than suppressed, because "I held the base
        and concluded nothing" is what stops a peer waiting for a fix that is
        not coming.  A hold that *lapses* -- the holder crashed, was killed, or
        forgot -- broadcasts nothing at all, so the peers it deferred are left
        in exactly the state that mechanism exists to prevent.  Expiry is
        evaluated on read and belongs to the repository; what belongs here is
        noticing that something we were told about is gone.
        """

        if hold is not None:
            self._hold_seen = {
                "track": hold.get("track"),
                "reason": hold.get("reason"),
                "since": datetime.now(timezone.utc).isoformat(),
            }
            return None
        previous = self._hold_seen
        if previous is None:
            return None
        self._hold_seen = None
        released = any(
            item.get("track") == previous.get("track")
            and str(item.get("at") or "") >= str(previous.get("since") or "")
            for item in reports
        )
        if released:
            return None
        return {
            "track": previous.get("track"),
            "reason": previous.get("reason"),
            "summary": "",
            "note": (
                "The hold you were told about is gone and its holder published "
                "no summary, so it lapsed rather than being released. Nothing "
                "was concluded that you have been told about. Publication is "
                "open again -- Rule-base writes work now."
            ),
        }
