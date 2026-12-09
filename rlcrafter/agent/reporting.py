"""Issues and measurements built from one run's result."""

from __future__ import annotations


from ..limits import get as get_limit

import dataclasses

from typing import Mapping
from .errors import LLMIssue
from ..pipeline.decompiler import EmissionRefused, RunResult, UnsupportedIR
from ..engine import EngineError, KnowledgeBase
from ..engine.evaluator import MemoryExhausted, PipelineTimeout


# What the model holds a recovered text against: it reads x86-64 facts and never
# sees the source the reference was compiled from.
REFERENCE = "the reference program (compiled from the original source; you never see it)"


# The readability gate.  `size` travels beside the score as the function's own
# LLVM instruction count -- input evidence no rewrite can move -- and is not
# divided into it: the score is already per-function and already normalised.
# Reporting the number was not enough: emit_count never reached a worker, so a
# 590-line transcription of a ten-line strlen passed every check it faced --
# clang accepted it, and clang was the only thing judging it.
#
# The gate scores `readability.fidelity`, not the published `index`.  The
# published metric ranks decompilers against each other, and asked instead for
# distance to a known answer it gives a reversed gradient: it declares a
# candidate *below* the reference to be the best of the set, so emitting no loop
# at all scores 1.0 on `loop_total` and `loop_depth`, and folding the goto graph
# into the source's own `while` moved this run's own output from 0.287 to 0.153.
# It also drops a feature the candidate gets exactly right, so removing the last
# goto cost 0.324 -> 0.309.  `fidelity` keeps the paper's features, weights and
# 1/(d+1) curve and measures |candidate - reference|, which is monotone and
# reaches 1.0 exactly at the reference.  `index` is still computed and still
# returned, so the paper-comparable number is not lost.
#
# Calibrated across all 163 reference vectors, not one function.  A
# register-machine transcription of each (33 gotos, no loop, 80x the counts)
# scores a median 0.646 (range 0.573-0.692) and 0.85 refuses all 163 of them; a
# candidate with the right control flow but twice the text scores a median
# 0.909 and passes all 163; an empty function is refused for 157.  Re-measured
# against the 163 vectors when the orientation flipped rather than inverted
# from the figure the loss-oriented comment carried: 1 - 0.406 would have said
# 0.594, and the measurement says 0.646.
#
# Stated as a SCORE, not as a loss, everywhere the model can see it.  Both
# orientations were on the table -- `fidelity` returned a score and the gate,
# the issue text and the delta all spoke of a loss -- so a worker had to invert
# one of them in its head on every check, and the run's own history says which
# way that goes: the last time two numbers of the same thing were published
# under different names, the model optimised the name.  One number, one
# direction, higher is better, and 1.0 is the reference.
#
# Readability is Oxidizer-eval's grading (DESIGN.md 18): nine metrics and the
# type recovery per level, each read against the source's row with its
# direction; there is no composite score and no bar.  The threshold name stays
# because the controller, the worker state and the prompt still read it; it
# gates nothing.
_DEFAULT_R2I_THRESHOLD = get_limit("learning.readability_threshold")


# How to read the readability measurements, stated ONCE per payload rather than
# once per function (recurring lesson 6: a repeat that cannot produce new
# information must say so).
_R2I_READING = (
    "How to read readability (DESIGN.md 18): it is Oxidizer-eval's own grading, the harness of the "
    "Oxidizer Rust decompiler (IEEE S&P 2026), run unmodified over each emitted Rust level against "
    "the function's ground truth. Conciseness: MCC (cyclomatic complexity), LoC, # Variables, "
    "# Operators -- lower is better. Fidelity: # Gotos and # Extraneous Function Calls -- lower is "
    "better; # Matched String Literals, # Matched Function Calls, # Matched Macro Calls -- higher is "
    "better, each a count matched against the source's own. Type recovery: precision, recall and F1 "
    "per category (primitive, struct, enum, Option, Result, array, reference) of the argument, "
    "return and local types against DWARF. Every metric is reported beside the Source row, the "
    "ground truth's own value, which is the direction: a text that calls what the source calls, "
    "names the strings it names, uses the macros it uses, in as few lines, variables and operators "
    "as the source, with no gotos and no stray calls, reads as the source does. There is no composite "
    "score and no bar; correctness is emit, compile, tests. Readability is graded on the emitted Rust. Locals are "
    "matched by DWARF location, which an emission does not carry, so the type metrics on locals are "
    "a floor of this adapter; arguments and the return are matched by position."
)


