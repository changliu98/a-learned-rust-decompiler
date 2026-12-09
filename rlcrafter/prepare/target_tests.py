"""Screen a prepared cohort for tests that can judge their target (DESIGN 20.22).

An operator preparation step that runs inside the training boundary; it never
sees a candidate and never generates a rule. For every prepared label, the
exact original definition with a marked panic at its body entry runs through
the oracle a learner's candidate faces: the contextual Cargo oracle for a
utility target (``oracle_cargo.target_test_control``) and the standalone
harness for a HumanEval record. A label is testable only when one of its own
tests fails carrying the marker. ``measure`` writes ``TARGET_TESTS.json``;
``apply`` removes every other label from the presented ``train.json`` (the
unscreened set is kept beside it) and records each exclusion with its reason.

    python -m rlcrafter.prepare.target_tests /state/prepared --apply
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

from ..training_bundle import digest, read_json, write_json

SCHEMA = 'rlcrafter.target-test-screen.v1'
STATUSES = ('detected', 'not_detected', 'no_mapping', 'no_tests', 'unavailable')
DEFAULT_TIMEOUT = 900.0  # one-time preparation: the first Cargo build of a crate's tests is slow


def label_of(row) -> str:
    return row['name'] + '_' + row['level']


def _standalone_control(record, level, *, root, timeout_seconds, case_seconds) -> dict:
    """The entry-panic control through the standalone harness of a HumanEval-style record."""
    from ..compiler_probe import corpus_recipe
    from ..emit import LevelEmission
    from ..oracle.cargo import CONTROL_MARKER, entry_panic_text
    from ..oracle.rust import RustOracle
    recipe = corpus_recipe()
    program = record.program or record.source
    items = [p for p in recipe.items(program) if p.kind == 'fn' and p.name == record.name]
    if len(items) != 1:
        return dict(status='unavailable', tests=[], reason=f'the record program defines {len(items)} '
                    f'top-level `fn {record.name}` items; the control needs exactly one')
    item = items[0]
    # The harness keeps the reference prelude inside its own module, so a
    # candidate at the crate root brings its own imports; so does the control:
    # the program's `use` declarations, then the exact original definition.
    imports = ''.join(program[p.start:p.end] + '\n' for p in recipe.items(program) if p.kind == 'use')
    text = imports + program[item.start:item.end]
    body = program[item.keyword:item.end]
    brace = next(t.start for t in recipe.code(recipe.tokens(body)) if t.text == '{')
    control = LevelEmission(level='ast', language='rust', function=None, symbol=record.name,
                            text=entry_panic_text(text, len(imports) + item.keyword - item.start + brace))
    oracle = RustOracle(root=root, case_seconds=case_seconds)
    measured = oracle.check(control, record.reference(level), level='ast', timeout_seconds=int(timeout_seconds))
    # The standalone harness reports the function's own panic as a crash (an
    # assertion is a failure); either one carrying the marker detects the body.
    reached = [c.name for c in measured.tests if c.status in ('failed', 'crashed')
               and CONTROL_MARKER in (c.message + c.stderr)]
    status = 'detected' if reached else 'not_detected' if measured.verdict == 'passed' else 'unavailable'
    return dict(status=status, tests=reached, control_verdict=measured.verdict,
                control_compiled=measured.compiled, reason=measured.reason,
                cases=len(measured.tests), directory=measured.directory)


def _cargo_control(record, level, *, root, timeout_seconds, case_seconds) -> dict:
    from ..oracle.cargo import target_test_control
    reference = record.reference(level)
    context = reference.context
    if context.get('binding', {}).get('target_test_mapping') == 'unavailable':
        return dict(status='no_mapping', tests=[], reason='the verified binary definition has no prepared '
                    'target-test mapping; tests of the previous source association cannot judge it')
    if not reference.cases:
        return dict(status='no_tests', tests=[], reason='no native target test is enabled in this build profile')
    if 'body_offset' not in context:
        return dict(status='unavailable', tests=[], reason='the Cargo context has no verified source binding '
                    '(rlcrafter.prepare.source_bindings); the control needs the bound definition body')
    coverage = target_test_control(reference, root=root, timeout_seconds=timeout_seconds,
                                   case_seconds=case_seconds)
    return {**coverage, 'cases': len(reference.cases)}


def control(record, level, *, root, timeout_seconds=DEFAULT_TIMEOUT, case_seconds=None) -> dict:
    """One label's screen; every outcome is a named status, never an exception."""
    from ..limits import get as get_limit
    case_seconds = float(case_seconds if case_seconds is not None else get_limit('tests.case_seconds'))
    started = time.monotonic()
    try:
        run = _cargo_control if record.cargo is not None else _standalone_control
        answer = run(record, level, root=Path(root), timeout_seconds=float(timeout_seconds),
                     case_seconds=case_seconds)
    except Exception as error:  # a harness fault is an unavailable control, named
        answer = dict(status='unavailable', tests=[], reason=f'{type(error).__name__}: {error}')
    answer['seconds'] = round(time.monotonic() - started, 1)
    if answer['status'] not in STATUSES:
        raise ValueError('unknown control status ' + repr(answer['status']))
    return answer


