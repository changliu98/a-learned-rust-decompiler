"""Operator-only campaign storage; never executes archived or learner code.

One active state, a deduplicated SQLite checkpoint history, and a recoverable
upgrade transaction replace unbounded state-vN copies. See DESIGN 20.13.1.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import zlib

FORMAT = 'rlcrafter.state-archive.v1'
POLICY = 'rlcrafter.campaign-storage.v1'
CHUNK_SIZE = 1024 * 1024
# Readers for hashing and verification; the archive's single writer stays in one thread.
WORKERS = 16
STATE_SCRATCH = {
    'tmp': 'process-local graphs and temporary compiler/FlowLog files',
    'cache': 'rebuildable framework build and evaluation caches',
    'home/.cache': 'rebuildable user-home tool caches',
    'cargo/registry': 'image-provided offline Cargo registry',
    'cargo/git': 'image-provided offline Cargo dependencies',
}


class StorageError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


# The Cargo oracle's build directories (DESIGN 20.57): cargo-build-cache, and
# cargo-build-cache-<n> for the others of concurrency.cargo_builds.
CARGO_BUILD_CACHE = re.compile(r'cargo-build-cache(?:-[1-9][0-9]*)?')


def scratch_reason(key):
    parts = PurePosixPath(key).parts
    if (len(parts) in (2, 3) or (len(parts) == 4 and parts[2] == 'context-probes')) \
            and parts[0] == 'oracle' and CARGO_BUILD_CACHE.fullmatch(parts[-1]):
        return 'rebuildable Cargo oracle dependency/artifact cache'
    return STATE_SCRATCH.get(key)


def without_ctime(entry):
    """File identity apart from ctime. Hard-linking a file into a successor
    (or unlinking its retired name) changes only its ctime; content changes
    still move mtime or size, and mode, owner and inode stay compared."""
    return {key: value for key, value in entry.items() if key != 'ctime_ns'}


def relative(value):
    if (not isinstance(value, str) or not value or '\\' in value
            or PurePosixPath(value).is_absolute()
            or any(p in ('', '.', '..') for p in value.split('/'))):
        raise StorageError(f'unsafe archive path: {value!r}')
    return Path(value)


def read_json(path):
    if path.is_symlink():
        raise StorageError(f'operator metadata cannot be a symlink: {path}')
    return json.loads(path.read_text())


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    if path.is_symlink():
        raise StorageError(f'operator metadata cannot be a symlink: {path}')
    temporary = path.with_name(path.name + '.new')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    sync_dir(path.parent)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def metadata(path):
    s = path.lstat()
    kind = ('file' if stat.S_ISREG(s.st_mode) else 'dir' if stat.S_ISDIR(s.st_mode)
            else 'link' if stat.S_ISLNK(s.st_mode) else 'special')
    if kind == 'special':
        raise StorageError(f'unsupported checkpoint file type: {path}')
    result = dict(kind=kind, mode=stat.S_IMODE(s.st_mode), size=s.st_size,
                  mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns,
                  device=s.st_dev, inode=s.st_ino, uid=s.st_uid, gid=s.st_gid)
    if kind == 'link':
        result['target'] = os.readlink(path)
    return result


def inventory(root):
    if root.is_symlink() or not root.is_dir():
        raise StorageError('checkpoint source must be a real directory')
    entries, omitted = {}, []
    def visit(parent):
        before = metadata(parent)
        for path in sorted(parent.iterdir()):
            key = path.relative_to(root).as_posix()
            info = metadata(path)
            reason = scratch_reason(key)
            if reason and info['kind'] == 'dir':
                omitted.append(dict(path=key, reason=reason))
                continue
            entries[key] = info
            if info['kind'] == 'dir':
                visit(path)
        if metadata(parent) != before:
            raise StorageError(f'checkpoint changed during inventory: {parent}')
    visit(root)
    return entries, omitted


class Archive:
    """Content-addressed files/chunks; a snapshot is committed all-or-nothing.

    Also reads the immutable v1 archive produced by the legacy-state import.
    Read/restore require no live campaign and no third-party dependencies.
    """
    def __init__(self, path, *, writable=False):
        self.path = Path(path).absolute()
        if self.path.is_symlink():
            raise StorageError('archive cannot be a symlink')
        exists = self.path.exists()
        if writable and not exists:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        self.db = sqlite3.connect(self.path.as_uri() + ('?mode=rw' if writable else '?mode=ro'), uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        # Large histories need their indexes resident during integrity checks.
        # This is a cache budget, never a checkpoint cardinality/size limit.
        self.db.execute('PRAGMA cache_size=-262144')
        if writable and not exists:
            self.db.executescript('''
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE snapshots(name TEXT PRIMARY KEY, metadata TEXT NOT NULL);
                CREATE TABLE chunks(sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL,
                                    codec TEXT NOT NULL, data BLOB NOT NULL);
                CREATE TABLE files(sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, chunks TEXT NOT NULL);
                CREATE TABLE entries(state TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL,
                                     sha256 TEXT, metadata TEXT NOT NULL, PRIMARY KEY(state,path));
            ''')
            with self.db:
                self.db.executemany('INSERT INTO metadata VALUES (?,?)',
                                    [('format', json.dumps(FORMAT)), ('chunk_size', json.dumps(CHUNK_SIZE))])
        row = self.db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
        if not row or json.loads(row[0]) != FORMAT:
            raise StorageError('unsupported checkpoint archive format')
        # The imported archive remains immutable, including its verification hash.
        if writable and self.db.execute("SELECT 1 FROM metadata WHERE key='plan'").fetchone():
            raise StorageError('legacy archive is sealed; use storage/checkpoints.sqlite for new checkpoints')
        if (not writable and self.db.execute("SELECT 1 FROM metadata WHERE key='plan'").fetchone()
                and not self.db.execute("SELECT 1 FROM metadata WHERE key='build_complete'").fetchone()):
            raise StorageError('legacy archive build is incomplete')
        self.chunk = functools.lru_cache(maxsize=32)(self._chunk)

    def close(self):
        self.chunk.cache_clear()
        self.db.close()

    def _chunk(self, key):
        row = self.db.execute('SELECT * FROM chunks WHERE sha256=?', (key,)).fetchone()
        if row is None or row['codec'] not in ('raw', 'zlib'):
            raise StorageError(f'missing/unsupported archive chunk: {key}')
        data = zlib.decompress(row['data']) if row['codec'] == 'zlib' else row['data']
        if len(data) != row['size'] or hashlib.sha256(data).hexdigest() != key:
            raise StorageError(f'corrupt archive chunk: {key}')
        return data

    def file(self, key):
        row = self.db.execute('SELECT * FROM files WHERE sha256=?', (key,)).fetchone()
        if row is None:
            raise StorageError(f'missing archive file: {key}')
        h, size = hashlib.sha256(), 0
        for chunk in json.loads(row['chunks']):
            data = self.chunk(chunk)
            h.update(data)
            size += len(data)
            yield data
        if size != row['size'] or h.hexdigest() != key:
            raise StorageError(f'corrupt reconstructed archive file: {key}')

    def snapshots(self):
        return [dict(name=r['name'], **json.loads(r['metadata']))
                for r in self.db.execute('SELECT * FROM snapshots ORDER BY name')]

    def entries(self, name):
        row = self.db.execute('SELECT metadata FROM snapshots WHERE name=?', (name,)).fetchone()
        if row is None:
            raise StorageError(f'unknown checkpoint: {name}')
        rows = list(self.db.execute('SELECT * FROM entries WHERE state=? ORDER BY path', (name,)))
        paths = {r['path']: r['kind'] for r in rows}
        for r in rows:
            p = relative(r['path'])
            if r['kind'] not in ('file', 'dir', 'link'):
                raise StorageError('unknown archive member kind')
            for parent in p.parents:
                if str(parent) != '.' and paths.get(parent.as_posix()) != 'dir':
                    raise StorageError(f'archive member has a non-directory parent: {p}')
        return rows

    def unchanged(self, name, source, *, ignore_ctime=False):
        current, _ = inventory(source)
        rows = self.entries(name)
        expected = {r['path']: json.loads(r['metadata']) for r in rows}
        if ignore_ctime:
            current = {k: without_ctime(v) for k, v in current.items()}
            expected = {k: without_ctime(v) for k, v in expected.items()}
        if current != expected:
            raise StorageError('checkpoint changed since archive; refuse to retire it')

    def manifest_digest(self, name):
        h = hashlib.sha256()
        for r in self.db.execute('SELECT path,kind,sha256,metadata FROM entries WHERE state=? ORDER BY path', (name,)):
            h.update(json.dumps(list(r), separators=(',', ':')).encode())
            h.update(b'\n')
        return h.hexdigest()

    def snapshot(self, source, reason, *, reuse=None, report=None, workers=WORKERS):
        """Archive one quiescent state as a checkpoint, all or nothing.

        ``reuse`` names a verified checkpoint of the same tree. A file whose
        identity apart from ctime is unchanged there keeps its recorded content
        without being read. Other files are hashed by parallel readers, and
        only files holding chunks the archive lacks are read again to store
        them. ``fresh_files`` lists the file contents new to the archive; they
        are what this checkpoint adds and what its verification must re-read.
        """
        entries, omitted = inventory(source)
        name = f'checkpoint-{self.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] + 1:06d}'
        info = dict(created_at=now(), source=str(source), reason=reason, omitted=omitted,
                    root=metadata(source), files=0, bytes=0, reused_from=reuse, reused_files=0,
                    reused_bytes=0, hashed_files=0, hashed_bytes=0, new_file_contents=0, stored_chunks=0)
        prior = {}
        if reuse:
            sizes = dict(self.db.execute('SELECT sha256, size FROM files'))
            for row in self.entries(reuse):
                if row['kind'] == 'file' and row['sha256'] in sizes:
                    recorded = json.loads(row['metadata'])
                    if sizes[row['sha256']] == recorded['size']:
                        prior[row['path']] = (without_ctime(recorded), row['sha256'])
        reading = [key for key, entry in entries.items() if entry['kind'] == 'file'
                   and not (key in prior and prior[key][0] == without_ctime(entry))]
        if report is not None:
            report(dict(files=sum(e['kind'] == 'file' for e in entries.values()),
                        bytes=sum(e['size'] for e in entries.values() if e['kind'] == 'file'),
                        reused_from=reuse, unchanged_files=sum(e['kind'] == 'file' for e in entries.values()) - len(reading),
                        to_read_files=len(reading), to_read_bytes=sum(entries[k]['size'] for k in reading)))
        hashed = self._hash_files(source, entries, reading, workers)
        self.fresh_files = set()
        with self.db:
            self.db.execute('INSERT INTO snapshots VALUES (?,?)', (name, '{}'))
            chunks = {r[0] for r in self.db.execute('SELECT sha256 FROM chunks')}
            for key, entry in entries.items():
                path, checksum = source / key, None
                if metadata(path) != entry:
                    raise StorageError(f'checkpoint changed before archiving: {path}')
                if entry['kind'] == 'file':
                    if key in hashed:
                        checksum, chunk_ids = hashed[key]
                        missing = {c for c in chunk_ids if c not in chunks}
                        if missing:
                            info['stored_chunks'] += self._store(path, entry, chunk_ids, missing, chunks)
                        inserted = self.db.execute('INSERT OR IGNORE INTO files VALUES (?,?,?)',
                                                   (checksum, entry['size'], json.dumps(chunk_ids))).rowcount
                        if inserted:
                            self.fresh_files.add(checksum)
                            info['new_file_contents'] += 1
                        info['hashed_files'] += 1; info['hashed_bytes'] += entry['size']
                    else:
                        checksum = prior[key][1]
                        info['reused_files'] += 1; info['reused_bytes'] += entry['size']
                    info['files'] += 1; info['bytes'] += entry['size']
                self.db.execute('INSERT INTO entries VALUES (?,?,?,?,?)',
                                (name, key, entry['kind'], checksum, json.dumps(entry, sort_keys=True)))
            self.unchanged(name, source)
            info['manifest_sha256'] = self.manifest_digest(name)
            self.db.execute('UPDATE snapshots SET metadata=? WHERE name=?', (json.dumps(info), name))
        return name

    @staticmethod
    def _hash_files(source, entries, keys, workers):
        """Whole-file and chunk SHA-256 of ``keys``, read in parallel; refuses a file that changes."""
        def one(key):
            path, entry = source / key, entries[key]
            h, chunk_ids, size = hashlib.sha256(), [], 0
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_ino, opened.st_dev) != (entry['inode'], entry['device']):
                    raise StorageError('checkpoint file replaced while opening')
                for data in iter(lambda: stream.read(CHUNK_SIZE), b''):
                    h.update(data); size += len(data)
                    chunk_ids.append(hashlib.sha256(data).hexdigest())
            if size != entry['size'] or metadata(path) != entry:
                raise StorageError(f'checkpoint changed during archiving: {path}')
            return key, (h.hexdigest(), chunk_ids)
        if not keys:
            return {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return dict(pool.map(one, keys))

    def _store(self, path, entry, chunk_ids, missing, chunks):
        """Read one file again and store the chunks the archive lacks; it must still hash the same."""
        stored = 0
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_ino, opened.st_dev) != (entry['inode'], entry['device']):
                raise StorageError('checkpoint file replaced while opening')
            for index, data in enumerate(iter(lambda: stream.read(CHUNK_SIZE), b'')):
                chunk = hashlib.sha256(data).hexdigest()
                if index >= len(chunk_ids) or chunk != chunk_ids[index]:
                    raise StorageError(f'checkpoint changed during archiving: {path}')
                if chunk in missing and chunk not in chunks:
                    packed = zlib.compress(data, 3)
                    codec, payload = ('zlib', packed) if len(packed) < len(data) else ('raw', data)
                    self.db.execute('INSERT INTO chunks VALUES (?,?,?,?)', (chunk, len(data), codec, payload))
                    chunks.add(chunk)
                    stored += 1
        if metadata(path) != entry:
            raise StorageError(f'checkpoint changed during archiving: {path}')
        return stored

    def verify(self, name=None, *, files=None, workers=WORKERS):
        """Prove checkpoints restorable: manifests, entry sizes and file/chunk SHA-256.

        Without ``files``, SQLite's integrity check runs and every file of the
        checkpoint(s) is re-read. With ``files`` (the contents a new checkpoint
        added), only those are re-read: every other file of the checkpoint was
        verified when its content was first archived. Content checks run in
        parallel readers.
        """
        self.chunk.cache_clear()
        if files is None and [r[0] for r in self.db.execute('PRAGMA integrity_check')] != ['ok']:
            raise StorageError('SQLite integrity check failed')
        names = [name] if name else [s['name'] for s in self.snapshots()]
        checking, count = set(), 0
        sizes = dict(self.db.execute('SELECT sha256, size FROM files'))
        for n in names:
            rows = self.entries(n)
            info = json.loads(self.db.execute('SELECT metadata FROM snapshots WHERE name=?', (n,)).fetchone()[0])
            if 'manifest_sha256' in info and info['manifest_sha256'] != self.manifest_digest(n):
                raise StorageError('checkpoint manifest checksum mismatch')
            for r in rows:
                if r['kind'] != 'file':
                    continue
                if sizes.get(r['sha256']) != json.loads(r['metadata'])['size']:
                    raise StorageError('archive file size/entry mismatch')
                if files is None or r['sha256'] in files:
                    checking.add(r['sha256'])
                count += 1
        self._check_files(sorted(checking), workers)
        return dict(at=now(), checkpoints=len(names), files=count, unique_files=len(checking),
                    scope='all files' if files is None else 'contents new to the archive',
                    sqlite_integrity='ok' if files is None else 'not run (full verify command)',
                    complete=True, all_file_and_chunk_sha256_checked=files is None)

    def _check_files(self, keys, workers):
        """Re-read and hash archived files in parallel, one read-only connection per reader."""
        local, connections, lock = threading.local(), [], threading.Lock()
        def reader():
            if not hasattr(local, 'db'):
                local.db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
                with lock:
                    connections.append(local.db)
            return local.db
        def one(key):
            db = reader()
            row = db.execute('SELECT size, chunks FROM files WHERE sha256=?', (key,)).fetchone()
            if row is None:
                raise StorageError(f'missing archive file: {key}')
            h, size = hashlib.sha256(), 0
            for chunk in json.loads(row[1]):
                found = db.execute('SELECT size, codec, data FROM chunks WHERE sha256=?', (chunk,)).fetchone()
                if found is None or found[1] not in ('raw', 'zlib'):
                    raise StorageError(f'missing/unsupported archive chunk: {chunk}')
                data = zlib.decompress(found[2]) if found[1] == 'zlib' else found[2]
                if len(data) != found[0] or hashlib.sha256(data).hexdigest() != chunk:
                    raise StorageError(f'corrupt archive chunk: {chunk}')
                h.update(data); size += len(data)
            if size != row[0] or h.hexdigest() != key:
                raise StorageError(f'corrupt reconstructed archive file: {key}')
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _ in pool.map(one, keys):
                    pass
        finally:
            for connection in connections:
                connection.close()

    def restore(self, name, destination):
        rows = self.entries(name)  # Validate the complete tree before writing.
        info = json.loads(self.db.execute('SELECT metadata FROM snapshots WHERE name=?', (name,)).fetchone()[0])
        if 'manifest_sha256' in info and info['manifest_sha256'] != self.manifest_digest(name):
            raise StorageError('checkpoint manifest checksum mismatch')
        owner = self.db.execute("SELECT value FROM metadata WHERE key='campaign'").fetchone()
        plan = self.db.execute("SELECT value FROM metadata WHERE key='plan'").fetchone()
        campaign = json.loads(owner[0]) if owner else json.loads(plan[0])['campaign'] if plan else None
        if campaign and (Path(campaign) / 'ACTIVE.json').exists():
            active = Path(read_json(Path(campaign) / 'ACTIVE.json')['state']).resolve()
            if destination.resolve().is_relative_to(active):
                raise StorageError('restore destination is inside the active state')
        if destination.exists() or destination.is_symlink():
            raise StorageError('restore requires a new destination')
        destination.mkdir(mode=0o700)
        for r in rows:
            target, info = destination / relative(r['path']), json.loads(r['metadata'])
            if r['kind'] == 'dir':
                target.mkdir()
            elif r['kind'] == 'file':
                with target.open('xb') as stream:
                    for data in self.file(r['sha256']):
                        stream.write(data)
                    stream.flush()
                target.chmod(info['mode'])
                os.utime(target, ns=(info['mtime_ns'], info['mtime_ns']))
        # Literal links only, after regular files. Never write through a link.
        for r in rows:
            if r['kind'] == 'link':
                info = json.loads(r['metadata']); target = destination / r['path']
                target.symlink_to(info['target'])
                os.utime(target, ns=(info['mtime_ns'], info['mtime_ns']), follow_symlinks=False)
        for r in reversed(rows):
            if r['kind'] == 'dir':
                info = json.loads(r['metadata']); target = destination / r['path']
                target.chmod(info['mode'])
                os.utime(target, ns=(info['mtime_ns'], info['mtime_ns']))
        root = info.get('root', info.get('root_metadata'))
        if root:
            destination.chmod(root['mode'])
            os.utime(destination, ns=(root['mtime_ns'], root['mtime_ns']))
        sync_tree(destination)


@contextmanager
def campaign_lock(campaign):
    storage = campaign / 'storage'
    if storage.is_symlink():
        raise StorageError('storage directory cannot be a symlink')
    storage.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(storage / 'LOCK', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StorageError('another campaign storage operation is running') from None
        yield storage
    finally:
        os.close(fd)


def stopped(campaign, source, receipt):
    proof = read_json(receipt)
    if Path(proof.get('state', '')) != source or proof.get('native_stopped') is not True:
        raise StorageError('a matching stopped-state receipt is required')
    hosted = proof.get('hosted', {})
    if hosted.get('main', {}).get('type') not in ('idle', 'notLoaded'):
        raise StorageError('hosted main has not been confirmed stopped')
    helpers = hosted.get('helpers_before', {})
    if any(v.get('type') not in ('idle', 'notLoaded') for k, v in helpers.items() if k != 'main'):
        raise StorageError('hosted helper has not been confirmed stopped')
    control = read_json(campaign / 'HOSTED_CONTROL.json')
    if not control.get('current_operator_status', '').startswith('stopped'):
        raise StorageError('hosted control is not stopped')
    ids = subprocess.check_output(['docker', 'ps', '-q'], text=True, timeout=30).split()
    live = json.loads(subprocess.check_output(['docker', 'inspect', *ids], text=True, timeout=30)) if ids else []
    states = {source, campaign / 'state', campaign / 'storage/incoming', campaign / 'storage/retiring'}
    for container in live:
        for mount in container.get('Mounts', []):
            if not mount.get('Source'):
                continue
            path = Path(mount['Source']).resolve()
            if any(path == s or s in path.parents or path in s.parents for s in states):
                raise StorageError(f'state reachable by a running container: {container["Name"]}')
    # Hosted tools can outlive their interrupted turn. Refuse live host handles
    # into a state too; the checkpoint must actually be quiescent.
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            references = [proc / 'cwd', proc / 'exe', *(proc / 'fd').iterdir()]
        except (OSError, PermissionError):
            continue
        for reference in references:
            try:
                target = Path(os.readlink(reference).removesuffix(' (deleted)'))
            except OSError:
                continue
            if any(target == s or s in target.parents for s in states):
                raise StorageError(f'state has an open process reference: {reference}')


def remove_tree(path):
    if not shutil.rmtree.avoids_symlink_attacks or path.is_symlink():
        raise StorageError('refuse unsafe directory retirement')
    shutil.rmtree(path)
    sync_dir(path.parent)


def sync_tree(root):
    def sync_file(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    directories, batch = [], []
    with ThreadPoolExecutor(max_workers=8) as workers:
        for base, dirs, files in os.walk(root, followlinks=False):
            directories.append(Path(base))
            for name in files:
                path = Path(base) / name
                if path.is_symlink():
                    continue
                batch.append(workers.submit(sync_file, path))
                if len(batch) == 32:
                    for future in batch:
                        future.result()
                    batch.clear()
        for future in batch:
            future.result()
    for path in reversed(directories):
        sync_dir(path)


def tree_identity(root):
    entries, omitted = inventory(root)
    entries = {key: without_ctime(entry) for key, entry in entries.items()}
    return hashlib.sha256(json.dumps([entries, omitted], sort_keys=True).encode()).hexdigest()


def latest_verified(storage, archive, source):
    """The newest checkpoint of this stable state whose transaction verified it."""
    sources = {s['name']: s.get('source') for s in archive.snapshots()}
    best = None
    for path in sorted((storage / 'receipts').glob('checkpoint-*.json')):
        try:
            receipt = read_json(path)
        except (OSError, ValueError, StorageError):
            continue
        name, verification = receipt.get('checkpoint'), receipt.get('verification') or {}
        if (receipt.get('status') in ('complete', 'aborted_before_cutover') and sources.get(name) == str(source)
                and (verification.get('complete') or verification.get('all_file_and_chunk_sha256_checked'))):
            best = name if best is None or name > best else best
    return best


def finish(campaign, storage, journal, archive):
    """Roll forward a prepared transaction, including either rename crash window."""
    source, destination = Path(journal['source']), campaign / 'state'
    incoming, retired = storage / 'incoming', storage / 'retiring'
    marker = journal['incoming_identity']
    def is_incoming(path):
        return (path.is_dir() and not path.is_symlink()
                and [path.stat().st_dev, path.stat().st_ino] == marker)
    candidate = destination if is_incoming(destination) else incoming
    if not is_incoming(candidate) or tree_identity(candidate) != journal['incoming_manifest_sha256']:
        raise StorageError('prepared successor changed; transaction preserved')
    if not is_incoming(destination):
        if not is_incoming(incoming):
            raise StorageError('prepared successor is missing or replaced; transaction preserved')
        if source.exists():
            if retired.exists():
                raise StorageError('both source and retiring state exist; refuse ambiguous cutover')
            archive.unchanged(journal['checkpoint'], source, ignore_ctime=journal.get('linked', False))
            source.rename(retired); sync_dir(source.parent); sync_dir(storage)
        elif not retired.is_dir():
            raise StorageError('original state is missing; transaction preserved')
        if destination.exists() or destination.is_symlink():
            raise StorageError('stable state destination is occupied')
        incoming.rename(destination); sync_dir(storage); sync_dir(campaign)
    # The journal blocks train.sh until both the binding and retirement commit.
    write_json(campaign / 'ACTIVE.json', journal['new_active'])
    write_json(storage / 'POLICY.json', dict(schema=POLICY, active_state='state',
        checkpoint_archive='storage/checkpoints.sqlite', checkpoint_retention='all durable history',
        scratch_retention='only in active state; omitted on maintenance',
        unknown_paths='preserved', scheduled_work='none', created_at=journal['at']))
    if retired.exists():
        if journal['status'] != 'retiring':
            archive.unchanged(journal['checkpoint'], retired, ignore_ctime=journal.get('linked', False))
            s = retired.stat()
            journal.update(status='retiring', retired_identity=[s.st_dev, s.st_ino])
            write_json(storage / 'TRANSACTION.json', journal)
        if retired.is_symlink() or [retired.stat().st_dev, retired.stat().st_ino] != journal['retired_identity']:
            raise StorageError('retiring state was replaced; refuse deletion')
        remove_tree(retired)
    journal.update(status='complete', completed_at=now())
    write_json(storage / 'TRANSACTION.json', journal)
    receipts = storage / 'receipts'
    receipts.mkdir(mode=0o700, exist_ok=True)
    (storage / 'TRANSACTION.json').rename(receipts / (journal['checkpoint'] + '.json'))
    sync_dir(receipts); sync_dir(storage)
    return journal


def verify_image_upgrade(previous, requested, compiler):
    """Explicit image replacement, pinned by ID and checked without campaign mounts."""
    if not requested.startswith('sha256:') or len(requested) != 71:
        raise StorageError('image upgrade requires an immutable sha256 image ID')
    probe = ('import json,os,subprocess; from pathlib import Path; '
             'print(json.dumps(dict(toolchain=Path("/opt/TOOLCHAIN").read_text(), '
             'rustc=subprocess.check_output(["rustup","run",os.environ["RLCRAFTER_RUST_TOOLCHAIN"],'
             '"rustc","--version"],text=True).strip())))')
    found = {}
    for image in dict.fromkeys((previous, requested)):
        identity = subprocess.check_output(['docker', 'image', 'inspect', image, '--format', '{{.Id}}'], text=True).strip()
        if identity != image:
            raise StorageError('image upgrade must use exact image IDs')
        run = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--read-only',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--pids-limit', '64',
            '--memory', '1g', image, 'python', '-c', probe], capture_output=True, text=True, timeout=60)
        if run.returncode:
            raise StorageError('image upgrade toolchain probe failed: ' + run.stderr[-2000:])
        found[image] = json.loads(run.stdout)
        if found[image]['rustc'] != compiler:
            raise StorageError('image upgrade requires the training bundle compiler unchanged')
    if found[previous] != found[requested]:
        raise StorageError('image upgrade requires the pinned toolchain unchanged')
    return dict(previous_image=previous, image=requested, toolchain=found[requested],
                no_campaign_mounts=True, network='none')


def rebind_image(campaign, new_image, receipt, reason):
    """Bind the active state to another image of the same toolchain: one field, no checkpoint.

    Chang, 2026-10-31 ("is it necessary?"): an image that keeps the compiler
    and pinned toolchain (``verify_image_upgrade``) changes nothing in the
    state, so the state is not hashed into a checkpoint for it.  The old
    binding is kept beside the receipt under ``storage/receipts``.
    """
    campaign = campaign.resolve()
    if not reason.strip():
        raise StorageError('a maintenance reason is required')
    with campaign_lock(campaign) as storage:
        if (storage / 'TRANSACTION.json').exists():
            raise StorageError('unfinished storage transaction; use recover before a rebind')
        active = read_json(campaign / 'ACTIVE.json')
        source, bundle = Path(active['state']), Path(active['bundle'])
        if source.parent != campaign or source.is_symlink() or not source.is_dir():
            raise StorageError('active state must be a direct real directory of its campaign')
        stopped(campaign, source, receipt)
        binding = read_json(source / 'BINDING.json')
        if binding.get('image') == new_image:
            raise StorageError('the state is already bound to this image')
        image_change = verify_image_upgrade(binding['image'], new_image, read_json(bundle / 'BUNDLE.json')['rustc'])
        record = dict(schema=POLICY, kind='rebind_image', at=now(), reason=reason, state=str(source),
                      stop_receipt=str(Path(receipt).resolve()), previous_binding=binding,
                      binding={**binding, 'image': new_image}, image_upgrade=image_change)
        receipts = storage / 'receipts'
        receipts.mkdir(mode=0o700, exist_ok=True)
        name = 'rebind-image-' + ''.join(c for c in record['at'][:19] if c.isdigit()) + '.json'
        write_json(receipts / name, record)
        sync_dir(receipts)
        write_json(source / 'BINDING.json', record['binding'])
        sync_dir(source)
        return dict(record, receipt=str(receipts / name), status='complete')


def upgrade(campaign, new_bundle, receipt, reason, *, adopt=False, restrict_training=False, new_image=None,
            change_cohort=None):
    from .training_bundle import migrate_state
    campaign = campaign.resolve()
    if not reason.strip():
        raise StorageError('a maintenance reason is required')
    if (new_image is not None and not adopt and not restrict_training and change_cohort is None
            and (campaign / 'storage/POLICY.json').exists()
            and Path(read_json(campaign / 'ACTIVE.json')['bundle']).resolve() == Path(new_bundle).resolve()):
        # The same bundle on another image: the binding changes, the state does not.
        return rebind_image(campaign, new_image, receipt, reason)
    with campaign_lock(campaign) as storage:
        if (storage / 'TRANSACTION.json').exists():
            raise StorageError('unfinished storage transaction; use recover before another upgrade')
        active = read_json(campaign / 'ACTIVE.json')
        source = Path(active['state'])
        if source.parent != campaign or source.is_symlink() or not source.is_dir():
            raise StorageError('active state must be a direct real directory of its campaign')
        if not adopt and not (storage / 'POLICY.json').exists():
            raise StorageError('adopt this campaign before its first managed upgrade')
        if adopt and (storage / 'POLICY.json').exists():
            raise StorageError('campaign is already managed; use upgrade')
        if source != campaign / 'state' and (campaign / 'state').exists():
            raise StorageError('retire the historical state directory before adoption')
        if source != campaign / 'state':
            entries, _ = inventory(source)
            for key, entry in entries.items():
                if entry['kind'] == 'link' and Path(entry['target']).is_absolute():
                    if Path(entry['target']).is_relative_to(source):
                        raise StorageError(f'host-absolute state link needs explicit migration: {key}')
        for name in ('incoming', 'retiring'):
            if (storage / name).exists() or (storage / name).is_symlink():
                raise StorageError('unaccounted staging data; refuse to overwrite it')
        stopped(campaign, source, receipt)
        image_change = None
        if new_image is not None:
            image_change = verify_image_upgrade(read_json(source / 'BINDING.json')['image'],
                new_image, read_json(new_bundle / 'BUNDLE.json')['rustc'])
        archive = Archive(storage / 'checkpoints.sqlite', writable=True)
        try:
            with archive.db:
                archive.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', ('campaign', json.dumps(str(campaign))))
            # Incremental and stated up front (Chang, 2026-10-16: "why we even need so much time
            # prepare?"): unchanged files of the last verified checkpoint are not read again.
            prior = None if adopt else latest_verified(storage, archive, source)
            plan = {}
            def report(value):
                plan.update(value)
                print(json.dumps(dict(storage_plan=value)), file=sys.stderr, flush=True)
            checkpoint = archive.snapshot(source, reason, reuse=prior, report=report)
            verified = archive.verify(checkpoint, files=archive.fresh_files if prior else None)
            journal = dict(schema=POLICY, at=now(), status='preparing', source=str(source),
                checkpoint=checkpoint, stop_receipt=str(receipt.resolve()), verification=verified,
                plan=plan, linked=True,
                old_active=active, new_active={**active, 'state': str(campaign / 'state'),
                                              'bundle': str(new_bundle.resolve())}, reason=reason)
            if image_change:
                journal['image_upgrade'] = image_change
            write_json(storage / 'TRANSACTION.json', journal)
            # This call retains all existing input/cohort/compiler checks. Only
            # this transaction may publish a successor for a managed campaign.
            # The successor hard-links the verified files instead of copying them.
            known = {r['path']: r['sha256'] for r in archive.entries(checkpoint) if r['kind'] == 'file'}
            migration = migrate_state(Path(active['bundle']), new_bundle, source, storage / 'incoming',
                                      reason, restrict_training=restrict_training,
                                      change_cohort=change_cohort, _managed=True, link=known)
            if image_change:
                incoming = storage / 'incoming'
                binding = read_json(incoming / 'BINDING.json')
                write_json(incoming / 'BINDING.json', {**binding, 'image': new_image})
                migration.update(image=new_image, image_upgrade=image_change)
                write_json(incoming / 'MIGRATION.json', migration)
            archive.unchanged(checkpoint, source, ignore_ctime=True)
            stopped(campaign, source, receipt)
            sync_tree(storage / 'incoming')
            s = (storage / 'incoming').stat()
            journal.update(status='prepared', incoming_identity=[s.st_dev, s.st_ino], migration=migration,
                           incoming_manifest_sha256=tree_identity(storage / 'incoming'))
            write_json(storage / 'TRANSACTION.json', journal)
            return finish(campaign, storage, journal, archive)
        finally:
            archive.close()


def recover(campaign):
    campaign = campaign.resolve()
    with campaign_lock(campaign) as storage:
        journal = read_json(storage / 'TRANSACTION.json')
        source = Path(journal['source'])
        if source.parent != campaign or journal['new_active']['state'] != str(campaign / 'state'):
            raise StorageError('invalid storage transaction paths')
        stopped(campaign, source, Path(journal['stop_receipt']))
        archive = Archive(storage / 'checkpoints.sqlite')
        try:
            archive.verify(journal['checkpoint'])
            if journal['status'] == 'preparing':
                archive.unchanged(journal['checkpoint'], source, ignore_ctime=journal.get('linked', False))
                if (storage / 'retiring').exists():
                    raise StorageError('preparation unexpectedly has retired data')
                if (storage / 'incoming').exists():
                    remove_tree(storage / 'incoming')
                journal.update(status='aborted_before_cutover', completed_at=now())
                write_json(storage / 'TRANSACTION.json', journal)
                receipts = storage / 'receipts'; receipts.mkdir(mode=0o700, exist_ok=True)
                (storage / 'TRANSACTION.json').rename(receipts / (journal['checkpoint'] + '.json'))
                sync_dir(receipts); sync_dir(storage)
                return journal
            return finish(campaign, storage, journal, archive)
        finally:
            archive.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('adopt', 'upgrade'):
        p = commands.add_parser(name)
        p.add_argument('campaign', type=Path)
        p.add_argument('--new-bundle', type=Path, required=True)
        p.add_argument('--stopped-receipt', type=Path, required=True)
        p.add_argument('--reason', required=True)
        p.add_argument('--restrict-training', action='store_true')
        p.add_argument('--change-cohort', type=Path, metavar='PREPARED',
                       help='explicit authorized cohort change: a screened prepared set adapted for --new-bundle')
        p.add_argument('--new-image', help='explicit immutable image ID; requires unchanged toolchain/compiler')
    p = commands.add_parser('rebind-image', help='bind the active state to another image of the same toolchain; no checkpoint')
    p.add_argument('campaign', type=Path)
    p.add_argument('--new-image', required=True, help='explicit immutable image ID; requires unchanged toolchain/compiler')
    p.add_argument('--stopped-receipt', type=Path, required=True)
    p.add_argument('--reason', required=True)
    p = commands.add_parser('recover'); p.add_argument('campaign', type=Path)
    for name in ('list', 'verify', 'restore', 'cat'):
        p = commands.add_parser(name); p.add_argument('archive', type=Path)
        if name in ('restore', 'cat'):
            p.add_argument('checkpoint')
            p.add_argument('path', type=Path if name == 'restore' else str)
        if name == 'verify':
            p.add_argument('--checkpoint')
    args = parser.parse_args()
    try:
        if args.command in ('adopt', 'upgrade'):
            result = upgrade(args.campaign, args.new_bundle, args.stopped_receipt, args.reason,
                             adopt=args.command == 'adopt', restrict_training=args.restrict_training,
                             new_image=args.new_image, change_cohort=args.change_cohort)
        elif args.command == 'rebind-image':
            result = rebind_image(args.campaign, args.new_image, args.stopped_receipt, args.reason)
        elif args.command == 'recover':
            result = recover(args.campaign)
        else:
            archive = Archive(args.archive)
            try:
                if args.command == 'list':
                    result = archive.snapshots()
                elif args.command == 'verify':
                    result = archive.verify(args.checkpoint)
                elif args.command == 'restore':
                    archive.restore(args.checkpoint, args.path)
                    result = dict(restored=args.checkpoint, destination=str(args.path))
                else:
                    rows = archive.entries(args.checkpoint)
                    row = next((r for r in rows if r['path'] == str(relative(args.path)) and r['kind'] == 'file'), None)
                    if row is None:
                        raise StorageError('no such regular archive file')
                    for data in archive.file(row['sha256']):
                        sys.stdout.buffer.write(data)
                    return 0
            finally:
                archive.close()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError, zlib.error) as error:
        print(f'campaign storage refused: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
