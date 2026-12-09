"""Oxidizer-eval as the readability instrument (DESIGN.md 18): the harness's grading, as is, over the ladder.

Chang (2026-10-07): "just use oxidizer-eval as is, do not modify on top of
it, use it to indicate the code optimization direction."  The harness
(``sefcom/oxidizer-eval``, pinned in ``toolchain/oxidizer-eval/``) grades a
decompiled function against its source's ground truth in the metrics its
paper reports: conciseness (``MCC``, ``LoC``, ``# Variables``, ``# Operators``),
fidelity (``# Gotos``, ``# Matched String Literals``, ``# Matched Function
Calls``, ``# Extraneous Function Calls``, ``# Matched Macro Calls``) and type
recovery (precision, recall and F1 per category: primitive, struct, enum,
Option, Result, array, reference).  Nothing of it is re-implemented: it lives
unmodified in the one toolchain image (``toolchain/Dockerfile``: its pinned
clone under ``/opt/oxidizer-eval``, the angr fork its code imports in a venv
on a CPython 3.12, its two ground-truth tools built) and runs there as a
subprocess, driven by ``toolchain/oxidizer-eval/driver.py``, which loads its
modules and calls them.

What this module does is ours, on the harness's own contract:

- :func:`adapter_result` is the sixth adapter: it turns one emitted Rust text
  into the per-function result every decompiler supplies the harness
  (``decompilation``, ``variable_types``, ``function_call_counts``,
  ``macro_call_counts``).  Calls and macros are read with ``tools/rustmetrics``
  (syn); an anonymous callee ``func_<hex>`` is reported by its address, as the
  angr adapter does, so the harness names it from the binary's symbol table;
  argument and return types come from the emitted signature and locals from
  the ``let`` bindings, each as the harness's ``(category, size)`` pair.
  Locals carry no stack location (the harness matches variables by DWARF
  location), so they are reported under ``unknown`` and count for
  ``# Variables`` but match no ground-truth variable: the type metrics on
  locals are a floor for this adapter, said so in the report.
- :func:`score_levels` lays out one workspace the way the harness expects
  (``targets/stripped``, ``targets/merged_ground_truth``, ``targets/symbols``,
  ``output/result``), writes the adapter results for the levels given, runs
  the driver's ``score`` over it, and returns the harness's numbers per
  level beside its ``Source`` row.
- The ground truth per record and level (``functions/<addr>.json``,
  ``symbols.json``) is the harness's own, produced once by
  ``prepare_rust_corpus.py oxidizer`` through the driver's ``ground-truth``
  (its rustc-driver parser over the record's source, its DWARF parser over
  the unstripped build, its merge); a record names it per level
  (``LevelBuild.oxidizer``).

The direction is the harness's: lower is better for the four conciseness
counts, ``# Gotos`` and ``# Extraneous Function Calls``; higher for the
three matched counts and the type metrics; the source's own row is the
reference each is read against.  There is no composite score and no bar
(DESIGN 18): the numbers guide, acceptance stays emit, compile, tests.

Everything here refuses by name: not inside the toolchain image, no ground
truth for the record, a driver that failed, a result the harness did not
produce.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

__all__ = [
    "CONCISENESS",
    "FIDELITY",
    "METRICS",
    "LOWER_IS_BETTER",
    "TYPE_CATEGORIES",
    "LEVELS",
    "DECOMPILER",
    "SOURCE",
    "OxidizerEvalError",
    "OxidizerMetrics",
    "adapter_result",
    "available",
    "receipt",
    "score_levels",
    "score_results",
    "summarize",
]

VERSION = "rlcrafter-oxidizer-eval-v1"
RECEIPT = Path("/opt/OXIDIZER_EVAL")  # written by the toolchain image's Dockerfile
PYTHON_VARIABLE = "OXIDIZER_EVAL_PYTHON"  # the venv's python, set by the image
ROOT_VARIABLE = "OXIDIZER_EVAL_ROOT"  # the pinned clone, set by the image
DRIVER = Path(__file__).resolve().parents[2] / "toolchain" / "oxidizer-eval" / "driver.py"
LEVELS: tuple[str, ...] = ("rust",)  # the one text level (DESIGN 20.132)
DECOMPILER: Mapping[str, str] = {level: f"rlcrafter-{level}" for level in LEVELS}
SOURCE = "Source"
CONCISENESS: tuple[str, ...] = ("MCC", "LoC", "# Variables", "# Operators")
FIDELITY: tuple[str, ...] = ("# Gotos", "# Matched String Literals", "# Matched Function Calls",
                             "# Extraneous Function Calls", "# Matched Macro Calls")
METRICS: tuple[str, ...] = CONCISENESS + FIDELITY
LOWER_IS_BETTER = frozenset({"MCC", "LoC", "# Variables", "# Operators", "# Gotos", "# Extraneous Function Calls"})
TYPE_CATEGORIES: tuple[str, ...] = ("primitive", "struct", "enum", "Option", "Result", "array", "reference")
EDITION = "2021"
_SECONDS = 600.0
_PRIMITIVE_SIZES = {
    "u8": 1, "i8": 1, "u16": 2, "i16": 2, "u32": 4, "i32": 4, "u64": 8, "i64": 8, "u128": 16, "i128": 16,
    "usize": 8, "isize": 8, "f32": 4, "f64": 8, "bool": 1, "char": 4, "()": 0,
}


class OxidizerEvalError(RuntimeError):
    """The harness could not be run or did not grade, and the message says why."""


@dataclass(frozen=True)
class OxidizerMetrics:
    """The harness's numbers for one level of one function, beside its Source row."""

    level: str
    decompiler: str
    values: Mapping[str, float]  # the nine metrics of METRICS, as the harness computed them
    source: Mapping[str, float]  # the same metrics of the Source row (the ground truth's own values)
    types: Mapping[str, Mapping[str, float]]  # category -> {tp, fp, fn, total, precision, recall, f1}
    raw: Mapping[str, float] = field(repr=False)  # every value the harness recorded for this level
    version: str = VERSION
    harness: str = ""  # the pinned oxidizer-eval commit, from the image's receipt

    def direction(self, metric: str) -> str:
        return "lower" if metric in LOWER_IS_BETTER else "higher"


