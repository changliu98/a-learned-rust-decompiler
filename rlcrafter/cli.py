"""Command-line entry point: a stripped ELF in, Rust out, level by level.

A plain run (``python -m rlcrafter.cli <elf> --rules <dir> -o out.rs``)
evaluates the rule tree once over the reader's facts, solves, runs every
level's emitter that holds rows (DESIGN.md 7.8), prints the per-level report
-- emitted or refused by name, and with ``--corpus-records`` also compiled,
the unit-test cases and readability -- and writes the highest level that
emitted.  With ``--llm-endpoint`` the same run is the round of one learning
worker.
"""

from __future__ import annotations

from .limits import get as get_limit

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import hashlib

from .pipeline.decompiler import Decompiler, RunResult
from .emit import LEVELS
from .engine import EngineError
from .reader.frontend import FrontendContext, FrontendError, FrontendResult
from .reader.loader import AssemblyFrontend
from .agent import LLMController, OpenAICompatibleProvider
from .oracle.records import CorpusRecordError
from .toolchain import ToolchainError
from .pipeline import phase
from .rulebase.repository import RepositoryError, RuleRepository
from .input_kind import STEP_DIRECTORY


def _load_input(frontend, source: Path, context: FrontendContext):
    """Load one function; retired combined manifests cannot enter the pipeline."""

    from .reader.batch import is_manifest
    if is_manifest(source):
        raise FrontendError("standalone combined batches are retired; prepare independent function inputs")
    return frontend.load(source, context)


def _json_object_env(name: str) -> dict | None:
    """Read one environment variable that carries a JSON object, or nothing."""

    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise EngineError(f"{name} is not valid JSON: {error}") from error
    if not isinstance(value, dict):
        raise EngineError(f"{name} must be a JSON object")
    return value


def _llm_api_key(endpoint: str) -> str:
    """The key for this endpoint, preferring the one rlcrafter names for itself."""

    key = os.environ.get("RLCRAFTER_LLM_API_KEY", "")
    if key:
        return key
    if "openrouter.ai" in (endpoint or ""):
        return os.environ.get("OPENROUTER_API_KEY", "")
    return ""


def _draw_training_batch(train: Path, *, functions: tuple[str, ...], batch_functions: int, seed: int,
                         learning: bool = False, training=None):
    """One round's input from the frozen training set (rlcrafter/reader/training.py).

    The round presents source functions at every selected optimization level.
    Each label has one sole-function input and one independent program.
    ``functions`` names exact ``<function>_<level>`` labels instead of a draw.
    """

    from .reader.training import TrainingSet, describe_read

    training = TrainingSet.load(train) if training is None else training
    module = training.select(functions) if functions else training.draw(functions=batch_functions, seed=seed)
    draw = module.draw
    if learning and draw.get('kind') != 'batch_episode':
        raise EngineError('learning requires a complete cumulative batch from the fixed shuffle at O0-O3; '
                          'serial functions, random draws and other older learning styles are deprecated')
    if draw.get('presentation_unit') == 'cohort':
        cohort = draw['cohort']
        return FrontendResult(module, messages=(
            f"rlcrafter: complete cohort: {cohort['cohort']}, {len(cohort['programs'])} programs and "
            f"{len(draw['binaries'])} prepared target/optimization associations, presented together; "
            f"{len(module.inputs)} function program(s), each {describe_read(module.input_read)}; facts of different functions are never merged",
        ))
    if draw.get('presentation_unit') == 'program':
        program = draw['program']
        return FrontendResult(module, messages=(
            f"rlcrafter: complete program: {program['program']}, {len(draw['binaries'])} prepared target/optimization associations "
            f"across {', '.join(v['level'] for v in program['variants'])}, presented together; "
            f"{len(module.inputs)} function program(s), each {describe_read(module.input_read)}; facts of different functions are never merged",
        ))
    if draw.get('presentation_unit') == 'binary':
        return FrontendResult(module, messages=(
            f"rlcrafter: complete binary: {len(draw['binaries'])} prepared targets from "
            f"{draw['binary']['module']} ({draw['binary']['level']}), presented together; "
            f"each function is one program, {describe_read(module.input_read)}",
        ))
    return FrontendResult(module, messages=(
        f"rlcrafter: {draw['kind'].replace('_', ' ')}: {len(draw['functions'])} of {draw['population_functions']} "
        f"TRAIN function(s), {len(draw['binaries'])} labels over {len(module.inputs)} function input(s), each {describe_read(module.input_read)} "
        f"(seed {draw.get('seed', 'n/a')}, {draw['training_set']})",
    ))


def _track_seed(track: str | None) -> int:
    """A stable per-worker offset so two workers do not learn the same sample."""

    if not track:
        return 0
    return int.from_bytes(hashlib.blake2b(track.encode("utf-8"), digest_size=4).digest(), "big")


