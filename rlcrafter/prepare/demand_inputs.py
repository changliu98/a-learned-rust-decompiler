"""Prepare episode metadata from frozen input bounds and source bindings (O3 functions or O0-O3 batches).

No learner, pipeline, oracle or compiler runs here. The old preparations are
read only; no facts, rules, learned code, cache, checkpoint or session is
imported. :func:`prepare` converts one cohort preparation; :func:`merge` joins
several, each optionally relocated to its own directory of the training bundle
(DESIGN 20.125: the 48-function and the extra-64 preparations were built on
different source trees and binaries, so each keeps its own under
``/training/<tree>/``).
"""
from __future__ import annotations
import json
from pathlib import Path

BOUNDARY = 'frozen Capstone function-input ranges (reachable code and unwind extent)'
AUDIT_FILES = ('FUNCTION_INPUTS.json', 'SOURCE_BINDINGS.json', 'TARGET_TESTS.json')


def _relocated(value, relocate):
    """Every string of a document with the old training prefix replaced by the new one."""
    if not relocate:
        return value
    old, new = relocate
    if isinstance(value, str):
        return new + value[len(old):] if value.startswith(old) else value
    if isinstance(value, list):
        return [_relocated(item, relocate) for item in value]
    if isinstance(value, dict):
        return {key: _relocated(item, relocate) for key, item in value.items()}
    return value


def _o3_rows(previous, relocate=None, levels=('o3',)):
    """One preparation's rows and records at ``levels``, bounds checked, relocated; the old files are only read.

    Records keep exactly the selected levels (their builds, level bindings and instantiated symbols);
    every selected function must have exactly one build at each selected level.
    """
    previous = Path(previous)
    levels = tuple(levels)
    read = lambda p: json.loads(p.read_text())
    train = read(previous/'train.json')
    bounds = {r['label']: r for r in read(previous/'FUNCTION_INPUTS.json')['inputs']}
    rows, records = [], {}
    for old in train['objects']:
        if old['level'] not in levels:
            continue
        label = old['name'] + '_' + old['level']
        bound = bounds[label]
        ranges = sorted(bound['code_ranges'])
        if (bound['entry'] != old['entry'] or bound['elf'] != old['module'] or not ranges
                or any(type(a) is not int or type(s) is not int or s <= 0 for a,s in ranges)
                or not any(a <= old['entry'] < a+s for a,s in ranges)):
            raise ValueError(f'{label}: invalid frozen function bounds')
        row = {k:v for k,v in old.items() if k != 'facts'}
        row.update(end=max(a+s for a,s in ranges), code_ranges=ranges, boundary_evidence=BOUNDARY)
        rows.append(_relocated(row, relocate))
        if old['name'] in records:
            continue
        record = read(previous/'records'/ (old['name']+'.json'))
        record['levels'] = {level: record['levels'][level] for level in levels}
        if record.get('cargo'):
            cargo = record['cargo']
            if cargo.get('level_bindings'):
                cargo['level_bindings'] = {level: cargo['level_bindings'][level] for level in levels}
            if cargo.get('instantiation', {}).get('symbols'):
                cargo['instantiation']['symbols'] = {level: cargo['instantiation']['symbols'][level] for level in levels}
        records[old['name']] = _relocated(record, relocate)
    names = {r['name'] for r in train['objects']}
    per_function = {}
    for row in rows:
        per_function.setdefault(row['name'], []).append(row['level'])
    if (not rows or set(per_function) != names
            or any(sorted(found) != sorted(levels) for found in per_function.values())):
        raise ValueError(f'{previous}: every selected function must have exactly one build at each of {", ".join(levels)}')
    audits = {}
    for name in AUDIT_FILES:
        path = previous/name
        if path.is_file():
            audits[name] = _relocated(read(path), relocate)
    return train, rows, records, audits


def _write(path, value):
    path.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')


