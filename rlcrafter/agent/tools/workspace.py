"""File, shell and workspace work in our existing learner protocol, blocking.

Every learner call returns its complete result: a worker waits for its own
shell command, export and publication exactly as it waits for check or
try_emit, and its first turn and every turn after a publication wait for the
measurement (Chang, 2026-10-15: "change it back to blocking style, agent wait
for evaluation").  The durable job ledger stays underneath for idempotent
request ids, restart reconciliation and pageable artifacts; while one worker
waits, the peer's conversation proceeds.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import time
import uuid

from ...limits import get as get_limit
from ...workspace.jobs import JobError


def _epoch(tools):
    """The run's start, in epoch seconds, or None outside a clean run (DESIGN 20.48)."""
    started = getattr(tools, 'run_started', None)
    return float(started['epoch']) if started else None


def _of_run(tools, created):
    """Whether something created at ``created`` belongs to the tools' current run."""
    epoch = _epoch(tools)
    if epoch is None:
        return True
    try:
        return float(created) >= epoch
    except (TypeError, ValueError):
        return False


WORKSPACE_TOOLS = frozenset({'workspace_context', 'run_command', 'export_workspace',
    'publish_workspace', 'read_job_artifact', 'read_memory', 'feedback_policy', 'read_optimization_inputs',
    'export_optimization_input', 'replay_optimization_input'})
EVALUATION_TOOLS = frozenset({'check', 'check_regression', 'try_emit', 'try_oracle', 'get_readability_score',
    'compile_rust', 'compile_in_context', 'check_fragment', 'inspect_pipeline'})
_FINISHED = ('completed', 'failed', 'interrupted', 'superseded')


def _listed(entries):
    return [dict(key=key, **{k: entry.get(k) for k in ('elf', 'run', 'state', 'stopped_by', 'held', 'facts',
                                                         'peak_bytes', 'largest_relation', 'at', 'side', 'sequence')
                             if entry.get(k) is not None})
            for key, entry in sorted(entries.items(), key=lambda item: (item[1].get('run') or 0, item[0]))]


def job_view(job):
    """Do not echo entire accepted source files back into every model turn."""
    return {**{k: v for k, v in job.items() if k != 'request'},
            **{k: job['request'][k] for k in ('action', 'sequence', 'revision')}}


