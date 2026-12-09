"""read_rust, try_emit, get_readability_score, try_oracle, check: one evaluation, judged in stages.

Every evaluation in this file goes through ``_evaluate`` and every emission it
produces is one ``Emission`` value, replaced whole.  Both were duplication
before: ``check``, ``try_emit`` and automatic correctness each ran their own pipeline
and each rebuilt the same eleven attributes of worker state by hand, five and
six copies of single lines of it.  A missed copy is not a cosmetic defect --
it is ``read_rust`` showing one program while ``try_oracle`` judges another, and
that exact failure has been repaired here four separate times.

The oracle likewise has one call site (``..judge``), because it had three and
each of them caught a different subset of what the harness can raise.

The output is emitted Rust (``try_emit``), compiled and run on the function's
native tests (``try_oracle``, ``check``), and measured for readability
(``get_readability_score``, ``check``). ``check`` reports these separately.
``clean`` describes correctness; episode rotation uses the function goal.
"""

from __future__ import annotations

from ...limits import get as get_limit, fingerprint as limits_fingerprint

import difflib
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import time
from dataclasses import replace
from typing import Mapping, Sequence
from ..emission import Emission, from_draw
from ..errors import LLMError, LLMIssue
from ..inputs import _module_functions, _source_digest
from ..paging import line_window as _line_window
from ..judge import (GATE_LEVEL, HIGHEST_RUST, READABLE_LEVELS, Judgement, coverage, judge, read_levels,
                     readability_unavailable)
from ..memo import _age_seconds
from ..reporting import (
    BLOCKING_KINDS, LEVELS_NOTE, WARNING_PRODUCER, _R2I_READING, _layout, _oracle_block, _error_issue,
    _oracle_report, _result_report, _result_snapshot, _spelled, level_issues, level_report,
    r2i_after_correctness, readings_for,
)
from ...pipeline import phase
from ...pipeline.decompiler import Decompiler
from ...emit import LEVELS
from ...engine import EngineError
from ...pipeline import perfunction
from ...engine.evaluator import PipelineTimeout
from ...pipeline.perfunction import first_line
from ...reader.facts import AssemblyModule
from ...input_kind import FUNCTION_RELATION


def _reuse_enabled() -> bool:
    """``RLCRAFTER_REUSE_MEASUREMENT=0`` measures every opening check again."""

    import os
    return (os.environ.get("RLCRAFTER_REUSE_MEASUREMENT") or "1").strip().lower() not in {"0", "false", "no", "off"}


def _label_refusal(error: object) -> bool:
    """Whether an ELF program label's error is its own refusal, not its program's failure.

    ``Decompiler.target_result`` names the label on the refusal it raises; a
    failure of the whole program (a timeout, an engine error, no target at
    all) names none and is shared by every label of the ELF.
    """

    return getattr(error, "label", None) is not None


def _out_of_memory(error: object) -> bool:
    """Whether a function program ended for memory (DESIGN 20.37): a memory limit or a kill."""

    from ..program_errors import out_of_memory
    return error is not None and out_of_memory(error)


def _timed_out(error: object) -> bool:
    """Whether a function program refused because its time budget ran out.

    The type is the answer; the string is the fallback for an error that
    crossed a process boundary and arrived as text (the daemon classifier can
    rebuild one), so the two engines and both paths give one verdict.
    """

    return isinstance(error, PipelineTimeout) or (
        "exceeded the pipeline budget" in str(error)
    )


_TOOLCHAIN_FINGERPRINT: str | None = None


def _toolchain_fingerprint() -> str:
    """Which rustc, LLVM wrappers and readability tool this node has, as one short string.

    Read once per process.  A node that cannot run one still gets a stable
    answer -- "absent" is as much a part of what produced a verdict as a
    version is, and it is exactly the case that must not be served to a peer
    whose toolchain is intact.
    """

    global _TOOLCHAIN_FINGERPRINT
    if _TOOLCHAIN_FINGERPRINT is None:
        from ...toolchain import llvm_tool, rustup_run

        parts: list[str] = []
        probes = (
            ("rustc", rustup_run("rustc", "--version")),
            ("clippy", rustup_run("clippy-driver", "--version")),
            ("llvm-as", (llvm_tool("llvm-as"), "--version")),
            ("clang", (llvm_tool("clang"), "--version")),
            ("cc", ("cc", "--version")),
        )
        for label, argv in probes:
            if not shutil.which(argv[0]):
                parts.append(f"{label}=absent")
                continue
            try:
                shown = subprocess.run(
                    argv, capture_output=True, text=True, timeout=get_limit("oracle.tool_probe_seconds")
                )
                first = (shown.stdout or shown.stderr or "").strip().splitlines()
                parts.append(f"{label}={first[0][:80] if first else 'silent'}")
            except (OSError, subprocess.SubprocessError):
                parts.append(f"{label}=unrunnable")
        parts.append(f"native={platform.system()}:{platform.machine()}:{platform.libc_ver()}")
        # And which trusted code: what it does with the same text is part of the answer.
        parts.append(f"oracle={_trusted_revision()}")
        _TOOLCHAIN_FINGERPRINT = "; ".join(parts)
    return _TOOLCHAIN_FINGERPRINT


def _trusted_revision() -> str:
    """A digest of the oracle, its harness and the readability instrument's source."""

    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for name in ("oracle/rust.py", "oracle/cargo.py", "oracle/harness.py", "oracle/readability.py", "oracle/oxidizer_eval.py", "oracle/cargo_readability.py", "oracle/records.py", "emit/ir_artifacts.py", "agent/judge.py"):
        try:
            digest.update((root / name).read_bytes())
        except OSError:
            digest.update(name.encode())
    return digest.hexdigest()[:16]


