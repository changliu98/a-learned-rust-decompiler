"""Plan and evaluate validated Datalog stages, then land their facts.

Pipeline assembly validates each logical stage's reads and ownership. Ordinary
fixpoints share one stratified program; custom controls remain barriers, with
their original restricted snapshots. The staged reference plan is also retained.

No rule gains a new read by combination: its body and declared contract are
unchanged. :class:`StageView` supplies external input rows and accumulates each
execution group's landings. Custom drivers additionally get their own private
controls, never a merged view of other stages' controls.

Nothing here caches or reuses an earlier evaluation (DESIGN 2.11): each stage
hands its complete inputs to its backend, and the FlowLog engine's own cache,
named by the ``--cache-dir`` argument the backend passes, is the only reuse.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import TYPE_CHECKING, Callable, Iterable, Mapping

from .engine import EngineError, Stage, is_operator
from .provenance import Derivation, fact_id
from ..steps import Substep

if TYPE_CHECKING:
    from .engine import KnowledgeBase, Value
    from .incremental import BackendFactory


Rows = tuple[tuple["Value", ...], ...]
Landing = tuple[str, tuple["Value", ...], Derivation]


@dataclass(frozen=True)
class StageResult:
    """What one stage's turn produced, ready to land into shared knowledge."""

    iterations: int
    landings: tuple[Landing, ...]



def combine_stages(pipeline: tuple[Stage, ...], *, split_recovery=False) -> tuple[Stage, ...]:
    """Keep each declared stage's execution and observation boundary intact."""
    return pipeline


