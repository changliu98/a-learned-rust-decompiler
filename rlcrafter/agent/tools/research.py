"""Evidence tools: the tool schema, the calling contract, contextual compilation and bounded fragments."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from pathlib import Path

from ..errors import LLMError
from ..judge import CONTEXT_PROBES
from ...emit import LevelEmission
from .source import _cargo_source


class ResearchTools:
    def rust_syntax(self, request):
        """Parse exact source or construct metadata from explicitly supplied links."""
        from ...emit.rust_syntax import query
        try:
            return query(request)
        except (OSError, ValueError) as error:
            raise LLMError(f'rust_syntax: {error}') from error

    def inspect_pipeline(self, directory=None, sequence=None, stage=None, function=None):
        """Evaluate an immutable candidate through the production input boundary."""
        if directory is None:
            if sequence is not None:
                raise LLMError('sequence is the exported base and requires directory')
            sequence, program = self.repository.effective_snapshot()
        else:
            from ...workspace import files
            if type(sequence) is not int or sequence < 0:
                raise LLMError('candidate inspection requires its exported base sequence')
            root = getattr(self, 'inspection_workspace', None)
            if root is None:
                root = self._workspace().workspaces[self.repository.track]
            path = files.contained(root, directory)
            _, program, _ = files.diff(self.repository, path, sequence, workspace=root)
        result = self._function_decompiler(program).inspect(self._binary_input(function), stage=stage)
        return dict(result, sequence=sequence, candidate=directory is not None,
                    published=False, active_episode_changed=False)

    def read_tool_schema(self, name=None):
        from ..schema import _tool_schemas_for
        offered = getattr(self, 'offered_tool_schemas', None) or _tool_schemas_for(False)
        if name is None:
            return {'tools': [dict(name=s['function']['name'],
                                  required=s['function']['parameters'].get('required', []),
                                  summary=s['function']['description'].split('. ',1)[0]) for s in offered],
                    'note': 'read_tool_schema(name=...) returns the complete current schema of one tool.'}
        for item in offered:
            if item['function']['name'] == name:
                return item
        raise LLMError(f'No offered tool named {name!r}')

    def read_contract(self, function=None):
        from ...toolchain import rust_toolchain
        name, record, level = self._source_record(function)
        build = record.build(level)
        common = dict(schema='rlcrafter.call-contract.v1', function=name, record=record.identifier,
                      optimization=level, entry=build.entry, toolchain=rust_toolchain(),
                      signature=record.signature, scope='training source-level contextual replacement',
                      nominal_types='Compiler-checked original Rust types; register widths do not determine them.',
                      bridges='No inferred pointer/reference, ownership or aggregate conversion. Write explicit '
                              'adapters inside the candidate and state validity, lifetime and ownership assumptions.',
                      evidence='Source and unstripped references supervise learning only; replay uses the stripped ELF.')
        if record.cargo is None:
            return {**common, 'placement': 'standalone corpus harness with recorded prelude and tests',
                    'prelude': record.prelude, 'note': 'read_source states the exact build recipe; compile_rust checks a standalone candidate.'}
        from ...oracle.cargo import bind_candidate
        root, source, location = _cargo_source(record)
        context = record.cargo
        try:
            parsed = bind_candidate(source, context, LevelEmission('rust','rust',name,
                                    text=context['original'],symbol=record.name))
        except (OSError,ValueError) as error:
            raise LLMError(f'cannot inspect the contextual binding: {error}') from None
        return {**common, 'location':location, 'package':context['package'], 'owner':context.get('owner'),
                'binding': {k:v for k,v in parsed.items() if k not in ('replacement','source','candidate')},
                'features':context.get('features',[]), 'opt_level':build.opt_level,
                'overflow_checks':build.overflow_checks,
                'target_tests':list(record.reference(level).cases),
                'placement_rules': {
                    'same_name':'unchanged item replaces the original in its exact module or impl',
                    'module':'a different symbol is an unchanged sibling item called by the original signature',
                    'inherent_impl':'a different symbol is a sibling associated function or method, called through Self',
                    'trait_impl':'a different symbol is a local free function; use an explicit receiver parameter, not &self',
                    'privacy':'original module and impl visibility; private fields remain subject to ordinary Rust privacy',
                    'wrapper':'retains original signature and attributes; never repairs the candidate'},
                'attributes': {
                    'prepared_source':context['original'].split('fn ',1)[0],
                    'original_before_preparation':'not separately recorded; do not claim every prepared attribute was upstream',
                    'preparation_policy':'inline(never) and unique export_name may have been injected to retain targets and ABI',
                    'candidate':'unchanged candidate attributes; use read_attributes to inspect syntax',
                    'wrapper':'original prepared signature attributes, when a wrapper is required',
                    'identifiability':'test agreement does not recover an original spelling or justify unsafe'},
                'compile_probe':'compile_in_context compiles this contextual binding without executing tests; '
                                'items accepts the same item/scope/start/end placements as emitted rust_emit_item rows'}

    def compile_in_context(self, source, symbol, function=None, items=None):
        from ...oracle.cargo import check_cargo
        if not isinstance(source,str) or not isinstance(symbol,str):
            raise LLMError('source must be Rust text and symbol an identifier')
        name,record,level = self._source_record(function)
        if record.cargo is None:
            raise LLMError('this record is standalone; use compile_rust with its read_source prelude and recipe')
        placements = None
        if items is not None:
            from ...emit.rust_items import validate_items
            from ...steps import SubstepError
            if (not isinstance(items, list) or any(not isinstance(item, dict)
                    or set(item) != {'item', 'scope', 'start', 'end'} for item in items)):
                raise LLMError('items must be an array of {item, scope, start, end} objects; spans are UTF-8 bytes')
            try:
                placements = validate_items(
                    [(name, item['item'], item['scope'], item['start'], item['end']) for item in items],
                    name, source, symbol)
            except SubstepError as error:
                raise LLMError(str(error)) from None
        judge = self.decompiler.oracle
        # Under the judge's run directory, whose retention prune skips a run a check holds (DESIGN 20.56).
        outcome = check_cargo(LevelEmission('rust','rust',name,text=source,symbol=symbol,
                                           rust_items=placements), record.reference(level),
                              root=Path(judge.directory)/CONTEXT_PROBES, timeout_seconds=judge.timeout,
                              case_seconds=judge.oracle.case_seconds,
                              compile_only=True)
        return dict(function=name, optimization=level, candidate_sha256=hashlib.sha256(source.encode()).hexdigest(),
                    artifact_sha256=hashlib.sha256(json.dumps(
                        [source, symbol, placements], sort_keys=True).encode()).hexdigest(),
                    rust_items=placements,
                    compile_status=outcome.compile_status, test_status='not_requested',
                    acceptance=False, result=asdict(outcome))

    def check_fragment(self, source, start, exits, witnesses, outputs, function=None, max_steps=256):
        from ...oracle.fragments import compare_fragment
        name,record,level = self._source_record(function)
        build = record.build(level)
        try:
            result = compare_fragment(build.elf,build.entry,source=source,start=start,exits=exits,
                witnesses=witnesses,outputs=outputs,max_steps=max_steps,
                root=Path(self.repository.directory).parent/'fragment-observations')
        except (ValueError,TypeError,KeyError,OSError) as error:
            raise LLMError(f'fragment observation refused: {error}') from None
        result.update(function=name,optimization=level)
        return result
