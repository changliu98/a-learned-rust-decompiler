"""Exact pass inputs for diagnostics, never an evaluation cache.

Only the trusted evaluator writes these artifacts. A failed pass keeps its
input too; replay runs a new isolated process. Workspaces receive
explicit copies, never a mount of evaluator state.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid

_CURRENT = ContextVar('optimization_evidence', default=None)
TRANSCRIPT = 'rlcrafter.rust-syntax-transcript.v1'
TRANSCRIPTS = {'syntax_queries': (TRANSCRIPT, 'syntax-queries-'),
               'binary_queries': ('rlcrafter.binary-query-transcript.v1', 'binary-queries-')}
_METADATA = frozenset(('input_id', 'protocol', 'language', 'pass', 'placement', 'revision', 'source',
    'program_input_digest', 'implementation_sha256', 'input_sha256', 'job_sha256',
    'output_sha256', 'source_sha256', 'inputs', 'outputs', 'status', 'seed', 'replay_runs', 'validation'))


@contextmanager
def pinned(root):
    """Readers and writers exclude artifact pruning, including in other processes."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.retention.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield


@contextmanager
def scope(root, *, source, input_digest):
    token = _CURRENT.set(None if root is None else (Path(root), source, input_digest))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def capture(encoded, receipt):
    context = _CURRENT.get()
    if context is None:
        return None
    root, source, input_digest = context
    identifier = uuid.uuid4().hex
    path = root / identifier
    path.mkdir(parents=True)
    payload = encoded.encode('utf-8')
    (path / 'input.json').write_bytes(payload)
    receipt.update(input_id=identifier, source=source, program_input_digest=input_digest,
                   job_sha256=hashlib.sha256(payload).hexdigest())
    receipt.setdefault('status', 'captured')
    finish(path, receipt)
    return path


def finish(path, receipt):
    if path is not None:
        temporary = path / 'receipt.tmp'
        temporary.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
        temporary.replace(path / 'receipt.json')
        _save_metadata(path, receipt)


def _save_metadata(path, receipt):
    stat = (path / 'receipt.json').stat()
    record = {key: value for key, value in receipt.items() if key in _METADATA}
    record['artifacts'] = dict(receipt='receipt.json', export_with='export_optimization_input',
                               transcripts=list(transcript_files(receipt).values()))
    payload = dict(size=stat.st_size, mtime_ns=stat.st_mtime_ns, receipt=record)
    temporary = path / f'.metadata-{uuid.uuid4().hex}.tmp'
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True) + '\n')
        temporary.replace(path / 'metadata.json')
    finally:
        temporary.unlink(missing_ok=True)
    return record


def save_transcripts(directory, diagnostics, *, run=0):
    """Keep complete syntax evidence on disk before results retain the receipt.

    The runner's protocol still returns every request and reply. Successful
    executions put them in diagnostics; failures keep the response envelope.
    Replace either holder only after its complete JSONL artifact is committed.
    Without an artifact directory the original inline evidence stays intact.
    """
    if directory is None:
        return
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    saved = {}
    for holder in (diagnostics, diagnostics.get('response')):
        for field, (protocol, prefix) in TRANSCRIPTS.items():
            if not isinstance(holder, dict) or not isinstance(holder.get(field), list):
                continue
            queries = holder[field]
            reference = saved.get((field, id(queries)))
            if reference is not None:
                holder[field] = reference
                continue
            name = f'{prefix}{run}-{uuid.uuid4().hex}.jsonl'
            path = directory / name
            temporary = directory / (name + '.tmp')
            try:
                with temporary.open('x', encoding='utf-8') as stream:
                    # Encode one query at a time rather than a second complete
                    # multi-gigabyte transcript. No request/reply is truncated.
                    for query in queries:
                        stream.write(json.dumps(query, ensure_ascii=True, allow_nan=False))
                        stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                    size = stream.tell()
                temporary.replace(path)
                parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            reference = dict(protocol=protocol, file=name, queries=len(queries), bytes=size)
            saved[field, id(queries)] = reference
            holder[field] = reference


def transcript_files(receipt):
    """The committed artifacts named by this receipt, relative to its input."""
    files = {}
    for run in (receipt, *(receipt.get('timing') or {}).get('runs', ())):
        for holder in (run, run.get('response')):
            for field, (protocol, prefix) in TRANSCRIPTS.items():
                reference = holder.get(field) if isinstance(holder, dict) else None
                if not isinstance(reference, dict) or reference.get('protocol') != protocol:
                    continue
                name = reference.get('file')
                if (not isinstance(name, str) or Path(name).name != name
                        or not name.startswith(prefix) or not name.endswith('.jsonl')):
                    raise ValueError('invalid query transcript artifact name')
                files[name] = reference
    return files


