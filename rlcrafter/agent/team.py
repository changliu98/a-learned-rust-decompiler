"""Concurrent model conversations over one serialized native learning runtime.

Each controller owns its repository track, conversation and tool state.  All
controllers receive the same loaded input.  Native work runs under a fair
gate; a controller yields it while its provider is answering. The optional
tool dispatcher also yields for independent evidence reads and coordination
calls. The workspace yields during command/evaluation waits; individual
functions share one queue bounded by ``concurrency.function_slots``.
Files and publication can then progress while an
immutable rule revision is being measured.

The owner process must exit after ``SharedTeamError.requires_process_exit``.
Python cannot forcibly stop an arbitrary native call or HTTP receive thread.
An error cancels gate waiters and new native work, waits a bounded interval,
and names any surviving daemon threads explicitly instead of declaring them
stopped.  The process supervisor remains responsible for killing descendants.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from .errors import LLMError


class _NativeCancelled(BaseException):
    """End a controller at the gate, without model/tool retry handling it."""


class SharedTeamError(LLMError):
    """The team cannot continue; live daemon tracks require process exit."""

    def __init__(self, message, *, failures=(), live_tracks=(), stopped=False):
        super().__init__(message)
        self.failures = tuple(failures)
        self.live_tracks = tuple(live_tracks)
        self.requires_process_exit = bool(self.live_tracks)
        self.stopped = bool(stopped)


class NativeGate:
    """FIFO, reentrant ownership for native work, with cancellation.

    Only the owning thread may suspend ownership.  A report reader that calls
    the same provider from a child thread does not own this gate and must not
    release it.  Such requests run normally while their parent retains native
    ownership; the current managed profile disables these model reports.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._queue = deque()
        self._owner = None
        self._depth = 0
        self._reason = None

    def owned(self):
        with self._condition:
            return self._owner == threading.get_ident()

    @property
    def stopped(self):
        with self._condition:
            return self._reason is not None

    def check(self):
        with self._condition:
            if self._reason is not None:
                raise _NativeCancelled(self._reason)

    def acquire(self):
        identity = threading.get_ident()
        with self._condition:
            self.check()
            if self._owner == identity:
                self._depth += 1
                return
            ticket = object()
            self._queue.append(ticket)
            try:
                while self._owner is not None or self._queue[0] is not ticket:
                    self.check()
                    self._condition.wait()
                self.check()
                self._queue.popleft()
                self._owner, self._depth = identity, 1
            finally:
                if ticket in self._queue:
                    self._queue.remove(ticket)
                self._condition.notify_all()

    def release(self):
        with self._condition:
            if self._owner != threading.get_ident():
                raise RuntimeError("only the native gate owner can release it")
            self._depth -= 1
            if not self._depth:
                self._owner = None
                self._condition.notify_all()

    def stop(self, reason):
        with self._condition:
            if self._reason is None:
                self._reason = str(reason)
            self._condition.notify_all()

    @contextmanager
    def hold(self):
        self.acquire()
        try:
            yield
        finally:
            # Cancellation during a suspended provider call leaves no owner.
            if self.owned():
                self.release()

    @contextmanager
    def model_wait(self):
        if not self.owned():
            self.check()
            yield False
            return
        with self._condition:
            depth = self._depth
            self._owner, self._depth = None, 0
            self._condition.notify_all()
        try:
            yield True
        finally:
            # Reacquire even when the provider raises: controller exception
            # handling, transcript writes and retries are native work too.
            self.acquire()
            with self._condition:
                self._depth = depth


class _ConcurrentProvider:
    def __init__(self, provider, gate, transition):
        self._provider = provider
        self._gate = gate
        self._transition = transition

    def __getattr__(self, name):
        return getattr(self._provider, name)

    def complete(self, *args, **kwargs):
        owner = self._gate.owned()
        if owner:
            self._transition("waiting_model")
        try:
            with self._gate.model_wait():
                try:
                    return self._provider.complete(*args, **kwargs)
                finally:
                    if owner:
                        self._transition("waiting_native")
        finally:
            # The context manager reacquires ownership on exceptions too.
            if owner and self._gate.owned():
                self._transition("native")