def _layout(result) -> dict[str, dict[str, int]]:
    return {
        "function_lines": {str(name): int(at) for name, at in (getattr(result, "offsets", None) or {}).items()},
        "comment_lines": {str(name): int(at) for name, at in (getattr(result, "comments", None) or {}).items()},
    }


def _error_issue(error: EngineError, knowledge: KnowledgeBase | None) -> LLMIssue:
    """One issue, named for the half of the system that actually refused.

    The kind used to be `unsupported_ir` for anything carrying evidence rows,
    and `rlcrafter/pipeline/decompiler.py` re-raised every `EmitError` as `UnsupportedIR`, so
    "c_ast 'cast' node N needs exactly one 'type' edge" -- a graph the rules
    built wrong -- was announced to the model as unsupported LLVM.  Measured
    2026-08-23 on the oxalpha pool: 744 of 979 issues carried `unsupported_ir`
    and every emission failure in the run was one of them.  The two kinds point
    at opposite halves of the system: one says the frontend has no vocabulary
    for this input, the other says the selected C-AST is malformed, and only the
    second is something a Datalog edit can repair.
    """

    # Evidence is collected from whatever carries rows, not from one class.
    # Keying it on `isinstance(error, UnsupportedIR)` is what made adding a
    # second evidence-carrying error silently drop its fact_ids.
    fact_ids: list[str] = []
    for relation, values in getattr(error, "rows", ()):
        try:
            identifier = knowledge.identifier(relation, tuple(values)) if knowledge is not None else None
        except (TypeError, ValueError):
            identifier = None
        if identifier is not None:
            fact_ids.append(identifier)
    if isinstance(error, MemoryExhausted):
        # The one budget failure the model is told about by name.  Reported as
        # `decompiler_error` it read as trusted code malfunctioning, which is
        # the opposite of what it says: the ceiling is a property of the run and
        # the derivation that reached it is the rules'.  Measured 2026-08-24: a
        # pool with no ceiling grew until the kernel OOM killer fired inside the
        # unit it ran in, systemd restarted that unit, and six evaluations, six
        # wrappers and the supervisor died together with no traceback and no
        # END line -- the failure the model most needed to read was the one it
        # could never be shown, because nothing survived to report it.
        kind = "out_of_memory"
        message = (
            f"{error}\n\nThe evaluation was stopped at the ceiling rather "
            "than being allowed to exhaust the machine. This is a cost "
            "statement about the rules, not a refusal of the input: some "
            "derivation in the active base is materialising far more than it "
            "needs to. The hottest rule is named above -- read its body for a "
            "join that is unconstrained in one of its variables, a recursive "
            "clause with no bound on what it re-derives, or a relation built "
            "eagerly over a pool when the consumers only ever ask for a few "
            "of its rows. Gating a producer on what actually consumes it is "
            "usually the whole fix. Use edit_rule to change or delete a published "
            "clause if it caused this growth."
        )
        breakdown = getattr(error, "breakdown", None)
        if breakdown:
            # What the evaluation held when the limit ended it (DESIGN 20.37).
            from ..pipeline.memory import describe, summarize
            where = (summarize(breakdown) or {}).get("read_memory")
            message += (
                "\n\n" + describe(breakdown) + "\n\nThe complete breakdown -- every relation of this "
                "program's knowledge with its rows, measured bytes, bytes per row by part, growth and the "
                "substep that produces it, the stage and its hottest rules, and what the process held beside "
                "it -- is read_memory's"
                + (f" ({', '.join(f'{k}={v!r}' for k, v in where.items())})." if where else ".")
                + " The program's `memory` in the draw block is its summary."
            )
    elif isinstance(error, EmissionRefused):
        kind = "emission_refused"
        message = (
            f"{error}\n\nNo level's emitter could spell what the rules derived. "
            "This is not a statement about the input binary: every refusal names "
            "the row it is about, the rows are the rules' (the substeps of the "
            "level that refused), and an emitter only spells what it is given -- "
            "it never repairs a row. Each level that holds rows is listed with its "
            "own refusals; a level that holds none is simply not emitted."
        )
        violations = getattr(error, "violations", ())
        if len(violations) > 1:
            # Every independent refusal, numbered, from the one pass that
            # found them.  Reported one at a time this cost the pool roughly a
            # cycle per link of a nine-link chain, and worse: a family with one
            # root cause read as nine unrelated bugs, so each fix relocated the
            # violation to its sibling rather than addressing the cause.
            listed = "\n".join(
                f"  {index}. {text}" for index, (text, _rows) in enumerate(violations, 1)
            )
            message += (
                f"\n\nThese rows have {len(violations)} independent refusals, "
                f"all found in this one evaluation:\n{listed}\n\n"
                "They may share one cause. Read them together before repairing "
                "the first: a family of refusals fixed one at a time tends to "
                "move rather than resolve."
            )
    elif isinstance(error, UnsupportedIR):
        kind = "unsupported_ir"
        message = str(error)
    elif isinstance(error, PipelineTimeout) or "exceeded the pipeline budget" in str(error):
        # One function's program ran out of its budget.  Without this the
        # model read the backend's sentence as the draw failing, or as trusted
        # code malfunctioning (which `decompiler_error` says of everything
        # else here).  Measured 2026-09-08, exebench100k/worker_05: the largest
        # function of a batch (2,149 lines of LLVM) derived for the whole
        # 7,200s while the other 452 finished, so the check could not close
        # before the budget did.
        #
        # It has its own kind since 2026-09-12 (Chang: "for the timeout ones,
        # tell LLM these programs timeout").  `decompiler_error` was the kind
        # that everywhere else means trusted code malfunctioned, so the one
        # failure the rules alone can repair arrived wearing the name of the
        # one they cannot -- recurring lesson 3, a true sentence in the wrong
        # vocabulary.  The budget was 3,600s then and is 600s now -- ten
        # minutes for THIS program alone, not for the draw -- small on
        # purpose: a program that cannot finish in ten minutes is a cost bug
        # to report in minutes, not an hour to spend discovering it.
        kind = "evaluation_timeout"
        budget = (f"{get_limit('pipeline.seconds'):g} seconds for one function "
                  "(pipeline.seconds / RLCRAFTER_PIPELINE_TIMEOUT)")
        message = (
            f"{error}\n\nTHIS PROGRAM TIMED OUT. Each program gets its own "
            f"window after acquiring a node slot ({budget}). That window covers "
            "preparation, Datalog, emission and measurements. This function contributes no completed C or "
            "correctness verdict; its partial graph is not a judged result. "
            "timeout_diagnostics, when present, preserve partial stage timings, "
            "costly rule IDs and native operator traffic for diagnosis. Other "
            "functions continue under their own budgets. The reported phase "
            "says which of derivation and emission was running. A "
            "timeout alone does not identify a faulty rule or establish an "
            "input defect."
        )
    else:
        kind = "decompiler_error"
        message = str(error)
    return LLMIssue("decompiler", kind, message, tuple(dict.fromkeys(fact_ids)))


