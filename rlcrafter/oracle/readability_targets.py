"""Readability targets, and where a set of emitted texts stands against them (DESIGN 20.40).

Chang, 2026-10-21, after our cohort's Oxidizer-eval numbers were set beside the Oxidizer decompiler's
published ones (DESIGN 8.1): "also present these except Oxidizer's own results. we can make a training
target that slightly higher than oxidizer's result (like 31.xx ->35%)."  Each target below is DESIGN
20.40's: the published result it is set against, made about 8% better (Chang's example turns 32.5% of the
source's calls into 35%) and rounded. The counts that grow with a function's size are targets relative to
the source function, since the two evaluations differ in function size. The published results themselves
never reach a learner; only the targets do.

A target decides nothing: acceptance stays emit, compile, tests (DESIGN 18), and the numbers it is read
against are the harness's own, unmodified (``oxidizer_eval``), and our Rust reading's (``rust_reading``,
which has directions and no targets).

- :data:`TARGETS`: one per harness metric but MCC, and one for type F1 over every category;
- :func:`target_text`: one function's target for one metric, in words, for its section;
- :func:`function_lines`: one function's readability and Rust reading in two lines;
- :func:`standing`: the sums a set of per-function entries holds, in all and per optimization level;
- :func:`table`: a standing as the text a learner reads, each metric beside its target.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Mapping

TYPE_F1 = "type F1"


@dataclass(frozen=True)
class Target:
    """One training target: a metric, the form of its bound, the bound."""

    metric: str
    form: str  # times_source, plus_source, at_most, share_of_source, at_least
    value: float

    def text(self) -> str:
        if self.form == "times_source":
            return f"at most {_num(self.value)}x the source"
        if self.form == "plus_source":
            return f"at most the source + {_num(self.value)}"
        if self.form == "at_most":
            return f"at most {_num(self.value)} per function"
        if self.form == "share_of_source":
            return f"at least {_pct(self.value)} of the source's"
        return f"at least {_pct(self.value)}"

    def met(self, value: float | None, source: float | None) -> bool | None:
        """Whether ``value`` (a mean, a share or an F1) meets the target, given the source's mean; None: unknown."""

        if value is None:
            return None
        if self.form == "times_source":
            return None if not source else value <= self.value * source
        if self.form == "plus_source":
            return None if source is None else value <= source + self.value
        if self.form == "at_most":
            return value <= self.value
        return value >= self.value


# DESIGN 20.40, in the harness's metric order. Changing one is a framework change (DESIGN 20.30).
TARGETS: tuple[Target, ...] = (
    Target("LoC", "times_source", 1.7),
    Target("# Variables", "plus_source", 9.0),
    Target("# Operators", "times_source", 6.5),
    Target("# Gotos", "at_most", 0.25),
    Target("# Matched String Literals", "share_of_source", 0.50),
    Target("# Matched Function Calls", "share_of_source", 0.35),
    Target("# Extraneous Function Calls", "at_most", 2.5),
    Target("# Matched Macro Calls", "share_of_source", 0.11),
    Target(TYPE_F1, "at_least", 0.08),
)
BY_METRIC: Mapping[str, Target] = {target.metric: target for target in TARGETS}
UNTARGETED: Mapping[str, str] = {
    "MCC": ("no target: the harness counts it as decisions minus returns plus two, so it reads below zero "
            "when a text returns more often than it branches"),
}
METRIC_ORDER: tuple[str, ...] = ("MCC", "LoC", "# Variables", "# Operators", "# Gotos", "# Matched String Literals",
                                 "# Matched Function Calls", "# Extraneous Function Calls", "# Matched Macro Calls")
NOTE = ("Targets are goals for the rules and decide nothing: acceptance stays emit, compile, tests, and a target "
        "never excuses a text that fails them.")


def _num(value: float) -> str:
    value = float(value)
    if value == 0:
        return "0"
    if abs(value) >= 100:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _pct(share: float) -> str:
    return f"{share * 100:.1f}".rstrip("0").rstrip(".") + "%"