def merge(sources, destination, *, cohort, rustc=None, levels=('o3',), presentation='function', shuffle_seed=None):
    """Several cohort preparations as one function inventory.

    ``sources`` is a sequence of ``(previous_dir, relocate)`` where ``relocate``
    is ``None`` or ``(old_prefix, new_prefix)`` rewriting every path of that
    preparation (its rows' modules, its records' ELF, ground truth and source
    root, its audit files). Function names must be disjoint across sources.
    ``levels`` selects the optimization levels kept (O3 for function episodes; O0-O3
    for batch episodes, DESIGN 20.140, whose train.json records the shuffle seed).
    """
    destination = Path(destination)
    levels = tuple(levels)
    if destination.exists():
        raise ValueError('new demand preparation requires a fresh destination')
    if presentation == 'function' and levels != ('o3',):
        raise ValueError('function episodes keep O3 only')
    if presentation == 'batch' and type(shuffle_seed) is not int:
        raise ValueError('a batch inventory records its integer shuffle seed')
    if presentation not in ('function', 'batch'):
        raise ValueError('presentation is function or batch')
    rows, records, audits = [], {}, {name: [] for name in AUDIT_FILES}
    base, receipts = None, []
    for previous, relocate in sources:
        train, found_rows, found_records, found_audits = _o3_rows(previous, relocate, levels)
        duplicates = set(found_records) & set(records)
        if duplicates:
            raise ValueError(f'{previous}: functions already prepared by another source: {sorted(duplicates)[:5]}')
        base = base or train
        rows.extend(found_rows)
        records.update(found_records)
        for name, document in found_audits.items():
            audits[name].append(document)
        receipts.append(dict(source=str(previous), functions=len(found_records), inputs=len(found_rows),
                             relocated=list(relocate) if relocate else None))
    labels = [r['name'] + '_' + r['level'] for r in rows]
    if len(set(labels)) != len(labels):
        raise ValueError('duplicate function label across the merged preparations')
    rows.sort(key=lambda r: r['name'] + '_' + r['level'])
    document = dict(base, cohort=cohort, objects=rows, input_unit='function', input_read='function',
                    presentation=presentation, input_protocol='rlcrafter.function-input.v1',
                    optimization_levels=list(levels))
    document.pop('shuffle_seed', None)
    if presentation == 'batch':
        document['shuffle_seed'] = shuffle_seed
    destination.mkdir(parents=True)
    (destination/'records').mkdir()
    _write(destination/'train.json', document)
    for name, record in records.items():
        _write(destination/'records'/(name+'.json'), record)
    _write_audits(destination, audits, labels)
    receipt = dict(schema='rlcrafter.demand-input-preparation.v1', functions=len(records), inputs=len(rows),
                   optimization_levels=list(levels), input_protocol=document['input_protocol'],
                   input_unit='function', presentation=presentation, selection=cohort, sources=receipts,
                   bounds='preserved frozen code ranges; no new boundary inference',
                   copied=['source/oracle record metadata at ' + ', '.join(levels),
                           'existing native target-test reachability measurements'],
                   learned_artifacts_imported=False, evaluation_performed=False, binaries_rebuilt=False,
                   **({'shuffle_seed': shuffle_seed} if presentation == 'batch' else {}),
                   **({'rustc': rustc} if rustc else {}))
    _write(destination/'PREPARED.json', receipt)
    return receipt


def _write_audits(destination, audits, labels):
    """The selected labels' part of each source's audit records, joined; absent files stay absent."""
    wanted = set(labels)
    inputs = [i for doc in audits['FUNCTION_INPUTS.json'] for i in doc.get('inputs', []) if i.get('label') in wanted]
    if inputs:
        _write(destination/'FUNCTION_INPUTS.json', dict(schema='rlcrafter.function-inputs.v1', input_unit='function',
               input_read='function', inputs=sorted(inputs, key=lambda i: i['label']), functions=len(inputs),
               binaries=len({i['elf'] for i in inputs}), merged_from=len(audits['FUNCTION_INPUTS.json'])))
    screens = audits['TARGET_TESTS.json']
    if screens:
        merged = {label: entry for doc in screens for label, entry in (doc.get('labels') or {}).items() if label in wanted}
        first = screens[0]
        _write(destination/'TARGET_TESTS.json', dict(schema=first.get('schema'), marker=first.get('marker'),
               rule=first.get('rule'), labels=merged,
               counts={status: sum(1 for e in merged.values() if e.get('status') == status)
                       for status in sorted({e.get('status') for e in merged.values()})},
               provenance=dict(merged_from=len(screens), reused_existing_measurement=True,
                               fresh_evaluation_performed=False)))
    bindings = audits['SOURCE_BINDINGS.json']
    if bindings:
        _write(destination/'SOURCE_BINDINGS.json', dict(schema=bindings[0].get('schema'), merged_from=len(bindings),
               parts=bindings))


def prepare(previous, destination):
    """One cohort preparation as an O3 function inventory (the original single-source form)."""
    previous = Path(previous)
    train = json.loads((previous/'train.json').read_text())
    receipt = merge([(previous, None)], destination, cohort=train.get('cohort', ''))
    receipt.update(source=str(previous), copied=['O3 source/oracle record metadata'])
    receipt.pop('selection', None)
    receipt.pop('sources', None)
    receipt.pop('binaries_rebuilt', None)
    _write(Path(destination)/'PREPARED.json', receipt)
    return receipt