def _cold_start_issue() -> LLMIssue:
    return LLMIssue('rules', 'cold_start',
        'Cold start: zero learned rules, code and stages. The bare FunctionPlan contract is fixed; '
        'all representations, recovery and Rust rendering are yours to design and implement in '
        'compute, resolve and emit, with an optional pass over emitted Rust. No default body or fallback renderer is '
        'supplied. read_guidance gives the interface.')


def _spelled(result: RunResult) -> dict[str, dict[str, float]]:
    """Per function, everything the emitter measured, R2I features included."""
    per: dict[str, dict[str, float]] = {}
    for function, metric, value in result.c_counts:
        per.setdefault(str(function), {})[str(metric)] = float(value)
    return per


# --------------------------------------------------------------------------
# The Rust gate (DESIGN.md 7.8): per function, per level -- emitted (or the
# refusals by name), compiled, the errors and warnings, every unit-test case,
# and readability.  clean is decided on the Rust; a warning never blocks.

from ..emit import LEVELS as _LEVELS
from .judge import (
    GATE_LEVEL,
    READABLE_LEVELS,
    FunctionReading,
    LevelReading,
    RustVerdict,
    read_levels,
)

# Issue kinds that say a level is not passed (the warning and readability
# kinds are information beside them, and a warning never blocks anything).
BLOCKING_KINDS = frozenset({
    "emission_refused", "compile_diagnostic", "shipped_tests_failure",
    "shipped_tests_unfinished", "shipped_tests_refused",
    "decompiler_error", "unsupported_ir", "evaluation_timeout",
    "out_of_memory",
})
WARNING_PRODUCER = "warning"


