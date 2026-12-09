"""Revision-bound orientation from published declarations and attributed edits.

No model call, evaluation, inferred recovery algorithm or private workspace is
involved. History is contribution evidence, never ownership or measured quality.
"""
from __future__ import annotations

from collections import Counter
import threading

from ..engine import assemble_pipeline
from ..engine.engine import parse_program_source
from ..steps import filed_stage, interface_step


class PublicationIndex:
    """Resolve edit/delete IDs back to their files without replaying the pipeline.

    Parse only newly appended source, using the parser's existing identities.
    An unknown historical ID remains unattributed; it is never guessed from a
    track's topic. This index lives only in the current worker process.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.entries = ()
        self.files = {}
        self.rows = []

    def update(self, entries):
        with self.lock:
            return self._update(entries)

    def _update(self, entries):
        entries = tuple(entries)
        if entries[:len(self.entries)] != self.entries:
            self.entries, self.files, self.rows = (), {}, []
        for entry in entries[len(self.entries):]:
            edit = entry.edit
            file = edit.file or self.files.get(edit.rule_id, '')
            self.rows.append(dict(sequence=entry.sequence, track=entry.track,
                                  operation=edit.operation, file=file,
                                  scope='input' if (entry.rule_id or edit.rule_id).startswith('reader:') else 'stage'))
            if edit.operation in {'add', 'edit'}:
                for group in parse_program_source(file or 'history.dl', edit.source):
                    for clause in group:
                        self.files[clause.identifier] = file
        self.entries = entries
        return tuple(self.rows)


def overview(repository, *, track, layout=None, started=None, snapshot=None):
    """One immutable published prefix, its graph, and this track's contributions."""
    sequence, program = snapshot or repository.effective_snapshot()
    entries = repository.entries()[:sequence]
    index = getattr(repository, '_overview_publications', None)
    if index is None:
        index = repository._overview_publications = PublicationIndex()
    rows = index.update(entries)
    stages = assemble_pipeline(program)
    names = {stage.name for stage in stages}
    by_track, by_stage = {}, {}
    since = (started or {}).get('sequence')
    for row in rows:
        who = row['track']
        if row['scope'] == 'input':
            stage = 'input loaders'
        else:
            stage = (interface_step(row['file']) or filed_stage(row['file'], names)
                     if row['file'] else '(unresolved historical file)')
        stage = stage or 'base'
        author = by_track.setdefault(who, dict(operations=0, this_run=0, first_sequence=row['sequence'],
                                               last_sequence=row['sequence']))
        author['operations'] += 1
        author['last_sequence'] = row['sequence']
        in_run = since is not None and row['sequence'] > since
        author['this_run'] += int(in_run)
        authors = by_stage.setdefault(stage, {})
        contribution = authors.setdefault(who, dict(operations=Counter(), this_run=0,
                                                     first_sequence=row['sequence'], last_sequence=row['sequence']))
        contribution['operations'][row['operation']] += 1
        contribution['this_run'] += int(in_run)
        contribution['last_sequence'] = row['sequence']
    graph = []
    for stage in stages:
        step = stage.substep
        graph.append(dict(name=stage.name or 'base', guideline=step.guideline if step else '',
            phase=step.step if step else '', role=step.role if step else 'analysis',
            group=step.group if step else '', representation=step.representation if step else '',
            after=[name or 'base' for name in stage.after],
            consumers=[other.name or 'base' for other in stages if stage.name in other.after],
            inputs=list(step.inputs) if step else [], outputs=list(step.outputs) if step else [],
            vocabulary=list(step.vocabulary) if step else [], control=step.control if step else 'fixpoint',
            placement=getattr(step, 'placement', None),
            clauses=len(stage.program.clauses), functions=len(stage.program.functions),
            contributions=by_stage.get(stage.name or 'base', {})))
    readers = [dict(reader_id=reader.identifier, scope='input', file=reader.source,
                    relations={name: list(columns) for name, columns in reader.relations},
                    consumers=[stage.name for stage in stages if stage.substep is not None
                               and set(stage.substep.inputs).intersection(reader.relation_names)])
               for reader in program.readers]
    team = {lane['track']: {key: lane.get(key, '') for key in ('name', 'topic')}
            for lane in (layout or {}).get('lanes', ())}
    return dict(sequence=sequence, revision=program.revision, your_track=track, team=team,
        representation_steps=[row['name'] for row in graph if row['role']=='step'],
        analysis_groups={group: [row['name'] for row in graph if row['role']=='analysis' and row['group']==group]
                         for group in sorted({row['group'] for row in graph if row['role']=='analysis'})},
        run_start_sequence=since, publications=by_track, pipeline=graph, readers=readers,
        input_contributions=by_stage.get('input loaders', {}),
        your_changes={name: dict(**authors[track], present=name in names or (name == 'base' and '' in names)
                                or (name == 'input loaders' and bool(readers)))
                      for name, authors in by_stage.items() if track in authors},
        note='Purposes are learner declarations; operations are historical contributions, not current ownership '
             'or proof of working output. Deleted/replaced work remains counted. Measurements have their own '
             'revision and scope. Consumers lists name declared stages; trusted output contracts can also '
             'consume terminal stages. Readers load inputs before the stage graph. Full edits: '
             'read_rules(since=...). Current code: read_rules().')
