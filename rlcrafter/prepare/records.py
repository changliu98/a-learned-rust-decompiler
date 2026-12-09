"""Adapt admitted neutral preparation data to native learner records.

This operator command runs inside the training boundary. It neither rebuilds
the corpus nor generates any decompiler rule. Full-utility mode retains every
prepared entry, including methods, generic instances and nonrectangular
optimization-level sets. The optional smoke sample admits monomorphic free
functions; its exclusions are recorded explicitly. A selection that names a
utility's representative functions (DESIGN 20.36, the bundle manifest's
``selected_functions``) is presented exactly, methods and shared functions
included, or refused; ``--all-entries`` is refused for such a utility.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import re

from ..compiler_probe import corpus_recipe
from ..training_bundle import digest, read_json, write_json
from ..training_isolation import require_training_runtime


def function_items(recipe, text, offset=0):
    """Rust item spans, including methods and default trait implementations."""
    for item in recipe.items(text):
        if item.kind == 'fn':
            yield dict(name=item.name, start=offset+item.start, keyword=offset+item.keyword, end=offset+item.end)
        elif item.kind in ('impl', 'trait', 'mod'):
            tokens = recipe.code(recipe.tokens(text[item.keyword:item.end]))
            opening = next((t.start + item.keyword for t in tokens if t.text == '{'), None)
            if opening is not None:
                yield from function_items(recipe, text[opening+1:item.end-1], offset+opening+1)


def admission_reasons(function, binary, levels, *, all_entries=False, selected=None):
    """Why a prepared function of a binary is not adapted; an empty list admits it.

    ``selected`` is the set of (path, line) keys the selection names for the
    binary (DESIGN 20.36): then only those are admitted, methods and shared
    functions included, and the smoke-sample rules do not apply.
    """
    appearances = function['binaries'].get(binary['name'], {})
    reasons = []
    if selected is not None:
        if (function['path'], function['line']) not in selected:
            reasons.append('not among the representative functions the selection names (DESIGN 20.36)')
    elif not all_entries:
        if function['crate'] != binary['crate']:
            reasons.append('shared dependency target; own utility functions selected for this smoke run')
        if function.get('generic') or function.get('owner'):
            reasons.append('the current contextual adapter admits monomorphic free functions')
    if not function.get('tests'):
        reasons.append('no native tests')
    if not all_entries and any(len(appearances.get(level, [])) != 1 for level in levels):
        reasons.append('not exactly one target entry at every level')
    return reasons


def adapt(bundle: Path, output: Path, *, utility_targets: int = 1, all_entries: bool = False,
          target_tests: bool = True) -> dict:
    receipt = require_training_runtime()
    if output.exists():
        raise ValueError('record destination already exists; no records replaced')
    output.mkdir(parents=True)
    records = output / 'records'
    records.mkdir()
    recipe = corpus_recipe()
    import yaml
    selection = yaml.safe_load((bundle / 'selection.yaml').read_text())
    levels = selection['optimization_levels']
    rows, schedule_groups, admissions = [], [], []

    def keep(identifier, record, program):
        write_json(records / (identifier + '.json'), record)
        for level, build in record['levels'].items():
            rows.append(dict(name=identifier, program=program, level=level, module=build['elf'], entry=build['entry']))
        schedule_groups.append({level: identifier + '_' + level for level in record['levels']})

    def builds(root, builds, entries=None):
        return {level: dict(opt_level=int(level[1]), overflow_checks=level == 'o0',
                            debug_assertions=level == 'o0', entry=entries[level] if entries else builds[level]['entry'],
                            elf=str(root / builds[level]['stripped']), original=str(root / builds[level]['unstripped']),
                            mir_text='',
                            # Oxidizer-eval's ground truth of the build (DESIGN 18), when the data prepared it
                            **({'oxidizer': str(root / builds[level]['oxidizer'])} if builds[level].get('oxidizer') else {}))
                for level in levels if entries is None or level in entries}

    human = bundle / 'humaneval'
    for problem in read_json(human / 'MANIFEST.json')['problems']:
        program = (human / problem['program']).read_text()
        test_program = (human / problem['test_program']).read_text()
        pieces = recipe.items(program)
        target = next(p for p in pieces if p.kind == 'fn' and p.name == problem['function'])
        tests = [p for p in recipe.items(test_program) if p.kind == 'mod' and p.name == 'tests']
        if len(tests) != 1:
            raise ValueError(problem['id'] + ': expected one prepared tests module')
        test = tests[0]
        prelude = '\n'.join(program[p.start:p.end] for p in pieces if p.name not in (problem['function'], 'main'))
        source = '\n'.join(program[p.start:p.end] for p in pieces if not (p.kind == 'fn' and p.name == 'main'))
        keep('humaneval_' + problem['id'].split('/')[-1], dict(
            name=problem['function'], signature=problem['signature'], prelude=prelude,
            source=source, program=program, tests=test_program[test.start:test.end],
            levels=builds(human, problem['levels'])), 'humaneval/' + problem['id'])

    core = bundle / 'coreutils'
    manifest = read_json(core / 'MANIFEST.json')
    randomizer = random.Random(int(selection.get('sampling_seed', 0)) ^ 0x636172676f)
    named_by_binary = manifest.get('selected_functions') or {}
    for binary in manifest['binaries']:
        named = named_by_binary.get(binary['name'])
        if named is not None and all_entries:
            raise ValueError(binary['name'] + ': the selection names its representative functions (DESIGN 20.36); '
                             '--all-entries would present every prepared entry')
        selected = None if named is None else {(row['path'], row['line']) for row in named}
        eligible = []
        for function in manifest['functions']:
            if not function['binaries'].get(binary['name'], {}):
                continue
            reasons = admission_reasons(function, binary, levels, all_entries=all_entries, selected=selected)
            if reasons:
                admissions.append(dict(path=function['path'], admitted=False, reasons=reasons))
            else:
                eligible.append(function)
        eligible.sort(key=lambda f: (f['path'], f['file'], f['line']))
        if selected is not None and len(eligible) != len(selected):
            missing = sorted(selected - {(f['path'], f['line']) for f in eligible})
            raise ValueError('%s: %d of %d selected functions cannot be adapted (%s line %d); a representative '
                             'selection is presented whole or refused' % (binary['name'], len(missing), len(selected), *missing[0]))
        chosen = (eligible if all_entries or selected is not None or not utility_targets
                  else randomizer.sample(eligible, min(utility_targets, len(eligible))))
        if not chosen:
            raise ValueError(binary['name'] + ': no supported contextual target')
        for function in chosen:
            file = core / function['file']
            text = file.read_text()
            targets = [p for p in function_items(recipe, text) if p['name'] == function['name']
                       and text.count('\n', 0, p['keyword']) + 1 == function['line']]
            if len(targets) != 1:
                raise ValueError(function['path'] + ': source location does not identify exactly one function item')
            target = targets[0]
            body = text[target['keyword']:target['end']]
            view = recipe.code(recipe.tokens(body))
            brace = next(t.start for t in view if t.text == '{')
            signature = body[:brace].strip()
            relative = file.relative_to(core / 'source').as_posix()
            test_conditions = {}
            for case in function['tests']:
                candidates = [p for p in function_items(recipe, text) if p['name'] == case.rsplit('::', 1)[-1]]
                if len(candidates) == 1:
                    item = candidates[0]
                    attributes = text[item['start']:item['keyword']]
                    for pattern, enabled in ((r'#\s*\[\s*cfg\s*\(\s*debug_assertions\s*\)\s*\]', True),
                                             (r'#\s*\[\s*cfg\s*\(\s*not\s*\(\s*debug_assertions\s*\)\s*\)\s*\]', False)):
                        if re.search(pattern, attributes):
                            test_conditions[case] = dict(debug_assertions=enabled,
                                evidence=attributes, source_line=text.count('\n', 0, item['keyword']) + 1)
            context = dict(root=str(core / 'source'), package=function['crate'], file=relative,
                           start=target['start'], end=target['end'],
                           original=text[target['start']:target['end']], target_tests=function['tests'],
                           features=binary['uucore_features'] if function['crate'] == 'uucore' else [],
                           owner=function.get('owner'), generic=bool(function.get('generic')),
                           test_conditions=test_conditions)
            identifier = re.sub(r'[^A-Za-z0-9_]', '_', function['path']) + '_L' + str(function['line'])
            appearances = function['binaries'][binary['name']]
            tests = '\n'.join('// ' + case for case in function['tests'])
            instances = {}
            for level in levels:
                occurrences = {}
                for entry in appearances.get(level, []):
                    identity = entry['demangled']
                    ordinal = occurrences.get(identity, 0)
                    occurrences[identity] = ordinal + 1
                    instances.setdefault((identity, ordinal), {})[level] = entry
            identifiers = []
            for index, ((demangled, occurrence), entries) in enumerate(sorted(instances.items())):
                name = identifier + ('_i' + str(index) if len(instances) > 1 else '')
                instantiation = dict(demangled=demangled, occurrence=occurrence,
                                     symbols={k:v['symbol'] for k,v in entries.items()})
                keep(name, dict(name=function['name'], signature=signature, prelude='', source=context['original'],
                                program=text, tests=tests, cargo={**context, 'instantiation': instantiation},
                                levels=builds(core, binary['levels'], {k:v['address'] for k,v in entries.items()})),
                     'coreutils/' + binary['name'])
                identifiers.append(name)
            admissions.append(dict(path=function['path'], file=function['file'], line=function['line'], admitted=True,
                                   utility=binary['name'], identifiers=identifiers,
                                   entries={k:len(appearances.get(k, [])) for k in levels},
                                   absent_levels=[k for k in levels if not appearances.get(k)]))
    function_selection = {}
    for name, named in named_by_binary.items():
        labels = [i for a in admissions if a.get('admitted') and a.get('utility') == name for i in a['identifiers']]
        function_selection[name] = dict(selected=len(named), functions=named, labels=labels)
    # Present every target and optimization of one program together, or with
    # presentation: cohort every program of the selection in one round (Chang,
    # 2026-10-16). Physical ELFs remain independent whole-binary evaluation units.
    labels = [group[level] for level in levels for group in schedule_groups if level in group]
    presentation = selection.get('presentation', 'program')
    train = dict(frontend='asm', split='train', objects=rows, tests={'directory': str(records)})
    if presentation == 'cohort':
        train.update(presentation='cohort', cohort=selection['name'])
    write_json(output / 'train.json', train)
    from ..reader.training import cohort_schedule, program_schedule
    schedule = (cohort_schedule if presentation == 'cohort' else program_schedule)(output / 'train.json', labels)
    write_json(output / 'PREPARED.json', dict(rustc=read_json(bundle / 'BUNDLE.json')['rustc']))
    expected_entries = sum(len(v) for b in manifest['binaries'] for f in manifest['functions']
                           for v in f['binaries'].get(b['name'], {}).values())
    actual_entries = sum(1 for row in rows if not row['name'].startswith('humaneval_'))
    if all_entries and actual_entries != expected_entries:
        raise ValueError(f'all-entry preparation covered {actual_entries} of {expected_entries}; no partial cohort is accepted')
    result = dict(program_selection=receipt['selection'], binary_schedule=schedule,
                  schedule_unit=presentation, program_rounds=len(schedule),
                  binary_rounds=sum(len(g['variants']) for g in schedule),
                  target_records=len(schedule_groups), target_variants=len(rows), admissions=admissions,
                  utility_entries=actual_entries, expected_utility_entries=expected_entries,
                  all_entries=all_entries, function_selection=function_selection)
    write_json(output / 'ADAPTER.json', result)
    from .source_bindings import bind
    bindings = bind(output, bundle)
    result['source_bindings'] = {k:v for k,v in bindings.items() if k != 'entries'}
    write_json(output / 'ADAPTER.json', result)
    if target_tests:
        # Present only labels whose own tests detect a wrong body (DESIGN 20.22).
        from . import target_tests as screen
        screen.measure(output)
        screen.apply(output)
        result = read_json(output / 'ADAPTER.json')
    from .function_inputs import prepare
    prepare(output)
    result = read_json(output / 'ADAPTER.json')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, default=Path('/training'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--utility-targets', type=int, default=1)
    parser.add_argument('--all-entries', action='store_true')
    parser.add_argument('--no-target-tests', action='store_true',
                        help='skip the target-test screen (diagnostics only; a learning cohort is screened)')
    args = parser.parse_args()
    result = adapt(args.bundle, args.out, utility_targets=args.utility_targets, all_entries=args.all_entries,
                   target_tests=not args.no_target_tests)
    print(json.dumps({k:v for k,v in result.items() if k != 'admissions'}))


if __name__ == '__main__':
    main()