def _verdict_of(result) -> RustVerdict | None:
    oracle = getattr(result, "oracle", None)
    return oracle if isinstance(oracle, RustVerdict) else None


def readings_for(runs, verdict: RustVerdict | None = None, entry_for=None) -> list[FunctionReading]:
    """One :class:`FunctionReading` per function program, the verdict's where it judged one.

    ``entry_for(name)`` names the record's entry address of a function, so a
    reading taken before the oracle runs (``try_emit``) shows the same target
    the oracle would judge.
    """

    readings: list[FunctionReading] = []
    for run in runs:
        name = str(getattr(run, "function", ""))
        found = verdict.function(name) if verdict is not None else None
        if found is not None:
            readings.append(found)
            continue
        entry = entry_for(name) if entry_for is not None else None
        readings.append(read_levels(name, run, entry=entry))
    return readings


def _diagnostic_entry(diagnostic) -> dict[str, object]:
    entry: dict[str, object] = {
        "code": diagnostic.code or None,
        "line": int(diagnostic.line),
        "column": int(diagnostic.column),
        "message": diagnostic.message,
    }
    if diagnostic.part != "candidate":
        entry["part"] = diagnostic.part
    if diagnostic.tool != "rustc":
        entry["tool"] = diagnostic.tool
    return entry


def _case_entry(case) -> dict[str, object]:
    entry: dict[str, object] = {"case": case.name, "status": case.status}
    if case.message:
        entry["message"] = case.message
    if case.left is not None:
        entry["left"] = case.left
    if case.right is not None:
        entry["right"] = case.right
    if case.location:
        entry["location"] = case.location
    if case.assertion:
        entry["assertion"] = case.assertion
    if case.signal:
        entry["signal"] = case.signal
    return entry


def _readability_entry(score, threshold: float = 0.0) -> dict[str, object]:
    """Oxidizer-eval's numbers for one level beside the Source row, with each metric's direction."""

    metrics = {}
    for name, value in score.values.items():
        metrics[name] = {"value": round(float(value), 4), "source": round(float(score.source[name]), 4)
                         if name in score.source else None, "better": score.direction(name)}
    types = {}
    for category, found in score.types.items():
        types[category] = {key: (round(float(v), 4) if isinstance(v, (int, float)) else v) for key, v in found.items()}
    return {
        "instrument": "oxidizer-eval",
        "metrics": metrics,
        "types": types,
        "decides": "nothing: acceptance is emit, compile, tests (DESIGN 18)",
    }


