"""Validate explicit syntax locations and placements; never invent Rust items."""
from dataclasses import replace
import json
import subprocess

from . import LevelRefusal
from .assemble import _same
from .rust_spans import identifier
from ..pipeline import budget
from ..steps import SubstepError

RELATION = 'rust_emit_item'
PROTOCOL = 'rlcrafter.rust-items.v1'
COLUMNS = {RELATION: ('function', 'item', 'scope', 'start', 'end')}
SCOPES = {'target', 'impl', 'module', 'crate', 'crate_attribute'}


def validate_items(rows, function, text, symbol):
    from ..oracle.readability import _ensure_tool
    budget.check()
    parsed = subprocess.run([str(_ensure_tool(current_sources=True)), '--item-spans'],
                            input=text, text=True, capture_output=True,
                            timeout=min(60, budget.remaining()))
    if parsed.returncode:
        raise OSError('Rust item parser failed: ' + parsed.stderr)
    document = json.loads(parsed.stdout)
    if document.get('schema') != PROTOCOL:
        raise OSError('Rust item parser returned an incompatible schema')
    if document.get('parse_error'):
        raise SubstepError(f'{RELATION}: cannot verify items: {document["parse_error"]}')
    actual = {(r['start'], r['end']): r for r in document['items']}
    seen, locations, items = set(), set(), []
    for raw in budget.checked(rows):
        row = tuple(raw)
        if (len(row) != 5 or not identifier(row[0]) or not identifier(row[1])
                or row[2] not in SCOPES or type(row[3]) is not int or type(row[4]) is not int):
            raise SubstepError(f'{RELATION}: invalid function/item/scope/UTF-8 span: {row!r}')
        f, item, scope, start, end = row
        if not _same(f, function):
            raise SubstepError(f'{RELATION}: foreign function {f!r}')
        key = (type(item).__name__, item)
        if key in seen or (start, end) in locations:
            raise SubstepError(f'{RELATION}: duplicate item identity or location: {row!r}')
        syntax = actual.get((start, end))
        if syntax is None or (scope == 'crate_attribute') != (syntax['kind'] == 'crate_attribute'):
            raise SubstepError(f'{RELATION}: span/scope is not an exact parsed item: {row!r}')
        if scope == 'target' and (syntax['kind'] != 'function' or syntax['name'] != symbol):
            raise SubstepError(f'{RELATION}: target must be the emitted function {symbol!r}')
        seen.add(key)
        locations.add((start, end))
        items.append(dict(item=item, scope=scope, start=start, end=end))
    if locations != actual.keys() or sum(i['scope'] == 'target' for i in items) != 1:
        raise SubstepError(f'{RELATION}: exactly one target and a placement for every parsed item required; '
                           f'unplaced spans {sorted(actual.keys()-locations)!r}')
    return dict(schema=PROTOCOL, validated=True, items=sorted(items, key=lambda i: i['start']))


def attach(knowledge, emission):
    if not emission.emitted:
        return emission
    try:
        report = validate_items(knowledge.rows(RELATION), emission.function, emission.text, emission.symbol)
        return replace(emission, rust_items=report)
    except SubstepError as error:
        return replace(emission, refusals=emission.refusals +
                       (LevelRefusal(str(error), related_relations=(RELATION,)),))
