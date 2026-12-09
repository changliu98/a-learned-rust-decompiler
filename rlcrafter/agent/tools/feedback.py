"""Paired correctness feedback for already-published edits on visible TRAIN input.

This uses the ordinary per-function evaluator, oracle, memo and rule log. It
does not call check, advance an example cursor, or evaluate held-out input.
"""

from __future__ import annotations

from ...limits import get as get_limit, fingerprint as limits_fingerprint

import hashlib
import json
import os
import time

from collections.abc import Mapping

from ..program_errors import out_of_memory, rule_base_error
from ..emission import from_draw
from ..errors import LLMError
from ..inputs import _module_functions
from ..judge import GATE_LEVEL, judge, run_levels
from ..reporting import _oracle_report, level_report, readings_for
from ..trigger import _harness_revision
from ...pipeline import perfunction
from ...emit import LEVELS
from ...engine import EngineError
from ...rulebase.repository import RepositoryError, _atomic_write
from ...rulebase.overlay import RuleOverlayError
from ...steps import interface_changes
from .evaluation import _memoisable, _oracle_policy_fingerprint, _timed_out, _toolchain_fingerprint


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _unmeasured(error) -> str | None:
    """Why a function program left no reading: "out_of_memory" when a memory
    limit or a kill ended it (DESIGN 20.37), "timed_out" when its time budget
    ran out, "unknown" when the machinery under it failed, None for a refusal."""
    if error is not None and out_of_memory(error):
        return "out_of_memory"
    chain, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        chain.append(error)
        error = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
    if any(_timed_out(link) for link in chain):
        return "timed_out"
    if any(isinstance(link, OSError) for link in chain):
        return "unknown"
    return None


def _inconclusive_emission(error) -> bool:
    return _unmeasured(error) is not None


def compare_readings(scope, before, after):
    """Regressions, improvements, unresolved, inconclusive and cost changes between two measurements.

    A metric that becomes ``pass`` from anything else improved (tests that
    could not run before count as much as tests that failed); ``pass`` to
    ``fail`` regressed. The rule base refusing itself in the candidate where
    the base evaluated is a ``rule_base`` regression of every label it reaches,
    whatever those labels read before (DESIGN 20.28). A label whose evaluation
    took markedly longer (over 1.5 times and 10 seconds more) is a cost change.
    """
    regressions, improvements, unresolved, inconclusive, cost_changes = [], [], [], [], []
    refused_before = before.get("program_refused") or {}
    refused_after = after.get("program_refused") or {}
    for name in scope:
        old, new = before["functions"][name], after["functions"][name]
        if name in refused_after and name not in refused_before:
            regressions.append({"function": name, "metric": "rule_base", "before": "evaluated",
                                "after": "refused", "evidence": refused_after[name]})
        for metric, value in new.items():
            previous = old.get(metric, "not_applicable")
            change = {"function": name, "metric": metric, "before": previous, "after": value}
            # "missing" is a recovered target stating no predicted signature
            # (DESIGN 20.29): a loss when it read pass; otherwise the cohort
            # check shows it, and a reading stays quiet.
            if previous == "pass" and value in ("fail", "missing"):
                regressions.append(change)
            elif previous != "pass" and value == "pass":
                improvements.append(change)
            elif value == "fail":
                unresolved.append(change)
            elif value in {"unknown", "timed_out", "out_of_memory"}:
                inconclusive.append(change)
        seconds_before = (before.get("seconds") or {}).get(name)
        seconds_after = (after.get("seconds") or {}).get(name)
        if (seconds_before is not None and seconds_after is not None
                and seconds_after > max(1.5 * seconds_before, seconds_before + 10.0)):
            cost_changes.append({"function": name, "seconds_before": seconds_before,
                                 "seconds_after": seconds_after,
                                 "slowest_stages": (after.get("slowest_stages") or {}).get(name)})
    return regressions, improvements, unresolved, inconclusive, cost_changes


def _slowest_stages(cost) -> list[dict]:
    """The three slowest stages of one program's cost report, by name and seconds."""
    if not isinstance(cost, Mapping):
        return []
    stages = [row for row in cost.get("stages", ()) or () if isinstance(row, Mapping)]
    stages.sort(key=lambda row: -float(row.get("seconds") or 0))
    return [{"stage": row.get("stage"), "seconds": round(float(row.get("seconds") or 0), 1)} for row in stages[:3]]


