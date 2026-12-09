"""The team cohort check: whole-cohort measurements behind publications (DESIGN 20.25).

Chang, 2026-10-16. A publication's own correctness comparison stays blocking
for its author. Each publication also asks the workspace to measure the whole
presented cohort at the newest published revision in the background. One
measurement runs at a time; later publications fold into one pending request.
Each learner receives the newest result once, at its next request boundary:
every label's raw measurement, what changed since the result it last received,
and counts. Every lane reads the same result: since DESIGN 20.50 (Chang,
2026-10-22) no blocker category, routing or lane queue is in it. It never
waits for one and spends no check.

This module summarizes a check outcome and renders the per-learner notice; the
workspace owns scheduling, the ledger and the files under ``<root>/cohort``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Mapping

SCHEMA = 'rlcrafter.cohort-check.v2'   # v2: each label's measurement; no blockers or queues (DESIGN 20.50)
TRACK = 'team'  # the ledger track that owns cohort jobs; never a learner

# A label no measurement reached (DESIGN 20.63): its ELF program ran out of memory or was
# killed, the oracle harness failed, or the evaluation was interrupted. It is neither a
# pass nor a failure of its rules, so it is never a regression.
STATES = ('passed', 'failed', 'unmeasured')
_HARNESS = 'the oracle harness failed'
_INTERRUPTED = re.compile(r'\binterrupted\b|\bcancelled\b|campaign stopped')


def _function_of(label: str) -> str:
    """The facts' spelling of a label: ``humaneval_8/o1`` is the function ``humaneval_8_o1``."""
    name, _, level = label.rpartition('/')
    return f'{name}_{level}' if level else label


def _unmeasured(measured: list[str], *, reading: Mapping[str, object], row: Mapping[str, object],
                elf: str | None, stopped: Mapping[str, object]) -> str | None:
    """Why no measurement reached a label that did not pass, in the check's own words; None when one did."""
    text = _measured(dict(measured=measured))
    from ..agent.program_errors import out_of_memory
    memory = (reading.get('out_of_memory') or row.get('out_of_memory') or (elf is not None and elf in stopped)
              # The text alone, for a result that crossed a boundary as text, and only when nothing
              # of the label reached the compiler: a rustc error or a test never reads as a memory stop.
              or (reading.get('compiled') is None and out_of_memory(None, text)))
    if memory:
        return text or f"its ELF program{f' ({elf})' if elf else ''} ran out of memory, so nothing was judged"
    if text.startswith(_HARNESS) or _INTERRUPTED.search(text):
        return text
    return None


def _state(value: Mapping[str, object]) -> str:
    """A label's state; a result recorded before DESIGN 20.63 says passed or failed."""
    state = value.get('state')
    return str(state) if state in STATES else ('passed' if value.get('passed') else 'failed')


