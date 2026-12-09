"""One complete decompiler run from a stripped ELF's reader facts.

The Datalog engine owns rules, knowledge, and scheduled per-stage evaluation,
and nothing else; this module owns what a run is beyond that: asserting the
reader's evidence, driving the evaluation, assembling the target's Rust from
the ``rust_emit_*`` rows the rules derived (DESIGN.md 10.2), attaching the
function plan and the item placements, running the learner's reconstruction
steps, publishing what the assembler spelled, and -- when an oracle is attached
-- having the result judged.  The assembler, the oracle and the LLM controller
are held here; the engine never sees them, so fitted knowledge always re-enters
through this one trusted sequence.

The text is the agent's: the trusted assembler (``rlcrafter/emit/assemble.py``,
``contracts/emit.yaml``) only puts the rows together and refuses by name what
it cannot assemble.  Every emission is one :class:`~rlcrafter.emit.LevelEmission`
under the one level, ``rust``: the text when it assembled, every refusal by
name when it did not.
"""

from __future__ import annotations

from ..limits import get as get_limit

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from ..emit import LEVELS, LevelEmission, LevelRefusal
from ..library import library_facts
from ..emit.assemble import PUBLISHED as _EMISSION_PUBLISHED, assemble, emit_relation, language_of
from ..engine import (
    Engine,
    EngineError,
    KnowledgeBase,
)
from ..engine.provenance import Derivation
from . import budget, phase

if TYPE_CHECKING:
    from ..engine.incremental import BackendFactory
    from ..reader.facts import AssemblyModule
    from ..agent import LLMController


# The relations published after emission (contracts/emit.yaml): reserved,
# derived by no clause (rlcrafter.steps.check_program refuses one).
PUBLISHED: dict[str, tuple[str, ...]] = dict(_EMISSION_PUBLISHED)

# The relation that says a level holds rows for a target: its unit.
UNIT_RELATIONS: Mapping[str, str] = MappingProxyType({
    level: emit_relation(level, "unit") for level in LEVELS
})
# The level whose text readability is scored on: the one text level.
READABLE_LEVELS: tuple[str, ...] = ("rust",)