def _pool_check_corpus(repository: Path | None, track: str | None) -> Path | None:
    """The existing pool manifest also supplies checks for an older launcher."""

    if repository is None or not track:
        return None
    manifest = repository.resolve().parent / "pool.manifest"
    if not manifest.is_file():
        return None
    for line in manifest.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[0] == track:
            path = Path(fields[3])
            return path.resolve() if path.suffix == ".json" else None
    return None


def _corpus_records(explicit: Path | None, corpus: Path | None) -> Path | None:
    """The test-records directory: given, or named by the TRAIN corpus's ``tests.directory``."""

    if explicit is not None:
        if not explicit.is_dir():
            raise EngineError(f"--corpus-records {explicit} is not a directory of test records")
        return explicit.resolve()
    if corpus is None:
        return None
    try:
        document = json.loads(Path(corpus).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EngineError(f"cannot read the TRAIN corpus {corpus}: {error}") from error
    tests = document.get("tests") if isinstance(document, dict) else None
    directory = tests.get("directory") if isinstance(tests, dict) else None
    if not isinstance(directory, str) or not directory:
        return None
    path = Path(directory)
    if not path.is_absolute():
        path = Path(corpus).resolve().parent / path
    return path.resolve() if path.is_dir() else None


def _datalog_backend(name: str):
    """Resolve the one CLI backend choice to its direct stage constructor."""

    if name == "evaluator":
        from .engine.evaluator import Evaluator

        return Evaluator
    if name == "flowlog-interp":
        from .engine.flowlog_interp_backend import FlowLogInterpBackend

        return FlowLogInterpBackend
    if name in ("flowlog", "pydbsp", "slog"):
        # Removed with their adapters 2026-08-28, so the name gets a specific
        # answer rather than reading as a typo.
        raise EngineError(
            f"Datalog backend {name!r} was removed with its adapter; "
            "use 'evaluator' or 'flowlog-interp'"
        )
    raise EngineError(
        f"unknown Datalog backend {name!r}; expected 'evaluator' or "
        "'flowlog-interp'"
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rlcrafter",
        description=(
            "decompile one function of a stripped x86-64 ELF to Rust with the learned pipeline: the "
            "rust_emit_* rows are assembled into the function's Rust, and with --corpus-records it is "
            "compiled by the pinned rustc, run on the function's tests and scored for readability; or "
            "load the reader's facts"
        ),
    )
    parser.add_argument(
        "source", type=Path, nargs="?",
        help="one input: a stripped ELF (strip --strip-all), its Capstone fact cache, or a standalone "
        "batch manifest; omitted when --train draws the round's binaries",
    )
    parser.add_argument(
        "--train",
        type=Path,
        metavar="TRAIN_JSON",
        help="the frozen TRAIN set (one row per binary: function, level, fact file, hash; "
        "datasets/prepare_rust_corpus.py batch writes it as train.json) a learning round draws its "
        "input from at run time: --batch-functions source functions at random, every optimization "
        "level of each, each binary loaded alone from its own fact file as its own program and Rust "
        "unit; with --function the named <function>_<level> binaries are loaded instead of a draw. "
        "Nothing is batched on disk. Exclusive with a positional source",
    )
    parser.add_argument(
        "--batch-functions",
        type=int,
        default=get_limit("learning.batch_functions"),
        metavar="N",
        help="source functions one --train draw takes, every level of each (default: "
        "learning.batch_functions in rlcrafter/limits.yaml, %(default)s)",
    )
    parser.add_argument(
        "--facts-only", action="store_true",
        help="export validated frontend facts and columns as JSON, without Datalog, emission or an oracle",
    )
    parser.add_argument("--entry", type=lambda text: int(text, 0), metavar="ADDRESS",
                        help="the one function to decompile, by entry address (hex or decimal); input contains its body, "
                             "call-target addresses and readable data, without callee bodies. Prepared function caches and "
                             "--train carry their own entries. Required for a raw ELF input")
    parser.add_argument('--end', type=lambda text: int(text, 0), metavar='ADDRESS',
                        help='exclusive function end for demand binary input; prepared training carries its bounds')
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="write the highest level that emitted here (stdout when omitted)",
    )
    parser.add_argument(
        "--function",
        action="append",
        default=[],
        metavar="NAME",
        help="decompile only this function (a binary sample of the input); repeat to select several",
    )
    parser.add_argument('--optimization-evidence', type=Path, metavar='DIR',
                        help='save complete optimizer inputs, receipts and syntax-query artifacts in DIR; '
                             'emissions carry compact transcript references')
    parser.add_argument(
        "--rules",
        type=Path,
        help="load another directory of .dl files and interfaces/*.yaml substep declarations",
    )
    parser.add_argument(
        "--corpus-records",
        type=Path,
        default=(Path(os.environ["RLCRAFTER_CORPUS_RECORDS"]) if os.environ.get("RLCRAFTER_CORPUS_RECORDS") else None),
        metavar="DIR",
        help=(
            "the corpus's private test records, <masked id>.json each (datasets/rust/<dataset>/tests): "
            "the signature, unit tests, build flags, entry address and source of every function. "
            "With it the emitted Rust is compiled, run on the function's tests and scored for "
            "readability against the record's source. A function is the "
            "variant <masked id>_o<N>, or a bare id read from .../o<N>/<id>.elf "
            "(RLCRAFTER_CORPUS_RECORDS; default: the --check-corpus tests.directory)"
        ),
    )
    parser.add_argument(
        "--check-corpus",
        type=Path,
        help="published TRAIN corpus JSON from which check draws a fresh random "
        "batch of the visible draw's size; only objects[].learn is eligible",
    )
    parser.add_argument(
        "--function-seed",
        type=int,
        default=0,
        metavar="N",
        help="seed of the round's draw from the training set; the worker passes its round number "
        "(default: 0)",
    )
    parser.add_argument(
        "--rotate-every-turns",
        type=int,
        default=get_limit("learning.rotate_turns"),
        metavar="N",
        help="close the current draw every N main LLM responses summed across "
        "the shared rule repository (default: %(default)s; 0 disables)",
    )
    parser.add_argument(
        "--rotate-every-edits",
        type=int,
        default=get_limit("learning.rotate_edits"),
        metavar="N",
        help="close the current draw every N operations staged into the shared "
        "rule base by any worker (RULES.log lines); exclusive with "
        "--rotate-every-turns (default: %(default)s; 0 disables)",
    )
    parser.add_argument(
        "--rotation-epoch",
        type=int,
        default=None,
        metavar="N",
        help="epoch used to select this draw, passed by the pool launcher; "
        "defaults to the current shared count (turns or staged edits) divided "
        "by the rotation interval",
    )
    parser.add_argument(
        "--datalog-backend",
        choices=("evaluator", "flowlog-interp"),
        default=os.environ.get("RLCRAFTER_DATALOG_BACKEND", "flowlog-interp"),
        help="stage evaluator: flowlog-interp, the external batch engine every "
        "learner and check round uses (the default), or evaluator, the Python "
        "reference",
    )
    parser.add_argument(
        "--knowledge",
        type=Path,
        help="also write all source and derived facts as JSON",
    )
    parser.add_argument(
        "--max-facts",
        type=int,
        default=get_limit("pipeline.max_facts"),
        metavar="N",
        help="optional fact ceiling for one run; 0 (default) has no cardinality "
        "ceiling. Time and memory budgets still apply.",
    )
    parser.add_argument(
        "--examples",
        choices=("draw", "one"),
        default=(os.environ.get("RLCRAFTER_EXAMPLE_MODE") or "draw").strip().lower(),
        help=(
            "how the learning input is presented (RLCRAFTER_EXAMPLE_MODE): 'draw' shows the "
            "round's function list at once; 'one' presents one function at a time. "
            "Function-context learning uses cumulative O0-O3 batches; check advances only when "
            "every label in the batch reaches its goal"
        ),
    )
    parser.add_argument(
        "--example-max-checks",
        type=int,
        default=get_limit("learning.batch_checks"),
        metavar="N",
        help=(
            "checks on one presented function after which check rotates to the next "
            "one without a pass; 0 means no limit, the function stays until it "
            "passes (RLCRAFTER_EXAMPLE_MAX_CHECKS)"
        ),
    )
    parser.add_argument(
        "--example-max-tool-calls",
        type=int,
        default=get_limit("learning.batch_tool_calls"),
        metavar="N",
        help=(
            "native tool calls per presented function before it closes unsolved; "
            "failed calls and reads count, the accepted tool batch finishes first, "
            "and no extra check runs; 0 disables this bound (RLCRAFTER_EXAMPLE_MAX_TOOL_CALLS)"
        ),
    )
    parser.add_argument(
        "--example-max-seconds",
        type=int,
        default=get_limit("learning.batch_seconds"),
        metavar="S",
        help=(
            "seconds one presented function may stay in hand; once they have run out "
            "it closes unsolved at the next turn boundary and the next one is "
            "presented; 0 means no time budget (RLCRAFTER_EXAMPLE_MAX_SECONDS)"
        ),
    )
    parser.add_argument(
        "--llm-endpoint",
        default=os.environ.get("RLCRAFTER_LLM_ENDPOINT"),
        metavar="URL",
        help="OpenAI-compatible /v1 base URL; enable learning on emission and oracle issues",
    )
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("RLCRAFTER_LLM_MODEL"),
        metavar="MODEL",
        help="tool-capable model name (or set RLCRAFTER_LLM_MODEL)",
    )
    parser.add_argument(
        "--llm-provider",
        default=os.environ.get("RLCRAFTER_LLM_PROVIDER", ""),
        metavar="NAME[,NAME]",
        help="for a router endpoint such as OpenRouter, the upstream providers "
        "that may serve this model, in preference order. Fallbacks outside the "
        "list are refused: an unpinned run can be served a different "
        "quantisation, context length and tool-call dialect from one turn to "
        "the next, which is variation a comparable learning run must not have",
    )
    parser.add_argument(
        "--llm-repo",
        type=Path,
        metavar="DIR",
        help="shared staged rule base for the worker pool (default with "
        "--llm-endpoint: .rlcrafter/rules)",
    )
    parser.add_argument(
        "--llm-team", type=Path, metavar="FILE",
        help="managed shared-process team roster; one main and directly publishing helpers",
    )
    parser.add_argument(
        "--llm-track",
        default=os.environ.get("RLCRAFTER_LLM_TRACK"),
        metavar="NAME",
        help="this worker's track in the pool: it names the session to restart "
        "from and takes an exclusive hold so two workers cannot share one track. "
        "Rules are not per-track; every worker stages into the one shared base",
    )
    parser.add_argument(
        "--llm-turns",
        type=int,
        default=get_limit("learning.model_turns"),
        metavar="N",
        help="maximum model turns for one triggered repair (default: %(default)s; 0 is unlimited)",
    )
    parser.add_argument(
        "--llm-stop-tests", type=int, default=0, metavar="N",
        help="stop learning after a fresh check of the fixed loaded TRAIN input reports "
             "N distinct functions passing every mapped test on emitted Rust on the current published "
             "base; 0 disables this target. Requires test records and no corpus rotation",
    )
    parser.add_argument(
        "--llm-timeout",
        type=int,
        default=get_limit("llm.socket_seconds"),
        metavar="SECONDS",
        help="socket silence timeout in seconds; 0 derives a bound from the drain window (default: %(default)s)",
    )
    parser.add_argument(
        "--llm-drain-wait",
        type=int,
        default=get_limit("llm.drain_seconds"),
        metavar="SECONDS",
        help="how long to wait out an endpoint that refuses a request with a "
        "transient status before giving up, 0 to disable (default: %(default)s). A "
        "local run has a router that absorbs this; a hosted endpoint has "
        "nothing in front of it, and a refusal that ends the session throws "
        "away the accumulated context",
    )
    parser.add_argument(
        "--readability-threshold",
        type=float,
        default=get_limit("learning.readability_threshold"),
        metavar="SCORE",
        help="inert since DESIGN 18 and kept for old command lines: readability is "
        "Oxidizer-eval's metrics per level beside the Source row, reported and never a "
        "condition; acceptance is emit, compile, tests (default: %(default)s, "
        "learning.readability_threshold)",
    )
    parser.add_argument(
        "--llm-substep",
        default=os.environ.get("RLCRAFTER_LLM_SUBSTEP", ""),
        metavar="NAME",
        help="the substep this worker is assigned, or 'all' for a single worker. "
        "Six workers left to choose for themselves either all chose the same one "
        "or spent their turns deliberating instead of editing, so the division "
        "of labour is decided here and simply told to the model",
    )
    parser.add_argument(
        "--llm-context",
        type=int,
        default=get_limit("llm.context_tokens"),
        metavar="TOKENS",
        help="the served context window, so compaction can fire at the configured fraction of it. "
        "Left unset, the window is read from the endpoint's /v1/models, and a "
        "server that publishes no length leaves it zero, which disables "
        "compaction and lets a session grow until the model degenerates",
    )
    return parser


