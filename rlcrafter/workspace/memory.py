"""An out-of-memory kill of the native process, and what it ended (DESIGN 20.37).

On 2026-10-20 at 08:22Z the training container reached its 320 GiB limit and the
kernel killed the native process (``rlcrafter.cli``, returncode -9) while eight
whole-ELF evaluations ran in it. The supervisor read the worker's exit as fatal,
stopped every pool and answered every learner ``stopped``; no learner was told
that memory had run out, and the restart measured the same opening again.
Since then:

- the native round process is the kernel's preferred victim
  (``pipeline.memory.prefer_victim``), so the supervisor that holds the
  learners' mailboxes is not the process killed;
- the worker loop (``codex-sdk/relay_shared.py``) recognizes an out-of-memory
  kill of its round, appends one record to the pool's ``OUT_OF_MEMORY.jsonl``
  (``new_record``) and starts the next attempt of the same round;
- the next workspace reconciles that record (``Ledger``): the evaluations that
  were running end ``failed`` with an ``OutOfMemory`` error naming the time and
  the container's limit, and their last memory samples (``pipeline.memory``) are
  kept with them; the opening and the team cohort check of a revision lost to the
  kill are not measured again at that revision automatically (they reach the
  learner as ``out_of_memory``); every learner is told once, at its next request,
  what ran out, what was lost and which relations held the memory.

A learner's own evaluation call (check, try_emit, try_oracle, ...) is never
refused here: after the notice it is the learner's decision.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from ..pipeline.memory import cgroup_memory, gib, largest_relation, mark_killed, prune_calls, summarize
from .jobs import JobError

RECORDS = 'OUT_OF_MEMORY.jsonl'
SCHEMA = 'rlcrafter.native-out-of-memory.v1'
CALLS = 'calls'   # <workspace>/memory/calls/<track>/<call>: the samples of learners' own evaluation calls
# Measurements that repeat the whole cohort at one revision: the opening of every
# start and the team cohort check (``Workspace._measure_cohort`` runs the opening's
# measurement).
MEASUREMENTS = frozenset({'opening', 'cohort'})


class OutOfMemory(JobError):
    """An evaluation ended by the container's out-of-memory kill, or refused because one was.

    Its job error reads ``OutOfMemory: ...`` wherever the learner reads jobs
    (``workspace_feedback``, ``read_job_artifact``, the opening of a round).
    """


# ------------------------------------------------------------ the records

def new_record(*, round_number, attempt, log, returncode, before, after, action, restarts_in_window, limit, window,
               process='native', pid=None, at=None, epoch=None):
    """One out-of-memory kill, as the worker loop appends it for the native round and the evaluator client
    for its evaluator process (``process``, DESIGN 20.107)."""

    memory = cgroup_memory()
    killed = 'the native round' if process == 'native' else f'the {process} process of the native round'
    record = dict(schema=SCHEMA, id=uuid.uuid4().hex, at=at or datetime.now(timezone.utc).isoformat(),
                  epoch=time.time() if epoch is None else epoch,
                  round=round_number, attempt=attempt, log=str(log), returncode=returncode,
                  oom_kill=dict(before=before, after=after), cgroup=memory, action=action,
                  restarts_in_window=restarts_in_window, restart_limit=dict(restarts=limit, window_seconds=window),
                  process=process,
                  note=(f'the kernel killed {killed} when the container reached its memory limit '
                        f'({gib(memory["memory_max"])}); the evaluations running in it ended with it'))
    if pid is not None:
        record['pid'] = pid
    return record


def process_name(record: dict) -> str:
    """Which process a record says the kernel killed: ``native process`` or ``evaluator process``."""

    return f"{(record or {}).get('process') or 'native'} process"


def lost_to_evaluator(record: dict | None, *, job: str | None = None) -> str:
    """The error of an evaluation whose evaluator process the kernel killed (``OutOfMemory``'s message).

    Worded as the ledger ends a job it found running at a recorded kill, so the
    job reads the same whichever write lands last.
    """

    record = record or {}
    where = f"; its last memory sample is this job's: read_memory(job={job!r})" if job else ''
    return (f"the evaluator process was killed at {record.get('at')} when the container reached its memory "
            f"limit ({gib((record.get('cgroup') or {}).get('memory_max'))}); this evaluation ended with it and is "
            f"not re-run automatically{where}. The out-of-memory notice lists every evaluation that was running "
            "and which relations held the memory.")


def read_records(pool: Path) -> list[dict]:
    path = Path(pool) / RECORDS
    if not path.exists():
        return []
    records = []
    for line in path.read_text().splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('schema') == SCHEMA and value.get('id'):
            records.append(value)
    return records


def append_record(pool: Path, record: dict) -> None:
    path = Path(pool) / RECORDS
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def recent_restarts(pool: Path, window_seconds: float, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return sum(1 for r in read_records(pool) if r.get('action') == 'restarted'
               and float(r.get('epoch') or 0) >= now - float(window_seconds))


# ------------------------------------------------------------ reconciliation

def _summary(job: dict) -> dict:
    request = job['request']
    arguments = request.get('arguments') or {}
    summary = dict(job=job['id'], track=job['track'], action=request.get('action'), sequence=request.get('sequence'),
                   revision=request.get('revision'), input_digest=request.get('input_digest'),
                   started=datetime.fromtimestamp(job['started'], timezone.utc).isoformat() if job.get('started') else None)
    if request.get('action') == 'feedback':
        summary.update(before=arguments.get('before'), after=arguments.get('after'),
                       labels=list(arguments.get('scope') or ()), levels=list(arguments.get('levels') or ()))
    elif request.get('action') == 'helper':
        summary.update(tool=arguments.get('name'))
    return summary


def _quoted(sample: dict) -> dict:
    """What a notice quotes of one sample: all of it but its history (kept in the file)."""

    return {k: v for k, v in sample.items() if k != 'history'}


class Ledger:
    """What the recorded out-of-memory kills ended, for one workspace (``<root>/oom``)."""

    def __init__(self, pool: Path, root: Path, jobs_root: Path):
        self.pool, self.root, self.jobs_root = Path(pool), Path(root), Path(jobs_root)
        self.store = self.root / 'oom'
        self.calls = self.root / 'memory' / CALLS
        self.lock = threading.RLock()

    def call_directory(self, track: str, tool: str) -> Path:
        """Where one learner evaluation call writes its memory samples; a track keeps its newest calls'."""

        prune_calls(self.calls / track)
        return self.calls / track / f'{tool}-{uuid.uuid4().hex[:12]}'

    def call_path(self, track: str, call: str) -> Path | None:
        """One of this track's evaluation calls' sample directories, or None."""

        if not isinstance(call, str) or not call or '/' in call or call.startswith('.'):
            return None
        path = self.calls / track / call
        return path if path.is_dir() else None

    def calls_of(self, track: str) -> list[Path]:
        """This track's evaluation calls with samples, newest first."""

        root = self.calls / track
        if not root.is_dir():
            return []
        return sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)

    def _marker(self, identifier: str) -> Path:
        return self.store / f'{identifier}.json'

    def _write(self, path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + f'.{os.getpid()}.{threading.get_ident()}.tmp')
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + '\n')
        temporary.replace(path)

    def reconciled(self) -> list[dict]:
        if not self.store.exists():
            return []
        found = []
        for path in sorted(self.store.glob('*.json')):
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(value, dict) and isinstance(value.get('record'), dict):
                found.append(value)
        return sorted(found, key=lambda m: m['record'].get('epoch') or 0)

    def reconcile(self) -> list[dict]:
        """Before the job store starts: end what a recorded kill ended, once per record.

        Runs before ``Jobs`` marks running jobs interrupted. The newest record not
        yet reconciled owns the evaluation jobs still marked running and the
        learner calls whose samples still say running (they ran in the process it
        killed); an older unreconciled one owns none. Command and publication jobs
        keep the store's own reconciliation (``interrupted``, never re-run silently).
        """

        with self.lock:
            pending = [r for r in read_records(self.pool) if not self._marker(r['id']).exists()]
            done = []
            for index, record in enumerate(pending):
                newest = index == len(pending) - 1
                lost = self._end_running(record) if newest else []
                calls = self._end_calls(record) if newest else []
                marker = dict(record=record, lost=lost, calls=calls,
                              reconciled_at=datetime.now(timezone.utc).isoformat(), delivered={})
                self._write(self._marker(record['id']), marker)
                done.append(marker)
            return done

    def _end_running(self, record: dict) -> list[dict]:
        database = self.jobs_root / 'jobs.sqlite'
        if not database.exists():
            return []
        limit = gib((record.get('cgroup') or {}).get('memory_max'))
        error = (f"OutOfMemory: the {process_name(record)} was killed at {record.get('at')} when the container "
                 f"reached its memory limit ({limit}); this evaluation ended with it and is not re-run "
                 "automatically. Its last memory sample is this job's: read_memory(job={job})")
        lost = []
        with closing(sqlite3.connect(database, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM jobs WHERE status='running' AND lane='evaluation' ORDER BY started").fetchall()
            for row in rows:
                job = dict(row)
                job['request'] = json.loads(job['request'])
                item = _summary(job)
                samples = mark_killed(self.jobs_root / job['id'], record.get('at'))
                if samples:
                    item['memory'] = [_quoted(sample) for sample in samples]
                lost.append(item)
                db.execute("UPDATE jobs SET status='failed', finished=?, error=? WHERE id=? AND status='running'",
                           (time.time(), error.replace('{job}', repr(job['id'])), job['id']))
        return lost

    def _end_calls(self, record: dict) -> list[dict]:
        if not self.calls.exists():
            return []
        found = []
        for track_root in sorted(p for p in self.calls.iterdir() if p.is_dir()):
            for call in sorted(p for p in track_root.iterdir() if p.is_dir()):
                samples = mark_killed(call, record.get('at'))
                if samples:
                    found.append(dict(track=track_root.name, call=call.name, directory=str(call),
                                      memory=[_quoted(sample) for sample in samples]))
        return found

    def record_evaluator_kill(self, details: dict) -> dict:
        """An out-of-memory kill of the evaluator process (DESIGN 20.107), recorded and reconciled now.

        The evaluator client reports the kill before the calls lost with it fail,
        so the evaluation jobs still running end ``failed`` as ``OutOfMemory``
        with their last samples, the opening or cohort measurement among them is
        not measured again at its revision automatically, and each learner is
        told once -- the worker loop's record of a native kill, written from
        inside the running workspace.  The round and attempt are the supervisor's
        ``ROUND.json``; its ``restarted`` records count toward the one restart
        budget the supervisor reads (``recent_restarts``).
        """

        state: dict = {}
        try:
            state = json.loads((self.pool / 'ROUND.json').read_text())
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        round_number = os.environ.get('RLCRAFTER_PHASE_ROUND', '').strip()
        record = new_record(
            round_number=int(round_number) if round_number.isdigit() else state.get('round'),
            attempt=state.get('attempt'), log=state.get('log') or '', returncode=details.get('returncode'),
            before=details.get('before'), after=details.get('after'), action=details.get('action') or 'failed',
            restarts_in_window=details.get('restarts_in_window'), limit=details.get('limit'),
            window=details.get('window'), process='evaluator', pid=details.get('pid'),
            at=details.get('at'), epoch=details.get('epoch'))
        with self.lock:
            append_record(self.pool, record)
            self.reconcile()
        return record

    # -- the guard

    def lost_measurement(self, revision, input_digest, sequence=None) -> dict | None:
        """The reconciled kill that ended a whole-cohort measurement of this revision and input, or None."""

        for marker in reversed(self.reconciled()):
            for item in marker['lost']:
                if item.get('action') not in MEASUREMENTS:
                    continue
                if input_digest is not None and item.get('input_digest') not in (None, input_digest):
                    continue
                same = (item.get('revision') == revision) if revision is not None else (item.get('sequence') == sequence)
                if same:
                    return dict(record=marker['record'], lost=item)
        return None

    def refuse_measurement(self, action, request, input_digest) -> None:
        """Raise ``OutOfMemory`` when the opening or cohort check of this revision ran out of memory before."""

        found = self.lost_measurement(request.get('revision'), input_digest, request.get('sequence'))
        if found is None:
            return
        record, lost = found['record'], found['lost']
        largest = ''
        for sample in lost.get('memory') or ():
            top = largest_relation(sample)
            if top.get('relation'):
                largest += (f" {sample['evaluation'].get('elf')} held most in {top['relation']} "
                            f"({top['rows']} rows, {gib(top.get('bytes', top.get('estimated_bytes')))}) at "
                            f"{(sample.get('stage') or {}).get('label', 'its preparation')}.")
        raise OutOfMemory(
            f"the {lost['action']} measurement of revision {request.get('revision')} (sequence {request.get('sequence')}) "
            f"was running when the {process_name(record)} ran out of memory at {record.get('at')} (container limit "
            f"{gib((record.get('cgroup') or {}).get('memory_max'))}); the {action} of the same revision and input is not "
            f"measured again automatically.{largest} The out-of-memory notice lists every relation of every evaluation "
            "that was running. Publish a change, or measure deliberately (check, or try_emit with fewer labels or levels).")

    # -- the notice

    def settle(self, track: str) -> None:
        """A new run starts clean (DESIGN 20.48): every kill recorded before it counts as told."""

        with self.lock:
            for marker in self.reconciled():
                if track not in (marker.get('delivered') or {}):
                    marker.setdefault('delivered', {})[track] = datetime.now(timezone.utc).isoformat()
                    self._write(self._marker(marker['record']['id']), marker)

    def notice(self, track: str) -> dict | None:
        """Every reconciled kill this learner has not been told of, once; None otherwise."""

        with self.lock:
            owed = [m for m in self.reconciled() if track not in (m.get('delivered') or {})]
            if not owed:
                return None
            kills = []
            for marker in owed:
                record = marker['record']
                memory = record.get('cgroup') or {}
                lost = [dict(item, yours=item.get('track') == track) for item in marker['lost']]
                calls = [dict(item, yours=item.get('track') == track) for item in marker.get('calls') or ()]
                held = []
                for item in [*lost, *calls]:
                    for sample in item.get('memory') or ():
                        read = summarize(sample) or {}
                        top = largest_relation(sample)
                        held.append(dict(evaluation=item.get('job') or item.get('call'), elf=sample['evaluation'].get('elf'),
                                         stage=(sample.get('stage') or {}).get('label'), sampled_at=sample.get('at'),
                                         held=read.get('held'), facts=read.get('facts'), largest=read.get('largest'),
                                         largest_relation=top.get('relation'), largest_rows=top.get('rows'),
                                         largest_was_being_derived=bool(top.get('evaluating')),
                                         process=read.get('process'), grew_most=sample.get('grew_most'),
                                         read_memory=read.get('read_memory')))
                killed = process_name(record)
                if record.get('action') != 'restarted':
                    followed = 'not restarted: too many out-of-memory kills in a short time; the team stops'
                elif killed == 'evaluator process':
                    followed = 'restarted: a new evaluator process serves the same round; the learners\' runs continue'
                else:
                    followed = 'restarted: the same round continues as its next attempt'
                kills.append(dict(
                    at=record.get('at'), round=record.get('round'), attempt=record.get('attempt'),
                    container_memory_limit=gib(memory.get('memory_max')), container_memory_peak=gib(memory.get('memory_peak')),
                    process=killed, native_process=followed,
                    where_the_memory_was=held, lost_evaluations=lost, your_calls_and_peers_calls=calls))
                marker.setdefault('delivered', {})[track] = datetime.now(timezone.utc).isoformat()
                self._write(self._marker(record['id']), marker)
            ended = sorted({kill['process'] for kill in kills})
            return dict(
                out_of_memory=kills,
                reading=('Each lost evaluation and call carries the last memory sample its evaluation wrote before the '
                         'kill (memory: one per ELF): the stage it was in, every relation of its knowledge with its rows, '
                         'measured bytes, bytes per row by part and growth since the previous sample, the substep that '
                         'produces it, what the whole process held beside it (the other evaluations, the retained '
                         'knowledge graphs, the rest unaccounted), and the hottest rules where the engine ranks them. '
                         'read_memory reads any of them by job or call and ELF.'),
                not_re_run=('No evaluation listed here is run again automatically: the opening and the team cohort check of '
                            'the same revision reach you as out_of_memory, and a lost correctness reading stays failed. Your '
                            'own check, try_emit or try_oracle runs when you ask for it.'),
                your_last_call=('A tool call of yours that was still running at the kill never completed and its result '
                                'never reached you. Decide whether to issue it again.'),
                note=(f'The kernel ended the {" and the ".join(ended)} because the container reached its memory limit '
                      'with these evaluations running together. It is a cost statement about the evaluations, not a '
                      'refusal of an input: the relations above held the memory. Fix the rules that make them grow, and '
                      'measure smaller scopes (fewer labels or levels) to confirm.'))