# --- the harness in the toolchain image ----------------------------------------------------


def receipt() -> dict[str, str]:
    """The image's /opt/OXIDIZER_EVAL (the pinned commits, the ground-truth nightly, the venv's python), or {}."""

    if not RECEIPT.is_file():
        return {}
    return dict(line.split("=", 1) for line in RECEIPT.read_text(encoding="utf-8").splitlines() if "=" in line)


def available() -> tuple[bool, str]:
    """Whether the harness can run here: inside the toolchain image that carries it (DESIGN 17, 18)."""

    python = os.environ.get(PYTHON_VARIABLE, "")
    root = os.environ.get(ROOT_VARIABLE, "")
    if not RECEIPT.is_file() or not python or not root:
        return False, ("Oxidizer-eval runs inside the toolchain image, which carries it (toolchain/run.sh <command>); "
                       f"here there is no {RECEIPT}" + ("" if RECEIPT.is_file() else "")
                       + (f" and no {PYTHON_VARIABLE}" if not python else ""))
    if not Path(python).is_file() or not os.access(python, os.X_OK):
        return False, f"{PYTHON_VARIABLE}={python} is not an executable python"
    if not (Path(root) / "eval.py").is_file():
        return False, f"{ROOT_VARIABLE}={root} holds no eval.py: the harness is not in this image"
    if not DRIVER.is_file():
        return False, f"the driver {DRIVER} is missing"
    return True, f"oxidizer-eval {receipt().get('oxidizer_eval', '?')[:7]} in the toolchain image"


def _run_driver(arguments: list[str], *, cwd: str | Path | None = None, seconds: float = _SECONDS) -> str:
    """The driver as a subprocess of the harness's own python; its stdout, or a refusal naming the failure."""

    ok, detail = available()
    if not ok:
        raise OxidizerEvalError(detail)
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.update(HOME="/tmp", PYTHONDONTWRITEBYTECODE="1")
    # The image runs as the caller's uid, which has no passwd entry; pyvex names its parser cache
    # after getpass.getuser(), which reads LOGNAME before it falls back to the passwd entry.
    env.setdefault("LOGNAME", env.get("USER") or "rlcrafter")
    env.setdefault("USER", env["LOGNAME"])
    try:
        done = subprocess.run([os.environ[PYTHON_VARIABLE], str(DRIVER), *arguments], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        raise OxidizerEvalError(f"the Oxidizer-eval driver did not finish in {seconds:g} s") from None
    except OSError as error:
        raise OxidizerEvalError(f"the Oxidizer-eval driver could not start: {error}") from None
    if done.returncode != 0:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-12:])
        raise OxidizerEvalError(f"the Oxidizer-eval driver exited {done.returncode}:\n{tail}")
    return done.stdout