def describe(root, identifier, *, cache=True):
    """Small identity/selection metadata; full diagnostics remain exportable.

    Legacy receipts were written with sorted keys. Their identities precede
    ``timing``, the potentially enormous transcript. Read that prefix once,
    without even traversing the diagnostic value, and cache only metadata.
    """
    if not isinstance(identifier, str) or len(identifier) != 32 or any(c not in '0123456789abcdef' for c in identifier):
        raise ValueError('optimization input id must be a recorded 32-character identifier')
    path = Path(root) / identifier
    try:
        stat = (path / 'receipt.json').stat()
        try:
            cached = json.loads((path / 'metadata.json').read_text())
            if (cached['size'], cached['mtime_ns']) == (stat.st_size, stat.st_mtime_ns):
                receipt = cached['receipt']
                if receipt['input_id'] != identifier:
                    raise ValueError('optimization input receipt names a different input')
                return receipt
        except (OSError, KeyError, ValueError, TypeError):
            pass
        from ..json_stream import Reader
        receipt = {}
        with (path / 'receipt.json').open(encoding='utf-8') as stream:
            reader = Reader(stream)
            for key in reader.object():
                if key >= 'timing':
                    break
                value = reader.value(discard=key not in _METADATA)
                if key in _METADATA:
                    receipt[key] = value
        if receipt['input_id'] != identifier:
            raise ValueError('optimization input receipt names a different input')
        # Cache only a stable prefix; an in-flight finish may have replaced the
        # file while it was read. A later call will retry after that publication.
        after = (path / 'receipt.json').stat()
        if (stat.st_ino, stat.st_mtime_ns, stat.st_size) == (after.st_ino, after.st_mtime_ns, after.st_size):
            return _save_metadata(path, receipt) if cache else receipt
        return describe(root, identifier, cache=cache)
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read recorded optimization input {identifier}: {error}') from None


def read(root, identifier):
    receipt = describe(root, identifier)
    try:
        payload = (Path(root) / identifier / 'input.json').read_bytes()
    except OSError as error:
        raise ValueError(f'cannot read recorded optimization input {identifier}: {error}') from None
    try:
        job = json.loads(payload)
    except ValueError as error:
        raise ValueError(f'cannot read recorded optimization input {identifier}: not JSON: {error}') from None
    return job, receipt, payload


def listing(root, offset=0, limit=20, keep=None):
    """Saved inputs, newest first; ``keep(receipt, mtime)`` selects (a run's own and its revision's, DESIGN 20.48)."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        raise ValueError('offset must be nonnegative and limit positive')
    with pinned(root):
        stamped = sorted(((p.stat().st_mtime_ns, str(p), p) for p in Path(root).glob('*/receipt.json')), reverse=True)
        chosen, total = [], 0
        for mtime, _, path in stamped:
            if keep is None and not offset <= total < offset + limit:
                total += 1
                continue
            receipt = describe(root, path.parent.name)
            if keep is None or keep(receipt, mtime / 1e9):
                if offset <= total < offset + limit:
                    chosen.append(receipt)
                total += 1
        return dict(inputs=chosen, total=total,
                    next_offset=offset + limit if offset + limit < total else None)


def export(root, identifier, workspace, directory):
    with pinned(root):
        return _export(root, identifier, workspace, directory)


def _export(root, identifier, workspace, directory):
    from ..workspace.files import open_directory
    receipt = describe(root, identifier)
    source_root = Path(root) / identifier
    fd = open_directory(workspace, directory, create=True)
    try:
        if os.listdir(fd):
            raise ValueError('export needs an empty directory; existing drafts are preserved')
        # A legacy receipt itself can be gigabytes. Copy it verbatim without
        # decoding/re-encoding it, and copy committed transcript artifacts.
        transcripts = list(receipt.get('artifacts', {}).get('transcripts', ()))
        names = ['input.json', 'receipt.json']
        names.extend(p.name for p in source_root.glob('*-queries-*.jsonl'))
        known = {item['file'] for item in transcripts}
        transcripts.extend(dict(file=name, bytes=(source_root / name).stat().st_size)
                           for name in names[2:] if name not in known)
        for name in names:
            target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=fd)
            with os.fdopen(target, 'wb') as output, (source_root / name).open('rb') as source:
                shutil.copyfileobj(source, output, length=1024 * 1024)
    finally:
        os.close(fd)
    return dict(directory=directory, input_id=identifier, input_sha256=receipt['input_sha256'],
                job_sha256=receipt['job_sha256'], bytes=(source_root / 'input.json').stat().st_size,
                transcripts=transcripts)
