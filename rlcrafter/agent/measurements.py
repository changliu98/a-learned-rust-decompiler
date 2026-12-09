"""Successive observations of the same input/function, without new execution.

Receipts retain the emitted text (the highest Rust level's), each level's
state, the unit-test outcomes per level and clause identities, never another
rule base. Emission and oracle histories are separate: a dry emission cannot
erase the last measured test outcomes. All comparisons are descriptive, not
causal.
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import threading
import time
from pathlib import Path

from ..emit import LEVELS

# Receipts from another measurement scheme are not compared with these.
ORACLE_REVISION = "rust-levels-v1"


def _oracle_measurements(verdict) -> dict:
    """What a per-level verdict measured, per function, as receipt data."""

    measured: dict[str, dict] = {}
    for name, reading in (getattr(verdict, "functions", None) or {}).items():
        tests = {}
        for level in LEVELS:
            item = reading.reading(level)
            oracle = item.oracle
            if oracle is None:
                continue
            cases = [{"kind": "case", "site": case.name, "case": case.name, "status": case.status}
                     for case in oracle.tests]
            tests[f"unit_tests@{level}"] = {
                "verdict": oracle.verdict,
                "harness": hashlib.sha256(json.dumps([case["case"] for case in cases]).encode()).hexdigest()[:16],
                "policy": {"compiler": f"rustc ({level})", "level": level},
                "compiled": bool(oracle.compiled),
                "cases": cases,
            }
        measured[name] = {
            "tests": tests,
            "levels": {level: reading.reading(level).state for level in LEVELS},
        }
    return measured


def rule_receipt(program) -> dict[str, str]:
    return {item.identifier: item.source for item in program.items}


def _case_key(case: dict) -> str:
    # Display case numbers depend on what the harness reached. Sites and
    # dynamic occurrences survive a pass -> crash or fail -> pass transition.
    return json.dumps([case.get("kind"), case.get("site"), case.get("evaluation"),
                       case.get("statement")], separators=(",", ":"))


def _comparison(before: dict, after: dict, repository) -> dict:
    old_rules, new_rules = before.get("rules"), after.get("rules")
    old, new = set(old_rules or {}), set(new_rules or {})
    sequence = int(before.get("sequence", 0))
    upto = int(after.get("sequence", 0))
    result = {
        "before": {key: before.get(key) for key in ("at", "tool", "sequence", "private", "status")},
        "after": {key: after.get(key) for key in ("at", "tool", "sequence", "private", "status")},
        "c_diff": "\n".join(difflib.unified_diff(
            (before.get("c") or "").splitlines(), (after.get("c") or "").splitlines(),
            fromfile="previous.rs", tofile="current.rs", lineterm="")),
        "clauses": ({"added": [{"id": key, "file": new_rules[key]} for key in sorted(new - old)],
                     "removed": [{"id": key, "file": old_rules[key]} for key in sorted(old - new)],
                     "moved": [{"id": key, "before": old_rules[key], "after": new_rules[key]}
                               for key in sorted(old & new) if old_rules[key] != new_rules[key]],
                     "note": "Net changes in the evaluated programs, including private clauses. These are not blame assignments."}
                    if old_rules is not None and new_rules is not None else {"status": "unavailable"}),
        "published_operations": [row.summary() for row in repository.since(sequence)
                                 if row.sequence <= upto] if upto > sequence else [],
    }
    if "tests" in after:
        result["case_changes"] = []
        before_tests = before.get("tests") or {}
        for name, report in after["tests"].items():
            previous = before_tests.get(name)
            if (previous is None or not report.get("harness") or report["harness"] != previous.get("harness")
                    or report.get("policy") != previous.get("policy")):
                result.setdefault("not_compared", []).append(f"{name}: no previous measurement of this exact harness and test policy")
                continue
            prior = {_case_key(case): case for case in previous["cases"]}
            current = {_case_key(case): case for case in report["cases"]}
            for key in dict.fromkeys([*prior, *current]):
                left, right = prior.get(key, {}), current.get(key, {})
                if left.get("status", "not_measured") != right.get("status", "not_measured"):
                    result["case_changes"].append({
                        "instrument": name, "identity": json.loads(key),
                        "before_case": left.get("case"), "case": right.get("case"),
                        "before": left.get("status", "not_measured"), "after": right.get("status", "not_measured"),
                    })
            unchanged_failures = [case.get("case") for key, case in current.items()
                                  if case.get("status") in ("fail", "failed", "crashed", "exited", "timed_out", "flooded")
                                  and prior.get(key, {}).get("status") == case["status"]]
            result.setdefault("repeated_failures", {})[name] = unchanged_failures
    return result


class MeasurementHistory:
    def __init__(self, directory: Path):
        self.directory = directory
        self._lock = threading.Lock()
        # The run's start (DESIGN 20.48): a receipt from before it is no previous measurement of this run.
        self.floor: float | None = None

    def record(self, *, source: str, emission, runs, rules, sequence: int, tool: str,
               private: bool, repository, oracle: dict | None = None,
               only_oracle: bool = False) -> dict:
        """Persist only what was measured, with a separate previous receipt per stage."""

        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / ".lock").open("a") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                return self._record(source=source, emission=emission, runs=runs, rules=rules,
                                    sequence=sequence, tool=tool, private=private, repository=repository,
                                    oracle=oracle, only_oracle=only_oracle)

    def _record(self, *, source, emission, runs, rules, sequence, tool, private, repository,
                oracle, only_oracle):
        result = {}
        measured_oracle: dict = {}
        if emission is not None and getattr(emission.result, "oracle", None) is not None:
            # Retain only measurement data here: per function, per level, the
            # verdict and each case's status.
            measured_oracle = _oracle_measurements(emission.result.oracle)
        for run in runs:
            name = run.function
            identity = json.dumps([ORACLE_REVISION, getattr(run, "input_digest", None) or source, name], sort_keys=True)
            stem = hashlib.sha256(identity.encode()).hexdigest()
            levels = getattr(run.result, "levels", None) or {} if run.result is not None else {}
            common = {"at": time.time(), "tool": tool, "sequence": sequence, "private": private,
                      "rules": rules, "c": run.result.c_source if run.result is not None else "",
                      "levels_emitted": [level for level in LEVELS
                                         if any(item.emitted for item in levels.get(level, ()))],
                      "status": "emitted" if run.ok else "refused", "error": str(run.error or "")}
            stages = {} if only_oracle else {"emission": common}
            mine = measured_oracle.get(name)
            if mine is not None and run.ok:
                stages["oracle"] = dict(common, tests=mine["tests"], levels=mine["levels"],
                                        status="oracle measured")
            changes = {}
            for stage, measured in stages.items():
                path = self.directory / f"{stem}.{stage}.json"
                try:
                    previous = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    previous = None
                if previous and self.floor is not None and float(previous.get("at") or 0) < self.floor:
                    previous = None
                changes[stage] = (_comparison(previous, measured, repository) if previous else
                                  {"status": "first_measurement", "note": "No earlier receipt for this input/function and stage"
                                   + (" in this run." if self.floor is not None else ".")})
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(measured), encoding="utf-8")
                temporary.replace(path)
            result[name] = changes
        return result


def describe_changes(changes: dict) -> str:
    """What moved since the previous measurement; "" when every stage is measured for the first time."""

    compared = {stage: report for stage, report in changes.items() if report.get("status") != "first_measurement"}
    if not compared:
        return ""
    lines = ["Changes since the previous measurement of this input/function:"]
    for stage, report in compared.items():
        lines.append(f"  {stage}:")
        if report.get("status"):
            lines.append("    " + report.get("note", report["status"]))
            continue
        before, after = report["before"], report["after"]
        lines.append(f"    {before['tool']} at sequence {before['sequence']} -> {after['tool']} at sequence {after['sequence']} "
                     f"({before['status']} -> {after['status']})")
        clauses = report.get('clauses', {})
        lines.append(f"    clauses: +{len(clauses.get('added', []))} -{len(clauses.get('removed', []))}; "
                     f"{len(report.get('case_changes', []))} case-status changes; "
                     f"{len(report.get('published_operations', []))} intervening operations. "
                     "Full changes are retained in the observation's changes section.")
        # Full source diffs and edit histories are evidence on demand, not a
        # copy repeated in every function and every automatic response.
    lines.append("These changes describe successive measurements; they do not prove which clause caused an outcome.")
    return "\n".join(lines)
