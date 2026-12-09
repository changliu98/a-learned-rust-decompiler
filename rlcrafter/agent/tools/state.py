from __future__ import annotations

from ...limits import get as get_limit

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, Sequence
from ..observation import ObservationStore
from ..emission import Emission, Evaluation
from ..errors import LLMError, LLMIssue
from ..inputs import _module_functions, _module_is_lifted, _source_digest
from ..memo import HealthLedger, _BaseHealth, _HeldOutDerived, _OracleMemo
from ..measurements import MeasurementHistory, rule_receipt
from ..reporting import _DEFAULT_R2I_THRESHOLD
from ...pipeline.decompiler import Decompiler, RunResult
from ...pipeline.decompiler import PUBLISHED as EMISSION_PUBLICATIONS
from ...engine import EngineError, KnowledgeBase, assemble_pipeline
from ...rulebase.repository import RuleRepository
from ...rulebase.overlay import RuleOverlay
from ...reader.facts import AssemblyModule, fact_schema
from ...input_kind import FUNCTION_RELATION


@dataclass(frozen=True)
class _Pointing:
    """Where the reading tools point: one draw's runs, the focused function,
    and the error the tools are pointed at.

    One value keeps the graph, focus and error tied to one evaluation of
    an identified published revision.
    """

    runs: Mapping[str, object]
    draw: object
    focus: str
    error: object


