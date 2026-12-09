"""Lossless, explicitly selected workspace compression, available above quota.

Archives stay in the workspace and count toward its quota. No commands run and
no archive is extracted. Originals are retired only after a durable, verified
tarball and manifest exist; interruption can leave duplicates, never the sole
copy of an artifact half-written or removed.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tarfile
import uuid

from .container import workspace_bytes

ARCHIVES = '.workspace-archives'
PROTECTED = {ARCHIVES, 'inputs', 'input.elf', 'input.unstripped.elf', '.input.json'}


class ArchiveError(Exception):
    """A named workspace archive refusal; existing evidence is retained."""


def _digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _parents(workspace, relative):
    if workspace.is_symlink() or not workspace.is_dir():
        raise ArchiveError('workspace must be a real directory')
    for parent in reversed(relative.parents):
        path = workspace / parent
        if path.is_symlink() or not path.is_dir():
            raise ArchiveError(f'archive parent is not a real directory: {parent}')


def _entry(workspace, relative):
    _parents(workspace, relative)
    path = workspace / relative
    info = path.lstat()
    result = dict(path=relative.as_posix(), mode=stat.S_IMODE(info.st_mode),
                  uid=info.st_uid, gid=info.st_gid, mtime_ns=info.st_mtime_ns)
    if stat.S_ISREG(info.st_mode):
        result.update(kind='file', bytes=info.st_size, sha256=_digest(path))
        after = path.lstat()
        if any(getattr(after, key) != getattr(info, key) for key in
               ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns')):
            raise ArchiveError(f'file changed during archive inventory: {relative}')
    elif stat.S_ISDIR(info.st_mode):
        result.update(kind='directory')
    elif stat.S_ISLNK(info.st_mode):
        result.update(kind='symlink', target=os.readlink(path))
    else:
        raise ArchiveError(f'archive supports regular files, directories and literal symlinks only: {relative}')
    return result


def _inventory(workspace, roots):
    entries = {}
    pending = list(roots)
    while pending:
        relative = pending.pop()
        entry = _entry(workspace, relative)
        entries[relative.as_posix()] = entry
        if entry['kind'] == 'directory':
            pending.extend(relative / child.name for child in (workspace / relative).iterdir())
    return dict(sorted(entries.items()))


def _verify_archive(path, entries):
    seen = set()
    with tarfile.open(path, 'r|gz') as archive:
        for member in archive:
            entry = entries.get(member.name)
            if entry is None or member.name in seen:
                raise ArchiveError(f'archive has an unexpected or duplicate member: {member.name}')
            seen.add(member.name)
            valid = member.mode == entry['mode'] and member.uid == entry['uid'] and member.gid == entry['gid']
            # PAX preserves the nanosecond timestamp as decimal text.
            seconds, nanos = divmod(entry['mtime_ns'], 1_000_000_000)
            valid = valid and member.pax_headers.get('mtime') == f'{seconds}.{nanos:09d}'
            if entry['kind'] == 'file':
                valid = valid and member.isfile() and member.size == entry['bytes']
                if valid:
                    source = archive.extractfile(member)
                    with source:
                        valid = hashlib.file_digest(source, 'sha256').hexdigest() == entry['sha256']
            elif entry['kind'] == 'directory':
                valid = valid and member.isdir()
            else:
                valid = valid and member.issym() and member.linkname == entry['target']
            if not valid:
                raise ArchiveError(f'archive verification failed for {member.name}; originals retained')
    if seen != set(entries):
        raise ArchiveError('archive is incomplete; originals retained')


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_workspace(workspace: Path, paths: object) -> dict:
    """Archive selected paths and retire only those verified original entries."""
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise ArchiveError('archive_paths= needs a nonempty list of explicit relative files or directories')
    roots = [Path(p) for p in paths]
    for root in roots:
        if root.is_absolute() or not root.parts or '..' in root.parts or root.parts[0] in PROTECTED:
            raise ArchiveError(f'archive path must stay inside the workspace, outside managed inputs/archives: {root}')
    if len(set(roots)) != len(roots) or any(a in b.parents for a in roots for b in roots if a != b):
        raise ArchiveError('archive_paths= must not contain duplicate or overlapping paths')

    directory = workspace / ARCHIVES
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ArchiveError(f'{ARCHIVES} must be a real directory')
    pending = None
    committed = False
    try:
        entries = _inventory(workspace, roots)
        original_bytes = sum(e.get('bytes', 0) for e in entries.values())
        before = workspace_bytes(workspace)
        directory.mkdir(exist_ok=True)
        key = uuid.uuid4().hex
        archive = directory / (key + '.tar.gz')
        pending = directory / (key + '.tar.gz.pending')
        manifest = directory / (key + '.json')
        with tarfile.open(pending, 'x:gz', format=tarfile.PAX_FORMAT, compresslevel=6) as bundle:
            for name, entry in entries.items():
                member = tarfile.TarInfo(name)
                member.mode, member.uid, member.gid = entry['mode'], entry['uid'], entry['gid']
                seconds, nanos = divmod(entry['mtime_ns'], 1_000_000_000)
                member.mtime = seconds
                member.pax_headers = {'mtime': f'{seconds}.{nanos:09d}'}
                if entry['kind'] == 'directory':
                    member.type = tarfile.DIRTYPE
                    bundle.addfile(member)
                elif entry['kind'] == 'symlink':
                    member.type, member.linkname = tarfile.SYMTYPE, entry['target']
                    bundle.addfile(member)
                else:
                    member.size = entry['bytes']
                    # No command is in flight for this workspace. Still refuse
                    # changed paths and never follow a substituted symlink.
                    _parents(workspace, Path(name))
                    fd = os.open(workspace / name, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd, 'rb') as source:
                        bundle.addfile(member, source)
        _verify_archive(pending, entries)
        if _inventory(workspace, roots) != entries:
            raise ArchiveError('selected paths changed while archiving; originals retained')
        receipt = dict(schema='rlcrafter.workspace-archive.v1', archive=f'{ARCHIVES}/{archive.name}',
                       sha256=_digest(pending), selected=[str(p) for p in roots], entries=entries,
                       original_bytes=original_bytes, archive_bytes=pending.stat().st_size)
        encoded = (json.dumps(receipt, indent=2, sort_keys=True) + '\n').encode()
        if len(encoded) + pending.stat().st_size >= original_bytes:
            raise ArchiveError('selected paths do not compress to less space; originals retained')
        _sync(pending)
        pending.rename(archive)
        with manifest.open('xb') as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        _sync(directory)
        _sync(workspace)
        committed = True
        # Do not rmtree: new or changed files must never disappear with a tree.
        for name in sorted(entries, key=lambda n: (len(Path(n).parts), n), reverse=True):
            entry = entries[name]
            path = workspace / name
            if entry['kind'] == 'directory':
                _parents(workspace, Path(name))
                if path.is_symlink():
                    raise ArchiveError(f'archive original directory changed: {name}')
                path.rmdir()  # refuses an unexpected new child
            else:
                if _entry(workspace, Path(name)) != entry:
                    raise ArchiveError(f'archive original changed; keeping it: {name}')
                path.unlink()
        return dict(archive=receipt['archive'], manifest=f'{ARCHIVES}/{manifest.name}',
                    sha256=receipt['sha256'], selected=receipt['selected'], verified=True,
                    entries=len(entries), original_bytes=original_bytes,
                    archive_bytes=receipt['archive_bytes'], before_bytes=before,
                    after_bytes=workspace_bytes(workspace))
    except (ArchiveError, OSError, ValueError, tarfile.TarError, EOFError) as error:
        raise ArchiveError(f'workspace archive failed: {error}' +
                           (f'; verified archive and manifest retained in {directory}' if committed else
                            '; no originals removed')) from None
    finally:
        if pending is not None and pending.exists():
            try:
                pending.unlink()
            except OSError:
                pass  # An interrupted/failed temporary file is never the sole copy.