# --- the adapter: one emitted Rust text as the harness's per-function result ----------------


_FN = re.compile(r"\bfn\s+(\w+)\s*(?:<[^>]*>)?\s*\(", re.S)
_LET = re.compile(r"\blet\s+(?:mut\s+)?(?:\(\s*)?(\w+)(?:[^:;=]*)?:\s*([^=;]+?)\s*(?:=|;)")
_ANONYMOUS = re.compile(r"^(?:func|sub|fn|f)_([0-9a-fA-F]+)$")


def _split_top_level(text: str, separator: str = ",") -> list[str]:
    parts, depth, current = [], 0, []
    for char in text:
        if char in "<([{":
            depth += 1
        elif char in ">)]}":
            depth -= 1
        if char == separator and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if "".join(current).strip():
        parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _signature(text: str, symbol: str) -> tuple[list[str], str | None]:
    """The parameter types and the return type of ``fn symbol`` in ``text`` (None: no return type)."""

    for match in _FN.finditer(text):
        if match.group(1) != symbol:
            continue
        depth, index = 1, match.end()
        while index < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[index], 0)
            index += 1
        parameters = _split_top_level(text[match.end():index - 1])
        rest = text[index:]
        body = rest.find("{")
        arrow = rest.find("->")
        returns = rest[arrow + 2:body].strip() if 0 <= arrow < body else None
        types = []
        for parameter in parameters:
            if parameter in ("self", "&self", "&mut self", "mut self"):
                types.append("&Self" if parameter.startswith("&") else "Self")
                continue
            name, colon, kind = parameter.partition(":")
            types.append(kind.strip() if colon else parameter)
        return types, returns
    return [], None


def category_of(type_text: str) -> tuple[str, int | None]:
    """The harness's (category, size) of a Rust type spelled in an emission; sizes only where the language fixes them."""

    text = " ".join(type_text.split())
    for prefix in ("&mut ", "&", "*const ", "*mut "):
        if text.startswith(prefix):
            inner, _size = category_of(text[len(prefix):].lstrip("'").split(" ", 1)[-1] if text[len(prefix):].startswith("'") else text[len(prefix):])
            return f"&{inner}", 8
    if text.startswith("Option<") or text.startswith("core::option::Option<") or text.startswith("std::option::Option<"):
        return "Option", None
    if text.startswith("Result<") or text.startswith("core::result::Result<") or text.startswith("std::result::Result<"):
        return "Result", None
    if text.startswith("["):
        inner, _ = category_of(text[1:].rsplit(";", 1)[0].rstrip("]")) if ";" in text else ("primitive", None)
        count = text.rsplit(";", 1)[1].rstrip("]").strip() if ";" in text else ""
        size = int(count) * (_PRIMITIVE_SIZES.get(text[1:].rsplit(";", 1)[0].strip(), 0) or 0) if count.isdigit() else None
        return "array", (size or None)
    if text in _PRIMITIVE_SIZES:
        return "primitive", _PRIMITIVE_SIZES[text]
    if text in ("str", "Self"):
        return "struct", None
    if text.startswith("("):
        return "struct", None
    return "struct", None