def _clone_decompiler(controller, base):
    from ..pipeline.decompiler import Decompiler

    return Decompiler(
        base.engine.rule_directory,
        backend=base.engine.backend,
        max_facts=base.engine.max_facts,
        max_derivations=base.engine.max_derivations,
        oracle=getattr(controller, "team_oracle", base.oracle),
        llm=None,
        program=controller.repository.effective_program(),
        evaluation_mode=base.engine.evaluation_mode,
    )



def validate_layout(layout, tracks):
    """One named track per member with optional research topics (DESIGN 20.89).

    Topic-free layouts remain supported. Explicit research topics and legacy
    ``substeps`` lists remain readable; routing, queues and ownership scopes are refused.
    """
    if isinstance(layout, dict) and layout.get('routing'):
        raise ValueError('a team layout routes nothing (DESIGN 20.50, 20.84); remove routing')
    if not isinstance(layout, dict) or set(layout) - {'lanes', 'rules', 'routing'}:
        raise ValueError('team layout holds lanes and optional rules')
    lanes = layout.get('lanes')
    if not isinstance(lanes, list) or {lane.get('track') for lane in lanes if isinstance(lane, dict)} != set(tracks):
        raise ValueError('team layout needs exactly one lane per member track')
    for lane in lanes:
        if 'queue' in lane or 'owns' in lane:
            raise ValueError(f"lane {lane.get('name')!r}: a track chooses its investigations (DESIGN 20.50, 20.89), "
                             "without a queue or an 'owns' list")
        if not isinstance(lane.get('name'), str) or not lane['name']:
            raise ValueError('each lane names itself')
        if 'topic' in lane and (not isinstance(lane['topic'], str) or not lane['topic']):
            raise ValueError('an optional topic must be a nonempty string; omit it for self-directed work')
    rules = layout.get('rules', [])
    if not isinstance(rules, list) or any(not isinstance(rule, str) for rule in rules):
        raise ValueError('team layout rules are a list of sentences')
    return {'lanes': lanes, 'rules': rules}

