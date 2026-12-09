"""Every run starts clean (DESIGN 20.48).

Chang, 2026-10-22: "all lanes fresh ... we will alwasys start clean".  Stateless
runs (DESIGN 20.43) gave each run a new session and a new native conversation,
but the notebook, the team messages, the track's jobs and observations, its
claim and design note, a hold it took, its workspace drafts and the per-track
cursors still reached the next run: a run's first notice re-delivered the
message backlog, and a design note of an earlier run sent worker_09 to an SOS
over a comparison a stop had ended.

``clean_start`` runs when the native process opens a run and at every run
boundary.  A run then sees the published rule base (rules, interfaces and the
record of who published them), the current team measurement and the lane
configuration, and what happens while it runs: its own work and what the lanes
running beside it write. The shared notebook is the deliberate exception: live
notes remain readable across runs (DESIGN 20.134). Nothing is deleted: the message
log, job database and every archived workspace stay on disk; their views start
at the new run's start.

A native process that restarts inside a run continues it (``open_run``,
DESIGN 20.63): the kernel's out-of-memory kill ends the process, not the
learner's session, and the relay starts the same round again.  Until 2026-10-24
that restart opened a clean run too, which settled the out-of-memory notice
undelivered and set the run's drafts aside.  The workspace keeps each track's
run record (``runs/<track>.json``, open from ``clean_start`` to ``end_run``);
when the relay's ``ROUND.json`` says the attempt continues the round, an open
record resumes: the run's views start where they started, its workspace stays,
and the notices it is owed arrive at its next request.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from ...workspace.files import set_aside


class CleanStartTools:
    """Reset transient run views while preserving the shared notebook."""

    run_started: dict | None = None

    def open_run(self, *, continues: bool = False) -> dict:
        """Open this track's run at a process start: the open run continued when the process restarted inside
        it (``continues``: the relay's attempt continues the round, DESIGN 20.63), a clean run otherwise."""

        service = getattr(self, "workspace", None)
        record = service.run_record(self.repository.track) if service is not None and continues else None
        if record and record.get("open") and isinstance(record.get("started"), dict):
            return self.resume_run(record)
        return self.clean_start()

    def clean_start(self) -> dict:
        """Open a clean run for this track; returns what the run's views start from."""

        now = time.time()
        at = datetime.now(timezone.utc).isoformat()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        repository = self.repository
        track = repository.track
        messages = self._team_message_count() if hasattr(self, "_team_message_count") else 0
        observations = max((int(identifier.split("-")[1]) for identifier in self.observations.latest(1)), default=0)
        broadcasts = max((str(item.get("at") or "") for item in repository.hold_broadcasts()), default="")
        self.run_started = dict(epoch=now, at=at, stamp=stamp, sequence=repository.sequence(),
                                messages=messages, observations=observations, broadcasts=broadcasts)
        self._start_views(self.run_started)
        # This track's claim, its design note and a hold it took belonged to the run that made them.
        repository.clear_claim(track)
        hold = repository.staging_hold()
        if hold is not None and hold.get("track") == track:
            repository.release_staging("the run that took this hold ended; a new run starts clean", track=track)
        # The workspace: the run's start for its views, a fresh workspace, the team check and memory notices settled.
        service = getattr(self, "workspace", None)
        if service is not None:
            service.start_run(track, now, stamp, repository.sequence(), started=self.run_started)
        set_aside(self._toolchain_workspace(), stamp)
        return dict(self.run_started)

    def resume_run(self, record: dict) -> dict:
        """Continue the open run of ``record`` after a restart of the native process (DESIGN 20.63).

        Its views start where they started; its claim, its hold, its drafts in both
        workspaces, the team check and the memory notices it is owed all stand.
        """

        self.run_started = dict(record["started"])
        self._start_views(self.run_started)
        service = getattr(self, "workspace", None)
        if service is not None:
            service.resume_run(self.repository.track, record)
        return dict(self.run_started, resumed=True)

    def end_run(self) -> None:
        """The run ended at its boundary: its record closes, so the next process start opens a clean run."""

        service = getattr(self, "workspace", None)
        if service is not None:
            service.end_run(self.repository.track)

    def _start_views(self, started: dict) -> None:
        """The cursors a notice advances and what the reading tools pointed at: each starts at the run's start."""

        self.staged_seen = int(started.get("sequence") or 0)
        self._team_messages_seen = int(started.get("messages") or 0)
        self._broadcasts_seen = str(started.get("broadcasts") or "")
        self._failures_seen = str(started.get("at") or "")
        self._hold_seen = None
        self.focus = ""
        self.latest_evaluation.clear()
        self.measurement_changes = {}
        self.measurements.floor = float(started["epoch"])
        self._still_at = None
        self.workspace_delivered = set()

    # ------------------------------------------------------------- the views

    def _run_epoch(self) -> float | None:
        started = getattr(self, "run_started", None)
        return float(started["epoch"]) if started else None

    def _of_this_run(self, created: object) -> bool:
        """Whether something created at ``created`` (epoch seconds) belongs to this run."""

        epoch = self._run_epoch()
        if epoch is None:
            return True
        try:
            return float(created) >= epoch
        except (TypeError, ValueError):
            return False