def _oracle_policy_fingerprint(oracle, offsets: Mapping[str, int] | None) -> str:
    """Every configured input, beyond module and text, that can change a verdict."""

    fingerprint = getattr(oracle, "fingerprint", None)
    payload = {
        "limits": limits_fingerprint("oracle", "tests", "concurrency", "learning"),
        "judge": str(fingerprint()) if callable(fingerprint) else type(oracle).__name__,
        # Offsets decide how the unit is cut into functions: identical text
        # with a different ownership map is a different query.
        "functions": sorted(
            (str(name), int(start)) for name, start in (offsets or {}).items()
        ),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _memoisable(verdict) -> bool:
    """Whether this verdict is stable enough to serve a peer.

    A refusal by the environment (a tool that could not run), a case that
    timed out, or a readability score the instrument could not take on this
    node would come back different on a quieter node; serving it states a
    measurement nobody made.  A text the instrument grades nowhere (a record
    with no ground truth) is a measurement: ``readability_unavailable``.
    """

    for reading in (getattr(verdict, "functions", None) or {}).values():
        for item in reading.levels.values():
            oracle = item.oracle
            if oracle is not None:
                if oracle.advisory or oracle.cause == "environment":
                    return False
                if oracle.summary.get("timed_out") or oracle.verdict == "unfinished":
                    return False
            if (item.level in READABLE_LEVELS and item.emitted and item.readability is None
                    and readability_unavailable(item.not_scored or "")):
                return False
    return True


def stage_warning_issues(draw) -> list:
    """Non-blocking stage diagnostics (a skipped optimization pass), once per program."""
    runs = getattr(draw, "emitted", None)
    if runs is None:
        runs = [run for run in getattr(draw, "runs", ()) or () if getattr(run, "result", None) is not None]
    issues, seen = [], set()
    for run in runs:
        program = getattr(run, "program", None)
        if program is not None and program in seen:
            continue
        seen.add(program)
        for message in getattr(getattr(run, "result", None), "warnings", ()) or ():
            issues.append(LLMIssue(WARNING_PRODUCER, "stage_warning", message,
                                   function=getattr(run, "function", None),
                                   function_id=getattr(run, "function_id", None)))
    return issues


class EvaluationTools:
    """read_rust, try_emit, get_readability_score, try_oracle, check: one evaluation, judged
    in stages."""

    # ------------------------------------------------------------- reading

    def read_observation(self, id: str, section: object = None, start: object = None,
                         count: object = None, start_char: object = None) -> dict[str, object]:
        """A stored result, read back whole or section by section; nothing re-run."""

        floor = int((getattr(self, "run_started", None) or {}).get("observations") or 0)
        suffix = str(id).removeprefix('obs-')
        earlier = str(id).startswith('obs-') and suffix.isdigit() and int(suffix) <= floor
        # Reject old identities before touching their potentially enormous files.
        with self.workspace_wait():
            record = None if earlier else self.observations.metadata(str(id))
        if record is None:
            recent = [identifier for identifier in self.observations.latest(20) if int(identifier.split("-")[1]) > floor]
            raise LLMError(
                (f"observation {id!r} belongs to an earlier run; a run reads only the observations it made"
                 if earlier else f"no stored observation {id!r} for this worker")
                + (f"; the most recent ids are {recent}" if recent else "; none is stored yet")
                + ". Every evaluation result and every result too large for the conversation is "
                "stored under the id its first line names."
            )
        sections = record.get("sections") or []
        # Leave room for envelope metadata in the final delivery limit. count=
        # never overrides this bound; historical single-line dumps page too.
        budget = max(1, min(self.read_budget, get_limit('feedback.page_chars')) - 2500)
        if section is None or str(section) == '@index':
            # The index itself may contain thousands of keys. Give it a
            # virtual, deterministic pageable section, not an unbounded list.
            keys = sections
            index_text = '\n'.join(json.dumps(item, ensure_ascii=False) for item in keys)
            summary_chars = sections[0]['characters'] if sections else 0
            if (section is not None or len(index_text) + summary_chars > budget
                    or start is not None or count is not None or start_char is not None):
                return {'id': record['id'], 'kind': record.get('kind'), 'section': '@index',
                        'note': 'Section index. Read section=<key> for evidence; the first section is the summary.',
                        **_line_window(index_text, start, count, record['id'], '@index', budget, start_char=start_char)}
            return {
                "id": record["id"], "kind": record.get("kind"),
                **({"staged_rules": record["staged_rules"]} if "staged_rules" in record else {}),
                "sections": keys,
                "note": "section= reads a bounded page; function/<name> holds one function's evidence.",
                "text": (self.observations.page(str(id), sections[0]['key'], budget=budget)['text']
                         if sections else ''),
            }
        key = str(section)
        chosen = next((item for item in sections if item["key"] == key), None)
        if chosen is None:
            matches = [item for item in sections if item["key"].startswith(key) or item["key"].endswith("/" + key)]
            if len(matches) == 1:
                chosen = matches[0]
            else:
                raise LLMError(
                    f"{record['id']} has no section {key!r}"
                    + (f"; it matches {len(matches)} sections" if matches else "")
                    + ". Read section='@index' for the complete section index."
                )
        with self.workspace_wait():
            page = self.observations.page(str(id), chosen['key'], start=start, count=count,
                                          start_char=start_char, budget=budget)
        return {"id": record["id"], "kind": record.get("kind"), "section": chosen["key"],
                "title": chosen["title"], **page}

    def read_feedback(self, function: str) -> dict[str, object]:
        """Everything the latest evaluation found about one function, whole: its per-level sections."""

        name = str(function).removeprefix("@")
        identifier = self.latest_evaluation.get(name)
        if identifier is not None:
            from ..observation import FUNCTION_SECTIONS
            with self.workspace_wait():
                record = self.observations.metadata(identifier)
            # The function's sections of the stored result, in the order they were rendered: the
            # episode renderer's families (emitted, coverage, plan, source, goal, refusals, errors,
            # tests, ...) keyed <family>/<label>, or the one function/<label> section of older renderers.
            from ..function_feedback import source_function
            # A batch result (DESIGN 20.140) keeps the original function and the goal once per source function.
            owner = source_function(name)
            about = [item for item in (record or {}).get("sections") or ()
                     if item["key"].partition("/")[0] in FUNCTION_SECTIONS
                     and (item["key"].partition("/")[2] == name
                          or (owner != name and item["key"].partition("/")[2] == owner
                              and item["key"].partition("/")[0] in ("source", "goal")))]
            if about:
                current = name in _module_functions(self.llvm)
                with self.workspace_wait():
                    page = self.observations.page(identifier, about[0]['key'],
                        budget=max(1, min(self.read_budget, get_limit('feedback.page_chars')) - 2500))
                return {
                    "function": name, "observation": identifier, "measured_by": record.get("kind"),
                    "sections": [item["key"] for item in about],
                    "section": about[0]['key'],
                    **({"staged_rules": record["staged_rules"]} if "staged_rules" in record else {}),
                    "note": (
                        f"The latest evaluation that covered {name}, exactly as its result was rendered "
                        f"(stored as {identifier}; nothing re-run): whether its Rust emitted or its refusals, "
                        "the instruction coverage and the plan, rustc's errors and warnings, the test cases "
                        "that did not pass, the goal and the source beside it, and the text. "
                        "The first section's page follows; read_observation(id=..., section=<key>) "
                        "reads each listed section, with its own continuation cursor."
                        + ("" if current else " This function is not part of the input in hand any more.")
                    ),
                    **page,
                }
        if name not in _module_functions(self.llvm):
            raise LLMError(
                f"{name!r} is not in the input in hand and no stored evaluation covers it; the input's "
                f"functions are {sorted(_module_functions(self.llvm))}"
            )
        text = self._tests_before_evaluation(name)
        return {
            "function": name, "evaluation": "unmeasured",
            "note": ("No evaluation has covered this function in this session yet: try_emit or check "
                     "emits its levels, and try_oracle or check compiles them and runs its unit tests."),
            "text": text,
        }

    def _tests_before_evaluation(self, name: str) -> str:
        """What a function's unit tests are, before anything has run: how many, and their names."""

        from ...oracle.records import CorpusRecordError
        from ...oracle.harness import test_module

        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        if not callable(variant):
            return "No test records are configured for this run, so no unit test is known for this function."
        try:
            record, level = variant(name, self.llvm.source_name)
        except CorpusRecordError as error:
            return f"Its unit tests are not available: {error}"
        try:
            _module, cases = test_module(record.tests)
        except ValueError as error:
            return (f"Its unit tests cannot be listed case by case: {error}. read_source(function="
                    f"{name!r}) returns the record's test module as it is.")
        return (
            f"Its unit tests at {level}, not run yet: {len(cases)} case(s), each one assertion run in its "
            f"own process through the Rust harness: {', '.join(cases)}. The harness calls the recovered "
            f"target bound by this sample's entry address in place of {record.name}, under the original "
            "signature; a case that does not pass is reported with its assertion and the values on both "
            f"sides. read_source(function={name!r}) returns the test module, the source and the build."
        )

    def _entry_for(self, name: str) -> int | None:
        """The test record's entry address of one function, which binds its recovered target."""

        finder = getattr(getattr(self.decompiler, "oracle", None), "entry_for", None)
        if not callable(finder):
            return None
        return finder(name, self.llvm.source_name)

    def _readings(self, emission: Emission | None):
        """Per function, every level of the emission in hand (and the verdict about it, when one exists)."""

        if emission is None:
            return []
        runs = emission.runs
        if not runs:
            samples = tuple(getattr(emission.result, "binary_samples", ()) or ())
            name = samples[0] if len(samples) == 1 else (self.llvm.source_name or "input")
            from ..judge import _ResultRun

            runs = (_ResultRun(name, emission.result),)
        verdict = emission.result.oracle if getattr(emission.result, "oracle", None) is not None else None
        return readings_for(runs, verdict, self._entry_for)

    def _levels_block(self, emission: Emission | None) -> dict[str, object]:
        threshold = self.readability_threshold
        return {"per_function": level_report(self._readings(emission), threshold), "note": LEVELS_NOTE}

    def _with_goal_rows(self, outcome: dict[str, object]) -> dict[str, object]:
        """Under function context, the goal row of every function the outcome's levels block names (DESIGN 20.126).

        try_emit and try_oracle answer about the text in hand without a check; their feedback still reads the
        goal column, or the renderer would say no goal is prepared when one is.
        """
        from ..oxidizer_mark import reference_for

        levels = outcome.get("levels")
        per_function = levels.get("per_function") if isinstance(levels, dict) else None
        outcome["oxidizer_references"] = {name: reference_for(self.check_corpus, name) for name in (per_function or ())}
        return outcome

    def read_rust(
        self,
        scope: str = "own",
        start: object = None,
        count: object = None,
        function: object = None,
        level: object = None,
    ) -> dict[str, object]:
        """The Rust of the last evaluation, numbered, without paying for a re-run.

        Line numbers are the ones ``trace_fact(line=, function=)`` walks.
        ``level`` is accepted for older callers and names the one level, ``rust``.

        ``scope="held_out"`` returns the judged run's verdict and nothing else:
        a gate whose output can be read is a gate to fit to.
        """

        if scope not in {"own", "held_out"}:
            raise LLMError("scope must be 'own' or 'held_out'")
        if level is not None and level not in LEVELS:
            raise LLMError(f"level must be one of {', '.join(LEVELS)}, not {level!r}")
        if scope == "held_out":
            if self.held_out is None:
                return {"scope": "held_out", "note": "this run has no judged sample"}
            if self.last_held_out is None:
                return {
                    "scope": "held_out",
                    "note": "no held-out measurement is available; check runs only its random TRAIN batch",
                }
            return {
                "scope": "held_out",
                "verdict": dict(self.last_held_out),
                "note": (
                    "Verdict only. The judged functions' text, facts and names are "
                    "withheld: they are the held-out set, which never enters a draw."
                ),
            }
        current = self.current_emission
        stale: dict[str, object] = {}
        emission = current
        if emission is None and self.spelled is not None:
            # A failed evaluation leaves no current text; the last one that
            # spelled comes back, marked stale with the sequence it is from.
            emission = self.spelled
            stale = {
                "stale": True,
                "from_sequence": emission.sequence,
                "spelled_by": emission.tool,
                "seconds_ago": round(time.monotonic() - float(emission.at), 1),
            }
        if emission is None:
            return {
                "scope": "own",
                "note": (
                    "nothing emitted yet on this input; use try_emit(functions=[...]) "
                    "to emit the levels that hold rows"
                ),
            }
        if function is None and level is None and not emission.runs:
            return {
                "scope": "own",
                "publication_mode": "direct",
                **stale,
                **self._window(emission.result.c_source, start, count),
                "note": "The Rust of the last emission; line numbers are trace_fact(line=) inputs.",
            }
        if function is None and level is None:
            note = (
                "The whole unit: each function's Rust, one block per function. "
                "read_rust(function=NAME) gives one function's text in its own numbering; "
                "trace_fact(line=, function=) walks its lines."
            )
            if stale:
                note += (
                    f" Stale: the most recent evaluation did not emit, so this is the last text that did "
                    f"-- the base at staged_rules {emission.sequence}, not the one in hand now."
                )
            return {
                "scope": "own",
                "publication_mode": "direct",
                **stale,
                **({"functions": list(emission.scope)} if emission.scope else {}),
                **self._window(emission.result.c_source, start, count),
                "note": note,
            }
        if function is None and emission.runs:
            focused = self.focus_on(None)
        elif function is None:
            focused = ""
        else:
            focused = self.focus_on(function)
        run = emission.run(focused) if emission.runs else None
        if emission.runs and run is None:
            run = self.function_runs.get(focused)
        if emission.runs and run is None:
            raise LLMError(f"the current emission has no run for {focused!r}")
        if run is None:
            from ..judge import _ResultRun

            run = _ResultRun(focused or "input", emission.result)
        reading = read_levels(focused or run.function, run, entry=self._entry_for(run.function))
        if level is None:
            chosen = reading.highest_emitted()
            if chosen is None:
                return {
                    "scope": "own",
                    **self._focus_note(focused),
                    **stale,
                    "emitted": False,
                    "levels": {
                        each: reading.reading(each).state for each in LEVELS
                    },
                    "error": str(getattr(run, "error", "") or "no level emitted"),
                    "note": (
                        "No level of this function emitted, so it has no text; the refusals are its "
                        "own, per level, in the levels block of the last result. query_facts and "
                        "trace_fact with function= read the graph that refused."
                    ),
                }
        else:
            chosen = str(level)
        item = reading.reading(chosen)
        if not item.emitted:
            return {
                "scope": "own",
                **self._focus_note(focused),
                **stale,
                "level": chosen,
                "emitted": False,
                "state": "no rows" if item.state == "no_rows" else "refused",
                **({"refusals": list(item.refusals)} if item.refusals else {}),
                "emitted_levels": [each for each in LEVELS if reading.reading(each).emitted],
                "note": (
                    f"{chosen} did not emit for this function"
                    + (" because no substep derived rows for it" if item.state == "no_rows" else
                       "; its refusals name the rows they are about")
                    + "."
                ),
            }
        highest_rust = next(
            (each for each in reversed(LEVELS)
             if reading.reading(each).emitted and reading.reading(each).language == "rust"),
            None,
        )
        return {
            "scope": "own",
            **self._focus_note(focused),
            **stale,
            "publication_mode": "direct",
            "level": chosen,
            "language": item.language,
            "symbol": item.symbol,
            "emitted": True,
            "emitted_levels": [each for each in LEVELS if reading.reading(each).emitted],
            **self._window(item.text, start, count),
            "note": (
                f"This function's {chosen} text, from its own program, in its own numbering. "
                + ("trace_fact(line=, function=) takes exactly these line numbers. "
                   if chosen == highest_rust else
                   f"trace_fact(line=, function=) walks the {highest_rust} text's lines, not these. "
                   if highest_rust else
                   "No Rust level emitted, so trace_fact(line=) has no text to walk. ")
                + "read_rust(function=...) reads another function."
            ),
        }

    def _window(self, text: str, start: object, count: object) -> dict[str, object]:
        """One numbered window of a text, validated the same way for every reader of one."""

        lines = (text or "").splitlines()
        first = 1
        if start is not None:
            try:
                first = max(1, int(start))
            except (TypeError, ValueError):
                raise LLMError(
                    f"start must be a line number, not {start!r}"
                ) from None
        span = len(lines)
        if count is not None:
            try:
                span = max(1, int(count))
            except (TypeError, ValueError):
                raise LLMError(f"count must be a count, not {count!r}") from None
        shown = lines[first - 1 : first - 1 + span]
        return {
            "total_lines": len(lines),
            "from_line": first,
            "lines": [
                f"{first + offset}\t{line}" for offset, line in enumerate(shown)
            ],
        }

    # -------------------------------------------------------------- scoping

    def _scoped_names(self, functions: object) -> list[str]:
        """The functions a call named, checked against this worker's binary.

        Returns an empty list for "the whole draw".  The module itself is no
        longer narrowed here: a scope selects labels, and evaluation runs
        each distinct ELF they belong to once (see ``_evaluate``).
        """

        if functions is None:
            return []
        if isinstance(functions, (str, bytes)) or not isinstance(functions, Sequence):
            raise LLMError(
                "functions must be a list of function names from your own "
                "binary; null or omitted evaluates all of them"
            )
        names = [str(name) for name in functions if str(name)]
        if not names:
            raise LLMError("functions is empty; omit it to evaluate the whole draw")
        available = set(_module_functions(self.llvm))
        by_id: dict[str, str] = {}
        if any(str(name).removeprefix("@").isdigit() for name in names):
            # A per-function id names a function as well as its name does --
            # every draw, check and refusal prints the two side by side -- so
            # it resolves here instead of refusing.
            from ...reader import module_identities

            by_id = {
                str(identity[0]): function
                for function, identity in module_identities(self.llvm).items()
                if function in available
            }
        resolved: list[str] = []
        missing: list[str] = []
        for name in names:
            bare = str(name).removeprefix("@")
            if bare.isdigit() and bare in by_id:
                if by_id[bare] not in resolved:
                    resolved.append(by_id[bare])
                continue
            if bare in available:
                if bare not in resolved:
                    resolved.append(bare)
            else:
                missing.append(bare)
        if missing:
            near: list[str] = []
            for name in missing:
                for candidate in difflib.get_close_matches(
                    name, sorted(available), n=4, cutoff=0.5
                ):
                    if candidate not in near:
                        near.append(candidate)
            raise LLMError(
                f"this module defines no {missing!r}; it has "
                f"{len(available)} function(s)"
                + (f" and the nearest names are {near!r}" if near else "")
                + f": {sorted(available)!r}. A function of a stripped input is one binary "
                "sample (the corpus variant <masked id>_o<N>), not a recovered func_<hex>."
            )
        return resolved

    def _scope_report(self, names: Sequence[str]) -> dict[str, object]:
        return {
            "functions": list(names),
            "of": len(_module_functions(self.llvm)),
            "note": (
                "This reading covers only the functions named here. It says "
                "nothing about the rest of your draw, and check is never "
                "scoped."
            ),
        }

    # ----------------------------------------------------------- evaluating

    def _function_decompiler(self, program=None):
        """One thread's Decompiler for the per-function fan-out.

        ``program`` is the exact published revision for feedback and the current base
        otherwise.  The oracle is always absent: a function program emits its
        levels and the draw is judged once, afterwards, by ``..judge``.
        """

        return Decompiler(
            self.repository.shipped_rules,
            backend=self.decompiler.engine.backend,
            max_facts=self.decompiler.engine.max_facts,
            max_derivations=self.decompiler.engine.max_derivations,
            oracle=None,
            program=self.overlay.program if program is None else program,
            evaluation_mode=self.decompiler.engine.evaluation_mode,
            optimization_evidence=(self.workspace.optimization_root(self.repository.track)
                                   if getattr(self, 'workspace', None) is not None else
                                   getattr(self.decompiler, 'optimization_evidence', None)),
        )

    def _evaluate(
        self,
        *,
        tool: str,
        started: float,
        module: AssemblyModule | None = None,
        names: Sequence[str] = (),
        program=None,
        force=False,
    ) -> perfunction.Aggregate:
        """Evaluate each distinct ELF once and return its requested label slices.

        The single fan-out.  ``check``, ``try_emit`` and automatic correctness all come
        here, so they cannot measure one base with two different program
        shapes.
        """

        source = module if module is not None else self.llvm
        available = list(_module_functions(source))
        chosen = [str(name) for name in names] or available
        if not chosen:
            raise LLMError(
                "this module names no functions, so there is nothing to "
                f"evaluate; query_facts('{FUNCTION_RELATION}') to see what loaded"
            )
        phase.note("evaluating", tool=tool, functions=len(chosen))
        reuse = getattr(self, 'evaluation_cache', None)
        if reuse is None:
            reuse = getattr(getattr(self, 'workspace', None), 'evaluations', None)
        stopped = getattr(reuse, 'stopped', None)
        if force or os.environ.get('RLCRAFTER_REUSE_MEASUREMENT', '').lower() in {'0', 'false', 'no', 'off'}:
            reuse = None
        engine = self.decompiler.engine
        # Runtime-local: code and toolchain are immutable for the lifetime of
        # the service. Bind every evaluator option and current resource policy.
        reuse_key = ((self.overlay.program if program is None else program).revision,
                     engine.backend, engine.max_facts, engine.max_derivations,
                     engine.evaluation_mode, limits_fingerprint(),
                     tuple(sorted((key, value) for key, value in os.environ.items()
                                  if key.startswith('RLCRAFTER_')))) if reuse is not None else None
        from ...workspace import evaluator as remote
        client = remote.attached()
        if client is not None and client.serves(source):
            # DESIGN 20.107: the programs run in the evaluator process, with its own
            # completed-program reuse; their graphs come back as linked views.
            runs = self._evaluate_remote(client, source, chosen, tool=tool, program=program,
                                         reuse=reuse is not None)
        else:
            runs = perfunction.run_functions(
                lambda: self._function_decompiler(program),
                source,
                chosen,
                reuse=reuse,
                reuse_key=reuse_key,
                stopped=stopped,
            )
        return perfunction.gather(runs, seconds=time.monotonic() - started)

    def _evaluate_remote(self, client, source, chosen, *, tool, program, reuse):
        """The single fan-out, run by the evaluator process (``workspace/evaluator.py``)."""

        from ...pipeline import memory as memory_watch
        from ...workspace import evaluator as remote
        from ...workspace.evaluator import backend_identity
        program = self.overlay.program if program is None else program
        engine = self.decompiler.engine
        evidence = (self.workspace.optimization_root(self.repository.track)
                    if getattr(self, 'workspace', None) is not None else
                    getattr(self.decompiler, 'optimization_evidence', None))
        sink = memory_watch.current_sink()
        request = dict(
            tool=tool, input=_source_digest(source), names=list(chosen), reuse=bool(reuse),
            program=dict(revision=program.revision, sources=dict(program.sources),
                         rule_directory=program.rule_directory),
            decompiler=dict(backend=backend_identity(engine.backend), max_facts=engine.max_facts,
                            max_derivations=engine.max_derivations,
                            evaluation_mode=engine.evaluation_mode,
                            optimization_evidence=None if evidence is None else str(evidence)),
            sink=None if not sink else dict(directory=str(sink['directory']), evaluation=dict(sink['evaluation'])),
            label=memory_watch.current_label(),
        )
        try:
            return client.call('evaluate', request)
        except remote.EvaluatorLost as error:
            if not error.out_of_memory:
                raise
            # The kernel killed the evaluator under this evaluation: the same failure, by the
            # same name and wording, as an evaluation the native process's own kill ended
            # (workspace/memory.py); the ledger already holds the kill and its samples.
            from ...workspace.memory import OutOfMemory, lost_to_evaluator
            job = (sink or {}).get('evaluation', {}).get('job') if sink else None
            raise OutOfMemory(lost_to_evaluator(error.record, job=job)) from error

    def _judge(self, emission: Emission | None, *, tool: str, diagnose_all: bool = False,
               levels=None) -> Judgement:
        """Ask the oracle about one emission, through the one boundary."""

        return judge(
            self.decompiler.oracle,
            self.llvm,
            emission,
            tool=tool,
            source_name=self.llvm.source_name,
            diagnose_all=diagnose_all,
            levels=levels,
        )

    # ------------------------------------------------------------- try_emit

    def try_emit(
        self,
        functions: object = None,
        force: object = False,
    ) -> dict[str, object]:
        """Evaluate the base and assemble the Rust text; no compiler, no tests, no score.

        Do the rules produce text at each level at all?  ``check`` is
        decomposed rather than made conditional: this runs the pipeline and the
        assembler (``contracts/emit.yaml``); ``try_oracle`` and ``get_readability_score``
        then answer their own questions about the emission this produced,
        without re-evaluating anything.

        With no scope this is a pure function of the published base
        and the input, so the pool measures it once (``_BaseHealth``).
        """

        names = self._scoped_names(functions)
        sequence, program = self.repository.effective_snapshot()
        self.overlay.rebase(program)
        bare = not names
        if bare and not force:
            served = self.health.find(sequence)
            if served is not None:
                return self._served_from_memo(served, sequence)
        revision = self.overlay.program.revision
        started = time.monotonic()
        duplicated = self.health.begin(sequence, "try_emit") if bare else []
        draw = self._evaluate(
            tool="try_emit",
            started=started,
            names=names,
            force=bool(force),
        )
        seconds = round(time.monotonic() - started, 1)
        emission = from_draw(draw, tool="try_emit", sequence=sequence, scope=names)
        self._remember(
            emission, tool="try_emit", sequence=sequence, draw=draw, scope=names,
            program=self.overlay.program,
        )
        if bare:
            self.health.record(
                sequence,
                ok=draw.ran,
                seconds=seconds,
                tool="try_emit",
                error=None if draw.ran else self._draw_summary(draw),
                emitted=len(draw.emitted),
                refused=len(draw.refused),
                functions=len(draw.runs),
            )
        outcome: dict[str, object] = {
            "emitted": draw.ran,
            "changes": self.measurement_changes,
            "revision": revision,
            "seconds": seconds,
            **({"duplicated": self._duplicated_note(duplicated)} if duplicated else {}),
            "draw": self._draw_report(draw),
            "source": self.llvm.source_name,
            "staged_rules": sequence,
            **({"cost": cost} if (cost := draw.cost) is not None else {}),
        }
        if names:
            outcome["scope"] = self._scope_report(names)
        # Every level of every function, emitted or refused or holding no rows,
        # refused programs included (their levels travel on the refusal).
        readings = readings_for(draw.runs, None, self._entry_for)
        outcome["levels"] = {
            "per_function": level_report(readings, self.readability_threshold),
            "note": LEVELS_NOTE,
        }

        def noted(report: dict[str, object]) -> dict[str, object]:
            return self._with_goal_rows(report)

        level_found, _advisory = level_issues(
            [reading for reading, run in zip(readings, draw.runs) if run.ok],
            self.readability_threshold, knowledge=perfunction.DrawKnowledge(draw.runs),
        )
        if not draw.ran:
            self.issues = tuple(self._refusal_issues(draw)) + tuple(level_found)
            self._issues_at = sequence
            outcome["error"] = self._draw_summary(draw)
            outcome["issues"] = [issue.snapshot() for issue in self.issues]
            outcome["note"] = (
                "Not every function emitted at any level. Each issue names the "
                "function whose program refused and every level's refusals; "
                "query_facts and trace_fact take function= to read that "
                "function's own graph, including a refused one's."
            )
            if emission is None:
                if self.spelled is not None:
                    outcome["note"] = str(outcome["note"]) + (
                        " Nothing emitted at all, so read_rust returns the last "
                        "text that did, marked stale."
                    )
                return noted(outcome)
            outcome["partial"] = {
                "emitted": len(draw.emitted),
                "refused": len(draw.refused),
                "note": (
                    f"{len(draw.emitted)} function(s) emitted at some level and are measured "
                    "above; try_oracle judges exactly this emission. The refusals are the issues."
                ),
            }
        else:
            self.last_error = None
            if level_found:
                outcome["issues"] = [issue.snapshot() for issue in level_found]
            outcome["note"] = (
                "Every requested label emitted at some level; the levels "
                "block says which levels emitted, which refused (and why, by name) and which "
                "hold no rows. Nothing has been judged: try_oracle compiles the text and runs "
                "the unit tests, get_readability_score scores readability, both on this emission. check is "
                "still the only thing that ends a round. read_rust(function=) reads any "
                "level's text."
            )
        assert emission is not None
        outcome.update(self._emission_block(emission))
        if names:
            outcome["note"] = str(outcome["note"]) + (
                f" This covered {len(draw.runs)} of your "
                f"{outcome['scope']['of']} functions and says nothing about "  # type: ignore[index]
                "the rest."
            )
        notice = self.peer_notice()
        if notice is not None:
            outcome["peers"] = notice
        return noted(outcome)

    def _emission_block(self, emission: Emission) -> dict[str, object]:
        """The measurements that travel with any emission, spelled once."""

        result = emission.result
        return {
            "rust_text": result.c_source,
            "layout": _layout(result),
            "emit_count": {
                function: {
                    metric: (int(v) if float(v).is_integer() else round(float(v), 4))
                    for metric, v in sorted(counts.items())
                }
                for function, counts in sorted(_spelled(result).items())
            },
            "fact_count": result.knowledge.fact_count,
            "datalog_iterations": result.iterations,
        }

    def _draw_summary(self, draw: perfunction.Aggregate) -> str:
        """One line naming what refused, for the memo and the tool result."""

        if draw.ran or not draw.refused:
            return ""
        lead = draw.refused[0]
        if self.focus:
            lead = self.function_runs.get(self.focus) or lead
        return (
            f"{len(draw.refused)} of {len(draw.runs)} label(s) "
            f"refused; {lead.function} (function_id {lead.function_id}): "
            + first_line(lead.error)
        )

    def _duplicated_note(self, duplicated) -> dict[str, object]:
        """What a bare evaluation cost that a peer was already paying.

        It lived beside the private trial tools until they were retired
        (DESIGN 20.13) and its caller here survived it: from then on a bare
        try_emit started while a peer measured the same base raised an
        AttributeError after its evaluation finished (worker_09, 2026-10-21).
        """

        return {
            "peers_already_evaluating_when_you_started": duplicated,
            "note": (
                "These peers were part-way through an evaluation of this exact "
                "base on this input when this one started, so this run asked a "
                "question already in flight. The peer notice on any read names "
                "them while it is still worth acting on; a bare try_emit at an "
                "already-measured sequence is served from the memo for free."
            ),
        }

    def _served_from_memo(
        self, entry: Mapping[str, object], sequence: int
    ) -> dict[str, object]:
        """A bare evaluation the pool already paid for, at this exact base and input."""

        age = _age_seconds(entry.get("at"))
        by = entry.get("track")
        served = (
            f"{by}"
            + (f", {age}s ago" if age is not None else "")
            + f", sequence {sequence}"
        )
        outcome: dict[str, object] = {
            "emitted": bool(entry.get("ok")),
            "served_from": served,
            "measured_by": entry.get("tool"),
            "seconds": entry.get("seconds"),
            "staged_rules": sequence,
            "source": self.llvm.source_name,
            "note": (
                "Not re-run: with no scope this is a pure "
                "function of the base and your input, and this exact base was "
                "measured on this exact input already. Pass force=true to "
                "measure it again."
            ),
        }
        emitted = entry.get("emitted")
        total = entry.get("functions")
        if isinstance(emitted, int) and isinstance(total, int) and total:
            outcome["partial"] = {
                "emitted": emitted,
                "refused": total - emitted,
                "functions": total,
                "note": (
                    f"{emitted} of {total} label(s) emitted on this "
                    "base. `emitted` above is the AND over all of them, which "
                    "is what base health means; it is not a claim that nothing "
                    "was produced."
                ),
            }
        if entry.get("ok"):
            if self.spelled is not None and self.spelled.sequence == sequence:
                outcome["rust_text"] = self.spelled.result.c_source
                outcome["levels"] = self._levels_block(self.spelled)
                outcome["note"] = str(outcome["note"]) + (
                    " The levels and text below are your own emission at this sequence."
                )
            else:
                outcome["note"] = str(outcome["note"]) + (
                    " The memo records that it emitted, not what it emitted: "
                    "the text is not stored in it. force=true emits it again."
                )
        else:
            outcome["error"] = entry.get("error")
            if self._issues_at == sequence and self.issues:
                outcome["error"] = str(self.last_error or outcome["error"])
                outcome["issues"] = [issue.snapshot() for issue in self.issues]
                outcome["note"] = str(outcome["note"]) + (
                    " The error and issues below are your own run's at this "
                    "sequence, not the memo's summary of them."
                )
            else:
                outcome["note"] = str(outcome["note"]) + (
                    " Identities in the error are masked so two workers' copies "
                    "of one failure compare equal; force=true gives you the "
                    "unmasked text and the issue list."
                )
        return self._with_goal_rows(outcome)

    # -------------------------------------------------------------- get_readability_score

    def get_readability_score(self) -> dict[str, object]:
        """Grade the readability of the Rust emission in hand.

        No evaluation and no oracle: Oxidizer-eval (``oxidizer_eval``, DESIGN
        18) grades each function's emitted Rust against the record's ground truth.
        """

        from ...oracle.records import CorpusRecordError
        from ..reporting import _readability_entry

        emission = self.current_emission
        if emission is None:
            raise LLMError(self._no_candidate("there is no text to grade"))
        provenance = emission.provenance(self.repository.sequence())
        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        grade = getattr(oracle, "grade_readability", None)
        per_function: dict[str, object] = {}
        rust_per_function: dict[str, object] = {}
        scored = 0
        for reading in self._readings(emission):
            entry: dict[str, object] = {}
            record = None
            level_name = ""
            if not callable(variant):
                why = "no test records are configured for this run, so there is no ground truth to grade against"
            else:
                try:
                    record, level_name = variant(reading.function, self.llvm.source_name)
                    why = ""
                except CorpusRecordError as error:
                    why = str(error)
            texts: dict[str, str] = {}
            for level in READABLE_LEVELS:
                item = reading.reading(level)
                if not item.emitted:
                    entry[level] = {"state": "no rows" if item.state == "no_rows" else "refused"}
                elif record is None:
                    entry[level] = {"not_scored": why}
                else:
                    texts[level] = item.text
            if texts and record is not None:
                if callable(grade):
                    graded = grade(reading, record, level_name, texts)
                else:
                    graded = {level: (None, "the configured oracle provides no readability grader")
                              for level in texts}
                for level in texts:
                    metrics, why = graded.get(level, (None, "the harness returned no grade for this level"))
                    if metrics is None:
                        entry[level] = {"not_scored": why}
                    else:
                        entry[level] = _readability_entry(metrics)
                        scored += 1
            if texts and record is not None:
                # Our Rust reading beside the harness (DESIGN 18.5), as check takes it: every emitted
                # Rust level, ground truth or not; a fault in it is named, never a verdict.
                from ...oracle import rust_reading as rust

                try:
                    source_text = rust.source_function_text(record)
                    rust_per_function[reading.function] = {
                        level: rust.entry(rust.reading(text, source_text)) for level, text in texts.items()}
                except Exception as error:  # noqa: BLE001 - the reading is a report, not a judgement
                    rust_per_function[reading.function] = {level: rust.entry(rust.RustReading(
                        values={}, source={}, notes=(f"not taken: {type(error).__name__}: {error}",)))
                        for level in texts}
            per_function[reading.function] = entry
        from ..oxidizer_mark import batch_readability, batch_source_loc, o3_measurement, reference_for, source_loc_reading
        oxidizer_references = {name: reference_for(self.check_corpus, name) for name in per_function}
        batch = {}
        if self.batch_episode():
            measurements = {
                name: o3_measurement((per_function.get(name) or {}).get(GATE_LEVEL),
                                     reference_for(self.check_corpus, name))
                for name in self.episode_labels() if name.endswith("_o3")}
            batch["paired_o3"] = batch_readability(measurements)
            batch["source_loc"] = batch_source_loc({
                name: source_loc_reading((per_function.get(name) or {}).get(GATE_LEVEL), oxidizer_references.get(name))
                for name in self.episode_labels()})
        return {
            **batch,
            "scored": bool(scored),
            "gate_level": GATE_LEVEL,
            "readability_per_level": per_function,
            "oxidizer_references": oxidizer_references,
            **({"rust_reading_per_level": rust_per_function} if rust_per_function else {}),
            "readability_note": _R2I_READING,
            "emission": provenance,
            "note": (
                "Graded on the most recent emission -- the published revision try_emit "
                "or check last produced -- named under `emission`. Each metric is read against the Source row "
                "in its own direction. Correctness is emit, compile, tests; the function goal is reported separately."
            ),
        }

    def _no_candidate(self, consequence: str) -> str:
        """Why get_readability_score/try_oracle have nothing: never emitted, or not on this base."""

        if self.spelled is not None:
            return (
                "nothing emitted on the last check or try_emit, so "
                f"{consequence}: the text read_rust shows is the last that did "
                "emit, marked stale, and it is not this base's. The refusals "
                "in the issues are what stands between this base and an "
                "emission"
            )
        return (
            "nothing has been emitted in this session yet; try_emit or check "
            f"first -- {consequence}"
        )

    # ----------------------------------------------------------- try_oracle

    def try_oracle(self, force: bool = False, diagnose_all: bool = False,
                   level: object = None) -> dict[str, object]:
        """Ask the oracle about the emission in hand, at one level. No re-evaluation.

        ``level`` is ``rust``. The text is compiled with the toolchain's rustc
        under the variant's flags and every mapped native test runs in its own
        process; readability is measured separately on the same Rust.

        An identical query (module, text, ownership, policy, toolchain) the pool
        already judged is served from ``_OracleMemo`` with provenance;
        ``force=true`` re-runs, and ``check`` never serves from this memo.
        """

        if level is not None and level not in LEVELS:
            raise LLMError(f"level must be one of {', '.join(LEVELS)}, not {level!r}")
        emission = self.current_emission
        if emission is None:
            raise LLMError(self._no_candidate("the oracle has no candidate to judge"))
        oracle = self.decompiler.oracle
        if oracle is None:
            return {
                "asked": False,
                "note": "no oracle is configured for this run (no corpus test records)",
            }
        selection = (str(level),) if level is not None else HIGHEST_RUST
        key = hashlib.sha256()
        key.update(f"levels={selection!r}\0".encode("utf-8"))
        key.update(_source_digest(self.llvm).encode("utf-8"))
        key.update(b"\0")
        key.update(str(emission.result.c_source).encode("utf-8"))
        for each in LEVELS:
            for item in emission.result.levels.get(each, ()):
                key.update(f"\0{each}:{item.function!r}:".encode("utf-8"))
                key.update(item.text.encode("utf-8"))
        key.update(b"\0")
        key.update(_toolchain_fingerprint().encode("utf-8"))
        key.update(b"\0")
        key.update(_oracle_policy_fingerprint(oracle, emission.result.offsets).encode("utf-8"))
        digest = key.hexdigest()
        timeout = int(getattr(oracle, "timeout", 0) or 0)
        provenance = emission.provenance(self.repository.sequence())
        if not force:
            served = self._oracle_memo.find_verdict(digest, timeout)
            if served is not None:
                outcome = dict(served.get("outcome") or {})
                outcome["emission"] = provenance
                age = _age_seconds(served.get("at"))
                outcome["served_from"] = {
                    "track": served.get("track"),
                    **({"seconds_ago": age} if age is not None else {}),
                    "seconds_measured": served.get("seconds"),
                    "note": (
                        "This exact module, emission, function ownership, oracle policy and "
                        "toolchain were already judged, so the verdict is served rather than "
                        "re-run. Pass force=true to run it again. check never serves from "
                        "this memo."
                    ),
                }
                measured = emission.compiled_by({"served": True})
                self.emission = measured
                return self._with_goal_rows(outcome)
        judging = self._oracle_memo.evaluating(sequence=0, digest=digest, track=self.track)
        self._oracle_memo.begin(sequence=0, digest=digest, track=self.track, tool="try_oracle")
        try:
            judged = self._judge(emission, tool="try_oracle", diagnose_all=diagnose_all, levels=selection)
        finally:
            self._oracle_memo.end(sequence=0, track=self.track)
        if judged.error is not None:
            raise LLMError(str(judged.error))
        if judged.verdict is None:
            return {"asked": False, "note": judged.reason or "the oracle was not asked"}
        verdict = judged.verdict
        judged_emission = emission.with_oracle(verdict)
        issues, advisory = _oracle_report(judged_emission.result)
        readings = self._readings(judged_emission)
        outcome: dict[str, object] = {
            "asked": True,
            "seconds": judged.seconds,
            "level": level if level is not None else "highest emitted Rust level of each function",
            "oracle": _oracle_block(verdict),
            "levels": {"per_function": level_report(readings, verdict.threshold), "note": LEVELS_NOTE},
            "issues": [issue.snapshot() for issue in r2i_after_correctness(tuple(issues))],
            "emission": provenance,
            "oracle_covers": coverage(
                verdict,
                emitted=len(emission.result.offsets) or emission.functions,
                total=emission.functions,
                refused=emission.refused,
            ),
            "note": (
                "Judged the text already emitted; the pipeline was not run again. Each judged level "
                "was compiled by the toolchain's rustc, the one that built the corpus, under the function's own build flags and every unit-test "
                "case ran in its own process; a warning never blocks. Only a refusal by the oracle's "
                "own environment (a tool that could not run) is advisory."
            ),
        }
        if advisory is not None:
            outcome["oracle_advisory"] = advisory
        if _memoisable(verdict):
            self._oracle_memo.record_verdict(
                digest=digest,
                timeout=timeout,
                track=self.track,
                seconds=float(outcome["seconds"]),
                outcome={name: value for name, value in outcome.items() if name != "emission"},
            )
        else:
            outcome["memoised"] = {
                "recorded": False,
                "note": (
                    "This verdict was not saved for peers: a check could not run in this "
                    "environment, a case timed out, or readability could not be measured. "
                    "Another worker asking the same question will run it again."
                ),
            }
        measured = judged_emission.compiled_by({"seconds": outcome["seconds"]})
        self.emission = measured
        if judging:
            outcome["duplicated"] = judging
        outcome["changes"] = self._oracle_changes(emission, {}, tool="try_oracle")
        return self._with_goal_rows(outcome)

    # ---------------------------------------------------------------- issues

    def _attributed(self, issues, run) -> tuple:
        """Stamp one function's issues with the function they are about."""

        return tuple(
            replace(issue, function=run.function, function_id=run.function_id)
            for issue in issues
        )

    def _judged_functions(self, draw, graph_stage: str = "") -> tuple:
        """Every emitting function's own issues (level refusals), each naming its function."""

        collected: list = []
        for run in draw.emitted:
            issues, _advisory = _result_report(
                run.result,
                r2i_threshold=self.readability_threshold,
                source_name=self.llvm.source_name,
                graph_stage=graph_stage,
            )
            collected.extend(self._attributed(issues, run))
        return tuple(collected)

    def _refusal_issues(self, draw) -> tuple:
        """One issue per DISTINCT failure, each naming every function it hit.

        Grouped by the failure's first line with numbers and quoted names
        masked, so one base-level cause over many function programs reads as
        one issue naming all of them; the first function's full error text is
        kept -- it is the one with the evidence rows -- and each function's
        own exact first line stays in the draw block.
        """

        grouped: dict[str, list] = {}
        for run in draw.refused:
            shape = re.sub(r"'[^']*'", "'?'", first_line(run.error))
            shape = re.sub(r"\d+", "N", shape)
            grouped.setdefault(shape, []).append(run)
        issues = []
        for _first, hit in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
            lead = hit[0]
            error = lead.error
            if not isinstance(error, EngineError):
                error = EngineError(f"{type(lead.error).__name__}: {lead.error}")
            # These rows belong to the lead's program. Searching the whole
            # draw can cite a different input's row and reload every paged
            # graph once per absent row. A missing local row stays missing.
            issue = _error_issue(error, lead.facts)
            names = [run.function for run in hit]
            others = (
                f"\n\nThis same failure refused {len(hit)} label(s): "
                f"{names!r}"
                + ". The text above is from "
                f"{lead.function}'s own program (function_id "
                f"{lead.function_id}); the others failed with the same shape "
                "of first line (their own ids in place of these), and each "
                "one's complete error is in the draw block. One cause is likely."
                if len(hit) > 1
                else ""
            )
            issue = replace(
                issue,
                message=issue.message + others,
                function=lead.function,
                function_id=lead.function_id,
            )
            issues.append(issue)
        return tuple(issues)

    def _draw_report(self, draw) -> dict[str, object]:
        """Per-function outcomes, each naming its own function."""

        rows = []
        programs: dict[str, dict[str, object]] = {}
        shown: dict[int, str] = {}
        for run in draw.runs:
            row: dict[str, object] = {
                "function": run.function,
                "emitted": run.ok,
                "seconds": round(run.seconds, 1),
                "reader_diagnostics": list(run.reader_diagnostics),
            }
            if run.function_id is not None:
                row["function_id"] = run.function_id
            program = getattr(run, "program", None)
            if program is not None:
                elf = program.split("#", 1)[0]
                row["program"] = elf
                summary = programs.setdefault(program, {"elf": elf, "labels": 0, "emitted": 0,
                                                        "seconds": round(run.seconds, 1)})
                summary["labels"] += 1
                summary["emitted"] += int(run.ok)
                if run.timing is not None:
                    summary['timing'] = run.timing
                if getattr(run, "memory", None) and "memory" not in summary:
                    # What the program held (DESIGN 20.37): its measured bytes, its
                    # largest relations and the process beside it, once per program;
                    # read_memory reads every relation.
                    summary["memory"] = run.memory
                    if run.memory.get("out_of_memory"):
                        summary["out_of_memory"] = True
            if run.ok:
                levels = getattr(run.result, "levels", None) or {}
                row["levels_emitted"] = [
                    level for level in LEVELS if any(item.emitted for item in levels.get(level, ()))
                ]
            if not run.ok and run.error is not None:
                first = shown.get(id(run.error)) if program is not None else None
                if first is not None:
                    # One whole-ELF program failed as a whole: its labels share
                    # that one failure, reported in full once.
                    row["error"] = f"the whole-ELF program failed as a whole; see {first}"
                    if _timed_out(run.error):
                        row["timed_out"] = True
                    if _out_of_memory(run.error):
                        row["out_of_memory"] = True
                    rows.append(row)
                    continue
                row["error"] = str(run.error) or first_line(run.error)
                if program is not None and not _label_refusal(run.error):
                    shown[id(run.error)] = run.function
                    programs[program]["failed"] = first_line(run.error, 240)
                if _out_of_memory(run.error):
                    row["out_of_memory"] = True
                if _timed_out(run.error):
                    row["timed_out"] = True
                    from ...pipeline.perfunction import timeout_diagnostics
                    diagnostics = timeout_diagnostics(run)
                    if diagnostics is not None:
                        row["timeout_diagnostics"] = diagnostics
            rows.append(row)
        report = {
            "object": self.llvm.source_name,
            "functions": len(draw.runs),
            "emitted": len(draw.emitted),
            "refused": len(draw.refused),
            "per_function": rows,
            "note": (
                "Each ELF is one whole-binary Datalog program and set of emissions; "
                "each label is a slice of its ELF's program: the recovered target whose "
                "identity is the label's entry address. `emitted` means some level of that "
                "target emitted; the levels block says which. `ran` is an AND over all labels. "
                "read_rust, query_facts and trace_fact take function= to read one label; its facts "
                "are its whole ELF's program, and every answer names the label it is about."
                if programs else
                "Each function is its own Datalog program and set of emissions. "
                "`emitted` means some level emitted; the levels block says which. `ran` is "
                "an AND over all of them. read_rust, query_facts and trace_fact take function= to "
                "read one; every answer names the function it is about."
            ),
        }
        if programs:
            report["programs"] = list(programs.values())
        starved = [row["function"] for row in rows if row.get("out_of_memory")]
        if starved:
            report["out_of_memory"] = starved
            report["out_of_memory_note"] = (
                f"{len(starved)} of {len(rows)} label(s) belong to programs that RAN OUT OF MEMORY: a memory limit "
                "stopped them (the container's soft limit, the pipeline's ceiling or FlowLog's) or the kernel "
                "killed the native process, and they produced no emission -- counted in `refused` above. Their "
                "program's `memory` names what it held: its measured bytes, its largest relations with bytes per "
                "row and the substep producing each, and what the process held beside it. read_memory reads every "
                "relation of it. Fix the rules that make those relations grow; measure fewer labels or levels to "
                "confirm."
            )
        slow = [row["function"] for row in rows if row.get("timed_out")]
        if slow:
            report["timed_out"] = slow
            report["timed_out_note"] = (
                f"{len(slow)} of {len(rows)} label(s) belong to programs that TIMED OUT and "
                "produced no emission -- they are counted in `refused` above. "
                "Any timeout_diagnostics contain partial timing and rule-cost "
                "evidence, not correctness results."
            )
        return report

    # ----------------------------------------------------------------- check

    def check(self) -> dict[str, object]:
        return self._check()

    def unchanged_check(self) -> str | None:
        """Why a learner check now could only repeat the last one, or None.

        Chang, 2026-10-06: "change our check tool call, if no rule edit
        compared to last check, just reject".  check judges the published rules
        and nothing else, so on the revision the last measured check of the
        input in hand judged it can only return that verdict again.
        """

        cursor = self.examples
        if cursor is None or not cursor.checked_revision:
            return None
        sequence, program = self.repository.effective_snapshot()
        if program.revision != cursor.checked_revision:
            return None
        unit = "batch" if cursor.groups else "function"
        budget = cursor.budget()
        spent = f"{budget['used']} of {budget['limit']}" if budget["limit"] else str(budget["used"])
        return (
            f"check refused: the published rules are unchanged since the last check of this {unit} "
            f"(revision {cursor.checked_revision}, judged at staged_rules {cursor.checked_sequence}; "
            f"the shared base is now at staged_rules {sequence} with the same revision), so it could "
            "only repeat that verdict, which read_observation and read_feedback still show. A check "
            "runs only after the published rules change: publish an edit (or a peer's publication "
            f"lands) first. Nothing was run, no check allowance was spent ({spent} checks used) and "
            "the input has not rotated."
        )

    def opening_check(self) -> dict[str, object]:
        """Measure the complete opening input (in an evaluation lane under the workspace)."""

        cursor = self.examples
        started = time.monotonic()
        try:
            return self._check(opening=True)
        finally:
            if cursor is not None and not self.batch_episode():
                cursor.started_at += time.monotonic() - started

    def _check(self, *, opening: bool = False) -> dict[str, object]:
        """Judge the input on the published rules: every level of every function.

        The gate is every function of the sample, each as its own program,
        and one judgement of every level that emitted: compiled, the unit
        tests and readability of the Rust. ``clean`` records correctness and
        the function goal controls rotation. It is never served from a memo.
        """

        started = time.monotonic()
        module = self.llvm
        sampling: dict[str, object] = {
            "kind": "opening_batch",
            "size": len(_module_functions(module)),
            "functions": list(_module_functions(module)),
        }
        sequence, program = self.repository.effective_snapshot()
        self.overlay.rebase(program)
        self._use_check_input(module, sequence)
        revision = self.overlay.program.revision
        previously = self.health.latest()
        self.health.begin(sequence, "check")
        draw = self._evaluate(tool="check", started=started)
        emission = from_draw(draw, tool="check", sequence=sequence)
        # The oracle judges every level that emitted, of every function that
        # emitted anything, against that function's own test record.
        judged = self._judge(emission, tool="check")
        if judged.verdict is not None and emission is not None:
            emission = emission.with_oracle(judged.verdict)
        self._remember(
            emission,
            tool="check",
            sequence=sequence,
            draw=draw,
            error=judged.error if draw.ran else None,
            program=program,
        )
        phase.note('feedback', tool='check', functions=len(draw.runs))
        threshold = self.readability_threshold
        verdict = judged.verdict
        readings = readings_for(draw.runs, verdict, self._entry_for)
        issues: list = []
        advisory = None
        if not draw.ran:
            issues.extend(self._refusal_issues(draw))
        if judged.error is not None:
            # A harness fault is its own issue and never replaces the refusals.
            issues.append(
                # A draw-wide harness error has no target-owned fact scope.
                _error_issue(judged.error, None)
            )
        level_found, advisory = level_issues(
            [reading for reading, run in zip(readings, draw.runs) if run.ok],
            threshold, knowledge=perfunction.DrawKnowledge(draw.runs),
        )
        issues.extend(level_found)
        issues.extend(stage_warning_issues(draw))
        self.issues = r2i_after_correctness(tuple(issues))
        self._issues_at = sequence
        ran = draw.ran and judged.error is None
        judged_all = verdict is not None and all(
            (verdict.function(run.function) is not None and verdict.function(run.function).judged)
            for run in draw.runs
        )
        gate_passed = judged_all and all(
            verdict.function(run.function).reading(GATE_LEVEL).passed(threshold) for run in draw.runs
        )
        blocking = [issue for issue in self.issues
                    if issue.kind in BLOCKING_KINDS and issue.producer != WARNING_PRODUCER]
        outcome: dict[str, object] = {
            "ran": ran,
            "changes": self.measurement_changes,
            "clean": bool(ran and gate_passed and not blocking),
            "revision": revision,
            "issues": [issue.snapshot() for issue in self.issues],
            "draw": self._draw_report(draw),
            "levels": {"per_function": level_report(readings, threshold), "note": LEVELS_NOTE},
            **({"cost": cost} if (cost := draw.cost) is not None else {}),
        }
        outcome["draw"]["sampling"] = sampling
        if opening:
            outcome["draw"]["note"] += (
                " This automatic opening check judged every variant of the "
                "presented batch on the recorded published rules. No input "
                "was sampled or rotated and no learner check was spent."
            )
            outcome["opening_check"] = {
                "by": "controller", "functions": sampling["functions"],
                "counted_as_check": False, "counted_as_tool_call": False,
                "counts_toward_learning_time": False,
            }
        elif self.examples is not None:
            outcome["draw"]["note"] += (
                " This check judged the " + ("batch" if self.examples.groups else "function")
                + " in hand, on the published rules only. The rotation verdict says whether "
                "it moved you on; it is not check's clean."
            )
        elif sampling.get("unit") == "train_module":
            outcome["draw"]["note"] += (
                f" This whole-module TRAIN draw contains all {sampling['size']} "
                "eligible functions of a uniformly selected module."
            )
        else:
            outcome["draw"]["note"] += (
                " This is a random TRAIN batch, with the same size as the visible "
                "draw at round start."
            )
        if self.examples is None and not opening:
            outcome["draw"]["note"] += (
                " It is now the input for reading and trial tools. These measurements cover "
                "only the selected inputs."
            )
        outcome["clean_note"] = (
            "clean is check's full acceptance: the function's Rust emitted, rustc compiled it spliced into "
            "its crate (warnings never block), every mapped test case passed, and no blocking issue stands; "
            "readability decides nothing."
        )
        if not ran:
            outcome["error"] = (
                str(judged.error)
                if judged.error is not None and draw.ran
                else self._draw_summary(draw)
            )
        if advisory is not None:
            outcome["oracle_advisory"] = advisory
        if emission is not None:
            outcome["result"] = _result_snapshot(
                emission.result, None, self.llvm.source_name, threshold,
            )
            if emission.partial:
                outcome["partial"] = {
                    "emitted": len(draw.emitted),
                    "refused": len(draw.refused),
                    "note": (
                        "The result and levels blocks cover the functions that emitted at some "
                        "level: real measurements of this base. The gate still did not pass -- a "
                        "refused function is a refused function."
                    ),
                }
            if verdict is not None:
                outcome["oracle_covers"] = coverage(
                    verdict,
                    emitted=len(draw.emitted),
                    total=len(draw.runs),
                    refused=len(draw.refused),
                )
        elif self.spelled is not None:
            outcome["note"] = (
                "Nothing emitted at all on this base, so there is no emission "
                "to judge: get_readability_score and try_oracle have no candidate until a "
                "function emits, and read_rust returns the last text that did, "
                "marked stale."
            )
        if not judged.asked and judged.reason and emission is not None:
            outcome["oracle_not_asked"] = judged.reason
        outcome["seconds"] = round(time.monotonic() - started, 1)
        outcome["source"] = self.llvm.source_name
        outcome["staged_rules"] = sequence
        # The original function beside the measurement (DESIGN 20.125), Oxidizer's row and the mark (DESIGN 20.126).
        from .source import source_reference
        from ..oxidizer_mark import reference_for
        outcome["source_references"] = {run.function: source_reference(self, run.function) for run in draw.runs}
        outcome["oxidizer_references"] = {run.function: reference_for(self.check_corpus, run.function) for run in draw.runs}
        outcome["oxidizer_mark"] = self.store_oxidizer_marks(readings)
        if len(readings) > 1:
            # Each label's own judged Rust (DESIGN 20.140): the result's text is every label's, concatenated.
            outcome["rust_texts"] = {reading.function: reading.reading(GATE_LEVEL).text for reading in readings
                                     if getattr(reading.reading(GATE_LEVEL), "text", "")}
        if self.stop_after_tests:
            wanted = set(self.stop_test_functions)
            measured = set(_module_functions(self.llvm))
            passed = sorted(
                reading.function for reading in readings
                if reading.function in wanted and reading.judged
                and reading.reading(GATE_LEVEL).tests_passed
            )
            current = self.repository.sequence() == sequence
            outcome["early_stop"] = {
                "metric": "unit tests", "required": self.stop_after_tests,
                "passed": passed, "functions": sorted(wanted),
                "revision": revision, "staged_rules": sequence,
                "current_base": current,
                "met": (judged.error is None and current and measured == wanted
                        and len(passed) >= self.stop_after_tests),
                "note": "An explicit stopping target on this fixed TRAIN input; "
                        "does not change clean or any other measurement.",
            }
        recorded = self.health.record(
            sequence,
            ok=draw.ran,
            seconds=float(outcome["seconds"]),  # type: ignore[arg-type]
            tool="check",
            error=None if draw.ran else self._draw_summary(draw),
            emitted=len(draw.emitted),
            refused=len(draw.refused),
            functions=len(draw.runs),
        )
        health: dict[str, object] = {"recorded": recorded}
        if previously is not None:
            health["previous"] = previously
        outcome["base_health"] = health
        self.last_held_out = None
        if self.held_out is not None:
            outcome["held_out"] = {
                "skipped": "check measures only the selected TRAIN batch; no held-out evaluation ran",
            }
        notice = self.peer_notice()
        if notice is not None:
            outcome["peers"] = notice
        if self.examples is not None and judged.error is None:
            self.examples.record_check(revision, sequence)
        # The acceptance verdict on the Rust, on every run (an input that
        # is not presented one at a time still says whether it would pass).
        kept = dict(draw=draw, judged=judged, verdict=verdict, emission=emission,
                    revision=revision, sequence=sequence)
        if self.examples is not None:
            if emission is not None:
                self.round_candidate = emission.result
            if opening:
                outcome["example"] = self._opening_example(self.rotation_verdict(emission, judged))
                self._keep_check(outcome, **kept)
            else:
                # Kept before the rotation can swap the input in hand.
                self._keep_check(outcome, **kept)
                outcome["example"] = self.rotate_after_check(emission, judged, sequence)
        else:
            outcome["rotation_verdict"] = self.rotation_verdict(emission, judged, name="")
            self._keep_check(outcome, **kept)
        return outcome

    def _opening_example(self, verdict) -> dict[str, object]:
        if self.batch_episode():
            # The per-label readings are the check's own; the batch keeps its gate (DESIGN 20.140).
            from .examples import batch_goal_summary
            return {
                **{key: value for key, value in self.example_snapshot().items()
                   if key not in {"cursor", "time", "time_left_seconds", "variants"}},
                "opening_check": True, "goal": batch_goal_summary(self.episode_mark()),
                "correctness": {key: (verdict or {}).get(key) for key in
                                ("passed", "compiled", "shipped_test", "missing", "rotation")},
                "rotated": False, "round_ends": False,
                "not_counted": "automatic opening measurement; learner allowance is unchanged",
                "note": "The batch stays in hand so the learner can read this opening result.",
            }
        return {
            **{key: value for key, value in self.example_snapshot().items()
               if key not in {"cursor", "time", "time_left_seconds"}},
            "opening_check": True,
            "verdict": verdict,
            "rotated": False, "round_ends": False,
            "not_counted": "automatic opening measurement; learner allowance is unchanged",
            "note": "The batch stays in hand so the learner can read this opening result.",
        }

    # ------------------------------------------- the last complete measurement

    def measurement_components(self, revision: str) -> dict[str, object]:
        """Reuse a whole-input check under the same behavioral test contract.

        Chang, 2026-10-31: "check the rule head, if the rule is the same, just
        reuse result".  Code, runtime and limit identities are recorded beside
        the key (``measurement_context``) and never compared (agent/check_receipt.py).
        A changed test contract requires new evidence, even at the same rule head.
        """

        from ..check_receipt import SCHEMA
        from ...oracle.rust import TEST_CONTRACT

        examples = self.examples
        groups = perfunction.elf_groups(self.llvm, _module_functions(self.llvm))
        return {
            "schema": SCHEMA,
            "test_contract": TEST_CONTRACT,
            "input": _source_digest(self.llvm),
            # A whole ELF's fact identity deliberately excludes labels. A
            # measured result also depends on which entry each label judges,
            # including when this is one ElfInput rather than a Batch.
            "label_bindings": None if groups is None else [
                {"input": elf.source_digest,
                 "labels": [[name, elf.entries[name], elf.functions[name]] for name in names]}
                for elf, names in groups
            ],
            "revision": revision,
            "presentation": None if examples is None else {
                "functions": list(examples.functions), "groups": examples.groups,
                "sample_unit": examples.sample_unit,
            },
        }

    def measurement_context(self) -> dict[str, object]:
        """What measured a stored check: recorded in its receipt for readers, never part of the key."""

        from ..check_receipt import framework_digest, training_runtime

        return {
            "framework": framework_digest(),
            "runtime": training_runtime(),
            "identity": self._feedback_identity(),
            "learning_limits": limits_fingerprint("learning", "binary_tests"),
            "readability_threshold": self.readability_threshold,
            "stop_after_tests": self.stop_after_tests,
        }

    def _keep_check(self, outcome: dict, *, draw, judged, verdict, emission, revision, sequence) -> None:
        """Keep a whole-input check so a restart can serve it when nothing it depends on moved."""

        if not _reuse_enabled():
            return
        from ..check_receipt import complete, store

        ok, reasons = complete(draw=draw, judged=judged, verdict=verdict)
        try:
            outcome["measurement_kept"] = store(
                self.repository, self.measurement_components(revision), outcome, tool="check",
                sequence=sequence, verdict=self.rotation_verdict(emission, judged) if self.examples is not None else None,
                complete_=ok, reasons=reasons, measured_with=self.measurement_context(),
            )
        except Exception as error:  # noqa: BLE001 - keeping a measurement never fails the check
            outcome["measurement_kept"] = {"complete": ok, "kept": False, "error": f"{type(error).__name__}: {error}"}

    def served_opening_check(self) -> dict[str, object] | None:
        """The last complete check of this exact input at this rule head, or None.

        Chang, 2026-10-10: "reuse the last complete measurement"; 2026-10-31: the
        rule head decides, not code or runtime identities.  Restores what
        the controller and the learner's first turn read from a check (issues,
        the checked revision); the evaluated programs themselves are not in
        memory, and the served outcome says so.
        """

        self.measurement_reuse = None
        if not _reuse_enabled():
            return None
        from ..check_receipt import load

        sequence, program = self.repository.effective_snapshot()
        self.overlay.rebase(program)
        outcome, receipt, why = load(self.repository, self.measurement_components(program.revision))
        if outcome is None:
            self.measurement_reuse = {"served": False, "why": why}
            return None
        self.issues = tuple(LLMIssue.load(item) for item in outcome.get("issues") or ()
                            if isinstance(item, Mapping))
        self._issues_at = sequence
        if self.examples is not None:
            self.examples.record_check(program.revision, sequence)
        served_from = {"tool": receipt.get("tool"), "measured_at_staged_rules": receipt.get("staged_rules"),
                       "revision": program.revision, "key": receipt.get("key")}
        self.measurement_reuse = {"served": True, **served_from}
        outcome = {**outcome, "revision": program.revision, "staged_rules": sequence, "served_from": served_from,
                   "served_note": (
                       "This opening measurement is the last complete check of this exact input at this "
                       "exact rule revision, served without evaluating because the rule head has not "
                       "changed since it was measured. Its programs are not in "
                       "memory: read_rust, trace_fact, try_oracle and query_facts over derived relations need "
                       "an evaluation first; try_emit(functions=[...]) evaluates the whole ELF of each "
                       "label it names.")}
        outcome.pop("measurement_kept", None)
        # A served measurement may predate the goal (DESIGN 20.126): read the goal rows and the verdict
        # from its judged levels now, so the first turn sees the same columns a fresh check shows.
        from ..oxidizer_mark import judge, reference_for
        per_function = (outcome.get("levels") or {}).get("per_function") or {}
        references, marks = {}, {}
        for name, entry in per_function.items():
            rust = ((entry or {}).get("levels") or {}).get(GATE_LEVEL) if isinstance(entry, Mapping) else None
            rust = rust if isinstance(rust, Mapping) else {}
            reference = reference_for(self.check_corpus, name)
            references[name] = reference
            marks[name] = judge(rust.get("readability"), rust.get("function_plan"), reference, function=name,
                                not_scored="" if rust else "no judged Rust", rust_reading=rust.get("rust_reading"))
        outcome["oxidizer_references"] = references
        outcome["oxidizer_mark"] = marks
        self._oxidizer_marks = marks
        if self.examples is not None:
            # Rotation policy can change while the underlying measured outcomes
            # remain reusable. Recompute eligibility from each saved raw reading.
            from ..rotation_policy import batch_tests, test_rate
            verdict = dict(receipt.get("rotation_verdict") or {})
            verdict["rotation"] = batch_tests({name: test_rate(
                ((per_function.get(name) or {}).get("levels") or {}).get(GATE_LEVEL) or {})
                for name in self.episode_labels()})
            outcome["example"] = self._opening_example(verdict)
        return outcome

    def check_held_out(self, *, sequence: int | None = None) -> dict[str, object] | None:
        """Run the same shared rules over functions the model never inspected.

        The verdict comes back, the facts and texts do not.  Nothing that could
        name a withheld function leaves this method.
        """

        if self.held_out is None:
            return None
        names = list(_module_functions(self.held_out))
        withheld_names = sorted(set(map(str, names)), key=len, reverse=True)

        def withheld(text: object) -> str:
            masked = str(text)
            for name in withheld_names:
                masked = masked.replace(name, "<held-out function>")
            return masked

        report: dict[str, object] = {
            "functions": len(names),
            "note": (
                "These functions were held out of your sample. You cannot query "
                "or trace their facts."
            ),
        }
        if not names:
            report["ran"] = False
            report["clean"] = False
            report["error"] = "the judged sample names no functions"
            return report
        started = time.monotonic()
        try:
            draw = self._evaluate(
                tool="check_held_out", started=started, module=self.held_out
            )
        except (EngineError, LLMError) as error:
            report["ran"] = False
            report["clean"] = False
            report["error"] = withheld(str(error) or first_line(error))
            return report
        counted = draw.derived
        if counted is not None:
            self._held_out_derived.record(
                sequence=(
                    self.repository.sequence() if sequence is None else int(sequence)
                ),
                track=self.track,
                functions=len(names),
                counts={
                    rule.identifier: int(counted.get(rule.identifier, 0))
                    for rule in self.overlay.program.rules
                },
            )
            report["derived_held_out"] = (
                "recorded: read_rules now annotates each rule with the rows "
                "it landed on this judged run"
            )
        emission = from_draw(draw, tool="check_held_out", sequence=sequence or 0)
        judged = judge(
            self.decompiler.oracle,
            self.held_out,
            emission,
            tool="check_held_out",
            source_name=self.held_out.source_name,
        )
        if judged.error is not None:
            report["oracle_error"] = withheld(str(judged.error))
        report["ran"] = bool(draw.ran)
        report["emitted"] = len(draw.emitted)
        report["refused"] = len(draw.refused)
        if draw.refused:
            groups: dict[str, int] = {}
            for run in draw.refused:
                key = withheld(first_line(run.error) if run.error else "refused")
                groups[key] = groups.get(key, 0) + 1
            report["refusals"] = dict(sorted(groups.items(), key=lambda item: -item[1]))
        threshold = self.readability_threshold
        verdict = judged.verdict
        if verdict is not None:
            covered = coverage(verdict, emitted=len(draw.emitted), total=len(draw.runs),
                               refused=len(draw.refused))
            report["per_level"] = covered["per_level"]
            report["highest_level_passed"] = covered["highest_level_passed"]
            passing = [reading for reading in verdict.functions.values()
                       if reading.judged and reading.reading(GATE_LEVEL).passed(threshold)]
            report["passing_at_ast"] = len(passing)
            from ...oracle.oxidizer_eval import summarize

            graded = [reading.reading(GATE_LEVEL).readability for reading in verdict.functions.values()
                      if reading.reading(GATE_LEVEL).readability is not None]
            report["readability"] = summarize(graded)
            report["readability_note"] = (
                f"Oxidizer-eval's metrics, the mean over the {len(graded)} graded of {len(names)} held-out "
                "functions beside the Source mean, each with its direction; an ungraded function is not in the mean"
            )
        report["clean"] = bool(
            draw.ran
            and verdict is not None
            and "oracle_error" not in report
            and report.get("passing_at_ast") == len(names)
        )
        report["seconds"] = round(time.monotonic() - started, 1)
        return report