class SharedTeamController:
    """Run an existing main controller and helpers over one shared input.

    ``helpers`` contains fully configured controllers whose providers point at
    their own relay endpoints and whose repositories name distinct tracks in
    the main repository directory.  No sessions or rules are copied.  The
    caller may pass ``decompiler_factory(controller, base)`` for track-specific
    judge configuration.  The default preserves the base's cache configuration
    and accepts an optional ``controller.team_oracle``.

    A normal return means every member returned and carries the main result.
    Any unhandled member failure cancels the team.  ``request_stop`` does the
    same for an external stop; neither path returns a partial learning result.
    A raised ``SharedTeamError`` names failures and live tracks.  When its
    ``requires_process_exit`` is true, exit the native process immediately;
    do not start another round inside it or remove its files first.
    """

    def __init__(self, main, helpers=(), *, roles=None, status_path=None,
                 shutdown_timeout=10.0, decompiler_factory=None, assignments=None,
                 stop_paths=None, deadline_epoch=None, feedback_required=False, layout=None,
                 cohort_checks=False, runtime=None):
        self.runtime = runtime
        self.main = main
        self.controllers = (main, *tuple(helpers))
        self.team_shared = {}
        tracks = tuple(controller.repository.track for controller in self.controllers)
        if any(not isinstance(track, str) or not track for track in tracks):
            raise ValueError("each shared team controller needs a named repository track")
        if len(set(tracks)) != len(tracks):
            raise ValueError("each shared team controller needs a distinct repository track")
        directories = {Path(controller.repository.directory).resolve() for controller in self.controllers}
        if len(directories) != 1:
            raise ValueError("all shared team controllers must use the same rule repository")
        if len({id(controller.provider) for controller in self.controllers}) != len(tracks):
            raise ValueError("each shared team controller needs its own provider")
        if not isinstance(shutdown_timeout, (int, float)) or not 0 < shutdown_timeout <= 60:
            raise ValueError("team shutdown timeout must be positive and at most 60 seconds")
        self.tracks = tracks
        self.roles = {track: ("main" if index == 0 else "helper") for index, track in enumerate(tracks)}
        if roles is not None:
            if (set(roles) != set(tracks) or roles[tracks[0]] != "main"
                    or any(roles[track] != "helper" for track in tracks[1:])):
                raise ValueError("team roles must name every track, with the first controller as main")
            self.roles.update({track: str(role) for track, role in roles.items()})
        self.status_path = None if status_path is None else Path(status_path)
        self.shutdown_timeout = float(shutdown_timeout)
        self.decompiler_factory = decompiler_factory or _clone_decompiler
        self.gate = NativeGate()
        self._condition = threading.Condition()
        self._status = {track: {"track": track, "role": self.roles[track], "status": "pending"}
                        for track in tracks}
        self._results = {}
        self._failures = {}
        self._threads = {}
        self._used = False
        self._stop_reason = None
        self._status_error = None
        self.workspace = None
        self.assignments = assignments
        if type(feedback_required) is not bool:
            raise ValueError('feedback_required must be true or false')
        self.feedback_required = feedback_required
        self.stop_paths = stop_paths
        self.deadline_epoch = deadline_epoch
        self.layout = validate_layout(layout, tracks) if layout is not None else None
        if type(cohort_checks) is not bool:
            raise ValueError('cohort_checks must be true or false')
        self.cohort_checks = cohort_checks
        for controller in self.controllers:
            controller.team_shared = self.team_shared
            controller.team_gate = self.gate
            controller.team_cohort_checks = cohort_checks
            if self.layout is not None:
                controller.team_layout = {**self.layout, 'track': controller.repository.track}
        self._write_status()

    def __getattr__(self, name):
        return getattr(self.main, name)

    @property
    def held_out(self):
        return self.main.held_out

    @held_out.setter
    def held_out(self, value):
        for controller in self.controllers:
            controller.held_out = value

    @property
    def stop_result(self):
        return self.main.stop_result

    def snapshot(self):
        with self._condition:
            return {"schema": "rlcrafter.shared-team.v1", "at": datetime.now(timezone.utc).isoformat(),
                    "pid": os.getpid(), "main": self.tracks[0], "native_parallelism": 1,
                    "evidence_parallelism": len(self.controllers),
                    "model_parallelism": len(self.controllers), "stop_reason": self._stop_reason,
                    "status_error": self._status_error,
                    "batch_goal": self.team_shared.get("batch_goal"),
                    "members": {track: dict(value) for track, value in self._status.items()}}

    def _write_status(self):
        if self.status_path is None:
            return
        # Serialize both the snapshot and replacement, so an older writer
        # cannot overwrite a newer status after its tempfile finishes.
        with self._condition:
            temporary = None
            try:
                self.status_path.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary = tempfile.mkstemp(prefix=".team-status-", dir=self.status_path.parent)
                with os.fdopen(descriptor, "w") as stream:
                    json.dump(self.snapshot(), stream, indent=2, sort_keys=True)
                    stream.write("\n")
                os.replace(temporary, self.status_path)
            except OSError as error:
                self._status_error = f"cannot write team status: {error}"
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)

    def _transition(self, track, status, **detail):
        with self._condition:
            self._status[track].update(status=status, at=datetime.now(timezone.utc).isoformat(), **detail)
            self._write_status()
            self._condition.notify_all()

    def request_stop(self, reason="stop requested"):
        with self._condition:
            if self._stop_reason is None:
                self._stop_reason = str(reason)
            self.gate.stop(self._stop_reason)
            if self.workspace is not None:
                self.workspace.stop_event.set()
            self._write_status()
            self._condition.notify_all()
        from ..workspace import evaluator as evaluator_process
        if evaluator_process.attached() is not None:
            # The evaluator's in-flight programs see the stop as their own (DESIGN 20.107).
            evaluator_process.attached().stop(self._stop_reason)

    def fail_external(self, source, detail):
        """A failure outside the members -- the evaluator process -- ends the team as a member's does."""
        with self._condition:
            self._failures[str(source)] = str(detail)
            self._condition.notify_all()
        self.request_stop(detail)

    def _member(self, controller, base, llvm):
        track = controller.repository.track
        provider = controller.provider
        held = False
        controller.provider = _ConcurrentProvider(
            provider, self.gate, lambda status: self._transition(track, status))
        try:
            self._transition(track, "waiting_native", thread=threading.get_native_id())
            with self.gate.hold():
                self._transition(track, "native")
                controller.repository.hold_track()
                held = True
                decompiler = self.decompiler_factory(controller, base)
                result = controller.run(decompiler, llvm)
                self.gate.check()
                with self._condition:
                    self._results[track] = result
                self._transition(track, "completed")
        except _NativeCancelled as error:
            self._transition(track, "stopped", reason=str(error))
        except BaseException as error:
            # A member failure ends the whole native team. No other controller
            # may quietly continue writing after the supervisor sees failure.
            detail = f"{type(error).__name__}: {error}"
            with self._condition:
                self._failures[track] = detail
            self._transition(track, "failed", error=detail)
            self.request_stop(f"team member {track} failed: {detail}")
        finally:
            if held and self.workspace is None:
                controller.repository.release_track()
            controller.provider = provider
            with self._condition:
                self._condition.notify_all()

    def run(self, decompiler, llvm):
        if self._used:
            raise ValueError("a shared team controller runs one round; create its next wrapper explicitly")
        self._used = True
        from ..limits import get as get_limit
        if get_limit('learning.workspace'):
            self._start_workspace(decompiler, llvm)
        for controller in self.controllers:
            track = controller.repository.track
            thread = threading.Thread(target=self._member, args=(controller, decompiler, llvm),
                                      name=f"rlcrafter-team-{track}", daemon=True)
            self._threads[track] = thread
            thread.start()
        try:
            with self._condition:
                while (len(self._results) != len(self.controllers)
                       and not self._failures and self._stop_reason is None):
                    self._condition.wait()
        except BaseException as error:
            detail = f"team supervisor interrupted: {type(error).__name__}: {error}"
            self.request_stop(detail)
            live = self._drain()
            if live:
                detail += "; native process must exit; surviving tracks: " + ", ".join(live)
            raise SharedTeamError(detail, live_tracks=live, stopped=True) from error
        live = self._drain()
        if self._failures or self._stop_reason is not None or live:
            failures = tuple(f"{track}: {error}" for track, error in self._failures.items())
            detail = "; ".join(failures) or self._stop_reason or "team did not finish"
            if live:
                detail += "; native process must exit; surviving tracks: " + ", ".join(live)
            raise SharedTeamError(detail, failures=failures, live_tracks=live,
                                  stopped=not bool(self._failures))
        return self._results[self.tracks[0]]

    def _drain(self):
        deadline = time.monotonic() + self.shutdown_timeout
        continuing = self.runtime is not None and not self._failures and self._stop_reason is None
        if self.workspace is not None and not continuing:
            self.workspace.close(wait=False)
        for thread in self._threads.values():
            thread.join(max(0.0, deadline - time.monotonic()))
        live = tuple(track for track, thread in self._threads.items() if thread.is_alive())
        for track in live:
            self._transition(track, "requires_process_exit")
        if continuing and not live and self.workspace is not None:
            # All controllers closed, so no accepted foreground call can be
            # stranded. Reserve the next admission for its new opening now.
            self.workspace.jobs.begin_opening(self.tracks)
            return ()
        if self.workspace is not None:
            for pool in self.workspace.jobs.pools.values():
                for thread in pool._threads:
                    thread.join(max(0.0, deadline - time.monotonic()))
            if self.workspace.jobs.live():
                live += ('background_jobs',)
            if not live:
                for controller in self.controllers:
                    controller.repository.release_track()
        return live

    def _start_workspace(self, base, module):
        from ..training_isolation import require_training_runtime
        from ..workspace.service import Workspace, toolchain_preflight, validate_members, validate_stop_paths
        from ..rulebase.repository import _atomic_write
        from .inputs import _source_digest
        import uuid
        boundary = require_training_runtime()
        if self.assignments is None or set(self.assignments) != set(self.tracks):
            raise ValueError('workspace assignments must explicitly name every controller track')
        # A lane's topic, for workspace_context (DESIGN 20.46, 20.50): what the lane looks into, never a level scope.
        work = {lane['track']: lane.get('topic') for lane in ((self.layout or {}).get('lanes') or []) if isinstance(lane, dict)}
        members = [dict(track=track, levels=self.assignments[track], work=work.get(track)) for track in self.tracks]
        validate_members(members)
        pool = self.main.repository.directory.parent
        paths = validate_stop_paths(self.stop_paths, pool)
        if any(Path(path).exists() for path in paths):
            raise ValueError('campaign stopped; workspace continuation refused')
        from ..pipeline import phase
        phase.note('workspace_setup', reused=self.runtime is not None and self.runtime.workspace is not None)
        previous = self.runtime.workspace if self.runtime is not None else None
        preflight = toolchain_preflight() if previous is None else None
        decompilers = {}
        feedback_states = {}
        held = []
        try:
            for controller in self.controllers:
                repository = controller.repository
                repository.hold_track()
                held.append(repository)
                restored = repository.restore_session(source_digest=_source_digest(module), allow_input_change=True)
                if restored is not None and getattr(restored, 'pending', None):
                    raise ValueError('legacy unpublished operations require explicit reconciliation')
                feedback_states[repository.track] = getattr(restored, 'feedback', None)
                decompilers[repository.track] = self.decompiler_factory(controller, base)
            draw = getattr(module, 'draw', {}) or {}
            presentation = draw.get('program') or ({'program': 'cohort:' + draw['cohort']['cohort']}
                                                    if draw.get('cohort') else {})
            if draw.get('kind') == 'batch_episode':
                # DESIGN 20.140: the workspace names the batch; active_input lists every label's ELF and bounds.
                presentation = {'program': 'batch:' + str(draw['episode']['batch'])}
            elif draw.get('episode'):
                presentation = {'program': 'function:' + draw['episode']['function']}
            # The workspace (jobs, feedback, run records) lives beside the team status: the pool's for a shared
            # process, a track's own when each track is its own native process (DESIGN 20.128).
            home = self.status_path.parent if self.status_path is not None else pool
            config = dict(root=str(home / 'workspace'), rules=str(self.main.repository.directory),
                          train=str(self.main.check_corpus), records='/training/records',
                          program=presentation.get('program', 'current complete training round'),
                          instance=uuid.uuid4().hex, stop_paths=paths,
                          deadline_epoch=self.deadline_epoch,
                          selection=boundary['selection'],
                          duration_policy='inherited from the existing campaign supervisor',
                          members=members, feedback_required=self.feedback_required,
                          cohort_checks=self.cohort_checks,
                          # Who declared each substep: the base's record, read live by the service.
                          owners=None)
            if previous is not None:
                previous.advance(config, module, decompilers, feedback_states)
                self.workspace = previous
            else:
                self.workspace = Workspace(config, load=False, module=module, decompilers=decompilers,
                                           feedback_states=feedback_states,
                                           training=self.runtime.training(self.main.check_corpus) if self.runtime else None,
                                           repositories={c.repository.track: c.repository for c in self.controllers})
                _atomic_write(home / 'workspace/PREFLIGHT.json', json.dumps(preflight, indent=2) + '\n')
            if self.runtime is not None:
                self.runtime.workspace = self.workspace
                self.workspace.survives_batches = True
            for controller in self.controllers:
                controller.workspace = self.workspace
            from ..workspace import evaluator as evaluator_process
            if evaluator_process.attached() is not None:
                # A kill of the evaluator reaches the memory ledger as a kill of the native process does.
                evaluator_process.attached().set_on_out_of_memory(self.workspace.evaluator_out_of_memory)
            phase.note('workspace_ready', reused=previous is not None)
        except BaseException:
            if self.workspace is not None:
                self.workspace.close(wait=False)
            for repository in held:
                repository.release_track()
            raise


def prompt_layout(layout, rules_directory):
    """A member's layout for its prompt: its lanes, each a name and a topic (DESIGN 20.50)."""
    return layout


__all__ = ["NativeGate", "SharedTeamController", "SharedTeamError", "prompt_layout"]