def _cacheable(verdict) -> bool:
    return verdict is not None and _memoisable(verdict)


def _reading(name, run, verdict, issues, has_test: bool) -> dict:
    """Per level, emission, compilation and unit tests kept separate.

    Every level has its three readings, so a level that starts emitting in the
    candidate is compared against "not_applicable", never against nothing; a
    program whose time budget ran out reads "timed_out" on every metric it
    left unmeasured, not "unknown": no correctness verdict completed (Chang,
    2026-09-28); one a memory limit or a kill ended reads "out_of_memory"."""
    reason = _unmeasured(run.error) if run is not None and not run.ok else None
    unmeasured = reason or "unknown"
    row: dict[str, str] = {"emission": unmeasured}
    for level in LEVELS:
        row[f"{level}.emit"] = unmeasured
        row[f"{level}.compile"] = unmeasured
        row[f"{level}.tests"] = unmeasured if has_test else "not_applicable"
    if run is None or not run.ok:
        if run is not None and reason is None:
            row["emission"] = "fail"
        if run is not None and reason is None:
            for level, emissions in run_levels(run).items():
                if emissions:
                    row[f"{level}.emit"] = "fail"
        return row
    row["emission"] = "pass"
    reading = verdict.function(name) if verdict is not None else None
    levels = run_levels(run)
    for level in LEVELS:
        emissions = levels.get(level, ())
        if not emissions:
            row[f"{level}.emit"] = row[f"{level}.compile"] = row[f"{level}.tests"] = "not_applicable"
            continue
        item = reading.reading(level) if reading is not None else None
        emitted = item.emitted if item is not None else any(emission.emitted for emission in emissions)
        row[f"{level}.emit"] = "pass" if emitted else "fail"
        if not emitted:
            row[f"{level}.compile"] = row[f"{level}.tests"] = "not_applicable"
            continue
        oracle = item.oracle if item is not None else None
        if oracle is None:
            continue
        row[f"{level}.compile"] = oracle.compile_status
        if has_test:
            row[f"{level}.tests"] = oracle.test_status
    return row