def level_entry(item: LevelReading, threshold: float) -> dict[str, object]:
    """One level of one function in the per-level result schema."""

    if item.state == "no_rows":
        return {"state": "no rows"}
    entry: dict[str, object] = {"state": item.state, "language": item.language}
    if item.function_plan:
        entry['function_plan'] = dict(item.function_plan)
    if item.rust_items:
        entry['rust_items'] = dict(item.rust_items)
    if item.optimization:
        entry['optimization'] = dict(item.optimization)
    if item.symbol:
        entry["symbol"] = item.symbol
    if item.state == "refused":
        entry["refusals"] = list(item.refusals)
        return entry
    entry["lines"] = len(item.text.splitlines())
    if item.language == "rust":
        # Explicit casts the level spelled (DESIGN 20.32): reported, deciding nothing.
        from ..emit import count_casts

        entry["casts"] = count_casts(item.text)
    if item.counts:
        entry["counts"] = {
            name: (int(value) if float(value).is_integer() else round(float(value), 4))
            for name, value in sorted(item.counts.items())
        }
    oracle = item.oracle
    if oracle is None:
        entry["compiled"] = None
        entry["not_judged"] = item.not_judged or "the oracle was not asked about this level"
    else:
        entry["compiled"] = bool(oracle.compiled)
        entry["compile_status"] = oracle.compile_status
        entry["test_status"] = oracle.test_status
        entry["oracle_phase"] = oracle.phase
        entry["timings_ms"] = dict(oracle.timings_ms)
        entry["verdict"] = oracle.verdict
        if oracle.verdict == "refused":
            entry["refused"] = {"cause": oracle.cause, "reason": oracle.reason, "advisory": bool(oracle.advisory)}
        entry["errors"] = [_diagnostic_entry(diagnostic) for diagnostic in oracle.errors]
        entry["warnings"] = [_diagnostic_entry(diagnostic) for diagnostic in oracle.warnings]
        summary = dict(oracle.summary)
        tests: dict[str, object] = {
            "cases": int(summary.get("cases", 0)),
            "passed": int(summary.get("passed", 0)),
            "failed": int(summary.get("failed", 0)),
            "crashed": int(summary.get("crashed", 0)),
            "timed_out": int(summary.get("timed_out", 0)),
            "not_run": int(summary.get("not_run", 0)),
        }
        not_passed, not_run_reason = _not_passed(oracle)
        if not_passed:
            tests["not_passed"] = not_passed
        if not_run_reason:
            tests["not_run_reason"] = not_run_reason
        entry["tests"] = tests
        if oracle.test_evidence:
            entry["test_evidence"] = dict(oracle.test_evidence)
        if oracle.signature_differs:
            entry["signature_differs"] = True
            entry["candidate_signature"] = oracle.candidate_signature
        if oracle.notes:
            entry["notes"] = list(oracle.notes)
    if item.level in READABLE_LEVELS:
        if item.readability is not None:
            entry["readability"] = _readability_entry(item.readability, threshold)
        elif item.not_scored or oracle is not None:
            entry["readability"] = {"not_scored": item.not_scored or "not measured on this call"}
    elif item.not_scored:
        entry["readability_note"] = item.not_scored
    if item.rust_reading is not None:
        # Our Rust reading beside the harness (DESIGN 18.5): each count beside the source's, deciding nothing.
        from ..oracle import rust_reading as rust

        entry["rust_reading"] = rust.entry(item.rust_reading)
    entry["passed"] = item.passed(threshold)
    if item.fact_ids:
        entry["fact_ids"] = list(item.fact_ids)
    return entry


def function_entry(reading: FunctionReading, threshold: float) -> dict[str, object]:
    """One function of the input in the per-level result schema."""

    symbol = next((item.symbol for item in reading.levels.values() if item.symbol), "")
    entry: dict[str, object] = {"function": reading.function}
    if reading.record:
        entry["record"] = reading.record
        entry["variant_level"] = reading.variant_level
    if reading.target is not None:
        entry["target"] = symbol or reading.target
    others = [target for target in reading.targets if target != reading.target]
    if others:
        entry["other_targets"] = [
            f"func_{target:x}" if type(target) is int and target >= 0 else repr(target) for target in others
        ]
    entry["levels"] = {level: level_entry(reading.reading(level), threshold) for level in _LEVELS}
    entry["highest_emitted"] = reading.highest_emitted()
    if reading.judged:
        entry["highest_passed"] = reading.highest_passed(threshold)
        entry["gate"] = {"level": GATE_LEVEL, "passed": reading.reading(GATE_LEVEL).passed(threshold)}
    if reading.note:
        entry["note"] = reading.note
    return entry


def level_report(readings, threshold: float) -> dict[str, dict[str, object]]:
    """The per-level result of an evaluation: one entry per function, every level in ladder order."""

    return {reading.function: function_entry(reading, threshold) for reading in readings}


LEVELS_NOTE = (
    "Per function, its Rust (the one level, rust): 'no rows' when no stage derived rows for it, "
    "'refused' with every refusal by name, or 'emitted' with what the oracle found -- compiled "
    "(warnings never block), its errors and warnings in the text's own line numbers, every test "
    "case's status (the cases that did not pass listed with the values on both sides), and its "
    "readability. It passes when it emitted, compiled and every case passed; readability is "
    "reported separately and never decides acceptance. read_rust(function=) shows the text."
)


def _refusal_fact_ids(knowledge, rows) -> tuple[str, ...]:
    found: list[str] = []
    for relation, values in rows:
        try:
            identifier = knowledge.identifier(relation, tuple(values)) if knowledge is not None else None
        except (TypeError, ValueError):
            identifier = None
        if identifier is not None and identifier not in found:
            found.append(identifier)
    return tuple(found)