def _functions(labels: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    """Each source function by its presented levels' states, and which pass at every level."""
    by_function: dict[str, dict[str, str]] = {}
    for label, value in labels.items():
        name, _, level = str(label).rpartition('/')
        by_function.setdefault(name or str(label), {})[level or 'all'] = _state(value)
    passing = sorted(name for name, levels in by_function.items() if all(state == 'passed' for state in levels.values()))
    return dict(total=len(by_function), passing_at_all_levels=f'{len(passing)} of {len(by_function)}', names=passing,
                levels={name: dict(sorted(levels.items())) for name, levels in sorted(by_function.items())})


# The two tables of a check's summary (Chang, 2026-11-01, DESIGN 20.118): a learner read the
# 176 failures of a cohort as "compile_diagnostic: 344" and a signature histogram, and the
# rustc errors only by paging a list of 40,000 lines, so the one pattern behind them (E0061
# and E0308 at the harness's call, from machine parameter lists) stayed unread. Both tables
# are measurements of the labels as the check read them and decide nothing.
_CODE = re.compile(r'\bE\d{4}\b')
_PAIR = re.compile(r'expected `([^`]*)`, found `([^`]*)`')
_DIGITS = re.compile(r'\d+')
SIGNATURE_ORDER = ('exact', 'adaptable', 'partial', 'mismatch', 'invalid', 'unmeasured')
OUTCOMES = ('passed', 'tests failed', 'rustc errors', 'no rustc verdict')
HEADLINES_PER_CODE = 4
PAIRS_PER_CODE = 3


def signature_status(entry: Mapping[str, object]) -> str:
    """A label's predicted signature reading: from a check's reading or a recorded label."""
    prediction = entry.get('signature_prediction')
    if isinstance(prediction, Mapping):
        return str(prediction.get('status') or 'unmeasured')
    return str(entry.get('signature') or 'unmeasured')


def outcome(entry: Mapping[str, object]) -> str:
    """A label's outcome in one of four words (OUTCOMES): passed; its text compiled and a unit test did
    not pass; rustc reported errors; no rustc verdict (nothing emitted, refused, out of memory, the
    harness failed or unmeasured)."""
    if entry.get('passed') or entry.get('state') == 'passed':
        return 'passed'
    if entry.get('compile_errors'):
        return 'rustc errors'
    if entry.get('compiled') or entry.get('failed_tests'):
        return 'tests failed'
    return 'no rustc verdict'


def error_code_table(entries: Mapping[str, Mapping[str, object]]) -> str:
    """rustc's errors across the labels that did not compile, one row per error code and headline.

    Numbers in a headline read N, so "takes 4 arguments but 2 arguments were supplied" and
    "takes 3 ... but 2 ..." are one row. A row counts its errors, the labels it is the first
    error of, and the labels it appears in at all; beneath the table, each code's most frequent
    expected/found pairs when rustc's text names them. Empty when no label has a rustc error.
    """
    errors: dict[tuple[str, str], int] = {}
    first: dict[tuple[str, str], int] = {}
    anywhere: dict[tuple[str, str], int] = {}
    code_first: dict[str, int] = {}
    code_anywhere: dict[str, int] = {}
    pairs: dict[str, dict[tuple[str, str], int]] = {}
    labels_with_errors = 0
    for entry in entries.values():
        texts = [str(text) for text in (entry.get('compile_errors') or ()) if str(text).strip()]
        if not texts:
            continue
        labels_with_errors += 1
        seen: set[tuple[str, str]] = set()
        for index, text in enumerate(texts):
            head = text.splitlines()[0]
            match = _CODE.search(head)
            code = match.group(0) if match else 'error'
            headline = _DIGITS.sub('N', (head[match.end():] if match else head).strip(' :')).strip() or '(no headline)'
            key = (code, headline)
            errors[key] = errors.get(key, 0) + 1
            if index == 0:
                first[key] = first.get(key, 0) + 1
                code_first[code] = code_first.get(code, 0) + 1
            seen.add(key)
            for expected, found in _PAIR.findall(text):
                pair = pairs.setdefault(code, {})
                pair[(expected, found)] = pair.get((expected, found), 0) + 1
        for key in seen:
            anywhere[key] = anywhere.get(key, 0) + 1
        for code in {code for code, _ in seen}:
            code_anywhere[code] = code_anywhere.get(code, 0) + 1
    if not errors:
        return ''
    by_code: dict[str, int] = {}
    for (code, _), count in errors.items():
        by_code[code] = by_code.get(code, 0) + count
    lines = [f"rustc errors of the {labels_with_errors} label(s) whose ast text did not compile: {sum(errors.values())} "
             "error(s). A row is one error code and headline (its numbers read N) with its errors, the labels it is "
             "the first error of, and the labels it appears in; a code with several headlines also has their sum.",
             '| rustc error | headline | errors | labels, first error | labels, any |',
             '| --- | --- | --- | --- | --- |']
    for code in sorted(by_code, key=lambda c: (-by_code[c], c)):
        rows = sorted(((headline, count) for (c, headline), count in errors.items() if c == code),
                      key=lambda item: (-item[1], item[0]))
        for headline, count in rows[:HEADLINES_PER_CODE]:
            key = (code, headline)
            lines.append(f"| {code} | {headline} | {count} | {first.get(key, 0)} | {anywhere.get(key, 0)} |")
        rest = rows[HEADLINES_PER_CODE:]
        if rest:
            keys = [(code, headline) for headline, _ in rest]
            lines.append(f"| {code} | {len(rest)} more headline(s) | {sum(count for _, count in rest)} | "
                         f"{sum(first.get(k, 0) for k in keys)} | {sum(anywhere.get(k, 0) for k in keys)} |")
        if len(rows) > 1:
            lines.append(f"| {code} | all {code} headlines | {by_code[code]} | {code_first.get(code, 0)} | "
                         f"{code_anywhere.get(code, 0)} |")
    for code in sorted(pairs, key=lambda c: (-by_code.get(c, 0), c)):
        top = sorted(pairs[code].items(), key=lambda item: (-item[1], item[0]))[:PAIRS_PER_CODE]
        lines.append(f"{code} expected/found, most frequent: "
                     + '; '.join(f"expected `{expected}`, found `{found}` ({count})" for (expected, found), count in top))
    return '\n'.join(lines)


def signature_state_table(entries: Mapping[str, Mapping[str, object]]) -> str:
    """Every label by its predicted source signature reading against its outcome (OUTCOMES), with totals."""
    if not entries:
        return ''
    cells: dict[tuple[str, str], int] = {}
    for entry in entries.values():
        key = (signature_status(entry), outcome(entry))
        cells[key] = cells.get(key, 0) + 1
    present = {status for status, _ in cells}
    statuses = [s for s in SIGNATURE_ORDER if s in present] + sorted(present - set(SIGNATURE_ORDER))
    lines = ["Every label by its predicted source signature reading (contracts/signature.yaml) against its outcome: "
             "passed; tests failed (its text compiled and a unit test did not pass); rustc errors; no rustc verdict "
             "(nothing emitted, refused, out of memory, the harness failed or unmeasured).",
             '| predicted signature | ' + ' | '.join(OUTCOMES) + ' | labels |',
             '| --- |' + ' --- |' * (len(OUTCOMES) + 1)]
    for status in statuses:
        counts = [cells.get((status, name), 0) for name in OUTCOMES]
        lines.append(f"| {status} | " + ' | '.join(str(count) for count in counts) + f" | {sum(counts)} |")
    totals = [sum(cells.get((status, name), 0) for status in statuses) for name in OUTCOMES]
    lines.append('| all | ' + ' | '.join(str(count) for count in totals) + f" | {len(entries)} |")
    return '\n'.join(lines)


def tables(entries: Mapping[str, Mapping[str, object]]) -> dict[str, str]:
    """The two summary tables as fields, each only when it has rows."""
    return {key: text for key, text in (('compile_errors', error_code_table(entries)),
                                        ('signature_states', signature_state_table(entries))) if text}


def summarize(outcome: Mapping[str, object], *, sequence: int, revision: str) -> dict[str, object]:
    """One whole-cohort measurement: each label passed, failed or unmeasured, with its raw measurement (DESIGN 20.50, 20.63)."""
    verdict = dict((outcome.get('example') or {}).get('verdict') or outcome.get('rotation_verdict') or {})
    variants = verdict.get('variants') or {}
    draw = outcome.get('draw') or {}
    # What each ELF's program held (DESIGN 20.37), and which programs a memory limit stopped or the kernel killed.
    programs = [p for p in (draw.get('programs') or ()) if isinstance(p, Mapping)]
    memory = {str(p.get('elf')): dict(p['memory']) for p in programs if isinstance(p.get('memory'), Mapping)}
    stopped = {elf: read for elf, read in sorted(memory.items()) if read.get('out_of_memory')}
    # The draw's row of each label's program: which ELF it is, and whether that program ended for memory.
    rows = {str(r.get('function')): r for r in (draw.get('per_function') or ())
            if isinstance(r, Mapping) and r.get('function')}
    labels: dict[str, dict[str, object]] = {}
    for label, reading in variants.items():
        label = str(label)
        row = rows.get(str(reading.get('function') or _function_of(label))) or {}
        elf = str(row.get('program') or '') or None
        # What the check read, in its own words: emitted or the refusal, the
        # first rustc error, how many tests passed; then every rustc error and
        # every test that did not pass.
        measured = [str(line) for line in reading.get('missing') or ()]
        passed = bool(reading.get('passed'))
        unmeasured = None if passed else _unmeasured(measured, reading=reading, row=row, elf=elf, stopped=stopped)
        labels[label] = dict(passed=passed, state='passed' if passed else 'unmeasured' if unmeasured else 'failed',
                             measured=measured,
                             **({'unmeasured': unmeasured} if unmeasured else {}),
                             **({'elf': elf} if elf else {}),
                             **({'compile_errors': [str(e) for e in reading['compile_errors']]}
                                if reading.get('compile_errors') else {}),
                             **({'failed_tests': [str(c) for c in reading['failed_tests']]}
                                if reading.get('failed_tests') else {}),
                             # Its ast text compiled (DESIGN 20.118): the outcome column of a label that did not pass.
                             **({'compiled': True} if reading.get('compiled') else {}),
                             signature=str((reading.get('signature_prediction') or {}).get('status')
                                           or 'unmeasured'),
                             # The explicit casts its ast text spells (DESIGN 20.32), when it emitted.
                             **({'casts': int(reading['casts'])} if reading.get('casts') is not None else {}),
                             # Our Rust reading of its ast text beside the source's (DESIGN 18.5): name -> [value, source].
                             **({'rust_reading': dict(reading['rust_reading'])} if reading.get('rust_reading') else {}))
    # The predicted signatures across the cohort, before any body emits (DESIGN 20.29).
    signatures: dict[str, int] = {}
    for value in labels.values():
        signatures[value['signature']] = signatures.get(value['signature'], 0) + 1
    states = {state: sum(1 for value in labels.values() if value['state'] == state) for state in STATES}
    summary = dict(schema=SCHEMA, sequence=int(sequence), revision=str(revision),
                   measured_at=datetime.now(timezone.utc).isoformat(),
                   served=bool(outcome.get('served_from')), ran=bool(outcome.get('ran')),
                   passed=states['passed'], failed=states['failed'], unmeasured=states['unmeasured'],
                   total=len(labels), labels=labels, functions=_functions(labels),
                   signatures=dict(sorted(signatures.items())),
                   # The two summary tables (DESIGN 20.118), as text, from these labels.
                   **tables(labels))
    # The cohort's ast texts against the readability targets (DESIGN 20.40): the harness's numbers
    # and our Rust reading, summed in all and per optimization level, from the check's own entries.
    from ..oracle.readability_targets import graded, standing
    per_function = (outcome.get('levels') or {}).get('per_function') or {}
    plans = {}
    for name, entry in per_function.items():
        ast = (entry.get('levels') or {}).get('rust') or {}
        if ast.get('function_plan'):
            plans[str(name)] = dict(ast['function_plan'], artifact_emitted=ast.get('state') == 'emitted')
    if plans:
        from ..emit.rust_spans import SCHEMA as RUST_SPAN_SCHEMA
        measured_coverage = [(p, p['instruction_coverage']) for p in plans.values()
                             if isinstance(p.get('instruction_coverage'), Mapping)
                             and p.get('rust_emission', {}).get('schema') == RUST_SPAN_SCHEMA]
        input_instructions = sum(c['total'] for _, c in measured_coverage)
        covered_instructions = sum(c['covered'] for p, c in measured_coverage if p['artifact_emitted'])
        summary['function_plans'] = dict(
            total=len(plans), artifacts=sum(p['artifact_emitted'] for p in plans.values()),
            statuses={state: sum(p.get('status') == state for p in plans.values())
                      for state in ('missing', 'invalid', 'partial', 'complete')},
            unknowns=sum(len(p.get('unknowns', ())) for p in plans.values()),
            uncovered_instructions=sum(len(p.get('uncovered_instructions', ())) for p in plans.values()),
            instruction_coverage=dict(
                schema=RUST_SPAN_SCHEMA, covered=covered_instructions, total=input_instructions,
                uncovered=input_instructions - covered_instructions,
                percent=(100.0 * covered_instructions / input_instructions
                         if input_instructions and len(measured_coverage) == len(per_function) else None),
                measured_functions=len(measured_coverage), functions=len(per_function)),
            per_function=plans)
    reading = standing(per_function) if per_function else None
    if graded(reading):
        summary['readability'] = reading
    # The engine's own words about a refused rule base travel with the result:
    # every lane reads the same refusal, with who published since the last clean check.
    refused = sorted(str(label) for label, reading in variants.items() if reading.get('engine_refused'))
    if refused:
        summary['rule_base'] = dict(labels=refused, evidence=str(variants[refused[0]]['engine_refused']))
    # What each ELF's program held, in brief, and in full for those that ran out of
    # memory: every lane shares the container, so every lane reads it.
    if memory:
        summary['memory'] = {elf: _brief(read) for elf, read in sorted(memory.items())}
    if stopped:
        summary['out_of_memory'] = stopped
    return summary


def _brief(read: Mapping[str, object]) -> dict[str, object]:
    """One ELF's memory in a line: its total, its three largest relations, whether it ran out."""
    return dict(held=read.get('held'), facts=read.get('facts'), state=read.get('state'),
                **({'stopped_by': read['stopped_by']} if read.get('stopped_by') else {}),
                largest=[f"{row.get('relation')} {row.get('rows')} rows {row.get('held')} ({row.get('producer')})"
                         for row in list(read.get('largest') or ())[:3] if isinstance(row, Mapping)],
                # Its largest FlowLog runs, finished, by peak resident size (DESIGN 20.65).
                **({'largest_flowlog_runs': [f"{run.get('stage')} peak {run.get('peak_resident')} ({run.get('seconds')} s"
                                             + (f"; {run['cache']}" if run.get('cache') else '') + ')'
                                             for run in list(read.get('flowlog_runs') or ())[:2] if isinstance(run, Mapping)]}
                   if read.get('flowlog_runs') else {}),
                **({'read_memory': read['read_memory']} if read.get('read_memory') else {}))


def _measured(value: Mapping[str, object] | None) -> str:
    """A label's measurement in one line, as the check read it; empty for a result measured before DESIGN 20.50."""
    lines = [str(line).splitlines()[0] if str(line) else '' for line in (value or {}).get('measured') or ()]
    return '; '.join(line for line in lines if line)


def notice(latest: Mapping[str, object], previous: Mapping[str, object] | None, track: str) -> dict[str, object]:
    """What one learner reads about a cohort result: every label's state and what changed since its last.

    Every lane reads the same result (DESIGN 20.50); ``track`` only says whether a refused
    rule base names this learner among the workers who published since the last clean check.
    """
    labels = latest['labels']
    before = (previous or {}).get('labels') or {}
    states = {label: _state(value) for label, value in labels.items()}
    failing, unmeasured = {}, {}
    for label, value in sorted(labels.items()):
        if states[label] == 'passed':
            continue
        if states[label] == 'unmeasured':
            unmeasured[label] = str(value.get('unmeasured') or _measured(value) or 'no measurement reached it')
            continue
        failing[label] = dict(measured=_measured(value),
                              **({'signature': value['signature']} if 'signature' in value else {}),
                              **({'casts': value['casts']} if 'casts' in value else {}))
    elfs = sorted({str(labels[label]['elf']) for label in unmeasured if labels[label].get('elf')})
    was = {label: _state(value) for label, value in before.items()}
    newly_passing = sorted(l for l in labels if states[l] == 'passed' and was.get(l) == 'failed')
    regressions = sorted(l for l in labels if states[l] == 'failed' and was.get(l) == 'passed')
    newly_unmeasured = sorted(l for l in labels if states[l] == 'unmeasured' and was.get(l) in ('passed', 'failed'))
    measured_again = {l: states[l] for l in sorted(labels) if states[l] != 'unmeasured' and was.get(l) == 'unmeasured'}
    changed = {}
    if previous is not None:
        for label, entry in failing.items():
            text = _measured(before.get(label))
            if was.get(label) == 'failed' and text and text != entry['measured']:
                changed[label] = dict(was=text, now=entry['measured'])
    functions = latest.get('functions') or _functions(labels)
    refusal = latest.get('rule_base')
    return dict(
        kind='team_cohort_check', sequence=latest['sequence'], revision=latest['revision'],
        measured_at=latest['measured_at'], passed=f"{latest['passed']} of {latest['total']}",
        failed_count=len(failing), unmeasured_count=len(unmeasured),
        functions_passing_at_all_levels=dict(count=functions['passing_at_all_levels'], names=list(functions['names'])),
        passing=sorted(label for label in labels if states[label] == 'passed'),
        failing=failing,
        **({'unmeasured': dict(
            summary=(f"{len(unmeasured)} of {latest['total']} labels unmeasured"
                     + (f" ({', '.join(elfs)})" if elfs else '')
                     + ": no measurement reached them, so they neither pass nor fail; each line says why"),
            labels=unmeasured)} if unmeasured else {}),
        **({'signatures': latest['signatures']} if latest.get('signatures') else {}),
        # The two tables from the labels as recorded (DESIGN 20.118), so a result recorded before them has them too.
        **tables(labels),
        **({'function_plans': _plan_notice(latest['function_plans'])} if latest.get('function_plans') else {}),
        **({'readability': _readability(latest, previous)} if latest.get('readability') else {}),
        **({'rule_base_refused': dict(refusal, yours=track in (refusal.get('authors') or ()))} if refusal else {}),
        **({'out_of_memory': latest['out_of_memory']} if latest.get('out_of_memory') else {}),
        **({'memory': latest['memory']} if latest.get('memory') else {}),
        changes_since_your_last=(None if previous is None else dict(
            from_sequence=previous['sequence'], newly_passing=newly_passing, regressions=regressions,
            newly_unmeasured=newly_unmeasured, measured_again=measured_again, measurement_changed=changed)),
        note=('Background whole-cohort check of the newest published revision, run after publications. It '
              'spent no check and nothing waited for it; it may already be older than the base you are editing. '
              'Every label of the cohort is in one of three states: passed; failed, measured and not passing; '
              'unmeasured, reached by no measurement. passed counts the passing labels of the whole cohort, '
              'failed_count and unmeasured_count the other two. '
              'failing holds every measured label that did not pass with its measurement as the check read it: '
              'whether it emitted (or the refusal, in its own words), the first rustc error, or how many of its '
              'unit tests passed; check returns every rustc error and every test that did not pass. A refusal '
              'upstream (no recovered target, a refused rule base) hides what lies behind it. '
              'unmeasured, when present, holds every label no measurement reached, each with why in the check\'s '
              'own words: its ELF program ran out of memory or was killed, the oracle harness failed, or the '
              'evaluation was interrupted. An unmeasured label says nothing about its rules and is neither a pass '
              'nor a regression. functions_passing_at_all_levels counts the source functions whose every presented '
              'optimization level passed, and names them. '
              'rule_base_refused, when present, is the native engine refusing the published rules, in its own '
              'words, with the workers who published since the last clean check. signatures counts the labels '
              'by their predicted source signature reading (contracts/signature.yaml), measured before any body '
              'emits; compile_errors tables rustc\'s errors across the labels that did not compile by code and '
              'headline, with each code\'s most frequent expected/found pairs; signature_states tables every label '
              'by that reading against its outcome. '
              'A label\'s casts are the explicit casts its ast text spells (DESIGN 20.32), a count that '
              'decides nothing. memory is what each ELF\'s program held, measured; out_of_memory, when present, '
              'names the ELFs whose program a memory limit stopped or the kernel killed, with what they held and '
              'what the process held beside them, and read_memory reads every relation of any of them. '
              'readability is the cohort\'s ast texts against the training targets (DESIGN 20.40), in all and '
              'per optimization level, beside the check you last received, with our Rust reading; a target is '
              'a goal and decides nothing. function_plans.instruction_coverage sums unique input instructions '
              'linked to identified statements in final Rust, excluding instructions owned by explicit unknown nodes; '
              'IDs and exact spans are validated again after reconstruction and folded statement origins are united. '
              'Whole-function text nodes earn no coverage. These are provenance claims, not semantic proof. Its percentage weights '
              'instructions rather than functions and is unmeasured when any input lacks coverage data; '
              'a missing final Rust artifact contributes zero covered instructions. '
              'historical_instruction_coverage, when present, predates statement-ID enforcement and is not '
              'a measurement under this contract. '
              'changes_since_your_last compares with the check you last received: '
              'newly_passing and regressions are measured changes between passed and failed; newly_unmeasured '
              'names the labels a measurement reached then and none reached now; measured_again the labels '
              'unmeasured then and measured now, with their state; measurement_changed the failing labels whose '
              'measurement reads differently.'))


def _plan_notice(plan):
    """Label a saved older report without rewriting its historical measurement."""
    from ..emit.rust_spans import SCHEMA
    coverage = plan.get('instruction_coverage') or {}
    if coverage.get('schema') == SCHEMA:
        return plan
    return dict(plan, historical_instruction_coverage=coverage or None,
        instruction_coverage=dict(schema=SCHEMA, covered=None, total=None, uncovered=None,
            percent=None, measured_functions=0, functions=len(plan.get('per_function', {}))))


def _readability(latest: Mapping[str, object], previous: Mapping[str, object] | None) -> str:
    """The cohort's readability table, with the all-levels column of the check this learner last received."""
    from ..oracle.readability_targets import table
    earlier = (previous or {}).get('readability')
    return table(latest['readability'], previous=earlier,
                 previous_label=f"check at {previous['sequence']}, all levels" if earlier else '')


class CohortStore:
    """Durable results and per-learner delivery under ``<root>/cohort``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._latest = self._read('LATEST.json')
        self.delivered = self._read('DELIVERED.json') or {}

    def _read(self, name):
        path = self.root / name
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None

    def _write(self, name, value):
        from ..rulebase.repository import _atomic_write
        _atomic_write(self.root / name, json.dumps(value, indent=2, sort_keys=True) + '\n')

    def latest(self):
        return self._latest

    def at(self, sequence):
        return None if sequence is None else self._read(f'check-{int(sequence)}.json')

    def record(self, summary):
        self._write(f"check-{summary['sequence']}.json", summary)
        if self._latest is None or summary['sequence'] >= self._latest['sequence']:
            self._latest = summary
            self._write('LATEST.json', summary)

    def current(self, track):
        """The newest result rendered for a fresh run, with nothing of an earlier one to compare; counted delivered."""
        latest = self._latest
        if latest is None:
            return None
        rendered = notice(latest, None, track)
        self.delivered[track] = latest['sequence']
        self._write('DELIVERED.json', self.delivered)
        return rendered

    def settle(self, track):
        """A new run starts at the newest result (DESIGN 20.48): nothing older is owed to it."""
        latest = self._latest
        if latest is None:
            return
        self.delivered[track] = latest['sequence']
        self._write('DELIVERED.json', self.delivered)

    def take(self, track):
        """The newest result this learner has not received, rendered once; None when current."""
        latest = self._latest
        if latest is None:
            return None
        seen = self.delivered.get(track)
        if seen is not None and seen >= latest['sequence']:
            return None
        rendered = notice(latest, self.at(seen), track)
        self.delivered[track] = latest['sequence']
        self._write('DELIVERED.json', self.delivered)
        return rendered
