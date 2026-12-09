"""The native engine's own verdict on a rule base, before it is published (DESIGN 20.28).

On 2026-10-17 publication accepted rules that the flowlog-interp engine then
refused at evaluation -- a relation of arity 0, a negated atom of nothing but
constants -- and each refusal took every label of the cohort with it until its
author noticed. The Python reference evaluator, which the learners' own checks
ran on, accepts both.

Publication therefore asks the engine first. Each physical stage program,
assembled and grouped exactly as the evaluating engine groups it, goes through
the same translation evaluation uses, then through ``executing --check`` --
parse, validate, stratify and plan, with no facts and no evaluation. A refusal
names the stage and, where the engine names a line, the author's clause by its
own file and line. Trusted code only reports the engine's answer; it repairs
nothing.

``python -m rlcrafter.engine.publication_check DIR`` runs the same check on an
exported rule tree, so a learner can ask before publishing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

from .engine import EngineError, Program, assemble_pipeline
from ..kept import MISSING, Kept


def _reading_bound():
    from ..limits import get as get_limit

    return int(get_limit("pipeline.reading_cache_mib")) << 20


# Stage programs this engine binary has accepted, by their translated text (DESIGN 20.222).
# ``--check`` reads the program alone, so the same text under the same binary and environment
# is accepted again. A refusal is never kept: the engine is asked again and answers again.
_ACCEPTED = Kept(_reading_bound)


class PublicationCheck:
    """A native validator whose successful dry run can be reused exactly.

    The repository owns at most one prepared candidate. This identity covers
    the validation environment; its key also includes the complete base and
    edits. No failures, rule execution results or persistent receipts are cached.
    Arbitrary validation callbacks do not opt into this protocol.
    """

    def __init__(self, *, evaluation_mode='partitioned', binary=None, seconds=120.0):
        self.evaluation_mode = evaluation_mode
        self.binary = binary
        self.seconds = seconds

    def identity(self):
        from .flowlog_interp_backend import _DEFAULT_BINARY
        from ..limits import fingerprint

        executable = Path(self.binary) if self.binary else _DEFAULT_BINARY
        try:
            state = executable.stat()
        except OSError:
            # A translation-only check is not a reusable native validation.
            return None
        return (self.evaluation_mode, str(executable.resolve()),
                state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns,
                self.seconds, fingerprint(),
                tuple(sorted((key, value) for key, value in os.environ.items()
                             if key.startswith('RLCRAFTER_'))))

    def __call__(self, program):
        return check(program, evaluation_mode=self.evaluation_mode,
                     binary=self.binary, seconds=self.seconds)


def stage_programs(program: Program, evaluation_mode: str | None = None):
    """The programs the engine evaluates, grouped as ``Engine.evaluate`` groups them."""
    from ..steps import STEP_DIRECTORY, SubstepError, substeps_for
    from .scheduler import combine_stages

    mode = evaluation_mode or os.environ.get("RLCRAFTER_DATALOG_PLAN", "combined")
    try:
        substeps = substeps_for(program.rule_directory or STEP_DIRECTORY, sources=program.sources)
        pipeline = assemble_pipeline(program, substeps)
    except SubstepError as error:
        raise EngineError(str(error)) from error
    if mode in ("combined", "partitioned"):
        pipeline = combine_stages(pipeline, split_recovery=mode == "partitioned")
    from ..rulebase.datalog_reconstruction import step_program
    programs = []
    for stage in pipeline:
        if stage.substep and stage.substep.control == 'optimization':
            spec = stage.substep.spec
            if spec['language'] == 'datalog':
                try:
                    clauses = step_program(spec, name=stage.name, relation_arities=program.arities)
                except SubstepError as error:
                    raise EngineError(str(error)) from error
                programs.append(replace(stage, program=clauses))
        elif stage.program.rules:
            programs.append(stage)
    return programs


def _engine_check(binary: Path, translation, label: str, seconds: float) -> None:
    from .flowlog_interp_backend import _merged_output

    with tempfile.TemporaryDirectory(prefix="rlcrafter-publication-check-",
                                     dir=os.environ.get("RLCRAFTER_FLOWLOG_TMPDIR")) as work:
        path = Path(work) / "program.dl"
        path.write_text(translation.program_text)
        try:
            done = subprocess.run([str(binary), "--check", "-p", str(path), "--fat-mode"],
                                  capture_output=True, text=True, timeout=seconds, cwd=work,
                                  env={**os.environ, "TMPDIR": work})
        except subprocess.TimeoutExpired:
            raise EngineError(f"the native engine did not finish checking stage {label} "
                              f"within {seconds:g}s") from None
    if done.returncode == 0:
        return
    text = _merged_output(done.stdout, done.stderr).strip()
    reason = " ".join((text.split("validation error: ", 1)[-1] if "validation error: " in text else text).split())
    where = ""
    line = re.search(r"program\.dl:(\d+)", text)
    rule = translation.rule_sources.get(int(line.group(1))) if line else None
    if rule is not None:
        where = f" at {rule.source}:{rule.line}: {' '.join(rule.text.split())[:400]}"
    raise EngineError(f"the native engine refuses stage {label}{where}: {reason[-1500:] or 'no output'}")


def check(program: Program, *, evaluation_mode: str | None = None, binary: str | Path | None = None,
          seconds: float = 120.0) -> dict[str, object]:
    """Refuse, by name, a rule base the native engine would refuse; otherwise say what was checked.

    Without the engine binary only the translation runs, and the result says
    so (``engine: null``).
    """
    from .flowlog_interp_backend import _DEFAULT_BINARY, _Codec, _Translator

    started = time.monotonic()
    executable = Path(binary) if binary else _DEFAULT_BINARY
    present = executable.is_file()
    stamp = None
    if present:
        state = executable.stat()
        stamp = (str(executable.resolve()), state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns,
                 tuple(sorted((key, value) for key, value in os.environ.items() if key.startswith("RLCRAFTER_"))))

    def one(stage):
        label = stage.name or "(base)"
        try:
            translation = _Translator(stage.program, _Codec()).translate()
        except EngineError as error:
            raise EngineError(f"the native engine refuses stage {label}: {error}") from error
        if present and _ACCEPTED.get((stamp, translation.program_text)) is MISSING:
            _engine_check(executable, translation, label, seconds)
            _ACCEPTED.put((stamp, translation.program_text), True, len(translation.program_text))
        return label

    stages = stage_programs(program, evaluation_mode)
    from ..limits import get as get_limit
    workers = min(max(1, int(get_limit("concurrency.check_workers"))), len(stages))
    if workers < 2:
        checked = [one(stage) for stage in stages]
    else:
        # The stages are independent programs: each is translated and checked on its own
        # thread, and the answers are read in pipeline order, so the refusal raised is the
        # one a stage-by-stage check raises (DESIGN 20.222).
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rlcrafter-check")
        try:
            futures = [pool.submit(copy_context().run, one, stage) for stage in stages]
            checked = [future.result() for future in futures]
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    return dict(stages=checked, engine=str(executable) if present else None,
                seconds=round(time.monotonic() - started, 2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check a rule tree with the native engine, as publication does.")
    parser.add_argument("rules", type=Path, help="a rule tree, for example an exported workspace directory")
    parser.add_argument("--evaluation-mode", choices=("combined", "partitioned", "staged"), default="partitioned",
                        help="how stages are grouped; the workspace evaluates partitioned")
    args = parser.parse_args(argv)
    from .engine import load_program

    try:
        result = check(load_program(args.rules), evaluation_mode=args.evaluation_mode)
    except EngineError as error:
        print(json.dumps({"ok": False, "refused": str(error)}, indent=2))
        return 1
    print(json.dumps({"ok": True, **result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
