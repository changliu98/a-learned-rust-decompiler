"""Learner-authored reconstruction steps: whole-unit Rust rewrites, after selection and emission.

A step receives the complete Rust in hand (the emitted Rust, or what the step before it returned)
with the tables it declares, and returns the complete Rust with its statement spans, lineage and
item placements (DESIGN 20.224; contracts/reconstruction.md). The control name, the protocol ids,
the note schema and the receipt keep the word optimization: the contracts' revision and the
published steps hold them.
This module defines the boundary and records evidence. It contains no rewrite.
The original IR remains the recovery claim; the new text is judged by Rust and
the existing oracle, never certified equivalent by this protocol's validator.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import time

from ..steps import SubstepError
from ..emit.rust_spans import SPAN, ORIGIN, COLUMNS as SPAN_COLUMNS, validate_spans, validate_lineage, optimized_report
from ..emit.rust_items import RELATION as ITEM, COLUMNS as ITEM_COLUMNS, validate_items
from .optimization import (OptimizationPass, RECEIPT, RUNNER, ISOLATOR, _digest,
                           _json, environment_identity, measure, validate_source)

VERSION = 'rlcrafter.optimization.rust.v1'
SYNTAX_VERSION = 'rlcrafter.optimization.rust.v2'
VERSIONS = (VERSION, SYNTAX_VERSION)
SOURCE = 'rust_source'
NOTE = 'optimization_note'
# The schema word of an input that is a relation of the program: evidence, or what a relation stage of any
# phase declares as output. Its rows are the relation's own, whatever their columns (DESIGN 20.224).
EVIDENCE = 'relation'


def schemas():
    from ..emit.function_plan import COLUMNS
    evidence = dict(COLUMNS)
    return {**evidence, **SPAN_COLUMNS, **ITEM_COLUMNS, ORIGIN: ('function', 'node', 'source_node'),
            SOURCE: ('function', 'symbol', 'text'),
            NOTE: ('function', 'phase', 'message')}


def specification(value):
    required = {'protocol', 'language', 'source', 'inputs', 'outputs'}
    if set(value) != required or value['protocol'] not in VERSIONS or value['language'] not in ('datalog', 'python'):
        raise SubstepError(f'a reconstruction step needs protocol in {VERSIONS}, language datalog or python, source, inputs and outputs')
    normalized = {key: value[key] for key in ('protocol', 'language', 'source')}
    documented = set(schemas())
    for direction, available in (('inputs', (documented - {NOTE}) | {EVIDENCE}),
                                 ('outputs', {SOURCE, NOTE, SPAN, ORIGIN, ITEM})):
        bindings = value[direction]
        if (not isinstance(bindings, dict) or not bindings
                or any(not isinstance(n, str) or not n.isidentifier()
                       or not isinstance(s, str) or s not in available for n, s in bindings.items())):
            raise SubstepError(f'a reconstruction step\'s {direction} bind names to its documented column schemas'
                               + (f', or to {EVIDENCE!r} for a relation of the program' if direction == 'inputs' else ''))
        # A step reads one Rust and one plan; it may read several relations and several earlier lineages.
        several = (EVIDENCE, ORIGIN) if direction == 'inputs' else ()
        bound = [s for s in bindings.values() if s not in several]
        if len(set(bound)) != len(bound):
            raise SubstepError(f'a reconstruction step\'s {direction} bind a schema more than once')
        normalized[direction] = dict(sorted(bindings.items()))
    text = {SOURCE, SPAN, ITEM}
    for name, schema in normalized['inputs'].items():
        # The plan tables are the program's own relations and keep their names. The Rust, its spans and its
        # items are named by where they come from: the emitted Rust canonically, a step's by that step's names
        # (the stage set checks the chain, steps._step_faults). A relation is read under its own name.
        if schema not in text | {ORIGIN, EVIDENCE} and name != schema:
            raise SubstepError(f'a reconstruction step reads the function plan tables under their own names: '
                               f'{name!r} binds {schema}')
        if schema == EVIDENCE and name in documented:
            raise SubstepError(f'{name!r} has its own schema; a reconstruction step binds it as {name}, not as a relation')
        if schema != name and name in documented:
            raise SubstepError(f'{name!r} names the schema {name}; a reconstruction step cannot bind it as {schema}')
    for direction, required in (('inputs', {SOURCE, ITEM, SPAN}),
                                ('outputs', {SOURCE, ITEM, SPAN, ORIGIN})):
        missing = required - set(normalized[direction].values())
        if missing:
            raise SubstepError(f'a reconstruction step\'s {direction} miss required schemas: '
                               + ', '.join(sorted(missing)))
    if set(normalized['inputs']) & set(normalized['outputs']):
        raise SubstepError('a reconstruction step\'s outputs need distinct names; inputs are immutable')
    if normalized['language'] == 'python':
        validate_source(normalized['source'])
    else:
        from .datalog_reconstruction import step_program
        step_program(normalized)
    return normalized


def validate(tables, bindings, direction, *, check_deadline=None):
    """Validate the wire contract, not Rust syntax, types or equivalence."""
    from ..pipeline import budget
    if not isinstance(tables, dict) or set(tables) != set(bindings):
        raise SubstepError(f'reconstruction step {direction} must contain exactly its declared tables')
    available, normalized = schemas(), {}
    for name, schema in bindings.items():
        rows = tables[name]
        if not isinstance(rows, (list, tuple)):
            raise SubstepError(f'reconstruction step {direction} {name}: expected an array of rows')
        checked, seen, units = [], set(), set()
        columns = available.get(schema)  # None for a relation of the program: its rows keep their own columns
        for row in budget.checked(rows):
            if check_deadline is not None:
                check_deadline()
            if (not isinstance(row, (list, tuple)) or (columns is not None and len(row) != len(columns))
                    or any(v is not None and type(v) not in (str, int, bool) for v in row)):
                raise SubstepError(f'reconstruction step {direction} {name}: expected scalar columns '
                                   f'{columns if columns is not None else "of relation " + name}')
            key = _json(row)
            if key in seen:
                raise SubstepError(f'reconstruction step {direction} {name}: duplicate row')
            seen.add(key)
            if schema in (SOURCE, NOTE):
                if (type(row[0]) not in (int, str) or any(not isinstance(v, str) or not v.strip() for v in row[1:])):
                    raise SubstepError(f'reconstruction step {direction} {name}: invalid function identity or empty text')
                try:
                    for value in row:
                        if isinstance(value, str):
                            value.encode('utf-8')
                except UnicodeEncodeError:
                    raise SubstepError(f'reconstruction step {direction} {name}: text must be valid UTF-8') from None
                if schema == SOURCE:
                    unit = _json(row[0])
                    if unit in units:
                        raise SubstepError(f'reconstruction step {direction}: duplicate function {row[0]!r}')
                    units.add(unit)
            checked.append((key, tuple(row)))
        # One table per schema, except what a step may read several of: those are checked and not kept here.
        if schema != EVIDENCE and not (direction == 'input' and schema == ORIGIN):
            normalized[schema] = tuple(row for _key, row in sorted(checked))
    return normalized


def validate_output(output, snapshot, spec, before, *, check_deadline=None):
    after = validate(output, spec['outputs'], 'output', check_deadline=check_deadline)
    if {_json(row[:2]) for row in before[SOURCE]} != {_json(row[:2]) for row in after[SOURCE]}:
        raise SubstepError('a reconstruction step must preserve exactly the function identities and callable symbols')
    functions = {_json(row[0]) for row in before[SOURCE]}
    if ITEM not in before or ITEM not in after:
        raise SubstepError('a reconstruction step requires rust_emit_item input and output')
    for table in (before, after):
        if any(_json(r[0]) not in functions for r in table[ITEM]):
            raise SubstepError('rust_emit_item: foreign function outside source snapshot')
        for f, symbol, text in table[SOURCE]:
            validate_items([r for r in table[ITEM] if _json(r[0]) == _json(f)], f, text, symbol)
    if any(_json(row[0]) not in functions for row in after.get(NOTE, ())):
        raise SubstepError('a reconstruction step\'s note names a function outside its source snapshot')
    if True:
        if SPAN not in before or not {SPAN, ORIGIN} <= after.keys():
            raise SubstepError('a reconstruction step requires rust_emit_span input and '
                               'rust_emit_span plus rust_emit_origin output, including unchanged source')
        for name, rows in ((SPAN, before[SPAN]), (SPAN, after[SPAN]), (ORIGIN, after[ORIGIN])):
            if any(_json(row[0]) not in functions for row in rows):
                raise SubstepError(f'{name}: foreign function outside the source snapshot')
        original = {_json(f): text for f, _, text in before[SOURCE]}
        for f, _, text in after[SOURCE]:
            rows = lambda table: [row for row in table if _json(row[0]) == _json(f)]
            source_nodes = validate_spans(rows(before[SPAN]), f, original[_json(f)])
            nodes = validate_spans(rows(after[SPAN]), f, text)
            validate_lineage(rows(after[ORIGIN]), f, nodes, source_nodes)
    return {name: [list(row) for row in after[schema]] for name, schema in spec['outputs'].items()}


def reading(text):
    from ..oracle.rust_reading import counts
    return {'lines': len(text.splitlines()), **counts(text)}


class RustOptimizationPass(OptimizationPass):
    @property
    def placement(self):
        return ['selected_rust', 'oracle']

    @property
    def execution_identity(self):
        from ..limits import get
        from ..emit.rust_syntax import SERVICE
        files = [Path(__file__), Path(__file__).with_name('optimization.py'),
                 Path(__file__).with_name('optimization_evidence.py')]
        spec = self.spec
        if spec['language'] == 'datalog':
            from . import datalog_reconstruction
            from ..engine import engine, flowlog_interp_backend, incremental
            files.extend(Path(module.__file__) for module in (datalog_reconstruction, engine, flowlog_interp_backend, incremental))
        else:
            files.extend((RUNNER, ISOLATOR, SERVICE))
        return _digest({'protocol': spec['protocol'], 'implementation': spec, 'schemas': schemas(),
                        'framework': [hashlib.sha256(path.read_bytes()).hexdigest() for path in files],
                        'environment': environment_identity(),
                        'limits': {k: get('optimization.' + k) for k in ('seconds', 'memory_mib')}})

    def run(self, view):
        # Registered for interface validation and identity, but never executed
        # against pre-selection facts. Decompiler calls apply after assembly.
        return 0

    def apply(self, emissions, knowledge, *, revision, source, input_digest, earlier=None):
        """Run this step on the Rust in hand: the emitted Rust, or what the step before it returned.

        ``earlier`` holds the lineage tables the steps before this one returned, by the names they
        returned them under; this step's own is added to it. A step reads them as declared inputs.
        """
        from ..engine import EngineError
        from ..engine.provenance import Derivation, fact_id
        from ..limits import get
        from ..pipeline import budget
        from . import optimization_evidence

        units = [unit for unit in emissions if unit.emitted and unit.language == 'rust']
        if not units:
            return tuple(emissions), ()
        started, spec = time.monotonic(), self.spec
        source_spans = [[unit.function, row['node'], row['start'], row['end']]
                        for unit in units for row in unit.function_plan.get('rust_emission', {}).get('nodes', ())]
        source_items = [[unit.function, row['item'], row['scope'], row['start'], row['end']]
                        for unit in units for row in unit.rust_items.get('items', ())]
        earlier = {} if earlier is None else earlier

        def table(name, schema):
            # The Rust, its spans and its items are the ones in hand, under whatever name the step reads
            # them by (the stage set admits one chain, steps._step_faults); an earlier step's lineage is
            # what that step returned; everything else is a relation of the evaluated program.
            if schema == SOURCE:
                return [[unit.function, unit.symbol, unit.text] for unit in units]
            if schema == SPAN:
                return source_spans
            if schema == ITEM:
                return source_items
            if schema == ORIGIN:
                return earlier[name]
            return knowledge.rows(name)

        snapshot = {name: sorted(table(name, schema), key=_json) for name, schema in spec['inputs'].items()}
        identity = self.execution_identity
        receipt = dict(protocol=spec['protocol'], pass_name=self.name, placement=self.placement, revision=revision,
                       source=source, program_input_digest=input_digest,
                       implementation_sha256=identity, input_sha256=_digest(snapshot), seed=0,
                       source_sha256=hashlib.sha256(spec['source'].encode()).hexdigest(),
                       inputs=spec['inputs'], outputs=spec['outputs'], environment=environment_identity(),
                       limits={k: get('optimization.' + k) for k in ('seconds', 'memory_mib')},
                       language=spec['language'],
                       validation='unit identities; FunctionPlan also checks statement IDs, exact source spans and lineage; types and equivalence are not established',
                       ir_scope='recovery IR and its validation describe the input to source optimization')
        # The same receipt field names as the legacy pass and its export tool.
        receipt['pass'] = receipt.pop('pass_name')
        if spec['language'] == 'python':
            receipt['python_flags'] = ['-P', '-s']
        timing = receipt['timing'] = {'snapshot_seconds': time.monotonic() - started}
        job = dict(protocol=spec['protocol'], language=spec['language'], source=spec['source'], snapshot=snapshot,
                   outputs=spec['outputs'], seed=0, limits=receipt['limits'])
        saved, warnings = None, ()
        try:
            encoded = _json(job)
            saved = optimization_evidence.capture(encoded, receipt)
            try:
                output, isolation, digest = measure(job, spec, encoded=encoded, timing=timing,
                                                    check_deadline=budget.check, artifacts=saved)
                receipt.update(status='validated', isolation=isolation, output_sha256=digest, replay_runs=1)
            except (SubstepError, OSError, ValueError) as error:
                receipt.update(status='failed', error=str(error))
                if not get('optimization.fail_open'):
                    raise EngineError(f'reconstruction step {self.name!r}: {_json(receipt)}') from None
                # Skip a rejected rewrite explicitly, retaining the already
                # validated original source and its IDs; never repair its map.
                before = validate(snapshot, spec['inputs'], 'input', check_deadline=budget.check)
                restored = {SOURCE: list(before[SOURCE]), SPAN: source_spans, ITEM: source_items,
                            ORIGIN: [[f, node, node] for f, node, _, _ in source_spans]}
                output = {name: restored.get(schema, [])
                          for name, schema in spec['outputs'].items()}
                receipt.update(status='skipped_after_failure', output_sha256=_digest(output))
                warnings = (f'reconstruction step {self.name!r} failed and was skipped: {error}',)

            tables = {schema: output[name] for name, schema in spec['outputs'].items()}
            earlier.update({name: [list(row) for row in output[name]]
                            for name, schema in spec['outputs'].items() if schema == ORIGIN})
            texts = {_json(function): text for function, _symbol, text in tables[SOURCE]}
            changes = {}
            for unit in units:
                budget.check()
                text = texts[_json(unit.function)]
                changes[_json(unit.function)] = dict(function=unit.function, symbol=unit.symbol,
                    change='unchanged' if unit.text == text else 'changed',
                    before_sha256=hashlib.sha256(unit.text.encode()).hexdigest(),
                    after_sha256=hashlib.sha256(text.encode()).hexdigest(),
                    before=reading(unit.text), after=reading(text), input_emission_counts=dict(unit.counts),
                    notes=[dict(phase=phase, message=message) for function, phase, message in tables.get(NOTE, ())
                           if _json(function) == _json(unit.function)])
            receipt['units'] = list(changes.values())
            timing['total_seconds'] = time.monotonic() - started
            # The witness names facts the knowledge base holds: the rows of the plan tables and of every
            # declared relation and, for the step that reads the emitted Rust, its statement spans and item
            # placements. The Rust, spans, items and lineage a later step reads are runtime tables of the
            # steps before it, not facts; their receipts are cited through the lines below (DESIGN 20.224).
            held = [name for name, schema in spec['inputs'].items()
                    if schema not in (SOURCE, ORIGIN) and (schema not in (SPAN, ITEM) or name == schema)]
            parents = {fact_id(name, tuple(row)) for name in held for row in snapshot[name]}
            # A single source fact can spell thousands of lines. Its identity
            # belongs to this set once, so do not serialize and hash the whole
            # source again for every line. Keep scalar types in the key: True
            # and 1 have different fact identities despite Python equality.
            seen_parents = set()
            for unit in units:
                for _line, relation, row in budget.checked(unit.lines):
                    key = (relation, tuple((type(value), value) for value in row))
                    if key not in seen_parents:
                        parents.add(fact_id(relation, row))
                        seen_parents.add(key)
            marker = (receipt['input_sha256'], identity, receipt['output_sha256'])
            knowledge.add(RECEIPT, *marker, provenance=Derivation('optimization', source=self.name,
                          parents=tuple(sorted(parents)), detail=_json(receipt), revision=revision))
            result = []
            for unit in emissions:
                change = changes.get(_json(unit.function)) if unit.emitted and unit.language == 'rust' else None
                if change is None:
                    result.append(unit)
                    continue
                text = texts[_json(unit.function)]
                # Original emission-graph node/leaf counts do not describe the
                # rewritten source. Keep them in the explicitly scoped receipt.
                from ..emit import count_casts
                counts = {'lines': len(text.splitlines()), 'casts': count_casts(text)}
                plan = unit.function_plan
                items = unit.rust_items
                if items and receipt['status'] == 'validated':
                    items = validate_items([r for r in tables[ITEM] if _json(r[0]) == _json(unit.function)],
                                           unit.function, text, unit.symbol)
                if plan and receipt['status'] == 'validated':
                    nodes = {node: dict(node=node, start=start, end=end)
                             for f, node, start, end in tables[SPAN] if _json(f) == _json(unit.function)}
                    source_nodes = {row['node'] for row in plan['rust_emission']['nodes']}
                    lineage = validate_lineage([row for row in tables[ORIGIN] if _json(row[0]) == _json(unit.function)],
                                               unit.function, nodes, source_nodes)
                    plan = optimized_report(plan, nodes, lineage)
                # The record of the last step applied, with one entry per step so far: what entered and
                # what left each of them, in order (DESIGN 20.224).
                steps = [*unit.optimization.get('steps', ()),
                         dict(step=self.name, status=receipt['status'], change=change['change'],
                              before=change['before'], after=change['after'])]
                result.append(replace(unit, text=text, counts=counts,
                    lines=tuple((line, RECEIPT, marker) for line in range(1, len(text.splitlines()) + 1)),
                    function_plan=plan, rust_items=items,
                    optimization={key: value for key, value in receipt.items() if key != 'units'} | change
                                 | {'steps': steps}))
            return tuple(result), warnings
        except BaseException as error:
            if receipt.get('status') != 'failed':
                receipt.update(status='failed', error=str(error))
            if isinstance(error, (SubstepError, OSError, ValueError)):
                raise EngineError(f'reconstruction step {self.name!r}: {_json(receipt)}') from None
            raise
        finally:
            timing['total_seconds'] = time.monotonic() - started
            optimization_evidence.finish(saved, receipt)
