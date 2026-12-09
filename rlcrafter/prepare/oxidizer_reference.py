"""Oxidizer's own decompilation of every inventory function, graded by Oxidizer-eval (DESIGN 20.126).

Preparation, not learning: Oxidizer (sefcom/oxidizer, the angr fork the toolchain image carries) is run
on copies of the training ELFs for the inventory's entries, through Oxidizer-eval's own
``Decompiler("Oxidizer")`` (the call ``eval.py`` makes for its Oxidizer row), with its venv python; its
results land in the harness's cache layout, ``<work>/output/result/<tag>/Oxidizer/<binary>/<addr>.json``,
indexed per ELF by ``INDEX-<tree>-<binary>.json``. This module then grades each result against the record's
prepared ground truth with the same harness call that grades the learner's output
(``oxidizer_eval.score_results``) and writes the reference the learner's feedback and the mark read::

    toolchain/run.sh -- python -m rlcrafter.prepare.oxidizer_reference --prepared codex-sdk/worker/state/prepared \\
        --bundle codex-sdk/worker/training --work <receipt>/work --tag rlcrafter-o3

``state/prepared/OXIDIZER_REFERENCE.json``: ``functions`` by label, each ``graded`` (metrics, the source
row, type recovery per category and pooled, Oxidizer's Rust text), ``not_decompiled`` (Oxidizer produced
nothing) or ``not_graded`` (the harness refused its result, named). Nothing of the grading is ours.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from ..agent.oxidizer_mark import REFERENCE_FILE, REFERENCE_SCHEMA, pooled_f1
from ..oracle.oxidizer_eval import OxidizerEvalError, receipt, score_results

TRAINING_ROOT = "/training"


def _host(path: str, bundle: Path) -> Path:
    """A record's container path under the bundle on this host."""
    return bundle / Path(path).relative_to(TRAINING_ROOT)


