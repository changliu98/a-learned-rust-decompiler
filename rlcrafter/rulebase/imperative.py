"""Learner-authored relation passes, with declared typed snapshots at any rung.

This implements execution and evidence, never a recovery algorithm. The normal
stage ownership/routing checks still apply. General passes produce successor
relations; the dedicated optimization boundary retains its stronger HIR checks.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from ..kept import MISSING, Kept
from ..steps import Substep, SubstepError


def _reading_bound():
    from ..limits import get
    return int(get('pipeline.reading_cache_mib')) << 20


# Python relation sources that passed the checks of ``specification`` (DESIGN 20.222).
_CHECKED = Kept(_reading_bound)

VERSION = 'rlcrafter.relations.v1'
CONTEXT_VERSION = 'rlcrafter.relations.v2'
SYNTAX_VERSION = 'rlcrafter.relations.v3'
VERSIONS = (VERSION, CONTEXT_VERSION, SYNTAX_VERSION)
RUNNER = Path(__file__).with_name('imperative_runner.py')
TYPES = {'scalar', 'int', 'str', 'bool', 'null'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# What a refusal of Rust rule code says after naming what was refused (DESIGN 20.215).
NO_RUST = ("The rule base's implementation languages are Datalog and Python: write the computation as Datalog "
           'clauses or in a Python relation pass.')


def specification(value):
    if not isinstance(value, dict) or set(value) != {'protocol', 'language', 'source', 'inputs', 'outputs'}:
        raise SubstepError('relation implementation needs protocol, language, source, inputs and outputs')
    # 'rust' stays readable for the passes the log already holds; publication refuses a new one and no
    # Rust pass is executed (DESIGN 20.215).
    if value['protocol'] not in VERSIONS or value['language'] not in ('python', 'rust'):
        raise SubstepError('relation implementation uses rlcrafter.relations.v1/v2/v3 with language python')
    if not isinstance(value['source'], str) or not value['source'].strip():
        raise SubstepError('relation implementation source must be nonempty')
    # The two checks read the source text alone; a text that passed them passes them again (DESIGN 20.222).
    if value['language'] == 'python' and _CHECKED.get(value['source']) is MISSING:
        try:
            tree = ast.parse(value['source'])
        except SyntaxError as error:
            raise SubstepError(f'relation source line {error.lineno}: {error.msg}') from None
        if len([n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'transform']) != 1:
            raise SubstepError('Python relation source defines transform(snapshot)')
        _CHECKED.put(value['source'], True, len(value['source']))
    for direction in ('inputs', 'outputs'):
        bindings = value[direction]
        if not isinstance(bindings, dict) or (direction == 'outputs' and not bindings):
            raise SubstepError(f'relation {direction} must map relation names to column records')
        for relation, columns in bindings.items():
            if not isinstance(relation, str) or not relation.isidentifier() or not isinstance(columns, list):
                raise SubstepError(f'invalid relation schema: {relation!r}')
            names = []
            for column in columns:
                if (not isinstance(column, dict) or set(column) != {'name', 'type'}
                        or not isinstance(column['name'], str) or not column['name'].isidentifier()
                        or column['type'] not in TYPES):
                    raise SubstepError(f'{relation}: each column declares name and scalar/int/str/bool/null type')
                names.append(column['name'])
            if len(set(names)) != len(names):
                raise SubstepError(f'{relation}: column names must be distinct')
    if set(value['inputs']) & set(value['outputs']):
        raise SubstepError('relation passes never overwrite their input snapshots')
    return json.loads(json.dumps(value))


def validate(tables, bindings, direction):
    if not isinstance(tables, dict) or set(tables) != set(bindings):
        raise SubstepError(f'{direction}: return every declared relation, including empty tables, and no others')
    normalized = {}
    types = {'int': int, 'str': str, 'bool': bool, 'null': type(None)}
    for name, columns in bindings.items():
        rows = tables[name]
        if not isinstance(rows, (list, tuple)):
            raise SubstepError(f'{direction} {name}: expected rows')
        unique = {}
        for index, row in enumerate(rows):
            if not isinstance(row, (list, tuple)) or len(row) != len(columns):
                raise SubstepError(f'{direction} {name} row {index}: expected {len(columns)} columns')
            for cell, column in zip(row, columns):
                allowed = (str, int, bool, type(None)) if column['type'] == 'scalar' else (types[column['type']],)
                if type(cell) not in allowed:
                    raise SubstepError(f'{direction} {name} row {index} column {column["name"]}: expected {column["type"]}')
            unique[json.dumps(row, separators=(',', ':'))] = list(row)
        normalized[name] = [unique[key] for key in sorted(unique)]
    return normalized


def validate_explanations(records, snapshot, output):
    """Validate learner-supplied links to exact typed rows, without inferring causality."""
    from ..engine.provenance import fact_id
    inputs = {fact_id(n, tuple(row)) for n, rows in snapshot.items() for row in rows}
    outputs = {fact_id(n, tuple(row)) for n, rows in output.items() for row in rows}
    def reference(record):
        if (not isinstance(record, dict) or set(record) != {'relation', 'row'}
                or not isinstance(record['relation'], str) or not isinstance(record['row'], list)
                or any(type(v) not in (str, int, bool, type(None)) for v in record['row'])):
            raise SubstepError('explain_output references require {relation, row} with scalar cells')
        return fact_id(record['relation'], tuple(record['row']))
    explained = {}
    for record in records:
        if (not isinstance(record, dict) or set(record) != {'relation', 'row', 'parents', 'message'}
                or not isinstance(record['message'], str) or not isinstance(record['parents'], list)):
            raise SubstepError('explain_output requires {relation, row, parents, message}')
        identifier = reference({k: record[k] for k in ('relation', 'row')})
        if identifier not in outputs or identifier in explained:
            raise SubstepError('explain_output must name an actual output row exactly once')
        parents = tuple(reference(p) for p in record['parents'])
        if len(set(parents)) != len(parents):
            raise SubstepError('explain_output must name each parent row only once')
        if set(parents) - inputs:
            raise SubstepError('explain_output parents must name rows of the declared input snapshot')
        explained[identifier] = (parents, record['message'])
    return explained


@dataclass(frozen=True, kw_only=True)
class RelationPass(Substep):
    implementation: str

    @property
    def spec(self):
        return json.loads(self.implementation)

    @property
    def execution_identity(self):
        from .optimization import environment_identity, ISOLATOR
        from ..limits import get
        from ..emit.rust_syntax import SERVICE
        return digest({'spec': self.spec, 'environment': environment_identity(),
                       'runtime': [hashlib.sha256(p.read_bytes()).hexdigest() for p in
                                   (Path(__file__), RUNNER, ISOLATOR, SERVICE)],
                       'limits': {k: get('optimization.' + k) for k in ('seconds', 'memory_mib')}})

    def run(self, view):
        from .optimization import execute
        from . import optimization_evidence
        from ..engine.provenance import fact_id
        from ..limits import get
        spec = self.spec
        if spec['language'] == 'rust':
            raise SubstepError(f'stage {self.name} is a Rust relation pass, which is not evaluated. {NO_RUST}')
        snapshot = validate({n: list(view.rows(n)) for n in spec['inputs']}, spec['inputs'], 'input')
        protocol = spec['protocol']
        job = {'protocol': protocol, 'language': spec['language'], 'source': spec['source'],
               'snapshot': snapshot, 'outputs': spec['outputs'], 'seed': 0,
               'limits': {k: get('optimization.' + k) for k in ('seconds', 'memory_mib')}}
        if protocol in (CONTEXT_VERSION, SYNTAX_VERSION):
            from ..reader.demand import current
            context = current()
            if context is None:
                raise SubstepError('relation pass has no bound stripped binary context')
            job['binary'] = context.descriptor
        view.check_evaluation_deadline()
        diagnostics = {}
        view.record_diagnostics(inputs=snapshot)
        receipt = dict(protocol=protocol, implementation_sha256=self.execution_identity,
                       input_sha256=digest(snapshot), pass_name=self.name, revision=view.revision,
                       source_sha256=hashlib.sha256(spec['source'].encode()).hexdigest(),
                       inputs=spec['inputs'], outputs=spec['outputs'], replay_runs=1,
                       validation='declared row types; not reproducibility or semantic equivalence')
        receipt['pass'] = receipt.pop('pass_name')
        saved = optimization_evidence.capture(json.dumps(job, sort_keys=True, separators=(',', ':')), receipt)
        try:
            output, isolation = execute(job, runner=RUNNER, protocol=protocol,
                                        compiler=spec['language'] == 'rust', diagnostics=diagnostics)
            view.record_diagnostics(returned_output=output)
            output = validate(output, spec['outputs'], 'output')
            explained = validate_explanations(diagnostics.get('explanations', []), snapshot, output)
            view.check_evaluation_deadline()
            receipt.update(status='validated', output_sha256=digest(output), isolation=isolation)
        except BaseException as error:
            receipt.update(status='failed', error=str(error))
            raise
        finally:
            optimization_evidence.save_transcripts(saved, diagnostics)
            receipt['timing'] = {'runs': [diagnostics]}
            optimization_evidence.finish(saved, receipt)
            view.record_diagnostics(execution=diagnostics)
        # One execution (Chang, 2026-10-31): the replay that doubled every imperative step's cost is gone.
        receipt.pop('timing', None)  # execution diagnostics belong to the artifact, not each derivation
        if saved is not None:
            receipt.pop('inputs', None)
            receipt.pop('outputs', None)  # schemas remain in the exported input/receipt
        if protocol in (CONTEXT_VERSION, SYNTAX_VERSION):
            receipt['binary_queries'] = diagnostics['binary_queries']
        if protocol == SYNTAX_VERSION:
            receipt['syntax_queries'] = diagnostics['syntax_queries']
        parents = tuple(fact_id(n, tuple(row)) for n, rows in snapshot.items() for row in rows)
        view.record_diagnostics(receipt=receipt)
        # The binary-query receipt can be much larger than an output row. Keep
        # one immutable serialization for the shared whole-snapshot derivation;
        # serializing it per row multiplies both memory and publication time.
        shared_detail = json.dumps(dict(receipt, parent_basis='whole_input_snapshot'), sort_keys=True)
        for relation, rows in output.items():
            for row in rows:
                explanation = explained.get(fact_id(relation, tuple(row)))
                detail = shared_detail
                if explanation:
                    detail = json.dumps(dict(receipt, parent_basis='learner_selected',
                        explanation=explanation[1],
                        explanation_status='learner assertion; references validated, causality not proven'),
                        sort_keys=True)
                view.publish(relation, *row, parents=explanation[0] if explanation else parents,
                             detail=detail)
        return 1


def build(fields, implementation):
    spec = specification(implementation)
    if fields['control'] != 'imperative' or fields['vocabulary']:
        raise SubstepError('relation implementation requires control: imperative and no vocabulary')
    for direction in ('inputs', 'outputs'):
        if set(fields[direction]) != set(spec[direction]):
            raise SubstepError(f'imperative stage {direction} must match its implementation schemas')
    return RelationPass(**fields, publishes=fields['outputs'], implementation=json.dumps(spec, sort_keys=True))
