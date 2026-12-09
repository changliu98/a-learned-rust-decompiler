"""Ink's own in-repo evaluator: one stage's Datalog, with its proofs.

This is the direct path. The other backends are translations — each hands Ink's
rules to a foreign engine, and each gives back rows with no explanation, so
``incremental.py`` has to re-join every rule a second time in Python to recover
the parents a traceback needs. That second pass is the expensive half of
provenance and none of it is necessary: the join that derives a fact already
knows which rows it read.

What that buys, in order of how much it matters here:

* **Witnesses at derivation time.** Every derived tuple records, at its first
  derivation, the rule that made it and the fact handles it read, in body-atom
  order, with negated subgoals contributing no parent — the same shape
  ``_Witness`` reconstructs, so ``trace_fact`` is unchanged. Handles are
  integers; rows are hashed into ``fact_id`` strings only at the boundary, once,
  for the facts actually being returned.
* **Stratified negation to any finite depth.** Strata are computed per stage
  program from its own dependency graph. Recursion through negation is refused
  statically, by name. Negation is a ground membership test against a completed
  lower stratum, over EDB and IDB alike.
* **From-scratch per rule revision.** A rule edit reopens the stage cold; warm
  re-evaluation across edits is the flowlog-interp daemon's job, and the
  rule-update IVM that used to live here was removed with that decision
  (2026-08-28) rather than kept as a second incremental implementation. Fact
  arrival within one revision stays incremental: ``advance`` re-offers rows
  freely and the cursors make re-offering free.

Values are Python scalars — no encoding layer — under the repo's typed-row rule:
``True`` and ``1`` are different rows, so every row key carries a bit mask of
which cells are booleans. Comparison operators keep Python's own equality
(``1 = True`` holds), exactly as the other backends' operator UDFs do; identity
of a *row* is the typed thing, identity of a *value* is not.
"""

from __future__ import annotations

from ..limits import get as get_limit

from contextlib import contextmanager
from contextvars import ContextVar
from math import inf
import os
from time import monotonic
from typing import Callable, Iterable, Iterator

from ..pipeline import budget
from .engine import variable_uuid_kind_in
from .engine import (
    Call,
    Expression,
    FunctionError,
    OperatorError,
    Program,
    Rule,
    Variable,
    apply_operator,
    evaluate,
    head_aggregate,
    is_operator,
    origin_notes,
    spell_term,
)
from .incremental import IncrementalError
from .provenance import fact_id


Value = str | int | bool | None
Fact = tuple[str, tuple[Value, ...]]
Witness = tuple[str, tuple[str, ...], str]

# Below these a clause is noise in a cost report.  A ranking that lists all
# 1,724 clauses of a live base is a ranking nobody reads, and what the report
# exists to do is name the two or three that cost the stage.
_COST_SECONDS_FLOOR = 0.01
_COST_PROPOSED_FLOOR = 1_000

def _pipeline_timeout() -> float:
    """The shared budget for one complete function pipeline, in seconds.

    The budget exists to turn a runaway derivation into a diagnosable failure
    naming its hottest rules, not to bound how long real work may take.  The
    default was half an hour on the reasoning that a lifted binary legitimately
    evaluates far longer than a fixture; it is **600 seconds -- ten minutes per
    FUNCTION PROGRAM** since 2026-09-12 (Chang), because the measurement that
    day said the space between ten minutes and an hour is empty.  Per program,
    not per draw: ``rlcrafter.pipeline.budget.scope`` opens the window in the function's own
    thread after it acquires a slot, through preparation, Datalog and
    emission. Direct engine callers still use :meth:`evaluation_scope`. A
    function the fan-out starts late gets the whole budget. On one exebench draw the same base spelled
    a 39-line function in 5s, a 140-line one in 2,096s and never finished a
    398-line one: the cost is superlinear in function size, so a program that
    misses six minutes does not make an hour either, and every extra minute of
    budget is a minute before the worker is told which programs timed out.
    ``RLCRAFTER_PIPELINE_TIMEOUT=0`` still removes it entirely for runs where only
    the operator decides when to stop.
    """

    seconds = get_limit("pipeline.seconds")
    return inf if seconds == 0 else seconds


_PIPELINE_TIMEOUT_SECONDS = _pipeline_timeout()


def _memory_limit() -> float:
    """The resident-memory ceiling for one pipeline, in bytes.

    The twin of the time budget above, for the same reason and with the same
    shape: a runaway derivation becomes a diagnosable failure naming its
    hottest rules instead of an unbounded consumption.  Memory needs its own
    ceiling because the time budget does not bound it -- an evaluation can
    reach the machine's whole memory well inside half an hour, and did.

    Measured 2026-08-24 02:16: six workers evaluating one lifted object grew
    until the kernel OOM killer fired inside the systemd unit the pool ran in.
    systemd marked that unit failed and restarted it, and stopping a unit tears
    down its entire cgroup, so six wrappers, six evaluations, the supervisor
    and both shells died in the same second -- no traceback, and not one
    ``END round=`` line from any wrapper, because the process that would have
    reported the failure was killed by it.  That is the one failure mode the
    run has no diagnosis for.

    A ceiling converts it into the failure the deadline already produces: this
    evaluation stops and names what was expensive, and every other worker keeps
    running.  The value is a byte count with an optional ``K``/``M``/``G``/``T``
    suffix; ``RLCRAFTER_MEMORY_MAX=0`` removes it entirely, and it is removed
    automatically where the resident size cannot be read.
    """

    raw = get_limit("pipeline.memory")
    scale = 1
    if raw[-1:].upper() in _MEMORY_SUFFIXES:
        scale = _MEMORY_SUFFIXES[raw[-1].upper()]
        raw = raw[:-1].strip()
    try:
        limit = float(raw)
    except ValueError as error:
        raise ValueError(
            "RLCRAFTER_MEMORY_MAX must be a number of bytes with an optional "
            f"K/M/G/T suffix, not {os.environ.get('RLCRAFTER_MEMORY_MAX')!r}"
        ) from error
    if limit < 0:
        raise ValueError("RLCRAFTER_MEMORY_MAX must not be negative")
    return inf if limit == 0 else limit * scale


_MEMORY_SUFFIXES = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


def _resident_bytes() -> int:
    """This process's resident size, or ``-1`` where it cannot be read.

    Opened by path on every call rather than through a cached descriptor: a
    descriptor on ``/proc/self/statm`` resolves at open time and keeps pointing
    at the opener, so after the oracle forks a child would be reading its
    parent's size.  The read costs ~27us against the ~8ms of row work between
    two checks, which is the reason it can afford to be the simple thing.
    """

    try:
        with open("/proc/self/statm", "rb") as handle:
            return int(handle.read().split()[1]) * _PAGE_SIZE
    except (OSError, IndexError, ValueError):
        return -1


_MEMORY_MAX_BYTES = _memory_limit()
if _MEMORY_MAX_BYTES != inf and _resident_bytes() < 0:
    _MEMORY_MAX_BYTES = inf

_DEADLINE_MASK = 4_095
_WHY_UNBOUND = object()
_PIPELINE_DEADLINE: ContextVar[float | None] = ContextVar(
    "ink_pipeline_deadline", default=None
)


class _BudgetExhausted(IncrementalError):
    """A shared pipeline budget ran out; saturation names its hottest rule."""


class PipelineTimeout(_BudgetExhausted):
    """One function program's time budget ran out.

    Public for the same reason as its sibling below: a worker must read "this
    program timed out" as its own category, not as an unattributed engine
    error.  It was private until 2026-09-12, and the cost of that was measured
    the same day -- three of four exebench workers spent an hour each on a
    single fan-out whose refusals arrived as `decompiler_error`, the kind that
    everywhere else means trusted code malfunctioned.  Both budgets are cost
    statements about the rules: one ran out of seconds, the other out of bytes.
    """


class MemoryExhausted(_BudgetExhausted):
    """The pipeline's resident-memory ceiling was reached.

    Public, like its sibling above, because it is a budget failure the model
    is told about by name: `rlcrafter/agent/reporting.py` reports it as
    `out_of_memory` so a worker reads "the rules I staged cost too much
    memory" rather than an unattributed engine error.
    """