def load_indexes(work: Path) -> dict[tuple[str, str], Mapping]:
    """Oxidizer's per-ELF indexes: (tree, binary) -> {hex entry: {entry, rebased, result}}."""
    found: dict[tuple[str, str], Mapping] = {}
    for path in sorted(work.glob("INDEX-*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        found[(str(document["tree"]), str(document["binary"]))] = document
    return found


def oxidizer_result(indexes: Mapping, module: str, entry: int) -> tuple[Path | None, Mapping | None]:
    parts = Path(module).parts  # ('/', 'training', tree, program, 'o3', binary)
    tree, binary = parts[2], parts[-1]
    index = indexes.get((tree, binary))
    if index is None:
        return None, None
    item = (index.get("index") or {}).get(f"{entry:x}")
    if not item or not item.get("result"):
        return None, index
    return Path(item["result"]), index


def grade_one(row: Mapping, record: Mapping, bundle: Path, indexes: Mapping, tag: str) -> dict:
    label = f"{row['name']}_o3"
    level = record["levels"]["o3"]
    entry = int(row["entry"])
    stripped = _host(row["module"], bundle)
    ground_truth = _host(level["oxidizer"], bundle)
    result_path, index = oxidizer_result(indexes, row["module"], entry)
    base = dict(label=label, entry=entry, elf=row["module"], mapped_base=(index or {}).get("mapped_base"))
    if result_path is None:
        return dict(base, status="not_decompiled",
                    reason="Oxidizer produced no result for this entry" if index else "no Oxidizer index for this ELF")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    # Oxidizer keys a callee by its address relative to the loader's mapped base; the record's symbol table
    # (and our own adapter) key it by the absolute address, which the harness looks up as a decimal string.
    mapped_base = int((index or {}).get("mapped_base") or 0)
    calls = {}
    for key, count in (result.get("function_call_counts") or {}).items():
        try:
            calls[str(int(key) + mapped_base)] = count
        except (TypeError, ValueError):
            calls[str(key)] = count
    graded_result = dict(result, function_call_counts=calls)
    started = time.monotonic()
    try:
        scored = score_results({"Oxidizer": graded_result}, stripped=stripped, ground_truth=ground_truth, entry=entry,
                               tag=tag, binary_name=stripped.name)["Oxidizer"]
    except OxidizerEvalError as error:
        return dict(base, status="not_graded", error=str(error), text=str(result.get("decompilation") or ""),
                    seconds=round(time.monotonic() - started, 1))
    return dict(base, status="graded", metrics=dict(scored.values), source=dict(scored.source),
                types={k: dict(v) for k, v in scored.types.items()}, type_f1=pooled_f1(scored.types),
                text=str(result.get("decompilation") or ""), variable_types=result.get("variable_types") or {},
                function_calls=calls, calls_rebased_by=mapped_base, harness=scored.harness,
                seconds=round(time.monotonic() - started, 1))


def build(prepared: Path, bundle: Path, work: Path, *, tag: str, jobs: int = 8) -> dict:
    train = json.loads((prepared / "train.json").read_text(encoding="utf-8"))
    indexes = load_indexes(work)
    rows = list(train["objects"])
    records = {row["name"]: json.loads((prepared / "records" / f"{row['name']}.json").read_text(encoding="utf-8"))
               for row in rows}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        graded = list(pool.map(lambda row: grade_one(row, records[row["name"]], bundle, indexes, tag), rows))
    functions = {item["label"]: {k: v for k, v in item.items() if k != "label"} for item in graded}
    counts = {}
    for item in graded:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    stamps = receipt()
    document = dict(schema=REFERENCE_SCHEMA, prepared_at=datetime.now(timezone.utc).isoformat(), tag=tag,
                    oxidizer=stamps.get("oxidizer", ""), harness=stamps.get("oxidizer_eval", ""),
                    binaries=[dict(tree=key[0], binary=key[1], mapped_base=index.get("mapped_base"),
                                   functions=index.get("functions"), decompiled=index.get("decompiled"),
                                   seconds=index.get("seconds")) for key, index in sorted(indexes.items())],
                    counts=counts, functions=dict(sorted(functions.items())),
                    grading_seconds=round(time.monotonic() - started, 1),
                    note=("Oxidizer run by Oxidizer-eval's own Decompiler on copies of the training ELFs; each result graded "
                          "by the harness against the record's prepared ground truth, the Source row beside it."))
    return document


def reuse_o3_rows(reference: Mapping, labels) -> dict:
    """Every level of a function measured against its O3 row (Chang, 2026-11-03: "for goal just reuse o3").

    Each label without a row of its own gets a copy of its function's ``<function>_o3`` row, marked
    ``reused_from`` (the row's ``entry`` and ``elf`` stay the O3 build's, its provenance) and its own
    ``level``; nothing is graded again and no row is invented for a function without an O3 row.
    """
    functions = dict(reference.get("functions") or {})
    added = []
    for name in labels:
        if name in functions:
            continue
        function, level = str(name).rsplit("_", 1)
        row = functions.get(f"{function}_o3")
        if not isinstance(row, Mapping):
            raise ValueError(f"{name}: its function has no O3 goal row to reuse")
        functions[name] = dict(row, reused_from=f"{function}_o3", level=level)
        added.append(name)
    counts: dict[str, int] = {}
    for row in functions.values():
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return dict(reference, functions=dict(sorted(functions.items())), counts=counts, every_level_uses="o3",
                reused_rows=len(added), reused_at=datetime.now(timezone.utc).isoformat(),
                note=str(reference.get("note") or "") + (" Every optimization level of a function is measured against "
                     "its O3 row (Chang, 2026-11-03, DESIGN 20.140): each O0-O2 row is a copy marked reused_from."))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--prepared", required=True, help="state/prepared: train.json, records/, the destination")
    parser.add_argument("--bundle", required=True, help="the training bundle the records' /training paths resolve under")
    parser.add_argument("--work", required=True, help="Oxidizer's work directory: INDEX-*.json and output/result/")
    parser.add_argument("--tag", default="rlcrafter-o3")
    parser.add_argument("--jobs", type=int, default=8, help="harness gradings at once, each its own driver process")
    parser.add_argument("--out", default="", help=f"destination (default: <prepared>/{REFERENCE_FILE})")
    args = parser.parse_args(argv)
    prepared, bundle, work = Path(args.prepared), Path(args.bundle), Path(args.work)
    document = build(prepared, bundle, work, tag=args.tag, jobs=args.jobs)
    out = Path(args.out) if args.out else prepared / REFERENCE_FILE
    out.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(dict(out=str(out), counts=document["counts"], binaries=document["binaries"],
                          grading_seconds=document["grading_seconds"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
