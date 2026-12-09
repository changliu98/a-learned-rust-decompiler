"""Readability eligibility for rotation, beside complete raw quality measurements.

Chang, 2026-11-02: use Oxidizer as the reference and advance at its mark.
DESIGN 20.154: every label remains required; learners cannot waive a function's goal.

The reference is Oxidizer itself (sefcom/oxidizer, the angr-based Rust decompiler the
harness was written around), run once in preparation on the very training ELFs the
learner reads and graded by Oxidizer-eval against the same prepared ground truth that
grades the learner's output: ``state/prepared/OXIDIZER_REFERENCE.json``, one row per
inventory label (``rlcrafter.prepare.oxidizer_reference``). Trusted code reads it,
measures and refuses by name; it renders nothing and repairs nothing.

The cumulative paired O3 scorecard governs batch readability. Individual labels
retain their earlier comparison of code length, complexity, extra calls and unsafe
uses. Compilation and the target-sensitive test threshold are measured per label.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Mapping

from ..limits import get as get_limit
from ..oracle.oxidizer_eval import LOWER_IS_BETTER, METRICS

__all__ = ["LABELS", "REFERENCE_FILE", "REFERENCE_SCHEMA", "judge", "label", "load_reference", "mark_line",
           "pooled_f1", "reference_for", "reference_path"]

REFERENCE_FILE = "OXIDIZER_REFERENCE.json"
READABILITY_GATES = {"LoC": "learning.rotation_readability_lines",
                     "MCC": "learning.rotation_readability_complexity",
                     "# Extraneous Function Calls": "learning.rotation_readability_calls"}
# What the learner reads a metric as (Chang, 2026-11-02: the names alone, no "#", and MCC spelled out).
LABELS = {metric: metric[2:].lower() if metric.startswith("# ") else metric for metric in METRICS}
LABELS["MCC"] = "cyclomatic complexity (MCC)"
LABELS["LoC"] = "lines of code (LoC)"


def label(metric: str) -> str:
    return LABELS.get(metric, metric)

REFERENCE_SCHEMA = "rlcrafter.oxidizer-reference.v1"
UNSAFE = "unsafe_blocks"   # the Rust reading's count of unsafe blocks and unsafe items
_CACHE: dict[str, tuple[float, Mapping]] = {}


def reference_path(corpus) -> Path | None:
    """The reference beside the frozen inventory (``train.json``), or None when the run has no inventory path."""
    if not corpus:
        return None
    return Path(str(corpus)).parent / REFERENCE_FILE


def load_reference(corpus) -> Mapping:
    """The prepared reference, by label; ``{}`` when none is prepared. Reread when the file changes."""
    path = reference_path(corpus)
    if path is None or not path.is_file():
        return {}
    try:
        stamp = path.stat().st_mtime
        cached = _CACHE.get(str(path))
        if cached and cached[0] == stamp:
            return cached[1]
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    functions = document.get("functions") if isinstance(document, Mapping) else None
    functions = functions if isinstance(functions, Mapping) else {}
    _CACHE[str(path)] = (stamp, functions)
    return functions


def reference_for(corpus, label: str | None) -> Mapping | None:
    """Oxidizer's row for one inventory label: status, metrics, type recovery, Rust text; None when unprepared."""
    if not label:
        return None
    found = load_reference(corpus).get(str(label))
    return found if isinstance(found, Mapping) else None


def pooled_f1(types: Mapping | None) -> dict[str, float | None]:
    """Type precision, recall and F1 pooled over the harness's categories (its tp/fp/fn counts)."""
    tp = fp = fn = 0.0
    for found in (types or {}).values():
        if isinstance(found, Mapping):
            tp += float(found.get("tp") or 0)
            fp += float(found.get("fp") or 0)
            fn += float(found.get("fn") or 0)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    if precision is None and recall is None:
        f1 = None
    else:
        f1 = (2 * precision * recall / (precision + recall)) if precision and recall else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall, "f1": f1}


def _our_metrics(readability) -> tuple[dict[str, float], Mapping, str]:
    """(metric -> value, types, why not scored) from an OxidizerMetrics or the rendered entry of one."""
    if readability is None:
        return {}, {}, "the output was not graded by Oxidizer-eval"
    if isinstance(readability, Mapping):
        if "not_scored" in readability:
            return {}, {}, str(readability["not_scored"])
        metrics = readability.get("metrics") or {}
        values = {}
        for name, cell in metrics.items():
            if isinstance(cell, Mapping) and cell.get("value") is not None:
                values[name] = float(cell["value"])
            elif isinstance(cell, (int, float)):
                values[name] = float(cell)
        return values, readability.get("types") or {}, "" if values else "the harness recorded no metric"
    values = getattr(readability, "values", None)
    if not isinstance(values, Mapping):
        return {}, {}, "the output was not graded by Oxidizer-eval"
    return {k: float(v) for k, v in values.items()}, getattr(readability, "types", {}) or {}, ""