def _gib(count: float) -> str:
    """A byte count at a scale that is readable at both ends of the range.

    The ceiling is 128 GiB and the fixtures run in tens of megabytes, and a
    single `:.1f` GiB format reports both the limit and the breach as "0.0 GiB"
    on a fixture -- a message that names neither number it exists to name.
    """

    for unit, scale in (("TiB", 1024**4), ("GiB", 1024**3), ("MiB", 1024**2)):
        if count >= scale:
            return f"{count / scale:.1f} {unit}"
    return f"{count / 1024:.1f} KiB"


def _check_memory() -> None:
    """Fail once this evaluation's resident size passes the ceiling."""

    if _MEMORY_MAX_BYTES == inf:
        return
    resident = _resident_bytes()
    if resident >= _MEMORY_MAX_BYTES:
        error = MemoryExhausted(
            f"out of memory: the process evaluating this pipeline reached {_gib(resident)} "
            f"resident during Datalog evaluation, at or above the "
            f"{_gib(_MEMORY_MAX_BYTES)} ceiling (RLCRAFTER_MEMORY_MAX); what this "
            f"evaluation itself held is its memory breakdown"
        )
        # What the evaluation held when it stopped (DESIGN 20.37).
        from ..pipeline.memory import sample_now
        error.limit = "pipeline_memory"
        error.breakdown = sample_now("pipeline_memory")
        raise error


def _remaining_timeout() -> float:
    budget.check()
    _check_memory()
    deadline = _PIPELINE_DEADLINE.get()
    if deadline is None:
        # A program under a window (perfunction opens one per program: the
        # whole-ELF window or the entry-rooted one) is bounded by that window
        # alone; only a direct engine caller without one takes this module's
        # default.  Taking the smaller of the two here re-imposed the 600 s
        # entry-rooted budget on every whole-ELF program (DESIGN 21, item 5).
        return budget.remaining() if budget.window() is not None else _PIPELINE_TIMEOUT_SECONDS
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise PipelineTimeout(
            f"the pipeline exceeded its window ({budget.describe(_PIPELINE_TIMEOUT_SECONDS)}) "
            "during Datalog evaluation"
        )
    return min(remaining, budget.remaining())


# ------------------------------------------------------------------ typed rows


def _mask(cells: tuple) -> int:
    """Which cells are booleans, so ``True`` never keys the same row as ``1``."""

    total = 0
    for position, value in enumerate(cells):
        if value is True or value is False:
            total |= 1 << position
    return total


def _row_key(values: tuple) -> tuple:
    return values, _mask(values)


def _key(values: tuple, positions: tuple[int, ...]) -> tuple:
    cells = tuple(values[position] for position in positions)
    return cells, _mask(cells)


def _same(left, right) -> bool:
    """Typed cell equality: a repeated variable may not unify ``True`` with 1."""

    if left is right:
        return True
    if (left is True or left is False) != (right is True or right is False):
        return False
    return left == right


def _sort_key(relation: str, values: tuple) -> tuple:
    """A total order over rows of mixed scalar types, for reported snapshots."""

    return relation, tuple(
        (0, False)
        if value is None
        else (1, value)
        if value is True or value is False
        else (2, value)
        if isinstance(value, int)
        else (3, value)
        for value in values
    )


# ------------------------------------------------------------- stratification


def _relation_atoms(rule: Rule):
    for atom in rule.body:
        if not is_operator(atom.relation):
            yield atom


def _program_inputs(program: Program) -> frozenset[str]:
    heads = {rule.head.relation for rule in program.rules}
    return frozenset(
        atom.relation
        for rule in program.rules
        for atom in _relation_atoms(rule)
        if atom.relation not in heads
    )


def _components(nodes: tuple[str, ...], edges: dict[str, list[str]]):
    """Tarjan's SCCs, iteratively and in sorted order, so strata never drift."""

    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    order = 0
    found: list[list[str]] = []
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(edges.get(root, ())))]
        index[root] = low[root] = order
        order += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, successors = work[-1]
            advanced = False
            for successor in successors:
                if successor not in index:
                    index[successor] = low[successor] = order
                    order += 1
                    stack.append(successor)
                    on_stack.add(successor)
                    work.append((successor, iter(edges.get(successor, ()))))
                    advanced = True
                    break
                if successor in on_stack:
                    low[node] = min(low[node], index[successor])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                found.append(component)
    return found


def stratification_error(program: Program) -> str | None:
    """Why this program cannot be stratified, or None if it can.

    Public so staging can ask the question before an append becomes every
    worker's.  Stratifiability is a static property of the clauses -- no facts,
    no evaluation -- and measured at 9ms over a 1,492-rule base against the
    206s replay beside it, so asking is free.  Not asking was not: on
    2026-08-23 one clause that recursed through negation reached the shared
    base, and 12 of the next 42 checks died on it across seven of eight
    workers, each check costing minutes and none of them the one that wrote it.
    """

    try:
        _stratify(program)
    except IncrementalError as error:
        return str(error)
    return None


def _stratify(program: Program) -> tuple[dict[str, int], tuple[tuple[Rule, ...], ...]]:
    """Assign every derived relation a stratum, or refuse the rule set by name.

    Negation across a recursive cycle has no fixpoint to compute, so it is a
    static refusal that names the clauses forming the cycle rather than a
    silently wrong answer or a non-terminating turn.
    """

    heads = tuple(sorted({rule.head.relation for rule in program.rules}))
    if not heads:
        return {}, ()
    successors: dict[str, list[str]] = {head: [] for head in heads}
    strict: dict[tuple[str, str], list[Rule]] = {}
    dependencies: dict[str, dict[str, bool]] = {head: {} for head in heads}
    for rule in program.rules:
        head = rule.head.relation
        aggregate = head_aggregate(rule) is not None
        for atom in _relation_atoms(rule):
            if atom.relation not in successors:
                continue
            successors[atom.relation].append(head)
            previous = dependencies[head].get(atom.relation, False)
            dependency_is_strict = atom.negated or aggregate
            dependencies[head][atom.relation] = previous or dependency_is_strict
            if dependency_is_strict:
                strict.setdefault((atom.relation, head), []).append(rule)
    for source in successors:
        successors[source] = sorted(dict.fromkeys(successors[source]))

    component_of: dict[str, int] = {}
    components = _components(heads, successors)
    for number, component in enumerate(components):
        for relation in component:
            component_of[relation] = number

    offending_components: set[int] = set()
    for source, head in sorted(strict):
        if component_of[source] == component_of[head]:
            offending_components.add(component_of[source])
    if offending_components:
        # Name the whole recursive proof cycle, not only the clause carrying its
        # strict edge. The positive clauses that close the cycle are just as
        # important when an editor has to find and repair it.
        offenders = [
            rule
            for rule in program.rules
            if component_of[rule.head.relation] in offending_components
            and any(
                atom.relation in component_of
                and component_of[atom.relation]
                == component_of[rule.head.relation]
                for atom in _relation_atoms(rule)
            )
        ]
        named = "; ".join(
            f"{rule.source}:{rule.line} {' '.join(rule.text.split())[:60]}"
            for rule in offenders
        )
        raise IncrementalError(
            "rules recurse through negation or aggregation and cannot be "
            "stratified: " + named
        )

    # One stratum per component, levelled by the longest weighted path over the
    # condensation: a negated dependency costs one stratum, so the relation
    # under a ``not`` is always complete before the rule that reads its absence.
    # Tarjan emits a component only after everything reachable from it, and the
    # edges here point from a dependency to its consumer, so walking the
    # emission order backwards visits dependencies first.
    component_dependencies: list[dict[int, bool]] = [{} for _ in components]
    for head, sources in dependencies.items():
        target = component_of[head]
        for source, negated in sources.items():
            origin = component_of[source]
            if origin == target:
                continue
            current = component_dependencies[target]
            current[origin] = current.get(origin, False) or negated
    component_level = [0] * len(components)
    for number in range(len(components) - 1, -1, -1):
        component_level[number] = max(
            (
                component_level[origin] + (1 if negated else 0)
                for origin, negated in component_dependencies[number].items()
            ),
            default=0,
        )
    level = {
        relation: component_level[component_of[relation]] for relation in heads
    }

    depth = max(level.values()) + 1
    strata: list[list[Rule]] = [[] for _ in range(depth)]
    for rule in program.rules:
        strata[level[rule.head.relation]].append(rule)
    return level, tuple(tuple(rules) for rules in strata)


# ------------------------------------------------------------- compiled rules