class _EvidenceError(EngineError):
    """An engine error that keeps the rows it was raised about.

    ``rows`` carries the (relation, values) evidence the failure named, so
    wrapping it as an engine error does not sever the chain back to the facts.
    """

    def __init__(
        self,
        message: str,
        *,
        rows: Sequence[tuple[str, tuple[object, ...]]] = (),
        related_relations: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.rows = tuple((str(relation), tuple(values)) for relation, values in rows)
        self.related_relations = tuple(dict.fromkeys(map(str, related_relations)))


class UnsupportedIR(_EvidenceError):
    """The pipeline cannot read this input safely (a reader-side refusal)."""


class EmissionRefused(_EvidenceError):
    """No level's emitter could spell what the rules derived.

    Its own class because it points at the half of the system a Datalog edit
    repairs: every refusal names the row it is about, and the rows are the
    rules'.  ``levels`` carries every level's emission (each refusal by name)
    so a reader can still say, level by level, where the chain broke; and
    ``violations`` lists each independent refusal with its rows.
    """

    levels: Mapping[str, tuple[LevelEmission, ...]] = MappingProxyType({})
    violations: tuple[tuple[str, tuple], ...] = ()


@dataclass(frozen=True)
class RunResult:
    # The text of the highest level whose language is Rust and which emitted,
    # one block per recovered target (the field keeps its historical name:
    # every reader of a result and every tool result carries ``c_source``).
    # Empty when no Rust-language level emitted; ``levels`` holds the rest.
    c_source: str
    knowledge: KnowledgeBase
    iterations: int
    # The oracle's verdict about this emission, when one was asked: on the
    # Rust path an ``rlcrafter.agent.judge.RustVerdict`` (per function, per
    # level: compiled, diagnostics, test cases, readability).
    oracle: object | None = None
    # (1-based line in c_source, first line of the element that claimed it, 0-based
    # position of the row in that line's text, relation, knowledge row) for attributed
    # lines only, sorted by line: the attribution of the level c_source carries.
    c_lines: tuple[tuple[int, int, int, str, tuple], ...] = ()
    # Kept for readers of the C printer's placement rows; the Rust levels
    # place nothing beyond their attributed lines, so this stays empty.
    c_placements: tuple[tuple[int, int, tuple], ...] = ()
    # (recovered function, "<level>.<metric>", value): what each level spelled,
    # published into ``knowledge`` as reserved ``emit_count`` rows.
    c_counts: tuple[tuple[object, str, float], ...] = ()
    # (recovered function, line, metric, value) located counts; the Rust
    # levels publish totals only, so this stays empty.
    c_located: tuple[tuple[object, int, str, int], ...] = ()
    # Each function's first line in ``c_source``, when this result is the
    # concatenation of one program per function (``rlcrafter/pipeline/perfunction.py``):
    # what puts a compile line and a read_rust line in one function's numbering.
    # Empty on a single-program run, which is the honest answer for text that
    # is one program's.
    offsets: Mapping[str, int] = MappingProxyType({})
    # The one line each REFUSED function's explanatory comment occupies.
    comments: Mapping[str, int] = MappingProxyType({})
    # How many functions the draw HAS, beside how many spelled.
    functions_total: int = 0
    # Input identity attached at emission, per recovered function.
    readability_inputs: Mapping[str, str] = MappingProxyType({})
    # Recovered function id -> the symbol its emissions define (func_<hex>).
    c_function_names: Mapping[str, str] = MappingProxyType({})
    # Recovered function id -> the binary sample (corpus variant) that owns it.
    c_function_samples: Mapping[str, str] = MappingProxyType({})
    binary_samples: tuple[str, ...] = ()
    source_name: str = ""
    # Every level's emission, keyed by level in ladder order: one
    # LevelEmission per recovered target that holds rows at that level (a
    # level holding no rows for any target is absent).  On a draw's whole-unit
    # view the tuples hold every function program's emissions.
    levels: Mapping[str, tuple[LevelEmission, ...]] = MappingProxyType({})
    # The recovered targets of this program (asm_scope(F, "target")), in order.
    targets: tuple[object, ...] = ()
    # Non-blocking stage diagnostics of this program's evaluation, such as a
    # failed reconstruction step that was skipped (DESIGN 20.24, 20.224).
    warnings: tuple[str, ...] = ()
    reader_diagnostics: tuple[dict, ...] = ()

    def emission(self, level: str, function: object = None) -> LevelEmission | None:
        """One level's emission: of ``function`` when given, else the first target's."""

        for emitted in self.levels.get(level, ()):
            if function is None or emitted.function == function:
                return emitted
        return None

    def highest(self, *, language: str | None = None, function: object = None) -> LevelEmission | None:
        """The highest level that emitted, optionally of one language and one target."""

        for level in reversed(LEVELS):
            for emitted in self.levels.get(level, ()):
                if function is not None and emitted.function != function:
                    continue
                if emitted.emitted and (language is None or emitted.language == language):
                    return emitted
        return None


def _publishable(metric: str, value: object) -> tuple[str, int]:
    """One measurement in the fact vocabulary: an integer, or per mille under a name that says so."""

    number = float(value)
    if number.is_integer():
        return metric, int(number)
    return metric + "_permille", int(round(number * 1000))


def publish_counts(knowledge, counts: Sequence[tuple[object, str, float]], *, source: str = "") -> tuple[str, ...]:
    """Publish what each level spelled as ``emit_count`` rows; return the ids that landed."""

    published: list[str] = []
    for function, metric, raw in budget.checked(counts):
        name, value = _publishable(metric, raw)
        knowledge.add(
            "emit_count",
            function,
            name,
            value,
            provenance=Derivation(
                "emission",
                source=source,
                detail=f"{value} {name} spelled for {function}",
            ),
        )
        identifier = knowledge.identifier("emit_count", (function, name, value))
        if identifier is not None:
            published.append(identifier)
    return tuple(published)


def _refusal_summary(level: str, emission: LevelEmission) -> str:
    first = emission.refusals[0].message if emission.refusals else "no text"
    more = f" (and {len(emission.refusals) - 1} more)" if len(emission.refusals) > 1 else ""
    return f"{level}: {first}{more}"


class Decompiler:
    """Own one decompiler run: the engine's knowledge in, per-level emissions and verdicts out."""

    def __init__(
        self,
        rules: str | Path | None = None,
        *,
        backend: "BackendFactory | None" = None,
        max_facts: int = get_limit("pipeline.max_facts"),
        max_derivations: int = get_limit("pipeline.max_derivations"),
        oracle: object | None = None,
        llm: "LLMController | None" = None,
        program=None,
        evaluation_mode: str | None = None,
        optimization_evidence=None,
    ):
        self.optimization_evidence = optimization_evidence
        # The machine an assembly module names (kept for readers of the run;
        # the assembler reads no machine description).
        self._machine = ""
        self.engine = Engine(
            rules,
            backend=backend,
            max_facts=max_facts,
            max_derivations=max_derivations,
            program=program,
            evaluation_mode=evaluation_mode,
        )
        # The Rust contracts are the emission boundary (contracts/emit.yaml
        # and the step files): no clause derives a reserved relation --
        # emit_count and emit_count_at among them, which this module publishes
        # after the assembler ran -- and a mirror relation, the
        # <level>_emit_* rows included, is derived only by the substep that
        # declares it.  Checked here as well as at staging, so a rule tree
        # loaded from a directory meets the same boundary.
        from ..steps import SubstepError, check_program

        try:
            check_program(self.engine.program, self.engine.pipeline)
        except SubstepError as error:
            raise EngineError(str(error)) from error
        self.oracle = oracle
        self.llm = llm
        self._optimization_warnings: tuple[str, ...] = ()

    @property
    def program(self):
        return self.engine.program

    def run(self, llvm: "AssemblyModule") -> RunResult:
        """Run the main pipeline over one loaded module."""

        from ..reader.contract import require_inputs
        require_inputs(llvm)
        if self.llm is not None:
            if getattr(llvm, 'machine', '') and not getattr(llvm, 'raw_disassembly', False):
                raise UnsupportedIR('learning requires stripped ELF / raw Capstone artifacts; '
                                    'legacy symbol-derived facts remain available for historical inspection only')
            return self.llm.run(self, llvm)
        from ..reader.training import ElfInput

        if getattr(llvm, "binaries", None) or isinstance(llvm, ElfInput):
            return self._run_batch(llvm)
        return self._run_once(llvm)

    def inspect(self, llvm: "AssemblyModule", *, stage: str | None = None) -> dict:
        """Evaluate real loaders and relation stages, without emission, oracle or learning."""
        from ..reader.contract import require_function
        from ..engine.provenance import fact_id
        import traceback
        require_function(llvm)
        engine = self.engine
        error = None
        iterations = None
        tables = {}
        try:
            with budget.scope(source=llvm.source_name):
                _, iterations = self._prepare_and_evaluate(llvm, stage=stage, capture_diagnostics=True)
                if stage is not None:
                    selected = next(s for s in engine.pipeline if s.name == stage)
                    def table(name, *, explain=False):
                        rows = engine.knowledge.rows(name)
                        ids = [fact_id(name, row) for row in budget.checked(rows)]
                        return dict(rows=rows, fact_ids=ids, **({'derivations': {
                            identifier: [d.snapshot() for d in engine.knowledge.derivations(identifier)]
                            for identifier in budget.checked(ids)}} if explain else {}))
                    step = selected.substep
                    tables['inputs'] = {name: table(name) for name in (step.inputs if step else selected.visible)}
                    tables['outputs'] = {name: table(name, explain=True) for name in
                                         (step.outputs if step else sorted({r.head.relation for r in selected.program.rules}))}
        except Exception as failure:
            error = dict(type=type(failure).__name__, message=str(failure), traceback=traceback.format_exc())
        result = dict(schema='rlcrafter.pipeline-inspection.v1', revision=self.program.revision,
                      input_id=llvm.source_digest, function_addr=llvm.function_entry,
                      function_endaddr=llvm.function_end, stage=stage,
                      status='failed' if error else 'completed', error=error, iterations=iterations,
                      emission_performed=False, oracle_performed=False,
                      reader_diagnostics=getattr(self, 'reader_diagnostics', []),
                      relations=[dict(relation=name, arity=arity, rows=count)
                                 for name, arity, count in engine.knowledge.relations()],
                      costs=engine.cost_report(), warnings=engine.stage_warnings())
        result['stage_diagnostics'] = {runtime.stage.name: runtime.diagnostics
                                       for runtime in (engine._runtimes or ()) if runtime.diagnostics}
        result.update(tables)
        result['snapshot_note'] = ('Tables describe completed evaluation. On failure, stage_diagnostics retains '
                                   'captured inputs and returned outputs; a failed stage publishes no rows.')
        return result

    def _run_batch(self, batch) -> RunResult:
        """Evaluate a cohort's independent function inputs with frozen rules.

        Each function has its own facts, program, output and private oracle
        record. Presentation concatenates the results with their offsets.
        """

        import time
        from . import perfunction

        def own() -> "Decompiler":
            # One engine per thread, as the learner's fan-out does; the judge
            # is asked once below, over every binary.
            return Decompiler(
                self.engine.rule_directory,
                backend=self.engine.backend,
                max_facts=self.engine.max_facts,
                max_derivations=self.engine.max_derivations,
                oracle=None,
                program=self.engine.program,
                optimization_evidence=self.optimization_evidence,
            )

        started = time.monotonic()
        runs = perfunction.run_functions(own, batch, list(batch.function_identities))
        draw = perfunction.gather(runs, seconds=time.monotonic() - started)
        if not draw.emitted:
            # Nothing to judge: a batch whose every binary refused is a refusal,
            # as one refused binary is on its own, never a success with comments.
            raise EmissionRefused(
                f"none of the {len(draw.runs)} binaries emitted at any level: "
                + "; ".join(f"{run.function}: {perfunction.first_line(run.error, 160)}" for run in draw.refused),
                related_relations=("capstone_binary", "asm_scope", *UNIT_RELATIONS.values()),
            )
        result = perfunction.as_run_result(draw, None)
        if self.oracle is None:
            return result
        from ..agent.emission import from_draw
        from ..agent.judge import judge

        phase.note("oracle", source=batch.source_name)
        # Keep the original label slices through the same oracle boundary the
        # learner uses. An aggregate is a reporting view: its concatenated
        # targets and source path cannot select each label's test record.
        judged = judge(self.oracle, batch, from_draw(draw, tool="run", sequence=0),
                       tool="run", source_name=batch.source_name)
        if judged.error is not None:
            raise judged.error
        if judged.verdict is None:
            raise EngineError(judged.reason)
        return replace(result, oracle=judged.verdict)

    def _run_once(self, llvm: "AssemblyModule") -> RunResult:
        # Per-function fan-out owns the outer scope. Direct callers open one
        # here too; the oracle keeps its own budget.
        with budget.scope(source=llvm.source_name):
            result = self._decompile(llvm)
        if self.oracle is None:
            return result
        phase.note("oracle", source=llvm.source_name)
        judge = getattr(self.oracle, "judge_result", None)
        if not callable(judge):
            raise EngineError(
                f"the attached oracle {type(self.oracle).__name__} cannot judge per-level "
                "emissions; attach rlcrafter.agent.judge.RustJudge"
            )
        verdict = judge(result, llvm)
        return replace(result, oracle=verdict)

    def run_program(self, llvm: "AssemblyModule") -> "ProgramRun":
        """Evaluate an independent input and emit its requested function.

        Every execution binds exactly one target entry. Combined inputs are refused.
        """

        with budget.scope(source=llvm.source_name):
            input_digest, iterations = self._prepare_and_evaluate(llvm)
            targets = self._targets()
            phase.note("emitting")
            levels = self._emit_levels(targets)
            # What the assembler spelled re-enters as facts, once per program:
            # the counts are evidence about every target it recovered.
            phase.note("publishing_counts")
            publish_counts(self.engine.knowledge, _level_counts(levels), source=llvm.source_name)
        return ProgramRun(
            source_name=llvm.source_name,
            knowledge=self.engine.knowledge,
            levels=MappingProxyType(dict(levels)),
            targets=tuple(targets),
            iterations=iterations,
            input_digest=input_digest,
            revision=self.engine.program.revision,
            warnings=getattr(self.engine, 'stage_warnings', tuple)() + self._optimization_warnings,
            reader_diagnostics=tuple(self.reader_diagnostics),
        )

    def target_result(self, program: "ProgramRun", module, label: str, entry: int) -> RunResult:
        """One label's slice of an ELF program: the recovered target at its entry address.

        Refuses by name, for this label alone, when the rules recovered no target
        whose identity is ``entry``, or when that target emitted at no level.  No
        nearest-address or signature fallback is used.
        """

        if not any(type(target) is int and target == entry for target in program.targets):
            shown = ", ".join(_shown(target) for target in program.targets[:6])
            more = f" and {len(program.targets) - 6} more" if len(program.targets) > 6 else ""
            error = EmissionRefused(
                f"no recovered target at {label}'s entry {entry:#x}: the rules named "
                f"{len(program.targets)} target(s) with asm_scope(F, \"target\") ({shown}{more}) and "
                f"none is {entry:#x}. A label is judged on the recovered target whose identity F is "
                "the address of its function's first instruction; no nearest-address or signature "
                "fallback is used",
                related_relations=("asm_scope", "asm_function"),
            )
            error.label = label
            raise error
        levels = {}
        for level, items in program.levels.items():
            own = tuple(item for item in items if item.function == entry)
            if own:
                levels[level] = own
        try:
            return self._result(module, levels, (entry,), program.iterations,
                                program.input_digest, publish=False, sample=label,
                                knowledge=program.knowledge,
                                warnings=program.warnings, reader_diagnostics=program.reader_diagnostics)
        except EmissionRefused as error:
            error.label = label
            raise

    def _prepare_and_evaluate(self, llvm: "AssemblyModule", *, stage: str | None = None,
                              capture_diagnostics: bool = False) -> tuple[str, int]:
        """Load one input's facts and evaluate the published pipeline over them: (input digest, iterations)."""

        from ..reader.contract import require_function
        require_function(llvm)
        self._function_entry = getattr(llvm, "function_entry", None)
        engine = self.engine
        input_digest = getattr(llvm, "source_digest", None) or hashlib.sha256(
            llvm.text.encode("utf-8")
        ).hexdigest()
        phase.note("preparing", source=llvm.source_name)
        self._optimization_warnings = ()
        self._optimization_context = dict(source=llvm.source_name, input_digest=input_digest)
        self._machine = getattr(llvm, "machine", "")
        engine.reset()
        self.reader_diagnostics = []
        # An ELF input's identities are computed once and reused (DESIGN.md 21).
        identities = getattr(llvm, "fact_identifiers", None)
        engine.knowledge.add_many(
            (
                (fact.relation, fact.values, fact.provenance)
                for fact in llvm.facts
            ),
            revision=engine.program.revision,
            identifiers=identities() if callable(identities) else None,
        )
        # The library module's rows (DESIGN.md 8.3): the pinned toolchain's std
        # as library_function facts, the same in every program.
        library = library_facts()
        if library:
            engine.knowledge.add_many(library, revision=engine.program.revision)
        # The input's declared interface (contracts/declared.yaml): its prepared signature
        # and type definitions, trusted facts beside the reader's when the input has them.
        from ..reader.declared import facts as declared_facts
        declared = declared_facts(llvm)
        if declared:
            engine.knowledge.add_many(declared, revision=engine.program.revision)
        # The program's reader clauses (DESIGN.md 14): the agent's own readers
        # of the stripped binary, run in the sandbox, their rows initial facts.
        if engine.program.readers:
            from ..reader.extension import ReaderError, reader_facts
            try:
                extension = reader_facts(engine.program.readers, llvm, diagnostics=self.reader_diagnostics)
            except ReaderError as error:
                raise EngineError(str(error)) from error
            if extension:
                engine.knowledge.add_many(extension, revision=engine.program.revision)
        # This run sequence is where a worker spends its multi-minute silences,
        # so each leg journals its phase.
        phase.note(
            "evaluating",
            backend=getattr(self.engine.backend, "name", None)
            or getattr(self.engine.backend, "__name__", "evaluator"),
            source=llvm.source_name,
        )
        from ..rulebase.optimization_evidence import scope as evidence_scope
        from ..reader.demand import scope as binary_scope
        with (evidence_scope(self.optimization_evidence, source=llvm.source_name, input_digest=input_digest),
              binary_scope(llvm)):
            iterations = engine.evaluate(through=stage, capture_diagnostics=capture_diagnostics)
        budget.check()
        return input_digest, iterations

    def _decompile(self, llvm: "AssemblyModule") -> RunResult:
        engine = self.engine
        input_digest, iterations = self._prepare_and_evaluate(llvm)
        targets = self._targets()
        phase.note("emitting")
        levels = self._emit_levels(targets)
        return self._result(llvm, levels, targets, iterations, input_digest, publish=True)

    # -- the per-level emission -------------------------------------------------

    def _targets(self) -> tuple[object, ...]:
        """The one target: the bound function's entry, or a refusal naming why there is none."""

        entry = getattr(self, '_function_entry', None)
        if entry is None:
            raise EmissionRefused('a function episode requires a bound single-function input')
        return (entry,)
    def _emit_levels(self, targets: Sequence[object]) -> dict[str, tuple[LevelEmission, ...]]:
        """Assemble the Rust of each target from its ``rust_emit_*`` rows, then attach the plan and the items.

        The assembler reads nothing but the four text relations; the item and
        plan validators refuse by name what the contracts do not admit.
        """

        levels: dict[str, tuple[LevelEmission, ...]] = {}
        from .parallel import ordered_map
        for level in LEVELS:
            def emit(function):
                budget.check()
                emission = assemble(self.engine.knowledge, function, level=level)
                from ..emit.rust_items import attach as attach_items
                emission = attach_items(self.engine.knowledge, emission)
                from ..emit.function_plan import attach
                emission = attach(self.engine.knowledge, emission)
                from ..emit.representation import attach_coverage_steps
                return attach_coverage_steps(self.engine.knowledge, self.engine.pipeline, emission)
            emitted = list(ordered_map(emit, list(targets)))
            if emitted:
                levels[level] = tuple(emitted)
        if 'rust' in levels:
            from ..rulebase.rust_optimization import RustOptimizationPass
            from ..rulebase.optimization_evidence import scope as evidence_scope
            # The reconstruction steps, in the order of the pipeline: each after every relation stage and
            # after the step whose Rust it reads (DESIGN 20.224). ``lineage`` carries what each returned
            # to the steps after it.
            lineage: dict[str, list] = {}
            for stage in self.engine.pipeline:
                optimizer = stage.substep
                if not isinstance(optimizer, RustOptimizationPass):
                    continue
                phase.note('reconstructing_rust', step=stage.name, source=self._optimization_context['source'])
                before = levels['rust']
                with evidence_scope(self.optimization_evidence, **self._optimization_context):
                    levels['rust'], warnings = optimizer.apply(levels['rust'], self.engine.knowledge,
                        revision=self.engine.program.revision, earlier=lineage, **self._optimization_context)
                from ..emit.representation import append_optimizer_coverage
                levels['rust'] = tuple(append_optimizer_coverage(old, new, stage)
                                       for old, new in zip(before, levels['rust'], strict=True))
                self._optimization_warnings += warnings
        return levels

    def _result(
        self,
        llvm,
        levels: Mapping[str, tuple[LevelEmission, ...]],
        targets: Sequence[object],
        iterations: int,
        input_digest: str,
        *,
        publish: bool,
        sample: str | None = None,
        knowledge=None,
        warnings: tuple[str, ...] | None = None,
        reader_diagnostics=None,
    ) -> RunResult:
        if not levels:
            raise EmissionRefused(
                f"no Rust rows for the recovered target(s) "
                f"{', '.join(_shown(function) for function in targets)}: nothing to emit. "
                "A target's text is assembled from its rust_emit_unit row and the rows under it "
                "(contracts/emit.yaml)",
                related_relations=("asm_scope", *UNIT_RELATIONS.values()),
            )
        emitted_any = any(item.emitted for items in levels.values() for item in items)
        if not emitted_any:
            refused = [
                (level, item) for level, items in levels.items() for item in items
            ]
            message = (
                "no level emitted: every level that holds rows refused. "
                + "; ".join(_refusal_summary(level, item) for level, item in refused)
            )
            error = EmissionRefused(
                message,
                rows=tuple(row for _level, item in refused for refusal in item.refusals for row in refusal.rows),
                related_relations=tuple(
                    relation for _level, item in refused for refusal in item.refusals
                    for relation in refusal.related_relations
                ),
            )
            error.levels = MappingProxyType(dict(levels))
            error.violations = tuple(
                (f"[{level}] {refusal.message}", refusal.rows)
                for level, item in refused
                for refusal in item.refusals
            )
            raise error
        names: dict[str, str] = {}
        for items in levels.values():
            for item in items:
                if item.symbol:
                    names.setdefault(str(item.function), item.symbol)
        parts: list[str] = []
        lines: list[tuple[int, int, int, str, tuple]] = []
        offset = 0
        for function in targets:
            best = None
            for level in reversed(LEVELS):
                found = [
                    item for item in levels.get(level, ())
                    if item.function == function and item.emitted and item.language == "rust"
                ]
                if found:
                    best = found[0]
                    break
            if best is None:
                continue
            text = best.text.rstrip("\n")
            for number, relation, row in best.lines:
                lines.append((offset + number, offset + number, 0, relation, tuple(row)))
            parts.append(text)
            offset += len(text.splitlines()) + 1
        c_source = ("\n\n".join(parts) + "\n") if parts else ""
        counts = _level_counts(levels)
        if publish:
            # What the assembler spelled re-enters as facts on every run, armed
            # oracle or not: the counts are evidence about this program.
            phase.note("publishing_counts")
            publish_counts(self.engine.knowledge, counts, source=llvm.source_name)
        return RunResult(
            c_source,
            self.engine.knowledge if knowledge is None else knowledge,
            iterations,
            None,
            tuple(lines),
            (),
            tuple(counts),
            (),
            readability_inputs={str(function): input_digest for function in targets},
            levels=MappingProxyType(dict(levels)),
            targets=tuple(targets),
            warnings=(tuple(warnings) if warnings is not None
                      else getattr(self.engine, 'stage_warnings', tuple)() + self._optimization_warnings),
            reader_diagnostics=tuple(self.reader_diagnostics if reader_diagnostics is None else reader_diagnostics),
            **self._emission_identity(llvm, names, sample=sample),
        )

    def _emission_identity(self, module, names: Mapping[str, str], *, sample: str | None = None) -> dict:
        """Carry the emitted names and raw sample ownership, never targets' private identities."""

        if sample:
            # One label's slice of an ELF program: the label owns the one
            # target it is judged on, bound by its entry address (target_result).
            return {"c_function_names": dict(names),
                    "c_function_samples": {function: sample for function in names},
                    "binary_samples": (sample,), "source_name": module.source_name}
        samples = {fact.values[0]: fact.values[1] for fact in module.facts
                   if fact.relation == "capstone_binary"}
        label = getattr(module, "label", "") or getattr(module, "sample_label", "")
        if label and len(samples) == 1:
            # A training binary answers to its <function>_<level> label
            # (rlcrafter/reader/training.py), the name its record carries; a
            # standalone build inside a batch manifest to its batch label.
            samples = {binary: label for binary in samples}
        owners = {}
        if len(samples) == 1:
            # The fan-out owns one complete raw binary per program; this
            # ownership is trusted input scope, not a recovered boundary.
            sample = next(iter(samples.values()))
            owners = {function: sample for function in names}
        elif samples:
            raw = {fact.values[1]: fact.values[0] for fact in module.facts
                   if fact.relation == "capstone_instruction"}
            claimed = {}
            for function, instruction, *_rest in self.engine.rows("asm_instruction"):
                claimed.setdefault(str(function), set()).add(raw.get(instruction))
            for function, binaries in claimed.items():
                if len(binaries) == 1 and next(iter(binaries)) in samples:
                    owners[function] = samples[next(iter(binaries))]
        return {"c_function_names": dict(names),
                "c_function_samples": owners, "binary_samples": tuple(samples.values()),
                "source_name": module.source_name}

@dataclass(frozen=True)
class ProgramRun:
    """One ELF program evaluated once (``Decompiler.run_program``).

    Every recovered target's per-level emissions and the program's knowledge,
    before any label is chosen; a label's result is a slice of it
    (``Decompiler.target_result``).
    """

    source_name: str
    knowledge: object
    levels: Mapping[str, tuple[LevelEmission, ...]]
    targets: tuple[object, ...]
    iterations: int
    input_digest: str
    revision: str
    # Non-blocking stage diagnostics of this evaluation (DESIGN 20.24).
    warnings: tuple[str, ...] = ()
    reader_diagnostics: tuple[dict, ...] = ()


def _level_counts(levels: Mapping[str, Sequence[LevelEmission]]) -> list[tuple[object, str, float]]:
    """What each level spelled, per target: the emit_count rows a program publishes."""

    counts: list[tuple[object, str, float]] = []
    for level, items in levels.items():
        for item in items:
            if item.emitted:
                for metric, value in sorted(item.counts.items()):
                    counts.append((item.function, f"{level}.{metric}", float(value)))
                if "lines" not in item.counts:
                    counts.append((item.function, f"{level}.lines", float(len(item.text.splitlines()))))
            else:
                counts.append((item.function, f"{level}.refusals", float(len(item.refusals))))
    return counts


def _shown(value: object) -> str:
    if type(value) is int and value >= 4096:
        return f"{value:#x}"
    return repr(value)


__all__ = [
    "Decompiler",
    "EmissionRefused",
    "PUBLISHED",
    "READABLE_LEVELS",
    "ProgramRun",
    "RunResult",
    "UNIT_RELATIONS",
    "UnsupportedIR",
    "publish_counts",
]