def _pct(value) -> str:
    return "-" if value is None else f"{float(value) * 100:.1f}".rstrip("0").rstrip(".") + "%"


# Oxidizer, IEEE S&P 2026, Tables 1 and 2, nightly-2025-05-22-O3.
PUBLISHED_O3_RECOVERY = {"# Matched String Literals": .452, "# Matched Function Calls": .325,
                         "# Matched Macro Calls": .098, "type F1": .0705}


def o3_measurement(readability, reference):
    """Keep the raw paired inputs to the batch score, including absent candidate grades."""
    ours, types, _ = _our_metrics(readability)
    reference = reference or {}
    return dict(ours=ours, goal=reference.get("metrics") or {}, source=reference.get("source") or {},
                paired=reference.get("status") == "graded", ours_types=pooled_f1(types),
                goal_types=reference.get("type_f1") or {})


def source_loc_reading(readability, reference):
    """The generated and original LoC for the same label, even when Oxidizer had no output."""
    if isinstance(readability, Mapping):
        cell = (readability.get("metrics") or {}).get("LoC")
        generated = cell.get("value") if isinstance(cell, Mapping) else cell
        original = cell.get("source") if isinstance(cell, Mapping) else None
        if "not_scored" in readability:
            generated = None
    else:
        generated = (getattr(readability, "values", None) or {}).get("LoC")
        original = (getattr(readability, "source", None) or {}).get("LoC")
    if original is None:
        original = ((reference or {}).get("source") or {}).get("LoC")
    return {"ours": generated, "source": original}


def batch_source_loc(measurements):
    """Apply the source-size limit separately to every cumulative O0–O3 output."""
    factor = float(get_limit("learning.rotation_source_loc_factor"))
    unmet = {}
    for name, reading in measurements.items():
        ours, source = reading.get("ours"), reading.get("source")
        limit = source * factor if _valid_metric(source) else None
        if limit is None or not _valid_metric(ours) or ours > limit:
            unmet[name] = {"ours": ours, "source": source, "limit": limit}
    return dict(factor=factor, labels=len(measurements), passed=len(measurements) - len(unmet),
                met=bool(measurements) and not unmet, unmet=unmet)


