"""Atomic native file edits, usable by the learner or a stopped operator session.

This interface edits learned sources; it provides no implementation or recovery
defaults. Offline calls never launch a learner, clear STOP or claim evaluation.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .workspace.files import editable, diff_sources


def prepare(repository, files, expect_sequence):
    if type(expect_sequence) is not int or expect_sequence < 0:
        raise ValueError('edit_pipeline requires a nonnegative expect_sequence')
    sequence, base = repository.effective_snapshot()
    if sequence != expect_sequence:
        raise ValueError(f'edit_pipeline expected sequence {expect_sequence}; current is {sequence}')
    if not isinstance(files, dict) or not files:
        raise ValueError('edit_pipeline files must map source paths to text or null (removal)')
    sources = dict(base.sources)
    for name, source in files.items():
        if not isinstance(name, str) or not editable(name) or not (source is None or isinstance(source, str)):
            raise ValueError(f'edit_pipeline invalid source edit: {name!r}')
        if source is None:
            if name not in sources:
                raise ValueError(f'cannot remove absent source {name}')
            del sources[name]
        else:
            sources[name] = source
    before, _requested, edits = diff_sources(repository, base, sources)
    # Preview the same transaction publication will apply, including native
    # source normalization and clause ownership, not just the requested tree.
    if edits:
        from .rulebase.overlay import RuleOverlay
        from .rulebase.repository import program_base_revision
        overlay = RuleOverlay(before, base_revision=program_base_revision(repository.shipped_rules))
        overlay.stage_all(edits)
        return before, overlay.program, edits
    return before, before, edits


def edit_pipeline(repository, *, files, expect_sequence, preview=False, export=None):
    if type(preview) is not bool:
        raise ValueError('preview must be boolean')
    if export is not None and not preview:
        raise ValueError('candidate export requires preview=true')
    before, candidate, edits = prepare(repository, files, expect_sequence)
    sequence = expect_sequence
    published = False
    if preview and edits:
        staged = repository.extend(edits, expect_sequence=expect_sequence, dry_run=True)
        if staged[-1].revision != candidate.revision:
            raise ValueError('publication preview changed while validating; refresh the expected sequence')
    if not preview and edits:
        entries = repository.extend(edits, expect_sequence=expect_sequence)
        sequence = entries[-1].sequence
        _, candidate = repository.effective_snapshot(at=sequence)
        published = True
    if export is not None:
        # Native preview exports to a new directory; it never edits an existing draft.
        directory = Path(export)
        directory.mkdir(parents=True, exist_ok=False)
        for name, source in candidate.sources.items():
            if editable(name):
                path = directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source)
    return dict(tool='edit_pipeline', published=published, preview=preview,
                base_sequence=expect_sequence, base_revision=before.revision,
                sequence=sequence, staged_rules=sequence, revision=candidate.revision, operations=len(edits),
                files=sorted(files), evaluation='not implied by publication')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--track', required=True)
    parser.add_argument('--request', required=True, help='native tool call JSON: name and arguments')
    parser.add_argument('--export', help='new directory for a preview candidate')
    args = parser.parse_args()
    request = json.loads(Path(args.request).read_text())
    if set(request) != {'name', 'arguments'} or request['name'] != 'edit_pipeline':
        raise ValueError('this offline interface accepts edit_pipeline only')
    from .rulebase.repository import RuleRepository
    from .input_kind import STEP_DIRECTORY
    repository = RuleRepository(Path(args.repository), STEP_DIRECTORY, track=args.track)
    from .engine.publication_check import PublicationCheck
    repository.publication_check = PublicationCheck(evaluation_mode='partitioned')
    response = edit_pipeline(repository, **request['arguments'], export=args.export)
    print(json.dumps(response, indent=2))


if __name__ == '__main__':
    main()