def target_text(metric: str, value: float | None, source: float | None) -> str:
    """One function's target for one metric, in words; empty where it has none (MCC, nothing to match)."""

    target = BY_METRIC.get(metric)
    if target is None or source is None:
        return ""
    if target.form == "times_source":
        return f"target at most {_num(target.value * source)} ({_num(target.value)}x the source)" if source > 0 else ""
    if target.form == "plus_source":
        return f"target at most {_num(source + target.value)} (the source + {_num(target.value)})"
    if target.form == "share_of_source":
        return (f"target at least {_num(target.value * source)} ({_pct(target.value)} of the source's)"
                if source > 0 else "")
    if target.form == "at_most":
        return f"target {target.text()}"
    return ""


def pooled_types(types: Mapping[str, Mapping]) -> tuple[float, float, float]:
    """The true positives, false positives and false negatives of every type category together."""

    tp = fp = fn = 0.0
    for found in (types or {}).values():
        if isinstance(found, Mapping):
            tp += float(found.get("tp") or 0)
            fp += float(found.get("fp") or 0)
            fn += float(found.get("fn") or 0)
    return tp, fp, fn


def f1_of(tp: float, fp: float, fn: float) -> tuple[float | None, float | None, float | None]:
    """Precision, recall and F1 of pooled counts; None where a denominator is zero."""

    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    if precision is None and recall is None:
        return None, None, None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else 0.0
    return precision, recall, f1


def function_lines(level: str, readability: Mapping | None, rust_reading: Mapping | None) -> list[str]:
    """One emitted level of one function at a glance: its numbers beside its targets, then its Rust reading."""

    lines: list[str] = []
    metrics = (readability or {}).get("metrics") if (readability or {}).get("instrument") == "oxidizer-eval" else None
    if metrics:
        parts = []
        for metric in METRIC_ORDER:
            cell = metrics.get(metric)
            if not isinstance(cell, Mapping) or cell.get("value") is None:
                continue
            value, source = float(cell["value"]), cell.get("source")
            target = BY_METRIC.get(metric)
            if target is not None and target.form == "share_of_source":
                if not source:
                    parts.append(f"{metric}: none in the source")
                    continue
                text = f"{metric} {_num(value)} of the source's {_num(source)}"
            else:
                text = f"{metric} {_num(value)}" + (f" (source {_num(source)})" if source is not None else "")
            wanted = target_text(metric, value, None if source is None else float(source))
            parts.append(text + (f", {wanted}" if wanted else "" if metric not in UNTARGETED else ", no target"))
        tp, fp, fn = pooled_types(readability.get("types") or {})
        precision, recall, f1 = f1_of(tp, fp, fn)
        if f1 is not None:
            parts.append(f"type F1 {_pct(f1)} (tp {_num(tp)}, fp {_num(fp)}, fn {_num(fn)}), "
                         f"target {BY_METRIC[TYPE_F1].text()}")
        lines.append(f"{level} readability against the targets: " + "; ".join(parts))
    counts = (rust_reading or {}).get("counts")
    if counts:
        lines.append(f"{level} Rust reading, ours/source: " + ", ".join(
            f"{name} {cell.get('value')}/{cell.get('source')}" for name, cell in counts.items()
            if isinstance(cell, Mapping)))
    return lines


# --------------------------------------------------------------------- a set of functions

_VARIANT = re.compile(r"_(o\d|os|oz)$")


def variant_of(name: str, entry: Mapping | None = None) -> str:
    """A function entry's optimization level: its own ``variant_level``, else its name's ``_oN`` suffix."""

    level = (entry or {}).get("variant_level")
    if level:
        return str(level)
    found = _VARIANT.search(str(name))
    return found.group(1) if found else "unknown"


