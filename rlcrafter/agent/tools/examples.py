"""The function episode: what check reads of the function in hand, and how the schedule moves.

Historical single-function episodes (DESIGN 20.125): the input in hand is
the inventory rescoped to the presented function, so every reading and
evaluation tool covers it and nothing else.  ``check`` judges its Rust on the
published pipeline -- emitted, compiled spliced into its crate, every mapped
test case passed -- and reads the Oxidizer mark (DESIGN 20.126): a check that
reaches the goal closes the episode and presents the next function of the
frozen schedule.
A restored budget (checks, tool calls, time) can still close an episode at a
turn boundary; nothing here claims a pass.

Batch episodes (DESIGN 20.140, Chang 2026-11-03): a round presents one batch of source
functions from the fixed shuffle together with every earlier batch, each function at O0-O3;
check judges all of them and closes the batch when every label meets the rotation
readability and target-test-rate criteria. The shared active-time limit can close
it unsolved without a new check. Full correctness remains a separate verdict.
Historical give-up records remain on disk but do not change the required labels (DESIGN 20.154).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Sequence

from ..errors import LLMError
from ..program_errors import out_of_memory as _out_of_memory, rule_base_error as _rule_base_error
from ..examples import ExampleCursor, duration_text
from ...oracle.signature import reading as _predicted_signature
from ..inputs import _module_functions
from ..judge import GATE_LEVEL, Judgement
from ..rotation_policy import batch_instruction_coverage, batch_tests, qualifying_batch_goal, test_rate
from ...limits import get as get_limit
from ...pipeline import phase
from ...reader import rescope_module


# What the rotation verdict is, said beside it: the rule that moves the input
# on is not `clean`, and two readings of "pass" side by side is the
# two-names-one-quantity mistake unless each says which it is.
_ROTATION_DECIDES = (
    "whether the function's Rust passed check's acceptance: it emitted, rustc compiled it spliced into "
    "its crate (warnings never block) and every mapped test case passed. Batch rotation separately uses "
    "the target-sensitive test pass-rate threshold and readability allowance; rotation does not turn "
    "failing tests into a correctness pass."
)


BATCH_UNIT = "cumulative_batch_every_level"


def _signature_reading(tools, name: str, run=None) -> dict:
    """One label's predicted source signature against its own (contracts/signature.yaml).

    The prediction rides on the label's run of the draw; the label's own
    signature is its test record's header. A measurement that cannot be
    taken reads "unmeasured" and never fails the verdict around it.
    """

    run = run if run is not None else (getattr(tools, "function_runs", None) or {}).get(name)
    header = None
    oracle = getattr(getattr(tools, "decompiler", None), "oracle", None)
    variant = getattr(oracle, "variant", None)
    if callable(variant):
        try:
            record, _level = variant(name, tools.llvm.source_name)
            header = record.signature
        except Exception:  # noqa: BLE001 - no record means no comparison, never a failed verdict
            header = None
    return _predicted_signature(getattr(run, "signature", None), header)


class ExampleTools:
    """Mixed into ``LLMTools``; reads and writes ``WorkerState`` only."""

    def begin_examples(
        self, functions: Sequence[str], *, max_checks: int, max_seconds: int = 0, restored: object = None,
        max_tool_calls: int = 0,
    ) -> ExampleCursor:
        names = tuple(functions)
        groups = {}
        batch = self.round_module
        unit = (BATCH_UNIT if getattr(batch, "draw", {}).get("presentation_unit") == "batch" else
                "all_prepared_targets_all_programs_all_optimization_levels"
                if getattr(batch, "draw", {}).get("presentation_unit") == "cohort" else
                "all_prepared_targets_all_optimization_levels"
                if getattr(batch, "draw", {}).get("presentation_unit") == "program" else
                "all_prepared_targets_in_one_elf"
                if getattr(batch, "draw", {}).get("presentation_unit") == "binary"
                else "source_functions_with_listed_variants")
        if getattr(batch, "binaries", None):
            # The round's input is the batch drawn from the frozen training set
            # when the round started (rlcrafter/reader/training.py): every binary
            # in hand at once, each its own program, so the cursor has one
            # entry -- the batch -- and its members are the binaries, grouped
            # by source function and level.
            groups = {batch.key: batch.groups()}
            members = [label for levels in groups[batch.key].values() for label in levels.values()]
            if len(members) != len(set(members)) or set(members) != set(names):
                raise LLMError("the drawn batch and the round's binary list disagree")
            names = (batch.key,)
        elif self.check_corpus is not None:
            corpus = json.loads(self.check_corpus.read_text())
            matching = [obj for obj in corpus.get("objects", ())
                        if Path(obj["module"]).resolve() == Path(self.round_module.source_name).resolve()]
            declared = [obj.get("example_groups", {}) for obj in matching]
            if declared and any(value != declared[0] for value in declared):
                raise LLMError("corpus entries disagree about this input's example groups")
            groups = declared[0] if declared else {}
            if groups:
                members = [member for samples in groups.values()
                           for variants in samples.values() for member in variants.values()]
                if (len(members) != len(set(members)) or set(members) != set(names)
                        or any(set(variants) != {"o0", "o1", "o2", "o3"}
                               for samples in groups.values() for variants in samples.values())):
                    raise LLMError("example groups must partition the input into complete O0-O3 samples")
                names = tuple(groups)
        cursor = ExampleCursor.restore(restored, names, max_checks=max_checks, max_seconds=max_seconds,
                                       max_tool_calls=max_tool_calls, groups=groups, sample_unit=unit)
        if cursor is None:
            cursor = ExampleCursor(names, max_checks, max_seconds=max_seconds,
                                   max_tool_calls=max_tool_calls, groups=groups, sample_unit=unit)
        # The supervisor owns the shared active runtime. Rebind even a restored
        # cursor: its old wall timestamp must never charge stopped time. The
        # current attempt's opening check is included through the monotonic anchor.
        clock = os.environ.get("RLCRAFTER_PHASE_ROUND_CLOCK")
        if clock:
            try:
                clock = json.loads(clock)
                cursor.bind_active_clock(float(clock["used_seconds"]), float(clock["started_monotonic"]))
            except (KeyError, TypeError, ValueError) as error:
                raise LLMError("invalid native active batch clock") from error
        self.examples = cursor
        return cursor

    def present_example(self, sequence: int, *, tool: str = "run") -> dict[str, object]:
        """Make the cursor's function the input in hand.

        ``tool`` names what changed the input: the run at round start, or the
        check that rotated the previous function out.
        """

        cursor = self.examples
        if cursor is None:
            raise LLMError("this run presents its whole draw at once; there is no example cursor")
        name = cursor.function
        members = tuple(member for variants in cursor.groups[name].values()
                        for member in variants.values()) if cursor.groups else (name,)
        module = rescope_module(self.round_module, members)
        if set(_module_functions(module)) != set(members):
            raise LLMError(f"the round's module did not rescope to exactly {name!r}")
        self._use_input(module, sequence, tool=tool)
        phase.note("example", function=name, position=cursor.position, of=cursor.total)
        return self.example_snapshot() or {}

    # ------------------------------------------------------------- verdict

    def _has_shipped_test(self, name: str) -> bool:
        """Whether the corpus ships unit tests for ``name`` (its test record exists).

        Asked of the judge itself, not inferred from the levels a check returned:
        a record that exists and produced no result is a test that did not run,
        never a function without one.
        """

        from ...oracle.records import CorpusRecordError

        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        if not callable(variant):
            return False
        try:
            variant(name, self.llvm.source_name)
        except CorpusRecordError:
            return False
        return True

    def rotation_verdict(self, emission, judged: Judgement, *, name: str | None = None) -> dict[str, object]:
        """Whether check's reading of the presented function passed its acceptance.

        A function (one variant) passes when its Rust emitted, rustc compiled it
        (warnings never block) and every mapped test case passed.  Under grouped
        presentation a sample passes only when every listed variant passes.
        ``name=""`` with no cursor reads every function of the input in hand.
        """

        threshold = self.readability_threshold
        if name is None and self.examples is not None and self.examples.groups:
            samples = {}
            variants = {}
            for source, members in self.examples.groups[self.examples.function].items():
                readings = {level: {"function": member, **{
                                key: value for key, value in self.rotation_verdict(emission, judged, name=member).items()
                                if key != "decides"}}
                            for level, member in members.items()}
                samples[source] = {"passed": all(value["passed"] for value in readings.values()),
                                   "variants": readings}
                variants.update({f"{source}/{level}": reading for level, reading in readings.items()})
            missing = [f"{level}: {reason}" for level, reading in variants.items()
                       for reason in reading["missing"]]
            return {
                "passed": all(reading["passed"] for reading in variants.values()),
                "rotation": batch_tests({reading["function"]: reading["rotation"] for reading in variants.values()}),
                "missing": missing,
                "level": GATE_LEVEL,
                "compiled": all(reading["compiled"] is True for reading in variants.values()),
                "shipped_test": "pass" if all(reading["shipped_test"] == "pass" for reading in variants.values())
                                else "see variants",
                # Oxidizer readings are independent metric dictionaries, not
                # ordered scores. Retain every variant, including unmeasured
                # ones; cohort reporting aggregates each metric separately.
                "readability": {label: reading["readability"] for label, reading in variants.items()},
                "readability_threshold": threshold,
                "variants": variants,
                "samples": samples,
                "sample_unit": self.examples.sample_unit,
                "aggregation": "a sample passes only when all its listed variants pass this same check; "
                    "readability metrics are reported separately for each variant; no aggregate score",
                "decides": _ROTATION_DECIDES,
            }
        if name == "" and self.examples is None:
            functions = list(_module_functions(self.llvm))
            per = {member: self.rotation_verdict(emission, judged, name=member) for member in functions}
            return {
                "passed": bool(per) and all(value["passed"] for value in per.values()),
                "rotation": batch_tests({member: value["rotation"] for member, value in per.items()}),
                "level": GATE_LEVEL,
                "functions": {member: {key: value for key, value in reading.items() if key != "decides"}
                              for member, reading in per.items()},
                "missing": [f"{member}: {reason}" for member, reading in per.items() for reason in reading["missing"]],
                "readability_threshold": threshold,
                "decides": _ROTATION_DECIDES,
            }
        name = name if name else self.examples.function if self.examples is not None else ""
        missing: list[str] = []
        verdict = judged.verdict
        reading = verdict.function(name) if verdict is not None else None
        compiled: bool | None = None
        tests = "not run"
        score: dict | None = None
        highest: str | None = None
        signature = "not compared"
        casts: int | None = None
        rust_summary: dict | None = None   # our Rust reading (DESIGN 18.5): name -> [value, source]
        rotation = test_rate(None)
        # The raw measurement (DESIGN 20.50): rustc's errors and the tests that did not pass, as they read.
        compile_errors: list[str] = []
        failed_tests: list[str] = []
        engine_refused = ""
        # The label's own run: an ELF program a memory limit or a kill ended
        # is said as such, never as a level that did not emit (DESIGN 20.37).
        run = (getattr(self, "function_runs", None) or {}).get(name)
        run_error = getattr(run, "error", None) if run is not None else None
        memory = getattr(run, "memory", None) if run is not None else None
        ran_out = run_error is not None and _out_of_memory(run_error)
        if judged.error is not None:
            missing.append(f"the oracle harness failed, so nothing was judged: {judged.error}")
        elif ran_out and reading is None:
            missing.append("its ELF program ran out of memory, so nothing was judged: "
                           + (str(run_error).splitlines() or [''])[0][:400])
        elif verdict is None:
            missing.append(f"the oracle was not asked: {judged.reason or 'nothing emitted'}")
        elif reading is None:
            missing.append("no level of it emitted on the shared base, so nothing was judged")
        elif not reading.judged:
            missing.append(reading.note or "it was not judged")
        else:
            gate = reading.reading(GATE_LEVEL)
            rotation = test_rate(gate)
            highest = reading.highest_passed(threshold)
            if gate.state == "no_rows":
                missing.append("nothing emitted: no rust_emit_unit row names it")
            elif gate.state == "refused":
                missing.append(f"the assembler refused its rows: {gate.refusals[0] if gate.refusals else 'no text'}"
                               + (f" (and {len(gate.refusals) - 1} more)" if len(gate.refusals) > 1 else ""))
            elif gate.oracle is None:
                missing.append(f"its Rust was not judged: {gate.not_judged or 'not asked'}")
            else:
                oracle = gate.oracle
                compiled = bool(oracle.compiled)
                # Every error whole (Chang, 2026-11-01): its place and headline, then rustc's
                # own text (spans, expected and found types, notes, the harness's call).
                compile_errors = [
                    (f"{d.part}: " if getattr(d, "part", "candidate") not in ("", None, "candidate") else "")
                    + (f"line {d.line}: " if getattr(d, "line", None) else "")
                    + f"{d.code or 'error'}: {d.message}"
                    + (f"\n{d.rendered.rstrip()}" if (getattr(d, "rendered", "") or "").strip() else "")
                    for d in (getattr(oracle, "errors", None) or ()) if getattr(d, "level", "error") == "error"]
                failed_tests = [f"{case.name}: {case.status} {case.message or ''}".strip()
                                for case in (getattr(oracle, "tests", None) or ()) if case.status != "passed"]
                if getattr(gate, "language", "") == "rust":
                    # The explicit casts the Rust spells (DESIGN 20.32): a
                    # count beside the verdict, deciding nothing.
                    from ...emit import count_casts

                    casts = count_casts(getattr(gate, "text", ""))
                signature = "mismatch" if oracle.cause == "signature_mismatch" else "no mismatch reported"
                summary = oracle.summary
                if oracle.test_status == "pass":
                    tests = "pass"
                elif oracle.verdict == "compile_error":
                    tests = "not run"
                    first = oracle.errors[0] if oracle.errors else None
                    missing.append("rustc did not compile its Rust"
                                   + (f": line {first.line}: {first.message}" if first is not None else ""))
                elif oracle.verdict == "refused":
                    tests = "refused"
                    missing.append(f"its unit tests could not run ({oracle.cause}): {oracle.reason}")
                else:
                    tests = "fail" if oracle.verdict == "failed" else "unfinished"
                    missing.append(f"its unit tests: {summary.get('passed', 0)} of "
                                   f"{summary.get('cases', 0)} cases passed")
                # Readability decides nothing (DESIGN 18): Oxidizer-eval's numbers
                # are reported beside the verdict, in their own direction.
                if gate.readability is not None:
                    score = {name: round(float(value), 4) for name, value in gate.readability.values.items()}
                if getattr(gate, "rust_reading", None) is not None and gate.rust_reading.values:
                    from ...oracle.rust_reading import summary as rust_reading_summary

                    rust_summary = rust_reading_summary(gate.rust_reading)
        if judged.error is None and verdict is None and not ran_out:
            # A program the native engine refused for its published rule base reads the engine's own words.
            refusal = str(run_error) if run_error is not None else (judged.reason or "")
            if refusal and _rule_base_error(run_error, refusal):
                engine_refused = refusal
        predicted = _signature_reading(self, name)
        return {
            "passed": not missing,
            "rotation": rotation,
            "decides": _ROTATION_DECIDES,
            "level": GATE_LEVEL,
            "missing": missing,
            **({"compile_errors": compile_errors} if missing and compile_errors else {}),
            **({"failed_tests": failed_tests} if missing and failed_tests else {}),
            **({"engine_refused": engine_refused} if engine_refused else {}),
            # A run a memory limit or a kill ended says so whatever wrote its text: the team
            # check reads the label as unmeasured, never as a regression (DESIGN 20.63).
            **({"out_of_memory": True} if ran_out else {}),
            **({"memory": memory} if ran_out and memory else {}),
            "compiled": compiled,
            "signature": signature,
            "signature_prediction": predicted,
            "shipped_test": tests,
            "readability": score,
            "casts": casts,
            "rust_reading": rust_summary,
            "highest_level_passed": highest,
        }

    def _rotation_rule(self) -> str:
        episode = self.batch_episode()
        if episode:
            return (f"Batch {episode['batch']} of {episode['batches']} is in hand: its {len(episode['new_functions'])} "
                    f"new function(s) together with the {len(episode['earlier_functions'])} of the earlier batches, "
                    "each at every optimization level, every label its own input. check measures every label beside "
                    "the goal column (another decompiler's output for the function's O3 build) and the source; it "
                    f"closes the batch when every label compiles, passes at least {get_limit('learning.rotation_test_pass_rate'):.0%} "
                    f"of the original-control target-sensitive tests, stays within {get_limit('learning.rotation_source_loc_factor'):g}× "
                    "its original source LoC, the final Rust covers at least "
                    f"{get_limit('learning.rotation_instruction_coverage_rate'):.0%} of target instructions across all labels pooled, "
                    "and the cumulative paired O3 scorecard "
                    "meets its conciseness and recovery targets in the same check. "
                    "the next round presents the next batch with all of these. Every label remains required "
                    "throughout the schedule. Eligibility uses the same check for every label and does not "
                    "claim that all tests passed. The shared active-time limit can close the batch "
                    "unsolved; all earlier functions remain in later batches. "
                    "The published pipeline and your notes persist.")
        return ("One complete O3 function is active. check measures it beside the goal column (another decompiler's "
                'output for the same function) and the source; it closes the episode and presents the next function '
                "of the frozen schedule when the output meets the readability allowance for code length, complexity "
                'and extra calls and uses `unsafe` no more often than its source. Coverage and other quality '
                'metrics remain measured. Closing the episode '
                'claims no correctness pass. The published pipeline and your notes persist.')

    def example_snapshot(self) -> dict[str, object] | None:
        cursor = self.examples
        if cursor is None:
            return None
        budget = cursor.budget()
        clock = cursor.time_budget()
        batch = self.batch_episode()
        return {
            "function": cursor.function,
            # A batch episode's labels are listed once, by workspace_context.active_input (DESIGN 20.140).
            **({"sample_unit": cursor.sample_unit} if cursor.groups and batch else
               {"sample_unit": cursor.sample_unit,
                "batch_functions": list(cursor.groups[cursor.function]),
                "variants": cursor.groups[cursor.function]} if cursor.groups else {}),
            "position": cursor.position,
            "of": cursor.total,
            "remaining_after": cursor.total - cursor.position,
            "checks": budget,
            **({"tool_calls": cursor.tool_budget()} if cursor.max_tool_calls else {}),
            **({"checks_left": budget["limit"] - budget["used"]} if budget["limit"] else {}),
            **({"time": clock,
                "time_left_seconds": max(0, clock["limit_seconds"] - clock["used_seconds"])}
               if clock["limit_seconds"] else {}),
            "rotation": self._rotation_rule(),
            **({"batch": self.batch_summary()} if self.batch_episode() else {}),
            "cursor": cursor.snapshot(),
        }

    # ------------------------------------------------------------- moving

    def rotate_after_check(self, emission, judged: Judgement, sequence: int) -> dict[str, object]:
        """Count one check against the presented function and move on if it is done.

        A check whose oracle harness itself failed is not counted: it is Ink's
        environment failing, not a measurement of the function.
        """

        cursor = self.examples
        if cursor is None:
            raise LLMError("this run presents its whole draw at once; there is no example cursor")
        verdict = self.rotation_verdict(emission, judged)
        counted = judged.error is None
        if counted:
            cursor.count_check()
        block: dict[str, object] = {
            "function": cursor.function,
            **({"sample_unit": cursor.sample_unit,
                "batch_functions": list(cursor.groups[cursor.function]),
                "variants": cursor.groups[cursor.function]} if cursor.groups else {}),
            "position": cursor.position,
            "of": cursor.total,
            "verdict": verdict,
            "checks": cursor.budget(),
            **({} if counted else {
                "not_counted": "the oracle harness failed on this check, so it was not counted against this function",
            }),
        }
        # A check closes the episode only at the Oxidizer mark.
        from ..oxidizer_mark import mark_line
        mark = self.episode_mark()
        episode = self.batch_episode()
        if episode:
            # The per-label marks stay in the check's own result; the episode keeps the gate's counts.
            block.pop("verdict", None)
            block["correctness"] = {key: verdict[key] for key in
                                    ("passed", "compiled", "shipped_test", "missing", "rotation")}
            block.pop("variants", None)
            block.pop("batch_functions", None)
            block["goal"] = batch_goal_summary(mark)
            block["batch"] = self.batch_summary()
            if not mark.get("met") or not counted or not verdict.get("rotation", {}).get("eligible"):
                block.update(rotated=False, round_ends=False,
                             note=(f"Batch {episode['batch']} stays in hand. Pooled instruction coverage, the paired O3 scorecard and "
                                   "every label's compilation, target-sensitive pass rate and source LoC must qualify together."))
                return block
            return self._close_batch(block, mark, closed_by="check")
        block["goal"] = mark
        if not mark.get("met"):
            block.update(rotated=False, round_ends=False,
                         note=("The function stays in hand. " + mark_line(mark) + " A check closes the episode "
                               "only when the goal is reached."))
            return block
        closed = cursor.close("goal_reached", verdict={"goal": mark, **{
            key: verdict[key] for key in ("level", "compiled", "signature", "shipped_test") if key in verdict}})
        phase.note("example_closed", function=closed["function"], outcome="goal_reached", checks=closed["checks"])
        block["closed"] = closed
        block["pass_claimed"] = False
        if cursor.last:
            block.update(rotated=False, round_ends=True,
                         note=("The output reached the goal on this function; the episode is closed "
                               "(no correctness pass is claimed). It was the last function of the schedule, so "
                               "this round ends here; the next round presents the schedule from its start, and "
                               "the published pipeline carries forward."))
            return block
        cursor.advance()
        presented = self.present_example(sequence, tool="check")
        presented.pop("cursor", None)
        block.update(rotated=True, now_presented=presented,
                     note=("The output reached the goal on this function; the episode is closed (no "
                           "correctness pass is claimed). The input in hand is now the next function of the "
                           "schedule, named under now_presented: load_input, read_binary, try_emit, check and "
                           "read_source cover it. The published pipeline carries over, unmeasured on it until "
                           "you evaluate."))
        return block

    def episode_labels(self, function: str | None = None) -> tuple[str, ...]:
        """The inventory labels an episode stands for.

        Under grouped presentation (a drawn batch, as every live function episode is) the cursor names
        the batch, and its members are the labels that readings, marks and the reference are keyed by;
        reading the batch's name as a label found no goal, so no check could close an episode at it.
        """
        cursor = self.examples
        name = function if function is not None else (cursor.function if cursor is not None else None)
        groups = (getattr(cursor, "groups", None) or {}) if cursor is not None else {}
        members = groups.get(name) if name is not None else None
        if members:
            return tuple(label for variants in members.values() for label in variants.values())
        return (name,) if name else ()

    def episode_mark(self, function: str | None = None) -> dict[str, object]:
        """The Oxidizer mark of an episode: its one function's, or, over several, met only when every one is."""
        labels = self.episode_labels(function)
        marks = [self.oxidizer_mark(label) for label in labels]
        if self.batch_episode() and function is None and marks:
            return self._batch_mark(labels, marks)
        if len(marks) == 1:
            return marks[0]
        if not marks:
            return self.oxidizer_mark(None)
        combined = dict(marks[0])
        combined.update(function=function or (self.examples.function if self.examples is not None else ""),
                        met=all(mark.get("met") for mark in marks),
                        unmet=[f"{label}: {item}" for label, mark in zip(labels, marks) for item in mark.get("unmet") or ()],
                        per_function=dict(zip(labels, marks)))
        return combined

    # ------------------------------------------------------------- batch episodes (DESIGN 20.140)

    def batch_episode(self) -> dict | None:
        """The round's batch episode (its draw's ``episode``), or None outside batch presentation."""
        draw = getattr(getattr(self, "round_module", None), "draw", None) or {}
        episode = draw.get("episode") if draw.get("kind") == "batch_episode" else None
        return episode if isinstance(episode, dict) else None

    def gating_labels(self) -> tuple[str, ...]:
        """Every episode label remains required, independent of historical give-up records."""
        return self.episode_labels()

    def _batch_mark(self, labels, marks) -> dict[str, object]:
        """Measure paired O3 readability, source LoC and final Rust coverage on the cumulative draw."""
        from ..oxidizer_mark import batch_readability, batch_source_loc
        per = dict(zip(labels, marks))
        score = batch_readability({name: mark["paired_o3"] for name, mark in per.items()
                                   if name.endswith("_o3")})
        size = batch_source_loc({name: per.get(name, {}).get("source_loc", {}) for name in labels})
        coverage = batch_instruction_coverage({name: per.get(name, {}).get("instruction_coverage") for name in labels})
        episode = self.batch_episode() or {}
        return {"schema": "rlcrafter.goal.v1", "function": self.examples.function if self.examples is not None else "",
                "basis": "batch", "batch": episode.get("batch"), "batches": episode.get("batches"),
                "met": score["met"] and size["met"] and coverage["met"], "labels": len(labels), "gating": len(labels),
                "paired_o3": score, "source_loc": size, "instruction_coverage": coverage, "coverage_gates_rotation": True,
                "per_function": per}

    def batch_summary(self) -> dict[str, object]:
        """What the batch in hand is: its number, its new and earlier functions, the levels, what gates."""
        episode = self.batch_episode() or {}
        groups = (self.examples.groups or {}).get(self.examples.function, {}) if self.examples is not None else {}
        levels = sorted({level for variants in groups.values() for level in variants})
        return {"batch": episode.get("batch"), "of": episode.get("batches"),
                "batch_functions": episode.get("batch_functions"),
                "new_functions": list(episode.get("new_functions") or ()),
                "earlier_functions": len(episode.get("earlier_functions") or ()),
                "functions": len(groups), "levels": levels, "labels": sum(len(v) for v in groups.values()),
                "gating_labels": len(self.gating_labels())}

    def _close_batch(self, block: dict, mark: dict, *, closed_by: str) -> dict[str, object]:
        """Close the batch at the goal: the round ends, and the next round presents the next batch."""
        cursor = self.examples
        episode = self.batch_episode() or {}
        correctness = block.get("correctness") or {}
        goal = {"goal": batch_goal_summary(mark), "correctness": correctness,
                "sequence": cursor.checked_sequence, "revision": cursor.checked_revision,
                "track": self.track,
                "started_epoch": float(os.environ.get("RLCRAFTER_PHASE_ROUND_STARTED_EPOCH")
                                       or cursor.started_at)}
        if not qualifying_batch_goal(goal, episode["batch"]):
            raise LLMError("batch closure requires pooled instruction coverage, the paired O3 targets and every label's compilation, target-test pass rate and source LoC cap")
        if self.team_shared is not None:
            # One complete cumulative check supplies the team's evidence. Peers
            # close at their next native boundary; they need not repeat it.
            previous = self.team_shared.setdefault("batch_goal", goal)
            if qualifying_batch_goal(previous, episode["batch"]):
                goal = previous
            else:
                self.team_shared["batch_goal"] = goal
        closed = cursor.close("goal_reached", verdict={**goal, "closed_by": closed_by})
        phase.note("example_closed", function=closed["function"], outcome="goal_reached", checks=closed["checks"])
        block["closed"] = closed
        block["pass_claimed"] = bool(correctness.get("passed") and correctness.get("shipped_test") == "pass")
        last = episode.get("batch") == episode.get("batches")
        reached = f"Batch {episode.get('batch')} met pooled instruction coverage and the paired O3 targets, and every cumulative label met the test threshold and source LoC cap"
        block.update(rotated=False, round_ends=True, curriculum_complete=last,
                     note=(reached + " at the recorded revision; the batch is closed. "
                           "The recorded full-test verdict remains unchanged. "
                           + ("It was the last batch of the schedule: every function has been presented, so the "
                              "schedule is complete and no further round starts." if last else
                              "This round ends here; the next round presents the next batch together with every "
                              "function so far, and the published pipeline carries forward.")))
        return block

    def oxidizer_mark(self, function: str | None) -> dict[str, object]:
        """The Oxidizer mark of a function as the last check read it (DESIGN 20.126); unmeasured when none did."""
        from ..oxidizer_mark import judge, reference_for
        marks = getattr(self, "_oxidizer_marks", None) or {}
        found = marks.get(function) if function else None
        if isinstance(found, dict):
            return found
        reference = reference_for(getattr(self, "check_corpus", None), function)
        return judge(None, None, reference, function=function or "", not_scored="no check has measured this function yet")

    def store_oxidizer_marks(self, readings) -> dict[str, dict[str, object]]:
        """Read the mark of every function a check judged from its Rust reading, for rotation."""
        from ..oxidizer_mark import judge, reference_for
        marks: dict[str, dict[str, object]] = {}
        for reading in readings:
            name = getattr(reading, "function", None)
            if not name:
                continue
            levels = getattr(reading, "levels", None) or {}
            rust = levels.get(GATE_LEVEL) if isinstance(levels, dict) else None
            readability = getattr(rust, "readability", None) if rust is not None else None
            plan = dict(getattr(rust, "function_plan", None) or {}) if rust is not None else {}
            why = (getattr(rust, "not_scored", "") or "") if rust is not None else "no judged Rust"
            marks[name] = judge(readability, plan, reference_for(getattr(self, "check_corpus", None), name),
                                function=name, not_scored=why,
                                rust_reading=getattr(rust, "rust_reading", None) if rust is not None else None)
        self._oxidizer_marks = marks
        return marks

    def rotate_on_check_budget(self, sequence: int) -> dict[str, object] | None:
        """Enforce an already-spent restored allowance without another check."""
        cursor = self.examples
        if cursor is None or not cursor.spent:
            return None
        closed = cursor.close("checks_spent")
        phase.note("example_closed", function=closed["function"], outcome="checks_spent",
                   checks=closed["checks"])
        block: dict[str, object] = {
            "function": closed["function"], "position": closed["position"], "of": cursor.total,
            "closed": closed, "rotation_basis": "checks", "checks": cursor.budget(),
            "measurement_performed": False, "check_performed": False,
        }
        if cursor.last:
            block.update(rotated=False, round_ends=True,
                         note="The saved check count already exhausts this launch's allowance. "
                              "The final function closes unsolved without another check. "
                              "Published rules carry to the next round.")
            return block
        cursor.advance()
        presented = self.present_example(sequence, tool="check_budget")
        presented.pop("cursor", None)
        block.update(rotated=True, now_presented=presented,
                     note="The saved check count already exhausts this launch's allowance. "
                          "This function closes unsolved and the next function is now in hand. "
                          "Published rules carry forward; re-evaluate them on "
                          "the new input. No extra check or pass occurred.")
        return block

    def rotate_on_tool_budget(self, sequence: int) -> dict[str, object] | None:
        """Close spent tool work without manufacturing an evaluation or pass."""
        cursor = self.examples
        if cursor is None or not cursor.tools_spent:
            return None
        closed = cursor.close("operations_spent")
        phase.note("example_closed", function=closed["function"], outcome="operations_spent",
                   checks=closed["checks"], tool_calls=closed["tool_calls"])
        block: dict[str, object] = {
            "function": cursor.function, "position": cursor.position, "of": cursor.total,
            "closed": closed, "rotation_basis": "native_tool_calls",
            "tool_calls": cursor.tool_budget(), "measurement_performed": False,
            "check_performed": False,
        }
        if cursor.last:
            block.update(rotated=False, round_ends=True,
                         note="The tool-call budget is spent. The final function closes unsolved, "
                              "ending this list without an extra check. Published rules carry forward; no pass was measured.")
            return block
        cursor.advance()
        presented = self.present_example(sequence, tool="operation_rotation")
        presented.pop("cursor", None)
        block.update(rotated=True, now_presented=presented,
                     note="The tool-call budget is spent. This function closes unsolved and the "
                          "next function is now in hand. Published rules carry "
                          "forward; previous facts, C and measurements describe the old input. "
                          "Evaluate the published rules on this input. No extra check or pass occurred.")
        return block

    def rotate_at_boundary(self, sequence: int) -> dict[str, object] | None:
        """Close on a shared passing check or expired time at a native boundary.

        The controller asks at a turn boundary, never inside a turn, so every
        call the model made ran on the function it was written for.  None while
        the function still has time, or when the run sets no time budget.  The
        block has ``rotate_after_check``'s shape, so the controller journals
        both alike.
        """

        cursor = self.examples
        episode = self.batch_episode()
        goal = (self.team_shared or {}).get("batch_goal")
        if cursor is not None and episode and qualifying_batch_goal(goal, episode["batch"]):
            block = {"function": cursor.function, "position": cursor.position, "of": cursor.total,
                     "goal": goal["goal"], "correctness": goal["correctness"],
                     "batch": self.batch_summary(), "rotation_basis": "shared_goal",
                     "measurement_performed": False, "check_performed": False,
                     "measured_by": goal["track"], "measured_sequence": goal["sequence"]}
            return self._close_batch(block, goal["goal"], closed_by="shared_check")
        if cursor is None or not cursor.timed_out:
            return None
        clock = cursor.time_budget()
        closed = cursor.close("time_spent")
        phase.note("example_closed", function=closed["function"], outcome="time_spent", checks=closed["checks"])
        block: dict[str, object] = {
            "function": closed["function"],
            "position": closed["position"],
            "of": cursor.total,
            "time": clock,
            "checks": {"used": closed["checks"], "limit": cursor.max_checks or None},
            "closed": closed,
            "rotation_basis": "elapsed_time",
            "measurement_performed": False,
            "check_performed": False,
            "pass_claimed": False,
        }
        if episode:
            last = episode["batch"] == episode["batches"]
            block.update(rotated=False, round_ends=True, batch=self.batch_summary(),
                         curriculum_complete=last,
                         note=(f"Batch {episode['batch']} reached its {duration_text(cursor.max_seconds)} "
                               "wall-clock limit and closes unsolved, without another check or a pass claim. "
                               + ("The finite schedule is complete." if last else
                                  "The next batch adds new functions and retains every earlier function at O0–O3; "
                                  "published rules and unfinished work carry forward.")))
            return block
        spent = (
            f"The {duration_text(cursor.max_seconds)} allowance for {closed['function']} "
            f"(position {closed['position']} of {cursor.total}) has expired. "
            "It closes on elapsed time; this rotation performs no new check and claims no pass. "
        )
        if cursor.last:
            block["rotated"] = False
            block["round_ends"] = True
            block["note"] = spent + (
                "It was the last function of this round's list, so the round ends here; "
                "the next round presents the next list, and your published rules carry forward."
            )
            return block
        cursor.advance()
        presented = self.present_example(sequence, tool="time_budget")
        presented.pop("cursor", None)
        block["rotated"] = True
        block["now_presented"] = presented
        block["note"] = spent + (
            "The input in hand is now the next function, named under now_presented: "
            "query_facts, try_emit, try_oracle, read_rust and check cover it. "
            "The closed function's facts, C and measurements do not describe it; your "
            "published rules carry over, unmeasured here until "
            "you evaluate."
        )
        return block


def batch_goal_summary(mark: dict) -> dict[str, object]:
    """A batch goal without its per-label marks: what an episode record and the turn journal keep."""
    return {key: mark[key] for key in ("basis", "batch", "batches", "met", "labels", "gating", "paired_o3", "source_loc",
                                       "instruction_coverage", "coverage_gates_rotation") if key in mark}
