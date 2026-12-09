"""Validate full Rust syntax artifacts without supplying recovery or provenance."""
import json
from dataclasses import replace

from ..steps import SubstepError
from .rust_syntax import query


def validate(rows, instructions, entries, *, stage):
    functions = {row[0]: row[1] for row in entries}
    targets = {}
    for row in instructions:
        if row[0] not in functions:
            raise SubstepError(f'{stage} representation: instruction has no input entry')
        targets.setdefault(functions[row[0]], set()).add(row[1])
    seen = set()
    reports = []
    for row in rows:
        def refuse(message):
            raise SubstepError(f'{stage} representation: {message}')
        if len(row) != 3 or type(row[0]) not in (int, str) or not isinstance(row[1], str) or not isinstance(row[2], str):
            refuse('expected (Function, RustSource, LedgerJSON)')
        function, source, encoded = row
        if function in seen or function not in targets:
            refuse(f'duplicate or foreign function {function!r}')
        seen.add(function)
        ledger = json.loads(encoded)
        if not isinstance(ledger, dict) or ledger.get('schema') != 'rlcrafter.rust-representation.v1':
            refuse('unknown ledger schema')
        parsed = query(dict(operation='ast', source=source))
        if parsed.get('parse_error'):
            refuse(f'invalid Rust syntax: {parsed["parse_error"]}')
        if ledger.get('source_id') != parsed['source_id']:
            refuse('ledger source identity is stale')
        nodes = {node['handle']: node for node in parsed['nodes']}
        bindings = ledger.get('bindings')
        if not isinstance(bindings, list):
            refuse('ledger bindings must be an array')
        owned, unknown, identifiers = set(), set(), set()
        for binding in bindings:
            if not isinstance(binding, dict) or not isinstance(binding.get('id'), str) or not binding['id']:
                refuse('binding requires a nonempty id')
            if binding['id'] in identifiers:
                refuse(f'duplicate binding {binding["id"]}')
            identifiers.add(binding['id'])
            if not isinstance(binding.get('node'), str) or binding['node'] not in nodes:
                refuse(f'unknown AST handle in {binding["id"]}')
            if binding.get('status') not in ('known', 'hole'):
                refuse('binding status must be known or hole')
            ids = binding.get('instructions')
            if not isinstance(ids, list) or any(type(i) not in (int, str) for i in ids):
                refuse('instructions must list target identities')
            if not set(ids) <= targets[function]:
                refuse(f'foreign target identities in {binding["id"]}')
            if binding['status'] == 'hole':
                if not isinstance(binding.get('reason'), str) or not binding['reason']:
                    refuse('holes require an explicit reason')
                unknown.update(ids)
            elif nodes[binding['node']]['category'] != 'Stmt':
                refuse('known origins must bind to parsed Rust statements')
            owned.update(ids)
        if owned != targets[function]:
            refuse(f'unaccounted target instructions: {sorted(targets[function] - owned, key=repr)!r}')
        reports.append(dict(function=function, target=len(owned), holes=len(unknown),
                            known=len(owned - unknown), accounting='complete; semantics unproven'))
    if seen != set(targets):
        raise SubstepError(f'{stage} representation missing functions {sorted(set(targets) - seen, key=repr)!r}')
    return reports


def _covered(plan):
    return {instruction for node in plan.get('rust_emission', {}).get('nodes', ())
            for instruction in node['instructions']}


def _coverage_row(step, phase, representation, targets, covered, previous=None, previous_step=None):
    """Count transitions between sets of immutable target IDs, not net changes."""
    covered = covered & targets
    return dict(step=step, phase=phase, representation=representation, previous_step=previous_step,
                total=len(targets), covered=len(covered), unresolved=len(targets - covered),
                retained=None if previous is None else len(previous & covered),
                gained=None if previous is None else len(covered - previous),
                lost=None if previous is None else len(previous - covered),
                still_unresolved=None if previous is None else len(targets - (previous | covered)))


def attach_coverage_steps(knowledge, pipeline, emission):
    """Measure validated representation ledgers, followed by actual Rust emission."""
    plan = emission.function_plan
    targets = {path['instruction'] for path in plan['instruction_paths']}
    rows, previous, previous_step = [], None, None
    for physical in pipeline:
        for stage in physical.members or (physical,):
            step = stage.substep
            if step is None or step.role != 'step':
                continue
            known, holes = set(), set()
            for function, _source, encoded in knowledge.rows(step.representation):
                if type(function) is not type(emission.function) or function != emission.function:
                    continue
                for binding in json.loads(encoded)['bindings']:
                    (holes if binding['status'] == 'hole' else known).update(binding['instructions'])
            covered = (known - holes) & targets
            rows.append(_coverage_row(step.name, step.step, step.representation, targets, covered,
                                      previous, previous_step))
            previous, previous_step = covered, step.name
    rows.append(_coverage_row('Rust emission', 'emit', None, targets, _covered(plan),
                              previous, previous_step))
    return replace(emission, function_plan=dict(plan, coverage_steps=rows))


def append_optimizer_coverage(before, emission, stage):
    """Record each applied reconstruction step using the validated statement lineage."""
    plan, old = emission.function_plan, before.function_plan
    if len(plan.get('optimization_coverage_changes', ())) <= len(old.get('optimization_coverage_changes', ())):
        return emission
    targets = {path['instruction'] for path in plan['instruction_paths']}
    rows = plan['coverage_steps']
    row = _coverage_row(stage.name, 'reconstruct', None, targets, _covered(plan),
                        _covered(old), rows[-1]['step'])
    return replace(emission, function_plan=dict(plan, coverage_steps=[*rows, row]))
