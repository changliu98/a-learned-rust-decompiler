"""Workspace references to inputs in a verified, read-only training bundle.

The workspace quota measures writable experiment files. Corpus bytes already
live in the immutable bundle; target labels are views of those bytes, not
independent copies of a whole ELF. This module does not alter rule inputs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..training_bundle import BundleError, digest, inside, relative

SCHEMA = 'rlcrafter.toolchain-input-references.v1'
MARKER = '.input.json'
INPUT_NAMES = ('input.elf', 'input.unstripped.elf')


def marker_references(value: object) -> dict[str, str]:
    """Read explicit input paths, including the old copy-layout marker."""
    if isinstance(value, dict) and value.get('schema') == SCHEMA:
        refs = value.get('references', {})
        if not isinstance(refs, dict):
            return {}
        return {k: v for k, v in refs.items() if isinstance(k, str) and isinstance(v, str)}
    if isinstance(value, list):
        refs = {}
        for row in value:
            if not isinstance(row, list) or len(row) != 3:
                continue
            label, stripped, twin = row
            if not isinstance(label, str) or label in ('', '.', '..') or Path(label).name != label or '\\' in label:
                continue
            for name, source in zip(INPUT_NAMES, (stripped, twin)):
                if isinstance(source, str) and source:
                    refs[f'inputs/{label}/{name}'] = source
        return refs
    if isinstance(value, dict):
        return {name: value[key] for name, key in zip(INPUT_NAMES, ('stripped', 'unstripped'))
                if isinstance(value.get(key), str) and value[key]}
    return {}


def admitted_reference(source: str, inventory: dict[str, str]) -> tuple[str, str]:
    """Accept only an inventoried data file, never an arbitrary absolute path."""
    path = Path(source)
    try:
        rel = relative(path.relative_to('/training').as_posix()).as_posix()
    except (ValueError, BundleError):
        raise BundleError(f'toolchain input is outside the training bundle: {source}') from None
    if rel.startswith('app/') or rel not in inventory:
        raise BundleError(f'toolchain input is not an admitted data file: {source}')
    return '/training/' + rel, inventory[rel]


def workspace_target(workspace: Path, name: str) -> Path:
    """Do not traverse an agent-created directory link when placing a view."""
    path = relative(name)
    cursor = workspace
    for part in path.parts[:-1]:
        cursor /= part
        if cursor.is_symlink():
            raise BundleError(f'toolchain input directory is a symlink: {cursor}')
        cursor.mkdir(exist_ok=True)
    return workspace / path


def input_location(name: str) -> bool:
    try:
        path = relative(name)
        return path.name in INPUT_NAMES and (len(path.parts) == 1 or
                (len(path.parts) == 3 and path.parts[0] == 'inputs'))
    except (ValueError, BundleError):
        return False


def place_references(workspace: Path, references: dict[str, str], inventory: dict[str, str],
                     *, again: bool = False) -> dict:
    """Upgrade byte-identical staged copies; retain changed files unless refreshed.

    Call only after require_training_runtime has verified the bundle and its
    read-only mount. No directory is blanket-exempted from quota accounting.
    """
    marker = workspace / MARKER
    if marker.is_symlink():
        raise BundleError('toolchain input marker cannot be a symlink')
    try:
        previous = marker_references(json.loads(marker.read_text()))
    except (OSError, ValueError):
        previous = {}
    if not all(input_location(name) for name in references):
        raise BundleError('toolchain input reference has an invalid workspace location')
    admitted = {name: admitted_reference(source, inventory) for name, source in references.items()}
    placed, modified, removed = [], [], []

    def unchanged(target: Path, source: str) -> bool:
        try:
            source, _ = admitted_reference(source, inventory)
            if target.is_symlink():
                return os.readlink(target) == source
            return (target.is_file() and target.stat().st_size == Path(source).stat().st_size
                    and target.read_bytes() == Path(source).read_bytes())
        except (BundleError, OSError):
            return False

    for name, (source, checksum) in admitted.items():
        target = workspace_target(workspace, name)
        if target.is_symlink() and os.readlink(target) == source:
            continue
        exists = target.exists() or target.is_symlink()
        if exists and not again:
            # Preserve local experiments, including redirected links. Only a
            # provably unchanged framework input is converted automatically.
            if not (unchanged(target, source) or
                    (name in previous and unchanged(target, previous[name]))):
                modified.append(name)
                continue
        if exists:
            if target.is_dir() and not target.is_symlink():
                raise BundleError(f'toolchain input path is a directory: {name}')
            target.unlink()
        target.symlink_to(source)
        placed.append(name)
    for name, source in previous.items():
        if name in admitted or not input_location(name):
            continue
        target = workspace_target(workspace, name)
        # Rotating a draw removes only the exact old reference; user files and
        # modified copies remain. No recursive workspace/input-tree deletion.
        if unchanged(target, source):
            target.unlink()
            removed.append(name)
    data = dict(schema=SCHEMA, references={name: source for name, (source, _) in admitted.items()})
    temporary = marker.with_name(marker.name + '.pending')
    if temporary.exists() or temporary.is_symlink():
        raise BundleError('toolchain input marker temporary path already exists')
    try:
        with temporary.open('x') as stream:
            json.dump(data, stream, sort_keys=True)
            stream.write('\n')
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)
    unique = sorted({source for source, _ in admitted.values()})
    return dict(placed=placed, modified=modified, removed=removed,
                unique_input_files=len(unique), input_bytes=sum(Path(source).stat().st_size for source in unique),
                storage='read-only training-bundle references')


def migration_references(state: Path, old_inventory: dict, new_inventory: dict,
                         *, old_root: Path = Path('/training'), new_root: Path = Path('/training')) -> dict:
    """Candidates for compact migration; the copier must verify each file hash.

    A workspace marker is evidence of an intended location, never authority to
    exclude arbitrary bytes. Both bundle inventories must name the same file.
    """
    candidates = {}
    for marker in state.glob('*/toolchain/*/.input.json'):
        try:
            checked = inside(state, marker.relative_to(state).as_posix())
            refs = marker_references(json.loads(checked.read_text()))
        except (OSError, ValueError, BundleError):
            continue  # Unknown or modified metadata is copied conservatively.
        for name, source in refs.items():
            try:
                if not input_location(name):
                    continue
                path = relative(name)
                source, _ = admitted_reference(source, old_inventory)
                rel = Path(source).relative_to('/training').as_posix()
                if rel not in new_inventory or (old_root / rel).read_bytes() != (new_root / rel).read_bytes():
                    continue
                target = inside(state, (marker.parent / path).relative_to(state).as_posix())
                if target.is_file():
                    candidates[target.relative_to(state).as_posix()] = dict(target=source, sha256=digest(old_root / rel))
            except (OSError, ValueError, BundleError):
                continue
    return candidates