# What builds each level's text, as a compile issue names it (oracle_rust's module docstring).
# Whose own text a diagnostic's rendering is.
_TOOL_NAMES = {"linker": "the linker", "assembler": "the assembler"}


def _diagnostic_place(diagnostic) -> str:
    """``E0308 line 5:22``, ``unused_mut line 4:13``, or the part a lineless one is about (``link``)."""

    code = diagnostic.code or ""
    if diagnostic.line:
        return f"{code} line {diagnostic.line}:{diagnostic.column}".strip()
    if code and code == diagnostic.part:
        return code
    return f"{code} {diagnostic.part}".strip()


def _not_passed(oracle) -> tuple[list[dict[str, object]], str]:
    """The cases that did not pass as entries, or -- when none of them ran, all for one reason -- that reason."""

    problems = [case for case in oracle.tests if case.status != "passed"]
    reasons = {case.message for case in problems}
    if problems and all(case.status == "not_run" for case in problems) and len(reasons) == 1:
        return [], next(iter(reasons))
    return [_case_entry(case) for case in problems], ""


def level_issues(readings, threshold: float, *, knowledge=None, refusals: bool = True) -> tuple[list[LLMIssue], dict[str, object] | None]:
    """Every per-level defect as an issue, sharpest first, and what is advisory rather than an issue.

    Order: emitter refusals, then rustc errors, then unit-test cases that did
    not pass (or could not run), then warnings (never blocking), then
    readability of Rust. A refusal by the environment (a tool that could not
    run) is not an issue: it comes back as the advisory.
    """

    refused: list[LLMIssue] = []
    errors: list[LLMIssue] = []
    tests: list[LLMIssue] = []
    warnings: list[LLMIssue] = []
    readable: list[LLMIssue] = []
    advisory: dict[str, object] = {}
    for reading in readings:
        name = reading.function
        owner = getattr(knowledge, 'for_function', None)
        own_knowledge = owner(name) if callable(owner) else knowledge
        for level in _LEVELS:
            item = reading.reading(level)
            where = f"{name} at {level}"
            if item.state == "refused" and refusals:
                listed = "\n".join(f"  {index}. {message}" for index, message in enumerate(item.refusals, 1))
                refused.append(LLMIssue(
                    "decompiler", "emission_refused",
                    f"{where}: the assembler refused the rows the emit stages derived "
                    f"({len(item.refusals)} refusal(s), each naming its row):\n{listed}\n"
                    "An emitter spells what it is given and repairs nothing; the rows are the rules'.",
                    _refusal_fact_ids(own_knowledge, item.refusal_rows), function=name,
                ))
                continue
            oracle = item.oracle
            if oracle is None:
                continue
            ids = tuple(item.fact_ids)
            if oracle.verdict == "refused" and (oracle.advisory or oracle.cause == "environment"):
                advisory[f"{name}@{level}"] = {"cause": oracle.cause, "reason": oracle.reason}
                continue
            if oracle.errors:
                tools = "rustc"
                lines = [f"{where}: the {level} text did not compile ({tools}; {len(oracle.errors)} "
                         "error(s)); its unit tests did not run. The line numbers are the text's own "
                         f"(read_rust(function=\"{name}\")):"]
                for diagnostic in oracle.errors:
                    lines.append(f"  error {_diagnostic_place(diagnostic)}: {diagnostic.message}")
                # Every error's own text, not the first alone (Chang, 2026-11-01).
                for number, diagnostic in enumerate(oracle.errors, 1):
                    text = (diagnostic.rendered or "").strip()
                    if text:
                        tool = diagnostic.tool
                        lines.append(f"{_TOOL_NAMES.get(tool, tool)}'s own text of error {number}:")
                        lines.extend("  " + line for line in text.splitlines())
                errors.append(LLMIssue("oracle", "compile_diagnostic", "\n".join(lines), ids, function=name))
            elif oracle.verdict in ("failed", "unfinished"):
                from .observation import case_line

                problems, not_run_reason = _not_passed(oracle)
                kind = "shipped_tests_failure" if oracle.verdict == "failed" else "shipped_tests_unfinished"
                summary = oracle.summary
                if not_run_reason:
                    lines = [f"{where}: {summary.get('passed', 0)} of {summary.get('cases', 0)} unit-test "
                             f"case(s) passed on the {level} text; the other {summary.get('not_run', 0)} did not "
                             f"run: {not_run_reason}"]
                else:
                    lines = [f"{where}: {summary.get('passed', 0)} of {summary.get('cases', 0)} unit-test "
                             f"case(s) passed on the {level} text; every case that did not pass:"]
                    lines.extend("  " + case_line(case) for case in problems)
                if oracle.signature_differs:
                    lines.append(f"The harness calls it through the original's signature; the text declares "
                                 f"{oracle.candidate_signature}.")
                lines.append("A failing case names the values on both sides: the value your text produced "
                             "and the value the test expects. read_feedback(function=...) has every case.")
                tests.append(LLMIssue("oracle", kind, "\n".join(lines), ids, function=name))
            elif oracle.verdict == "refused":
                tests.append(LLMIssue(
                    "oracle", "shipped_tests_refused",
                    f"{where}: the unit tests could not run on the {level} text ({oracle.cause}): {oracle.reason}",
                    ids, function=name,
                ))
            if oracle.warnings:
                lines = [f"{where}: rustc compiled the {level} text with {len(oracle.warnings)} warning(s). "
                         "A warning never blocks anything; it counts in lint density, which the "
                         "readability score is discounted by:"]
                for diagnostic in oracle.warnings:
                    lines.append(f"  warning {_diagnostic_place(diagnostic)}: {diagnostic.message}")
                warnings.append(LLMIssue(WARNING_PRODUCER, "compile_diagnostic", "\n".join(lines), ids, function=name))
        gate = reading.reading(GATE_LEVEL)
        if gate.emitted and gate.oracle is not None:
            if gate.readability is None and gate.not_scored:
                readable.append(LLMIssue(
                    "readability", "readability_unscored",
                    f"{name}: readability was not graded ({gate.not_scored})"
                    + "; readability decides nothing, so this is reported, not blocking.",
                    tuple(gate.fact_ids), function=name,
                ))
    return refused + errors + tests + warnings + readable, (advisory or None)