class StageView:
    """One stage's whole world while it runs: its snapshot, and what it adds.

    Implements the ``SubstepRun`` protocol.  ``rows`` reads within the declared
    boundary as of scheduling, plus whatever this turn has derived or asserted;
    ``add`` is a trusted assertion into one of the substep's private control
    relations, ``publish`` projects a derived parent onto an explicitly declared
    trusted output, and ``evaluate`` advances the stage's own evaluator and folds
    its landings in.  Nothing here reaches shared knowledge until the scheduler
    lands the completed result.
    """

    def __init__(
        self,
        runtime: "StageRuntime",
        snapshot: Mapping[str, Rows],
        *,
        remaining_facts: int | None,
        max_facts: int,
        known_fact_ids: set[str] | None = None,
    ):
        self._runtime = runtime
        self._snapshot = snapshot
        self._remaining_facts = remaining_facts
        self._max_facts = max_facts
        self._pending: dict[str, list[tuple["Value", ...]]] = {}
        self._row_keys: dict[
            str, set[tuple[tuple[type, object], ...]]
        ] = {}
        self._landings: list[Landing] = []
        self._iterations = 0
        self._deadline_ticks = 0
        self._known_fact_ids = None
        # The parents tuple last found inside this view; known ids only grow,
        # so a pass citing one shared tuple for every row is checked once.
        self._validated_parents: tuple[str, ...] | None = None
        runtime.check_evaluation_deadline()
        if runtime.custom_run:
            if known_fact_ids is None:
                # A direct caller: hash the snapshot.  The scheduler passes the
                # identities the knowledge base already holds for these rows.
                known_fact_ids = set()
                for relation, rows in snapshot.items():
                    for row in rows:
                        self._check_deadline()
                        known_fact_ids.add(fact_id(relation, tuple(row)))
            self._known_fact_ids = set(known_fact_ids)
        runtime.check_evaluation_deadline()

    def _check_deadline(self, *, force: bool = False) -> None:
        self._deadline_ticks += 1
        if force or self._deadline_ticks % 4_096 == 0:
            self._runtime.check_evaluation_deadline()

    def check_evaluation_deadline(self) -> None:
        """Expose the active backend's pipeline budget to trusted stage control."""

        self._check_deadline(force=True)

    def record_diagnostics(self, **values) -> None:
        """Retain a custom pass's debug data even if it cannot publish rows."""
        if self._runtime.capture_diagnostics:
            self._runtime.diagnostics.update(values)

    def rows(self, relation: str) -> Rows:
        self._check_deadline(force=True)
        pending = self._pending.get(relation)
        base = self._snapshot.get(relation, ())
        return base if pending is None else (*base, *pending)

    @property
    def revision(self) -> str:
        return self._runtime.stage.program.revision

    @staticmethod
    def _row_key(values: tuple["Value", ...]) -> tuple[tuple[type, object], ...]:
        """Keep bool and int distinct while making membership constant-time."""

        return tuple((type(value), value) for value in values)

    def _keys(self, relation: str) -> set[tuple[tuple[type, object], ...]]:
        keys = self._row_keys.get(relation)
        if keys is None:
            keys = set()
            for row in self._snapshot.get(relation, ()):
                self._check_deadline()
                keys.add(self._row_key(tuple(row)))
            for row in self._pending.get(relation, ()):
                self._check_deadline()
                keys.add(self._row_key(tuple(row)))
            self._row_keys[relation] = keys
        return keys

    def add(
        self,
        relation: str,
        *values: "Value",
        parents: tuple[str, ...] = (),
        detail: str = "",
    ) -> bool:
        # An assertion is private run-control input, never a forged derivation:
        # into a relation the stage's own rules derive it would also bypass the
        # incremental instance, so the evaluator and the recorded model could
        # disagree.
        self._check_deadline()
        substep = self._runtime.stage.substep
        controls = frozenset(substep.controls) if substep is not None else frozenset()
        if relation not in controls:
            allowed = ", ".join(sorted(controls)) or "none"
            raise EngineError(
                f"{self._runtime.label} cannot assert into {relation!r}: its "
                f"declared private controls are {allowed}"
            )
        if relation in self._runtime.rule_heads:
            raise EngineError(
                f"{self._runtime.label} cannot assert into {relation!r}: "
                "its own rules derive it"
            )
        unknown = self._unknown_parent(parents)
        if unknown is not None:
            raise EngineError(
                f"{self._runtime.label} cannot assert {relation!r}: parent "
                f"{unknown!r} is not in its stage view"
            )
        row = tuple(values)
        keys = self._keys(relation)
        row_key = self._row_key(row)
        if row_key in keys:
            return False
        self._reserve_fact()
        label = self._runtime.label
        self._pending.setdefault(relation, []).append(row)
        keys.add(row_key)
        self._known_fact_ids.add(fact_id(relation, row))
        self._landings.append(
            (
                relation,
                row,
                Derivation(
                    "control",
                    parents=tuple(parents),
                    detail=detail or f"asserted by {label}'s run control",
                ),
            )
        )
        return True

    def publish(
        self,
        relation: str,
        *values: "Value",
        parents: tuple[str, ...],
        detail: str = "",
    ) -> bool:
        """Project a derived result onto an explicitly trusted output."""

        self._check_deadline()
        substep = self._runtime.stage.substep
        publications = (
            frozenset(substep.publishes) if substep is not None else frozenset()
        )
        if relation not in publications:
            allowed = ", ".join(sorted(publications)) or "none"
            raise EngineError(
                f"{self._runtime.label} cannot publish {relation!r}: its declared "
                f"trusted publications are {allowed}"
            )
        if relation in self._runtime.rule_heads:
            raise EngineError(
                f"{self._runtime.label} cannot publish {relation!r}: its rules "
                "also derive it"
            )
        if not parents:
            raise EngineError(
                f"{self._runtime.label} cannot publish {relation!r} without a "
                "derived parent"
            )
        unknown = self._unknown_parent(parents)
        if unknown is not None:
            raise EngineError(
                f"{self._runtime.label} cannot publish {relation!r}: parent "
                f"{unknown!r} is not in its stage view"
            )
        row = tuple(values)
        keys = self._keys(relation)
        row_key = self._row_key(row)
        if row_key in keys:
            return False
        self._reserve_fact()
        self._pending.setdefault(relation, []).append(row)
        keys.add(row_key)
        self._known_fact_ids.add(fact_id(relation, row))
        self._landings.append(
            (
                relation,
                row,
                Derivation(
                    "projection",
                    parents=tuple(parents),
                    detail=detail or f"published by {self._runtime.label}'s run control",
                ),
            )
        )
        return True

    def _unknown_parent(self, parents) -> str | None:
        """The first parent outside this stage view, or None."""

        if parents is self._validated_parents:
            return None
        assert self._known_fact_ids is not None
        unknown = next((parent for parent in parents if parent not in self._known_fact_ids), None)
        if unknown is None and type(parents) is tuple:
            self._validated_parents = parents
        return unknown

    def warn(self, message: str) -> None:
        """Record a non-blocking diagnostic of this stage's run; the check reports it."""

        self._runtime.warnings.append(str(message))

    def evaluate(self) -> int:
        self._check_deadline(force=True)
        if not self._runtime.stage.program.rules:
            return 0
        iterations, landings = self._runtime.evaluator.advance(
            self, max_new_facts=self._remaining_facts
        )
        if self._remaining_facts is not None:
            self._remaining_facts -= len(landings)
        for relation, values, _derivation in landings:
            if self._runtime.custom_run:
                self._pending.setdefault(relation, []).append(values)
                keys = self._row_keys.get(relation)
                if keys is not None:
                    keys.add(self._row_key(values))
            if self._known_fact_ids is not None:
                self._known_fact_ids.add(fact_id(relation, values))
        self._landings.extend(landings)
        self._iterations += iterations
        self._check_deadline(force=True)
        return iterations

    def _reserve_fact(self) -> None:
        if self._remaining_facts is None:
            return
        if self._remaining_facts <= 0:
            raise EngineError(f"knowledge limit of {self._max_facts} facts exceeded")
        self._remaining_facts -= 1

    def result(self) -> StageResult:
        return StageResult(self._iterations, tuple(self._landings))