class FeedbackTools:
    def _feedback_identity(self) -> dict:
        return {"harness": _harness_revision(), "toolchain": _toolchain_fingerprint(),
                "oracle": _oracle_policy_fingerprint(self.decompiler.oracle, {}),
                "backend": (str(self.decompiler.engine.backend) if isinstance(self.decompiler.engine.backend, str)
                            else getattr(self.decompiler.engine.backend, "__module__", "") + "."
                            + getattr(self.decompiler.engine.backend, "__qualname__",
                                      type(self.decompiler.engine.backend).__qualname__)),
                "limits_fingerprint": limits_fingerprint("pipeline", "oracle", "tests", "diagnostics", "concurrency"),
                "limits": {name: os.environ.get(name) for name in (
                    "RLCRAFTER_DATALOG_BACKEND", "RLCRAFTER_PIPELINE_TIMEOUT", "RLCRAFTER_FLOWLOG_PROFILE",
                    "RLCRAFTER_MEMORY_MAX")} | {
                        "RLCRAFTER_PIPELINE_TIMEOUT": get_limit("pipeline.seconds"),
                        "RLCRAFTER_MEMORY_MAX": get_limit("pipeline.memory")}}


    def _feedback_levels_in_force(self) -> tuple[str, ...]:
        """The optimization levels a comparison measures: the track's workspace policy, a job's
        request, or every presented level when neither restricts."""
        service = getattr(self, 'workspace', None)
        if service is not None:
            return tuple(service.feedback_policy(self.repository.track).get('levels') or ())
        return tuple(self._feedback_levels)

    def _label_level(self, name: str) -> str | None:
        """The optimization level of one presented label, from its ELF input."""
        groups = perfunction.elf_groups(self.llvm, [name])
        return getattr(groups[0][0], 'level', None) if groups else None

    def _team_labels(self, groups) -> dict[str, str]:
        """The team cohort check's label names (``source/level``) for this input's functions."""
        return {f"{source}/{level}": member for source, variants in groups.items()
                for level, member in variants.items()}

    def _feedback_select_scope(self, requested=()) -> tuple[str, ...]:
        available = tuple(_module_functions(self.llvm))
        if not available:
            raise LLMError('automatic correctness has no binary input to measure')
        levels = set(self._feedback_levels_in_force())
        if self._feedback_scope and set(self._feedback_scope) <= set(available) and not levels:
            return self._feedback_scope
        groups = self.examples.groups.get(self.examples.function, {}) if self.examples else {}
        # The newest team cohort check (DESIGN 20.25), when this input has one:
        # an unnamed publication is measured on its first failing label (no lane
        # has a queue, DESIGN 20.50), and a family the whole team saw passing
        # guards against a cohort-wide break
        # (DESIGN 20.28: both 2026-10-17 breaks read "0 regressions" on a family
        # that was already failing).
        cohort = getattr(self, 'team_cohort', None)
        cohort = cohort.latest() if cohort is not None else None
        named = self._team_labels(groups) if cohort is not None else {}
        team_passed = {named[label] for label, value in (cohort or {}).get('labels', {}).items()
                       if value.get('passed') and label in named}
        targets = tuple(name for name in requested if name in available)
        reason = 'labels' if targets else None
        if not targets and cohort is not None:
            failing = [label for label, value in cohort['labels'].items() if not value.get('passed')]
            head = next((named[label] for label in failing if named.get(label) in available), None)
            if head is not None:
                targets, reason = (head,), 'team_check_failing'
        batch = getattr(self, 'batch_episode', None)
        if not targets and callable(batch) and batch():
            # A batch episode (DESIGN 20.140): an unnamed publication is measured on the first gating label,
            # in presentation order, that the latest check did not see at the goal, with its other levels.
            marks = getattr(self, '_oxidizer_marks', None) or {}
            gating = set(self.gating_labels())
            head = next((name for name in available if name in gating
                         and not (marks.get(name) or {}).get('met')), None)
            if head is not None:
                targets, reason = (head,), 'goal_not_reached'
        if not targets:
            targets, reason = (self.focus if self.focus in available else available[0],), 'default'
        self._feedback_scope_reason = reason
        # Explicit single-binary runs intentionally contain only one level.
        # Never require or introduce variants outside the current input.  A
        # family is a source function's presented variants; membership is read
        # on all of them, so an edit naming an o0 label still selects its
        # family, while the names kept are those at the levels in force.
        families: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        for variants in groups.values():
            members = tuple(name for _level, name in sorted(variants.items()) if name in available)
            kept = tuple(name for level, name in sorted(variants.items())
                         if name in available and (not levels or level in levels))
            if members:
                families.append((members, kept))
        covered = {name for members, _kept in families for name in members}
        for name in available:
            if name not in covered:
                kept = (name,) if not levels or self._label_level(name) in levels else ()
                families.append(((name,), kept))
        chosen = tuple(name for members, kept in families if any(target in members for target in targets)
                       for name in kept)
        # A canary is a previously measured passing sample, never an invented
        # pass: first a family the team cohort check saw passing, else one this
        # track measured passing. Its baseline is still remeasured at the exact
        # compared revision.
        candidates = [(members, kept) for members, kept in families if kept and not set(members).intersection(chosen)]
        canary = next((kept for members, kept in candidates if set(members) & team_passed), None)
        if canary is None:
            canary = next((kept for members, kept in candidates
                           if any(name in self._feedback_passed for name in members)), ())
        self._feedback_canary = tuple(canary)
        self._feedback_scope = tuple(dict.fromkeys((*chosen, *canary)))
        return self._feedback_scope

    @staticmethod
    def _feedback_publication_note(receipt) -> dict:
        """What a publication result says about its correctness comparison under the workspace."""
        status = receipt.get('status')
        notes = {
            'queued': ('The edits are already published. The published revisions before and after are '
                       'compared on visible TRAIN input at the end of this response; your next turn starts '
                       'with the reading. Regressions never undo publication.'),
            'deferred': ('The edits are already published. An earlier publication of this response is being '
                         'compared, so this one is folded into one comparison against the newest revision; '
                         'your next turn starts with the reading. Regressions never undo publication.'),
            'disabled': ('The edits are already published. Automatic correctness is disabled by this track\'s '
                         'feedback_policy; check measures on request. Publication is not acceptance.'),
        }
        return {'pending': status in ('queued', 'deferred'), **receipt,
                'note': notes.get(status, 'The edits are already published; publication is not acceptance.')}


    def _feedback_publication(self, before, base, after, candidate, requested=()) -> None:
        """Queue measurements of immutable published revisions, never a shadow rule tree."""
        if not self.auto_correctness:
            return
        self._feedback_scope = ()
        self._feedback_receipt = None
        service = getattr(self, 'workspace', None)
        if service is not None:
            # The workspace owns the comparison (DESIGN 20.17): one job of this
            # worker at a time, later publications folded into one reading of
            # the newest revision, the track's feedback_policy applied there.
            track = self.repository.track
            scope = self._feedback_select_scope(requested) if service.feedback_policy(track)['automatic'] else ()
            self._feedback_receipt = service.note_publication(track, f'{track}-publish-{after}', before, after, scope)
            self._feedback_job = self._feedback_programs = None
            return
        scope = self._feedback_select_scope(requested)
        previous = self._feedback_job
        if previous is not None and previous['after'] == before:
            before = previous['before']
            scope = tuple(dict.fromkeys((*previous['scope'], *scope)))
            if self._feedback_programs is not None:
                base = self._feedback_programs[0][1]
            else:
                _, base = self.repository.effective_snapshot(at=before)
        signature = _digest({'input': self._source_digest, 'before': before, 'after': after,
                             'base': base.revision, 'candidate': candidate.revision,
                             'scope': scope, 'policy': self._feedback_identity()})
        self._feedback_job = {'before': before, 'after': after, 'scope': list(scope), 'id': signature}
        self._feedback_programs = ((before, base), (after, candidate))

    def _feedback_judge(self, emission):
        """Judge every emitted level of the compared functions (never served from a memo:
        a per-level verdict carries live run directories and published fact ids)."""

        if emission is None:
            return None, {"asked": False, "reason": "nothing emitted"}
        oracle = self.decompiler.oracle
        measured = judge(oracle, self.llvm, emission, tool="automatic_correctness", diagnostic=True)
        if measured.verdict is None:
            return None, {"asked": measured.asked, "reason": str(measured.error or measured.reason),
                          "seconds": measured.seconds}
        verdict = measured.verdict
        return verdict, {"asked": True, "seconds": measured.seconds, "directory": verdict.directory}


    def _feedback_measure(self, program, sequence, scope, *, draw=None):
        cache_key = (self._source_digest, program.revision, sequence, scope)
        if self._feedback_baseline is not None and self._feedback_baseline[0] == cache_key:
            return self._feedback_baseline[1]
        known = {run.function: run for run in draw.runs} if draw is not None else {}
        missing = [name for name in scope if name not in known]
        if missing:
            evaluated = self._evaluate(tool="automatic_correctness", started=time.monotonic(),
                                       names=missing, program=program)
            known.update({run.function: run for run in evaluated.runs})
        selected = perfunction.gather([known[name] for name in scope], seconds=0)
        emission = from_draw(selected, tool="automatic_correctness", sequence=sequence,
                             scope=scope, private=False)
        verdict, asked = self._feedback_judge(emission)
        issues = []
        if verdict is not None:
            emission = emission.with_oracle(verdict).compiled_by({"feedback": True, **asked})
            issues, _advisory = _oracle_report(emission.result)
        from .evaluation import stage_warning_issues
        issues = list(issues) + stage_warning_issues(selected)
        rows = {name: _reading(name, known[name], verdict, issues, self._has_shipped_test(name)) for name in scope}
        # The predicted source signature is one more metric of each label, read
        # whether or not a body emitted (DESIGN 20.29).
        from .examples import _signature_reading
        from ...oracle.signature import metric as signature_metric
        signatures = {name: _signature_reading(self, name, known[name]) for name in scope}
        for name in scope:
            rows[name]["signature"] = signature_metric(signatures[name])
        readings = readings_for(selected.runs, verdict)
        result = selected, emission, {"functions": rows, "oracle": asked,
            "outputs": {reading.function: {
                level: {"text": item.text, "symbol": item.symbol}
                for level, item in reading.levels.items() if item.text
            } for reading in readings},
            "timeout_diagnostics": {
                name: diagnostic for name in scope
                if (diagnostic := perfunction.timeout_diagnostics(known[name])) is not None
            },
            "raw_oracle": level_report(readings,
                                       verdict.threshold if verdict is not None else self.readability_threshold),
            "issues": [issue.snapshot() for issue in issues],
            "emission_errors": {name: str(known[name].error) for name in scope if not known[name].ok},
            # The rule base refusing itself (the native engine's validation, a
            # pass that raised) is not this label's failure: it is compared on
            # its own, so a refused rule base is a regression even where the
            # label was already failing (DESIGN 20.28).
            "program_refused": {name: str(known[name].error)[:900] for name in scope
                                if not known[name].ok and rule_base_error(known[name].error)},
            "seconds": {name: round(float(known[name].seconds or 0.0), 1) for name in scope},
            "signatures": signatures,
            # What each label's whole-ELF program held in memory (DESIGN 20.37): the
            # program's reading, shared by its labels; the complete breakdown is
            # read_memory's.
            "memory": {name: known[name].memory for name in scope if getattr(known[name], "memory", None)},
            "evaluation_reuse": {name: known[name].timing for name in scope
                                 if (known[name].timing or {}).get('reuse')},
            "slowest_stages": {name: _slowest_stages(known[name].cost) for name in scope}}
        if verdict is not None and _cacheable(verdict) and not any(
            _inconclusive_emission(run.error) for run in selected.refused
        ):
            self._feedback_baseline = cache_key, result
        return result


    def _feedback_compare(self, base, candidate, sequence, scope, signature, *,
                          phase="published", after_sequence=None, draw=None) -> dict:
        before_draw, before_c, before = self._feedback_measure(base, sequence, scope)
        after_draw, after_c, after = self._feedback_measure(
            candidate, sequence if after_sequence is None else after_sequence,
            scope, draw=draw,
        )
        regressions, improvements, unresolved, inconclusive, cost_changes = compare_readings(scope, before, after)
        for name in scope:
            old = before["functions"][name]
            if old["emission"] == "pass" and any(
                old.get(f"{level}.compile") == "pass" and old.get(f"{level}.tests") == "pass"
                for level in LEVELS
            ):
                self._feedback_passed.add(name)
        receipt_dir = self.repository.refs_path / "feedback" / signature
        receipt_dir.mkdir(parents=True, exist_ok=True)
        for label, emitted in (("base", before_c), ("candidate", after_c)):
            if emitted is not None:
                _atomic_write(receipt_dir / f"{label}.rs", emitted.result.c_source)
        from .source import source_reference
        from ..oxidizer_mark import judge, reference_for
        oxidizer_references = {name: reference_for(getattr(self, "check_corpus", None), name) for name in scope}
        marks = {}
        for name in scope:
            levels = ((after.get("raw_oracle") or {}).get(name) or {}).get("levels") or {}
            rust = levels.get(GATE_LEVEL) if isinstance(levels, dict) else None
            rust = rust if isinstance(rust, dict) else {}
            marks[name] = judge(rust.get("readability"), rust.get("function_plan"), oxidizer_references[name], function=name,
                                not_scored="" if rust else "no judged Rust", rust_reading=rust.get("rust_reading"))
        report = {"id": signature, "phase": phase, "scope": list(scope),
            # The original function beside the measurement (DESIGN 20.125), Oxidizer's row and the mark (DESIGN 20.126).
            "source_references": {name: source_reference(self, name) for name in scope},
            "oxidizer_references": oxidizer_references, "oxidizer_mark": marks,
            "interface_changes": interface_changes(base, candidate),
            "of": len(_module_functions(self.llvm)), "source_digest": self._source_digest,
            "base_sequence": sequence, "base_revision": base.revision,
            "candidate_sequence": after_sequence, "candidate_revision": candidate.revision,
            "policy": self._feedback_identity(), "regressions": regressions,
            "improvements": improvements, "unresolved": unresolved, "inconclusive": inconclusive,
            "cost_changes": cost_changes,
            "scope_reason": getattr(self, "_feedback_scope_reason", None) or "labels",
            "canary": list(getattr(self, "_feedback_canary", ()) or ()),
            "before": before, "after": after, "receipt": str(receipt_dir / "REPORT.json"),
            "candidate_c": str(receipt_dir / "candidate.rs"),
            "edits": [row.summary() for row in self.repository.since(sequence)
                      if row.sequence <= (after_sequence if after_sequence is not None else sequence)],
            "checks_spent": 0, "rotates": False, "held_out_evaluated": False}
        self._remember(after_c, tool="automatic_correctness",
                       sequence=sequence if after_sequence is None else after_sequence,
                       draw=after_draw, private=False, scope=scope, program=candidate)
        report["changes"] = self.measurement_changes
        _atomic_write(receipt_dir / "REPORT.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
        return report


    @staticmethod
    def feedback_summary(report) -> dict:
        # Every function with a regression, an unresolved failure or an
        # inconclusive reading, each with all of its evidence: every issue in
        # full.
        functions = list(report.get('scope', []))
        functions.extend(name for name in report.get("changes", {}) if name not in functions)
        details = []
        for name in functions:
            issues = [row for row in report["after"].get("issues", []) if row.get("function") == name]
            issues.sort(key=lambda row: (
                {"emission_refused": 0, "compile_diagnostic": 1, "shipped_tests_failure": 2,
                 "shipped_tests_unfinished": 2, "shipped_tests_refused": 2}.get(row.get("kind"), 5)))
            errors = report["after"].get("emission_errors", {})
            oracle = report["after"].get("raw_oracle") or {}
            details.append({"function": name, "before": report["before"]["functions"][name],
                            "after": report["after"]["functions"][name],
                            "changes": report.get("changes", {}).get(name, {}),
                            "timeout_diagnostics": {
                                side: report[side].get("timeout_diagnostics", {}).get(name)
                                for side in ("before", "after")
                                if name in report[side].get("timeout_diagnostics", {})
                            },
                            "levels": (oracle.get(name) or {}).get("levels", {}),
                            **({"out_of_memory": {
                                side: report[side].get("memory", {}).get(name)
                                for side in ("before", "after")
                                if report[side]["functions"][name].get("emission") == "out_of_memory"}}
                               if any(report[side]["functions"][name].get("emission") == "out_of_memory"
                                      for side in ("before", "after")) else {}),
                            "signature_prediction": (report["after"].get("signatures") or {}).get(name),
                            "source": (report.get("source_references") or {}).get(name),
                            "oxidizer": (report.get("oxidizer_references") or {}).get(name),
                            "mark": (report.get("oxidizer_mark") or {}).get(name),
                            "outputs": {side: report[side].get("outputs", {}).get(name, {})
                                        for side in ("before", "after")},
                            "evidence": issues or [str(errors.get(name, "no issue and no emission error was recorded"))],
                            "inspect": {"read_rust": {"function": name}, "read_feedback": {"function": name},
                                        "trace_fact": {"function": name, "line": "line from read_rust"}}})
        limits = (report.get("policy") or {}).get("limits") or {}
        windows = (
            f"{limits['RLCRAFTER_PIPELINE_TIMEOUT']}s for a function program (pipeline.seconds, RLCRAFTER_PIPELINE_TIMEOUT)"
            if limits.get("RLCRAFTER_PIPELINE_TIMEOUT") else "")
        budget = f" ({windows})" if windows else ""
        return {key: report[key] for key in (
            "phase", "regressions", "improvements", "unresolved", "inconclusive",
            "scope", "of", "id", "base_sequence", "base_revision", "candidate_sequence", "candidate_revision",
            "receipt", "candidate_c", "checks_spent", "rotates", "held_out_evaluated"
        )} | {"cost_changes": report.get("cost_changes", []), "scope_reason": report.get("scope_reason"),
              "canary": report.get("canary", [])} | {
            "edits": report.get("edits", []), "interface_changes": report.get("interface_changes", []), "details": details, "note":
            "Paired readings on visible TRAIN input only. Regressions are newly demonstrated failures; a "
            "rule_base regression is the native engine refusing the candidate rule base itself, for every "
            "label. scope_reason says why these labels were measured: labels you named, the first failing "
            "label of the newest team check, or the default; canary is a family the team saw passing, measured to catch a cohort-wide "
            "break. cost_changes lists labels whose evaluation got markedly slower, with the slowest stages. "
            "The signature metric is the predicted source signature (contracts/signature.yaml) against the "
            "label's own, read whether or not a body emitted: pass when exact or adaptable, missing when the "
            "recovered target states none; each detail's signature_prediction compares it position by position. "
            f"timed_out means that program ran out of its own time window{budget}, so correctness is "
            "unmeasured; out_of_memory means a memory limit stopped it or the kernel killed the native process, "
            "also unmeasured, and the detail's out_of_memory names what it held (read_memory has every relation). "
            "Partial timing and rule-cost "
            "evidence, when available, is in timeout_diagnostics; other unavailable evidence is "
            "unknown. Both are inconclusive. This is sampled coverage, not a full-batch "
            "pass. read_rust and trace_fact describe the candidate; the receipt "
            "retains both measurements. No check allowance was spent and the input did not rotate."}


    def finish_feedback(self) -> list[dict]:
        """Measure a coalesced publication range once at the response boundary."""
        job = self._feedback_job
        if not self.auto_correctness or job is None or job.get('error'):
            return []
        try:
            snapshots = self._feedback_programs
            if snapshots is None:
                snapshots = (self.repository.effective_snapshot(at=job['before']),
                             self.repository.effective_snapshot(at=job['after']))
            (before, base), (after, candidate) = snapshots
            report = self._feedback_compare(base, candidate, before, tuple(job['scope']), job['id'],
                                            phase='published', after_sequence=after)
            self._feedback_job = self._feedback_programs = None
            return [self.feedback_summary(report) | {
                'published': True,
                'publication_policy': 'Feedback describes committed revisions. Regressions do not undo edits; repair them with another explicit edit.'}]
        except (EngineError, LLMError, RepositoryError, RuleOverlayError, OSError, ValueError) as error:
            job['error'] = str(error)
            return [self._feedback_failure(job['id'], job['scope'], 'published', error) |
                    {'published': True, 'base_sequence': job['before'], 'candidate_sequence': job['after']}]

    def _feedback_failure(self, signature, scope, phase, error) -> dict:
        report = {"id": signature, "phase": phase, "scope": list(scope), "measured": False,
                  "error": str(error), "checks_spent": 0, "rotates": False,
                  "note": "The feedback job failed; no correctness or regression conclusion was reached. "
                          "Its state is retained. A new publication queues a new comparison; diagnostic reads do not rerun it. Published edits remain in the rule base."}
        path = self.repository.refs_path / "feedback" / signature / "ERROR.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, json.dumps(report, indent=2) + "\n")
            report["receipt"] = str(path)
        except OSError:
            pass
        return report


    def feedback_snapshot(self) -> dict | None:
        if not self.auto_correctness:
            return None
        return {'mode': 'direct', 'input': self._source_digest,
                'scope': list(self._feedback_scope), 'passed': sorted(self._feedback_passed),
                'publication': self._feedback_job,
                'workspace_delivered': sorted(getattr(self, 'workspace_delivered', ())) }

    def restore_feedback(self, payload) -> None:
        if not self.auto_correctness or not isinstance(payload, dict):
            return
        # Delivered job ids are identities, not measurements, so they survive an
        # input change: otherwise the first boundary after a cohort change
        # re-delivers every old job of the track (about 965 receipts for two
        # learners on 2026-10-17, DESIGN 20.28).
        self.workspace_delivered = set(payload.get('workspace_delivered') or ())
        if payload.get('input') != self._source_digest:
            return
        self._feedback_passed = set(payload.get('passed') or ())
        if payload.get('mode') != 'direct':
            return  # Old private measurements remain historical evidence, never publication jobs.
        job = payload.get('publication')
        if job is not None:
            if (not isinstance(job, dict) or type(job.get('before')) is not int
                    or type(job.get('after')) is not int
                    or not 0 <= job['before'] < job['after'] <= self.repository.sequence()
                    or not isinstance(job.get('scope'), list) or not isinstance(job.get('id'), str)):
                raise LLMError('invalid published-feedback checkpoint; rule history is unchanged')
            self._feedback_job = dict(job)
        self._feedback_scope = tuple(payload.get('scope') or ())
