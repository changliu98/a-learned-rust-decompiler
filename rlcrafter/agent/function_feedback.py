"""What the learner reads about one function episode (DESIGN 20.125, 20.126).

Chang, 2026-11-01: the feedback shows what Oxidizer-eval reports, beside the
source function's own numbers; the instruction coverage; the compile and test
results of the output spliced into the original crate; and the original Rust
function, so the learner sees what a good decompilation of this function looks
like, and optimizes on its own. No targets, no ladder of unused levels, no
rotation verdicts. Chang, 2026-11-02: Oxidizer's own row on the same function is
the reference beside ours and the source's, its Rust text in its own section, and
the reference mark (``oxidizer_mark``) reports rotation readability. Rotation
also requires compilation and the configured target-sensitive test pass rate;
cumulative batches also require pooled final Rust instruction coverage.

One renderer serves ``check``, the trial tools and the publication feedback
under the function-context policy. A payload is read for the one active
function: its Rust (the one text level), the FunctionPlan's coverage, the Cargo oracle's verdict,
the harness's metrics and our Rust reading, the record's source and tests.
Everything the renderer does not place in a named section stays whole under
``details``.
"""
from __future__ import annotations

import json
from typing import Mapping, Sequence

from ..emit import LEVELS
from ..oracle.oxidizer_eval import METRICS, LOWER_IS_BETTER
from ..oracle.rust_reading import LOWER_IS_BETTER as READING_LOWER, PROPERTIES as READING_PROPERTIES
from .oxidizer_mark import label, mark_line, pooled_f1
from .rotation_policy import batch_tests, test_rate

DIRECTIONS = ("Lower is better for cyclomatic complexity, lines of code, variables, operators, gotos and extraneous "
              "function calls; higher for matched strings, calls, macros and type F1. The goal column is another "
              "decompiler's output for this function, graded by the same harness (in a batch episode its output for "
              "the function's O3 build, the one row every level is measured against); the source column is the "
              "harness's reading of the original. None of these numbers claims correctness.")
REFERENCE_NOTE = ("The goal output for this function: what another decompiler produced from the same stripped binary, "
                  "graded by the same harness. It is the column to reach, not the original and not a correct program.")
# The six Rust properties (Chang, 2026-11-16, DESIGN 20.208): our Rust reading's counts by property
# (rust_reading.PROPERTIES) and, beside them, the harness rows that measure the same property.
TYPES_RECOVERED = "source types recovered"   # the harness's type recovery pooled over its categories: tp/(tp+fn)
PROPERTY_HARNESS = {"library idiom": ("# Matched Function Calls", "# Matched Macro Calls", "# Matched String Literals",
                                      "# Extraneous Function Calls")}
PROPERTY_DIRECTIONS = (
    "lower is better, except that "
    + ", ".join(count for _, counts in READING_PROPERTIES for count in counts if count not in READING_LOWER)
    + " read toward the source's count and "
    + ", ".join([TYPES_RECOVERED, *[label(metric) for metrics in PROPERTY_HARNESS.values() for metric in metrics
                                    if metric not in LOWER_IS_BETTER]])
    + " read higher is better.")
AT_THE_SOURCE = ("A label is at the source on a property when each lower-is-better count is at most the source's, "
                 "each toward-the-source count equals it and each higher-is-better row reaches it.")
SOURCE_NOTE =("The original function as the prepared crate holds it. Preparation added #[inline(never)] and the "
               "export_name attribute to keep the symbol at every optimization level; nothing else of the text is ours. Executable "
               "pipeline stages never see it; it is here for you, the judge splices your output in its place.")


def _num(value) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.3g}"


def _pct(value) -> str:
    return "-" if value is None else f"{float(value) * 100:.1f}".rstrip("0").rstrip(".") + "%"


def judged_levels(levels: Mapping) -> list[tuple[str, Mapping]]:
    """The levels that hold rows, in ladder order: under function context the output channel alone."""
    found = []
    for level in LEVELS:
        item = levels.get(level) if isinstance(levels, Mapping) else None
        if isinstance(item, Mapping) and item.get("state") not in (None, "no rows"):
            found.append((level, item))
    return found


_COVERAGE_COUNTS = ('total', 'covered', 'unresolved', 'retained', 'gained', 'lost', 'still_unresolved')