def adapter_result(text: str, *, symbol: str) -> dict[str, object]:
    """The harness's per-function result for one emitted text: its ``DecompileResult`` as JSON."""

    from .readability import ReadabilityError, measure

    try:
        document = measure(text, role="emission")
    except ReadabilityError as error:
        raise OxidizerEvalError(f"the emission does not measure: {error}") from None
    items = [item for item in document["functions"] if item["name"] == symbol or item["qualified_name"] == symbol]
    metrics = items[0]["metrics"] if items else document["file"]["metrics"]
    calls: Counter[str] = Counter()
    for callee in metrics["calls"]:
        anonymous = _ANONYMOUS.match(callee)
        calls[str(int(anonymous.group(1), 16)) if anonymous else callee] += 1
    macros = Counter(metrics["macros"])
    parameters, returns = _signature(text, symbol)
    variable_types: dict[str, list[list[object]]] = {}
    for index, parameter in enumerate(parameters):
        category, size = category_of(parameter)
        variable_types[f"arg_{index}"] = [[category, size]]
    if returns is not None and returns.strip() not in ("()", "!"):
        category, size = category_of(returns)
        variable_types["return_type"] = [[category, size]]
    locals_: list[list[object]] = []
    for match in _LET.finditer(text):
        category, size = category_of(match.group(2))
        locals_.append([category, size])
    if locals_:
        variable_types["unknown"] = locals_
    return {
        "decompilation": text,
        "variable_types": variable_types,
        "function_call_counts": dict(calls),
        "macro_call_counts": dict(macros),
    }


# --- scoring ---------------------------------------------------------------------------


def _workspace_root() -> Path:
    root = Path(os.environ.get("TMPDIR", tempfile.gettempdir())) / "rlcrafter-oxidizer-eval"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _types_of(raw: Mapping[str, float]) -> dict[str, dict[str, float]]:
    """Precision, recall and F1 per category from the harness's TP/FP/FN counts of one function."""

    types: dict[str, dict[str, float]] = {}
    categories = {key.rsplit("_", 1)[0] for key in raw if key.endswith(("_TP", "_FP", "_FN", "_total"))}
    for category in sorted(categories):
        tp = float(raw.get(f"{category}_TP", 0.0))
        fp = float(raw.get(f"{category}_FP", 0.0))
        fn = float(raw.get(f"{category}_FN", 0.0))
        total = float(raw.get(f"{category}_total", tp + fn))
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        f1 = (2 * precision * recall / (precision + recall)) if precision and recall else (0.0 if precision is not None or recall is not None else None)
        types[category] = {"tp": tp, "fp": fp, "fn": fn, "total": total,
                           "precision": precision, "recall": recall, "f1": f1}
    return types