def _check_interpreter() -> None:
    """Refuse an interpreter this run cannot use, naming the one it is on.

    3.12 is the floor.  The free-threaded build is what the per-function
    fan-out (``perfunction.py``) is sized for: under the GIL its threads take
    turns on one core (measured 2026-09-12: 65 functions, 325 s against
    104 s).  So a GIL interpreter is refused unless ``RLCRAFTER_ALLOW_GIL=1``
    says the slowdown is deliberate.
    """

    version = sys.version.split()[0]
    if sys.version_info < (3, 12):
        raise EngineError(
            f"Python {version} at {sys.executable} is below the 3.12 floor; "
            "use the toolchain image (toolchain/run.sh python ...)"
        )
    # Absent before 3.13, where the GIL is unconditional.
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    if gil and os.environ.get("RLCRAFTER_ALLOW_GIL", "").strip() != "1":
        raise EngineError(
            f"Python {version} at {sys.executable} runs with the GIL; the "
            "per-function fan-out needs the free-threaded build "
            "(python-freethreading, the toolchain image's) -- set "
            "RLCRAFTER_ALLOW_GIL=1 to run on this interpreter anyway"
        )


def _frontend_facts(args) -> int:
    """Load the actual frontend without constructing an emission pipeline."""
    from .engine import load_program_sources

    if args.corpus_records is not None or args.llm_endpoint or args.llm_repo is not None:
        raise EngineError("--facts-only does not start an oracle or a learning session")
    if args.check_corpus is not None:
        raise EngineError("--facts-only accepts explicit --function selections, not corpus sampling")
    if args.rules is not None or args.knowledge is not None:
        raise EngineError("--facts-only reads no rules; write the source-fact JSON with -o")
    source = args.source.resolve()
    if args.output is not None and args.output.resolve() == source:
        raise EngineError("fact output must not overwrite the assembly input")
    loaded = _load_input(AssemblyFrontend(), source, FrontendContext(
        program=load_program_sources({}, rule_directory=STEP_DIRECTORY),
        options={"functions": tuple(args.function), "entry": args.entry, 'end': args.end},
    ))
    payload = loaded.llvm.snapshot()
    text = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    for message in loaded.messages:
        print(message, file=sys.stderr)
    return 0