_SCAN, _ANTI, _GUARD, _BIND = 0, 1, 2, 3


def _getter(term) -> Callable[[dict], Value]:
    """One term as a closure, so the join loop never re-inspects its shape."""

    if isinstance(term, Variable):
        name = term.name
        return lambda bindings: bindings[name]
    if isinstance(term, (Expression, Call)):
        return lambda bindings: evaluate(term, lambda variable: bindings[variable.name])
    return lambda bindings: term


def _reads(term) -> Iterator[str]:
    if isinstance(term, Variable):
        if not term.anonymous:
            yield term.name
    elif isinstance(term, Expression):
        yield from _reads(term.left)
        yield from _reads(term.right)
    elif isinstance(term, Call):
        for argument in term.arguments:
            yield from _reads(argument)


def _binding_equality(atom, bound: set[str]):
    """``=`` binds its one unknown side; anything else is a guard."""

    if atom.relation != "=":
        return None
    left, right = atom.terms
    for unknown, known in ((left, right), (right, left)):
        if (
            isinstance(unknown, Variable)
            and not unknown.anonymous
            and unknown.name not in bound
        ):
            return unknown, known
    return None


class _RuleState:
    """One rule compiled to join plans, plus what evaluation learns about it."""

    __slots__ = (
        "rule",
        "identifier",
        "head",
        "head_getters",
        "aggregate",
        "positive",
        "plans",
        "negated_relations",
        "outputs",
        "derived",
        "proposed",
        "seconds",
    )

    def __init__(self, rule: Rule):
        self.rule = rule
        self.identifier = rule.identifier
        self.head = rule.head.relation
        self.aggregate = head_aggregate(rule)
        self.head_getters = tuple(
            None if self.aggregate is not None and position == self.aggregate[0]
            else _getter(term)
            for position, term in enumerate(rule.head.terms)
        )
        self.positive = tuple(
            atom.relation
            for atom in _relation_atoms(rule)
            if not atom.negated
        )
        self.negated_relations = frozenset(
            atom.relation for atom in _relation_atoms(rule) if atom.negated
        )
        self.plans = tuple(
            _plan(rule, first) for first in (None, *range(len(self.positive)))
        )
        self.derived = 0
        # Every head row this rule offered, landed or not.  ``derived`` counts
        # only net-new rows, so a rule that re-derives one row a million times
        # looks cheap by that measure while costing the whole budget; the gap
        # between the two is the single most useful number when a stage is slow.
        self.proposed = 0
        self.seconds = 0.0


_ROLE_BIND, _ROLE_GUARD, _ROLE_ANTI, _ROLE_SCAN, _ROLE_NONE = range(5)


def _roles(rule: Rule) -> list[tuple]:
    """Fix each body atom's job in body order, the way rule safety reads it.

    Whether ``X = 1`` *binds* X or *tests* it is decided by what is already
    bound where the clause writes it, and the two are not the same question:
    binding probes a typed column, while the test is the language's ``=``, which
    holds between ``True`` and ``1``. Deciding roles first is what lets the plan
    below reorder the body for speed without quietly changing its meaning.
    """

    bound: set[str] = set()
    roles: list[tuple] = []
    for atom in rule.body:
        if is_operator(atom.relation):
            binding = _binding_equality(atom, bound)
            if binding is not None:
                unknown, known = binding
                roles.append((_ROLE_BIND, atom, unknown.name, known))
                bound.add(unknown.name)
            elif atom.relation == "=" and any(
                isinstance(term, Variable) and term.anonymous
                for term in atom.terms
            ):
                # ``_ = value`` names nothing and rules nothing out.
                roles.append((_ROLE_NONE, atom))
            else:
                roles.append((_ROLE_GUARD, atom))
            continue
        if atom.negated:
            roles.append((_ROLE_ANTI, atom))
            continue
        roles.append((_ROLE_SCAN, atom))
        bound.update(
            term.name
            for term in atom.terms
            if isinstance(term, Variable) and not term.anonymous
        )
    return roles


def _plan(rule: Rule, first: int | None) -> tuple[tuple, ...]:
    """Order one rule's body by boundness, keeping every reader after its binder.

    Filters run as soon as they are decidable and scans are chosen most-bound
    first, which is the whole join-order policy: a rule's cheapest remaining
    step is the one with the fewest free columns. ``first`` pins the semi-naive
    delta atom to the front when it is ready there, so a turn's new rows drive
    the join instead of being filtered out of a full scan.
    """

    if variable_uuid_kind_in(rule) is not None:
        # The same refusal, in the same words and at the same moment, as the
        # FlowLog translation's: a uuid kind is read when the clause is
        # compiled, never at run time.
        where = f"{rule.source}:{rule.line}" if rule.source else f"rule {rule.identifier}"
        raise FunctionError(
            f"{where}: uuid kind must be a literal non-empty string"
            f"\n  {rule.text.strip() or rule.identifier}"
        )
    bound: set[str] = set()
    remaining = list(enumerate(_roles(rule)))
    positive_slot: dict[int, int] = {}
    # A variable an ``=`` computes belongs to that step: a scan hoisted above it
    # would bind the name by matching instead of by computing, which is a
    # different rule.  Such a scan waits.
    computed = {role[2] for _index, role in remaining if role[0] == _ROLE_BIND}
    for index, role in remaining:
        if role[0] == _ROLE_SCAN:
            positive_slot[index] = len(positive_slot)
    steps: list[tuple] = []

    def ready(role) -> bool:
        kind = role[0]
        if kind == _ROLE_BIND:
            return all(name in bound for name in _reads(role[3]))
        if kind == _ROLE_NONE:
            return True
        if kind in (_ROLE_GUARD, _ROLE_ANTI):
            return all(
                name in bound for term in role[1].terms for name in _reads(term)
            )
        if any(
            isinstance(term, Variable)
            and not term.anonymous
            and term.name not in bound
            and term.name in computed
            for term in role[1].terms
        ):
            return False
        return all(
            name in bound
            for term in role[1].terms
            if isinstance(term, (Expression, Call))
            for name in _reads(term)
        )

    def boundness(role) -> int:
        return sum(
            0
            if isinstance(term, Variable)
            and not term.anonymous
            and term.name not in bound
            else 1
            for term in role[1].terms
        )

    while remaining:
        choice = None
        for position, (index, role) in enumerate(remaining):
            if not ready(role):
                continue
            if role[0] != _ROLE_SCAN:
                choice = position
                break
            if first is not None and not steps and positive_slot.get(index) == first:
                choice = position
                break
            if choice is None or boundness(role) > boundness(remaining[choice][1]):
                choice = position
        if choice is None:
            raise IncrementalError(
                f"{rule.source}:{rule.line}: no body atom can run with "
                f"{sorted(bound)} bound; the clause is unsafe"
            )
        index, role = remaining.pop(choice)
        kind, atom = role[0], role[1]

        if kind == _ROLE_NONE:
            continue

        if kind == _ROLE_BIND:
            steps.append((_BIND, index, role[2], _getter(role[3])))
            bound.add(role[2])
            computed.discard(role[2])
            continue

        if kind == _ROLE_GUARD:
            left, right = atom.terms
            steps.append(
                (_GUARD, index, atom.relation, _getter(left), _getter(right))
            )
            continue

        if kind == _ROLE_ANTI:
            steps.append(
                (
                    _ANTI,
                    index,
                    atom.relation,
                    tuple(_getter(term) for term in atom.terms),
                )
            )
            continue

        probe_positions: list[int] = []
        probe_getters: list[Callable] = []
        bind_pairs: list[tuple[int, str]] = []
        repeats: list[tuple[int, str]] = []
        local: set[str] = set()
        for position, term in enumerate(atom.terms):
            if isinstance(term, Variable):
                if term.anonymous:
                    continue
                if term.name in bound:
                    probe_positions.append(position)
                    probe_getters.append(_getter(term))
                elif term.name in local:
                    repeats.append((position, term.name))
                else:
                    local.add(term.name)
                    bind_pairs.append((position, term.name))
                continue
            probe_positions.append(position)
            probe_getters.append(_getter(term))
        bound.update(local)
        steps.append(
            (
                _SCAN,
                index,
                positive_slot[index],
                atom.relation,
                tuple(probe_positions),
                tuple(probe_getters),
                tuple(bind_pairs),
                tuple(repeats),
            )
        )
    return tuple(steps)