def score_results(results: Mapping[str, Mapping[str, object]], *, stripped: str | Path, ground_truth: str | Path,
                  entry: int, tag: str, binary_name: str = "", seconds: float = _SECONDS) -> dict[str, OxidizerMetrics]:
    """The harness's grading of per-function results, one per decompiler row, against the record's ground truth.

    ``results`` maps a row name (``rlcrafter-ast``, ``Oxidizer``, ...) to the per-function result every
    decompiler supplies the harness (``decompilation``, ``variable_types``, ``function_call_counts``,
    ``macro_call_counts``): ``adapter_result`` builds ours, Oxidizer's own cache holds its (DESIGN 20.126).
    """

    names = [name for name in results if name != SOURCE and isinstance(results[name], Mapping)]
    if not names:
        raise OxidizerEvalError("no result to grade: results names no decompiler row")
    stripped = Path(stripped)
    ground_truth = Path(ground_truth)
    function_file = ground_truth / "functions" / f"{entry:x}.json"
    symbols_file = ground_truth / "symbols.json"
    if not stripped.is_file():
        raise OxidizerEvalError(f"the stripped binary {stripped} is missing")
    if not function_file.is_file():
        raise OxidizerEvalError(f"no Oxidizer-eval ground truth for the target at {entry:#x}: {function_file} is missing "
                                f"(prepare_rust_corpus.py oxidizer writes it)")
    binary_name = binary_name or stripped.name
    workspace = _workspace_root() / uuid.uuid4().hex[:12]
    try:
        (workspace / "targets" / "stripped" / tag).mkdir(parents=True)
        shutil.copyfile(stripped, workspace / "targets" / "stripped" / tag / binary_name)
        truth = workspace / "targets" / "merged_ground_truth" / tag / binary_name
        truth.mkdir(parents=True)
        shutil.copyfile(function_file, truth / f"{entry:x}.json")
        (workspace / "targets" / "symbols" / tag).mkdir(parents=True)
        shutil.copyfile(symbols_file if symbols_file.is_file() else function_file,
                        workspace / "targets" / "symbols" / tag / f"{binary_name}.json")
        if not symbols_file.is_file():
            (workspace / "targets" / "symbols" / tag / f"{binary_name}.json").write_text("{}", encoding="utf-8")
        for name in names:
            result_dir = workspace / "output" / "result" / tag / name / binary_name
            result_dir.mkdir(parents=True)
            (result_dir / f"{entry:x}.json").write_text(json.dumps(results[name], indent=1), encoding="utf-8")
        decompilers = [SOURCE, *names]
        _run_driver(["score", str(workspace), tag, binary_name, str(workspace / "result.json"), *decompilers],
                    cwd=workspace, seconds=seconds)
        payload = json.loads((workspace / "result.json").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    graded = payload.get("decompilers") or {}
    if SOURCE not in graded:
        raise OxidizerEvalError("the harness produced no Source row: it dropped the function (a result it cannot grade, "
                                "such as one holding `fn UnresolvableJumpTarget`, drops the function from every row) or "
                                "the ground truth did not load")
    source_row = {metric: float(values[0]) for metric, values in graded[SOURCE].items() if values}
    scored: dict[str, OxidizerMetrics] = {}
    for name in names:
        row = graded.get(name)
        if not row:
            raise OxidizerEvalError(f"the harness graded no {name} text: it dropped the function (its MCC counter "
                                    "needs a closing brace at the start of a line, and a missing result drops it)")
        raw = {metric: float(values[0]) for metric, values in row.items() if values}
        scored[name] = OxidizerMetrics(
            level=name, decompiler=name,
            values={metric: raw[metric] for metric in METRICS if metric in raw},
            source={metric: source_row[metric] for metric in METRICS if metric in source_row},
            types=_types_of(raw), raw=raw, harness=receipt().get("oxidizer_eval", ""),
        )
    return scored


def score_levels(texts: Mapping[str, str], *, stripped: str | Path, ground_truth: str | Path, entry: int,
                 symbol: str, tag: str, binary_name: str = "", seconds: float = _SECONDS) -> dict[str, OxidizerMetrics]:
    """The harness's grading of each level's text of one function, against the record's ground truth.

    ``texts`` maps levels (of LEVELS) to emitted Rust; ``stripped`` is the
    record's stripped binary, ``ground_truth`` the directory
    ``prepare_rust_corpus.py oxidizer`` wrote for the record and level
    (``functions/<addr>.json``, ``symbols.json``), ``entry`` the target's
    address, ``symbol`` the name the emissions give the target, ``tag`` the
    harness's tag (``<dataset>-o<N>``).
    """

    levels = [level for level in LEVELS if level in texts and texts[level].strip()]
    if not levels:
        raise OxidizerEvalError("no Rust text to grade: texts names no rust level")
    unknown = sorted(set(texts) - set(LEVELS))
    if unknown:
        raise OxidizerEvalError(f"levels {unknown} are not the text level ({', '.join(LEVELS)})")
    results = {DECOMPILER[level]: adapter_result(texts[level], symbol=symbol) for level in levels}
    try:
        scored = score_results(results, stripped=stripped, ground_truth=ground_truth, entry=entry, tag=tag,
                               binary_name=binary_name, seconds=seconds)
    except OxidizerEvalError as error:
        text = str(error)
        for level in levels:
            text = text.replace(f"no {DECOMPILER[level]} text", f"no {level} text")
        raise OxidizerEvalError(text) from None
    return {level: OxidizerMetrics(level=level, decompiler=DECOMPILER[level], values=found.values, source=found.source,
                                   types=found.types, raw=found.raw, harness=found.harness)
            for level, found in ((level, scored[DECOMPILER[level]]) for level in levels)}


def summarize(scores: list[OxidizerMetrics]) -> dict[str, dict[str, float | None]]:
    """Per metric, the mean over functions and the Source mean: the harness's own table, in one call."""

    summary: dict[str, dict[str, float | None]] = {}
    for metric in METRICS:
        mine = [score.values[metric] for score in scores if metric in score.values]
        theirs = [score.source[metric] for score in scores if metric in score.source]
        summary[metric] = {
            "mean": sum(mine) / len(mine) if mine else None,
            "source_mean": sum(theirs) / len(theirs) if theirs else None,
            "direction": "lower" if metric in LOWER_IS_BETTER else "higher",
            "functions": len(mine),
        }
    return summary
