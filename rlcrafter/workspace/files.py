"""Ordinary editable files, published through the existing atomic rule log."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path, PurePosixPath

from ..engine.engine import load_program_sources
from ..kept import MISSING, Kept
from ..rulebase.overlay import RuleEdit, doc_lines
from ..steps import interface_step, load_yaml
from ..input_kind import READER_SOURCE


def _reading_bound():
    from ..limits import get as get_limit

    return int(get_limit('pipeline.reading_cache_mib')) << 20


# An interface file with its implementation file written back in, and the patch one interface
# text is of another (DESIGN 20.222): functions of the two texts in the key. A publication
# wrote all 40 implementations into their documents twice, about 3.5 s each time.
_INLINED = Kept(_reading_bound)
_PATCH_TEXTS = Kept(_reading_bound)


def editable(name):
    path = PurePosixPath(name)
    return (not path.is_absolute() and '..' not in path.parts and
            (name == READER_SOURCE or interface_step(name) is not None
             or (len(path.parts) == 1 and name.endswith('.90_llm.dl'))))


def contained(root, name):
    """Resolve all symlinks before trusted reads; never follow one out of a workspace."""
    root = Path(root).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError('file must remain inside this worker workspace')
    return path


def read_source(root, name):
    """Open each path component without following symlinks, including races."""
    parts = PurePosixPath(name).parts
    if not parts or PurePosixPath(name).is_absolute() or any(p in ('.', '..') for p in parts):
        raise ValueError('invalid workspace source path')
    parent = os.dup(root) if isinstance(root, int) else os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('workspace sources must be regular files')
            return stream.read()
    finally:
        os.close(parent)


def open_directory(root, name='.', *, create=False):
    """Walk beneath a trusted root using descriptors, never path symlinks."""
    parts = PurePosixPath(name).parts
    if PurePosixPath(name).is_absolute() or '..' in parts:
        raise ValueError('invalid workspace directory')
    descriptor = os.dup(root) if isinstance(root, int) else os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _directory(directory, workspace, *, create=False):
    directory = Path(directory)
    workspace = Path(workspace) if workspace is not None else directory.parent
    return open_directory(workspace, directory.relative_to(workspace).as_posix(), create=create)


def _write_new(directory, name, text):
    path = PurePosixPath(name)
    parent = open_directory(directory, str(path.parent), create=True)
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
    finally:
        os.close(parent)


def export(repository, directory, *, workspace=None):
    directory = Path(directory)
    sequence, program = repository.effective_snapshot()
    fd = _directory(directory, workspace, create=True)
    try:
        if os.listdir(fd):
            raise ValueError('export needs an empty directory; existing edits are preserved')
        hashes = {}
        for name, source in program.sources.items():
            if editable(name):
                if interface_step(name) is not None:
                    import yaml
                    document = load_yaml(source, yaml.SafeLoader)
                    implementation = document.get('implementation', {})
                    if 'source' in implementation:
                        suffix = {'datalog': 'dl', 'python': 'py', 'rust': 'rs'}[implementation['language']]
                        code_name = f'implementations/{PurePosixPath(name).stem}.{suffix}'
                        code = implementation.pop('source')
                        implementation['source_file'] = code_name
                        _write_new(fd, code_name, code)
                        hashes[code_name] = hashlib.sha256(code.encode()).hexdigest()
                        source = yaml.safe_dump(document, sort_keys=False)
                _write_new(fd, name, source)
                hashes[name] = hashlib.sha256(source.encode()).hexdigest()
        receipt = dict(sequence=sequence, revision=program.revision, files=hashes)
        _write_new(fd, 'BASE.json', json.dumps(receipt, indent=2) + '\n')
        return receipt
    finally:
        os.close(fd)


def diff(repository, directory, sequence, *, workspace=None):
    """Parse a complete file tree; unchanged clause IDs retain their log history."""
    directory = Path(directory)
    _, base = repository.effective_snapshot(at=sequence)
    sources = {name: text for name, text in base.sources.items() if not editable(name)}
    fd = _directory(directory, workspace)
    try:
        names = os.listdir(fd)
        if 'interfaces' in names:
            subdir = open_directory(fd, 'interfaces')
            try:
                names += ['interfaces/' + name for name in os.listdir(subdir)]
            finally:
                os.close(subdir)
        for name in names:
            if editable(name):
                source = read_source(fd, name)
                if interface_step(name) is not None:
                    import yaml
                    document = load_yaml(source, yaml.SafeLoader)
                    implementation = document.get('implementation', {}) if isinstance(document, dict) else {}
                    if 'source_file' in implementation:
                        if 'source' in implementation:
                            raise ValueError('implementation needs either source or source_file, not both')
                        code_name = implementation.pop('source_file')
                        if not isinstance(code_name, str) or not code_name.startswith('implementations/'):
                            raise ValueError('implementation source_file must be within implementations/')
                        code = read_source(fd, code_name)
                        inlined = _INLINED.get((source, code))
                        if inlined is MISSING:
                            implementation['source'] = code
                            inlined = _INLINED.put((source, code), yaml.safe_dump(document, sort_keys=False),
                                                   len(source) + 2 * len(code))
                        source = inlined
                sources[name] = source
    finally:
        os.close(fd)
    return diff_sources(repository, base, sources)


def diff_sources(repository, base, sources):
    """Validate a complete native source edit, retaining unchanged clause IDs."""
    candidate = load_program_sources(sources, rule_directory=repository.shipped_rules)
    from ..engine import assemble_pipeline
    assemble_pipeline(candidate)
    before = {c.identifier: c for c in base.items}
    after = {c.identifier: c for c in candidate.items}
    # Clause identities are content based. Moving an unchanged clause must
    # still remove its old ownership and add it under the new stage filename.
    moved = {i for i in before.keys() & after.keys() if before[i].source != after[i].source}
    edits = [RuleEdit('delete', rule_id=i) for i, c in before.items()
             if (i not in after or i in moved) and editable(c.source)]
    # Whole declaration patches precede clauses, with final validation performed
    # once by repository.extend. New interfaces and their consumers land together.
    for name in sorted(set(base.sources) | set(sources)):
        if interface_step(name) is not None and base.sources.get(name) != sources.get(name):
            text = sources.get(name, 'removed: true\n')
            if name in sources and name in base.sources:
                from ..steps import interface_patch
                import yaml
                kept = _PATCH_TEXTS.get((base.sources[name], text))
                if kept is MISSING:
                    old, new = interface_patch(base.sources[name]), interface_patch(text)
                    if any(old.get(k) != new.get(k) for k in ('phase', 'pass')):
                        raise ValueError('a stage identity is fixed; remove and declare a new stage explicitly')
                    if set(old) - set(new):
                        raise ValueError('spell removed interface fields with their explicit empty/default value')
                    patch = {k: v for k, v in new.items() if k not in ('step', 'pass') and old.get(k) != v}
                    # '' stands for "no field differs": nothing is patched.
                    kept = _PATCH_TEXTS.put((base.sources[name], text), yaml.safe_dump(patch) if patch else '',
                                            len(base.sources[name]) + 2 * len(text))
                if not kept:
                    continue
                text = kept
            edits.append(RuleEdit('interface', file=name, source=text))
    edits.extend(RuleEdit('add', file=c.source, source=doc_lines(c.doc) + c.text.strip())
                 for i, c in after.items() if (i not in before or i in moved) and editable(c.source))
    edits.extend(RuleEdit('edit', rule_id=i, source=doc_lines(c.doc) + c.text.strip())
                 for i, c in after.items() if i in before and i not in moved and editable(c.source) and c.doc != before[i].doc)
    return base, candidate, edits


def publish(repository, directory, sequence, *, workspace=None):
    before, candidate, edits = diff(repository, directory, sequence, workspace=workspace)
    if not edits:
        return dict(published=False, sequence=sequence, revision=before.revision, operations=0)
    entries = repository.extend(edits, expect_sequence=sequence)
    _, published = repository.effective_snapshot(at=entries[-1].sequence)
    # What others published after the exported base stands beside this diff (DESIGN 20.61); named, not merged.
    between = [entry.summary() for entry in repository.since(sequence) if entry.sequence < entries[0].sequence]
    return dict(published=True, base_sequence=sequence, sequence=entries[-1].sequence,
                revision=published.revision, operations=len(entries),
                **({'landed_since_base': between} if between else {}),
                evaluation='pending; publication does not imply correctness')


def set_aside(directory, stamp):
    """Move what a directory holds to ``<parent>/.earlier/<name>/<stamp>``, leaving it empty (DESIGN 20.48).

    A run starts clean: the drafts of earlier runs are preserved, out of the new run's way. Nothing is deleted.
    """
    import os
    import shutil
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    names = os.listdir(directory)
    if not names:
        return None
    target = directory.parent / '.earlier' / directory.name / str(stamp)
    target.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.move(str(directory / name), str(target / name))
    return target