def standing(per_function: Mapping[str, Mapping], *, level: str = "ast") -> dict[str, object]:
    """What a set of per-function entries (the per-level result schema) holds at ``level``, as sums.

    Per group (``all`` and each optimization level): how many functions, how many emitted, how many
    the harness graded, per metric the graded functions' value and source sums and their count, the
    pooled type counts, and our Rust reading's sums. Sums, so groups and checks compare exactly.
    """

    groups: dict[str, dict[str, object]] = {}

    def group(name: str) -> dict[str, object]:
        return groups.setdefault(name, {"functions": 0, "emitted": 0, "graded": 0, "metrics": {},
                                        "types": [0.0, 0.0, 0.0], "read": 0, "rust": {}})

    for name, entry in per_function.items():
        if not isinstance(entry, Mapping):
            continue
        item = (entry.get("levels") or {}).get(level) or {}
        for key in ("all", variant_of(name, entry)):
            into = group(key)
            into["functions"] += 1
            if item.get("state") == "emitted":
                into["emitted"] += 1
            readability = item.get("readability") or {}
            if readability.get("instrument") == "oxidizer-eval" and readability.get("metrics"):
                into["graded"] += 1
                for metric, cell in readability["metrics"].items():
                    if not isinstance(cell, Mapping) or cell.get("value") is None or cell.get("source") is None:
                        continue
                    sums = into["metrics"].setdefault(metric, [0.0, 0.0, 0])
                    sums[0] += float(cell["value"])
                    sums[1] += float(cell["source"])
                    sums[2] += 1
                tp, fp, fn = pooled_types(readability.get("types") or {})
                into["types"] = [into["types"][0] + tp, into["types"][1] + fp, into["types"][2] + fn]
            counts = (item.get("rust_reading") or {}).get("counts")
            if counts:
                into["read"] += 1
                for count, cell in counts.items():
                    if isinstance(cell, Mapping):
                        sums = into["rust"].setdefault(count, [0, 0])
                        sums[0] += int(cell.get("value") or 0)
                        sums[1] += int(cell.get("source") or 0)
    order = sorted(groups, key=lambda key: (key != "all", key == "unknown", key))
    return {"level": level, "groups": {key: groups[key] for key in order}}


def _metric_cell(metric: str, sums) -> tuple[str, float | None, float | None]:
    """A group's cell for one metric, with the value and source the target is read against."""

    if not sums or not sums[2]:
        return "-", None, None
    total, source_total, count = float(sums[0]), float(sums[1]), int(sums[2])
    mean, source_mean = total / count, source_total / count
    target = BY_METRIC.get(metric)
    form = target.form if target is not None else ""
    if form == "share_of_source":
        if not source_total:
            return "none in source", None, None
        share = total / source_total
        return f"{_pct(share)} ({_num(total)} of {_num(source_total)})", share, None
    if form == "times_source":
        ratio = f"{_num(mean / source_mean)}x" if source_mean else "source 0"
        return f"{_num(mean)} ({ratio})", mean, source_mean
    if form == "plus_source":
        return f"{_num(mean)} (source {_num(source_mean)})", mean, source_mean
    if form == "at_most":
        return _num(mean), mean, None
    return f"{_num(mean)} (source {_num(source_mean)})", mean, source_mean


def _types_cell(types) -> tuple[str, float | None]:
    precision, recall, f1 = f1_of(*(float(v) for v in types))
    if f1 is None:
        return "-", None
    return (f"{_pct(f1)} (P {_pct(precision) if precision is not None else '-'}, "
            f"R {_pct(recall) if recall is not None else '-'})"), f1