class StageRuntime:
    """One stage's persistent evaluation state across a run's evaluate calls."""

    def __init__(
        self,
        stage: Stage,
        backend: "BackendFactory | None" = None,
    ):
        if backend is None:
            from .evaluator import Evaluator

            backend = Evaluator
        self.stage = stage
        self.label = f"substep {stage.name!r}" if stage.name else "the base stage"
        # Non-blocking diagnostics of the latest advance (a skipped optimization pass).
        self.warnings: list[str] = []
        self.diagnostics: dict = {}
        self.capture_diagnostics = False
        self.rule_heads = frozenset(
            rule.head.relation for rule in stage.program.rules
        )
        substep = stage.substep
        custom_run = substep is not None and type(substep).run is not Substep.run
        self.custom_run = custom_run
        self.backend = backend
        if custom_run:
            # A trusted driver can inspect declared inputs directly (restructure
            # compares whole graph snapshots), so its declared view is exact.
            self.snapshot_relations = frozenset(stage.visible)
        else:
            # The default driver only evaluates Datalog.  Its body atoms are the
            # complete set of rows it can observe; copying every declared input
            # into an empty or unrelated stage just retains millions of rows.
            self.snapshot_relations = frozenset(
                atom.relation
                for rule in stage.program.rules
                for atom in rule.body
                if not is_operator(atom.relation)
            )
        self._evaluator = None
        # What this stage last produced, for its cost report.
        self.last_result: StageResult | None = None
        self._custom_seconds: float | None = None
        self.representation_report = []

    def check_evaluation_deadline(self) -> None:
        check = getattr(self.backend, "check_evaluation_deadline", None)
        if callable(check):
            check()

    @property
    def evaluator(self):
        if self._evaluator is None:
            from .incremental import IncrementalEvaluator

            self._evaluator = IncrementalEvaluator(
                self.stage.program, self.backend, stage=self.stage.name
            )
        return self._evaluator

    def cost_report(self, top: int = 8) -> dict[str, object]:
        """This stage's slice of the pipeline's cost, in stage terms.

        ``iterations`` and ``landings`` describe the turn this stage last ran;
        ``seconds``, ``facts`` and the rule rankings come from its evaluator.  A
        stage with no clauses to run reports ``evaluated: false`` and carries
        neither.
        """

        report: dict[str, object] = {
            "stage": self.stage.name or "(base)",
            "evaluated": self._evaluator is not None,
            "rules": len(self.stage.program.rules),
            "iterations": 0 if self.last_result is None else self.last_result.iterations,
            "landings": 0 if self.last_result is None else len(self.last_result.landings),
            **({"role": self.stage.substep.role, "group": self.stage.substep.group,
                "representation": self.stage.substep.representation} if self.stage.substep else {}),
        }
        if self.stage.members:
            # Native evaluation is shared. Do not invent per-IR timings by
            # charging the same invocation to every logical substep.
            report["substeps"] = [s.name or "(base)" for s in self.stage.members]
        if self._evaluator is not None:
            evaluator_report = getattr(self._evaluator, "cost_report", None)
            if callable(evaluator_report):
                report.update(evaluator_report(top))
        if self._custom_seconds is not None:
            report.update(evaluated=True, seconds=round(self._custom_seconds, 6),
                          implementation="imperative", facts=len(self.last_result.landings) if self.last_result else 0)
        if self.warnings:
            report["warnings"] = list(self.warnings)
        if self.representation_report:
            report['instruction_accounting'] = self.representation_report
        return report

    def derived_by_rule(self) -> Mapping[str, int]:
        """Rows landed per clause in this stage, empty when it did not evaluate."""

        if self._evaluator is None:
            return {}
        counted = getattr(self._evaluator, "derived_by_rule", None)
        return counted() if callable(counted) else {}

    def advance(
        self,
        snapshot: Mapping[str, Rows],
        *,
        remaining_facts: int | None,
        max_facts: int,
        known_fact_ids: set[str] | None = None,
        target_instructions: Rows | None = None,
        target_entries: Rows | None = None,
    ) -> StageResult:
        self.last_result = None
        self.warnings = []
        self.diagnostics = {}
        self.representation_report = []
        if (self.custom_run and self.stage.substep.control not in ("optimization", "imperative")
                and not self.stage.program.rules and any(snapshot.values())):
            row_count = sum(len(rows) for rows in snapshot.values())
            raise EngineError(
                f"{self.label} received {row_count} input rows but has no rules "
                "to derive a successor state"
            )
        view = StageView(
            self,
            snapshot,
            remaining_facts=remaining_facts,
            max_facts=max_facts,
            known_fact_ids=known_fact_ids,
        )
        substep = self.stage.substep
        if substep is None:
            view.evaluate()
        else:
            started = time.monotonic()
            try:
                substep.run(view)
            finally:
                if substep.control in ("optimization", "imperative"):
                    self._custom_seconds = time.monotonic() - started
        if substep is not None and substep.role == 'step':
            from ..emit.representation import validate
            report = validate(view.rows(substep.representation),
                              target_instructions if target_instructions is not None else snapshot.get('capstone_instruction', ()),
                              target_entries if target_entries is not None else snapshot.get('capstone_entry', ()),
                              stage=substep.name)
            self.representation_report = report
            view.record_diagnostics(representation=report)
        self.last_result = view.result()
        return self.last_result


