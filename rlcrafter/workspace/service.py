"""Background work for the existing learner: files, commands and evaluation.

The learner's LLMController still owns its conversation, provider and checkpoint.
Evaluations submit individual functions to a shared bounded queue over immutable
repository views, shared fairly between the workers (workspace_jobs.py); shells
and publication remain available while the lanes work. No second agent loop
lives here.
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import asdict
from collections import OrderedDict
from datetime import datetime, timezone
import fcntl
import hashlib
import http.server
import json
import os
from pathlib import Path
import secrets
import signal
import threading
import time
import uuid

from .jobs import Jobs, JobError
from .files import contained


class PinnedRepository:
    """Read exactly the accepted revision even after another agent publishes."""
    def __init__(self, repository, sequence):
        self.repository = repository
        self.position, self.program = repository.effective_snapshot(at=sequence)

    def __getattr__(self, name):
        if name in ('append', 'extend', 'checkpoint_session'):
            raise ValueError('evaluation jobs cannot publish or replace learner checkpoints')
        return getattr(self.repository, name)

    def sequence(self):
        return self.position

    def effective_program(self):
        return self.program

    def effective_snapshot(self, *, at=None):
        return ((self.position, self.program) if at is None else self.repository.effective_snapshot(at=at))

    def overlay(self):
        from ..rulebase.overlay import RuleOverlay
        from ..rulebase.repository import program_base_revision
        return RuleOverlay(self.program, base_revision=program_base_revision(self.shipped_rules))


class PublicationRepository(PinnedRepository):
    """Legacy write helpers get the same atomic stale-base guard as files."""
    def extend(self, edits, **kwargs):
        expected = kwargs.pop('expect_sequence', None)
        if expected is not None and expected != self.position:
            raise ValueError('helper expect_sequence differs from its accepted revision')
        entries = self.repository.extend(edits, expect_sequence=self.position, **kwargs)
        if entries and not kwargs.get('dry_run', False):
            self.position, self.program = self.repository.effective_snapshot(at=entries[-1].sequence)
        return entries

    def append(self, edit, **kwargs):
        return self.extend([edit], **kwargs)[0]


MUTATIONS = {'edit_pipeline', 'edit_rule', 'edit_reader', 'edit_step', 'add_step',
             'add_reconstruction_step', 'delete_step', 'write_note', 'forget_note', 'record_handoff',
             'team_message'}
RUN_RECORD_SCHEMA = 'rlcrafter.run-record.v1'   # <root>/runs/<track>.json: the run open on a track (DESIGN 20.63)
INSPECTIONS = {'read_rules', 'read_guidance', 'read_contract', 'read_tool_schema',
               'read_notes', 'read_team_messages', 'read_source', 'search_source',
               'read_std', 'search_std', 'read_attributes'}
EVIDENCE = {'query_facts', 'trace_fact', 'read_rust', 'read_feedback', 'read_observation'}
EMISSION_HELPERS = {'try_oracle', 'get_readability_score'}
RETIRED = {'run_toolchain', 'rotate_batch', 'hold_staging', 'release_staging'}


def validate_members(members):
    """A member is a distinct named track; the layout names no IR levels (DESIGN 20.132)."""
    from ..rulebase.repository import _track_name, RepositoryError
    if not isinstance(members, list) or not members:
        raise ValueError('workspace needs a nonempty member list')
    tracks = set()
    for member in members:
        track = member.get('track')
        try:
            valid = isinstance(track, str) and _track_name(track) not in tracks
        except RepositoryError as error:
            raise ValueError(str(error)) from error
        if not valid:
            raise ValueError('workspace needs distinct named controller tracks')
        tracks.add(track)


def validate_stop_paths(paths, pool):
    """The caller supplies its runtime and member STOP paths inside bound state."""
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError('workspace requires explicit campaign STOP paths')
    resolved = []
    for value in paths:
        path = Path(value)
        if not path.is_absolute() or not path.resolve().is_relative_to('/state') or path.name != 'STOP':
            raise ValueError('workspace STOP paths must name absolute STOP files inside /state')
        resolved.append(str(path.resolve()))
    if not {'/state/STOP', str(Path(pool).resolve() / 'STOP')} <= set(resolved):
        raise ValueError('workspace config omits state or pool STOP')
    return list(dict.fromkeys(resolved))


class Workspace:
    def __init__(self, config, *, load=True, repositories=None, module=None, decompilers=None, feedback_states=None,
                 training=None):
        from ..rulebase.repository import RuleRepository
        from ..steps import STEP_DIRECTORY
        self.config = config
        self.root = Path(config['root']).resolve()
        self.pool = Path(config['rules']).resolve().parent
        self.root.mkdir(parents=True, exist_ok=True)
        members = config['members']
        validate_members(members)
        self.feedback_required = config.get('feedback_required', False)
        if type(self.feedback_required) is not bool:
            raise ValueError('feedback_required must be true or false')
        self.members = {m['track']: m for m in members}
        self.owns_tracks = repositories is None
        self.decompilers = decompilers
        self.feedback_states = feedback_states or {}
        self.repositories = repositories if repositories is not None else {
            t: RuleRepository(config['rules'], config.get('shipped_rules', STEP_DIRECTORY), track=t)
            for t in self.members}
        if set(self.repositories) != set(self.members):
            raise ValueError('workspace repositories must name exactly its controller tracks')
        if config.get('backend', 'flowlog-interp') == 'flowlog-interp':
            # Publication asks the engine that will evaluate, grouped as this
            # service evaluates (partitioned), before anything lands (DESIGN 20.28).
            from ..engine.publication_check import PublicationCheck
            for repository in self.repositories.values():
                repository.publication_check = PublicationCheck(evaluation_mode='partitioned')
        try:
            if self.owns_tracks:
                for repository in self.repositories.values():
                    repository.hold_track()
        except BaseException:
            for repository in self.repositories.values():
                repository.release_track()
            raise
        self.stop_event, self.ready = threading.Event(), threading.Event()
        self.load_error = None
        self.module = module
        self.training = training
        self.modules = {}
        if module is not None:
            self.bind_input(module)
        self.locks = {t: threading.RLock() for t in self.members}
        self.retained_lock = threading.RLock()
        self.latest = {}
        self.retained = OrderedDict()
        self.evidence_refs = {}
        self.opening = None
        from ..pipeline.reuse import CompletedPrograms
        from ..limits import get as get_limit
        self.evaluations = CompletedPrograms(get_limit('pipeline.completed_programs'), stopped=self.stopped)
        # Each track's run start (DESIGN 20.48): its views start there.
        self.run_start = {}
        self.workspaces = {}
        for track in self.members:
            path = self.root / 'workspaces' / track
            path.mkdir(parents=True, exist_ok=True)
            self.workspaces[track] = path
        # Automatic correctness, per worker: its policy (automatic, levels) and
        # the publication range waiting for its running comparison to finish.
        # Both are durable under root/feedback so a restart neither loses a
        # pending comparison nor forgets a disabled policy.
        self.feedback_lock = threading.RLock()
        self.policy = {}
        self.pending = {}
        self._read_feedback_state()
        # The team cohort check (DESIGN 20.25): an opt-in background measurement
        # of the whole cohort at the newest published revision, folded to one
        # pending request, delivered to each learner once as a notice.
        self.cohort_checks = config.get('cohort_checks', False)
        if type(self.cohort_checks) is not bool:
            raise ValueError('cohort_checks must be true or false')
        if self.cohort_checks:
            raise ValueError('function-context learning requires explicit regression checks')
        # Which track declared each substep (DESIGN 20.39: the base's record, read
        # live), shown beside the relations read_memory reports; it routes
        # nothing (DESIGN 20.50). A fixed mapping in the config stands in for
        # the record where a test supplies one.
        self._owners = config.get('owners') or None
        self.main_track = members[0]['track']
        self.cohort_lock = threading.RLock()

        self.cohort_pending = None
        from .cohort import CohortStore
        self.cohort = CohortStore(self.root / 'cohort')
        from ..limits import get as get_limit
        # Before the job store marks running jobs interrupted: the evaluations a
        # recorded out-of-memory kill ended become failed by name (DESIGN 20.37).
        from .memory import Ledger
        self.memory_ledger = Ledger(self.pool, self.root, self.root / 'jobs')
        self.memory_ledger.reconcile()
        self.retention_lock = threading.Lock()
        self.retention = {}
        self._prune_artifacts()
        self.jobs = Jobs(self.root / 'jobs', self.execute, stopped=self.stopped, on_finish=self._job_finished,
                         exclusive=self._exclusive,
                         retained_checks=get_limit('learning.retained_checks'), opening_tracks=self.members)
        for track in self.members:
            for job in self.jobs.active(track, 'opening'):
                if job['status'] == 'queued':
                    self.jobs.supersede(track, job['id'], 'this restart', reason='a fresh opening follows this restart')
        # A cohort check queued before a restart measures an old revision; the
        # opening that follows every start measures the newest one instead.
        from .cohort import TRACK
        for job in self.jobs.active(TRACK, 'cohort'):
            if job['status'] == 'queued':
                self.jobs.supersede(TRACK, job['id'], 'this restart', reason=(
                    'the opening measurement after a restart measures the newest revision'))
        if module is not None:
            self.ready.set()
            self.jobs.recover()
            for track in self.members:
                self.flush_feedback(track)
        elif load:
            self.loader = threading.Thread(target=self._load, name='workspace-input', daemon=True)
            self.loader.start()

    @property
    def owners(self):
        if self._owners:
            return self._owners
        from ..rulebase.owners import owners
        try:
            return owners(self.pool / 'rules') or None
        except OSError:
            return None

    @owners.setter
    def owners(self, value):
        self._owners = value or None

    def stopped(self):
        return self.stop_event.is_set() or any(Path(p).exists() for p in self.config['stop_paths']) or (
            self.config.get('deadline_epoch') is not None and time.time() >= self.config['deadline_epoch'])

    def bind_input(self, module):
        from ..agent.inputs import _source_digest
        self.modules[_source_digest(module)] = module

    def input_binding(self, module=None):
        from ..agent.inputs import _source_digest, _module_functions
        from ..pipeline import phase
        module = self.module if module is None else module
        return dict(input_digest=_source_digest(module), input_labels=list(_module_functions(module)),
                    round=phase.current_round()) if module is not None else {}

    def input_for(self, request):
        digest = request.get('input_digest')
        if not digest:
            raise JobError('accepted evaluation has no input identity; input was not substituted')
        module = self.modules.get(digest)
        if module is None and request.get('input_labels'):
            from ..reader.training import TrainingSet
            if self.training is None:
                self.training = TrainingSet.load(self.config['train'])
            module = self.training.select(request['input_labels'])
            from ..agent.inputs import _source_digest
            if _source_digest(module) != digest:
                raise JobError('accepted evaluation input changed; input was not substituted')
            self.bind_input(module)
        if module is None:
            raise JobError('accepted evaluation belongs to an unavailable input; input was not substituted')
        return module

    def advance(self, config, module, decompilers, feedback_states):
        # Called only after all controllers close. Accepted jobs retain their
        # input/revision; new tools see this batch. No process or job-store reset.
        for key in ('root', 'rules', 'train', 'records', 'selection', 'members', 'stop_paths', 'deadline_epoch'):
            if config.get(key) != self.config.get(key):
                raise ValueError(f'resident workspace {key} changed; restart the native runtime')
        for track in self.members:
            self.flush_feedback(track)
        self.bind_input(module)
        self.config, self.module = config, module
        self.decompilers, self.feedback_states = decompilers, feedback_states
        with self.retained_lock:
            self.opening = None

    def _exclusive(self, job):
        """Evaluations that must not overlap: a worker's correctness comparisons
        (DESIGN 20.17, one at a time) and computation of an opening revision.
        Once computed, different tracks adopt the shared result concurrently.
        """
        action = job['request'].get('action')
        if action == 'feedback':
            return ('feedback', job['track'])
        if action == 'opening':
            with self.retained_lock:
                opening = self.opening
                if (opening is not None and opening['sequence'] == job['request'].get('sequence')
                        and opening['input_digest'] == job['request'].get('input_digest')
                        and job['track'] != opening['track'] and job['track'] not in opening['served']):
                    return ('opening-adoption', job['track'])
            return ('opening', job['request'].get('sequence'), job['request'].get('input_digest'))
        if action == 'cohort':
            return ('cohort',)
        return None

    def _load(self):
        try:
            from ..reader.training import (TrainingSet, cohort_schedule, program_schedule,
                                       validate_cohort_round, validate_program_round)
            train = Path(self.config['train'])
            if str(self.config['program']).startswith('batch:'):
                from ..reader.training import batch_order, batch_round, batch_size
                number = int(str(self.config['program']).removeprefix('batch:'))
                functions = tuple(batch_round(batch_order(train), batch_size(), number - 1)['targets'])
            elif str(self.config['program']).startswith('function:'):
                from ..reader.training import function_schedule, validate_function_round
                selected = next((r for r in function_schedule(train)
                                 if 'function:' + r['function'] == self.config['program']), None)
                if selected is None:
                    raise ValueError('requested function is not in the admitted O3 inventory')
                functions = validate_function_round(train, selected)
            elif str(self.config['program']).startswith('cohort:'):
                selected = cohort_schedule(train)[0]
                if 'cohort:' + selected['cohort'] != self.config['program']:
                    raise ValueError('requested cohort is not this admitted training set')
                functions = validate_cohort_round(train, selected)
            else:
                schedules = program_schedule(train)
                selected = next((g for g in schedules if g['program'] == self.config['program']), None)
                if selected is None:
                    raise ValueError('requested program is not in this admitted training set')
                functions = validate_program_round(train, selected)
            self.training = TrainingSet.load(train)
            self.module = self.training.select(tuple(functions))
            self.bind_input(self.module)
            from ..agent.inputs import _source_digest
            restored = {t: repo.restore_session(source_digest=_source_digest(self.module), allow_input_change=True)
                        for t, repo in self.repositories.items()}
            if any(session is not None and getattr(session, 'pending', None) for session in restored.values()):
                raise ValueError('legacy unpublished operations require explicit reconciliation')
            self.feedback_states = {t: getattr(session, 'feedback', None) for t, session in restored.items()}
        except Exception as error:
            self.load_error = f'{type(error).__name__}: {error}'
        finally:
            self.ready.set()
        if not self.load_error and not self.stopped():
            self.jobs.recover()
            # Every cohort member is measured, but measurement never gates the
            # availability of the workspace, context or shell.
            for track in self.members:
                if restored[track] is not None:
                    pending = (getattr(restored[track], 'feedback', None) or {}).get('publication')
                    if pending and not pending.get('error'):
                        self.note_publication(track, track + '-restored-' + pending['id'],
                                              pending['before'], pending['after'], pending['scope'])
                self.flush_feedback(track)
                self.submit(track, 'opening-' + self.config['instance'], 'opening', {})

    def start_run(self, track, epoch, stamp, sequence, started=None):
        """A track opens a clean run (DESIGN 20.48): its views start now, its workspace is empty, and the team
        check and the memory notices of before count as told. Earlier drafts are set aside, preserved.

        A comparison belongs to the run whose publications it measures: its candidate sequence lies past the
        base the run started from; a comparison of an earlier run's publications runs, and is not this run's.
        The run's record (``runs/<track>.json``) says it is open until ``end_run``; a native process that
        restarts inside it continues it (``resume_run``, DESIGN 20.63)."""
        from .files import set_aside
        if track not in self.members:
            raise ValueError('unknown worker')
        self.run_start[track] = dict(epoch=float(epoch), sequence=int(sequence))
        with self.locks[track]:
            set_aside(self.workspaces[track], stamp)
        with self.cohort_lock:
            self.cohort.settle(track)
        self.memory_ledger.settle(track)
        self._write_run_record(track, dict(schema=RUN_RECORD_SCHEMA, track=track, open=True, stamp=str(stamp),
                                           started=dict(started or {}, epoch=float(epoch), sequence=int(sequence)),
                                           resumed=[]))

    def _run_record_path(self, track):
        return self.root / 'runs' / f'{track}.json'

    def _write_run_record(self, track, record):
        from ..rulebase.repository import _atomic_write
        self._run_record_path(track).parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self._run_record_path(track), json.dumps(record, indent=2, sort_keys=True) + '\n')

    def run_record(self, track):
        """The track's run record: the run open on it, or the last one closed; None before its first run."""
        if track not in self.members:
            raise ValueError('unknown worker')
        try:
            record = json.loads(self._run_record_path(track).read_text())
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and record.get('schema') == RUN_RECORD_SCHEMA else None

    def resume_run(self, track, record):
        """A restarted native process continues the track's open run (DESIGN 20.63).

        The kernel's out-of-memory kill ends the process, not the learner's run: the
        relay starts the same round again and the session continues. Until 2026-10-24
        every restart opened a clean run, which settled the out-of-memory notice
        undelivered and set the run's drafts aside (worker_08 and worker_09 filed SOS
        reports on the restarts of 12:36Z and 13:10Z). Now the run's views start where
        they started, its workspace stays, and the team check and the memory notices
        it is owed are delivered at its next request.
        """
        if track not in self.members:
            raise ValueError('unknown worker')
        started = record['started']
        self.run_start[track] = dict(epoch=float(started['epoch']), sequence=int(started['sequence']))
        self._write_run_record(track, dict(record, resumed=[*(record.get('resumed') or []),
                                                            datetime.now(timezone.utc).isoformat()]))

    def end_run(self, track):
        """The run ended at its boundary (DESIGN 20.43): its record closes; the next start opens a clean run."""
        record = self.run_record(track)
        if record is not None and record.get('open'):
            self._write_run_record(track, dict(record, open=False, ended_at=datetime.now(timezone.utc).isoformat()))

    def _of_run(self, track, created):
        start = self.run_start.get(track)
        try:
            return start is None or float(created) >= start['epoch']
        except (TypeError, ValueError):
            return False

    def comparison_of_run(self, track, after):
        """Whether a comparison whose candidate is ``after`` measures this run's publications."""
        start = self.run_start.get(track)
        try:
            return start is None or int(after) > start['sequence']
        except (TypeError, ValueError):
            return False

    def context(self, track):
        from ..limits import get as get_limit
        repo = self.repositories[track]
        sequence, program = repo.effective_snapshot()
        from ..agent.schema import TOOL_SCHEMAS
        return dict(mode='learner-workspace', track=track,
                    # Topic-free learned pipelines must not expose legacy levels as assigned work.
                    **({'topic': self.members[track]['work']} if self.members[track].get('work')
                       else {'assignment': 'all learned steps'}),
                    agent_id=self.members[track].get('agent_id'), instance=self.config.get('instance'),
                    selection=self.config.get('selection'),
                    duration_policy=self.config.get('duration_policy'), scheduled_monitor_enabled=False,
                    sequence=sequence, revision=program.revision, workspace=str(self.workspaces[track]),
                    input_status='failed' if self.load_error else 'ready' if self.ready.is_set() else 'loading',
                    input_error=self.load_error, program=self.config['program'],
                    active_input=(getattr(self.module, 'draw', {}) or {}).get('episode'),
                    training='/training', framework='/rlcrafter',
                    latest_evaluation=self._latest_of_run(track),
                    function_slots=get_limit('concurrency.function_slots'),
                    feedback_policy=self.feedback_policy(track), pending_feedback=self.pending_feedback(track),
                    helpers=[s['function']['name'] for s in TOOL_SCHEMAS if s['function']['name'] not in RETIRED],
                    policy='The existing learner controller owns the conversation and checkpoint. '
                           "All complete cohort checks execute every function input independently. "
                           'Published edits are direct and never implicitly rolled back. '
                           'Results describe their recorded revision; publication is not acceptance.')

    def submit(self, track, identifier, action, arguments):
        # Retention cannot retire an input between identity capture and the
        # durable queued job that pins it. Readers yield the conversation gate.
        from ..rulebase.optimization_evidence import pinned
        with pinned(self.root / 'optimization_inputs'):
            return self._submit(track, identifier, action, arguments)

    def _submit(self, track, identifier, action, arguments):
        started = time.monotonic()
        if track not in self.members or not isinstance(arguments, dict):
            raise ValueError('unknown worker or invalid arguments')
        if self.stopped():
            raise JobError('campaign stopped')
        identifier = track + '-' + identifier
        # A reconnect must not bind an existing command id to a newer revision.
        try:
            old = self.jobs.get(track, identifier)
        except JobError:
            old = None
        if old:
            if old['request']['action'] != action or old['request']['arguments'] != arguments:
                raise JobError('job id already identifies different arguments')
            return old
        sequence, program = self.repositories[track].effective_snapshot()
        request = dict(action=action, arguments=arguments, sequence=sequence, revision=program.revision)
        request.update(self.input_binding())
        if action not in {'shell', 'export', 'publish', 'helper', 'opening', 'optimization_export', 'optimization_replay'}:
            raise ValueError('unknown workspace action')
        if action in ('optimization_export', 'optimization_replay'):
            from ..rulebase.optimization_evidence import describe
            receipt = describe(self.optimization_root(track), arguments['input_id'])
            request['optimization_input_sha256'] = receipt['input_sha256']
            request['optimization_job_sha256'] = receipt['job_sha256']
            if action == 'optimization_replay' and arguments.get('source') is not None:
                from .files import read_source
                request['source'] = read_source(self.workspaces[track], arguments['source'])
        if action == 'helper' and arguments.get('name') in RETIRED:
            raise ValueError('use shell/files for coding; cohort changes require the operator')
        if action == 'publish':
            from .files import diff
            sequence = arguments['sequence']
            if type(sequence) is not int or sequence < 0:
                raise ValueError('publication requires the exported integer sequence')
            if type(arguments.get('dry_run', False)) is not bool:
                raise ValueError('dry_run must be true or false')
            labels = arguments.get('labels')
            if labels is not None and (not isinstance(labels, list) or any(type(l) is not str for l in labels)):
                raise ValueError('labels must be a list of label names, for example ["humaneval_8/o1"]')
            base, _, edits = diff(self.repositories[track], contained(self.workspaces[track], arguments['directory']),
                                  sequence, workspace=self.workspaces[track])
            # Freeze the accepted file content. Later shell edits cannot change
            # an already accepted publication waiting in its lane.
            request.update(sequence=sequence, revision=base.revision, edits=[asdict(edit) for edit in edits])
        if action == 'helper' and arguments.get('name') in EVIDENCE | EMISSION_HELPERS:
            with self.retained_lock:
                evaluation_id = arguments.get('evaluation_job') or (self.latest.get(track) or {}).get('job')
                retained = self.retained.get(evaluation_id)
                if retained is None or retained.repository.track != track:
                    raise ValueError('no resident evaluation for this worker; read durable artifacts or submit a check')
                request.update(evaluation_job=evaluation_id, sequence=retained.repository.sequence(),
                               revision=retained.repository.effective_program().revision)
        if action == 'shell':
            lane = 'command'
        elif action in ('publish', 'export', 'optimization_export') or (action == 'helper' and arguments.get('name') in MUTATIONS):
            lane = 'publication'
        elif action == 'helper' and arguments.get('name') in INSPECTIONS | EVIDENCE:
            lane = 'command'
        else:
            lane = 'evaluation'
        if request.get('evaluation_job'):
            # Hold the accepted immutable graph until this queued read runs;
            # a newer check may otherwise evict it before execution starts.
            with self.retained_lock:
                self.evidence_refs[identifier] = retained
        try:
            request['submission_seconds'] = time.monotonic() - started
            return self.jobs.submit(track, identifier, lane, request)
        except BaseException:
            with self.retained_lock:
                self.evidence_refs.pop(identifier, None)
            raise

    def tools(self, track, sequence=None, *, publication=False, module=None):
        from ..agent.tools import LLMTools
        from ..agent.judge import RustJudge
        from ..pipeline.decompiler import Decompiler
        from ..engine.flowlog_interp_backend import FlowLogInterpBackend
        repository = self.repositories[track]
        if sequence is not None:
            repository = (PublicationRepository if publication else PinnedRepository)(repository, sequence)
        program = repository.effective_program()
        backend = self.config.get('backend', 'flowlog-interp')
        if backend == 'flowlog-interp':
            backend = FlowLogInterpBackend
        if self.decompilers is not None:
            base = self.decompilers[track]
            decompiler = Decompiler(repository.shipped_rules, backend=base.engine.backend,
                                    max_facts=base.engine.max_facts, max_derivations=base.engine.max_derivations,
                                    oracle=base.oracle, program=program,
                                    evaluation_mode='partitioned')
        else:
            decompiler = Decompiler(repository.shipped_rules, backend=backend, program=program,
                                    oracle=RustJudge(Path(self.config['records']), track=track, root=self.root / 'oracle'),
                                    evaluation_mode='partitioned')
        module = self.module if module is None else module
        tools = LLMTools(decompiler, repository, repository.overlay(), module,
                         result=None, error=None)
        tools.evaluation_cache = self.evaluations
        decompiler.optimization_evidence = self.optimization_root(track)
        tools.auto_correctness = True
        # Read-only: an unnamed reading's first failing label and its team canary.
        tools.team_cohort = self.cohort if self.cohort_checks else None
        tools.check_corpus = Path(self.config['train'])
        tools.inspection_workspace = self.workspaces[track]
        from ..agent.inputs import _module_functions
        tools.begin_examples(_module_functions(module), max_checks=0, max_seconds=0, max_tool_calls=0)
        tools.present_example(repository.sequence())
        # The old session remains historical evidence. No replacement second
        # model transcript is created or checkpointed by this service.
        # Do not repeatedly parse the model transcript, or import its newer
        # pending writes into an evaluation of an older immutable revision.
        feedback = self.feedback_states.get(track)
        if feedback:
            tools.restore_feedback(dict(feedback, publication=None))
        return tools

    def optimization_root(self, track):
        if track not in self.members:
            raise ValueError('unknown worker')
        # Published native evidence is shared, just like the shared opening.
        # Candidate source files and replay jobs remain private to their track.
        return self.root / 'optimization_inputs'

    def execute(self, track, request, artifacts):
        """One job; an evaluation writes its memory samples into the job's artifacts (DESIGN 20.37).

        They stay with the job, finished or stopped: ``read_memory`` reads them.
        """
        from ..pipeline.memory import samples_into
        from ..pipeline import phase
        with phase.round_scope(request.get('round')), samples_into(artifacts, job=artifacts.name, track=track, action=request.get('action'),
                          sequence=request.get('sequence'), revision=request.get('revision')):
            return self._execute(track, request, artifacts)

    def _execute(self, track, request, artifacts):
        action, args = request['action'], request['arguments']
        if self.stopped():
            raise JobError('campaign stopped')
        if action == 'shell':
            from .shell import run
            return run(self.workspaces[track], args, artifacts, self.stopped,
                       cancel=lambda: (artifacts / 'CANCEL').exists())
        if action == 'export':
            from .files import export
            return export(PinnedRepository(self.repositories[track], request['sequence']),
                          contained(self.workspaces[track], args['directory']), workspace=self.workspaces[track])
        if action == 'optimization_export':
            from ..rulebase.optimization_evidence import export
            return export(self.optimization_root(track), args['input_id'], self.workspaces[track], args['directory'])
        if action == 'optimization_replay':
            from ..rulebase.optimization_evidence import read
            from ..rulebase.optimization import specification, measure, environment_identity
            from ..limits import get
            job, original, _payload = read(self.optimization_root(track), args['input_id'])
            if original['job_sha256'] != request['optimization_job_sha256']:
                raise ValueError('optimization job changed after this replay was accepted')
            if type(args.get('profile', False)) is not bool:
                raise ValueError('profile must be true or false')
            job['source'] = request.get('source', job['source'])
            job['limits'] = {k: get('optimization.' + k) for k in ('seconds', 'memory_mib')}
            job['profile'] = args.get('profile', False)
            from ..rulebase.rust_optimization import VERSIONS as RUST_OPTIMIZATION_VERSIONS
            from ..rulebase import imperative
            relation_pass = job['protocol'] in imperative.VERSIONS
            if job.get('language') == 'rust':
                raise ValueError('this recorded input belongs to a Rust relation pass, which is not replayed. '
                                 + imperative.NO_RUST)
            if relation_pass and args.get('profile'):
                raise ValueError('profile=true is supported by final optimizer replay, not relation-pass replay')
            validate_spec = imperative.specification if relation_pass else specification
            spec = validate_spec(dict(language=job.get('language', 'python'), source=job['source'],
                                      inputs=original['inputs'], outputs=original['outputs'],
                                      **({'protocol': job['protocol']}
                                         if relation_pass or job['protocol'] in RUST_OPTIMIZATION_VERSIONS else {})))
            timing = {}
            result = dict(input_id=args['input_id'], input_sha256=original['input_sha256'],
                          original_revision=original['revision'], original_source_sha256=original['source_sha256'],
                          source_sha256=hashlib.sha256(job['source'].encode()).hexdigest(),
                          environment=environment_identity(), limits=job['limits'], profile=job['profile'],
                          timing=timing, validation=original.get('validation', 'See the complete exported original receipt.json'),
                          published=False)
            try:
                if relation_pass:
                    from ..rulebase.optimization import execute
                    from ..rulebase.optimization_evidence import save_transcripts
                    diagnostics = {}
                    timing['runs'] = [diagnostics]
                    try:
                        # A replay is the learner's own measurement of the code: it always runs (DESIGN 20.222).
                        output, isolation = execute(job, runner=imperative.RUNNER, protocol=job['protocol'],
                            compiler=job['language'] == 'rust', diagnostics=diagnostics, cancelled=self.stopped,
                            reuse=False)
                    finally:
                        save_transcripts(artifacts, diagnostics)
                    output = imperative.validate(output, spec['outputs'], 'output')
                    imperative.validate_explanations(diagnostics.get('explanations', []), job['snapshot'], output)
                    digest = imperative.digest(output)
                else:
                    output, isolation, digest = measure(job, spec, timing=timing, cancelled=self.stopped,
                                                        artifacts=artifacts, reuse=False)
                result.update(status='validated', replay_runs=1, output_sha256=digest, isolation=isolation,
                              rows={name: len(rows) for name, rows in output.items()})
                (artifacts / 'output.json').write_text(json.dumps(output, ensure_ascii=True))
            except Exception as error:
                result.update(status='failed', error=str(error))
            return result
        while not self.ready.wait(.2):
            if self.stopped():
                raise JobError('campaign stopped while loading input')
        if self.load_error:
            raise JobError('input unavailable: ' + self.load_error)
        module = self.input_for(request)
        if action == 'cohort':
            return self._measure_cohort(request)
        if action == 'publish':
            from ..rulebase.overlay import RuleEdit
            repository = self.repositories[track]
            edits = [RuleEdit(**edit) for edit in request['edits']]
            # The labels a publication targets are its correctness reading's
            # scope; a misspelt one is refused before anything lands (DESIGN 20.28).
            scope = self.resolve_labels(args['labels'], module=module) if args.get('labels') else []
            if args.get('dry_run'):
                # Every publication check, the engine's included, and nothing appended.
                entries = repository.extend(edits, expect_sequence=request['sequence'], dry_run=True) if edits else ()
                return dict(published=False, dry_run=True, base_sequence=request['sequence'],
                            operations=len(entries), would_publish=[entry.summary() for entry in entries],
                            note='Every check publication runs passed, the native engine\'s included; nothing '
                                 'was appended. Publish the same directory with the same sequence to land it.')
            entries = repository.extend(edits, expect_sequence=request['sequence'])
            sequence = entries[-1].sequence if entries else request['sequence']
            result = dict(published=bool(entries), base_sequence=request['sequence'], sequence=sequence,
                          revision=repository.effective_snapshot(at=sequence)[1].revision, operations=len(entries),
                          evaluation='pending; publication does not imply correctness' if entries else 'unchanged')
            if result['published']:
                result['feedback'] = self.note_publication(track, artifacts.name, result['base_sequence'],
                                                           result['sequence'], scope=scope, module=module)
                result['feedback_scope'] = (
                    dict(labels=scope, reason='labels you named') if scope else
                    dict(labels=[], reason='no labels named: the reading measures the first failing label of the '
                                           'newest team cohort check (or the default); labels=[...] names the '
                                           'labels it measures.'))
            return result
        name = args.get('name') if action == 'helper' else None
        if name in ('run_toolchain', 'rotate_batch'):
            raise ValueError('use shell for arbitrary commands; cohort changes require the operator')
        if action == 'helper' and name in MUTATIONS:
            with self.locks[track]:
                tools = self.tools(track, request['sequence'], publication=True, module=module)
                before = tools.repository.sequence()
                result = tools.call(name, args.get('arguments', {}))
                after = tools.repository.sequence()
                if after > before:
                    result = dict(result, feedback=self.note_publication(
                        track, artifacts.name, before, after, scope=list(tools._feedback_scope), module=module))
                return result
        if name in EVIDENCE | EMISSION_HELPERS:
            with self.retained_lock:
                identifier = request['evaluation_job']
                retained = self.evidence_refs.pop(artifacts.name, None) or self.retained.get(identifier)
                if retained is None:
                    raise ValueError('no resident evaluation for this request; read its durable artifacts or submit an evaluation')
            with self.locks[track]:
                tools = copy.copy(retained)
                result = tools.call(name, args.get('arguments', {}))
                if name in EMISSION_HELPERS:
                    self._retain(track, artifacts.name, request, tools)
                return dict(sequence=tools.repository.sequence(), revision=tools.repository.effective_program().revision,
                            evaluation_job=identifier, result=result)
        shared = None
        if action == 'opening':
            # Only the first measurement is exclusive to a revision. Ready
            # peers adopt it concurrently, each member once with private state.
            with self.retained_lock:
                shared = self._take_shared_opening(track, request['sequence'], request['input_digest'])
        if shared is not None:
            peer = self.tools(track, request['sequence'], module=module)
            source = shared['tools']
            # Immutable emissions/pointing can be shared. Observation writers,
            # oracle identity, cursor and repository remain this track's own.
            peer._remember(source.emission, tool='shared_opening', sequence=request['sequence'],
                           draw=source.last_draw, error=source.last_error)
            receipt = dict(shared['receipt'], reused_shared_opening=True)
            self._retain(track, artifacts.name, request, peer)
            return receipt
        tools = self.tools(track, request['sequence'], module=module)
        if action == 'opening':
            result = tools.served_opening_check()
            if not result:
                # An opening of a revision whose whole-cohort measurement ran out
                # of memory reaches the learner as out_of_memory (DESIGN 20.37).
                self.memory_ledger.refuse_measurement('opening', request, request.get('input_digest'))
                result = tools.opening_check()
        elif action == 'feedback':
            before, base = tools.repository.effective_snapshot(at=args['before'])
            after, candidate = tools.repository.effective_snapshot(at=args['after'])
            # The request carries the levels its policy chose when it was
            # queued; the job measures exactly those, whatever the policy says now.
            tools._feedback_levels = tuple(args.get('levels') or ())
            # The comparison before this one measured this base as its candidate, and that
            # measurement is still resident with its retained tools. It serves again under
            # the key _feedback_measure checks (input, revision, sequence, scope); until
            # 2026-11-17 every job began with an empty baseline and built, tested and graded
            # the unchanged base again (DESIGN 20.213).
            with self.retained_lock:
                resident = self.retained.get((self.latest.get(track) or {}).get('job'))
            baseline = getattr(resident, '_feedback_baseline', None)
            if baseline is not None:
                tools._feedback_baseline = baseline
            tools._feedback_publication(before, base, after, candidate, args.get('scope', ()))
            result = {'feedback': tools.finish_feedback()}
        elif action == 'helper':
            result = tools.call(name, args.get('arguments', {}))
        else:
            raise ValueError('unknown workspace action')
        receipt = dict(sequence=request['sequence'], revision=request['revision'], result=result)
        if action == 'opening':
            # Whether the stored check of this rule head was served, or why it was
            # measured again; kept in the job's result for readers of the campaign.
            receipt['measurement_reuse'] = getattr(tools, 'measurement_reuse', None)
        if (action == 'opening' or (action == 'feedback' and tools.last_draw is not None)
                or name in ('check', 'try_emit', 'try_oracle')):
            self._retain(track, artifacts.name, request, tools)
            if action == 'opening':
                with self.retained_lock:
                    self._keep_shared_opening(track, request['sequence'], tools, receipt, request['input_digest'])
        return receipt

    def _keep_shared_opening(self, track, sequence, tools, receipt, input_digest):
        """Under ``retained_lock``: this track's fresh opening, for the other members of the team."""
        self.opening = dict(sequence=sequence, track=track, tools=tools, receipt=receipt,
                            input_digest=input_digest, served=set())

    def _take_shared_opening(self, track, sequence, input_digest):
        """Under ``retained_lock``: the kept opening of ``sequence`` for a member that has not taken it.

        Kept until every other member has taken it or a newer opening replaces
        it. Until 2026-10-18 the first taker consumed it ("exactly once"), so
        the third member of a three-lane team measured revision 8822 again
        (344 s) after waiting 700 s for the first measurement (DESIGN 20.30).
        """
        opening = self.opening
        if (not opening or opening['sequence'] != sequence or opening['input_digest'] != input_digest or track == opening['track']
                or track in opening['served']):
            return None
        opening['served'].add(track)
        if opening['served'] >= set(self.members) - {opening['track']}:
            self.opening = None
        return opening

    def _retain(self, track, identifier, request, tools):
        with self.retained_lock:
            from ..agent.inputs import _source_digest
            if request.get('input_digest') != _source_digest(self.module):
                # A late historical comparison keeps its durable report, but
                # cannot evict the new batch's graph or become its latest check.
                return
            previous = self.latest.get(track, {}).get('job')
            self.latest[track] = dict(job=identifier, sequence=request['sequence'], revision=request['revision'])
            self.retained[identifier] = tools
            if previous:
                self.retained.pop(previous, None)

    # ------------------------------------------------------- automatic correctness
    #
    # One comparison per worker at a time. New ranges enter the durable queue
    # immediately, bound to their original input. Queued ranges may fold only
    # within that same input and level policy. The worker's feedback_policy can switch the
    # automatic comparison off or restrict it to chosen optimization levels;
    # check measures on request either way.  Since 2026-10-15 the learner's
    # controller waits for its comparisons at the response boundary.

    def _feedback_path(self, track):
        return self.root / 'feedback' / f'{track}.json'

    def _read_feedback_state(self):
        for track in self.members:
            path = self._feedback_path(track)
            try:
                state = json.loads(path.read_text())
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                raise ValueError(f'unreadable correctness policy for {track}: {error}') from error
            policy = state.get('policy')
            if isinstance(policy, dict):
                self.policy[track] = dict(automatic=bool(policy.get('automatic', True)),
                                          levels=sorted(str(level) for level in policy.get('levels') or ()),
                                          since_sequence=policy.get('since_sequence'), at=policy.get('at'))
            pending = state.get('pending')
            if (isinstance(pending, dict) and type(pending.get('before')) is int
                    and type(pending.get('after')) is int and pending['before'] < pending['after']):
                self.pending[track] = dict(before=pending['before'], after=pending['after'],
                                           scope=[str(name) for name in pending.get('scope') or ()],
                                           parents=[str(parent) for parent in pending.get('parents') or ()])

    def _write_feedback_state(self, track):
        from ..rulebase.repository import _atomic_write
        _atomic_write(self._feedback_path(track), json.dumps(dict(
            schema='rlcrafter.correctness-policy.v1', track=track, policy=self.feedback_policy(track),
            pending=self.pending.get(track)), indent=2, sort_keys=True) + '\n')

    def feedback_policy(self, track):
        if track not in self.members:
            raise ValueError('unknown worker')
        policy = self.policy.get(track) or {}
        # Campaign policy also applies to restored preferences. A saved opt-out
        # must not silently override a later operator-required feedback loop.
        return dict(automatic=True if self.feedback_required else bool(policy.get('automatic', True)),
                    levels=[] if self.feedback_required else list(policy.get('levels') or []),
                    since_sequence=policy.get('since_sequence'), at=policy.get('at'),
                    **({'required': True} if self.feedback_required else {}),
                    **self._interrupted_feedback(track))

    def _interrupted_feedback(self, track):
        """The track's comparisons a stop ended (DESIGN 20.43): each has no result and is not rerun."""
        from .jobs import INTERRUPTED_EVALUATION
        from contextlib import closing
        rows = []
        with closing(self.jobs.connect()) as db:
            for row in db.execute("SELECT id, request, finished, created FROM jobs WHERE track=? AND status='interrupted' "
                                  "AND lane='evaluation' ORDER BY created", (track,)):
                if not self._of_run(track, row['created']):
                    continue   # a comparison of an earlier run: a run starts clean (DESIGN 20.48)
                try:
                    request = json.loads(row['request'])
                except (TypeError, ValueError):
                    request = {}
                if request.get('action') != 'feedback':
                    continue
                arguments = request.get('arguments') or {}
                rows.append(dict(job=row['id'], before=arguments.get('before'), after=arguments.get('after'),
                                 interrupted_at=row['finished']))
        return dict(interrupted=rows, interrupted_note=INTERRUPTED_EVALUATION) if rows else {}

    def levels(self):
        """The optimization levels the admitted input presents, in order; () before admission."""
        module = self.module
        if module is None:
            return ()
        binaries = getattr(module, 'binaries', None)
        if binaries is not None:
            return tuple(sorted({binary.input.level for binary in binaries}))
        level = getattr(module, 'level', None)
        return (level,) if level else ()

    def set_feedback_policy(self, track, *, automatic=None, levels=None, sequence=None):
        if track not in self.members:
            raise ValueError('unknown worker')
        with self.feedback_lock:
            policy = self.feedback_policy(track)
            if automatic is not None:
                if type(automatic) is not bool:
                    raise ValueError('automatic must be true or false')
                if self.feedback_required and not automatic:
                    raise ValueError('campaign requires automatic correctness feedback; workers cannot disable it')
                policy['automatic'] = automatic
            if levels is not None:
                if not isinstance(levels, list) or any(type(level) is not str for level in levels):
                    raise ValueError('levels must be a list of optimization level names, for example ["o2", "o3"]')
                presented = self.levels()
                if not presented:
                    raise ValueError('the admitted input is not loaded yet, so its optimization levels are unknown')
                unknown = sorted(set(levels) - set(presented))
                if unknown:
                    raise ValueError(f'unknown optimization level(s) {unknown}; this input presents {list(presented)}')
                if self.feedback_required and levels and set(levels) != set(presented):
                    raise ValueError('campaign requires correctness feedback at every presented optimization level')
                policy['levels'] = sorted(set(levels))
            policy.update(since_sequence=sequence, at=datetime.now(timezone.utc).isoformat())
            self.policy[track] = policy
            dropped = self.pending.pop(track, None) if not policy['automatic'] else None
            self._write_feedback_state(track)
            return dict(policy=dict(policy), dropped_pending=dropped)

    def pending_feedback(self, track):
        pending = self.pending.get(track)
        if pending is None or not self.comparison_of_run(track, pending['after']):
            return None
        return dict(pending)

    def _latest_of_run(self, track):
        """The track's latest evaluation, when this run made it (DESIGN 20.48)."""
        latest = self.latest.get(track)
        if latest is None:
            return None
        try:
            job = self.jobs.get(track, latest['job'])
        except Exception:
            return None
        return dict(latest) if self._of_run(track, job.get('created')) else None

    def resolve_labels(self, labels, *, module=None):
        """Label names as this input's function names, in the order given.

        The team cohort check spells a label ``humaneval_8/o1``, the facts
        ``humaneval_8_o1``; both are accepted, and a program name without a
        level (``humaneval_8``) names all of its presented levels. Anything
        else is refused by name, listing how labels are spelled.
        """
        import re
        from ..agent.inputs import _module_functions
        module = self.module if module is None else module
        if module is None:
            raise ValueError('labels need the loaded input')
        available = tuple(_module_functions(module))
        names = set(available)
        resolved = []
        for label in labels:
            text = str(label).strip()
            level = re.fullmatch(r'(.+)[/_](o[0-3])', text)
            candidate = f'{level.group(1)}_{level.group(2)}' if level else text
            matched = ([candidate] if candidate in names else
                       [name for name in available if re.fullmatch(re.escape(text) + r'_o[0-3]', name)])
            if not matched:
                example = available[0] if available else 'humaneval_8_o1'
                shown = re.sub(r'_(o[0-3])$', r'/\1', example)
                raise ValueError(f'unknown label {label!r}: name presented labels such as {shown!r} '
                                 f'(also spelled {example!r}), or a program without its level for all of its '
                                 'levels; nothing was published')
            resolved.extend(name for name in matched if name not in resolved)
        return resolved

    def _feedback_identifier(self, track, before, after, scope, levels):
        digest = hashlib.sha256(json.dumps([list(scope), list(levels)], sort_keys=True).encode()).hexdigest()[:8]
        return f'{track}-correctness-{before}-{after}-{digest}'

    def note_publication(self, track, parent, before, after, scope=(), *, module=None):
        """Queue, fold or skip the correctness comparison of one publication; say which.

        Whatever the author's own policy, the publication then asks for the
        background team cohort check (DESIGN 20.25), after the author's
        comparison is queued so that blocking reading takes a lane first.
        """
        if track not in self.members:
            raise ValueError('unknown worker')
        if type(before) is not int or type(after) is not int or not 0 <= before < after:
            raise ValueError('a publication range needs integer sequences with before < after')
        try:
            return self._note_feedback(track, parent, before, after, scope, module=module)
        finally:
            try:
                self.note_cohort(after)
            except Exception as error:  # noqa: BLE001 - never fails the publication's own receipt
                self._cohort_error(None, after, f'{type(error).__name__}: {error}')

    def _cohort_error(self, job, sequence, error):
        with (self.root / 'cohort' / 'errors.jsonl').open('a') as stream:
            stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(), job=job,
                                         sequence=sequence, error=error)) + '\n')

    def _note_feedback(self, track, parent, before, after, scope=(), *, module=None):
        with self.feedback_lock:
            self.flush_feedback(track)
            binding = self.input_binding(module)
            policy = self.feedback_policy(track)
            receipt = dict(base_sequence=before, candidate_sequence=after, policy=policy, parent=parent)
            if not policy['automatic']:
                return dict(receipt, status='disabled', job=None)
            scope = list(dict.fromkeys(str(name) for name in scope))
            active = self.jobs.active(track, 'feedback')
            superseded = []
            for job in active:
                if (job['status'] != 'queued' or job['request'].get('input_digest') != binding.get('input_digest')
                        or job['request']['arguments'].get('levels') != policy['levels']):
                    continue
                arguments = job['request']['arguments']
                before, after = min(before, arguments['before']), max(after, arguments['after'])
                scope = list(dict.fromkeys([*arguments.get('scope', []), *scope]))
                superseded.append(job['id'])
            identifier = self._feedback_identifier(track, before, after, scope, policy['levels'])
            job = self._feedback(track, identifier, before, after, scope, policy['levels'], binding=binding)
            for identity in superseded:
                if identity != identifier:
                    self.jobs.supersede(track, identity, identifier)
            receipt.update(base_sequence=before, candidate_sequence=after, superseded=superseded)
            self.pending.pop(track, None)
            self._write_feedback_state(track)
            return dict(receipt, status='queued', job=job['id'])

    def flush_feedback(self, track):
        """Migrate a legacy deferred range into the durable serialized job queue."""
        with self.feedback_lock:
            pending = self.pending.get(track)
            if pending is None or self.module is None or self.stopped():
                return None
            policy = self.feedback_policy(track)
            if not policy['automatic']:
                self.pending.pop(track, None)
                self._write_feedback_state(track)
                return None
            identifier = self._feedback_identifier(track, pending['before'], pending['after'],
                                                   pending['scope'], policy['levels'])
            job = self._feedback(track, identifier, pending['before'], pending['after'],
                                 pending['scope'], policy['levels'])
            self.pending.pop(track, None)
            self._write_feedback_state(track)
            return job

    def _job_finished(self, job):
        # The native process survives batch changes. Maintenance cannot depend
        # on a future process restart or the disabled cohort-check feature.
        try:
            self._prune_artifacts()
        except Exception as error:
            # Maintenance failure must not suppress publication-feedback delivery.
            self.retention = dict(deferred='maintenance failed', error=f'{type(error).__name__}: {error}')
            with (self.root / 'RETENTION.errors.jsonl').open('a') as stream:
                stream.write(json.dumps(dict(self.retention, at=time.time())) + '\n')
        if job['request'].get('action') == 'cohort':
            # A failed team cohort check reaches no learner; the operator reads
            # cohort/errors.jsonl. The folded request, if any, still runs.
            errors = [job['error']] if job['status'] == 'failed' else []
            try:
                self._flush_cohort()
            except Exception as error:  # noqa: BLE001 - recorded, never raised into the lane
                errors.append(f'{type(error).__name__}: {error}')
            for error in errors:
                self._cohort_error(job['id'], job['request'].get('sequence'), error)
            return
        if job['request'].get('action') != 'feedback':
            return
        try:
            self.flush_feedback(job['track'])
        except Exception as error:  # noqa: BLE001 - recorded beside the policy, never raised into the lane
            path = self.root / 'feedback' / f"{job['track']}.errors.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a') as stream:
                stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(), job=job['id'],
                                             error=f'{type(error).__name__}: {error}')) + '\n')
        try:
            # A cohort check deferred behind correctness readings runs once none remains.
            self._flush_cohort()
        except Exception as error:  # noqa: BLE001 - recorded, never raised into the lane
            self._cohort_error(job['id'], job['request'].get('sequence'), f'{type(error).__name__}: {error}')

    def _prune_artifacts(self):
        from .retention import prune, threshold
        from ..limits import get as get_limit
        if not self.retention_lock.acquire(blocking=False):
            return
        try:
            keep = get_limit('learning.retained_checks')
            hours = get_limit('learning.retained_input_hours')
            before = threshold(self.root, keep)
            # The check window moves with completed checks; the age bound of saved inputs moves with
            # the clock, so an unchanged window is swept again once an hour has passed.
            swept = time.time() - self.retention.get('swept_at', 0) < 3600 or hours <= 0
            if (self.retention and before == self.retention.get('window_threshold')
                    and not self.retention.get('deferred') and swept):
                return
            with self.retained_lock:
                jobs = set(self.retained)
                tools = list(self.retained.values()) + list(self.evidence_refs.values())
                if self.opening is not None:
                    tools.append(self.opening['tools'])
                revisions = {item.overlay.program.revision for item in tools}
            if before is not None or hours > 0:
                revisions.update(repo.effective_snapshot()[1].revision for repo in self.repositories.values())
            self.retention = prune(self.root, keep_checks=keep, input_hours=hours,
                                   pinned_jobs=jobs, pinned_revisions=revisions)
            self.retention['window_threshold'] = before
            self.retention['swept_at'] = time.time()
        finally:
            self.retention_lock.release()

    def _feedback(self, track, identifier, before, after, scope, levels, *, binding=None):
        request = dict(action='feedback',
                       arguments=dict(before=before, after=after, scope=list(scope), levels=list(levels)),
                       sequence=after, revision=self.repositories[track].effective_snapshot(at=after)[1].revision)
        request.update(self.input_binding() if binding is None else binding)
        return self.jobs.submit(track, identifier, 'evaluation', request)

    # ------------------------------------------------------------- team cohort check

    def note_cohort(self, sequence):
        """Ask for a background measurement of the whole cohort at ``sequence`` or newer."""
        if not self.cohort_checks or self.stopped():
            return None
        with self.cohort_lock:
            self.cohort_pending = max(self.cohort_pending or 0, int(sequence))
            return self._flush_cohort()

    def _flush_cohort(self):
        """Queue the folded request once no cohort check runs; a queued one is superseded."""
        from .cohort import TRACK
        with self.cohort_lock:
            if self.cohort_pending is None or self.module is None or self.stopped():
                return None
            active = self.jobs.active(TRACK, 'cohort')
            if any(job['status'] == 'running' for job in active):
                return dict(status='deferred', sequence=self.cohort_pending)
            # A correctness reading blocks its author's next request (DESIGN 20.19);
            # this background check would take the same function slots and CPUs.
            # It waits until no reading is queued or running, and the finished
            # reading flushes it (_job_finished). On 2026-10-31 the candidate side
            # of a 16-label reading took 5 minutes beside a 192-input cohort check.
            readings = [job['id'] for member in self.members
                        for job in self.jobs.active(member, 'feedback')]
            if readings:
                return dict(status='deferred', sequence=self.cohort_pending,
                            waiting_for='correctness readings', jobs=readings)
            sequence, self.cohort_pending = self.cohort_pending, None
            latest = self.cohort.latest()
            if latest is not None and latest['sequence'] >= sequence:
                return dict(status='current', sequence=latest['sequence'])
            identifier = f'{TRACK}-cohort-{sequence}-{uuid.uuid4().hex[:8]}'
            for job in active:
                self.jobs.supersede(TRACK, job['id'], identifier, reason=(
                    'a newer publication folded this team cohort check into one measurement of the newest revision'))
            request = dict(action='cohort', background=True, arguments={}, sequence=sequence,
                           revision=self.repositories[self.main_track].effective_snapshot(at=sequence)[1].revision)
            from ..agent.inputs import _source_digest
            request['input_digest'] = _source_digest(self.module)
            job = self.jobs.submit(TRACK, identifier, 'evaluation', request)
            return dict(status='queued', sequence=sequence, job=job['id'])

    def _measure_cohort(self, request):
        """The whole cohort at one published revision, through the main track's own tools."""
        from .cohort import summarize
        tools = self.tools(self.main_track, request['sequence'])
        outcome = tools.served_opening_check()
        if not outcome:
            self.memory_ledger.refuse_measurement('cohort', request, request.get('input_digest'))
            outcome = tools.opening_check()
        summary = summarize(outcome, sequence=request['sequence'], revision=request['revision'])
        if not summary['total']:
            # A measurement that judged no label is a failed job (errors.jsonl),
            # never a "0 of 0" result for the learners.
            raise RuntimeError('the cohort check judged no label: ' + str(
                outcome.get('error') or outcome.get('refused') or 'no rotation verdict')[:600])
        with self.cohort_lock:
            self._rule_base_authors(summary)
            self.cohort.record(summary)
        return dict(sequence=request['sequence'], revision=request['revision'], summary=summary)

    def _rule_base_authors(self, summary):
        """Name who published since the last clean measurement beside a refused rule base.

        The engine refusing the published rules reads the same for every label
        (DESIGN 20.28); its notice names the members with operations after the
        newest recorded check the engine did not refuse. Nothing is routed
        (DESIGN 20.50).
        """
        refusal = summary.get('rule_base')
        if not refusal:
            return
        latest = self.cohort.latest()
        if latest is None or latest['sequence'] >= summary['sequence']:
            clean = 0 if latest is None else (latest.get('rule_base') or {}).get('since_sequence', 0)
        else:
            clean = (latest.get('rule_base') or {}).get('since_sequence', latest['sequence'])
        repository = self.repositories[self.main_track]
        authors = sorted({entry.track for entry in repository.since(clean)
                          if entry.sequence <= summary['sequence'] and entry.track in self.members})
        refusal.update(authors=authors, since_sequence=clean)

    def evaluator_out_of_memory(self, details):
        """The kernel killed the evaluator process (DESIGN 20.107): the ledger records and reconciles it now."""
        return self.memory_ledger.record_evaluator_kill(details)

    def oom_notice(self, track):
        """Every recorded out-of-memory kill this learner has not been told of, once (DESIGN 20.37)."""
        if track not in self.members:
            raise ValueError('unknown worker')
        return self.memory_ledger.notice(track)

    def cohort_notice(self, track):
        """The newest cohort result this learner has not received, once; None otherwise."""
        if track not in self.members:
            raise ValueError('unknown worker')
        if not self.cohort_checks:
            return None
        with self.cohort_lock:
            return self.cohort.take(track)

    def cohort_current(self, track):
        """The newest cohort result for a learner starting a fresh run (DESIGN 20.43), whether or not it was read."""
        if track not in self.members:
            raise ValueError('unknown worker')
        if not self.cohort_checks:
            return None
        with self.cohort_lock:
            return self.cohort.current(track)


    def close(self, *, wait=True):
        self.stop_event.set()
        self.jobs.close(wait=wait)
        if self.owns_tracks:
            for repository in self.repositories.values():
                repository.release_track()