def level_report_lines(result: RunResult) -> list[str]:
    """The per-level report of one run, as text: emitted or refused, then what the oracle found."""

    from .agent.judge import RustVerdict, read_levels, _ResultRun
    from .agent.observation import case_line
    from .agent.reporting import _diagnostic_place, _not_passed

    verdict = result.oracle if isinstance(result.oracle, RustVerdict) else None
    if verdict is not None:
        readings = list(verdict.functions.values())
        threshold = verdict.threshold
    else:
        samples = tuple(result.binary_samples or ())
        name = samples[0] if len(samples) == 1 else (result.source_name or "input")
        readings = [read_levels(name, _ResultRun(name, result))]
        threshold = 0.0
    lines: list[str] = []
    for reading in readings:
        head = f"function {reading.function}"
        facts = []
        if reading.record:
            facts.append(f"record {reading.record} at {reading.variant_level}")
        if reading.target is not None:
            symbol = next((item.symbol for item in reading.levels.values() if item.symbol), "")
            facts.append(f"target {symbol or reading.target}")
        if facts:
            head += " (" + "; ".join(facts) + ")"
        lines.append(head)
        if reading.note:
            lines.append(f"  note: {reading.note}")
        for level in LEVELS:
            item = reading.reading(level)
            if item.state == "no_rows":
                lines.append(f"  {level}: no rows")
                continue
            if item.state == "refused":
                lines.append(f"  {level}: refused ({len(item.refusals)} refusal(s))")
                lines.extend(f"    - {message}" for message in item.refusals)
                continue
            parts = [f"emitted {item.symbol} ({item.language}, {len(item.text.splitlines())} lines)"]
            oracle = item.oracle
            if oracle is not None:
                parts.append("compiled" if oracle.compiled else f"not compiled ({oracle.verdict})")
                if oracle.errors:
                    parts.append(f"{len(oracle.errors)} error(s)")
                if oracle.warnings:
                    parts.append(f"{len(oracle.warnings)} warning(s)")
                summary = oracle.summary
                mapped = oracle.test_evidence.get('mapped_tests')
                if mapped is not None:
                    parts.append(f"target tests {mapped['passed']}/{mapped['cases']} passed")
                parts.append(f"{'crate ' if mapped is not None else ''}tests "
                             f"{summary.get('passed', 0)}/{summary.get('cases', 0)} passed; "
                             f"test status {oracle.test_status}")
            elif item.not_judged:
                parts.append(f"not judged: {item.not_judged}")
            if item.readability is not None:
                graded = item.readability
                parts.append("readability (Oxidizer-eval, value/source): " + ", ".join(
                    f"{name} {graded.values[name]:g}/{graded.source.get(name, float('nan')):g}"
                    for name in graded.values))
            elif item.not_scored and oracle is not None:
                parts.append("readability: none (" + item.not_scored.split(";")[0] + ")")
            if item.rust_reading is not None and item.rust_reading.values:
                from .oracle.rust_reading import line as rust_line

                parts.append("rust reading (value/source): " + rust_line(item.rust_reading))
            lines.append(f"  {level}: " + "; ".join(parts))
            if oracle is not None:
                for diagnostic in oracle.errors:
                    lines.append(f"    error {_diagnostic_place(diagnostic)}: {diagnostic.message}")
                for diagnostic in oracle.warnings:
                    lines.append(f"    warning {_diagnostic_place(diagnostic)}: {diagnostic.message}")
                if oracle.verdict in ("failed", "unfinished"):
                    # A text that did not compile ran no case; its error says why once.
                    problems, not_run_reason = _not_passed(oracle)
                    lines.extend("    " + case_line(case) for case in problems)
                    if not_run_reason:
                        lines.append(f"    {oracle.summary.get('not_run', 0)} case(s) not run: {not_run_reason}")
                if oracle.verdict == "refused":
                    lines.append(f"    refused ({oracle.cause}): {oracle.reason}")
        if verdict is not None and reading.judged:
            top = reading.highest_passed(threshold)
            lines.append(f"  highest level passed: {top or 'none'}; gate level rust "
                         + ("passed" if reading.reading('rust').passed(threshold) else "not passed"))
    return lines