def build_runtimes(
    pipeline: tuple[Stage, ...],
    *,
    backend: "BackendFactory",
) -> tuple[StageRuntime, ...]:
    return tuple(StageRuntime(stage, backend) for stage in pipeline)


def pipeline_cost_report(
    runtimes: Iterable[StageRuntime], *, top: int = 8
) -> dict[str, object]:
    """One evaluation's cost and yield, merged across the stages, in stage order.

    The pipeline holds one evaluator per stage, so there is no single object
    that knows what a run cost; this is that object's job done in a function.
    Stage order is the schedule's order, which is the order a reader wants:
    an upstream stage that got slow is usually why a downstream one did.

    Units: ``seconds`` is wall clock, ``facts`` is rows held, ``derived`` and
    ``proposed`` are row counts, ``per_landed`` is proposed divided by derived.
    ``hottest`` and ``widest`` are the per-stage rankings re-sorted across every
    stage, so the answer to "which clause is costing this run" does not depend
    on knowing which stage to look in first.

    Empty ``stages`` means the pipeline has not evaluated yet -- not that it was
    free.
    """

    stages = [runtime.cost_report(top) for runtime in runtimes]
    hottest: list[dict] = []
    widest: list[dict] = []
    for stage in stages:
        for name, collected in (("hottest", hottest), ("widest", widest)):
            for row in stage.get(name, ()):  # type: ignore[union-attr]
                collected.append({"stage": stage["stage"], **row})
    hottest.sort(key=lambda row: -row["seconds"])
    widest.sort(key=lambda row: -row["per_landed"])
    # Clauses whose body parts share no variable (FlowLog's `cross_joins`),
    # largest product first, across every stage.
    crossed = [
        {"stage": stage["stage"], **row}
        for stage in stages
        for row in stage.get("cross_joins", ())  # type: ignore[union-attr]
    ]
    crossed.sort(key=lambda row: -row["combinations"])
    report = {
        "seconds": round(sum(float(stage.get("seconds", 0.0)) for stage in stages), 3),
        "facts": sum(int(stage.get("facts", 0)) for stage in stages),
        "iterations": sum(int(stage.get("iterations", 0)) for stage in stages),
        "silent_rules": sum(int(stage.get("silent_rules", 0)) for stage in stages),
        "stages": stages,
        "hottest": hottest[: max(top, 0)],
        "widest": widest[: max(top, 0)],
    }
    if crossed:
        report["cross_joins"] = crossed[: max(top, 0)]
    return report


