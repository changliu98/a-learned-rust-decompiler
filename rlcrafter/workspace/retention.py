"""Artifact retention: job artifacts by completed checks, saved optimizer inputs by age.

The job ledger, observations, learned state and publication history are never
removed. Only expired job artifacts and saved imperative/optimizer inputs are
eligible. Current readers, running jobs, unread feedback and resident evidence
pin what they still need. Each resource has one bound: job artifacts stay for
the newest learning.retained_checks completed checks, saved inputs for
learning.retained_input_hours hours (Chang, 2026-11-17, DESIGN 20.212: the
check window never filled under publication feedback and the inputs reached
949 GiB).
"""
from __future__ import annotations

from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time

ACTIVE = ('queued', 'running')


def is_check(request, result):
    """Count actual whole-input measurements, once, after durable delivery.

    Opening aliases and a check served from a saved measurement did no new
    evaluation. Failed jobs and narrow publication comparisons never advance
    the retention window.
    """
    action = request.get('action')
    if not (action in ('opening', 'cohort') or
            (action == 'helper' and request.get('arguments', {}).get('name') == 'check')):
        return False
    if not isinstance(result, dict):
        return False
    if action != 'cohort' and 'draw' not in (result.get('result') or {}):
        return False  # refusal/control response, not an evaluation
    return not (result.get('reused_shared_opening') or (result.get('measurement_reuse') or {}).get('served')
                or (result.get('result') or {}).get('served_from'))


def _connect(path):
    return sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True, timeout=30)


def window(root, keep_checks):
    """Newest completed checks; no historical job/report scan to reconstruct them.

    Older state has no completion index. It accumulates the existing configured
    window after upgrade before any of its old artifacts become eligible.
    """
    database = Path(root) / 'jobs' / 'jobs.sqlite'
    if keep_checks < 1 or not database.is_file():
        return []
    with closing(_connect(database)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_checks'").fetchone():
            return []
        return db.execute('SELECT id,started,finished,revision FROM retention_checks '
                          'ORDER BY finished DESC LIMIT ?', (keep_checks,)).fetchall()


def threshold(root, keep_checks):
    checks = window(root, keep_checks)
    return min(row[1] for row in checks) if keep_checks > 0 and len(checks) >= keep_checks else None


def _measure(path):
    files = size = 0
    for base, _, names in os.walk(path):
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return files, size


def _pinning_jobs(root):
    """Queued or running jobs and feedback awaiting delivery; none before the ledger exists."""
    database = Path(root) / 'jobs' / 'jobs.sqlite'
    if not database.is_file():
        return []
    with closing(_connect(database)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'jobs' not in tables:
            return []
        undelivered = (' OR id IN (SELECT id FROM feedback_delivery WHERE delivered IS NULL)'
                       if 'feedback_delivery' in tables else '')
        return db.execute("SELECT id,created,request FROM jobs WHERE status IN ('queued','running')"
                          + undelivered).fetchall()


def prune(root, *, keep_checks, input_hours, pinned_jobs=(), pinned_revisions=(), dry_run=False):
    """Plan or remove expired artifacts at a completed-job boundary, without waiting on readers."""
    root = Path(root)
    started = time.monotonic()
    checks = window(root, keep_checks)
    before = min(row[1] for row in checks) if keep_checks > 0 and len(checks) >= keep_checks else None
    # Saved inputs expire by the clock, whether or not the check window has filled.
    cutoff = time.time() - input_hours * 3600 if input_hours > 0 else None
    summary = dict(keep_checks=keep_checks, completed_checks=len(checks), threshold=before,
                   input_hours=input_hours, input_cutoff=cutoff,
                   jobs=0, inputs=0, files=0, bytes=0, seconds=0.0, dry_run=dry_run)
    if before is None and cutoff is None:
        return summary
    protected_jobs = set(pinned_jobs) | {row[0] for row in checks}
    protected_revisions = set(pinned_revisions) | {row[3] for row in checks}
    protected_inputs = set()
    inputs = root / 'optimization_inputs'
    inputs.mkdir(exist_ok=True)
    with (inputs / '.retention.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(summary, deferred='artifact reader active')
        # A queued/running read may bind an older evaluation. Feedback that
        # still awaits delivery pins its original-input evidence as well: its
        # job artifacts through the window, its saved inputs by revision.
        for identifier, created, request in _pinning_jobs(root):
            protected_jobs.add(identifier)
            if before is not None:
                before = min(before, created)
            request = json.loads(request)
            protected_revisions.add(request.get('revision'))
            if request.get('evaluation_job'):
                protected_jobs.add(request['evaluation_job'])
            if request.get('action') in ('optimization_export', 'optimization_replay'):
                protected_inputs.add(request.get('arguments', {}).get('input_id'))
        if before is not None:
            with closing(_connect(root / 'jobs' / 'jobs.sqlite')) as db:
                rows = db.execute("SELECT id FROM jobs WHERE status IN ('completed','failed','interrupted','superseded') "
                                  'AND finished < ?', (before,)).fetchall()
            for (identifier,) in rows:
                if identifier in protected_jobs:
                    continue
                directory = root / 'jobs' / identifier
                if directory.is_dir() and not directory.is_symlink():
                    files, size = _measure(directory)
                    if not dry_run:
                        shutil.rmtree(directory)
                    summary['jobs'] += 1
                    summary['files'] += files
                    summary['bytes'] += size
        from ..rulebase.optimization_evidence import describe
        for receipt in (inputs.glob('*/receipt.json') if cutoff is not None else ()):
            directory = receipt.parent
            if directory.is_symlink() or directory.name in protected_inputs or receipt.stat().st_mtime >= cutoff:
                continue
            metadata = describe(inputs, directory.name, cache=not dry_run)
            if metadata.get('status') == 'captured' or metadata.get('revision') in protected_revisions:
                continue
            # finish() may have published a fresh terminal receipt since stat.
            if receipt.stat().st_mtime >= cutoff:
                continue
            files, size = _measure(directory)
            if not dry_run:
                shutil.rmtree(directory)
            summary['inputs'] += 1
            summary['files'] += files
            summary['bytes'] += size
    summary.update(threshold=before, seconds=round(time.monotonic() - started, 1))
    if not dry_run:
        temporary = root / 'RETENTION.tmp'
        temporary.write_text(json.dumps(dict(summary, at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())),
                                        indent=2) + '\n')
        temporary.replace(root / 'RETENTION.json')
    return summary
