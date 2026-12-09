"""Validate and measure the bare function-plan boundary. No recovery or rendering.

Kinds, roles, properties and their meanings belong to the learned program. This
module checks references and records coverage claims; it never fills a gap.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from . import LevelRefusal
from .assemble import _key, _same
from .rust_spans import SPAN, SCHEMA as RUST_SCHEMA, validate_spans
from ..pipeline import budget
from ..steps import SubstepError

PROTOCOL = 'rlcrafter.function-plan.v1'
COLUMNS = {
    'function_plan': ('function', 'root'),
    'function_plan_node': ('function', 'node', 'kind'),
    'function_plan_edge': ('function', 'parent', 'role', 'ordinal', 'child'),
    'function_plan_value': ('function', 'node', 'name', 'value'),
    'function_plan_origin': ('function', 'node', 'instruction'),
    'function_plan_unknown': ('function', 'node', 'reason'),
    'function_plan_emit': ('function', 'node', 'emit_node'),
}


def _identifier(value):
    return type(value) is int or (type(value) is str and bool(value))


def _text(value):
    return type(value) is str and bool(value.strip())


def _reachable(roots, edges):
    seen, pending = set(), list(roots)
    while pending:
        budget.check()
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(edges.get(node, ()))
    return seen


def attach(knowledge, emission):
    """Attach the selected plan's evidence, refusing only invalid contracts.

    Unknowns and uncovered instructions never suppress valid source. Missing or
    malformed plans do: the function_plan policy cannot bypass this boundary.
    """
    function = emission.function
    faults, tables = [], {}

    def refuse(relation, message, row=()):
        faults.append(LevelRefusal(f'{relation}: {message}',
                                  ((relation, tuple(row)),) if row else (), (relation,)))

    for relation, columns in COLUMNS.items():
        accepted = []
        for raw in budget.checked(knowledge.rows(relation)):
            row = tuple(raw)
            if len(row) != len(columns):
                refuse(relation, f'expected columns {columns}, got {row!r}', row)
                continue
            if not _identifier(row[0]) or not _same(row[0], function):
                refuse(relation, f'foreign function {row[0]!r}; input target is {function!r}', row)
                continue
            valid = _identifier(row[1])
            if relation == 'function_plan_edge':
                valid &= _text(row[2]) and type(row[3]) is int and row[3] >= 0 and _identifier(row[4])
            elif relation == 'function_plan_value':
                valid &= _text(row[2]) and type(row[3]) in (str, int, bool)
            elif relation in ('function_plan_node', 'function_plan_unknown'):
                valid &= _text(row[2])
            elif relation in ('function_plan_origin', 'function_plan_emit'):
                valid &= _identifier(row[2])
            if not valid:
                refuse(relation, f'malformed values {row!r}', row)
                continue
            accepted.append(row)
        tables[relation] = accepted

    declared = {row[1] for row in tables['function_plan_node']}
    for relation, rows in tables.items():
        if relation == 'function_plan_node':
            continue
        for row in rows:
            refs = (row[1], row[4]) if relation == 'function_plan_edge' else (row[1],)
            for node in refs:
                if node not in declared:
                    refuse(relation, f'dangling plan node {node!r}', row)
    # Every declared node exists: alternatives are resolved before emission (DESIGN 20.130).
    selected = declared
    chosen = {relation: [row for row in rows if row[1] in selected
                        and (relation != 'function_plan_edge' or row[4] in selected)]
              for relation, rows in tables.items()}
    roots = {row[1] for row in chosen['function_plan']}
    if len(roots) != 1:
        refuse('function_plan', f'exactly one selected root required for {function!r}; found {len(roots)}')

    def unique(relation, key, value):
        found = {}
        for row in chosen[relation]:
            k, v = key(row), value(row)
            if k in found and found[k] != v:
                refuse(relation, f'conflicting definitions for {k!r}', row)
            found[k] = v

    unique('function_plan_node', lambda r: r[1], lambda r: r[2])
    unique('function_plan_value', lambda r: r[1:3], lambda r: _key(r[3]))
    unique('function_plan_edge', lambda r: r[1:4], lambda r: r[4])
    edges = defaultdict(set)
    for row in chosen['function_plan_edge']:
        edges[row[1]].add(row[4])
    reached = _reachable(roots, edges)

    instructions = {row[1] for row in budget.checked(knowledge.rows('capstone_instruction'))}
    origins = defaultdict(set)
    for row in chosen['function_plan_origin']:
        if row[2] not in instructions:
            refuse('function_plan_origin', f'instruction {row[2]!r} is outside this input', row)
        elif row[1] in reached:
            origins[row[1]].add(row[2])

    text_nodes = set()
    for relation in ('rust_emit_node', 'rust_emit_text'):
        for row in budget.checked(knowledge.rows(relation)):
            if len(row) >= 2 and _same(row[0], function) and _identifier(row[1]):
                text_nodes.add(row[1])
    text_roots = {row[1] for row in knowledge.rows('rust_emit_unit')
                  if len(row) == 3 and _same(row[0], function) and row[1] in text_nodes}
    rust_nodes = {}
    if emission.emitted:
        try:
            rust_nodes = validate_spans(knowledge.rows(SPAN), function, emission.text, roots=text_roots)
        except SubstepError as error:
            refuse(SPAN, str(error))
    mapped = set()
    rust_origins = defaultdict(set)
    root_mapping = False
    for row in chosen['function_plan_emit']:
        if row[1] in roots and row[2] in text_roots:
            root_mapping = True  # Structural root linkage earns no instruction coverage.
        elif row[2] not in rust_nodes:
            refuse('function_plan_emit', f'Rust statement ID {row[2]!r} is absent', row)
        elif row[1] in reached:
            mapped.add(row[1])
            rust_origins[row[2]].update(origins[row[1]])
    if emission.emitted and not root_mapping:
        refuse('function_plan_emit', 'the plan root must map to the emitted text root')

    unknowns = [dict(node=row[1], reason=row[2]) for row in chosen['function_plan_unknown'] if row[1] in reached]
    owned = set().union(*origins.values()) if origins else set()
    uncovered = instructions - owned
    obligations = set(origins) | {row['node'] for row in unknowns}
    unmapped = obligations - mapped
    # Count unique input instructions, not plan nodes or lines of Rust. An
    # overlapping known origin must not hide an explicit unknown for the same
    # instruction. These are declared paths, not a proof of recovered behavior.
    unknown_instructions = {instruction for row in unknowns for instruction in origins[row['node']]}
    order = lambda value: (type(value).__name__, repr(value))
    for node, data in rust_nodes.items():
        data['instructions'] = sorted(rust_origins[node] - unknown_instructions, key=order) if emission.emitted and not faults else []
    covered = {instruction for data in rust_nodes.values() for instruction in data['instructions']}
    # Expose the exact measured chain, including links that earned no credit.
    # This is evidence about declared rows, not an instruction classifier.
    owners, unknown_owners, mappings, credited = (defaultdict(set) for _ in range(4))
    for _, node, instruction in chosen['function_plan_origin']:
        if instruction in instructions:
            owners[instruction].add(node)
    for row in unknowns:
        for instruction in origins[row['node']]:
            unknown_owners[instruction].add(row['node'])
    for _, node, statement in chosen['function_plan_emit']:
        if statement in rust_nodes and node in reached:
            mappings[node].add(statement)
    for statement, data in rust_nodes.items():
        for instruction in data['instructions']:
            credited[instruction].add(statement)
    paths = []
    for instruction in sorted(instructions, key=order):
        reachable = owners[instruction] & reached
        linked = {statement for node in reachable for statement in mappings[node]}
        gaps = []
        if not reachable:
            gaps.append('no_reachable_origin')
        if reachable and not linked:
            gaps.append('no_statement_mapping')
        if unknown_owners[instruction]:
            gaps.append('explicit_unknown')
        if not emission.emitted or faults:
            gaps.append('emission_or_plan_refused')
        paths.append(dict(instruction=instruction, plan_nodes=sorted(reachable, key=order),
                          unreachable_plan_nodes=sorted(owners[instruction] - reached, key=order),
                          unknown_nodes=sorted(unknown_owners[instruction], key=order),
                          declared_statements=sorted(linked, key=order),
                          statement_path=[sorted(credited[instruction], key=order)], gaps=gaps))
    status = ('missing' if not tables['function_plan'] else 'invalid') if faults else (
        'partial' if unknowns or uncovered or unmapped else 'complete')
    report = dict(protocol=PROTOCOL, status=status, function=function,
                  roots=sorted(roots, key=order), nodes=len(selected), reachable_nodes=len(reached),
                  unreachable_nodes=sorted(selected - reached, key=order),
                  input_instructions=len(instructions), represented_instructions=len(owned),
                  instruction_coverage=dict(covered=len(covered), total=len(instructions),
                      uncovered=len(instructions - covered),
                      percent=100.0 * len(covered) / len(instructions) if instructions else None),
                  rust_emission=dict(schema=RUST_SCHEMA, validated=emission.emitted and not faults,
                      nodes=sorted(rust_nodes.values(), key=lambda row: (row['start'], row['end']))),
                  rust_uncovered_instructions=sorted(instructions - covered, key=order),
                  uncovered_instructions=sorted(uncovered, key=order),
                  unknowns=unknowns, unmapped_nodes=sorted(unmapped, key=order),
                  instruction_paths=paths, optimization_coverage_changes=[],
                  scope='instruction provenance to identified statements in final Rust; not semantic proof',
                  refusals=[item.message for item in faults])
    return replace(emission, function_plan=report, refusals=emission.refusals + tuple(faults))