# ------------------------------------------------------------------ relations


class _Relation:
    """One relation's present rows, their arrival order, and its live indexes."""

    __slots__ = ("name", "rows", "log", "indexes", "retired")

    def __init__(self, name: str):
        self.name = name
        self.rows: dict[tuple, int] = {}
        self.log: list[int] = []
        self.indexes: dict[tuple[int, ...], dict[tuple, list[int]]] = {}
        self.retired: dict[tuple, int] = {}

    def clear(self) -> dict[tuple, int]:
        previous, self.rows = self.rows, {}
        self.retired = dict(previous)
        self.log = []
        self.indexes = {}
        return previous


# -------------------------------------------------------------------- backend


class Evaluator:
    """One stage's evaluation for one rule revision.

    ``push``/``saturate`` is the ordinary add-only turn, repeatable as facts
    arrive, and ``derivations`` hands back the witness for every fact the last
    ``saturate`` returned, so nothing downstream has to rediscover it.  A rule
    revision gets a fresh evaluator: warm re-evaluation across edits is the
    flowlog-interp daemon's role, not this class's.
    """

    @classmethod
    @contextmanager
    def evaluation_scope(cls) -> Iterator[None]:
        """Give every stage in one pipeline one shared deadline."""

        previous = _PIPELINE_DEADLINE.get()
        # The function program's own window when one is open (``pipeline.seconds``);
        # the module default only for a direct caller without a window.
        held = budget.deadline()
        deadline = held if held is not None else monotonic() + _PIPELINE_TIMEOUT_SECONDS
        if previous is not None:
            deadline = min(deadline, previous)
        token = _PIPELINE_DEADLINE.set(deadline)
        try:
            yield
        finally:
            _PIPELINE_DEADLINE.reset(token)

    @classmethod
    def check_evaluation_deadline(cls) -> None:
        """Fail at a safe checkpoint once the pipeline budget is spent."""

        _remaining_timeout()

    def __init__(self, program: Program):
        self._values: list[tuple] = []
        self._owner: list[str] = []
        self._witness: dict[int, tuple[str, tuple[int, ...], str]] = {}
        self._ordering: dict[int, tuple] = {}
        self._relations: dict[str, _Relation] = {}
        self._watermark = 0
        self._new: list[int] = []
        self._new_count = 0
        self._budget: int | None = None
        self._ticks = 0
        self._returned: tuple[int, ...] = ()
        self._last: _RuleState | None = None
        self._pending = True
        self._refused: IncrementalError | None = None
        self._return_snapshot = False
        # Strata whose aggregate replaced a group's row this turn, so the
        # strata above them have to re-derive against the new value.
        self._aggregate_moved: set[int] = set()
        self._install(program)
        # Materialized-state bookkeeping is keyed by *which relations* a stratum
        # owns, not by its position: an edit can insert a stratum, and a position
        # that silently means another stratum's rows is how stale facts survive.
        self._completed: set[frozenset[str]] = set()
        self._ran = [False] * len(self._strata)
        self._cursors: list[dict[str, int]] = [{} for _ in self._strata]

    # ------------------------------------------------------------ program state

    @staticmethod
    def _validate_aggregates(program: Program) -> None:
        definitions: dict[str, list[Rule]] = {}
        aggregate_heads: set[str] = set()
        for rule in program.rules:
            definitions.setdefault(rule.head.relation, []).append(rule)
            if head_aggregate(rule) is not None:
                aggregate_heads.add(rule.head.relation)
        for relation in sorted(aggregate_heads):
            rules = definitions[relation]
            if len(rules) == 1:
                continue
            named = "; ".join(
                f"{rule.source}:{rule.line} {' '.join(rule.text.split())[:60]}"
                for rule in rules
            )
            raise IncrementalError(
                f"aggregate relation {relation!r} must be defined by exactly one "
                f"rule: {named}"
            )

    def _install(self, program: Program) -> None:
        self._validate_aggregates(program)
        self._program = program
        self._level, strata = _stratify(program)
        self._states = {
            rule.identifier: _RuleState(rule) for rule in program.rules
        }
        self._strata = tuple(
            tuple(self._states[rule.identifier] for rule in rules) for rules in strata
        )
        self._rule_index = {
            rule.identifier: index for index, rule in enumerate(program.rules)
        }
        self._heads = frozenset(rule.head.relation for rule in program.rules)
        self._inputs = _program_inputs(program)
        self._stratum_reads = tuple(
            tuple(
                sorted(
                    {
                        atom.relation
                        for state in stratum
                        for atom in _relation_atoms(state.rule)
                    }
                )
            )
            for stratum in self._strata
        )
        self._signatures = tuple(
            frozenset(state.head for state in stratum) for stratum in self._strata
        )
        self._stratum_negations = tuple(
            frozenset().union(*(state.negated_relations for state in stratum))
            if stratum
            else frozenset()
            for stratum in self._strata
        )
        self._stratum_rebuild_reads = tuple(
            self._stratum_negations[index]
            for index, _stratum in enumerate(self._strata)
        )

    def _relation(self, name: str) -> _Relation:
        relation = self._relations.get(name)
        if relation is None:
            relation = _Relation(name)
            self._relations[name] = relation
        return relation

    # ------------------------------------------------------------------- input

    def _validate(self, relation: str, values: tuple) -> None:
        if relation not in self._inputs:
            raise IncrementalError(
                f"stage received undeclared input relation {relation!r}"
            )
        expected = self._program.arities.get(relation, len(values))
        if len(values) != expected:
            raise IncrementalError(
                f"input relation {relation!r} has arity {len(values)}, "
                f"expected {expected}"
            )
        for value in values:
            if value is not None and not isinstance(value, (bool, int, str)):
                raise IncrementalError(
                    f"cannot store rule-language value {value!r} in {relation!r}"
                )

    def push(self, facts: Iterable[Fact]) -> None:
        self.check_evaluation_deadline()
        changed = False
        for relation_name, raw in facts:
            values = tuple(raw)
            self._validate(relation_name, values)
            if self._add_input(relation_name, values):
                changed = True
            self._tick()
        self.check_evaluation_deadline()
        if changed:
            self._pending = True

    def _add_input(self, relation_name: str, values: tuple) -> bool:
        relation = self._relation(relation_name)
        key = _row_key(values)
        if key in relation.rows:
            return False
        handle = len(self._values)
        self._values.append(values)
        self._owner.append(relation_name)
        self._land(relation, key, handle, values)
        return True

    # -------------------------------------------------------------- evaluation

    def _tick(self) -> None:
        self._ticks += 1
        if not self._ticks & _DEADLINE_MASK:
            _remaining_timeout()

    def _land(
        self, relation: _Relation, key: tuple, handle: int, values: tuple
    ) -> None:
        relation.rows[key] = handle
        relation.log.append(handle)
        for positions, index in relation.indexes.items():
            index.setdefault(_key(values, positions), []).append(handle)

    def _unland(
        self, relation: _Relation, key: tuple, handle: int, values: tuple
    ) -> None:
        """Take one row back out of a relation: the inverse of :meth:`_land`.

        Only an aggregate needs this.  Every other derivation is monotone -- a
        fact that has been derived stays derived -- but an aggregate holds one
        row per group by definition, so when `min` finds a smaller member the
        group's old row is not a competing fact, it is the same claim with a
        stale value.
        """

        relation.rows.pop(key, None)
        try:
            relation.log.remove(handle)
        except ValueError:
            pass
        for positions, index in relation.indexes.items():
            bucket = index.get(_key(values, positions))
            if bucket:
                try:
                    bucket.remove(handle)
                except ValueError:
                    pass
        relation.retired[key] = handle

    def _bucket(
        self, relation: _Relation, positions: tuple[int, ...], key: tuple
    ) -> list[int]:
        index = relation.indexes.get(positions)
        if index is None:
            index = {}
            for handle in relation.log:
                index.setdefault(_key(self._values[handle], positions), []).append(
                    handle
                )
                self._tick()
            relation.indexes[positions] = index
        return index.get(key, ())

    def _prefer(
        self,
        state: _RuleState,
        parents: list,
        witness: tuple[str, tuple[int, ...], str],
    ) -> bool:
        """Whether this derivation outranks the one already recorded.

        A fact's witness must not depend on how the evaluator arrived at it, or
        an edited program and a fresh one would explain the same fact
        differently. So the recorded proof is the smallest under a run-independent
        order: the earliest rule in program order — which is also what the Python
        re-join reports — and, between two proofs by that rule, the parent rows
        that sort first by content.
        """

        stored = self._rule_index.get(witness[0], -1)
        mine = self._rule_index[state.identifier]
        if stored != mine:
            return stored > mine
        # Same rule: compare parent by parent, and only where they differ.  A
        # self-join over a heavily used value re-derives one row thousands of
        # times, so this path decides most of them on an integer comparison and
        # keeps the content keys it does build.
        for new_handle, old_handle in zip(parents, witness[1]):
            if new_handle == old_handle:
                continue
            return self._order(new_handle) < self._order(old_handle)
        return False

    def _order(self, handle: int) -> tuple:
        key = self._ordering.get(handle)
        if key is None:
            key = _sort_key(self._owner[handle], self._values[handle])
            self._ordering[handle] = key
        return key

    @staticmethod
    def _rule_refusal(
        state: _RuleState,
        error: Exception,
        *,
        terms: tuple = (),
        bindings: dict | None = None,
    ) -> IncrementalError:
        """Name the clause, and where the terms are in hand, the term.

        ``uuid`` failing on a bad origin value used to arrive as a message about
        a function, attached to a rule id: "rule rule:abc refused: uuid origin
        value 1 must be ...".  Which of the clause's computed terms was `uuid`
        is then the reader's problem, and a clause can have several.  The terms
        and their bindings are in hand at every raise site, so the failing one
        is found by re-evaluating them here -- on the failure path only, where
        one extra evaluation of one clause's terms costs nothing.
        """

        rule = state.rule
        blamed = ""
        if bindings is not None:
            for term in terms:
                if not isinstance(term, (Expression, Call)):
                    continue
                try:
                    evaluate(term, lambda variable: bindings[variable.name])
                except Exception:
                    # Any failure at all identifies the term, and a diagnostic
                    # that can itself raise would replace the real refusal with
                    # a worse one -- which is the failure this whole method is
                    # here to stop.
                    blamed = f" computing {spell_term(term)!r}"
                    break
        return IncrementalError(
            f"{rule.source}:{rule.line}:{rule.column}: rule "
            f"{rule.identifier} refused{blamed}: {error}"
        )

    def _derive(self, state: _RuleState, bindings: dict, parents: list) -> None:
        try:
            values = tuple(getter(bindings) for getter in state.head_getters)
        except (OperatorError, FunctionError, KeyError) as error:
            raise self._rule_refusal(
                state, error, terms=state.rule.head.terms, bindings=bindings
            ) from error
        self._derive_values(state, values, parents)

    def _derive_values(
        self,
        state: _RuleState,
        values: tuple,
        parents: Iterable[int],
        *,
        detail: str = "",
    ) -> None:
        parents = tuple(parents)
        state.proposed += 1
        relation = self._relation(state.head)
        key = _row_key(values)
        handle = relation.rows.get(key)
        if handle is not None:
            witness = self._witness.get(handle)
            if witness is not None and self._prefer(state, parents, witness):
                self._witness[handle] = (state.identifier, parents, detail)
            return
        handle = relation.retired.pop(key, None)
        if handle is None:
            handle = len(self._values)
            self._values.append(values)
            self._owner.append(state.head)
        self._land(relation, key, handle, values)
        self._witness[handle] = (state.identifier, parents, detail)
        state.derived += 1
        if handle >= self._watermark:
            self._new.append(handle)
            self._new_count += 1
            if self._budget is not None and self._new_count > self._budget:
                raise IncrementalError(
                    "knowledge limit exceeded during Datalog evaluation: stage "
                    f"produced more than its remaining {self._budget} fact slot(s)"
                )
        self._tick()

    def _walk(
        self,
        state: _RuleState,
        steps: tuple,
        position: int,
        bindings: dict,
        parents: list,
        delta: tuple[int, list[int]] | None,
        emit: Callable[[dict, list], None] | None = None,
    ) -> None:
        if position == len(steps):
            if emit is None:
                self._derive(state, bindings, parents)
            else:
                emit(bindings, parents)
            return
        step = steps[position]
        kind = step[0]

        if kind == _SCAN:
            (
                _,
                _premise,
                slot,
                name,
                probe_positions,
                probe_getters,
                bind_pairs,
                repeats,
            ) = step
            relation = self._relation(name)
            try:
                probe = tuple(getter(bindings) for getter in probe_getters)
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(
                    state,
                    error,
                    terms=state.rule.body[_premise].terms,
                    bindings=bindings,
                ) from error
            dynamic_positions = list(probe_positions)
            dynamic_values = list(probe)
            for column, name_of in bind_pairs:
                if name_of in bindings and column not in dynamic_positions:
                    dynamic_positions.append(column)
                    dynamic_values.append(bindings[name_of])
            if tuple(dynamic_positions) != probe_positions:
                ordered = sorted(zip(dynamic_positions, dynamic_values))
                active_positions = tuple(column for column, _value in ordered)
                active_probe = tuple(value for _column, value in ordered)
            else:
                active_positions = probe_positions
                active_probe = probe
            if delta is not None and delta[0] == slot:
                candidates = delta[1]
                verify = bool(active_positions)
            elif active_positions:
                candidates = self._bucket(
                    relation,
                    active_positions,
                    (active_probe, _mask(active_probe)),
                )
                verify = False
            else:
                candidates = relation.log
                verify = False
            values = self._values
            for handle in candidates:
                self._tick()
                row = values[handle]
                if verify:
                    if any(
                        not _same(row[column], active_probe[offset])
                        for offset, column in enumerate(active_positions)
                    ):
                        continue
                consistent = True
                added: list[str] = []
                for column, name_of in bind_pairs:
                    if name_of in bindings:
                        if not _same(bindings[name_of], row[column]):
                            consistent = False
                            break
                    else:
                        bindings[name_of] = row[column]
                        added.append(name_of)
                if consistent:
                    for column, name_of in repeats:
                        if not _same(row[column], bindings[name_of]):
                            consistent = False
                            break
                if consistent:
                    parents[slot] = handle
                    self._walk(
                        state, steps, position + 1, bindings, parents, delta, emit
                    )
                for name_of in added:
                    del bindings[name_of]
            return

        if kind == _ANTI:
            _, _premise, name, getters = step
            try:
                row = tuple(getter(bindings) for getter in getters)
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(
                    state,
                    error,
                    terms=state.rule.body[_premise].terms,
                    bindings=bindings,
                ) from error
            relation = self._relations.get(name)
            if relation is not None and (row, _mask(row)) in relation.rows:
                return
            self._walk(state, steps, position + 1, bindings, parents, delta, emit)
            return

        if kind == _GUARD:
            _, _premise, operator, left, right = step
            try:
                if not apply_operator(operator, left(bindings), right(bindings)):
                    return
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(
                    state,
                    error,
                    terms=state.rule.body[_premise].terms,
                    bindings=bindings,
                ) from error
            self._walk(state, steps, position + 1, bindings, parents, delta, emit)
            return

        _, _premise, name_of, getter = step
        try:
            value = getter(bindings)
        except (OperatorError, FunctionError, KeyError) as error:
            raise self._rule_refusal(
                state,
                error,
                terms=state.rule.body[_premise].terms,
                bindings=bindings,
            ) from error
        if name_of in bindings:
            if not _same(bindings[name_of], value):
                return
            self._walk(state, steps, position + 1, bindings, parents, delta, emit)
            return
        bindings[name_of] = value
        self._walk(state, steps, position + 1, bindings, parents, delta, emit)
        del bindings[name_of]

    def _fire(
        self,
        state: _RuleState,
        variant: int,
        delta,
        emit: Callable[[dict, list], None] | None = None,
        bindings: dict[str, Value] | None = None,
    ) -> None:
        started = monotonic()
        parents = [0] * len(state.positive)
        try:
            self._walk(
                state,
                state.plans[variant],
                0,
                {} if bindings is None else dict(bindings),
                parents,
                delta,
                emit,
            )
        finally:
            # A rule that ran out of budget still spent it, so it is charged for
            # the attempt: that is what makes the refusal name the right clause.
            state.seconds += monotonic() - started
            self._last = state

    def _aggregate_groups(
        self,
        state: _RuleState,
        *,
        variant: int = 0,
        delta=None,
        bindings: dict[str, Value] | None = None,
        only: tuple | None = None,
    ) -> dict[tuple, tuple[tuple, dict[tuple, tuple[Value, tuple[int, ...]]]]]:
        assert state.aggregate is not None
        aggregate_position, aggregate_call = state.aggregate
        aggregate_variable = aggregate_call.arguments[0]
        assert isinstance(aggregate_variable, Variable)
        groups: dict[
            tuple,
            tuple[tuple, dict[tuple, tuple[Value, tuple[int, ...]]]],
        ] = {}

        def collect(found_bindings: dict, parents: list) -> None:
            try:
                group = tuple(
                    getter(found_bindings)
                    for position, getter in enumerate(state.head_getters)
                    if position != aggregate_position
                )
                value = found_bindings[aggregate_variable.name]
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(
                    state,
                    error,
                    terms=state.rule.head.terms,
                    bindings=found_bindings,
                ) from error
            group_key = _row_key(group)
            if only is not None and group_key != only:
                return
            held = groups.get(group_key)
            if held is None:
                held = (group, {})
                groups[group_key] = held
            held[1].setdefault(_row_key((value,)), (value, tuple(parents)))

        self._fire(state, variant, delta, collect, bindings)
        return groups

    def _aggregate_row(
        self,
        state: _RuleState,
        group: tuple,
        distinct: dict[tuple, tuple[Value, tuple[int, ...]]],
    ) -> tuple[tuple, tuple[int, ...], str]:
        assert state.aggregate is not None
        aggregate_position, aggregate_call = state.aggregate
        candidates = tuple(distinct.values())
        if aggregate_call.function == "count":
            result = len(candidates)
            parents: tuple[int, ...] = ()
            detail = f"count of distinct values for group {group!r}"
        else:
            result, parents = candidates[0]
            operator = "<" if aggregate_call.function == "min" else ">"
            for candidate, candidate_parents in candidates[1:]:
                try:
                    better = apply_operator(operator, candidate, result)
                except OperatorError as error:
                    raise self._rule_refusal(state, error) from error
                if better:
                    result, parents = candidate, candidate_parents
            detail = ""
        group_values = iter(group)
        values = tuple(
            result if position == aggregate_position else next(group_values)
            for position in range(len(state.head_getters))
        )
        return values, parents, detail

    def _run_aggregate(self, state: _RuleState) -> None:
        """Evaluate one aggregate over its completed lower-stratum body."""

        # Aggregation is a barrier, not a recursive delta rule: all body reads are
        # in lower completed strata, and this one full walk sees their final rows.
        groups = self._aggregate_groups(state)
        started = monotonic()
        try:
            for group, distinct in groups.values():
                values, parents, detail = self._aggregate_row(
                    state, group, distinct
                )
                self._derive_values(state, values, parents, detail=detail)
        finally:
            state.seconds += monotonic() - started
            self._last = state

    def _aggregate_seed(
        self, state: _RuleState, group: tuple
    ) -> dict[str, Value] | None:
        assert state.aggregate is not None
        aggregate_position = state.aggregate[0]
        seed: dict[str, Value] = {}
        values = iter(group)
        for position, term in enumerate(state.rule.head.terms):
            if position == aggregate_position:
                continue
            value = next(values)
            if isinstance(term, Variable):
                previous = seed.get(term.name, _WHY_UNBOUND)
                if previous is not _WHY_UNBOUND and not _same(previous, value):
                    return None
                seed[term.name] = value
            elif not isinstance(term, (Expression, Call)) and not _same(term, value):
                return None
        return seed

    def _update_aggregate(self, state: _RuleState, windows: dict[str, list[int]]) -> None:
        """Recompute only groups reached by this turn's positive lower deltas."""

        touched: dict[tuple, tuple] = {}
        for slot, name in enumerate(state.positive):
            window = windows.get(name)
            if not window:
                continue
            for key, (group, _distinct) in self._aggregate_groups(
                state,
                variant=slot + 1,
                delta=(slot, window),
            ).items():
                touched.setdefault(key, group)
        if not touched:
            return

        assert state.aggregate is not None
        aggregate_position = state.aggregate[0]
        group_positions = tuple(
            position
            for position in range(len(state.head_getters))
            if position != aggregate_position
        )
        relation = self._relation(state.head)
        started = monotonic()
        try:
            for group_key, group in touched.items():
                groups = self._aggregate_groups(
                    state,
                    bindings=self._aggregate_seed(state, group),
                    only=group_key,
                )
                found = groups.get(group_key)
                if found is None:
                    continue
                values, parents, detail = self._aggregate_row(
                    state, found[0], found[1]
                )
                existing = self._bucket(
                    relation,
                    group_positions,
                    (group, _mask(group)),
                )
                if existing:
                    handle = existing[0]
                    if _row_key(self._values[handle]) != _row_key(values):
                        # The group's value moved.  This used to be fatal, and
                        # it is the single thing that stopped an eight-worker
                        # pool emitting anything for two hours: `min` is not
                        # monotone under fact arrival, so `rs_origmin(C, INS,
                        # min(P))` -- a rule the guidance explicitly permits --
                        # killed every run in which a smaller origin position
                        # showed up after the group was first computed.
                        #
                        # An aggregate holds one row per group, so a moved value
                        # is a correction, not a retracted claim.  Replace it,
                        # tell the turn it can no longer be reported as a set of
                        # additions, and re-derive whatever read the old value.
                        stale = self._values[handle]
                        self._unland(
                            relation, _row_key(stale), handle, stale
                        )
                        self._witness.pop(handle, None)
                        self._derive_values(
                            state, values, parents, detail=detail
                        )
                        self._return_snapshot = True
                        self._aggregate_moved.add(
                            self._level.get(state.head, 0)
                        )
                    continue
                self._derive_values(state, values, parents, detail=detail)
        finally:
            state.seconds += monotonic() - started
            self._last = state

    def _run_stratum(self, index: int, *, full: bool) -> None:
        stratum = self._strata[index]
        if not stratum:
            return
        reads = self._stratum_reads[index]
        cursors = self._cursors[index]
        if full:
            targets = {name: len(self._relation(name).log) for name in reads}
            for state in stratum:
                if state.aggregate is None:
                    self._fire(state, 0, None)
                else:
                    self._run_aggregate(state)
            cursors.update(targets)
        while True:
            windows: dict[str, list[int]] = {}
            targets: dict[str, int] = {}
            for name in reads:
                log = self._relation(name).log
                start = cursors.get(name, 0)
                if start < len(log):
                    windows[name] = log[start:]
                    targets[name] = len(log)
            if not windows:
                return
            for state in stratum:
                if state.aggregate is not None:
                    self._update_aggregate(state, windows)
                    continue
                for slot, name in enumerate(state.positive):
                    window = windows.get(name)
                    if window:
                        self._fire(state, slot + 1, (slot, window))
            cursors.update(targets)

    def _clear_stratum(self, index: int) -> dict[str, dict[tuple, int]]:
        previous: dict[str, dict[tuple, int]] = {}
        for state in self._strata[index]:
            if state.head in previous:
                continue
            relation = self._relation(state.head)
            previous[state.head] = relation.clear()
            for handle in previous[state.head].values():
                self._witness.pop(handle, None)
        self._cursors[index] = {}
        return previous

    def _retractions(self, previous: dict[str, dict[tuple, int]]) -> list[int]:
        gone: list[int] = []
        for name, rows in previous.items():
            relation = self._relation(name)
            for key, handle in rows.items():
                if key not in relation.rows:
                    gone.append(handle)
            relation.retired = {}
        return gone

    def _rebuild_read_is_stale(self, index: int) -> bool:
        cursors = self._cursors[index]
        for name in self._stratum_rebuild_reads[index]:
            if cursors.get(name, 0) < len(self._relation(name).log):
                return True
        return False

    def saturate(self, *, max_new_facts: int | None = None) -> tuple[Fact, ...]:
        if self._refused is not None:
            raise IncrementalError(str(self._refused))
        if not self._pending:
            self._returned = ()
            return ()
        self.check_evaluation_deadline()
        self._new = []
        self._new_count = 0
        self._budget = max_new_facts
        rebuild_from: int | None = None
        self._aggregate_moved = set()
        try:
            index = 0
            redone: set[int] = set()
            while index < len(self._strata):
                stale = self._ran[index] and self._rebuild_read_is_stale(index)
                full = (
                    not self._ran[index]
                    or (rebuild_from is not None and index >= rebuild_from)
                    or stale
                )
                # Full mode re-derives the stratum, so anything already in its
                # relations has to earn its place again.
                previous = self._clear_stratum(index) if full else None
                self._run_stratum(index, full=full)
                self._ran[index] = True
                self._completed.add(self._signatures[index])
                # An aggregate in this stratum replaced a group's row, so
                # whatever read the old value has to read it again -- and that
                # includes THIS stratum.  Nothing forces a boundary between an
                # aggregate and its consumer: with `minimum(K, min(V))` and
                # `doubled(K, V + V) :- minimum(K, V)` the stratifier puts both
                # at level 0, so rebuilding from `index + 1` would rebuild
                # nothing and leave `doubled` holding the value that moved.
                #
                # Re-running the stratum in full recomputes the aggregate from
                # scratch rather than incrementally, so it cannot move a second
                # time; `redone` bounds it at one extra pass regardless.
                if index in self._aggregate_moved and index not in redone:
                    redone.add(index)
                    self._aggregate_moved.discard(index)
                    rebuild_from = (
                        index if rebuild_from is None else min(rebuild_from, index)
                    )
                    continue
                if previous is None:
                    index += 1
                    continue
                gone = self._retractions(previous)
                if not gone:
                    index += 1
                    continue
                if not self._return_snapshot:
                    handle = gone[0]
                    # Name the cause, not just the casualty.  The bare form of
                    # this message cost a worker pool two hours: it read
                    # "retracted rs_origmin(...)" as its own deletions breaking
                    # something downstream, deleted unrelated rules chasing it,
                    # and never learned that an aggregate had recomputed.  That
                    # particular case is now handled rather than refused, so
                    # what reaches here is a genuine non-monotone derivation.
                    raise IncrementalError(
                        f"retracted {self._owner[handle]}"
                        f"{self._values[handle]!r} during an add-only stage turn: "
                        f"a fact that had been derived stopped holding, which "
                        f"an add-only turn cannot report. Re-deriving "
                        f"{self._owner[handle]!r} produced fewer rows than "
                        f"before without any rule or input being withdrawn"
                        # The row is spelled exactly as it always was and the
                        # origins are appended, so a caller matching the old
                        # text still matches while a reader gets what the
                        # minted columns actually name.
                        + origin_notes(self._values[handle])
                    )
                rebuild_from = (
                    index + 1
                    if rebuild_from is None
                    else min(rebuild_from, index + 1)
                )
                index += 1
        except _BudgetExhausted as error:
            raise self._with_hottest_rule(error) from error
        except IncrementalError as error:
            if "during an add-only stage turn" in str(error):
                self._refused = error
            raise
        finally:
            self._budget = None

        if self._return_snapshot:
            returned = sorted(
                (
                    handle
                    for name in self._heads
                    for handle in self._relation(name).log
                ),
                key=lambda handle: _sort_key(
                    self._owner[handle], self._values[handle]
                ),
            )
        else:
            returned = sorted(
                (
                    handle
                    for handle in self._new
                    if self._owner[handle] in self._heads
                    and self._relation(self._owner[handle]).rows.get(
                        _row_key(self._values[handle])
                    )
                    == handle
                ),
                key=lambda handle: _sort_key(
                    self._owner[handle], self._values[handle]
                ),
            )
        if max_new_facts is not None and len(returned) > max_new_facts:
            raise IncrementalError(
                "knowledge limit exceeded during Datalog evaluation: stage "
                f"produced {len(returned)} new facts with only "
                f"{max_new_facts} slot(s) left"
            )
        self._returned = tuple(returned)
        self._watermark = len(self._values)
        self._pending = False
        self._return_snapshot = False
        self.check_evaluation_deadline()
        return tuple(
            (self._owner[handle], self._values[handle]) for handle in self._returned
        )

    def derivations(self) -> tuple[Witness, ...]:
        """The rule and parent fact ids behind each fact the last turn returned.

        This is the whole reason the evaluator is in-repo: the join already knew
        these parents, so nothing has to join the rules a second time to guess
        them. Handles become ``fact_id`` strings only here, once per distinct
        parent.
        """

        identities: dict[int, str] = {}

        def identity(handle: int) -> str:
            found = identities.get(handle)
            if found is None:
                found = fact_id(self._owner[handle], self._values[handle])
                identities[handle] = found
            return found

        witnesses: list[Witness] = []
        for handle in self._returned:
            witness = self._witness.get(handle)
            if witness is None:
                raise IncrementalError(
                    f"derived {self._owner[handle]}"
                    f"{self._values[handle]!r} without a witness"
                    + origin_notes(self._values[handle])
                )
            rule_id, parents, detail = witness
            witnesses.append(
                (rule_id, tuple(identity(parent) for parent in parents), detail)
            )
        return tuple(witnesses)

    # ------------------------------------------------------------- diagnostics

    def _with_hottest_rule(self, error: _BudgetExhausted) -> IncrementalError:
        hottest = max(
            (state for stratum in self._strata for state in stratum),
            key=lambda state: state.seconds,
            default=self._last,
        )
        if hottest is None:
            return type(error)(str(error))
        return type(error)(
            f"{error}; the hottest rule is {hottest.rule.source}:"
            f"{hottest.rule.line} with {hottest.derived} tuple(s) in "
            f"{hottest.seconds:.1f}s"
        )

    def counters(self) -> dict[str, object]:
        """Per-rule derived-tuple counts and cumulative time, plus stage totals."""

        return {
            "facts": sum(len(relation.rows) for relation in self._relations.values()),
            "strata": len(self._strata),
            "rules": {
                state.identifier: {
                    "source": f"{state.rule.source}:{state.rule.line}",
                    "head": state.head,
                    "stratum": self._level.get(state.head, 0),
                    "derived": state.derived,
                    "proposed": state.proposed,
                    "seconds": round(state.seconds, 6),
                }
                for stratum in self._strata
                for state in stratum
            },
        }

    def derived_by_rule(self) -> dict[str, int]:
        """Net-new rows each clause landed in this stage, by rule identifier.

        Cumulative over every turn this evaluator has run — one evaluator
        serves one rule revision.  Zero here means the clause has never landed
        a row, which is what makes a dead rule distinguishable from a working
        one.
        """

        return {
            state.identifier: state.derived
            for stratum in self._strata
            for state in stratum
        }

    def cost_report(self, top: int = 8) -> dict[str, object]:
        """Where this stage's evaluation went, ranked, in two orders.

        Units: ``rule_seconds`` and each rule's ``seconds`` are wall clock spent
        inside that clause's join, summed over every turn -- attributable time,
        so it is at or below the stage's own wall clock, which
        :class:`~rlcrafter.engine.scheduler.StageRuntime` reports separately as
        ``seconds``.  ``facts`` is rows this evaluator currently holds, EDB and
        IDB together.

        Two rankings, because they answer different questions and the run has
        been bitten by both:

        * ``hottest`` -- clauses by time spent.  Where the stage's minutes went.
        * ``widest`` -- clauses by rows *offered* per row *landed*.  A rule that
          proposed 2.16M tuples to derive 1,001 spent 16 of one stage's 18
          seconds and looked ordinary by every count that was published; the
          ratio is the number that names it.

        Both are floored (``_COST_SECONDS_FLOOR``, ``_COST_PROPOSED_FLOOR``) so a
        base of a thousand clauses does not bury the two that matter under
        rounding noise.  Precision is not the point here -- availability is.
        """

        rules = [
            {
                "rule": state.identifier,
                "source": f"{state.rule.source}:{state.rule.line}",
                "head": state.head,
                "stratum": self._level.get(state.head, 0),
                "derived": state.derived,
                "proposed": state.proposed,
                "seconds": round(state.seconds, 3),
            }
            for stratum in self._strata
            for state in stratum
        ]
        hottest = sorted(
            (row for row in rules if row["seconds"] >= _COST_SECONDS_FLOOR),
            key=lambda row: -row["seconds"],
        )
        widest = sorted(
            (
                {**row, "per_landed": round(row["proposed"] / max(row["derived"], 1), 1)}
                for row in rules
                if row["proposed"] >= _COST_PROPOSED_FLOOR
            ),
            key=lambda row: -row["per_landed"],
        )
        return {
            "rule_seconds": round(sum(row["seconds"] for row in rules), 3),
            "facts": sum(len(relation.rows) for relation in self._relations.values()),
            "rules": len(rules),
            "strata": len(self._strata),
            "silent_rules": sum(1 for row in rules if not row["derived"]),
            "hottest": hottest[: max(top, 0)],
            "widest": widest[: max(top, 0)],
        }

    def _why_step(
        self,
        state: _RuleState,
        step: tuple,
        bindings: dict[str, Value],
        parents: list[int],
    ) -> list[tuple[dict[str, Value], list[int]]]:
        """Advance one diagnostic solution through one already-planned premise."""

        kind = step[0]
        if kind == _SCAN:
            (
                _,
                _premise,
                slot,
                name,
                probe_positions,
                probe_getters,
                bind_pairs,
                repeats,
            ) = step
            try:
                constraints = [
                    (position, getter(bindings))
                    for position, getter in zip(probe_positions, probe_getters)
                ]
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(state, error) from error
            constrained = {position for position, _value in constraints}
            for position, name_of in bind_pairs:
                if name_of in bindings and position not in constrained:
                    constraints.append((position, bindings[name_of]))
                    constrained.add(position)
            constraints.sort(key=lambda item: item[0])
            relation = self._relation(name)
            if constraints:
                positions = tuple(position for position, _value in constraints)
                wanted = tuple(value for _position, value in constraints)
                candidates = self._bucket(
                    relation, positions, (wanted, _mask(wanted))
                )
            else:
                candidates = relation.log
            advanced: list[tuple[dict[str, Value], list[int]]] = []
            for handle in candidates:
                row = self._values[handle]
                current = dict(bindings)
                consistent = True
                for position, name_of in bind_pairs:
                    previous = current.get(name_of, _WHY_UNBOUND)
                    if previous is _WHY_UNBOUND:
                        current[name_of] = row[position]
                    elif not _same(previous, row[position]):
                        consistent = False
                        break
                if consistent:
                    for position, name_of in repeats:
                        if not _same(row[position], current[name_of]):
                            consistent = False
                            break
                if consistent:
                    next_parents = list(parents)
                    next_parents[slot] = handle
                    advanced.append((current, next_parents))
            return advanced

        if kind == _ANTI:
            _, _premise, name, getters = step
            try:
                row = tuple(getter(bindings) for getter in getters)
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(state, error) from error
            relation = self._relations.get(name)
            if relation is not None and _row_key(row) in relation.rows:
                return []
            return [(dict(bindings), list(parents))]

        if kind == _GUARD:
            _, _premise, operator, left, right = step
            try:
                accepted = apply_operator(operator, left(bindings), right(bindings))
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(state, error) from error
            return [(dict(bindings), list(parents))] if accepted else []

        _, _premise, name_of, getter = step
        try:
            value = getter(bindings)
        except (OperatorError, FunctionError, KeyError) as error:
            raise self._rule_refusal(state, error) from error
        previous = bindings.get(name_of, _WHY_UNBOUND)
        if previous is not _WHY_UNBOUND and not _same(previous, value):
            return []
        current = dict(bindings)
        current[name_of] = value
        return [(current, list(parents))]

    def _why_heads(
        self, state: _RuleState, solutions: list[tuple[dict, list]]
    ) -> tuple[tuple[Value, ...], ...]:
        if state.aggregate is None:
            rows = []
            for bindings, _parents in solutions:
                try:
                    rows.append(
                        tuple(getter(bindings) for getter in state.head_getters)
                    )
                except (OperatorError, FunctionError, KeyError) as error:
                    raise self._rule_refusal(state, error) from error
            return tuple(rows)

        position, call = state.aggregate
        variable = call.arguments[0]
        assert isinstance(variable, Variable)
        groups: dict[tuple, tuple[tuple, dict[tuple, Value]]] = {}
        for bindings, _parents in solutions:
            try:
                group = tuple(
                    getter(bindings)
                    for index, getter in enumerate(state.head_getters)
                    if index != position
                )
                value = bindings[variable.name]
            except (OperatorError, FunctionError, KeyError) as error:
                raise self._rule_refusal(state, error) from error
            found = groups.setdefault(_row_key(group), (group, {}))
            found[1].setdefault(_row_key((value,)), value)
        rows = []
        for group, distinct in groups.values():
            candidates = tuple(distinct.values())
            if call.function == "count":
                aggregate = len(candidates)
            else:
                aggregate = candidates[0]
                operator = "<" if call.function == "min" else ">"
                for candidate in candidates[1:]:
                    try:
                        if apply_operator(operator, candidate, aggregate):
                            aggregate = candidate
                    except OperatorError as error:
                        raise self._rule_refusal(state, error) from error
            values = iter(group)
            rows.append(
                tuple(
                    aggregate if index == position else next(values)
                    for index in range(len(state.head_getters))
                )
            )
        return tuple(rows)

    def why_not(
        self,
        rule: str | Rule,
        head_binding: tuple[Value, ...] | None = None,
    ) -> dict[str, object]:
        """Explain the first planned premise that eliminates every solution."""

        identifier = rule.identifier if isinstance(rule, Rule) else rule
        state = self._states.get(identifier)
        if state is None:
            raise IncrementalError(f"unknown rule {identifier!r}")
        if head_binding is not None and len(head_binding) != len(state.rule.head.terms):
            raise IncrementalError(
                f"candidate head for {identifier} has arity {len(head_binding)}, "
                f"expected {len(state.rule.head.terms)}"
            )

        initial: dict[str, Value] = {}
        if head_binding is not None:
            for term, value in zip(state.rule.head.terms, head_binding):
                # A caller asking "why is there no row with this parent and this
                # role" knows some columns and not others -- a revision or a
                # candidate id it has never seen.  _WHY_UNBOUND leaves a column
                # free instead of forcing a guess, and `None` stays available as
                # the ordinary null value it is in this language.
                if value is _WHY_UNBOUND:
                    continue
                if isinstance(term, Variable):
                    previous = initial.get(term.name, _WHY_UNBOUND)
                    if previous is not _WHY_UNBOUND and not _same(previous, value):
                        return self._why_result(
                            state, False, None, 0, "candidate head is inconsistent"
                        )
                    initial[term.name] = value
                elif not isinstance(term, (Expression, Call)) and not _same(term, value):
                    return self._why_result(
                        state, False, None, 0, "candidate head conflicts with a literal"
                    )

        solutions: list[tuple[dict, list]] = [
            (initial, [0] * len(state.positive))
        ]
        for step in state.plans[0]:
            before = len(solutions)
            advanced = []
            for bindings, parents in solutions:
                advanced.extend(self._why_step(state, step, bindings, parents))
            if not advanced:
                return self._why_result(state, False, step[1], before)
            solutions = advanced

        rows = self._why_heads(state, solutions)
        if head_binding is None:
            return self._why_result(state, bool(rows), None, len(solutions))
        derivable = any(
            len(row) == len(head_binding)
            and all(
                right is _WHY_UNBOUND or _same(left, right)
                for left, right in zip(row, head_binding)
            )
            for row in rows
        )
        return self._why_result(
            state,
            derivable,
            None,
            len(solutions),
            "candidate head is not produced" if not derivable else "",
        )

    @staticmethod
    def _why_result(
        state: _RuleState,
        derivable: bool,
        premise: int | None,
        solutions_before: int,
        detail: str = "",
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "rule_id": state.identifier,
            "derivable": derivable,
            "premise_index": premise,
            "source": state.rule.source,
            "line": state.rule.line,
            "column": state.rule.column,
            "solutions_before": solutions_before,
        }
        if premise is not None:
            atom = state.rule.body[premise]
            result["premise"] = {
                "index": premise,
                "relation": atom.relation,
                "negated": atom.negated,
                "source": state.rule.source,
                "line": atom.line or state.rule.line,
                "column": atom.column or state.rule.column,
            }
        if detail:
            result["detail"] = detail
        return result


#: Pass in a ``head_binding`` column to leave it free.  Exported because the
#: caller that needs partial bindings is outside this module.
WHY_UNBOUND = _WHY_UNBOUND

__all__ = ["Evaluator", "WHY_UNBOUND", "stratification_error"]