def _oracle_report(result) -> tuple[list[LLMIssue], dict[str, object] | None]:
    """The oracle's findings on one result as issues (emitter refusals are the run's, not these)."""

    verdict = _verdict_of(result)
    if verdict is None:
        return [], None
    return level_issues(
        verdict.functions.values(), verdict.threshold,
        knowledge=getattr(result, "knowledge", None), refusals=False,
    )


def _oracle_block(verdict) -> dict[str, object]:
    """The verdict in brief: per function how far it got; the per-level details are in `levels`."""

    if not isinstance(verdict, RustVerdict):
        return {"verdict": getattr(verdict, "verdict", None)}
    functions = {}
    for name, reading in verdict.functions.items():
        functions[name] = {
            "judged": reading.judged,
            "highest_emitted": reading.highest_emitted(),
            "highest_passed": reading.highest_passed(verdict.threshold) if reading.judged else None,
            "gate_passed": reading.reading(GATE_LEVEL).passed(verdict.threshold) if reading.judged else False,
            **({"note": reading.note} if reading.note else {}),
        }
    return {
        "verdict": verdict.verdict,
        "seconds": verdict.seconds,
        "readability_threshold": verdict.threshold,
        "run_directories": verdict.directory,
        "functions": functions,
    }


def r2i_after_correctness(issues) -> tuple:
    """Name, on the readability issue's first line, the defects that stand beside it.

    While an emitter refusal, a rustc error or a failing unit-test case
    stands, the readability issue says so and states the acceptance rule
    (DESIGN 10.1): what stands and what decides, not what to work first.  The
    score stays reported and nothing passes that did not.  Warnings never
    count here.
    """

    refusals = sum(1 for issue in issues if issue.kind == "emission_refused")
    errors = sum(1 for issue in issues if issue.kind == "compile_diagnostic" and issue.producer != WARNING_PRODUCER)
    tests = sum(1 for issue in issues if issue.kind.startswith("shipped_tests_"))
    if not refusals and not errors and not tests:
        return tuple(issues)
    standing = []
    if refusals:
        standing.append(f"{refusals} emission refusal(s)")
    if errors:
        standing.append(f"{errors} compile error issue(s)")
    if tests:
        standing.append(f"{tests} unit-test issue(s)")
    stamped = []
    for issue in issues:
        if issue.kind not in {"readability_below_threshold", "readability_unscored", "r2i_below_threshold"}:
            stamped.append(issue)
            continue
        stamped.append(dataclasses.replace(
            issue,
            message=(
                "Also standing on this input: " + "; ".join(standing) + ". The Rust passes on emit, "
                "compile and tests; readability decides nothing. "
                + issue.message
            ),
        ))
    return tuple(stamped)


