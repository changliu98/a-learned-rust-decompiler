"""Decompile one function of a stripped x86-64 ELF to Rust with rulebase4's learned rules (sequence 17139).

    python decompile.py BINARY --entry 0x33c880 --end 0x33c898 [--ranges 0x33c880:24,...] [--out f.rs]

The rule program is the materialized rule tree in rules/ (no history). It is loaded with the framework in
rlcrafter/ and checked against the revision recorded in SNAPSHOT.json before anything runs. Addresses are ELF
virtual addresses; the end is exclusive. The Rust text goes to stdout (or --out); a summary of the function plan
(instruction coverage, refusals) goes to stderr as JSON.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# The profile the rules were evaluated under (rlcrafter/limits.yaml).
os.environ.setdefault("RLCRAFTER_LIMITS_PROFILE", "workspace")


def load_rules():
    from rlcrafter.engine.engine import load_program_sources
    from rlcrafter.rulebase.repository import program_base_revision
    from rlcrafter.input_kind import STEP_DIRECTORY

    record = json.loads((HERE / "SNAPSHOT.json").read_text(encoding="utf-8"))
    root = HERE / "rules"
    sources = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
               for path in sorted(root.rglob("*")) if path.is_file()}
    base = program_base_revision(STEP_DIRECTORY)
    if base != record["base_revision"]:
        raise SystemExit(f"the framework's shipped rules are {base}, not {record['base_revision']}")
    program = load_program_sources(sources, rule_directory=STEP_DIRECTORY)
    if program.revision != record["revision"]:
        raise SystemExit(f"rules/ loads as {program.revision}, not {record['revision']}")
    return record, program


def address(text: str) -> int:
    return int(text, 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("binary", type=Path, help="the stripped ELF")
    parser.add_argument("--entry", type=address, required=True, help="function entry (virtual address)")
    parser.add_argument("--end", type=address, required=True, help="function end, exclusive")
    parser.add_argument("--ranges", default="", help="code ranges START:SIZE,... (default: entry..end)")
    parser.add_argument("--level", default="o3", help="the optimization level label (o0..o3)")
    parser.add_argument("--seconds", type=float, default=None, help="pipeline window (default: pipeline.seconds)")
    parser.add_argument("--out", type=Path, help="write the Rust here instead of stdout")
    args = parser.parse_args()

    from rlcrafter.engine.flowlog_interp_backend import FlowLogInterpBackend
    from rlcrafter.input_kind import STEP_DIRECTORY
    from rlcrafter.limits import get as get_limit
    from rlcrafter.pipeline import budget
    from rlcrafter.pipeline.decompiler import Decompiler
    from rlcrafter.reader.loader import load_input
    from rlcrafter.reader.training import ElfInput

    record, program = load_rules()
    ranges = ([(address(a), address(b)) for a, b in (part.split(":") for part in args.ranges.split(",") if part)]
              or [(args.entry, args.end - args.entry)])
    label = f"function_{args.entry:x}"
    path = args.binary.resolve()
    module = load_input(path, args.entry, args.end, ranges=ranges)
    elf = ElfInput(str(path), module.text, module.facts, module.reference_text, machine=module.machine,
                   binary_path=module.binary_path, function_entry=module.function_entry,
                   function_end=module.function_end, demand_binary=module.demand_binary, level=args.level,
                   elf_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), facts_sha256="",
                   entries={label: args.entry}, functions={label: label})
    decompiler = Decompiler(STEP_DIRECTORY, backend=FlowLogInterpBackend, program=program,
                            evaluation_mode="partitioned" if get_limit("learning.workspace") else "combined")
    seconds = float(args.seconds if args.seconds is not None else get_limit("pipeline.seconds"))
    with budget.scope(function=label, source=str(path), fresh=True, seconds=seconds, setting="pipeline.seconds"):
        run = decompiler.run_program(elf)
        result = decompiler.target_result(run, elf, label, args.entry)
    emission = result.emission("rust", args.entry)
    summary = dict(rulebase=record["rulebase"], sequence=record["sequence"], revision=record["revision"],
                   binary=str(path), entry=hex(args.entry), end=hex(args.end))
    if emission is None or not emission.emitted:
        refusals = [] if emission is None else [str(r.message)[:500] for r in emission.refusals[:5]]
        print(json.dumps(dict(summary, emitted=False, refusals=refusals or ["no rust text for the target"])),
              file=sys.stderr)
        return 1
    plan = dict(getattr(emission, "function_plan", None) or {})
    print(json.dumps(dict(summary, emitted=True, symbol=emission.symbol,
                          instruction_coverage=plan.get("instruction_coverage"))), file=sys.stderr)
    if args.out:
        args.out.write_text(emission.text, encoding="utf-8")
    else:
        sys.stdout.write(emission.text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
