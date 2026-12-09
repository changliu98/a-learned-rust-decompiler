"""Native eligibility for cumulative batch advancement."""
from __future__ import annotations

from collections.abc import Mapping

from ..limits import get as get_limit


def test_rate(reading) -> dict:
    """Use target-sensitive cases from the original control, never the crate total.

    Accept a native LevelReading or its saved report so a policy change can use
    existing measurements without replaying the decompiler or relabeling tests.
    """
    if isinstance(reading, Mapping):
        compiled, verdict = reading.get("compiled"), reading.get("verdict")
        evidence = reading.get("test_evidence") or {}
    else:
        oracle = getattr(reading, "oracle", None)
        compiled, verdict = getattr(oracle, "compiled", None), getattr(oracle, "verdict", None)
        evidence = getattr(oracle, "test_evidence", None) or {}
    threshold = float(get_limit("learning.rotation_test_pass_rate"))
    control = evidence.get("original_control") or {}
    measured = evidence.get("sensitive_tests") or {}
    results = measured.get("results") or {}
    names = set(control.get("tests") or ())
    missing = []
    if compiled is not True or verdict not in ("passed", "failed"):
        missing.append("no completed, compiled candidate test measurement")
    if control.get("status") != "detected":
        missing.append("original target-test control is not detected")
    if not names or set(results) != names:
        missing.append("target-sensitive case results are missing or incomplete")
    if any(status not in ("passed", "failed", "crashed", "timed_out") for status in results.values()):
        missing.append("target-sensitive cases were not all run")
    passed = sum(results.get(name) == "passed" for name in names)
    total = len(names)
    rate = passed / total if total else None
    if rate is None or rate + 1e-12 < threshold:
        missing.append(f"target-sensitive tests {passed}/{total}, require {threshold:.0%}")
    return dict(eligible=not missing, passed=passed, cases=total, pass_rate=rate,
                threshold=threshold, basis="original_control_sensitive_tests", missing=missing)


def batch_instruction_coverage(readings: Mapping) -> dict:
    """Pool final Rust instruction counts across every expected cumulative label."""
    covered = total = 0
    missing = []
    for label, reading in readings.items():
        reading = reading if isinstance(reading, Mapping) else {}
        credit, target = reading.get("covered"), reading.get("total")
        if type(credit) is not int or type(target) is not int or target <= 0 or not 0 <= credit <= target:
            missing.append(label)
            continue
        covered += credit
        total += target
    threshold = get_limit("learning.rotation_instruction_coverage_rate")
    rate = covered / total if total else None
    return dict(covered=covered, total=total, rate=rate, threshold=threshold,
                labels=len(readings), measured=len(readings) - len(missing), missing=missing,
                met=not missing and rate is not None and rate >= threshold)


def qualifying_batch_goal(evidence, batch, limit=get_limit):
    """Only a complete passing check made under the active policy can close this batch."""
    evidence = evidence or {}
    mark = evidence.get("goal") or {}
    correctness = evidence.get("correctness") or {}
    rotation = correctness.get("rotation") or {}
    paired, size = mark.get("paired_o3", {}), mark.get("source_loc", {})
    coverage = mark.get("instruction_coverage") or {}
    covered, total = coverage.get("covered"), coverage.get("total")
    threshold = limit("learning.rotation_instruction_coverage_rate")
    return (mark.get("batch") == batch and mark.get("met") and paired.get("met") and size.get("met")
            and size.get("labels") == mark.get("gating") and bool(mark.get("gating"))
            and coverage.get("met") and coverage.get("threshold") == threshold
            and coverage.get("labels") == coverage.get("measured") == mark["gating"]
            and type(covered) is int and type(total) is int and 0 < total and 0 <= covered <= total
            and covered / total >= threshold
            and correctness.get("compiled") and rotation.get("eligible")
            and rotation.get("threshold") == limit("learning.rotation_test_pass_rate")
            and paired.get("factor") == limit("learning.rotation_readability_factor")
            and size.get("factor") == limit("learning.rotation_source_loc_factor"))


def batch_tests(readings: Mapping[str, dict]) -> dict:
    """Every cumulative label must independently meet the test threshold."""
    return dict(eligible=bool(readings) and all(item["eligible"] for item in readings.values()),
                threshold=float(get_limit("learning.rotation_test_pass_rate")),
                per_function=dict(readings),
                missing=[f"{name}: {reason}" for name, item in readings.items() for reason in item["missing"]])