def _oracle_standing(result) -> dict[str, object]:
    """The gate's standing for the round-opening trigger: how far each function got, never an issue."""

    verdict = _verdict_of(result)
    if verdict is None:
        return {}
    judged = [reading for reading in verdict.functions.values() if reading.judged]
    highest: dict[str, int] = {}
    for reading in judged:
        top = reading.highest_passed(verdict.threshold) or "none"
        highest[top] = highest.get(top, 0) + 1
    passing = sum(1 for reading in judged if reading.reading(GATE_LEVEL).passed(verdict.threshold))
    advisory = sum(
        1 for reading in judged for item in reading.levels.values()
        if item.oracle is not None and (item.oracle.advisory or item.oracle.cause == "environment")
    )
    standing: dict[str, object] = {
        "verdict": verdict.verdict,
        "functions_judged": len(judged),
        "functions_unjudged": len(verdict.functions) - len(judged),
        "passing_at_ast": passing,
        "highest_level_passed": dict(sorted(highest.items())),
        "readability_threshold": verdict.threshold,
    }
    if advisory:
        standing["environment_refusals"] = advisory
    standing["note"] = (
        "Progress is the count of functions whose Rust passes, their readability beside the source's "
        "and the goal's, and their instruction coverage. The Rust passes when it emitted, compiled "
        "spliced into its crate and every mapped test case passed; readability decides nothing."
        + (f" {advisory} level check(s) could not run in this environment: not a pass, and nothing "
           "a rule edit moves." if advisory else "")
    )
    return standing


def _result_snapshot(
    result: RunResult,
    references: Mapping[str, Mapping[str, float]] | None = None,
    source_name: str = "",
    threshold: float = _DEFAULT_R2I_THRESHOLD,
    graph_stage: str = "",
) -> dict[str, object]:
    """One emission's measurements: the text, the counts and the oracle's verdict in brief."""

    del references, source_name, graph_stage
    measured = {
        str(function): {
            metric: (int(value) if float(value).is_integer() else round(float(value), 4))
            for metric, value in sorted(counts.items())
        }
        for function, counts in sorted(_spelled(result).items())
    }
    oracle = _verdict_of(result)
    return {
        "rust_text": result.c_source,
        "layout": _layout(result),
        "fact_count": result.knowledge.fact_count,
        "datalog_iterations": result.iterations,
        "reader_diagnostics": list(result.reader_diagnostics),
        "oracle": _oracle_block(oracle) if oracle is not None else None,
        "emit_count": measured,
        "readability_note": _R2I_READING,
        "readability_threshold": threshold,
    }


def _result_report(
    result: RunResult,
    *,
    r2i_threshold: float = _DEFAULT_R2I_THRESHOLD,
    references: Mapping[str, Mapping[str, float]] | None = None,
    source_name: str = "",
    graph_stage: str = "",
) -> tuple[tuple[LLMIssue, ...], dict[str, object] | None]:
    """Everything wrong with one function program's run: its levels' refusals and the oracle."""

    del references, source_name, graph_stage
    issues: list[LLMIssue] = []
    samples = tuple(getattr(result, "binary_samples", ()) or ())
    name = samples[0] if len(samples) == 1 else (getattr(result, "source_name", "") or "input")
    verdict = _verdict_of(result)
    readings = (
        list(verdict.functions.values()) if verdict is not None
        else [read_levels(name, _RunOf(name, result))]
    )
    level_found, advisory = level_issues(readings, r2i_threshold, knowledge=result.knowledge)
    return tuple(level_found) + tuple(issues), advisory


@dataclasses.dataclass(frozen=True)
class _RunOf:
    """One result in the shape of a fan-out run."""

    function: str
    result: object
    error: object = None
