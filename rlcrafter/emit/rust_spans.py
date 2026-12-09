"""Enforce learner-supplied Rust statement identities and exact UTF-8 locations.

The parser supplies locations only. It invents no IDs, origins, Rust or rewrite.
"""
from __future__ import annotations

import json
import subprocess

from ..pipeline import budget
from ..steps import SubstepError

SPAN = 'rust_emit_span'
ORIGIN = 'rust_emit_origin'
COLUMNS = {SPAN: ('function', 'node', 'start', 'end')}
SCHEMA = 'rlcrafter.rust-statements.v1'


def identifier(value):
    return type(value) is int or (type(value) is str and bool(value))


def statement_spans(text):
    """Return every source statement, including nested statements and tail expressions."""
    from ..oracle.readability import _ensure_tool, ReadabilityError
    budget.check()
    try:
        tool = _ensure_tool(current_sources=True)
        result = subprocess.run([str(tool), '--statement-spans'], input=text, text=True,
                                encoding='utf-8', capture_output=True, timeout=min(60, budget.remaining()))
        if result.returncode:
            raise OSError('Rust statement parser failed: ' + result.stderr)
        document = json.loads(result.stdout)
    except (ReadabilityError, subprocess.TimeoutExpired, UnicodeError, ValueError) as error:
        budget.check()
        raise OSError(f'Rust statement parser unavailable: {error}') from error
    budget.check()
    if document.get('schema') != SCHEMA:
        raise OSError('Rust statement parser returned an incompatible schema')
    if document.get('parse_error'):
        error = document['parse_error']
        raise SubstepError(f'{SPAN}: cannot verify statement IDs: Rust syntax at '
                           f'{error["line"]}:{error["column"]}: {error["message"]}')
    return {(row['start'], row['end']) for row in document['statements']}


def validate_spans(rows, function, text, *, roots=()):
    """One explicit identity for each exact parsed statement; no whole-unit substitute."""
    nodes, locations = {}, set()
    for raw in budget.checked(rows):
        row = tuple(raw)
        if (len(row) != 4 or not identifier(row[0]) or not identifier(row[1])
                or type(row[2]) is not int or type(row[3]) is not int
                or not 0 <= row[2] < row[3]):
            raise SubstepError(f'{SPAN}: expected function, node ID, start < end UTF-8 byte offsets: {row!r}')
        f, node, start, end = row
        if type(f) is not type(function) or f != function:
            raise SubstepError(f'{SPAN}: foreign function {f!r}; input target is {function!r}')
        if node in roots:
            raise SubstepError(f'{SPAN}: statement ID {node!r} must differ from the whole-unit root ID')
        if node in nodes:
            raise SubstepError(f'{SPAN}: duplicate statement ID {node!r}')
        if (start, end) in locations:
            raise SubstepError(f'{SPAN}: more than one ID for statement span {(start, end)!r}')
        nodes[node] = dict(node=node, start=start, end=end)
        locations.add((start, end))
    actual = statement_spans(text)
    missing, extra = actual - locations, locations - actual
    if missing or extra:
        raise SubstepError(f'{SPAN}: every Rust statement requires its own ID and exact UTF-8 span; '
                           f'missing statement spans {sorted(missing)!r}; invalid spans {sorted(extra)!r}')
    return nodes


def validate_lineage(rows, function, nodes, source_nodes):
    """A reconstruction step's provenance may merge/split input statement IDs, never invent ancestors."""
    origins = {node: set() for node in nodes}
    for raw in budget.checked(rows):
        row = tuple(raw)
        if len(row) != 3 or any(not identifier(value) for value in row):
            raise SubstepError(f'{ORIGIN}: expected function, output statement ID, input statement ID: {row!r}')
        f, node, origin = row
        if type(f) is not type(function) or f != function:
            raise SubstepError(f'{ORIGIN}: foreign function {f!r}')
        if node not in nodes or origin not in source_nodes:
            raise SubstepError(f'{ORIGIN}: dangling output or input statement ID: {row!r}')
        origins[node].add(origin)
    return origins


def optimized_report(report, nodes, lineage):
    """Recompute coverage from surviving final statement IDs; keep the recovery claims."""
    source = {row['node']: row for row in report['rust_emission']['nodes']}
    order = lambda value: (type(value).__name__, repr(value))
    all_instructions = set(report['rust_uncovered_instructions'])
    all_instructions.update(instruction for row in source.values() for instruction in row['instructions'])
    emitted = []
    for node, row in nodes.items():
        instructions = {instruction for origin in lineage[node] for instruction in source[origin]['instructions']}
        emitted.append(dict(row, instructions=sorted(instructions, key=order),
                            source_nodes=sorted(lineage[node], key=order)))
    covered = {instruction for row in emitted for instruction in row['instructions']}
    total = len(all_instructions)
    previously_covered = {instruction for row in source.values() for instruction in row['instructions']}
    changes = [*report.get('optimization_coverage_changes', []), dict(
        before=report['instruction_coverage']['covered'], after=len(covered),
        lost_instructions=sorted(previously_covered - covered, key=order),
        gained_instructions=sorted(covered - previously_covered, key=order))]
    from collections import defaultdict
    statements = defaultdict(list)
    for row in emitted:
        for instruction in row['instructions']:
            statements[instruction].append(row['node'])
    paths = []
    for path in report.get('instruction_paths', []):
        instruction = path['instruction']
        gaps = list(path['gaps'])
        if instruction in previously_covered - covered:
            gaps.append('lost_optimizer_lineage')
        paths.append(dict(path, statement_path=[*path['statement_path'], sorted(statements[instruction], key=order)],
                          gaps=gaps))
    # The coverage at emission stays through a chain of steps; each step's own transition is its row in
    # coverage_steps and its entry in optimization_coverage_changes (DESIGN 20.224).
    return dict(report,
        pre_optimization_instruction_coverage=(report.get('pre_optimization_instruction_coverage')
                                               or report['instruction_coverage']),
        instruction_coverage=dict(covered=len(covered), total=total, uncovered=total-len(covered),
                                  percent=100.0*len(covered)/total if total else None),
        rust_emission=dict(schema=SCHEMA, validated=True,
                           nodes=sorted(emitted, key=lambda row: (row['start'], row['end']))),
        rust_uncovered_instructions=sorted(all_instructions-covered, key=order),
        instruction_paths=paths, optimization_coverage_changes=changes,
        status='partial' if report['status'] == 'complete' and covered != all_instructions else report['status'])