def _valid_metric(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def batch_readability(measurements):
    """Compare like-for-like O3 functions. Missing candidate data cannot improve a score."""
    factor = float(get_limit("learning.rotation_readability_factor"))
    paired = {name: value for name, value in measurements.items() if value.get("paired")}
    rows = []
    missing = []

    def record(metric, ours, goal, count, applicable, invalid):
        lower = metric in LOWER_IS_BETTER
        target = None
        if applicable:
            target = goal * factor if lower else max(goal, PUBLISHED_O3_RECOVERY[metric]) / factor
        met = applicable and not invalid and (ours <= target + 1e-12 if lower else ours + 1e-12 >= target)
        rows.append(dict(metric=metric, pairs=count, ours=None if invalid else ours, goal=goal,
                         target=target, applicable=applicable, met=met, missing=invalid))
        if applicable:
            missing.extend(f"{name}: missing or invalid {label(metric)}" for name in invalid)

    for metric in METRICS:
        lower = metric in LOWER_IS_BETTER
        values = [(name, r) for name, r in paired.items() if _valid_metric(r["goal"].get(metric))
                  and (lower or _valid_metric(r["source"].get(metric)))]
        denominator = len(values) if lower else sum(r["source"][metric] for _, r in values)
        invalid = [name for name, r in values if not _valid_metric(r["ours"].get(metric))]
        ours = sum(r["ours"][metric] for _, r in values if _valid_metric(r["ours"].get(metric)))
        goal = sum(r["goal"][metric] for _, r in values)
        record(metric, ours / denominator if denominator else None, goal / denominator if denominator else None,
               len(values), bool(denominator), invalid)

    typed = [(name, r) for name, r in paired.items()
             if all(_valid_metric(r["goal_types"].get(k)) for k in ("tp", "fp", "fn"))]
    invalid = []
    totals = []
    for side in ("ours_types", "goal_types"):
        counts = [sum(r[side][k] for _, r in typed) for k in ("tp", "fp", "fn")]
        tp, fp, fn = counts
        totals.append(2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0.)
    for name, r in typed:
        goal_types, ours_types = r["goal_types"], r["ours_types"]
        if not r["ours"] or ours_types["tp"] + ours_types["fn"] != goal_types["tp"] + goal_types["fn"]:
            invalid.append(name)
    typed_source = sum(r["goal_types"]["tp"] + r["goal_types"]["fn"] for _, r in typed)
    record("type F1", *totals, len(typed), bool(typed_source), invalid)
    applicable = [row for row in rows if row["applicable"]]
    return dict(factor=factor, pairs=len(paired), functions=len(measurements), rows=rows,
                unpaired=[name for name in measurements if name not in paired], missing=missing,
                met=bool(applicable) and not missing and all(row["met"] for row in applicable))


def _num(value) -> str:
    if value is None:
        return "-"
    number = float(value)
    return str(int(number)) if number.is_integer() else f"{number:.3g}"


def _unsafe_counts(reading) -> tuple[int, int] | None:
    """(ours, source) unsafe counts from a RustReading, its rendered entry or its summary; None when not taken."""
    if reading is None:
        return None
    if isinstance(reading, Mapping):
        counts = reading.get("counts") if isinstance(reading.get("counts"), Mapping) else reading
        cell = counts.get(UNSAFE)
        if isinstance(cell, Mapping) and cell.get("value") is not None and cell.get("source") is not None:
            return int(cell["value"]), int(cell["source"])
        if isinstance(cell, (list, tuple)) and len(cell) == 2:
            return int(cell[0]), int(cell[1])
        return None
    values, source = getattr(reading, "values", None), getattr(reading, "source", None)
    if isinstance(values, Mapping) and isinstance(source, Mapping) and UNSAFE in values and UNSAFE in source:
        return int(values[UNSAFE]), int(source[UNSAFE])
    return None


def judge(readability, plan: Mapping | None, reference: Mapping | None, *, function: str = "",
          not_scored: str = "", ratio: float | None = None, f1_points: float | None = None,
          rust_reading=None) -> dict:
    """Whether the output in hand reaches the Oxidizer mark; every row read, every miss named.

    ``readability`` is the harness's grading of our ``rust`` text (an ``OxidizerMetrics`` or its
    rendered entry), ``plan`` the FunctionPlan's dict (its ``instruction_coverage``), ``reference``
    Oxidizer's row for the function (``reference_for``), ``rust_reading`` our Rust reading of the same
    text (a ``RustReading``, its rendered entry or its summary): its unsafe count gates beside the
    source function's own.
    """
    ratio = float(get_limit("learning.oxidizer_mark_ratio") if ratio is None else ratio)
    f1_points = float(get_limit("learning.oxidizer_mark_f1_points") if f1_points is None else f1_points)
    factor = float(get_limit("learning.rotation_readability_factor"))
    allowances = {metric: float(get_limit(key)) for metric, key in READABILITY_GATES.items()}
    ours, our_types, why = _our_metrics(readability)
    why = why or not_scored
    rows: list[dict] = []
    unmet: list[str] = []
    plan = plan if isinstance(plan, Mapping) else {}
    coverage = plan.get("instruction_coverage") if isinstance(plan.get("instruction_coverage"), Mapping) else {}
    covered = int(coverage.get("covered") or 0)
    total = int(coverage.get("total") or 0)
    uncovered = len(plan.get("uncovered_instructions") or ())
    complete = bool(total) and covered == total and uncovered == 0
    coverage_row = {"metric": "instruction coverage", "ours": f"{covered}/{total}",
                    "required": "counts toward pooled cumulative instruction coverage", "gating": False, "met": complete}
    if not plan:
        coverage_row["ours"] = "no FunctionPlan"
    # The learner reads the reference row as "the goal", never by the decompiler's name (Chang, 2026-11-02).
    graded = bool(ours)
    if graded:
        unsafe = _unsafe_counts(rust_reading)
        if unsafe is None:
            unmet.append("unsafe uses were not measured")
        else:
            mine_unsafe, source_unsafe = unsafe
            rows.append({"metric": "unsafe uses", "ours": mine_unsafe, "oxidizer": None, "source": source_unsafe,
                         "bound": source_unsafe, "direction": "lower", "gating": True,
                         "met": mine_unsafe <= source_unsafe})
            if mine_unsafe > source_unsafe:
                unmet.append(f"unsafe uses {mine_unsafe} (per-label allowance: at most {source_unsafe})")
    status = str((reference or {}).get("status") or ("absent" if reference is None else "unknown"))
    their_metrics = (reference or {}).get("metrics") if isinstance((reference or {}).get("metrics"), Mapping) else {}
    source_row = (reference or {}).get("source") if isinstance((reference or {}).get("source"), Mapping) else {}
    if not source_row:
        source_row = ({name: cell.get("source") for name, cell in (readability.get("metrics") or {}).items()
                       if isinstance(cell, Mapping) and cell.get("source") is not None}
                      if isinstance(readability, Mapping) else getattr(readability, "source", {}) or {})
    basis = "goal" if status == "graded" and their_metrics else "source" if source_row else "none"
    if not graded:
        unmet.append("no graded output: " + (why or "the harness has no row for ours"))
    elif their_metrics or source_row:
        for metric in [*METRICS, *[m for m in their_metrics if m not in METRICS]]:
            gating = metric in READABILITY_GATES
            if metric not in ours:
                if gating:
                    unmet.append(f"{label(metric)} was not measured")
                continue
            theirs = float(their_metrics[metric]) if metric in their_metrics else None
            mine = ours[metric]
            lower = metric in LOWER_IS_BETTER
            source_value = source_row.get(metric)
            if gating:
                baseline = [float(value) for value in (theirs, source_value)
                            if value is not None and math.isfinite(float(value)) and float(value) >= 0]
                if not baseline:
                    unmet.append(f"{label(metric)} has no measured source/reference baseline")
                    continue
                bound = factor * max(baseline) + allowances[metric]
            elif theirs is not None:
                bound = theirs * (1 + ratio) if lower else theirs * (1 - ratio)
                if source_value is not None:
                    bound = max(bound, float(source_value)) if lower else min(bound, float(source_value))
            else:
                continue
            met = math.isfinite(mine) and mine >= 0 and ((mine <= bound + 1e-9) if lower else (mine >= bound - 1e-9))
            rows.append({"metric": metric, "ours": mine, "oxidizer": theirs, "source": source_value, "bound": round(bound, 4),
                         "direction": "lower" if lower else "higher", "gating": gating, "met": met})
            if gating and not met:
                unmet.append(f"{label(metric)} {_num(mine)} (per-label allowance: at most {_num(bound)})")
        theirs_f1 = ((reference or {}).get("type_f1") or {}).get("f1")
        mine_f1 = pooled_f1(our_types)["f1"]
        if theirs_f1 is not None:
            mine_value = 0.0 if mine_f1 is None else float(mine_f1)
            bound = max(0.0, float(theirs_f1) - f1_points / 100.0)
            met = mine_value >= bound - 1e-9
            rows.append({"metric": "type F1", "ours": round(mine_value, 4), "oxidizer": round(float(theirs_f1), 4),
                         "bound": round(bound, 4), "direction": "higher", "gating": False, "met": met})
    else:
        unmet.append("no measured source/reference readability baseline")
    rows.append(coverage_row)
    met = not unmet
    verdict = {"schema": "rlcrafter.goal.v1", "function": function, "met": met, "basis": basis,
               "reference_status": status, "ratio": ratio, "f1_points": f1_points, "rows": rows, "unmet": unmet,
               "readability_policy": {"factor": factor, "allowances": allowances}, "coverage_gates_rotation": False,
                "unsafe_gates_rotation": False, "unsafe_compared_to_source": True,
               "compared": sum(1 for row in rows if row.get("oxidizer") is not None)}
    verdict["instruction_coverage"] = {"covered": coverage.get("covered"), "total": coverage.get("total")}
    verdict["source_loc"] = source_loc_reading(readability, reference)
    if not graded and why:
        verdict["not_scored"] = why
    if function.endswith("_o3"):
        verdict["paired_o3"] = o3_measurement(readability, reference)
    return verdict


def mark_line(mark: Mapping | None) -> str:
    """One line a learner reads: the goal reached or not, and every row that misses it."""
    if not isinstance(mark, Mapping):
        return "goal: not measured"
    if mark.get("readability_policy"):
        policy = mark["readability_policy"]
        rule = (f"code length, complexity and extra calls at most {_num(policy['factor'])}x the larger "
                "source/reference value plus " + ", ".join(
                    f"{_num(value)} {label(metric)}" for metric, value in policy["allowances"].items()) +
                ("; unsafe uses at most the source function's count" if mark.get("unsafe_compared_to_source", mark.get("unsafe_gates_rotation")) else "") +
                ". Batch advancement also requires the paired O3 targets, the source LoC cap and target-sensitive tests")
        if mark.get("met"):
            return f"per-label safety and size comparison: reached -- {rule}."
        return "per-label safety and size comparison: not reached -- " + "; ".join(mark.get("unmet") or ()) + f". Allowance: {rule}."
    ratio = float(mark.get("ratio") or 0)
    points = float(mark.get("f1_points") or 0)
    rule = (f"every metric at the goal's value or within {_num(ratio * 100)}% of it (the source's own value always "
            f"suffices), type F1 within {_num(points)} points, and every instruction covered")
    basis = mark.get("basis")
    if mark.get("met"):
        if basis == "coverage":
            return ("goal: reached -- no goal output exists for this function, so the goal here is a graded "
                    "emission covering every instruction, and this output is one.")
        return f"goal: reached -- {rule}."
    unmet = "; ".join(str(item) for item in mark.get("unmet") or ())
    if basis == "coverage":
        return ("goal: not reached -- no goal output exists for this function, so the goal here is a graded "
                f"emission covering every instruction: {unmet}.")
    if basis == "none":
        return f"goal: not readable -- {unmet}."
    return f"goal: not reached -- {unmet}. The goal is reached with {rule}."