class WorkerState:
    """One worker's round state, all of it, declared in one place.

    Every tool class below reads and writes exactly these attributes; nothing
    else holds worker state.  What used to be eleven attributes describing one
    thing -- which C is currently in hand, from which base, produced by which
    tool, covering how much of the draw -- is now two ``Emission`` values
    and one transition (``_remember``), because keeping eleven fields in step
    by hand is what produced every "two tools described two programs" defect
    this package has had to repair.
    """

    def __init__(
        self,
        decompiler: Decompiler,
        repository: RuleRepository,
        overlay: RuleOverlay,
        llvm: AssemblyModule,
        *,
        result: RunResult | None,
        error: EngineError | None,
        issues: Sequence[LLMIssue] = (),
        r2i_threshold: float = _DEFAULT_R2I_THRESHOLD,
    ):
        self.r2i_threshold = float(r2i_threshold)
        # The Rust gate's readability bar (learning.readability_threshold),
        # checked on the Rust; the controller hands it in under its historical name.
        self.readability_threshold = float(r2i_threshold)
        self.decompiler = decompiler
        self.current_decompiler = decompiler
        self.repository = repository
        self.overlay = overlay
        self.llvm = llvm
        self.check_batch_size = len(_module_functions(llvm))
        # The module the round loaded, whole.  Under one-function-at-a-time
        # presentation (tools/examples.py) the input in hand is this module
        # rescoped to the presented function, `examples` is the cursor over
        # the list that check rotates, and the round's candidate is the last C
        # a check spelled, kept past the rotation that clears the emission.
        self.round_module = llvm
        self.examples = None
        self.round_candidate: RunResult | None = None
        self.check_corpus: Path | None = None
        self.auto_correctness = get_limit("learning.auto_correctness")
        self._feedback_scope: tuple[str, ...] = ()
        self._feedback_passed: set[str] = set()
        self._feedback_job: dict | None = None
        self._feedback_programs = None
        self._feedback_baseline = None
        # The optimization levels a comparison is restricted to (a workspace job
        # carries its request's; the controller reads its track's
        # feedback_policy) and what the workspace said about the last publication.
        self._feedback_levels: tuple[str, ...] = ()
        self._feedback_receipt: dict | None = None
        self.stop_after_tests = 0
        self.stop_test_functions: tuple[str, ...] = ()
        # Whether this input is lifted, decided once: read_guidance serves the
        # de-lifting ladder exactly when there is something to de-lift.
        self.lifted = _module_is_lifted(llvm)
        self.track = repository.track or "(default)"

        # ------------------------------------------------------- emissions
        # The shared base's emission (check / try_emit), or None when nothing
        # spelled on it.  This is the round's candidate.
        self.emission: Emission | None = (
            Emission(result, tool="run", sequence=repository.sequence())
            if result is not None
            else None
        )
        # The last emission that SUCCEEDED, kept past a failure.  read_rust exists
        # so a worker never loses the C, and a failed try_emit used to clear it
        # and take it away mid-iteration -- with try_emit as the iteration loop
        # that is most of the time.  It is served stale and labelled stale;
        # query_facts and trace_fact still describe the most recent evaluation,
        # because those read a knowledge base and this is a text.
        self.spelled: Emission | None = self.emission
        # Which published-revision evaluation the rule annotations describe.
        self.evaluation: Evaluation | None = (
            Evaluation(tool="run", sequence=repository.sequence(), ran=True, draw=False)
            if result is not None
            else None
        )

        self.last_error = error
        self.issues = tuple(issues)
        # One program per function (rlcrafter/pipeline/perfunction.py): every function's run,
        # by name, and which one the reading tools are pointed at.  Empty until
        # the first fan-out, and empty is the pre-split behaviour exactly.
        self.function_runs: dict = {}
        # Source-only views are built lazily, without Datalog or an
        # oracle. They keep reading tools usable before the first evaluation.
        self._source_knowledge: dict[str, KnowledgeBase] = {}
        self.team_shared = None
        self.focus: str = ""
        self.last_draw = None
        # Where the reading tools pointed after the last shared-base
        # evaluation, so `_restore_checked` can put them back after a trial.
        # The base sequence `issues` and `last_error` describe.  A memo hit at
        # that same sequence can then serve this worker its own full issue list
        # instead of the memo's one-line summary.
        self._issues_at = repository.sequence()
        self.held_out: AssemblyModule | None = None
        self.last_held_out: dict[str, object] | None = None
        self._still_at: tuple[int, int, float] | None = None
        # Cursor over hold reports, so a worker is told each peer's conclusion
        # once.  A timestamp rather than a count: broadcasts are trimmed to the
        # last few, so an index would silently skip.
        self._broadcasts_seen: str = ""
        # How much of the shared log this worker has already been told about.
        # Peers stage into the same base continuously, so the position is what
        # turns "the base moved" into a specific, attributable notification.
        self.staged_seen = repository.sequence()
        self._source_digest = _source_digest(llvm)
        # What a bare evaluation of this base did, shared with the pool.  The
        # ledger binds this worker's input digest and track, which never
        # change for a round, so no caller passes them by hand -- and it keeps
        # the rule every one of those callers had to remember separately: a
        # memo is advisory, so nothing here raises.
        self.health = HealthLedger(
            _BaseHealth(repository), digest=self._source_digest, track=self.track
        )
        self._oracle_memo = _OracleMemo(repository)
        # Per-rule rows landed on the pool's last judged run: the one
        # attribution the withheld sample publishes, read back into read_rules
        # as `derived_held_out`.
        self._held_out_derived = _HeldOutDerived(repository)
        # Every stored observation of this track (rlcrafter/agent/observation.py),
        # and which observation last rendered each function's section: what
        # read_observation and read_feedback read back.  The controller's
        # message desk writes both.
        self.observations = ObservationStore(
            repository.directory.parent / "observations" / (repository.track or "default")
        )
        self.latest_evaluation: dict[str, str] = {}
        self.measurements = MeasurementHistory(self.observations.directory / "measurements")
        self.measurement_changes: dict = {}
        self.read_budget = get_limit("feedback.read_chars")
        # Cursor over peer failures, so one is reported once rather than every
        # turn until it scrolls out of the memo.
        self._failures_seen: str = ""
        # The live hold this worker has been told about, so a hold that lapses
        # without a release can be reported as having lapsed.  A holder that
        # dies stops blocking its peers silently, which is right; leaving them
        # waiting for a summary that is never coming is not.
        self._hold_seen: dict[str, object] | None = None

    # ------------------------------------------------------ emission state

    @property
    def current_emission(self) -> Emission | None:
        """The latest measured emission, bound to its published revision."""
        return self.emission

    @property
    def last_result(self) -> RunResult | None:
        """The round's most recent output from the published rule base."""
        if self.examples is not None and self.round_candidate is not None:
            return self.round_candidate
        return self.emission.result if self.emission is not None else None

    def require_direct_checkpoint(self, payload: object) -> None:
        """Do not silently discard or apply private work from an older workflow."""
        if isinstance(payload, dict) and payload.get('clauses'):
            raise LLMError('This checkpoint contains legacy unpublished edits. Stop the worker and explicitly publish or archive them before using the direct rule-base workflow; nothing was applied.')

    def _remember(
        self,
        emission: Emission | None,
        *,
        tool: str,
        sequence: int,
        draw,
        private: bool = False,
        scope: Sequence[str] = (),
        error: object = None,
        program=None,
        recorded_changes=None,
    ) -> None:
        """Adopt one evaluation's outcome, whole.

        The single transition.  Every attribute describing "what was last
        evaluated and what it spelled" moves here together, so there is no
        state in which one of them has been updated and another has not --
        which is the only way the eight hand-written copies of this block
        could disagree, and they did, four separately-repaired times.

        That includes where the reading tools point.  The focused function is
        the first that failed, which is the one a worker almost always wants
        next; a clean draw leaves them on the first function, and the model
        moves them with ``function=``.  ``last_error`` follows the focus,
        because that is what it means: the error the reading tools are
        currently pointed at.  It is also what the round-opening path reads to
        recognise a cold start.  ``error`` overrides it for a fault that is
        not any function's -- the oracle harness failing on a draw that ran.

        ``scope`` is the functions the evaluation was narrowed to, empty for
        the whole draw; it travels on the ``Evaluation`` so a later comparison
        knows how far this reading reaches as a baseline.
        """

        if private:
            raise LLMError("Private evaluation is retired; measurements name published revisions")
        runs = tuple(getattr(draw, "runs", ()) or ())
        if recorded_changes is not None:
            # A workspace job already recorded this track's observation. Its
            # controller adopts the same result, not a second measurement of it.
            self.measurement_changes = recorded_changes
        elif draw is not None:
            rules = rule_receipt(self.overlay.program if program is None else program)
            if emission is not None:
                emission = replace(emission, rule_ids=rules)
            try:
                self.measurement_changes = self.measurements.record(
                    source=self._source_digest, emission=emission, runs=runs, rules=rules,
                    sequence=sequence, tool=tool, private=private, repository=self.repository)
            except Exception as failure:  # a receipt failure cannot discard an evaluation
                self.measurement_changes = {run.function: {"history": {
                    "status": "unavailable", "note": f"Change report unavailable: {failure}"}} for run in runs}
        broken = next((run for run in runs if not run.ok), None)
        evaluation = Evaluation(
            tool=tool,
            sequence=sequence,
            ran=bool(getattr(draw, "ran", False)),
            draw=True,
            derived=getattr(draw, "derived", None),
            refused=tuple(run.function for run in getattr(draw, "refused", ())),
            scope=tuple(scope),
        )
        pointing = _Pointing(
            runs={run.function: run for run in runs},
            draw=draw,
            focus=(broken or runs[0]).function if runs else self.focus,
            error=(
                error
                if error is not None
                else (broken.error if broken is not None else None)
            ),
        )
        self.evaluation = evaluation
        self._point(pointing)
        self.emission = emission
        if emission is not None:
            self.spelled = emission

    def _oracle_changes(self, emission: Emission, oracle: dict, *, tool: str = "try_oracle") -> dict:
        try:
            return self.measurements.record(
                source=self._source_digest, emission=emission, runs=emission.runs,
                rules=emission.rule_ids, sequence=emission.sequence, tool=tool,
                private=emission.private, repository=self.repository, oracle=oracle,
                only_oracle=True)
        except Exception as failure:  # a receipt failure cannot discard an oracle result
            return {run.function: {"history": {"status": "unavailable",
                    "note": f"Change report unavailable: {failure}"}} for run in emission.runs}

    def _point(self, pointing: _Pointing) -> None:
        """Move the reading tools, all four attributes at once."""

        self.function_runs = dict(pointing.runs)
        self.last_draw = pointing.draw
        self.focus = pointing.focus
        self.last_error = pointing.error

    def base_health_entry(self) -> dict[str, object] | None:
        """The memo's most recent measurement of the current base on this input.

        Read by the round-closing path to tell "unmeasured" from "already
        measured": a zero-turn round on a base the memo already holds has
        nothing new to check, and re-running the gate there spends minutes
        re-measuring a constant.
        """

        return self.health.find(self.repository.sequence())

    def refresh(self) -> None:
        """Re-read the shared rule base into this worker's view."""

        self.overlay.rebase(self.repository.effective_program())

    def _use_check_input(self, module: AssemblyModule, sequence: int) -> None:
        """Make the sampled check's input the input subsequent tools inspect."""

        self._use_input(module, sequence, tool="check")

    def _use_input(self, module: AssemblyModule, sequence: int, *, tool: str) -> None:
        """Make ``module`` the input subsequent tools inspect.

        The clauses survive an input change. Their old measurement and
        the previous input's C do not describe the new input.  ``tool`` names
        what changed it: a sampled check, or the example cursor moving on.
        """

        digest = _source_digest(module)
        if digest == self._source_digest and module.source_name == self.llvm.source_name:
            return
        self.llvm = module
        self._source_digest = digest
        self.lifted = _module_is_lifted(module)
        self.health = HealthLedger(_BaseHealth(self.repository), digest=digest, track=self.track)
        self._source_knowledge.clear()
        self.focus = ""
        self._remember(None, tool=tool, sequence=sequence, draw=None)
        self.spelled = None
        self.issues = ()
        self._issues_at = sequence
        self._feedback_job = self._feedback_programs = None
        self._feedback_scope = ()
        self._feedback_passed.clear()
        self._feedback_baseline = None
        self._feedback_receipt = None
        self._still_at = None
        self.current_decompiler = self.decompiler

    @property
    def knowledge(self) -> KnowledgeBase:
        """The facts the reading tools answer from.

        One function's, once a draw is one program per function
        (``rlcrafter/pipeline/perfunction.py``).  ``focus`` is which one -- the model picks it
        with the ``function`` argument the reading tools take, and every result
        that comes back says which function it was about, so a worker can never
        be looking at one function while reading another's rows.  With no focus
        this is the last whole run, which is what every pre-split path is.

        A refused function keeps its graph on the run (``FunctionRun.facts``),
        so a refusal's fact ids stay reachable.
        """

        focused = self.focused_run()
        if focused is not None and focused.facts is not None:
            return focused.facts
        if self.evaluation is not None and not self.evaluation.draw:
            return self.current_decompiler.engine.knowledge
        if self.team_shared is not None:
            # Every label of one ELF input has the same reader facts. Share a
            # paged copy by actual source identity, never by address or focus.
            from collections import OrderedDict
            from ...reader.training import ElfInput
            from ...engine.retained import KnowledgeStore
            from ...reader import rescope_module
            source = rescope_module(self.llvm, (self.focus,)) if self.focus else self.llvm
            if isinstance(source, ElfInput):
                from threading import RLock
                from ...pipeline.collection import protected
                key = (source.source_digest, self.overlay.program.revision,
                       self.decompiler.engine.max_facts, self.decompiler.engine.max_derivations)
                # Evidence tools run outside the conversation gate. Protect
                # this shared lazy cache separately, entering GC admission
                # before any lock a finishing reader could need.
                with protected(), self.team_shared.setdefault('source_lock', RLock()):
                    cache = self.team_shared.setdefault('source_knowledge', OrderedDict())
                    if key not in cache:
                        knowledge = KnowledgeBase(max_facts=self.decompiler.engine.max_facts,
                                                  max_derivations=self.decompiler.engine.max_derivations)
                        knowledge.add_many(((f.relation, f.values, f.provenance) for f in source.facts),
                            revision=self.overlay.program.revision, identifiers=source.fact_identifiers())
                        if 'source_store' not in self.team_shared:
                            self.team_shared['source_store'] = KnowledgeStore()
                        store = self.team_shared['source_store']
                        cache[key] = store.capture(knowledge)
                        while len(cache) > get_limit('pipeline.knowledge_resident_functions'):
                            cache.popitem(last=False)
                    cache.move_to_end(key)
                    return cache[key]
        if self.focus not in self._source_knowledge:
            from ...reader import rescope_module

            source = rescope_module(self.llvm, (self.focus,)) if self.focus else self.llvm
            knowledge = KnowledgeBase(
                max_facts=self.decompiler.engine.max_facts,
                max_derivations=self.decompiler.engine.max_derivations,
            )
            identities = getattr(source, "fact_identifiers", None)
            knowledge.add_many(
                ((fact.relation, fact.values, fact.provenance) for fact in source.facts),
                revision=self.overlay.program.revision,
                identifiers=identities() if callable(identities) else None,
            )
            self._source_knowledge[self.focus] = knowledge
        return self._source_knowledge[self.focus]

    def _focus_note(self, function: str) -> dict:
        """The attribution every reading tool's answer carries.

        Chang, 2026-08-31: "when you present the error or info, attach the
        binary or function id".  Absent before the split because there was
        nothing to disambiguate; with 130 programs per draw an unattributed
        answer is a trap, so this is built here rather than at each call site.
        """

        run = self.function_runs.get(function)
        note: dict = {"object": self.llvm.source_name}
        if function:
            note["function"] = function
        if run is not None and run.function_id is not None:
            note["function_id"] = run.function_id
        elif function:
            for fact in self.llvm.facts:
                if fact.relation == FUNCTION_RELATION and str(fact.values[1]) == function:
                    note["function_id"] = fact.values[0]
                    break
        note["of_functions"] = len(_module_functions(self.llvm))
        if run is None and (self.evaluation is None or self.evaluation.draw):
            note["evaluation"] = "unmeasured"
            note["evaluation_note"] = (
                "Only source facts are available here. Derived facts and C "
                "have not been measured; use try_emit(functions=[...])."
            )
        behind = self._graph_behind(function)
        if behind is not None:
            # The graph's own sequence, once the base has moved past it: a
            # worker reading rows of an older base could not tell (2026-10-22,
            # four lanes read the run's opening graph after their publications).
            note["graph_sequence"], note["base_sequence"] = behind
        return note

    def _graph_behind(self, function: str) -> tuple[int, int] | None:
        """(the sequence ``function``'s graph was derived at, the base's) when the base is newer."""

        if function not in self.function_runs or self.evaluation is None:
            return None
        base = self.repository.sequence()
        return (self.evaluation.sequence, base) if base > self.evaluation.sequence else None

    def focused_run(self):
        """The ``FunctionRun`` the reading tools are pointed at, or ``None``."""

        if not self.function_runs:
            return None
        name = self.focus or next(iter(self.function_runs))
        return self.function_runs.get(name)

    def focus_on(self, function: object) -> str:
        """Point the reading tools at one function, by name; return that name.

        Refuses an unknown name with the list it could have been, because a
        function argument is the one thing a model cannot read off a previous
        error message -- the same reason ``_scoped_names`` names near misses.
        """

        if function is None:
            return self.focus or (
                next(iter(self.function_runs)) if self.function_runs else ""
            )
        name = str(function).removeprefix("@")
        if name not in self.function_runs and name not in _module_functions(self.llvm):
            known = sorted(set(self.function_runs) | set(_module_functions(self.llvm)))
            raise LLMError(
                f"this draw has no function {name!r}; it contains "
                f"{len(known)} function(s)"
                + (f": {known!r}" if known else "")
                + ". Each function is its own program now: read_rust, query_facts "
                "and trace_fact all take `function`, and every result names the "
                "function it is about."
            )
        self.focus = name
        return name

    def _graph_stage(self) -> str:
        """The stage that publishes a control-flow graph the counts read: none.

        The Rust emitters publish ``emit_count`` rows from their own text; no
        stage declares a graph relation a count is attributed to, so nothing is
        attributed rather than something being guessed.
        """

        return ""

    def _declared_relations(self, program=None) -> dict[str, list[str]]:
        """Every relation some stage declares, by the stages that declare it.

        Read off the assembled pipeline's own interfaces rather than a table
        here: ``rlcrafter/steps/<step>.yaml`` owns them and a copy would be a second
        source of truth.  An entry says who declares the name, not that any row
        exists -- which is exactly the distinction a cold start needs.
        ``program`` is this worker's view of the base unless named.
        """

        declared: dict[str, list[str]] = {}
        for stage in assemble_pipeline(self.overlay.program if program is None else program):
            step = stage.substep
            if step is None:
                continue
            name = stage.name or "base"
            for relation in (*step.inputs, *step.outputs):
                owners = declared.setdefault(str(relation), [])
                if name not in owners:
                    owners.append(name)
        return declared

    def _known_arity(self, relation: str) -> int | None:
        """This relation's column count, from live rows or a static vocabulary.

        The static half is the frontend's schema *and* what emission publishes.
        Both are known before any row exists, and a name whose arity is knowable
        must never be answered as unknown -- that is what turned an empty
        ``emit_count_at`` into "the relation was removed from the vocabulary".
        """

        for name, arity, _rows in self.knowledge.relations():
            if name == relation:
                return arity
        columns = fact_schema().get(relation) or EMISSION_PUBLICATIONS.get(relation)
        return len(columns) if columns else None
