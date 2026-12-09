"""Durable work requests, independent of any model conversation.

SQLite owns request identity and state transitions. Large results and command
streams are artifacts, never truncated into the journal. Only evaluations are
safe to retry after a crash; an interrupted publication or shell command needs
reconciliation and is never silently executed twice.

Evaluation jobs are aggregation requests, without a whole-evaluation slot cap.
Their individual functions share the bounded queue in pipeline.function_queue.
A request may name an exclusive key: two
requests with the same key never run at once (one correctness comparison per
worker, one shared opening per revision, one team cohort check). A request
marked ``background`` yields function admissions to foreground work.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from .requests import RequestThreads
from ..pipeline.function_queue import current_request, request_scope


class JobError(ValueError):
    pass


# The largest artifact page one read_job_artifact call returns (4 MiB of bytes,
# base64 on the wire).  The artifact itself is retained whole at any size.
_ARTIFACT_PAGE_BYTES = 4 * 1024 * 1024

# What a stop leaves of a running job (DESIGN 20.43): the record says what holds, so no learner asks for a rerun.
INTERRUPTED_EVALUATION = ("service interrupted at a stop: this evaluation has no result and is not rerun; the opening "
                          "measurement at the restart revision stands for every publication before it")
INTERRUPTED_OTHER = "service interrupted at a stop: no result; run it again if it is still needed"


class Jobs:
    def __init__(self, root: Path, execute, *, stopped=lambda: False, on_finish=None,
                 exclusive=None, retained_checks=None, opening_tracks=()):
        self.root = Path(root)
        self.retained_checks = retained_checks   # the artifact retention bound, named when a read is refused
        self.root.mkdir(parents=True, exist_ok=True)
        self.execute, self.stopped = execute, stopped
        # Called with a finished job once its terminal status is durable, while
        # its exclusive key is still held: the workspace queues a worker's deferred
        # correctness comparison from here.  A hook failure is recorded in the
        # job directory and never raised into the request.
        self.on_finish = on_finish
        self.changed = threading.Condition()
        self.closing = False
        # job -> hashable key or None; requests sharing a key run one at a time.
        self.exclusive = exclusive or (lambda job: None)
        # Only semantic dependencies are serialized, never evaluation capacity.
        self._lanes = threading.Condition()
        self._opening_tracks = set(opening_tracks)
        self._opening_jobs = set()
        self._claims: dict[str, tuple[str, object]] = {}
        self.pools = {"evaluation": RequestThreads("evaluation-request"),
                      "command": ThreadPoolExecutor(2, "command"),
                      "publication": ThreadPoolExecutor(1, "publication")}
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, track TEXT NOT NULL, "
                       "lane TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL, "
                       "created REAL NOT NULL, started REAL, finished REAL, error TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS feedback_delivery "
                       "(id TEXT PRIMARY KEY, track TEXT NOT NULL, delivered REAL)")
            db.execute('CREATE TABLE IF NOT EXISTS retention_checks '
                       '(id TEXT PRIMARY KEY, started REAL NOT NULL, finished REAL NOT NULL, revision TEXT)')
            db.execute('CREATE INDEX IF NOT EXISTS retention_check_order ON retention_checks(finished DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS jobs_retention ON jobs(status,finished)')
            # Only unfinished legacy comparisons cross the migration boundary.
            # Completed historical jobs keep their existing delivery history.
            for row in db.execute("SELECT id,track,request FROM jobs WHERE status IN ('queued','running')"):
                if json.loads(row['request']).get('action') == 'feedback':
                    db.execute("INSERT OR IGNORE INTO feedback_delivery(id,track) VALUES (?,?)",
                               (row['id'], row['track']))
            # A stop ends running work. An evaluation (a correctness comparison, a team check) has no result then
            # and is not rerun: the opening measurement at the restart revision stands for every publication before
            # it (worker_09's SOS of 2026-10-22 asked for a rerun no tool offers). A command or a publication is the
            # learner's to run again if still needed.
            now = time.time()
            db.execute("UPDATE jobs SET status='interrupted', finished=?, error=? WHERE status='running' AND lane='evaluation'",
                       (now, INTERRUPTED_EVALUATION))
            db.execute("UPDATE jobs SET status='interrupted', finished=?, error=? WHERE status='running'",
                       (now, INTERRUPTED_OTHER))

    def connect(self):
        db = sqlite3.connect(self.root / "jobs.sqlite", timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def path(self, identifier):
        if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 128
                or identifier.startswith('.')
                or any(not c.isalnum() and c not in '._-' for c in identifier)):
            raise JobError("job id must be 1–128 letters, digits, dots, underscores or hyphens, without a leading dot")
        return self.root / identifier

    def submit(self, track, identifier, lane, request):
        if self.closing or self.stopped():
            raise JobError("campaign stopped; no new work is accepted")
        self.path(identifier)
        if lane not in self.pools:
            raise JobError("unknown execution lane")
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
        with closing(self.connect()) as db, db:
            # Accept an id atomically, including simultaneous reconnects.
            db.execute('BEGIN IMMEDIATE')
            old = db.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone()
            if old:
                accepted = json.loads(old['request'])
                metadata = {'submission_seconds', 'round'}
                if 'input_labels' not in accepted:
                    # Older requests already bound their full input digest.
                    metadata.add('input_labels')
                def identity(value):
                    # Preparation time is accounting, never part of the work
                    # an id names. Keep the first accepted request's timing.
                    return json.dumps({k: v for k, v in value.items() if k not in metadata},
                                      sort_keys=True, separators=(',', ':'))
                if ((old['track'], old['lane']) != (track, lane)
                        or identity(accepted) != identity(request)):
                    raise JobError("job id already identifies a different request")
                result = dict(old)
                result['request'] = json.loads(result['request'])
                return result
            db.execute("INSERT INTO jobs(id,track,lane,request,status,created) VALUES (?,?,?,?,?,?)",
                       (identifier, track, lane, encoded, 'queued', time.time()))
            if request.get('action') == 'feedback':
                db.execute("INSERT INTO feedback_delivery(id,track) VALUES (?,?)", (identifier, track))
        if lane == 'evaluation':
            if request.get('action') == 'opening':
                with self._lanes:
                    if track in self._opening_tracks:
                        self._opening_jobs.add(identifier)
                        self._opening_tracks.discard(track)
            self._dispatch()
        else:
            self.pools[lane].submit(self._run, identifier)
        return self.get(track, identifier)

    def recover(self):
        """Resume accepted but unstarted work; interrupted work stays explicit."""
        with closing(self.connect()) as db:
            rows = db.execute("SELECT id,lane FROM jobs WHERE status='queued' ORDER BY created").fetchall()
        for row in rows:
            if row['lane'] != 'evaluation':
                self.pools[row['lane']].submit(self._run, row['id'])
        self._dispatch()

    # ------------------------------------------------------------ evaluation requests

    def begin_opening(self, tracks):
        """Reserve admissions for the new controllers' opening measurements.

        Running measurements retain immutable inputs. Recovered comparisons
        wait until openings are submitted, then share function admissions.
        """
        with self._lanes:
            self._opening_tracks = set(tracks)
            self._opening_jobs.clear()

    def opening_finished(self, track):
        """An opening attempt ended, including a failure before submission."""
        with self._lanes:
            self._opening_tracks.discard(track)
        self._dispatch()

    def feedback_ready(self, track):
        """Undelivered publication outcomes, including earlier batches."""
        with closing(self.connect()) as db:
            rows = db.execute("SELECT jobs.* FROM jobs JOIN feedback_delivery USING(id) "
                              "WHERE feedback_delivery.track=? AND delivered IS NULL "
                              "AND status IN ('completed','failed','interrupted','superseded') "
                              "ORDER BY finished,id", (track,)).fetchall()
        return [dict(row, request=json.loads(row['request'])) for row in rows]

    def acknowledge_feedback(self, track, identifier):
        """The controller has journaled the complete delivered outcome."""
        with closing(self.connect()) as db, db:
            db.execute("UPDATE feedback_delivery SET delivered=? WHERE id=? AND track=? AND delivered IS NULL",
                       (time.time(), identifier, track))

    def _choose(self):
        """Next independent aggregation request; caller holds ``_lanes``."""
        held = {key for _track, key in self._claims.values() if key is not None}
        candidates = []
        with closing(self.connect()) as db:
            rows = db.execute("SELECT * FROM jobs WHERE lane='evaluation' AND status='queued' "
                              "ORDER BY created,id").fetchall()
        for row in rows:
            if row['id'] in self._claims:
                continue
            if self._opening_tracks and row['id'] not in self._opening_jobs:
                continue
            job = dict(row)
            job['request'] = json.loads(job['request'])
            key = self.exclusive(job)
            if key is not None and key in held:
                continue
            candidates.append(
                (0 if job['request'].get('action') == 'opening' else 1,
                 job['created'], job['id'], job['track'], key))
        return min(candidates) if candidates else None

    def _dispatch(self):
        """Start every independent request; function tasks own resource admission."""
        with self._lanes:
            while not (self.closing or self.stopped()):
                chosen = self._choose()
                if chosen is None:
                    break
                _priority, _at, identifier, track, key = chosen
                self._claims[identifier] = (track, key)
                self.pools['evaluation'].submit(self._run_evaluation, identifier)
            self._lanes.notify_all()

    def _release(self, identifier):
        with self._lanes:
            self._claims.pop(identifier, None)
            if identifier in self._opening_jobs:
                self._opening_jobs.discard(identifier)
        self._dispatch()

    def _run_evaluation(self, identifier):
        try:
            with closing(self.connect()) as db:
                row = db.execute('SELECT track,request FROM jobs WHERE id=?', (identifier,)).fetchone()
            request = json.loads(row['request'])
            priority = 0 if request.get('action') == 'opening' else 2 if request.get('background') else 1
            with request_scope(track=row['track'], request=identifier, priority=priority):
                self._run(identifier)
        finally:
            self._release(identifier)

    @contextmanager
    def evaluation_request(self, track):
        """Give a blocking call its queue identity, without whole-call admission."""
        if self.closing or self.stopped():
            raise JobError('campaign stopped; no new work is accepted')
        if current_request():
            yield
            return
        with request_scope(track=str(track), request='call-' + uuid.uuid4().hex, priority=1):
            yield

    def _run(self, identifier):
        with closing(self.connect()) as db, db:
            if self.closing or self.stopped():
                return
            changed = db.execute("UPDATE jobs SET status='running',started=? WHERE id=? AND status='queued'",
                                 (time.time(), identifier)).rowcount
            if not changed:
                return
            job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone())
        directory = self.path(identifier)
        directory.mkdir(exist_ok=True)
        status, error = 'completed', None
        started = time.monotonic()
        executed = None
        delivery_seconds = 0.0
        full_check = False
        try:
            if self.closing or self.stopped():
                raise JobError('campaign stopped before job execution')
            result = self.execute(job['track'], json.loads(job['request']), directory)
            from .retention import is_check
            full_check = is_check(json.loads(job['request']), result)
            executed = time.monotonic()
            temporary = directory / 'result.tmp'
            with temporary.open('w') as stream:
                stream.write(json.dumps(result, ensure_ascii=True, default=str) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(directory / 'result.json')
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            delivery_seconds = time.monotonic() - executed
        except Exception as failure:
            status, error = 'failed', f'{type(failure).__name__}: {failure}'
        result = None  # including failed writes: maintenance must not retain the report
        finished = time.monotonic()
        if executed is not None:
            delivery_seconds = finished - executed  # Includes failed delivery attempts.
        timing = dict(submission_seconds=float(json.loads(job['request']).get('submission_seconds') or 0),
                      queue_seconds=max(0, job['started'] - job['created']),
                      execution_seconds=(finished if executed is None else executed) - started,
                      result_delivery_seconds=delivery_seconds, seconds=finished - started,
                      status=status)
        try:
            (directory / 'timing.json').write_text(json.dumps(timing) + '\n')
        except OSError:
            pass  # Result-write failures must still reach a terminal job state.
        with closing(self.connect()) as db, db:
            finished_at = time.time()
            db.execute("UPDATE jobs SET status=?,finished=?,error=? WHERE id=?",
                       (status, finished_at, error, identifier))
            if status == 'completed' and full_check:
                db.execute('INSERT OR IGNORE INTO retention_checks VALUES (?,?,?,?)',
                           (identifier, job['started'], finished_at, json.loads(job['request']).get('revision')))
        with self.changed:
            self.changed.notify_all()
        if self.on_finish is not None and not self.closing:
            try:
                self.on_finish(self.get(job['track'], identifier))
            except Exception as failure:  # noqa: BLE001 - the job's own outcome is already durable
                (directory / 'on_finish.error').write_text(f'{type(failure).__name__}: {failure}\n')

    def active(self, track, action=None):
        """Queued or running jobs of one worker, oldest first; ``action`` keeps one request kind."""
        with closing(self.connect()) as db:
            rows = db.execute("SELECT * FROM jobs WHERE track=? AND status IN ('queued','running') "
                              "ORDER BY created,id", (track,)).fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value['request'] = json.loads(value['request'])
            if action is None or value['request'].get('action') == action:
                result.append(value)
        return result

    def supersede(self, track, identifier, by, *, reason=None):
        """Retire a still-queued job in favour of ``by``; a running or finished job is left alone.

        The row stays in the ledger as ``superseded`` naming its replacement, so
        a worker that waits on it is released and told what folded it.
        """
        self.path(identifier)
        reason = reason or ('a newer publication of this worker folded this comparison '
                            'into one measurement against the newest revision')
        with closing(self.connect()) as db, db:
            changed = db.execute(
                "UPDATE jobs SET status='superseded', finished=?, error=? WHERE id=? AND track=? AND status='queued'",
                (time.time(), f'superseded by {by}: {reason}', identifier, track)).rowcount
        with self.changed:
            self.changed.notify_all()
        return bool(changed)

    def get(self, track, identifier):
        self.path(identifier)
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND track=?", (identifier, track)).fetchone()
        if row is None:
            raise JobError('unknown job for this worker')
        value = dict(row)
        value['request'] = json.loads(value['request'])
        return value

    def wait(self, track, identifier, seconds=30):
        end = time.monotonic() + min(max(float(seconds), 0), 50)
        with self.changed:
            while True:
                value = self.get(track, identifier)
                remaining = end - time.monotonic()
                if value['status'] not in ('queued', 'running') or remaining <= 0 or self.stopped():
                    return value
                self.changed.wait(remaining)

    def recent(self, tracks, lane, limit):
        """The newest jobs of some tracks in one lane, newest first."""
        marks = ','.join('?' for _ in tracks)
        with closing(self.connect()) as db:
            rows = db.execute(f'SELECT id,track,lane,status,created,request FROM jobs WHERE track IN ({marks}) '
                              'AND lane=? ORDER BY created DESC LIMIT ?', (*tracks, lane, int(limit))).fetchall()
        found = []
        for row in rows:
            value = dict(row)
            try:
                value['request'] = json.loads(value['request'])
            except (TypeError, ValueError):
                value['request'] = {}
            found.append(value)
        return found

    def list(self, track, offset=0, limit=50):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise JobError('job list needs offset >= 0 and page size 1..200')
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id,lane,status,created,started,finished,error FROM jobs '
                              'WHERE track=? ORDER BY created,id LIMIT ? OFFSET ?', (track, limit, offset)).fetchall()
            total = db.execute('SELECT count(*) FROM jobs WHERE track=?', (track,)).fetchone()[0]
        return dict(jobs=[dict(row) for row in rows], total=total, next_offset=offset+len(rows),
                    eof=offset+len(rows) >= total)

    def artifact(self, track, identifier, name='result.json', offset=0, length=32768):
        from ..rulebase.optimization_evidence import pinned
        with pinned(self.root.parent / 'optimization_inputs'):
            return self._artifact(track, identifier, name, offset, length)

    def _artifact(self, track, identifier, name, offset, length):
        self.get(track, identifier)
        if not self.path(identifier).is_dir():
            # The record stays; the artifacts went with the retention bound (DESIGN 20.112).
            raise JobError(f'{identifier}: artifacts not kept: older than the newest '
                           f'{self.retained_checks} completed checks (limits.yaml learning.retained_checks)')
        # memory.json and memory/<elf>.json: an evaluation's memory samples (DESIGN 20.37).
        named = (name in ('result.json', 'stdout', 'stderr', 'timing.json', 'output.json', 'memory.json')
                 or bool(re.fullmatch(r'(?:syntax|binary)-queries-[0-9]+-[0-9a-f]{32}\.jsonl', str(name)))
                 or bool(re.fullmatch(r'memory/[A-Za-z0-9][A-Za-z0-9._-]*\.json', str(name))))
        if not named or type(offset) is not int or offset < 0:
            raise JobError('invalid artifact or offset: name result.json, stdout, stderr, timing.json, output.json, '
                           'memory.json, memory/<elf>.json or a recorded syntax/binary-queries-*.jsonl file')
        path = self.path(identifier) / name
        with path.open('rb') as stream:
            stream.seek(offset)
            # A page bound only, never a cap on the stored artifact: a complete
            # stdout of a profiling run reads back in as few pages as the
            # conversation can hold (Chang, 2026-10-14: no cut output).
            data = stream.read(min(max(int(length), 1), _ARTIFACT_PAGE_BYTES))
            total = path.stat().st_size
        import base64
        return dict(data_base64=base64.b64encode(data).decode(), offset=offset,
                    next_offset=offset + len(data), bytes=total, eof=offset + len(data) >= total)

    def close(self, *, wait=True):
        self.closing = True
        with self.changed:
            self.changed.notify_all()
        with self._lanes:
            self._lanes.notify_all()
        for pool in self.pools.values():
            pool.shutdown(wait=wait, cancel_futures=True)

    def live(self):
        """A supervisor must exit its process if an uninterruptible job remains."""
        return any(pool.live() if isinstance(pool, RequestThreads) else
                   any(thread.is_alive() for thread in pool._threads) for pool in self.pools.values())