def _highest_text(result: RunResult) -> tuple[str, str]:
    """(level, text) of the highest level that emitted, one block per target."""

    for level in reversed(LEVELS):
        emitted = [item for item in result.levels.get(level, ()) if item.emitted]
        if emitted:
            return level, "\n".join(item.text.rstrip("\n") for item in emitted) + "\n"
    return "", ""


def main(argv: list[str] | None = None, *, runtime=None) -> int:
    args = _parser().parse_args(argv)
    temporary: tempfile.TemporaryDirectory[str] | None = None
    llm = None
    training = None
    cached_before = 0
    try:
        if args.examples not in ('draw', 'one'):
            raise EngineError('RLCRAFTER_EXAMPLE_MODE must be draw or one')
        if args.llm_endpoint:
            from .training_isolation import require_learning_boundary
            require_learning_boundary()
        _check_interpreter()
        # The supervisor's round asks to be the kernel's preferred out-of-memory
        # victim (RLCRAFTER_OOM_SCORE_ADJ; DESIGN 20.37); children inherit it.
        from .pipeline.memory import prefer_victim
        prefer_victim()
        if args.facts_only:
            return _frontend_facts(args)
        if (args.source is None) == (args.train is None):
            raise EngineError(
                "give one input: a binary (or its fact cache) as the positional argument, "
                "or --train <train.json> to draw this round's binaries from the frozen training set"
            )
        if args.llm_endpoint and (args.train is None or args.examples != 'one'):
            raise EngineError('learning requires --train with --examples one for a cumulative batch episode; '
                              'older learning styles are deprecated')
        if args.train is not None:
            if args.batch_functions < 1:
                raise EngineError("--batch-functions must be positive")
            if args.knowledge is not None:
                raise EngineError("--knowledge writes one program's facts; a --train round is one program per binary")
        if (args.rotate_every_turns < 0 or args.rotate_every_edits < 0
                or (args.rotation_epoch is not None and args.rotation_epoch < 0)):
            raise EngineError("rotation interval and epoch must be non-negative")
        if args.rotate_every_turns and args.rotate_every_edits:
            raise EngineError("choose one rotation basis: --rotate-every-turns or --rotate-every-edits")
        if (args.rotate_every_turns or args.rotate_every_edits) and not args.llm_endpoint:
            raise EngineError("--rotate-every-turns and --rotate-every-edits require --llm-endpoint")
        if args.llm_stop_tests < 0:
            raise EngineError("--llm-stop-tests must be non-negative")
        if not 0.0 <= args.readability_threshold <= 1.0:
            raise EngineError("--readability-threshold is an acceptance score between 0 and 1")
        os.environ["RLCRAFTER_READABILITY_THRESHOLD"] = repr(float(args.readability_threshold))
        backend = _datalog_backend(args.datalog_backend)
        # Every start says how much it runs at once, before the long setup
        # (Chang, 2026-10-18: "change the start script to output parallel config").
        from .limits import describe_parallel, parallel_config
        parallel = parallel_config()
        print("rlcrafter: parallel config: " + describe_parallel(parallel), file=sys.stderr, flush=True)
        phase.note("parallel_config", **parallel)
        if (args.llm_team is not None and args.train is not None and args.llm_endpoint
                and get_limit("learning.evaluation_process")):
            # DESIGN 20.107: a shared team's function programs and oracle readings run
            # in one evaluator process, started now so its load overlaps this one's.
            from .workspace import evaluator as evaluator_process
            team_runtime = json.loads(args.llm_team.read_text())
            evaluator = evaluator_process.attached()
            if evaluator is None:
                evaluator = evaluator_process.EvaluatorClient(
                    sys.argv[1:] if argv is None else list(argv),
                    budget=evaluator_process.budget_of(team_runtime)).start()
                evaluator_process.attach(evaluator)
                phase.note("evaluator_started", pid=evaluator.current.process.pid,
                           stale_scratch_removed=evaluator.swept)
            else:
                phase.note("evaluator_reused", pid=evaluator.current.process.pid)
        rule_directory = args.rules or STEP_DIRECTORY
        # A frozen training set is also check's population (rlcrafter/agent/inputs.py
        # draws from it the way the round did).
        check_corpus = args.check_corpus or args.train or _pool_check_corpus(args.llm_repo, args.llm_track)
        records = _corpus_records(args.corpus_records, check_corpus)
        if args.llm_endpoint and records is None:
            raise EngineError(
                "learning judges every level against the corpus's test records: pass "
                "--corpus-records DIR (or a --check-corpus whose tests.directory names them)"
            )
        if args.llm_stop_tests and (not args.llm_endpoint or records is None):
            raise EngineError("--llm-stop-tests requires --llm-endpoint and test records")
        oracle = None
        if records is not None:
            from .agent.judge import RustJudge

            oracle = (runtime.oracle(records, args.llm_track or 'cli') if runtime is not None else
                      RustJudge(records, track=args.llm_track or "cli"))
            from .workspace import evaluator as evaluator_process
            if evaluator_process.attached() is not None:
                # The oracle's readings run in the evaluator; publishing findings stays here.
                oracle = evaluator_process.RemoteJudge(oracle, evaluator_process.attached())
        repository = None
        program = None
        if args.llm_repo is not None or args.llm_endpoint:
            repository_factory = runtime.repository if runtime is not None else RuleRepository
            repository = repository_factory(
                args.llm_repo or Path(".rlcrafter/rules"),
                rule_directory,
                track=args.llm_track,
            )
            if args.datalog_backend == "flowlog-interp":
                # Publication asks the evaluating engine first (DESIGN 20.28).
                from .engine.publication_check import check as engine_check

                repository.publication_check = engine_check
            if args.llm_endpoint:
                # One track is one worker. Taking the hold here fails a
                # misconfigured second worker immediately, rather than letting it
                # resume another worker's live session.
                repository.hold_track()
            program = repository.effective_program()
        rotation_epoch = 0
        rotation_interval = args.rotate_every_turns or args.rotate_every_edits
        rotation_basis = "edits" if args.rotate_every_edits else "turns"
        if args.llm_endpoint:
            if not args.llm_model:
                raise EngineError("--llm-model or RLCRAFTER_LLM_MODEL is required")
            assert repository is not None
            if rotation_interval:
                if args.rotation_epoch is not None:
                    rotation_epoch = args.rotation_epoch
                else:
                    total = (repository.sequence() if rotation_basis == "edits"
                             else repository.pool_turns())
                    rotation_epoch = total // rotation_interval
            provider = OpenAICompatibleProvider(
                args.llm_endpoint,
                args.llm_model,
                api_key=_llm_api_key(args.llm_endpoint),
                timeout=args.llm_timeout,
                drain_wait=args.llm_drain_wait,
                context_window=args.llm_context,
                stream_output=sys.stderr,
                headers=_json_object_env("RLCRAFTER_LLM_HEADERS"),
                extra_body=_json_object_env("RLCRAFTER_LLM_BODY"),
                providers=args.llm_provider,
            )
            if provider.providers:
                print(
                    "rlcrafter: routing to "
                    + ", ".join(provider.providers)
                    + " only",
                    file=sys.stderr,
                )
            controller_options = dict(
                max_turns=args.llm_turns,
                rotation_interval=rotation_interval,
                rotation_epoch=rotation_epoch,
                rotation_basis=rotation_basis,
                check_corpus=check_corpus,
                stop_after_tests=args.llm_stop_tests,
                r2i_threshold=args.readability_threshold,
                examples_one_by_one=args.examples == "one",
                example_max_checks=args.example_max_checks,
                example_max_seconds=args.example_max_seconds,
                example_max_tool_calls=args.example_max_tool_calls,
            )
            llm = LLMController(provider, repository, substep=args.llm_substep, **controller_options)
            if args.llm_team is not None:
                from .agent.team import SharedTeamController
                team = json.loads(args.llm_team.read_text())
                members = team.get('members', [])
                # A team of one (rulebase3, DESIGN 20.120: one end-to-end learner) runs its main
                # alone: the team runtime, its STOP paths and the evaluator process still apply.
                if (team.get('version') != 1 or not members
                        or len({m.get('track') for m in members}) != len(members)
                        or sum(m.get('role') == 'main' for m in members) != 1
                        or any(m.get('role') not in ('main', 'helper') for m in members)):
                    raise EngineError('shared team needs unique tracks and exactly one main')
                main_member = next(m for m in members if m['role'] == 'main')
                if main_member['track'] != repository.track or main_member['endpoint'] != args.llm_endpoint:
                    raise EngineError('shared team main identity differs from this native worker')
                helpers = []
                for member in members:
                    if member['role'] == 'main':
                        continue
                    helper_repository = repository_factory(repository.directory, rule_directory, track=member['track'])
                    helper_repository.publication_check = repository.publication_check
                    helper_repository.hold_track()
                    helper_provider = OpenAICompatibleProvider(
                        member['endpoint'], member['model'],
                        api_key=_llm_api_key(member['endpoint']), timeout=args.llm_timeout,
                        drain_wait=args.llm_drain_wait, context_window=args.llm_context,
                        stream_output=sys.stderr, headers=_json_object_env('RLCRAFTER_LLM_HEADERS'),
                        extra_body=_json_object_env('RLCRAFTER_LLM_BODY'), providers=args.llm_provider,
                    )
                    helpers.append(LLMController(helper_provider, helper_repository,
                                   substep=member['substeps'], **controller_options))
                llm = SharedTeamController(llm, helpers, runtime=runtime,
                    roles={m['track']: m['role'] for m in members},
                    assignments={m['track']: m['levels'] for m in members} if all('levels' in m for m in members) else None,
                    stop_paths=team.get('stop_paths'), deadline_epoch=team.get('deadline_epoch'),
                    feedback_required=team.get('feedback_required', False),
                    layout=({'lanes': team['lanes'], 'rules': team.get('lane_rules', [])} if team.get('lanes') else None),
                    cohort_checks=team.get('cohort_checks', False),
                    # Beside the team runtime: the pool for a shared process, the track's own state for
                    # a track that is its own native process (DESIGN 20.128).
                    status_path=args.llm_team.parent / 'TEAM_STATUS.json')
                from .workspace import evaluator as evaluator_process
                if evaluator_process.attached() is not None:
                    # An evaluator that cannot continue ends the team as a member's failure does.
                    evaluator_process.attached().set_on_fatal(
                        lambda reason, team=llm: team.fail_external('evaluator', reason))
        elif args.llm_team is not None:
            raise EngineError('--llm-team requires --llm-endpoint')
        decompiler = Decompiler(
            rule_directory,
            backend=backend,
            max_facts=args.max_facts,
            oracle=oracle,
            llm=llm,
            program=program,
            evaluation_mode='partitioned' if get_limit('learning.workspace') else 'combined',
            optimization_evidence=args.optimization_evidence,
        )
        if args.train is not None:
            # One learning round's input, drawn from the frozen training set now
            # (rlcrafter/reader/training.py): each binary its own module, program
            # and Rust unit.  The seed is the worker's track and round, so a
            # restarted round presents the same binaries and the next round
            # draws others.
            source = args.train.resolve()
            phase.note("loading", source=source.name)
            if runtime is not None:
                training = runtime.training(source)
                cached_before = training.cached_inputs
            loaded = _draw_training_batch(
                source,
                functions=tuple(args.function),
                batch_functions=args.batch_functions,
                seed=_track_seed(args.llm_track) + args.function_seed * 2_654_435_761,
                learning=bool(args.llm_endpoint),
                training=training,
            )
        else:
            source = args.source.resolve()
            # The round's first silence: a large binary takes a while to load,
            # before any turn is journalled anywhere.
            phase.note("loading", source=source.name)
            loaded = _load_input(
                AssemblyFrontend(),
                source,
                FrontendContext(
                    program=decompiler.program,
                    options={"functions": tuple(args.function), "entry": args.entry, 'end': args.end},
                    backend=backend,
                ),
            )
        for message in loaded.messages:
            print(message, file=sys.stderr)
        phase.note("loading_done", inputs=len(getattr(loaded.llvm, 'inputs', (loaded.llvm,))),
                   resident_runtime=runtime is not None,
                   previously_loaded_inputs=cached_before,
                   new_inputs_loaded=training.cached_inputs - cached_before if training is not None else None)
        result = decompiler.run(loaded.llvm)
    except (
        EngineError,
        FrontendError,
        CorpusRecordError,
        RepositoryError,
        ToolchainError,
        OSError,
        ValueError,
    ) as error:
        print(f"rlcrafter: {error}", file=sys.stderr)
        if getattr(error, 'requires_process_exit', False):
            # A failed team must not leave a daemon controller publishing while
            # the CLI returns to its supervisor. Checkpoints precede model waits.
            sys.stderr.flush()
            sys.stdout.flush()
            os._exit(1)
        levels = getattr(error, "levels", None)
        if levels:
            # A run in which no level emitted still says, level by level, why.
            for level in LEVELS:
                for emission in levels.get(level, ()):
                    print(f"  {level}: refused ({len(emission.refusals)} refusal(s))", file=sys.stderr)
                    for refusal in emission.refusals:
                        print(f"    - {refusal.message}", file=sys.stderr)
        return 1
    finally:
        if temporary is not None:
            temporary.cleanup()
        from .workspace import evaluator as evaluator_process
        if runtime is None and evaluator_process.attached() is not None:
            evaluator_process.attached().close("the native round ended")
            evaluator_process.attach(None)

    if llm is not None:
        if result is None:
            # A cumulative batch may close unsolved on its clock without ever
            # producing Rust. Its controller journal records the rotation; do
            # not turn it into a failed worker or manufacture an output file.
            print("learning batch closed without an emitted candidate", file=sys.stderr)
        elif args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(result.c_source, encoding="utf-8")
        if llm.stop_result and llm.stop_result.get("met"):
            print("early stop: " + json.dumps(llm.stop_result, sort_keys=True), file=sys.stderr)
            return 0
        if args.llm_stop_tests:
            print("early-stop test target was not reached", file=sys.stderr)
            return 1
        return 0

    level, text = _highest_text(result)
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    if args.knowledge is not None:
        args.knowledge.parent.mkdir(parents=True, exist_ok=True)
        args.knowledge.write_text(result.knowledge.to_json(), encoding="utf-8")
    report = level_report_lines(result)
    print("per-level report:", file=sys.stderr)
    for line in report:
        print(line, file=sys.stderr)
    where = f"wrote {args.output}" if args.output is not None else "wrote stdout"
    print(
        f"{where}: the {level} level, from {result.knowledge.fact_count} facts in "
        f"{result.iterations} Datalog passes",
        file=sys.stderr,
    )
    verdict = result.oracle
    if verdict is None:
        return 0
    judged = [reading for reading in verdict.functions.values() if reading.judged]
    if not judged:
        return 1
    for reading in judged:
        top = reading.highest_emitted()
        if top is None or not reading.reading(top).passed(verdict.threshold):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