def table(found: Mapping[str, object], *, previous: Mapping[str, object] | None = None,
          previous_label: str = "") -> str:
    """A standing as a learner reads it: one row per metric, a column per group, each beside its target.

    ``previous`` (an earlier standing of the same set) adds a column with its ``all`` group, so a reader
    sees what moved; ``previous_label`` names it.
    """

    groups: Mapping[str, Mapping] = found.get("groups") or {}
    whole = groups.get("all") or {}
    level = found.get("level", "ast")
    lines = [
        f"Readability of the {level} texts: {whole.get('emitted', 0)} of {whole.get('functions', 0)} function(s) "
        f"emitted, {whole.get('graded', 0)} graded by Oxidizer-eval, {whole.get('read', 0)} with our Rust reading. "
        "A cell is the graded functions' mean (in parentheses, against the source's mean); a matched count is the "
        "share of the source's. " + NOTE,
    ]
    if not whole.get("graded") and not whole.get("read"):
        return lines[0] + "\nNothing graded yet."
    if whole.get("graded"):
        lines.extend(_readability_rows(groups, previous, previous_label))
    rust = [key for key in groups if groups[key].get("read")]
    if rust:
        from .rust_reading import COUNTS, LOWER_IS_BETTER

        lines.append("Our Rust reading of the same texts: the mean count per text (the source's mean). "
                     "Each count's direction is in its last column.")
        header = ["count", *[f"{'all levels' if key == 'all' else key} ({groups[key]['read']} read)" for key in rust],
                  "direction"]
        rows = [header, ["---"] * len(header)]
        for count in COUNTS:
            cells = []
            for key in rust:
                sums = (groups[key].get("rust") or {}).get(count) or [0, 0]
                read = groups[key]["read"]
                cells.append(f"{_num(sums[0] / read)} ({_num(sums[1] / read)})")
            rows.append([count, *cells, "lower is better" if count in LOWER_IS_BETTER else "toward the source"])
        lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _readability_rows(groups: Mapping[str, Mapping], previous: Mapping[str, object] | None,
                      previous_label: str) -> list[str]:
    """The harness's metrics, one row each, a column per group (and the previous standing's), and the target."""

    earlier = ((previous or {}).get("groups") or {}).get("all") if previous else None
    heads = [f"{'all levels' if key == 'all' else key} ({groups[key].get('graded', 0)} graded)" for key in groups]
    header = ["metric", *heads, *([previous_label or "previous check, all levels"] if earlier else []), "target"]
    rows = [header, ["---"] * len(header)]
    for metric in METRIC_ORDER:
        if not any(metric in (groups[key].get("metrics") or {}) for key in groups):
            continue
        cells, value, source = [], None, None
        for key in groups:
            cell, mean, against = _metric_cell(metric, (groups[key].get("metrics") or {}).get(metric))
            cells.append(cell)
            if key == "all":
                value, source = mean, against
        if earlier is not None:
            cells.append(_metric_cell(metric, (earlier.get("metrics") or {}).get(metric))[0])
        target = BY_METRIC.get(metric)
        if target is None:
            wanted = UNTARGETED.get(metric, "no target")
        else:
            met = target.met(value, source)
            wanted = target.text() + ("" if met is None else ", met" if met else ", not met")
        rows.append([metric, *cells, wanted])
    f1_cells, f1_all = [], None
    for key in groups:
        cell, f1 = _types_cell(groups[key].get("types") or (0, 0, 0))
        f1_cells.append(cell)
        if key == "all":
            f1_all = f1
    if any(cell != "-" for cell in f1_cells):
        if earlier is not None:
            f1_cells.append(_types_cell(earlier.get("types") or (0, 0, 0))[0])
        met = BY_METRIC[TYPE_F1].met(f1_all, None)
        rows.append([f"{TYPE_F1} (every category)", *f1_cells,
                     BY_METRIC[TYPE_F1].text() + ("" if met is None else ", met" if met else ", not met")])
    return ["| " + " | ".join(row) + " |" for row in rows]


def graded(found: Mapping[str, object] | None) -> bool:
    """Whether a standing holds anything to show: a graded text or a Rust reading."""

    whole = ((found or {}).get("groups") or {}).get("all") or {}
    return bool(whole.get("graded") or whole.get("read"))