def _coverage_step_table(steps: Sequence[Mapping], heading: str) -> list[str]:
    if not steps:
        return []
    lines = ['', heading, '',
             '| Step | Covered / target | Unresolved | Retained | Gained | Lost | Still unresolved |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in steps:
        cells = [f"{row['step']} ({row['phase']})", f"{_num(row['covered'])} / {_num(row['total'])}"]
        cells.extend(_num(row.get(key)) for key in _COVERAGE_COUNTS[2:])
        lines.append('| ' + ' | '.join(cells) + ' |')
    lines.extend(['', 'Transitions compare instruction-ID sets with the preceding row; the first row has no predecessor. '
                  'Holes earn no coverage. Analysis substeps are not full representations.'])
    return lines


def _batch_coverage_lines(names: Sequence[str], per_function: Mapping) -> list[str]:
    """Sum label-local counts only when the measured step sequences agree."""
    groups, measured = {}, 0
    for name in names:
        item = ((per_function.get(name) or {}).get('levels') or {}).get('rust') or {}
        steps = (item.get('function_plan') or {}).get('coverage_steps') or []
        if not steps:
            continue
        measured += 1
        signature = tuple((row['step'], row['phase'], row['representation']) for row in steps)
        if signature not in groups:
            groups[signature] = dict(labels=1, rows=[dict(row) for row in steps])
            continue
        group = groups[signature]
        group['labels'] += 1
        for total, row in zip(group['rows'], steps, strict=True):
            for key in _COVERAGE_COUNTS:
                total[key] = (total[key] + row[key]
                              if total.get(key) is not None and row.get(key) is not None else None)
    lines = []
    for group in groups.values():
        lines.extend(_coverage_step_table(group['rows'],
            f"Instruction coverage by step ({group['labels']} of {len(names)} labels; same step sequence):"))
    if measured < len(names):
        lines.append(f'Instruction coverage by step: not measured for {len(names) - measured} of {len(names)} labels; '
                     'those labels are excluded from the step tables, not counted as zero.')
    return lines


def coverage_lines(plan: Mapping | None) -> list[str]:
    if not isinstance(plan, Mapping):
        return ["instruction provenance coverage: not measured (no FunctionPlan was produced)"]
    coverage = plan.get("instruction_coverage") or {}
    before = plan.get("pre_optimization_instruction_coverage") or {}
    line = (f"instruction provenance coverage: {_num(coverage.get('covered'))}/{_num(coverage.get('total'))}"
            f" ({_num(coverage.get('percent'))}%) represented in the final Rust")
    if before and before.get("covered") != coverage.get("covered"):
        line += f"; before reconstruction {_num(before.get('covered'))}/{_num(before.get('total'))}"
    not_represented = coverage.get("uncovered")
    if not_represented is None and coverage.get("total") is not None and coverage.get("covered") is not None:
        not_represented = int(coverage["total"]) - int(coverage["covered"])
    if not_represented is not None:
        line += f"; not represented {_num(not_represented)}"
    unowned = plan.get("uncovered_instructions") or []
    line += f"; owned by no plan node {len(unowned)}"
    unknowns = plan.get("unknowns") or []
    line += f"; unknowns {len(unknowns)}"
    if plan.get("refusals"):
        line += f"; plan refusals {len(plan['refusals'])}"
    lines = [line]
    if plan.get("status") and plan.get("status") != "complete":
        lines.append(f"plan status: {plan['status']}")
    lines.extend(_coverage_step_table(plan.get('coverage_steps') or [], 'Instruction coverage by step:'))
    return lines


def _oxidizer_status(reference: Mapping | None, looked_up: bool = True) -> str | None:
    """Why the goal column is empty, when it is; a call that never read the goal says so, not "none"."""
    if reference is None:
        return "goal: none is prepared for this function" if looked_up else "goal: not looked up on this call"
    if reference.get("status") == "graded":
        return None
    why = reference.get("reason") or reference.get("error") or reference.get("status") or "no result"
    return f"goal: the goal decompiler produced nothing gradable for this function ({why})"


def oxidizer_table(readability: Mapping | None, oxidizer: Mapping | None = None, mark: Mapping | None = None,
                   looked_up: bool = True, directions: bool = True) -> list[str]:
    """The harness's metrics: ours beside the goal column and the source's, type recovery, then the goal line."""
    reference = oxidizer if isinstance(oxidizer, Mapping) else None
    theirs = (reference or {}).get("metrics") if isinstance((reference or {}).get("metrics"), Mapping) else {}
    their_f1 = (reference or {}).get("type_f1") if isinstance((reference or {}).get("type_f1"), Mapping) else {}
    rows: list[str] = []
    metrics = readability.get("metrics") if isinstance(readability, Mapping) else None
    if not isinstance(readability, Mapping) or (readability.get("instrument") != "oxidizer-eval" and "not_scored" not in readability) or not (metrics or "not_scored" in readability):
        rows.append("readability: not measured")
    elif "not_scored" in readability:
        rows.append(f"readability: not scored -- {readability['not_scored']}")
    else:
        rows += ["| metric | ours | goal | source |", "| --- | --- | --- | --- |"]
        for metric in [*METRICS, *[m for m in metrics if m not in METRICS]]:
            cell = metrics.get(metric)
            if not isinstance(cell, Mapping):
                continue
            rows.append(f"| {label(metric)} | {_num(cell.get('value'))} | {_num(theirs.get(metric))} | {_num(cell.get('source'))} |")
        types = readability.get("types") or {}
        per_category = [f"{category} tp {_num(found.get('tp'))} fp {_num(found.get('fp'))} fn {_num(found.get('fn'))}"
                        for category, found in types.items() if isinstance(found, Mapping)
                        and any(float(found.get(key) or 0) for key in ("tp", "fp", "fn"))]
        pooled = pooled_f1(types)
        if pooled["precision"] is None and pooled["recall"] is None:
            rows.append("type recovery: nothing to compare (no typed variable on either side)")
        else:
            rows.append(f"type F1: ours {_pct(pooled['f1'])} (precision {_pct(pooled['precision'])}, recall {_pct(pooled['recall'])}; "
                        f"tp {_num(pooled['tp'])}, fp {_num(pooled['fp'])}, fn {_num(pooled['fn'])})"
                        + (f", goal {_pct(their_f1['f1'])} (tp {_num(their_f1.get('tp'))}, fp {_num(their_f1.get('fp'))}, "
                           f"fn {_num(their_f1.get('fn'))})" if their_f1.get("f1") is not None else "")
                        + ("; ours per category: " + "; ".join(per_category) if per_category else ""))
    status = _oxidizer_status(reference, looked_up)
    if status:
        rows.append(status)
    if directions:
        rows.append(DIRECTIONS)
    if mark is not None:
        rows.append(mark_line(mark))
    return rows


def _property_cell(name: str, value, source, better: str) -> dict:
    """One measure of a property; ``at_source`` is None when either side was not measured."""
    if value is None or source is None:
        return {"name": name, "value": None, "source": None, "better": better, "at_source": None}
    value, source = float(value), float(source)
    met = value <= source if better == "lower" else value == source if better == "source" else value >= source
    return {"name": name, "value": value, "source": source, "better": better, "at_source": met}


def property_cells(readability: Mapping | None, reading: Mapping | None) -> list[tuple[str, list[dict]]]:
    """Every Rust property of one text: our reading's counts and the harness rows that measure the same property."""
    counts = reading.get("counts") if isinstance(reading, Mapping) else None
    counts = counts if isinstance(counts, Mapping) else {}
    graded = isinstance(readability, Mapping) and "not_scored" not in readability
    metrics = readability.get("metrics") if graded else None
    metrics = metrics if isinstance(metrics, Mapping) else {}
    rows = []
    for name, members in READING_PROPERTIES:
        cells = []
        if name == "types":
            pooled = pooled_f1(readability.get("types") or {}) if metrics else None
            cells.append(_property_cell(TYPES_RECOVERED, pooled["tp"] if pooled else None,
                                        pooled["tp"] + pooled["fn"] if pooled else None, "higher"))
        for count in members:
            cell = counts.get(count)
            cell = cell if isinstance(cell, Mapping) else {}
            cells.append(_property_cell(count, cell.get("value"), cell.get("source"),
                                        "lower" if count in READING_LOWER else "source"))
        for metric in PROPERTY_HARNESS.get(name, ()):
            cell = metrics.get(metric)
            cell = cell if isinstance(cell, Mapping) else {}
            cells.append(_property_cell(label(metric), cell.get("value"), cell.get("source"),
                                        "lower" if metric in LOWER_IS_BETTER else "higher"))
        rows.append((name, cells))
    return rows


def _at_source(cells: Sequence[Mapping]) -> bool | None:
    """Whether every measure of a property is at the source; None when one of them was not measured."""
    if any(cell["at_source"] is None for cell in cells):
        return None
    return all(cell["at_source"] for cell in cells)


def _cell_text(cell: Mapping) -> str:
    if cell["at_source"] is None:
        return f"{cell['name']} not measured"
    return f"{cell['name']} {_num(cell['value'])}/{_num(cell['source'])}"


def _read(reading) -> bool:
    return isinstance(reading, Mapping) and bool(reading.get("counts"))


# The record of the reconstruction steps holds our reading of the Rust that entered each step and of the Rust it
# returned (rust_optimization.reading): the line count and every count of the six properties. Chang, 2026-11-18
# (DESIGN 20.220): the learner reads the counts before the pass beside those of the final text. Since DESIGN
# 20.224 the pass is a chain of reconstruction steps: the reading before reconstruction is the one that entered
# the first step, and with two or more steps each step's own reading follows.
_BEFORE_COUNTS = tuple(count for _, counts in READING_PROPERTIES for count in counts)


def _reconstruction_steps(optimization) -> list[Mapping]:
    """The steps a record holds, in order; a record from before DESIGN 20.224 is its one step."""
    if not isinstance(optimization, Mapping):
        return []
    steps = [step for step in optimization.get("steps") or () if isinstance(step, Mapping)]
    if not steps and isinstance(optimization.get("before"), Mapping):
        steps = [optimization]
    return steps


def _before_optimizer(optimization) -> tuple[Mapping, Mapping] | None:
    """Our reading of one text before and after reconstruction; None where no record of a step holds it."""
    steps = _reconstruction_steps(optimization)
    if not steps:
        return None
    before, after = steps[0].get("before"), steps[-1].get("after")
    if not isinstance(before, Mapping) or not before:
        return None
    return before, after if isinstance(after, Mapping) else {}


def _before_text(before: Mapping, after: Mapping) -> str:
    return "; ".join([f"lines {_num(before.get('lines'))} ({_num(after.get('lines'))} after it)",
                      *(f"{count} {_num(before.get(count))}" for count in _BEFORE_COUNTS)])


def _reading_text(reading: Mapping) -> str:
    return "; ".join([f"lines {_num(reading.get('lines'))}",
                      *(f"{count} {_num(reading.get(count))}" for count in _BEFORE_COUNTS)])


def _step_lines(optimization) -> list[str]:
    """With two or more reconstruction steps, our reading of the Rust each step returned, in order."""
    steps = _reconstruction_steps(optimization)
    if len(steps) < 2:
        return []
    return [f"  after reconstruction step {step.get('step')}, our reading of the Rust it returned: "
            + _reading_text(step.get("after") if isinstance(step.get("after"), Mapping) else {}) for step in steps]


def property_lines(readability: Mapping | None, reading: Mapping | None,
                   optimization: Mapping | None = None) -> list[str]:
    """One text's Rust properties: each property's counts, ours/source, then the properties at the source and,
    where reconstruction ran, our reading of the Rust that entered it and, with several steps, left each."""
    if not isinstance(reading, Mapping):
        return []
    if not _read(reading):
        notes = "; ".join(str(note) for note in reading.get("notes") or ()) or "no counts"
        return [f"Rust reading: not taken -- {notes}"]
    rows = property_cells(readability, reading)
    lines = ["Rust properties, ours/source: " + PROPERTY_DIRECTIONS]
    lines.extend(f"  {name}: " + "; ".join(_cell_text(cell) for cell in cells) for name, cells in rows)
    met = [name for name, cells in rows if _at_source(cells)]
    lines.append(f"  at the source: {len(met)} of {len(rows)}" + (f" ({', '.join(met)})" if met else ""))
    entered = _before_optimizer(optimization)
    if entered:
        lines.append("  before reconstruction, our reading of the Rust that entered it: " + _before_text(*entered))
        lines.extend(_step_lines(optimization))
    return lines


def _batch_property_lines(names: Sequence[str], per_function: Mapping, rates: Mapping) -> list[str]:
    """The batch's Rust properties: per property, the labels at the source among those that meet the test
    criterion, then every read label's counts summed, then our reading before reconstruction summed over
    the read labels it ran on and, with several steps, after each step. A label without a reading is left
    out, never a zero."""
    order = [name for name, _ in READING_PROPERTIES]
    totals = {name: {cell["name"]: [0.0, 0.0] for cell in cells} for name, cells in property_cells(None, None)}
    at_source, unmeasured = dict.fromkeys(order, 0), dict.fromkeys(order, 0)
    eligible, read = 0, 0
    entered_totals, returned_lines, optimized = dict.fromkeys(("lines", *_BEFORE_COUNTS), 0), 0, 0
    step_totals: dict[str, list] = {}  # step -> [labels, summed reading of the Rust it returned], in chain order
    for name in names:
        item = ((per_function.get(name) or {}).get("levels") or {}).get("rust") or {}
        passes = bool((rates.get(name) or {}).get("eligible"))
        eligible += passes
        if not _read(item.get("rust_reading")):
            if passes:
                for found in order:
                    unmeasured[found] += 1
            continue
        read += 1
        entered = _before_optimizer(item.get("optimization"))
        if entered:
            optimized += 1
            for count in entered_totals:
                entered_totals[count] += entered[0].get(count) or 0
            returned_lines += entered[1].get("lines") or 0
            steps = _reconstruction_steps(item.get("optimization"))
            for step in steps if len(steps) > 1 else ():
                left = step.get("after") if isinstance(step.get("after"), Mapping) else {}
                held = step_totals.setdefault(str(step.get("step")), [0, dict.fromkeys(entered_totals, 0)])
                held[0] += 1
                for count in held[1]:
                    held[1][count] += left.get(count) or 0
        for found, cells in property_cells(item.get("readability"), item.get("rust_reading")):
            for cell in cells:
                if cell["at_source"] is not None:
                    totals[found][cell["name"]][0] += cell["value"]
                    totals[found][cell["name"]][1] += cell["source"]
            if passes:
                met = _at_source(cells)
                at_source[found] += met is True
                unmeasured[found] += met is None
    if not read:
        return []
    threshold = batch_tests(rates)["threshold"]
    lines = [f"Rust properties of the batch: of the {eligible} labels that compile and pass at least {threshold:.0%} of "
             "their target-sensitive tests, the labels at the source on each property; then the counts summed over "
             f"the {read} labels read, ours/source."]
    for found in order:
        lines.append(f"  {found}: {at_source[found]}"
                     + (f" ({unmeasured[found]} not measured)" if unmeasured[found] else "") + " -- "
                     + "; ".join(f"{cell} {_num(ours)}/{_num(source)}" for cell, (ours, source) in totals[found].items()))
    if optimized:
        lines.append(f"  before reconstruction, our reading summed over the {optimized} "
                     f"label{'' if optimized == 1 else 's'} it ran on: "
                     + _before_text(entered_totals, {"lines": returned_lines}))
        for step, (labels, totals_after) in step_totals.items():
            lines.append(f"  after reconstruction step {step}, our reading summed over the {labels} "
                         f"label{'' if labels == 1 else 's'} it ran on: " + _reading_text(totals_after))
    lines.append(AT_THE_SOURCE + " " + PROPERTY_DIRECTIONS[0].upper() + PROPERTY_DIRECTIONS[1:])
    return lines


def _tests_line(item: Mapping) -> str:
    tests = item.get("tests") or {}
    if not tests:
        return "tests: not run"
    cases, passed = int(tests.get("cases") or 0), int(tests.get("passed") or 0)
    evidence = item.get("test_evidence") or {}
    mapped = evidence.get("mapped_tests")
    sensitive = evidence.get("sensitive_tests")
    line = (f"tests: {mapped['passed']}/{mapped['cases']} mapped target cases passed; "
            f"{passed}/{cases} baseline crate cases passed" if mapped is not None else
            f"tests: {passed}/{cases} cases passed")
    if sensitive is not None:
        line += f"; {sensitive['passed']}/{sensitive['cases']} original target-sensitive cases passed"
    others = [f"{tests[key]} {key.replace('_', ' ')}" for key in ("failed", "crashed", "timed_out", "not_run") if tests.get(key)]
    if others:
        line += " (" + ", ".join(others) + ")"
    if cases == 0:
        line += "; zero cases prove nothing"
    if evidence:
        line += f"; overall test status: {item.get('test_status', 'unknown')}"
    return line


def _compile_line(item: Mapping, package: str | None, build: str = "o3") -> str:
    level = str(build or "o3").upper()
    where = f" (spliced into {package} at {level})" if package else f" (spliced into the original crate at {level})"
    if item.get("compiled") is None:
        return f"compile{where}: not judged -- {item.get('not_judged', 'the oracle was not asked')}"
    status = item.get("compile_status", "pass" if item.get("compiled") else "unknown")
    if status == "pass":
        return f"compile{where}: pass" + (f", {len(item['warnings'])} warning(s)" if item.get("warnings") else "")
    refused = item.get("refused") or {}
    if refused:
        return (f"compile{where}: refused ({refused.get('cause')}): {refused.get('reason')}"
                + (" -- the oracle's own environment, not your text" if refused.get("advisory") else ""))
    return f"compile{where}: {status} ({item.get('verdict')}); {len(item.get('errors') or ())} error(s), each whole in section errors"


def level_summary(level: str, item: Mapping, package: str | None, oxidizer: Mapping | None = None,
                  mark: Mapping | None = None, looked_up: bool = True, build: str = "o3",
                  directions: bool = True) -> list[str]:
    """One judged level in a few lines: emission, coverage, compile, tests, the harness with Oxidizer's row, the mark, our reading."""
    lines = []
    state = item.get("state")
    if state == "refused":
        refusals = list(item.get("refusals") or ())
        lines.append(f"emission ({level}): refused -- {len(refusals)} refusal(s), each whole in section refusals")
        lines.extend(coverage_lines(item.get("function_plan")))
        return lines
    lines.append(f"emission ({level}): {item.get('symbol', '')} ({item.get('language')}, {item.get('lines')} lines)"
                 + ("; reconstruction applied" if item.get("optimization") else ""))
    lines.extend(coverage_lines(item.get("function_plan")))
    lines.append(_compile_line(item, package, build))
    lines.append(_tests_line(item))
    if item.get("signature_differs"):
        lines.append(f"called through the original signature; the text declares {item.get('candidate_signature')}")
    lines.extend(oxidizer_table(item.get("readability"), oxidizer, mark, looked_up, directions=directions))
    lines.extend(property_lines(item.get("readability"), item.get("rust_reading"), item.get("optimization")))
    return lines


def _case_text(case: Mapping) -> str:
    from .observation import case_line
    return case_line(case)


def evidence_sections(name: str, item: Mapping, issues: Sequence) -> list[tuple[str, str, str]]:
    """Refusals, every compiler error whole, the test cases that did not pass, warnings, the plan's gaps."""
    sections: list[tuple[str, str, str]] = []
    if item.get("refusals"):
        sections.append((f"refusals/{name}", "Emission refusals, each naming its row",
                         "\n".join(f"{index}. {message}" for index, message in enumerate(item["refusals"], 1))))
    plan = item.get("function_plan") or {}
    gaps = []
    if plan.get("uncovered_instructions"):
        gaps.append("instruction IDs owned by no plan node: " + ", ".join(str(i) for i in plan["uncovered_instructions"]))
    if plan.get("unknowns"):
        gaps.append("unknowns:")
        gaps.extend("  " + str(u) for u in plan["unknowns"])
    if plan.get("refusals"):
        gaps.append("plan refusals:")
        gaps.extend("  " + str(r) for r in plan["refusals"])
    for path in plan.get('instruction_paths', ()):
        if not path['statement_path'][-1]:
            gaps.append(json.dumps(path))
    if plan.get('optimization_coverage_changes'):
        gaps.append('reconstruction coverage changes: ' + json.dumps(plan['optimization_coverage_changes']))
    if gaps:
        sections.append((f"coverage/{name}", "Coverage gaps (instruction IDs are load_input's: file offset of the "
                         "instruction's first byte plus one)", "\n".join(gaps)))
    texts = []
    for issue in issues:
        if isinstance(issue, Mapping) and issue.get("kind") == "compile_diagnostic":
            texts.append(str(issue.get("message") or issue.get("text") or ""))
    if not texts and item.get("errors"):
        texts = [f"error {d.get('code') or ''} line {d.get('line')}:{d.get('column')}: {d.get('message')}"
                 for d in item["errors"]]
    if texts:
        sections.append((f"errors/{name}", "rustc errors, whole", "\n".join(texts)))
    tests = item.get("tests") or {}
    if item.get("test_evidence"):
        sections.append((f"test_evidence/{name}", "Native test baseline, sensitivity and execution evidence",
                         json.dumps(item["test_evidence"], indent=2)))
    if tests.get("not_passed") or tests.get("not_run_reason"):
        lines = [_case_text(case) for case in tests.get("not_passed") or ()]
        if tests.get("not_run_reason"):
            lines.append(f"{tests.get('not_run')} case(s) not run: {tests['not_run_reason']}")
        sections.append((f"tests/{name}", "Test cases that did not pass", "\n".join(lines)))
    if item.get("warnings"):
        sections.append((f"warnings/{name}", "rustc warnings (never block)",
                         "\n".join(f"{d.get('code') or ''} line {d.get('line')}:{d.get('column')}: {d.get('message')}"
                                   for d in item["warnings"])))
    return sections


def source_section(name: str, reference: Mapping | None) -> list[tuple[str, str, str]]:
    if not isinstance(reference, Mapping) or not reference.get("original"):
        return []
    head = [f"{reference.get('path')} lines {reference.get('start_line')}-{reference.get('end_line')}"
            f" in crate {reference.get('package')}; signature {reference.get('signature')}"]
    tests = reference.get("target_tests") or []
    if tests:
        head.append(f"target tests ({len(tests)}): " + ", ".join(str(t) for t in tests))
    head.append(SOURCE_NOTE)
    return [(f"source/{name}", "The original Rust function (ground truth)", "\n".join(head) + "\n\n" + str(reference["original"]))]


BATCH_REFERENCE_NOTE = ("The goal output for this function: what another decompiler produced from the function's O3 "
                        "build, graded by the same harness. Every optimization level of the function is measured "
                        "against this one row (DESIGN 20.140). It is the column to reach, not the original and not a "
                        "correct program.")


def oxidizer_section(name: str, reference: Mapping | None) -> list[tuple[str, str, str]]:
    """The goal output's text; the learner reads it as "the goal", never by the decompiler's name."""
    if not isinstance(reference, Mapping) or not reference.get("text"):
        return []
    note = BATCH_REFERENCE_NOTE if reference.get("reused_from") else REFERENCE_NOTE
    return [(f"goal/{name}", "The goal output for this function (the column to reach)",
             note + "\n\n" + str(reference["text"]))]


def plan_section(name: str, item: Mapping) -> list[tuple[str, str, str]]:
    plan = item.get("function_plan")
    if not isinstance(plan, Mapping):
        return []
    lines = [f"nodes {plan.get('nodes')}, reachable {plan.get('reachable_nodes')}, "
             f"input instructions {plan.get('input_instructions')}, owned by a plan node {plan.get('represented_instructions')}, "
             f"represented in the final Rust {(plan.get('instruction_coverage') or {}).get('covered')}"]
    emission = plan.get("rust_emission") or {}
    for node in emission.get("nodes") or ():
        if isinstance(node, Mapping):
            ids = node.get("instructions") or []
            lines.append(f"{node.get('node')} [{node.get('start')}:{node.get('end')}] -> {len(ids)} instruction(s)"
                         + (": " + ", ".join(str(i) for i in ids) if ids else ""))
    rest = {key: value for key, value in plan.items()
            if key not in ("rust_emission", "instruction_coverage", "pre_optimization_instruction_coverage",
                           "uncovered_instructions", "unknowns", "refusals", "nodes", "reachable_nodes",
                           "input_instructions", "represented_instructions", "status", "protocol", "function",
                           "instruction_paths")}
    if rest:
        from .observation import render_value
        lines.append(render_value(rest))
    sections = [(f"plan/{name}", "FunctionPlan: statement spans and the instructions each covers; "
                 "rust_uncovered_instructions are the instructions the final Rust does not represent", "\n".join(lines))]
    if 'instruction_paths' in plan:
        sections.append((f'coverage_paths/{name}',
            'Instruction provenance: plan owners, unknowns, declared statements and credited IDs before/after each reconstruction step',
            '\n'.join(json.dumps(path) for path in plan['instruction_paths'])))
    return sections


def _scoped_issues(issues: Sequence, name: str) -> list[Mapping]:
    return [issue for issue in issues if isinstance(issue, Mapping) and issue.get("function") in (name, None)]


def episode_lines(example) -> list[str]:
    """What this check did to the episode: closed at the mark and moved on, or kept in hand."""
    if not isinstance(example, Mapping):
        return []
    closed = example.get("closed")
    if isinstance(closed, Mapping):
        outcome = closed.get("outcome", "closed")
        if example.get("round_ends"):
            return [f"episode closed ({outcome}); it was the last function of the schedule, so the round ends here."]
        presented = example.get("now_presented")
        name = presented.get("function") if isinstance(presented, Mapping) else None
        return [f"episode closed ({outcome}); the next function of the schedule is now in hand"
                + (f": {name}" if name else "") + ". Nothing measured so far describes it."]
    if example.get("opening_check"):
        return ["Before your first turn: a check closes this episode only when the goal is reached."]
    return ["The function stays in hand: this check did not reach the goal."]


# --------------------------------------------------------------- batch episodes (DESIGN 20.140)

_LEVEL_SUFFIXES = tuple(f"_{level}" for level in ("o0", "o1", "o2", "o3"))


def source_function(name: str) -> str:
    """A label's source function: ``<function>_<level>`` without its level."""
    return name.rsplit("_", 1)[0] if name.endswith(_LEVEL_SUFFIXES) else name


def _build_of(name: str, reference: Mapping | None) -> str:
    level = reference.get("level") if isinstance(reference, Mapping) else None
    return str(level or (name.rsplit("_", 1)[1] if name.endswith(_LEVEL_SUFFIXES) else "o3"))


def label_line(name: str, entry: Mapping, mark: Mapping | None) -> str:
    """One label in one line: emission, coverage, compile, tests and its goal."""
    judged = judged_levels(entry.get("levels") or {}) if isinstance(entry, Mapping) else []
    properties = ""
    if not judged:
        state = "nothing emitted"
    else:
        _level, item = judged[-1]
        if item.get("state") == "refused":
            state = f"refused ({len(item.get('refusals') or ())} refusal(s))"
        else:
            parts = [f"emitted {item.get('lines')} lines"]
            coverage = (item.get("function_plan") or {}).get("instruction_coverage") or {}
            parts.append(f"coverage {_num(coverage.get('covered'))}/{_num(coverage.get('total'))}" if coverage
                         else "coverage not measured")
            if item.get("compiled") is None:
                parts.append("not judged")
            else:
                status = item.get("compile_status", "pass" if item.get("compiled") else "unknown")
                parts.append("compiled" if status == "pass" else f"compile {status}")
                tests = item.get("tests") or {}
                if tests:
                    parts.append(_tests_line(item))
                if isinstance(mark, Mapping) and mark.get("readability_policy"):
                    rate = test_rate(item)
                    parts.append(f"target-sensitive tests {rate['passed']}/{rate['cases']} "
                                 f"(rotation requires {rate['threshold']:.0%})")
            state = ", ".join(parts)
            if _read(item.get("rust_reading")):
                rows = property_cells(item.get("readability"), item.get("rust_reading"))
                met = [found for found, cells in rows if _at_source(cells)]
                properties = (f"; Rust properties at the source: {len(met)} of {len(rows)}"
                              + (f" ({', '.join(met)})" if met else ""))
    goal_name = "per-label safety and size comparison" if isinstance(mark, Mapping) and mark.get("readability_policy") else "goal"
    if not isinstance(mark, Mapping):
        goal = f"{goal_name} not measured"
    elif mark.get("met"):
        goal = f"{goal_name} reached"
    else:
        unmet = [str(item) for item in mark.get("unmet") or ()]
        goal = (f"{goal_name} not reached -- " + "; ".join(unmet[:2]) + (f" (+{len(unmet) - 2} more)" if len(unmet) > 2 else "")
                if unmet else f"{goal_name} not reached")
    return f"  {name}: {state}; {goal}{properties}"


def _source_loc_lines(size: Mapping | None) -> list[str]:
    if not size:
        return []
    lines = [f"Source LoC: {size['passed']}/{size['labels']} outputs within {size['factor']:g}× original LoC."]
    for name, row in size["unmet"].items():
        generated, original, limit = (row.get(key) for key in ("ours", "source", "limit"))
        lines.append(f"  {name}: generated {generated if generated is not None else 'unmeasured'}, "
                     f"source {original if original is not None else 'unmeasured'}, "
                     f"limit {limit if limit is not None else 'unmeasured'}.")
    return lines


def _score_lines(score: Mapping | None) -> list[str]:
    if not score:
        return []
    lines = [f"Paired O3 readability: {'reached' if score['met'] else 'not reached'} "
             f"({score['pairs']}/{score['functions']} functions have a graded Oxidizer reference).",
             "| metric | ours | Oxidizer | target | pairs |", "| --- | ---: | ---: | ---: | ---: |"]
    for row in score["rows"]:
        lower = row["metric"] in LOWER_IS_BETTER
        def show(value):
            return "—" if value is None else f"{value:.4g}" if lower else f"{value:.2%}"
        target = (("≤" if lower else "≥") + show(row["target"])) if row["applicable"] else "n/a"
        lines.append(f"| {label(row['metric'])} | {show(row['ours'])} | {show(row['goal'])} | "
                     f"{target} | {row['pairs']} |")
    if score["unpaired"]:
        lines.append("No graded Oxidizer reference: " + ", ".join(score["unpaired"]))
    lines.extend(score["missing"])
    return lines


def _batch_lines(example: Mapping | None, names: Sequence[str], marks: Mapping, per_function: Mapping) -> list[str]:
    """The batch's own summary: which batch, what is new, the gate's count, then one line per label."""
    batch = (example or {}).get("batch") if isinstance(example, Mapping) else None
    batch = batch if isinstance(batch, Mapping) else {}
    new = set(batch.get("new_functions") or ())
    functions = list(dict.fromkeys(source_function(name) for name in names))
    levels = sorted({name.rsplit("_", 1)[1] for name in names if name.endswith(_LEVEL_SUFFIXES)})
    lines = []
    if batch:
        lines.append(f"batch {batch.get('batch')} of {batch.get('of')} ({batch.get('batch_functions')} functions per batch, "
                     f"one fixed shuffle): {len(new)} new function(s) and {batch.get('earlier_functions')} from earlier "
                     f"batches; {len(functions)} functions at {', '.join(levels) or 'their levels'} = {len(names)} labels, "
                     "each its own input.")
    rates = {name: test_rate(((per_function.get(name) or {}).get("levels") or {}).get("rust") or {})
             for name in names}
    reached = [name for name in names if rates[name]["eligible"]]
    lines.append(f"Target-sensitive test eligibility: {len(reached)} of {len(names)} labels compiled and "
                 f"passed at least {batch_tests(rates)['threshold']:.0%} of their original-control cases.")
    goal = (example or {}).get("goal") or {}
    coverage = goal.get("instruction_coverage")
    if coverage:
        rate = coverage["rate"]
        percent = f"{rate:.2%}" if rate is not None else "unmeasured"
        status = "met" if coverage["met"] else "below requirement"
        if coverage["missing"]:
            status = f"incomplete, measured {coverage['measured']}/{coverage['labels']} labels"
        lines.append(f"Pooled final Rust instruction coverage: {coverage['covered']}/{coverage['total']} "
                     f"({percent}), require at least {coverage['threshold']:.0%} across all labels ({status}).")
    lines.extend(_source_loc_lines(goal.get("source_loc")))
    lines.extend(_score_lines(goal.get("paired_o3")))
    lines.extend(_batch_property_lines(names, per_function, rates))
    lines.extend(_batch_coverage_lines(names, per_function))
    lines.append(DIRECTIONS)
    newest = [name for name in names if source_function(name) in new] if new else list(names)
    earlier = [name for name in names if name not in newest]
    lines.append(f"newest batch ({len(newest)} labels):" if new else f"labels ({len(newest)}):")
    lines.extend(label_line(name, per_function.get(name) or {}, marks.get(name))
                 for name in newest)
    if earlier:
        missed = [name for name in earlier if name not in reached]
        lines.append(f"earlier batches ({len(earlier)} labels): {len(earlier) - len(missed)} of {len(earlier)} "
                     "required labels met the test threshold" + (", not reached:" if missed else "."))
        lines.extend(label_line(name, per_function.get(name) or {}, marks.get(name)) for name in missed)
    lines.append("Each label's full measurement is in section measurement/<label> (read_feedback(function=<label>) "
                 "returns it with the label's errors, tests, coverage, plan, emitted text, source and goal); the "
                 "original function and the goal output are in source/<function> and goal/<function>.")
    return lines


def _render_batch(kind, headline, p, *, per_function, references, oxidizer_references, marks, texts, text, issues,
                  example, looked_up):
    """check over several labels: the compact summary and every label's measurement in its own sections."""
    from .observation import Section
    names = list(per_function)
    summary = [headline]
    if p.get("opening_check"):
        summary.append("Automatic opening measurement of the batch now in hand, before your first turn.")
    if p.get("ok") is False:
        summary.append("REFUSED: " + str(p.get("error", "")))
    elif p.get("error"):
        summary.append("error: " + str(p["error"]))
    summary.extend(_batch_lines(example, names, marks if isinstance(marks, Mapping) else {}, per_function))
    sections: list = []
    seen_functions: set[str] = set()
    for name in names:
        entry = per_function.get(name) or {}
        reference = references.get(name) if isinstance(references, Mapping) else None
        oxidizer = oxidizer_references.get(name) if isinstance(oxidizer_references, Mapping) else None
        mark = marks.get(name) if isinstance(marks, Mapping) else None
        package = reference.get("package") if isinstance(reference, Mapping) else None
        build = _build_of(name, reference)
        body = [f"label {name}: {source_function(name)} at {build.upper()}"
                + (f", entry {reference['entry']:#x} in {reference.get('elf', '')}"
                   if isinstance(reference, Mapping) and isinstance(reference.get("entry"), int) else "")
                + (f"; target tests at this level: {len(reference.get('target_tests') or ())}"
                   if isinstance(reference, Mapping) and reference.get("target_tests") is not None else "")]
        judged = judged_levels(entry.get("levels") or {})
        if not judged:
            body.append("emission: nothing emitted -- no stage produced output rows for this label")
            own = _scoped_issues(issues, name)
            if own:
                body.append("issues: " + "; ".join(str(i.get("kind")) for i in own))
            if mark is not None:
                body.append(mark_line(mark))
        for level, item in judged:
            body.extend(level_summary(level, item, package, oxidizer, mark, looked_up, build=build, directions=False))
        sections.append(Section(f"measurement/{name}", f"Measurement of {name}", "\n".join(body)))
        for level, item in judged:
            for key, title, section_body in evidence_sections(name, item, _scoped_issues(issues, name)):
                sections.append(Section(key, title, section_body))
            sections.extend(Section(*found) for found in plan_section(name, item))
        own_text = texts.get(name) if isinstance(texts, Mapping) else None
        if own_text:
            sections.append(Section(f"emitted/{name}", "Your pipeline's Rust, as judged", str(own_text)))
        function = source_function(name)
        if function not in seen_functions:
            seen_functions.add(function)
            sections.extend(Section(*found) for found in source_section(function, reference))
            sections.extend(Section(*found) for found in oxidizer_section(function, oxidizer))
    return summary, sections


def batch_episode_lines(example) -> list[str]:
    """What this check did to the batch: closed at the goal (the round ends), or kept in hand."""
    if not isinstance(example, Mapping):
        return []
    closed = example.get("closed")
    if isinstance(closed, Mapping):
        outcome = closed.get("outcome", "closed")
        if example.get("curriculum_complete"):
            return [f"batch closed ({outcome}): it was the last batch, so the schedule is complete."]
        return [f"batch closed ({outcome}): the round ends; the next round presents the next batch together with "
                "every function so far."]
    if example.get("opening_check"):
        return ["Before your first turn: a check closes this batch only when pooled instruction coverage and all other batch criteria are met."]
    return ["The batch stays in hand until pooled instruction coverage, the paired O3 targets and every label's test and source LoC thresholds are reached."]


# --------------------------------------------------------------- the two payloads

def render_check(kind: str, payload: Mapping):
    """check, try_emit, try_oracle and get_readability_score on the active function."""
    from .observation import Observation, Section, render_value, _issue_lines

    p = dict(payload)
    result = dict(p.pop("result", None) or {})
    levels_block = result.pop("levels", None) or p.pop("levels", None) or {}
    per_function = levels_block.get("per_function") or {}
    references = p.pop("source_references", None) or result.pop("source_references", None) or {}
    looked_up = "oxidizer_references" in p or "oxidizer_references" in result  # the call read the goal column at all
    oxidizer_references = p.pop("oxidizer_references", None) or result.pop("oxidizer_references", None) or {}
    marks = p.pop("oxidizer_mark", None) or result.pop("oxidizer_mark", None) or {}
    text = result.pop("rust_text", None) or result.pop("c_source", None) or p.pop("rust_text", None) or ""
    issues = list(p.pop("issues", None) or []) + list(p.pop("refusals", None) or [])
    draw = dict(p.pop("draw", None) or {})
    example = p.pop("example", None)
    for key in ("readability", "emit_count", "layout", "changes"):
        if key in result:
            p[key] = result.pop(key)
    # get_readability_score answers per function and level without a judged draw.
    per_level = result.pop("readability_per_level", None) or p.pop("readability_per_level", None) or {}
    reading_per_level = result.pop("rust_reading_per_level", None) or p.pop("rust_reading_per_level", None) or {}
    oracle = result.pop("oracle", None) or {}
    headline = {
        "check": "check -- the active function on the published pipeline",
        "try_oracle": "try_oracle -- the oracle on the text in hand (the pipeline was not run again)",
        "try_emit": "try_emit -- the pipeline evaluated; nothing judged",
        "get_readability_score": "get_readability_score -- readability of the text in hand",
    }.get(kind, kind)
    where = ", ".join(f"{key} {p[key]}" for key in ("staged_rules", "revision", "seconds") if p.get(key) is not None)
    texts = p.pop("rust_texts", None) or result.pop("rust_texts", None) or {}
    if len(per_function) > 1:
        # Several labels in one result (a batch episode, DESIGN 20.140): one line each in the summary.
        if kind == "check":
            headline = "check -- every label of the batch in hand on the published pipeline"
        summary, sections = _render_batch(kind, headline + (f" ({where})" if where else ""), p,
                                          per_function=per_function, references=references,
                                          oxidizer_references=oxidizer_references, marks=marks, texts=texts,
                                          text=text, issues=issues, example=example, looked_up=looked_up)
        if kind == "check":
            summary.extend(batch_episode_lines(example))
        other_issues = [i for i in issues if isinstance(i, Mapping) and i.get("kind") != "compile_diagnostic"]
        if other_issues:
            sections.append(Section("issues", "Issues", "\n".join(_issue_lines(other_issues))))
        if isinstance(example, Mapping) and example.get("closed"):
            sections.append(Section("episode", "Episode record", render_value({k: v for k, v in example.items() if k != "verdict"})))
        leftover = {key: value for key, value in p.items()
                    if key not in ("ok", "clean", "clean_note", "error", "staged_rules", "revision", "seconds", "source",
                                   "promotable", "base_sequence")}
        leftover.update({key: value for key, value in result.items() if key not in ("rust_text", "c_source")})
        if oracle:
            leftover["oracle"] = oracle
        if draw:
            leftover["draw"] = {k: v for k, v in draw.items() if k != "per_function"}
        if isinstance(example, Mapping):
            leftover["example"] = {k: v for k, v in example.items() if k not in ("closed", "now_presented", "verdict")}
        if leftover:
            sections.append(Section("details", "Everything else in this result", render_value(leftover)))
        summary.append("sections: " + ", ".join(section.key for section in sections[:24])
                       + (f" and {len(sections) - 24} more (read_observation lists them all)" if len(sections) > 24 else ""))
        return Observation(kind, [Section("summary", "", "\n".join(summary))] + sections)
    summary = [headline + (f" ({where})" if where else "")]
    summary.extend(_source_loc_lines(p.pop("source_loc", None) or result.pop("source_loc", None)))
    summary.extend(_score_lines(p.pop("paired_o3", None) or result.pop("paired_o3", None)))
    if p.get("opening_check"):
        summary.append("Automatic opening measurement of the function now in hand, before your first turn.")
    if p.get("ok") is False:
        summary.append("REFUSED: " + str(p.get("error", "")))
    elif p.get("error"):
        summary.append("error: " + str(p["error"]))
    sections: list[Section] = []
    names = list(per_function) or [str(r.get("function")) for r in draw.get("per_function") or () if isinstance(r, Mapping)]
    for name in names:
        entry = per_function.get(name) or {}
        reference = references.get(name) if isinstance(references, Mapping) else None
        oxidizer = oxidizer_references.get(name) if isinstance(oxidizer_references, Mapping) else None
        mark = marks.get(name) if isinstance(marks, Mapping) else None
        package = reference.get("package") if isinstance(reference, Mapping) else None
        summary.append(f"function {name}" + (f" (entry {reference['entry']:#x} in {reference.get('elf', '')})"
                                             if isinstance(reference, Mapping) and isinstance(reference.get("entry"), int) else ""))
        judged = judged_levels(entry.get("levels") or {})
        if not judged:
            summary.append("emission: nothing emitted -- no stage produced output rows for this function")
            own = _scoped_issues(issues, name)
            if own:
                summary.append("issues: " + "; ".join(str(i.get("kind")) for i in own))
            if mark is not None:
                summary.append(mark_line(mark))
        for level, item in judged:
            summary.extend(level_summary(level, item, package, oxidizer, mark, looked_up, build=_build_of(name, reference)))
            for key, title, body in evidence_sections(name, item, _scoped_issues(issues, name)):
                sections.append(Section(key, title, body))
            sections.extend(Section(*s) for s in plan_section(name, item))
        sections.extend(Section(*s) for s in source_section(name, reference))
        sections.extend(Section(*s) for s in oxidizer_section(name, oxidizer))
        if text:
            sections.append(Section(f"emitted/{name}", "Your pipeline's Rust, as judged", text))
    for name in dict.fromkeys([*per_level, *reading_per_level]):
        if name not in names:
            summary.append(f"function {name}")
        for level in LEVELS:
            scored = (per_level.get(name) or {}).get(level) if isinstance(per_level.get(name), Mapping) else None
            read = (reading_per_level.get(name) or {}).get(level) if isinstance(reading_per_level.get(name), Mapping) else None
            if isinstance(scored, Mapping) or isinstance(read, Mapping):
                summary.append(f"text in hand ({level}):")
                summary.extend(oxidizer_table(scored, oxidizer_references.get(name) if isinstance(oxidizer_references, Mapping) else None,
                                              looked_up=looked_up)
                               if isinstance(scored, Mapping) else [])
                summary.extend(property_lines(scored if isinstance(scored, Mapping) else None, read))
        reference = references.get(name) if isinstance(references, Mapping) else None
        if name not in names:
            sections.extend(Section(*s) for s in source_section(name, reference))
    if kind == "check":
        summary.extend(episode_lines(example))
    other_issues = [i for i in issues if isinstance(i, Mapping) and i.get("kind") != "compile_diagnostic"]
    if other_issues:
        sections.append(Section("issues", "Issues", "\n".join(_issue_lines(other_issues))))
    if isinstance(example, Mapping) and example.get("closed"):
        sections.append(Section("episode", "Episode record", render_value({k: v for k, v in example.items() if k != "verdict"})))
    leftover = {key: value for key, value in p.items()
                if key not in ("ok", "clean", "clean_note", "error", "staged_rules", "revision", "seconds", "source",
                               "promotable", "base_sequence")}
    leftover.update({key: value for key, value in result.items()})
    if oracle:
        leftover["oracle"] = oracle
    if draw:
        leftover["draw"] = {k: v for k, v in draw.items() if k != "per_function"}
    if isinstance(example, Mapping):
        leftover["example"] = {k: v for k, v in example.items() if k not in ("closed", "now_presented")}
    if leftover:
        sections.append(Section("details", "Everything else in this result", render_value(leftover)))
    summary.append("sections: " + ", ".join(section.key for section in sections))
    return Observation(kind, [Section("summary", "", "\n".join(summary))] + sections)


def render_feedback(payload: Mapping):
    """The publication feedback: the active function measured after your published edits."""
    from .observation import Observation, Section, render_value, _issue_lines

    p = dict(payload)
    details = p.pop("details", None) or []
    edits = p.pop("edits", None) or []
    p.pop("oxidizer_references", None)  # carried per detail as "oxidizer"/"mark"; the raw rows never reach details
    p.pop("oxidizer_mark", None)
    before_seq, after_seq = p.get("base_sequence"), p.get("candidate_sequence")
    summary = [f"publication feedback -- {len(details)} label(s) of the input in hand measured on revisions {before_seq} -> {after_seq} "
               f"({len(edits)} edit(s); section edits). No check allowance was spent and the input in hand is unchanged."]
    if p.get("error"):
        summary.append("error: " + str(p["error"]))
    sections: list[Section] = []
    for detail in details:
        if not isinstance(detail, Mapping):
            continue
        name = str(detail.get("function"))
        reference = detail.get("source") or {}
        oxidizer = detail.get("oxidizer") if isinstance(detail.get("oxidizer"), Mapping) else None
        mark = detail.get("mark") if isinstance(detail.get("mark"), Mapping) else None
        package = reference.get("package") if isinstance(reference, Mapping) else None
        before, after = detail.get("before") or {}, detail.get("after") or {}
        summary.append(f"function {name}" + (f" (entry {reference['entry']:#x} in {reference.get('elf', '')})"
                                             if isinstance(reference, Mapping) and isinstance(reference.get("entry"), int) else ""))
        moved = []
        for key, label in (("emission", "emission"), ("rust.compile", "compile"), ("rust.tests", "tests"), ("signature", "signature")):
            if before.get(key) != after.get(key) and (before.get(key) or after.get(key)):
                moved.append(f"{label} {before.get(key, 'unmeasured')} -> {after.get(key, 'unmeasured')}")
        if moved:
            summary.append("changed since the revision before these edits: " + "; ".join(moved))
        judged = judged_levels(detail.get("levels") or {})
        evidence = detail.get("evidence") or []
        own_issues = [e for e in evidence if isinstance(e, Mapping)]
        if not judged:
            summary.append("emission: nothing emitted after these edits")
            texts = [str(e) for e in evidence if not isinstance(e, Mapping)]
            if texts:
                summary.extend(texts)
            if mark is not None:
                summary.append(mark_line(mark))
        for level, item in judged:
            summary.extend(level_summary(level, item, package, oxidizer, mark, build=_build_of(name, reference)))
            for key, title, body in evidence_sections(name, item, own_issues):
                sections.append(Section(key, title, body))
            sections.extend(Section(*s) for s in plan_section(name, item))
        if isinstance(mark, Mapping) and mark.get("met"):
            criterion = "per-label safety and size comparison" if mark.get("readability_policy") else "goal"
            summary.append(f"{name}: this revision reaches the {criterion} on this label.")
        if detail.get("out_of_memory"):
            summary.append("out of memory: " + render_value(detail["out_of_memory"]).replace("\n", "; "))
        if detail.get("timeout_diagnostics"):
            sections.append(Section(f"timeout/{name}", "Timeout diagnostics", render_value(detail["timeout_diagnostics"])))
        sections.extend(Section(*s) for s in source_section(name, reference))
        sections.extend(Section(*s) for s in oxidizer_section(name, oxidizer))
        outputs = (detail.get("outputs") or {}).get("after") or {}
        emitted = next((item.get("text") for item in outputs.values() if isinstance(item, Mapping) and item.get("text")), None)
        if emitted:
            sections.append(Section(f"emitted/{name}", "Your pipeline's Rust after these edits, as judged", str(emitted)))
        others = [i for i in own_issues if i.get("kind") != "compile_diagnostic"]
        if others:
            sections.append(Section(f"issues/{name}", "Issues", "\n".join(_issue_lines(others))))
        if detail.get("changes"):
            sections.append(Section(f"changes/{name}", "Measurement differences, retained", render_value(detail["changes"])))
    sections.append(Section("edits", "Operations between the exact measured revisions", render_value(edits)))
    leftover = {key: value for key, value in p.items()
                if key not in ("regressions", "improvements", "unresolved", "inconclusive", "note", "scope", "of",
                               "checks_spent", "rotates", "held_out_evaluated", "canary", "scope_reason", "cost_changes")}
    if leftover:
        sections.append(Section("details", "Everything else in this report", render_value(leftover)))
    summary.append("sections: " + ", ".join(section.key for section in sections))
    return Observation("automatic_correctness", [Section("summary", "", "\n".join(summary))] + sections)