def pipeline_derived_by_rule(runtimes: Iterable[StageRuntime]) -> dict[str, int]:
    """Rows landed per clause across every stage, keyed by rule identifier."""

    counts: dict[str, int] = {}
    for runtime in runtimes:
        counts.update(runtime.derived_by_rule())
    return counts


def _land(
    knowledge: "KnowledgeBase",
    result: StageResult,
    revision: str,
    check_deadline: Callable[[], None] | None = None,
) -> None:
    knowledge.add_many(
        result.landings,
        revision=revision,
        check_deadline=check_deadline,
    )


class _RunAhead:
    """Stages computed before their turn, on the function's Python workers (DESIGN 20.213).

    A stage is handed only its declared view (``Stage.visible``), and every
    relation in it is its own, runtime evidence, or produced by a stage named in
    ``after``. Once those producers have landed, that view is final: the stages
    between them and it land nothing it can read. Such a stage is computed while
    earlier, unrelated stages still run. Results land in pipeline order on the
    calling thread, so shared knowledge passes through the states of a serial
    run, and a failure is reported for the first failing stage in that order.

    ``concurrency.python_workers`` threads compute stages, their nested relation
    work serial; the calling thread takes each stage's inputs from shared
    knowledge before it starts, waits for the stage in hand and lands it, so a
    worker never touches shared knowledge.
    """

    def __init__(self, runtimes, completed, inputs, workers: int):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        self.runtimes, self.completed, self.inputs, self.workers = runtimes, completed, inputs, workers
        self.futures: dict[int, object] = {}
        self.cancelled = Event()
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rlcrafter-stage")

    def _advance(self, runtime: "StageRuntime", arguments: dict) -> StageResult:
        from ..pipeline.parallel import on_worker

        with on_worker(self.cancelled):
            runtime.check_evaluation_deadline()
            return runtime.advance(arguments.pop("snapshot"), **arguments)

    def _start(self, index: int) -> None:
        """Start the stage in hand and later stages whose producers have landed, in order, while a worker is free."""
        from contextvars import copy_context

        running = sum(1 for future in self.futures.values() if not future.done())
        for position in range(index, len(self.runtimes)):
            if running >= self.workers:
                return
            runtime = self.runtimes[position]
            if position in self.futures or not set(runtime.stage.after) <= self.completed:
                continue
            self.futures[position] = self.pool.submit(copy_context().run, self._advance, runtime, self.inputs(runtime))
            running += 1

    def result(self, index: int) -> StageResult:
        """The result of the stage in hand; while it runs, a freed worker takes the next ready stage."""
        from concurrent.futures import FIRST_COMPLETED, wait

        runtime = self.runtimes[index]
        while True:
            self._start(index)
            # Absent only while every worker still computes a stage started ahead of this one.
            future = self.futures.get(index)
            if future is not None and future.done():
                del self.futures[index]
                return future.result()
            wait([each for each in self.futures.values() if not each.done()], timeout=1.0,
                 return_when=FIRST_COMPLETED)
            runtime.check_evaluation_deadline()

    def close(self) -> None:
        self.cancelled.set()
        for future in self.futures.values():
            future.cancel()
        self.pool.shutdown(wait=True, cancel_futures=True)