def measure(prepared: Path, *, jobs: int | None = None, timeout_seconds: float = DEFAULT_TIMEOUT,
            root: Path | None = None, labels: list[str] | None = None) -> dict:
    """Run every label's control and write TARGET_TESTS.json; train.json is untouched."""
    from ..oracle.records import load_record
    from ..limits import get as get_limit
    from ..training_isolation import require_training_runtime
    receipt = require_training_runtime()
    prepared = Path(prepared)
    train_path = prepared / 'train.json'
    train = read_json(train_path)
    rows = {label_of(r): r for r in train['objects']}
    chosen = list(rows) if labels is None else list(labels)
    unknown = sorted(set(chosen) - set(rows))
    if unknown:
        raise ValueError('labels not in the prepared training set: ' + ', '.join(unknown[:5]))
    records_dir = Path(train['tests']['directory'])
    records = {}
    for name in sorted({rows[l]['name'] for l in chosen}):
        records[name] = load_record(records_dir / (name + '.json'))
    # Not /tmp: the training container mounts it noexec, and the harness binaries
    # must run. Beside the prepared set, like the learners' /state/oracle roots.
    root = Path(root or prepared.parent / 'oracle' / 'target-tests')
    jobs = max(1, int(jobs or get_limit('concurrency.oracle_jobs')))
    started = time.time()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {l: pool.submit(control, records[rows[l]['name']], rows[l]['level'],
                                  root=root, timeout_seconds=timeout_seconds) for l in chosen}
        results = {l: futures[l].result() for l in chosen}
    previous = read_json(prepared / 'TARGET_TESTS.json') if (prepared / 'TARGET_TESTS.json').exists() else None
    targets = [{k: row[k] for k in ('name', 'level', 'module', 'entry')} for row in read_json(train_path)['objects']]
    if previous is not None and previous.get('targets') == targets:
        results = {**previous['labels'], **results}  # a partial re-measurement keeps the rest
    document = dict(schema=SCHEMA, targets=targets,
                    marker='rlcrafter_target_reachability_control', timeout_seconds=timeout_seconds,
                    rule='a label is testable when one of its own tests fails carrying the entry-panic marker '
                         'of the exact original definition, through the oracle its candidates face',
                    started_at=started, seconds=round(time.time() - started, 1),
                    counts=dict(Counter(r['status'] for r in results.values())),
                    labels=dict(sorted(results.items())))
    write_json(prepared / 'TARGET_TESTS.json', document)
    return document


def apply(prepared: Path) -> dict:
    """Present only testable labels; keep the unscreened set and every reason."""
    from ..reader.training import cohort_schedule, program_schedule
    prepared = Path(prepared)
    train_path = prepared / 'train.json'
    screen = read_json(prepared / 'TARGET_TESTS.json')
    unscreened_path = prepared / 'train.unscreened.json'
    if unscreened_path.exists():
        raise ValueError('this prepared set was already screened; rerun preparation to screen again')
    targets = [{k: row[k] for k in ('name', 'level', 'module', 'entry')} for row in read_json(train_path)['objects']]
    if screen.get('schema') != SCHEMA or screen.get('targets', targets) != targets:
        raise ValueError('TARGET_TESTS.json does not measure this train.json')
    train = read_json(train_path)
    labels = [label_of(r) for r in train['objects']]
    missing = sorted(set(labels) - set(screen['labels']))
    if missing:
        raise ValueError(f'{len(missing)} prepared label(s) have no control result, e.g. {missing[0]}')
    kept = [r for r in train['objects'] if screen['labels'][label_of(r)]['status'] == 'detected']
    if not kept:
        raise ValueError('no prepared label has tests that detect a wrong body; nothing to present')
    excluded = {l: dict(status=screen['labels'][l]['status'], reason=screen['labels'][l].get('reason', ''))
                for l in labels if screen['labels'][l]['status'] != 'detected'}
    unscreened_path.write_bytes(train_path.read_bytes())
    write_json(train_path, {**train, 'objects': kept})
    adapter_path = prepared / 'ADAPTER.json'
    summary = dict(schema=SCHEMA, presented=len(kept), excluded=len(excluded), prepared=len(labels),
                   counts=screen['counts'], excluded_labels=excluded)
    if adapter_path.exists():
        adapter = read_json(adapter_path)
        unit = adapter.get('schedule_unit', 'program')
        schedule = (cohort_schedule if unit == 'cohort' else program_schedule)(train_path)
        adapter.update(binary_schedule=schedule, program_rounds=len(schedule),
                       binary_rounds=sum(len(g['variants']) for g in schedule),
                       target_records=len({r['name'] for r in kept}), target_variants=len(kept),
                       target_tests=summary)
        write_json(adapter_path, adapter)
    bindings_path = prepared / 'SOURCE_BINDINGS.json'
    if bindings_path.exists():
        bindings = read_json(bindings_path)
        from ..artifacts import without_checksums
        bindings = without_checksums(bindings)
        write_json(bindings_path, bindings)
    write_json(prepared / 'TARGET_TESTS.json', {**screen, 'applied': summary})
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('prepared', type=Path)
    parser.add_argument('--jobs', type=int)
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument('--label', action='append', dest='labels', help='measure only these labels')
    parser.add_argument('--apply', action='store_true', help='then present only testable labels')
    args = parser.parse_args()
    document = measure(args.prepared, jobs=args.jobs, timeout_seconds=args.timeout, labels=args.labels)
    result = dict(counts=document['counts'], labels=len(document['labels']), seconds=document['seconds'])
    if args.apply:
        result['applied'] = {k: v for k, v in apply(args.prepared).items() if k != 'excluded_labels'}
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