class WorkspaceTools:
    def _workspace(self):
        service = getattr(self, 'workspace', None)
        if service is None:
            raise ValueError('workspace tools require the authorized two-worker workspace profile')
        return service

    @contextmanager
    def workspace_wait(self):
        """An I/O or evaluation wait must not hold the peer's conversation gate."""
        gate = getattr(self, 'team_gate', None)
        with gate.model_wait() if gate is not None else nullcontext():
            yield

    def workspace_context(self):
        context = self._workspace().context(self.repository.track)
        # Keep the overview on the same immutable revision as the workspace view.
        snapshot = self.repository.effective_snapshot(at=context['sequence'])
        return {**context, 'rulebase_overview': self.rulebase_overview(snapshot=snapshot)}

    def _await(self, job):
        """Wait for one of this worker's jobs to finish, yielding the peer's gate meanwhile."""
        service = self._workspace()
        with self.workspace_wait():
            while job['status'] not in _FINISHED:
                if service.stopped():
                    raise JobError('campaign stopped while this call waited for its result')
                job = service.jobs.wait(self.repository.track, job['id'], 50)
        return job

    def _returned(self, job):
        """A job whose result this call returns is never repeated as a boundary notice."""
        delivered = getattr(self, 'workspace_delivered', None)
        if delivered is None:
            delivered = self.workspace_delivered = set()
        delivered.add(job['id'])
        return job

    def _finished(self, job):
        """A finished job as the call's result: whole up to the reading bound, else its artifact."""
        service = self._workspace()
        result = {'job': job_view(job)}
        timing = service.jobs.path(job['id']) / 'timing.json'
        if timing.exists():
            result['timing'] = json.loads(timing.read_text())
        if job['status'] == 'completed':
            path = service.jobs.path(job['id']) / 'result.json'
            # Delivered whole up to the reading bound of the conversation;
            # larger results page through read_job_artifact.  Neither is a cap
            # on the computation or the saved output.
            if path.stat().st_size <= get_limit('feedback.read_chars'):
                result['result'] = json.loads(path.read_text())
            else:
                result['artifact'] = dict(id=job['id'], name='result.json', bytes=path.stat().st_size,
                                          read_with='read_job_artifact')
        else:
            result['error'] = job.get('error')
            if job['status'] in ('failed', 'interrupted'):
                # The call itself failed (a refused publication, a broken
                # export): say so where the caller looks first.
                result['ok'] = False
        return result

    def _command_result(self, job):
        """What the command did, nothing about the job that ran it (Chang, 2026-11-01).

        The exit code, its seconds, and the output whole up to the reading
        bound (beyond it, the stream's artifact to page); no job record,
        timestamps or timings, which took a seventh of every shell result.
        A command that did not finish says how it ended; a call that failed
        says why.
        """
        folder = self._workspace().jobs.path(job['id'])
        result = {}
        if job['status'] == 'completed':
            done = json.loads((folder / 'result.json').read_text())
            result['returncode'] = done.get('returncode')
            if done.get('status') not in (None, 'finished'):
                result['ended'] = done['status']
            result['seconds'] = round(float(done.get('seconds') or 0), 2)
        else:
            result.update(ok=False, status=job['status'], error=job.get('error'))
        bound = get_limit('feedback.read_chars')
        for stream in ('stdout', 'stderr'):
            path = folder / stream
            size = path.stat().st_size if path.exists() else 0
            if 0 < size <= bound:
                result[stream] = path.read_bytes().decode('utf-8', errors='replace')
            elif size:
                result[stream] = dict(id=job['id'], name=stream, bytes=size, read_with='read_job_artifact')
        return result

    def _run_work(self, action, arguments, identifier=None):
        service = self._workspace()
        started = time.monotonic()
        # Submission freezes workspace files and materializes its historical
        # base. It can be much slower than execution and must yield too.
        with self.workspace_wait():
            job = service.submit(self.repository.track, identifier or uuid.uuid4().hex, action, arguments)
            submitted = time.monotonic()
            job = self._await(job)
            ready = time.monotonic()
        acquired = time.monotonic()
        if action == 'shell':
            return self._command_result(self._returned(job))
        result = self._finished(self._returned(job))
        result.setdefault('timing', {}).update(submission_seconds=submitted - started,
            gate_reacquire_seconds=acquired - ready, call_seconds=time.monotonic() - started)
        return result

    def run_command(self, command: str, seconds: float = 0, id: str | None = None):
        return self._run_work('shell', dict(command=command, seconds=seconds), id)

    def export_workspace(self, directory: str, id: str | None = None):
        return self._run_work('export', dict(directory=directory), id)

    def read_optimization_inputs(self, offset: int = 0, limit: int = 20):
        from ...rulebase.optimization_evidence import listing
        service = self._workspace()
        track = self.repository.track
        # A run starts clean (DESIGN 20.48): the inputs of the published revision it works on, and its own.
        revision = service.repositories[track].effective_snapshot()[1].revision
        epoch = _epoch(self)
        keep = None if epoch is None else (lambda receipt, mtime: receipt.get('revision') == revision or mtime >= epoch)
        with self.workspace_wait():
            return listing(service.optimization_root(track), offset, limit, keep=keep)

    def export_optimization_input(self, input_id: str, directory: str, id: str | None = None):
        return self._run_work('optimization_export', dict(input_id=input_id, directory=directory), id)

    def replay_optimization_input(self, input_id: str, source: str | None = None,
                                  profile: bool = False, id: str | None = None):
        return self._run_work('optimization_replay', dict(input_id=input_id, source=source, profile=profile), id)

    def publish_workspace(self, directory: str, sequence: int, labels: list | None = None,
                          dry_run: bool = False, id: str | None = None):
        if labels is not None and (not isinstance(labels, list) or any(type(label) is not str for label in labels)):
            raise ValueError('labels must be a list of label names, for example ["humaneval_8/o1"]')
        if type(dry_run) is not bool:
            raise ValueError('dry_run must be true or false')
        arguments = dict(directory=directory, sequence=sequence)
        if labels:
            arguments['labels'] = labels
        if dry_run:
            arguments['dry_run'] = True
        return self._run_work('publish', arguments, id)

    def workspace_opening(self, identifier):
        """The round's opening measurement, waited for before the learner's first turn.

        Runs in an evaluation lane like any check; the peer's opening of the
        same revision is the same measurement, served once (``Workspace``).
        """
        service = self._workspace()
        try:
            with self.workspace_wait():
                job = self._await(service.submit(self.repository.track, identifier, 'opening', {}))
                if job['status'] == 'completed':
                    self._adopt_workspace_result(job)
        finally:
            service.jobs.opening_finished(self.repository.track)
        self._returned(job)
        if job['status'] != 'completed':
            error = str(job.get('error') or '')
            if error.startswith('OutOfMemory:'):
                # Refused, or ended by a kill, for memory (DESIGN 20.37): said by name.
                from ...workspace.memory import OutOfMemory
                raise OutOfMemory(error.removeprefix('OutOfMemory:').strip() + f" (job {job['id']})")
            raise JobError(f"the opening measurement is {job['status']}: {job.get('error')}")
        receipt = json.loads((service.jobs.path(job['id']) / 'result.json').read_text())
        return {**receipt['result'],
                **({'reused_shared_opening': True} if receipt.get('reused_shared_opening') else {})}

    def _adopt_workspace_result(self, job):
        """Point the evidence tools at a completed evaluation no older than the one they read.

        A correctness reading measures its publication's own sequence. Adopting
        only a job at the current head left the tools on the run's opening graph
        whenever a peer published during the reading, which with seven lanes and
        30-45 minute readings was nearly every time: on 2026-10-22 worker_01's
        new relations read as unknown after its publication's reading, and
        worker_03 measured the whole cohort again to see its own. The tools
        never move to a graph older than the one they read; the answers say when
        the base has moved past it (``graph_sequence``).
        """
        service = self._workspace()
        if job['status'] != 'completed':
            return
        sequence = job['request']['sequence']
        current = getattr(self, 'evaluation', None)
        if current is not None and current.sequence > sequence:
            return
        with service.retained_lock:
            retained = service.retained.get(job['id'])
        if retained is not None:
            # A reading measures its scope; adopted as the whole draw it would
            # charge the base with every function outside it (Evaluation.scope).
            scope = getattr(getattr(retained, 'evaluation', None), 'scope', ()) or ()
            self._remember(retained.emission, tool='background_evaluation', sequence=sequence,
                           draw=retained.last_draw, error=retained.last_error, scope=scope,
                           program=retained.overlay.program, recorded_changes=retained.measurement_changes)
            self.issues = retained.issues

    def read_job_artifact(self, id: str, name: str = 'result.json', offset: int = 0, length: int = 32768):
        service = self._workspace()
        job = service.jobs.get(self.repository.track, id)
        if not _of_run(self, job.get('created')):
            raise JobError(f'{id} is a job of an earlier run; a run starts clean and reads its own jobs')
        return service.jobs.artifact(self.repository.track, id, name, offset, length)

    def read_memory(self, job: str | None = None, elf: str | None = None, relation: str | None = None,
                    offset: int = 0, limit: int | None = None):
        """What an evaluation held in memory, measured, relation by relation (DESIGN 20.37)."""
        from ...pipeline import memory
        service = self._workspace()
        track = self.repository.track
        if type(offset) is not int or offset < 0 or (limit is not None and (type(limit) is not int or not 1 <= limit <= 200)):
            raise ValueError('read_memory needs offset >= 0 and limit 1..200')
        if job is None:
            return self._memory_listing(service, track, limit or 10)
        directory = self._memory_directory(service, track, job)
        entries = memory.read_index(directory).get('evaluations') or {}
        if not entries:
            raise ValueError(f'{job} kept no memory samples: it evaluated no ELF program')
        if elf is None:
            return dict(job=job, evaluations=[dict(entry, key=key) for key, entry in sorted(
                entries.items(), key=lambda item: (item[1].get('run') or 0, item[0]))],
                note='Each evaluation is one function program of one run of this job or call: a comparison measures '
                     'its base (run 1) and its candidate (run 2). Pass elf= its key or its ELF for its relations.')
        key = elf if elf in entries else None
        if key is None:
            matching = sorted((entry.get('run') or 0, name) for name, entry in entries.items() if entry.get('elf') == elf)
            if not matching:
                raise ValueError(f'{job} holds no evaluation of {elf!r}; its evaluations are '
                                 + ', '.join(f"{name} ({entry.get('elf')})" for name, entry in sorted(entries.items())))
            key = matching[-1][1]
        sample = memory.read_sample(directory, key)
        if sample is None:
            raise ValueError(f'the memory sample {key} of {job} is unreadable')
        # flowlog_report: what the FlowLog run a memory limit ended held, and where (DESIGN 20.64).
        header = {k: sample.get(k) for k in ('schema', 'at', 'reason', 'state', 'stopped_by', 'seconds', 'stage',
                                             'knowledge', 'process', 'container', 'peak', 'grew_most', 'growth',
                                             'measured', 'error', 'unread', 'flowlog_report', 'flowlog_runs',
                                             'flowlog_runs_note') if sample.get(k) is not None}
        header.update(job=job, key=key, evaluation={k: v for k, v in (sample.get('evaluation') or {}).items()
                                                    if k != 'labels'},
                      labels=len((sample.get('evaluation') or {}).get('labels') or ()))
        others = [name for name, entry in entries.items() if entry.get('elf') == (sample.get('evaluation') or {}).get('elf')
                  and name != key]
        if others:
            header['other_runs'] = sorted(others)
        working = sample.get('evaluating') or {}
        rows = list(sample.get('relations') or ())
        owners = getattr(service, 'owners', None) or {}
        if relation is not None:
            found = [dict(row, evaluating=True) for row in working.get('relations') or () if row.get('relation') == relation]
            found += [row for row in rows if row.get('relation') == relation]
            if not found:
                raise ValueError(f'{key} of {job} holds no relation {relation!r}')
            for row in found:
                if owners.get(row.get('producer')):
                    row['lane'] = owners[row['producer']]
            return dict(header, relation=found)
        page = rows[offset:offset + (limit or 40)]
        for row in page:
            if owners.get(row.get('producer')):
                row['lane'] = owners[row['producer']]
        return dict(header, relations=page, offset=offset, next_offset=offset + len(page), total_relations=len(rows),
                    eof=offset + len(page) >= len(rows),
                    **({'evaluating': working} if working else {}),
                    **({'hottest_rules': sample['hottest_rules']} if sample.get('hottest_rules') else {}),
                    **({'cross_joins': sample['cross_joins']} if sample.get('cross_joins') else {}),
                    history=list(sample.get('history') or ())[-12:])

    def _memory_directory(self, service, track, job):
        if not isinstance(job, str) or not job:
            raise ValueError('job names a job or an evaluation call id')
        from ...workspace.cohort import TRACK
        for owner in (track, TRACK):
            try:
                found = service.jobs.get(owner, job)
            except JobError:
                continue
            if not _of_run(self, found.get('created')) and not (owner == TRACK and job == self._current_team_job(service)):
                raise ValueError(f'{job} belongs to an earlier run; a run starts clean (read_memory without job lists '
                                 'this run\'s evaluations and the current team check)')
            return service.jobs.path(job)
        call = service.memory_ledger.call_path(track, job)
        if call is not None:
            return call
        # A peer track's job or call is a measurement too, such as the shared opening a peer's job computed
        # (Chang, 2026-10-25: "allow read_memory to other track worker's job"). Nothing from before the
        # oldest open run of the team began: a run starts clean (DESIGN 20.48).
        starts = [float(start['epoch']) for start in (getattr(service, 'run_start', None) or {}).values()
                  if (start or {}).get('epoch') is not None]
        since = min(starts) if starts else _epoch(self)
        for owner in sorted(set(service.members) - {track}):
            try:
                created = service.jobs.get(owner, job).get('created')
                directory = service.jobs.path(job)
            except JobError:
                directory = service.memory_ledger.call_path(owner, job)
                created = directory.stat().st_mtime if directory is not None else None
            if directory is None:
                continue
            if since is not None and float(created or 0) < since:
                raise ValueError(f'{job} of {owner} is from before the team\'s open runs began; a run starts clean')
            return directory
        raise ValueError(f'{job} is no job or evaluation call of any track in the open runs, nor the team cohort '
                         'check; read_memory without job lists yours and the current team check')

    def _memory_listing(self, service, track, limit):
        from ...pipeline import memory
        from ...workspace.cohort import TRACK
        found = []
        current = self._current_team_job(service)
        for job in service.jobs.recent((track, TRACK), 'evaluation', 4 * limit):
            if not _of_run(self, job.get('created')) and job['id'] != current:
                continue   # an earlier run's evaluation: a run starts clean (DESIGN 20.48)
            entries = memory.read_index(service.jobs.path(job['id'])).get('evaluations') or {}
            if entries:
                found.append((job['created'], dict(job=job['id'], kind=(job['request'] or {}).get('action'),
                                                   status=job['status'], evaluations=_listed(entries))))
        for call in service.memory_ledger.calls_of(track)[:4 * limit]:
            if not _of_run(self, call.stat().st_mtime):
                continue
            entries = memory.read_index(call).get('evaluations') or {}
            if entries:
                found.append((call.stat().st_mtime, dict(job=call.name, kind=call.name.rsplit('-', 1)[0],
                                                         status='call', evaluations=_listed(entries))))
        found.sort(key=lambda item: -item[0])
        return dict(evaluations=[item for _, item in found[:limit]],
                    note='This run\'s evaluation jobs and calls and the current team cohort check, newest first, each '
                         'with every ELF it evaluated: held is what its knowledge held when it ended (or when it '
                         'was killed), peak_bytes its most. read_memory(job=..., elf=...) reads its relations.')

    def _current_team_job(self, service):
        """The team cohort check whose result is the current measurement, or None."""
        from ...workspace.cohort import TRACK
        latest = service.cohort.latest() if getattr(service, 'cohort', None) is not None else None
        if not latest:
            return None
        for job in service.jobs.recent((TRACK,), 'evaluation', 20):
            if job['status'] == 'completed' and (job.get('request') or {}).get('sequence') == latest.get('sequence'):
                return job['id']
        return None

    def feedback_policy(self, automatic: object = None, levels: object = None):
        """Read or set how automatic correctness treats this track's publications."""
        service = self._workspace()
        track = self.repository.track
        note = ('Automatic correctness compares the published revisions before and after your writes on '
                'visible TRAIN input; your next turn starts once it has run, with its reading. Several '
                'publications in one response are one comparison against the newest revision. '
                'When required=true, campaign policy keeps comparisons enabled at every presented '
                'optimization level, including after restart; workers cannot disable or narrow them. '
                'Otherwise automatic=false disables it for this track, levels=[...] restricts it to those '
                'optimization levels and [] restores every presented level. check measures on request at any time. '
                'Publication is never acceptance.')
        if automatic is None and levels is None:
            return dict(feedback_policy=service.feedback_policy(track), pending_feedback=service.pending_feedback(track),
                        presented_levels=list(service.levels()),
                        active_correctness_jobs=[dict(id=job['id'], status=job['status'],
                                                      base_sequence=job['request']['arguments']['before'],
                                                      candidate_sequence=job['request']['arguments']['after'])
                                                 for job in service.jobs.active(track, 'feedback')],
                        note=note)
        if automatic is not None and type(automatic) is not bool:
            raise ValueError('automatic must be true or false')
        if levels is not None and (not isinstance(levels, list) or any(type(level) is not str for level in levels)):
            raise ValueError('levels must be a list of optimization level names, for example ["o2", "o3"]')
        changed = service.set_feedback_policy(track, automatic=automatic, levels=levels,
                                              sequence=self.repository.sequence())
        result = dict(feedback_policy=changed['policy'], presented_levels=list(service.levels()), note=note)
        if changed.get('dropped_pending') is not None:
            result['dropped_pending'] = dict(changed['dropped_pending'],
                                             note='This folded range was waiting for a running comparison; it is '
                                                  'not measured now that automatic correctness is off.')
        return result

    def workspace_oom(self):
        """The native side's out-of-memory kills this worker has not been told of (DESIGN 20.37); never waits."""
        service = self._workspace()
        notice = getattr(service, 'oom_notice', None)
        return notice(self.repository.track) if callable(notice) else None

    def workspace_cohort(self):
        """The newest team cohort check this worker has not read (DESIGN 20.25); never waits."""
        service = self._workspace()
        return service.cohort_notice(self.repository.track) if getattr(service, 'cohort_checks', False) else None

    def workspace_cohort_current(self):
        """The newest team cohort check, for a fresh run's start (DESIGN 20.43); never waits."""
        service = self._workspace()
        return service.cohort_current(self.repository.track) if getattr(service, 'cohort_checks', False) else None

    def workspace_feedback(self):
        """This worker's correctness readings, waited for at the response boundary.

        A publication queues its comparison in an evaluation lane; the
        controller's next model request waits until every comparison of this
        worker's current batch has run, then delivers the readings themselves.
        At a batch boundary a resident service keeps the comparison running;
        its completed outcome is delivered durably as historical feedback.
        """
        service = self._workspace()
        track = self.repository.track
        reports = []
        pending = self._feedback_job
        if pending is not None and not pending.get('error'):
            # A checkpoint from before the workspace owned comparisons: hand its
            # saved range to the service once, under the same folding rules.
            with self.workspace_wait():
                service.note_publication(track, f'{track}-restored-{pending["id"]}',
                                         pending['before'], pending['after'], pending['scope'])
            self._feedback_job = self._feedback_programs = None
        digest = getattr(self, '_source_digest', None)
        while True:
            with self.workspace_wait():
                service.flush_feedback(track)
            active = [job for job in service.jobs.active(track, 'feedback')
                      if job['request'].get('input_digest') == digest and _of_run(self, job.get('created'))]
            if not active:
                break
            cursor = self.examples
            episode = self.batch_episode()
            goal = (self.team_shared or {}).get('batch_goal')
            boundary = cursor is not None and (cursor.timed_out or cursor.tools_spent or
                        (episode and goal and goal['goal']['batch'] == episode['batch']))
            if boundary and getattr(service, 'survives_batches', False):
                break
            with self.workspace_wait():
                if service.stopped():
                    raise JobError('campaign stopped while waiting for publication feedback')
                service.jobs.wait(track, active[0]['id'], 1)
        delivered = getattr(self, 'workspace_delivered', None)
        if delivered is None:
            delivered = self.workspace_delivered = set()
        for job in service.jobs.feedback_ready(track):
            historical = (not _of_run(self, job.get('created')) or
                          job['request'].get('input_digest') != digest)
            context = dict(job=job['id'], action='feedback', historical=historical,
                           input_digest=job['request'].get('input_digest'),
                           input_labels=job['request'].get('input_labels'),
                           round=job['request'].get('round'))
            if not historical:
                with self.workspace_wait():
                    self._adopt_workspace_result(job)
            readings = []
            if job['status'] == 'completed':
                receipt = json.loads((service.jobs.path(job['id']) / 'result.json').read_text())
                readings = receipt.get('result', {}).get('feedback', ())
            if readings:
                reports.extend(dict(reading, **context) for reading in readings)
            else:
                reports.append(dict(context, status=job['status'], sequence=job['request']['sequence'],
                                    revision=job['request']['revision'], error=job['error'],
                                    arguments=job['request']['arguments']))
        offset = 0
        while True:
            page = service.jobs.list(track, offset, 200)
            for entry in page['jobs']:
                if entry['status'] not in _FINISHED or entry['id'] in delivered:
                    continue
                if not _of_run(self, entry.get('created')):
                    continue   # a job of an earlier run: a run starts clean (DESIGN 20.48)
                job = service.jobs.get(track, entry['id'])
                if job['request']['action'] == 'feedback':
                    continue  # delivered from the durable cross-batch outbox above
                delivered.add(job['id'])
                if digest and job['request'].get('input_digest') not in (None, digest):
                    # A job of an earlier input is history of that input, never a
                    # reading of this one (the receipt flood, DESIGN 20.28).
                    continue
                with self.workspace_wait():
                    self._adopt_workspace_result(job)
                reports.append(dict(job=job['id'], status=job['status'], action=job['request']['action'],
                                    sequence=job['request']['sequence'], revision=job['request']['revision'],
                                    error=job['error']))
            if page['eof']:
                break
            offset = page['next_offset']
        return reports