def serve(config):
    from ..limits import resolve
    profile = config.get('limits_profile')
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError('workspace service requires an explicit limits_profile')
    os.environ['RLCRAFTER_LIMITS_PROFILE'] = profile
    if not resolve()['learning.workspace']:
        raise ValueError('workspace service requires a profile enabling learning.workspace')
    from ..training_isolation import require_training_runtime
    boundary = require_training_runtime()
    validate_config(config, boundary)
    if os.getpid() != 1:
        raise ValueError('start workspace as the training container main command so STOP kills all descendants')
    preflight = toolchain_preflight()
    root = Path(config['root'])
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / 'SERVICE.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    service = Workspace(config)
    tokens = {track: secrets.token_hex(32) for track in service.members}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                identity = self.headers.get('Authorization', '').removeprefix('Bearer ')
                track = next((t for t, token in tokens.items() if secrets.compare_digest(identity, token)), None)
                if track is None:
                    raise ValueError('unbound worker')
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                action = body['action']
                if action == 'context':
                    value = service.context(track)
                elif action == 'submit':
                    value = service.submit(track, body['id'], body['kind'], body.get('arguments', {}))
                elif action == 'result':
                    value = service.jobs.wait(track, body['id'], body.get('wait_seconds', 0))
                elif action == 'jobs':
                    value = service.jobs.list(track, body.get('offset', 0), body.get('limit', 50))
                elif action == 'artifact':
                    value = service.jobs.artifact(track, body['id'], body.get('name', 'result.json'),
                                                  body.get('offset', 0), body.get('length', 32768))
                elif action == 'cancel':
                    job = service.jobs.get(track, body['id'])
                    if job['lane'] != 'command' or job['request']['action'] != 'shell':
                        raise ValueError('only shell jobs can be cancelled independently; STOP cancels the campaign')
                    path = service.jobs.path(body['id'])
                    path.mkdir(exist_ok=True)
                    (path / 'CANCEL').touch()
                    value = {'cancel_requested': True}
                else:
                    raise ValueError('unknown service request')
                status = 200
            except Exception as error:
                status, value = 400, dict(ok=False, error=f'{type(error).__name__}: {error}')
            data = json.dumps(value, default=str).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    server.timeout = .5
    (root / 'SERVICE.json').write_text(json.dumps(dict(url=f'http://127.0.0.1:{server.server_port}',
                                                    tokens=tokens, pid=os.getpid(), preflight=preflight)) + '\n')
    signal.signal(signal.SIGTERM, lambda *_: service.stop_event.set())
    signal.signal(signal.SIGINT, lambda *_: service.stop_event.set())
    try:
        while not service.stopped():
            server.handle_request()
    finally:
        service.close(wait=False)
        server.server_close()
        # serve is the training container's main process. Exiting PID 1 stops
        # every job/descendant, including native calls Python cannot interrupt.
        # Accepted requests are already durable; interrupted mutations are
        # explicitly reconciled on restart, never silently replayed.
        (root / 'STOPPED.json').write_text(json.dumps({'stopped_at': time.time(), 'pid': os.getpid()}) + '\n')
        os._exit(0)