def run_pipeline(
    runtimes: tuple[StageRuntime, ...],
    knowledge: "KnowledgeBase",
) -> int:
    """Run each stage after its declared producers and return total iterations.

    Every stage is evaluated over the rows its producers landed in this run;
    nothing is replayed from an earlier one (DESIGN 2.11).  A Datalog stage's
    clauses are registered with the knowledge base, which finds a landed row's
    witness when a reader asks for it.  With ``pipeline.stages_ahead`` a stage
    whose producers have landed is computed ahead of its turn (:class:`_RunAhead`);
    landing order, and so every snapshot and result, is that of the serial run.
    """
    iterations = 0
    completed: set[str] = set()
    names = {runtime.stage.name for runtime in runtimes}
    # The evaluation's memory watch, when one is open (DESIGN 20.37): which stage
    # runs, and a sample of every relation at each stage's end.
    from ..pipeline.memory import current_watch
    watch = current_watch()
    if watch is not None:
        # Which substep produces each relation, for its breakdown.
        watch.pipeline(runtimes)

    def inputs(runtime: StageRuntime) -> dict:
        """What one stage is handed: its declared view of the rows landed so far."""
        snapshot = {relation: knowledge.rows(relation) for relation in runtime.snapshot_relations}
        return dict(
            snapshot=snapshot,
            remaining_facts=(knowledge.max_facts - knowledge.fact_count if knowledge.max_facts else None),
            max_facts=knowledge.max_facts,
            known_fact_ids=(knowledge.fact_ids(snapshot) if runtime.custom_run else None),
            target_instructions=knowledge.rows('capstone_instruction'),
            target_entries=knowledge.rows('capstone_entry'),
        )

    ahead = None
    if len(runtimes) > 2 and not knowledge.max_facts:
        # A fact ceiling counts what earlier stages landed, so it keeps the serial run.
        from ..limits import get as get_limit
        from ..pipeline.parallel import width
        if get_limit('pipeline.stages_ahead') and width() > 1:
            ahead = _RunAhead(runtimes, completed, inputs, width())
    try:
        for index, runtime in enumerate(runtimes):
            if watch is not None:
                watch.stage(runtime, index, len(runtimes), knowledge)
            missing = set(runtime.stage.after) - names
            if missing:
                raise EngineError(
                    f"{runtime.label} waits on missing stage {sorted(missing)[0]!r}"
                )
            blocked = set(runtime.stage.after) - completed
            if blocked:
                raise EngineError(
                    f"{runtime.label} was scheduled before {sorted(blocked)[0]!r}"
                )
            try:
                runtime.check_evaluation_deadline()
                if ahead is not None:
                    result = ahead.result(index)
                else:
                    arguments = inputs(runtime)
                    result = runtime.advance(arguments.pop("snapshot"), **arguments)
            except EngineError:
                raise
            except BaseException as error:
                raise EngineError(f"{runtime.label}: {error}") from error
            if runtime.stage.program.rules:
                knowledge.register_witnesses(
                    runtime.stage.program.rules, runtime.stage.program.revision
                )
            _land(
                knowledge,
                result,
                runtime.stage.program.revision,
                runtime.check_evaluation_deadline,
            )
            iterations += result.iterations
            completed.add(runtime.stage.name)
            if watch is not None:
                watch.sample("stage_end")
    finally:
        if ahead is not None:
            ahead.close()
    return iterations


__all__ = [
    "Landing",
    "Rows",
    "StageResult",
    "StageRuntime",
    "StageView",
    "build_runtimes",
    "combine_stages",
    "pipeline_cost_report",
    "pipeline_derived_by_rule",
    "run_pipeline",
]