def validate_config(config, boundary):
    if config.get('selection', boundary['selection']) != boundary['selection']:
        raise ValueError('workspace config names a different frozen bundle')
    for key in ('train', 'records'):
        path = Path(config[key]).resolve()
        if not path.is_relative_to('/training') or not path.exists():
            raise ValueError(f'workspace {key} must name admitted training data')
    pool = Path(config['rules']).resolve().parent
    if (not pool.is_relative_to('/state') or Path(config['rules']).resolve() != pool / 'rules'
            or Path(config['root']).resolve() != pool / 'workspace'):
        raise ValueError('workspace state must be confined to the bound pool')
    config['stop_paths'] = validate_stop_paths(config.get('stop_paths'), pool)
    if any(Path(p).exists() for p in config['stop_paths']):
        raise ValueError('campaign stopped; workspace launch refused')
    validate_members(config['members'])
    for member in config['members']:
        binding_path = Path(member['binding']).resolve()
        if not binding_path.is_relative_to(pool):
            raise ValueError('workspace member binding must belong to its pool')
        binding = json.loads(binding_path.read_text())
        if not member.get('agent_id') or binding['agent_id'] != member['agent_id']:
            raise ValueError('workspace member differs from its original worker identity')


def toolchain_preflight():
    """Fail before admission when any required tool is missing or cannot run."""
    import subprocess
    import sys
    from ..toolchain import rustup_run, llvm_bin
    from ..engine.flowlog_interp_backend import _DEFAULT_BINARY
    if getattr(sys, '_is_gil_enabled', lambda: True)():
        raise ValueError('workspace requires the image free-threaded Python')
    checks = {'rustc': rustup_run('rustc', '--version'), 'cargo': rustup_run('cargo', '--version'),
              'flowlog': [str(_DEFAULT_BINARY), '--help'],
              'llvm-objdump': [str(llvm_bin() / 'llvm-objdump'), '--version']}
    results = {}
    for name, command in checks.items():
        done = subprocess.run(command, text=True, capture_output=True, timeout=30)
        if done.returncode:
            raise ValueError(f'{name} preflight failed: {done.stderr}')
        if name == 'flowlog':
            # The engine without a state cache (flowlog-interp ee475b2 and later, DESIGN 20.108):
            # an older CLI, with --cache-dir or the retired --cached flags, is refused by name.
            required = ('--call-cache', '--profile-json', '--memory-limit-mib')
            retired = ('--cache-dir', '--cached')
            if any(flag not in done.stdout for flag in required) or any(flag in done.stdout for flag in retired):
                raise ValueError('FlowLog preflight requires the whole-program engine without a state cache '
                                 '(no --cache-dir); update the image and frozen adapter together')
        results[name] = done.stdout[:2000]
    sysroot = subprocess.check_output(rustup_run('rustc', '--print', 'sysroot'), text=True).strip()
    if not (Path(sysroot) / 'lib/rustlib/src/rust/library/core/src/lib.rs').is_file():
        raise ValueError('toolchain rust-src is missing')
    results['rust-src'] = 'present'
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    args = parser.parse_args()
    serve(json.loads(args.config.read_text()))


if __name__ == '__main__':
    main()
