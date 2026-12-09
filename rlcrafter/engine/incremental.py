"""One stage's evaluation, as Ink needs it: deltas in, witnessed facts out.

The selected stage backend evaluates the rules. This module attaches the
provenance that Ink keeps beside those results:

* ``advance`` offers the backend every visible row the stage reads — the view is
  the bus: input snapshot, trusted assertions, and this stage's own earlier
  derivations alike — then asks it to saturate.  Re-offering is free; the backend
  keeps it idempotent, so an advance after more facts arrive pushes only what is
  new.  That is the point of an incremental substrate.
* Every fact the backend derives gets a provenance witness.  A backend that
  keeps the parents its own joins read hands them over and is taken at its word;
  for one that derives rows and forgets why, each rule body is walked once over
  the saturated rows to name the producing rule and parent facts, so traceback
  never depends on a foreign engine's internals. A derived fact with no witness
  is an error, not a fact.
* Nothing here lands anything. The scheduler owns all landing into shared
  knowledge.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import os
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Mapping, Protocol

from ..pipeline import budget
from ..pipeline.parallel import ordered_map
from .engine import (
    Call,
    EngineError,
    Expression,
    FunctionError,
    OperatorError,
    Program,
    Rule,
    Term,
    Variable,
    apply_operator,
    evaluate,
    expression_variables,
    head_aggregate,
    is_operator,
    origin_notes,
)
from .provenance import ON_REQUEST, Derivation, fact_id

if TYPE_CHECKING:
    from .scheduler import Landing, StageView

Value = str | int | bool | None
_WITNESS_UNBOUND = object()


class Backend(Protocol):
    def push(self, facts: Iterable[tuple[str, tuple[Value, ...]]]) -> None: ...

    def saturate(
        self, *, max_new_facts: int | None = None
    ) -> tuple[tuple[str, tuple[Value, ...]], ...]: ...


BackendFactory = Callable[[Program], Backend]


class IncrementalError(EngineError):
    """A stage program or its evaluation does not fit the selected backend."""


def _backend_program(program: Program, *, seed_all: bool = False) -> Program:
    """Seed a derived relation with its own asserted vocabulary.

    The knowledge base already holds ground facts, with ``rule_fact``
    provenance. Ordinary input transfer excludes derived heads so yesterday's
    derived rows cannot become today's inputs. For a mixed fact/rule relation,
    however, that also excludes its ground facts. Lower just those facts to
    zero-body clauses in the backend's private program. Both backends then
    compute the union inside their fixed point, including recursive consumers.
    A standalone reconstruction step receives only its declared snapshot, so
    seed_all includes facts from relations with no rule heads as well.
    """
    heads = {rule.head.relation for rule in program.rules}
    seeds = tuple(
        Rule(fact.atom, (), fact.source, fact.line, fact.column,
             fact.start, fact.end, fact.text, fact.identifier,
             fact.doc, fact.doc_start)
        for fact in program.facts if seed_all or fact.relation in heads
    )
    return replace(program, rules=(*seeds, *program.rules)) if seeds else program


# ---------------------------------------------------------------- witnesses


class _WitnessData:
    """Read-only fixed-point rows and lazy indexes shared by witness workers."""

    def __init__(self, rows, check_deadline):
        self.lookup = rows
        self.check = check_deadline or budget.check
        self.materialized = {}
        self.indexes = {}
        self.fact_ids = {}
        self.locks = {}

    def rows(self, relation):
        cached = self.materialized.get(relation)
        if cached is None:
            lock = self.locks.setdefault(('rows', relation), Lock())
            with budget.locked(lock):
                cached = self.materialized.get(relation)
                if cached is None:
                    self.check()
                    cached = tuple(self.lookup(relation))
                    self.materialized[relation] = cached
        return cached

    def candidates(self, relation, constraints):
        rows = self.rows(relation)
        if not constraints:
            return rows
        positions = tuple(p for p, _ in constraints)
        wanted = tuple(v for _, v in constraints)
        key = (relation, positions)
        index = self.indexes.get(key)
        if index is None:
            lock = self.locks.setdefault(('index', key), Lock())
            with budget.locked(lock):
                index = self.indexes.get(key)
                if index is None:
                    buckets = {}
                    for row in budget.checked(rows, check_deadline=self.check):
                        if all(p < len(row) for p in positions):
                            buckets.setdefault(tuple(row[p] for p in positions), []).append(row)
                    index = {key: tuple(bucket) for key, bucket in
                             budget.checked(buckets.items(), check_deadline=self.check)}
                    self.indexes[key] = index
        return index.get(wanted, ())

    def identifier(self, relation, row):
        key = (relation, id(row))
        result = self.fact_ids.get(key)
        if result is None:
            # Equal content has equal identity. A concurrent duplicate hash
            # cannot overwrite a different answer; rows live with this store.
            result = self.fact_ids.setdefault(key, fact_id(relation, row))
        return result


class _Witness:
    """Re-evaluate each rule once over the saturated rows to attach parents.

    The evaluation backends derive facts, not explanation objects. Reconstructing one
    fact at a time is the wrong direction: a projection over a large LLVM
    relation invokes a general backward-chainer millions of times even though
    the rule body itself only has to be joined once.  This walker evaluates each
    body over the already saturated stage, records the first matching parent
    tuple for every pending fact, and stops a head relation as soon as all of its
    rows have witnesses.  Rule order and row order therefore retain the same
    bounded, first-witness policy as the old per-fact matcher.

    Relations are materialized once and lazily indexed by whichever columns are
    already bound.  Parent ids are also cached: six graph projections over one
    LLVM instruction cite the same input fact rather than hashing it six times.
    """

    def __init__(
        self,
        rows: Callable[[str], Iterable[tuple]],
        rules: tuple[Rule, ...],
        pending: list[tuple[str, tuple]],
        available: Iterable[tuple[str, tuple]] | None = None,
        check_deadline: Callable[[], None] | None = None,
        profile_rule: Callable | None = None,
        shared: _WitnessData | None = None,
    ):
        self._shared = shared
        self.rows = rows
        self.rules = rules
        self.pending = pending
        self._check_deadline = check_deadline or budget.check
        self._profile_rule = profile_rule
        self._deadline_ticks = 0
        self.extra: dict[str, list[tuple]] = {}
        for relation, values in pending if available is None else available:
            self._check()
            self.extra.setdefault(relation, []).append(values)
        self._materialized: dict[str, tuple[tuple, ...]] = {}
        self._indexes: dict[
            tuple[str, tuple[int, ...]], dict[tuple[Value, ...], tuple[tuple, ...]]
        ] = {}
        self._fact_ids: dict[tuple[str, int], str] = {}
        self._targets: dict[str, dict[tuple[tuple, int], int]] = {}
        self._results: list[tuple[Rule, tuple[str, ...]] | None] = []
        self._remaining: dict[str, int] = {}

    def _check(self, *, force: bool = False) -> None:
        if self._check_deadline is None:
            return
        self._deadline_ticks += 1
        if force or self._deadline_ticks % 4_096 == 0:
            self._check_deadline()

    def _relation_rows(self, relation: str) -> tuple[tuple, ...]:
        if self._shared is not None:
            return self._shared.rows(relation)
        cached = self._materialized.get(relation)
        if cached is None:
            self._check(force=True)
            cached = tuple(self.rows(relation)) + tuple(self.extra.get(relation, ()))
            self._check(force=True)
            self._materialized[relation] = cached
        return cached

    def _candidate_rows(
        self,
        relation: str,
        constraints: tuple[tuple[int, Value], ...],
    ) -> tuple[tuple, ...]:
        if self._shared is not None:
            return self._shared.candidates(relation, constraints)
        rows = self._relation_rows(relation)
        if not constraints:
            return rows
        positions = tuple(position for position, _value in constraints)
        wanted = tuple(value for _position, value in constraints)
        cache_key = (relation, positions)
        index = self._indexes.get(cache_key)
        if index is None:
            building: dict[tuple[Value, ...], list[tuple]] = {}
            for row in rows:
                self._check()
                if any(position >= len(row) for position in positions):
                    continue
                key = tuple(row[position] for position in positions)
                building.setdefault(key, []).append(row)
            index = {}
            for key, bucket in building.items():
                self._check()
                index[key] = tuple(bucket)
            self._check(force=True)
            self._indexes[cache_key] = index
        return index.get(wanted, ())

    def _fact_id(self, relation: str, row: tuple) -> str:
        if self._shared is not None:
            return self._shared.identifier(relation, row)
        # Materialized relation tuples stay alive for the whole pass, so object
        # identity is a safe cache key and avoids rebuilding and hashing a typed
        # copy of the same parent row for every rule that cites it.
        key = (relation, id(row))
        identifier = self._fact_ids.get(key)
        if identifier is None:
            identifier = fact_id(relation, row)
            self._fact_ids[key] = identifier
        return identifier

    @staticmethod
    def _row_key(values: tuple) -> tuple[tuple, int]:
        """Knowledge rows distinguish bools from ints even though Python does not."""

        return values, sum(
            1 << position
            for position, value in enumerate(values)
            if isinstance(value, bool)
        )

    @staticmethod
    def _resolve(
        term: Term, bindings: dict[str, Value]
    ) -> tuple[Value | None, bool]:
        if isinstance(term, Variable):
            if term.anonymous or term.name not in bindings:
                return None, False
            return bindings[term.name], True
        if isinstance(term, (Expression, Call)):
            if any(
                variable.anonymous or variable.name not in bindings
                for variable in expression_variables(term)
            ):
                return None, False
            try:
                return evaluate(term, lambda variable: bindings[variable.name]), True
            except (OperatorError, FunctionError):
                return None, False
        return term, True

    def find_all(self) -> list[tuple[Rule, tuple[str, ...]] | None]:
        self._check(force=True)
        self._results = [None] * len(self.pending)
        for index, (relation, values) in enumerate(self.pending):
            self._check()
            self._targets.setdefault(relation, {})[self._row_key(values)] = index
            self._remaining[relation] = self._remaining.get(relation, 0) + 1

        for rule in self.rules:
            self._check(force=True)
            relation = rule.head.relation
            if self._remaining.get(relation, 0):
                with self._profile_rule(rule) if self._profile_rule else nullcontext():
                    self._walk(rule, 0, {}, ())

        self._check(force=True)
        return self._results

    def _record(
        self,
        rule: Rule,
        bindings: dict[str, Value],
        parents: tuple[str, ...],
    ) -> bool:
        try:
            values = []
            for term in rule.head.terms:
                if isinstance(term, Variable):
                    values.append(bindings[term.name])
                elif isinstance(term, (Expression, Call)):
                    values.append(
                        evaluate(term, lambda variable: bindings[variable.name])
                    )
                else:
                    values.append(term)
        except (KeyError, OperatorError, FunctionError):
            return False
        row = tuple(values)

        targets = self._targets.get(rule.head.relation)
        if not targets:
            return True
        pending_index = targets.pop(self._row_key(row), None)
        if pending_index is None:
            return False
        self._results[pending_index] = (rule, parents)
        self._remaining[rule.head.relation] -= 1
        return self._remaining[rule.head.relation] == 0

    def _walk(
        self,
        rule: Rule,
        index: int,
        bindings: dict[str, Value],
        parents: tuple[str, ...],
    ) -> bool:
        if index == len(rule.body):
            return self._record(rule, bindings, parents)
        atom = rule.body[index]

        if is_operator(atom.relation):
            left, right = atom.terms
            left_value, left_bound = self._resolve(left, bindings)
            right_value, right_bound = self._resolve(right, bindings)
            if atom.relation == "=" and left_bound != right_bound:
                target = right if left_bound else left
                value = left_value if left_bound else right_value
                if not isinstance(target, Variable) or target.anonymous:
                    return False
                bindings[target.name] = value
                stop = self._walk(rule, index + 1, bindings, parents)
                del bindings[target.name]
                return stop
            if not left_bound or not right_bound:
                return False
            try:
                if not apply_operator(atom.relation, left_value, right_value):
                    return False
            except OperatorError:
                return False
            return self._walk(rule, index + 1, bindings, parents)

        constraints: list[tuple[int, Value]] = []
        for position, term in enumerate(atom.terms):
            value, bound = self._resolve(term, bindings)
            if bound:
                constraints.append((position, value))
        candidates = self._candidate_rows(atom.relation, tuple(constraints))

        if atom.negated:
            if candidates:
                return False
            return self._walk(rule, index + 1, bindings, parents)

        for row in candidates:
            self._check()
            if len(row) != len(atom.terms):
                continue
            added: list[str] = []
            consistent = True
            for term, cell in zip(atom.terms, row):
                if isinstance(term, Variable):
                    if term.anonymous:
                        continue
                    previous = bindings.get(term.name, _WITNESS_UNBOUND)
                    if previous is _WITNESS_UNBOUND:
                        bindings[term.name] = cell
                        added.append(term.name)
                    elif previous != cell:
                        consistent = False
                        break
                elif isinstance(term, (Expression, Call)):
                    value, bound = self._resolve(term, bindings)
                    if not bound or value != cell:
                        consistent = False
                        break
                elif term != cell:
                    consistent = False
                    break
            stop = False
            if consistent:
                stop = self._walk(
                    rule,
                    index + 1,
                    bindings,
                    parents + (self._fact_id(atom.relation, row),),
                )
            for name in added:
                del bindings[name]
            if stop:
                return True
        return False


# ---------------------------------------------------- aggregate witnesses


def _body_solutions(
    rule: Rule, rows: Callable[[str], Iterable[tuple]],
    *, check_deadline: Callable[[], None] | None = None,
) -> Iterator[tuple[dict[str, Value], tuple[str, ...]]]:
    """Every solution of one rule body: (bindings, positive parent fact ids).

    A compact join for the aggregate-witness path below.  Bodies are unordered
    in this language, so an item whose variables are not yet bound is deferred
    and retried once another item binds them; a body none of whose remaining
    items can make progress is refused rather than guessed at.
    """

    checkpoint = check_deadline if check_deadline is not None else budget.check
    deadline_ticks = 0

    def check() -> None:
        # A join can scan for minutes without yielding a solution. Poll inside
        # candidate scans and recursive expansion, not only at their outputs.
        nonlocal deadline_ticks
        deadline_ticks += 1
        if deadline_ticks % 256 == 0:
            checkpoint()

    def ready(item: Atom, bindings: dict[str, Value]) -> bool:
        if is_operator(item.relation) or item.negated:
            return all(
                not variable.anonymous and variable.name in bindings
                for term in item.terms
                for variable in expression_variables(term)
            )
        # A positive atom is ready when its computed arguments are computable;
        # plain variables bind and constants compare regardless.
        return all(
            all(
                not variable.anonymous and variable.name in bindings
                for variable in expression_variables(term)
            )
            for term in item.terms
            if isinstance(term, (Expression, Call))
        )

    def binding_form(
        item: Atom, bindings: dict[str, Value]
    ) -> tuple[str, Term] | None:
        if item.relation != "=":
            return None
        left, right = item.terms
        for target, expression in ((left, right), (right, left)):
            if (
                isinstance(target, Variable)
                and not target.anonymous
                and target.name not in bindings
                and all(
                    not variable.anonymous and variable.name in bindings
                    for variable in expression_variables(expression)
                )
            ):
                return target.name, expression
        return None

    def extend(
        bindings: dict[str, Value],
        parents: tuple[str, ...],
        remaining: tuple[Atom, ...],
    ) -> Iterator[tuple[dict[str, Value], tuple[str, ...]]]:
        check()
        if not remaining:
            yield dict(bindings), parents
            return
        pick = next(
            (
                index
                for index, item in enumerate(remaining)
                if ready(item, bindings) or binding_form(item, bindings)
            ),
            None,
        )
        if pick is None:
            raise IncrementalError(
                f"rule {rule.identifier} body cannot be ordered for the "
                "aggregate witness join"
            )
        item = remaining[pick]
        rest = remaining[:pick] + remaining[pick + 1 :]
        if is_operator(item.relation):
            bound = binding_form(item, bindings)
            if bound is not None:
                name, expression = bound
                try:
                    bindings[name] = evaluate(
                        expression, lambda variable: bindings[variable.name]
                    )
                except (OperatorError, FunctionError):
                    return
                yield from extend(bindings, parents, rest)
                del bindings[name]
                return
            left, _ = _Witness._resolve(item.terms[0], bindings)
            right, _ = _Witness._resolve(item.terms[1], bindings)
            try:
                held = apply_operator(item.relation, left, right)
            except OperatorError:
                return
            if held is True:
                yield from extend(bindings, parents, rest)
            return
        if item.negated:
            wanted = tuple(
                _Witness._resolve(term, bindings)[0] for term in item.terms
            )
            key = _Witness._row_key(wanted)
            for row in rows(item.relation):
                check()
                if _Witness._row_key(tuple(row)) == key:
                    return
            yield from extend(bindings, parents, rest)
            return
        for row in rows(item.relation):
            check()
            row = tuple(row)
            if len(row) != len(item.terms):
                continue
            added: list[str] = []
            consistent = True
            for term, cell in zip(item.terms, row):
                if isinstance(term, Variable):
                    if term.anonymous:
                        continue
                    if term.name in bindings:
                        if _Witness._row_key((bindings[term.name],)) != (
                            _Witness._row_key((cell,))
                        ):
                            consistent = False
                            break
                    else:
                        bindings[term.name] = cell
                        added.append(term.name)
                else:
                    value, bound = _Witness._resolve(term, bindings)
                    if not bound or _Witness._row_key((value,)) != (
                        _Witness._row_key((cell,))
                    ):
                        consistent = False
                        break
            if consistent:
                yield from extend(
                    bindings,
                    parents + (fact_id(item.relation, row),),
                    rest,
                )
            for name in added:
                del bindings[name]

    checkpoint()
    yield from extend({}, (), tuple(rule.body))
    checkpoint()


def _aggregate_group_witnesses(
    rule: Rule, rows: Callable[[str], Iterable[tuple]],
    *, check_deadline: Callable[[], None] | None = None,
) -> dict[tuple, tuple[Value, tuple[str, ...]]]:
    """Per group of one aggregate rule: the aggregate value and its witness.

    Mirrors the evaluator's own semantics — distinct values per group,
    ``count`` citing no parents, ``min``/``max`` citing one body solution that
    achieves the extremum — so a foreign backend's aggregate landings explain
    the same way native ones do.  The witness among ties is the solution with
    the smallest parent list, which is deterministic for the shared caches.
    """

    found = head_aggregate(rule)
    assert found is not None
    position, call = found
    aggregated = call.arguments[0]
    group_terms = [
        term for index, term in enumerate(rule.head.terms) if index != position
    ]
    groups: dict[tuple, dict[tuple, tuple[Value, tuple[str, ...]]]] = {}
    for bindings, parents in budget.checked(
        _body_solutions(rule, rows, check_deadline=check_deadline),
        check_deadline=check_deadline,
    ):
        lookup = lambda variable: bindings[variable.name]  # noqa: E731
        group = tuple(evaluate(term, lookup) for term in group_terms)
        value = bindings[aggregated.name]
        distinct = groups.setdefault(_Witness._row_key(group), {})
        value_key = _Witness._row_key((value,))
        previous = distinct.get(value_key)
        if previous is None or parents < previous[1]:
            distinct[value_key] = (value, parents)
    results: dict[tuple, tuple[Value, tuple[str, ...]]] = {}
    for group_key, distinct in budget.checked(
        groups.items(), check_deadline=check_deadline
    ):
        if call.function == "count":
            results[group_key] = (len(distinct), ())
            continue
        comparison = "<" if call.function == "min" else ">"
        best: tuple[Value, tuple[str, ...]] | None = None
        for value, parents in budget.checked(
            distinct.values(), check_deadline=check_deadline
        ):
            if best is None or apply_operator(comparison, value, best[0]) is True:
                best = (value, parents)
        assert best is not None
        results[group_key] = best
    return results


def witness_mode() -> str:
    """How a backend without native witnesses gives its Datalog rows a witness.

    ``on_request`` (the default, DESIGN 2.11): rows land without one and a
    reader's request finds the first witness for that row alone.  ``eager``
    retains the former re-join of every rule body over every derived row; it
    is the reference the on-request search is checked against.
    """

    raw = (os.environ.get("RLCRAFTER_WITNESSES") or "on_request").strip().lower()
    if raw not in ("on_request", "eager"):
        raise IncrementalError(
            f"RLCRAFTER_WITNESSES must be 'on_request' or 'eager', got {raw!r}"
        )
    return raw


def _same_cell(left: Value, right: Value) -> bool:
    """Equal and the same kind: a bool never stands in for an int here."""

    return left == right and isinstance(left, bool) == isinstance(right, bool)


class _HeadBoundWitness(_Witness):
    """The eager walker's first witness for ONE row, searched with its head bound.

    The walk is the eager walker's: the same body order, the same candidate
    rows in the same order, the same consistency tests, and ``_record`` still
    compares the computed head by its typed key.  The row's own head values
    only prune it early.  A plain head variable's value constrains index
    lookups (Python equality, so a bool and an int share a bucket exactly as
    they would unconstrained), and when the body first binds that variable the
    cell must equal the head value with the same kind -- the eager walker binds
    from the body and would refuse a differently typed head at ``_record``.  So
    the solutions visited are exactly the eager walk's solutions that can
    produce this row, in the same order, and the first one is the same witness.
    """

    def __init__(self, shared: "_WitnessData", rule: Rule, relation: str,
                 values: tuple, check_deadline: Callable[[], None] | None):
        super().__init__(shared.rows, (rule,), [(relation, values)], (),
                         check_deadline, shared=shared)
        self._hints: dict[str, Value] = {}
        self._possible = True
        for term, value in zip(rule.head.terms, values):
            if isinstance(term, Variable):
                if term.anonymous:
                    continue
                held = self._hints.setdefault(term.name, value)
                if not _same_cell(held, value):
                    self._possible = False
            elif not isinstance(term, (Expression, Call)) and not _same_cell(term, value):
                self._possible = False

    def find(self) -> tuple[str, ...] | None:
        if not self._possible:
            return None
        (relation, values), = self.pending
        self._results = [None]
        self._targets = {relation: {self._row_key(values): 0}}
        self._remaining = {relation: 1}
        rule = self.rules[0]
        self._walk(rule, 0, {}, ())
        found = self._results[0]
        return None if found is None else found[1]

    def _walk(self, rule, index, bindings, parents):
        if index == len(rule.body):
            return self._record(rule, bindings, parents)
        atom = rule.body[index]

        if is_operator(atom.relation):
            left, right = atom.terms
            left_value, left_bound = self._resolve(left, bindings)
            right_value, right_bound = self._resolve(right, bindings)
            if atom.relation == "=" and left_bound != right_bound:
                target = right if left_bound else left
                value = left_value if left_bound else right_value
                if not isinstance(target, Variable) or target.anonymous:
                    return False
                hint = self._hints.get(target.name, _WITNESS_UNBOUND)
                if hint is not _WITNESS_UNBOUND and not _same_cell(value, hint):
                    return False
                bindings[target.name] = value
                stop = self._walk(rule, index + 1, bindings, parents)
                del bindings[target.name]
                return stop
            if not left_bound or not right_bound:
                return False
            try:
                if not apply_operator(atom.relation, left_value, right_value):
                    return False
            except OperatorError:
                return False
            return self._walk(rule, index + 1, bindings, parents)

        constraints: list[tuple[int, Value]] = []
        for position, term in enumerate(atom.terms):
            value, bound = self._resolve(term, bindings)
            if bound:
                constraints.append((position, value))
            elif (not atom.negated and isinstance(term, Variable)
                  and not term.anonymous and term.name in self._hints):
                constraints.append((position, self._hints[term.name]))
        candidates = self._candidate_rows(atom.relation, tuple(constraints))

        if atom.negated:
            if candidates:
                return False
            return self._walk(rule, index + 1, bindings, parents)

        for row in candidates:
            self._check()
            if len(row) != len(atom.terms):
                continue
            added: list[str] = []
            consistent = True
            for term, cell in zip(atom.terms, row):
                if isinstance(term, Variable):
                    if term.anonymous:
                        continue
                    previous = bindings.get(term.name, _WITNESS_UNBOUND)
                    if previous is _WITNESS_UNBOUND:
                        hint = self._hints.get(term.name, _WITNESS_UNBOUND)
                        if hint is not _WITNESS_UNBOUND and not _same_cell(cell, hint):
                            consistent = False
                            break
                        bindings[term.name] = cell
                        added.append(term.name)
                    elif previous != cell:
                        consistent = False
                        break
                elif isinstance(term, (Expression, Call)):
                    value, bound = self._resolve(term, bindings)
                    if not bound or value != cell:
                        consistent = False
                        break
                elif term != cell:
                    consistent = False
                    break
            stop = False
            if consistent:
                stop = self._walk(
                    rule,
                    index + 1,
                    bindings,
                    parents + (self._fact_id(atom.relation, row),),
                )
            for name in added:
                del bindings[name]
            if stop:
                return True
        return False


def witness_on_request(
    knowledge, relation: str, values: tuple, rules: tuple[Rule, ...], revision: str,
    *, check_deadline: Callable[[], None] | None = None,
) -> Derivation:
    """The witness the eager re-join would have landed for one on-request row.

    Mirrors ``IncrementalEvaluator._advance``'s eager order: the head's last
    aggregate clause first, by its group (the eager pass keeps one aggregate
    clause per head), then every clause in program order, the first whose
    head-bound walk finds a solution.  Rows are the knowledge base's own, in
    landing order, which for a stage evaluated in one turn is the order the
    eager walker read from the backend's fixpoint.
    """

    shared = knowledge.witness_data()
    rows = shared.rows
    aggregate = None
    for rule in rules:
        if head_aggregate(rule) is not None:
            aggregate = rule
    if aggregate is not None:
        position = head_aggregate(aggregate)[0]
        groups = knowledge.aggregate_witnesses(
            aggregate,
            lambda: _aggregate_group_witnesses(aggregate, rows, check_deadline=check_deadline),
        )
        group = tuple(value for column, value in enumerate(values) if column != position)
        held = groups.get(_Witness._row_key(group))
        if held is not None and _Witness._row_key((held[0],)) == _Witness._row_key((values[position],)):
            return _derivation(aggregate, held[1], revision)
    for rule in rules:
        parents = _HeadBoundWitness(shared, rule, relation, values, check_deadline).find()
        if parents is not None:
            return _derivation(rule, parents, revision)
    raise EngineError(
        f"derived fact {relation}{values!r} has no witness under the clauses "
        "that derive it; the backend and the rules disagree" + origin_notes(values)
    )


def _derivation(rule: Rule, parents: tuple[str, ...], revision: str) -> Derivation:
    return Derivation(
        "datalog",
        source=rule.source,
        line=rule.line,
        column=rule.column,
        rule_id=rule.identifier,
        parents=tuple(parents),
        detail=rule.text,
        revision=revision,
    )


class IncrementalEvaluator:
    """One stage's persistent evaluation: a backend, plus everything it is not told.

    The stage's rules go to the backend once, at construction.  ``advance`` feeds
    it what has become visible, takes what it newly derived, and turns each
    derived fact into a landing with its witness.
    """

    def __init__(
        self,
        program: Program,
        backend: BackendFactory,
        stage: str | None = None,
    ):
        self.program = program
        self.heads = {rule.head.relation for rule in program.rules}
        self.reads = {
            atom.relation
            for rule in program.rules
            for atom in rule.body
            if not is_operator(atom.relation)
        }
        self._backend = backend(_backend_program(program))
        # The stage's name, offered to a backend that wants it — probed, like
        # every capability on this boundary.  The flowlog-interp backend keys
        # its resident stratum-cache daemons on it, so one engine process
        # serves a stage across rule edits and forks instead of one per
        # backend instance.
        hint = getattr(self._backend, "stage_hint", None)
        if callable(hint):
            hint(stage)
        self._witness_mode = witness_mode()
        # Wall clock and turns this stage has spent, so a slow stage is visible
        # as a stage rather than only as a pipeline that timed out.  Evaluation
        # cost was published on `check` after it became fatal once; this is the
        # per-stage half of the same measurement, and it covers the witness pass
        # too, which for a foreign backend is most of the cost.
        self.seconds = 0.0
        self.turns = 0
        self._activity = "not_started"
        self._witness_costs: dict[str, dict] = {}
        # Facts landed and their attribution per clause, counted off the
        # witness pass this layer already runs.  A backend with its own
        # counters (`cost_report`, `derived_by_rule`) overrides both; without
        # this, a foreign backend reported `facts: 0` for a stage that landed
        # 159k rows, and `read_rules`'s `derived: N` -- the annotation the
        # 2026-08-24 section promises on every clause -- read 0 everywhere.
        self._facts_landed = 0
        self._landed_by_rule: dict[str, int] = {}

    def cost_report(self, top: int = 8) -> dict[str, object]:
        """This stage's own cost ranking, or ``{}`` from a backend that keeps none.

        ``seconds`` is wall clock inside this stage since the run adopted it --
        offering rows, saturating, and attributing witnesses -- so it is at or
        above the backend's attributable ``rule_seconds``, which counts only the
        joins.  ``turns`` is how many times the stage was advanced; every stage
        but ``restructure`` advances once.
        """

        report = getattr(self._backend, "cost_report", None)
        merged: dict[str, object] = {
            "seconds": round(self.seconds, 3),
            "turns": self.turns,
            # Counted off the witness pass; a backend with its own counters
            # overrides it below.  Without this a foreign backend reported
            # `facts: 0` for every stage of a run that landed 1.4M rows.
            "facts": self._facts_landed,
        }
        if callable(report):
            merged.update(report(top))
        merged["activity"] = self._activity
        costs = {row["rule"]: dict(row) for row in merged.get("hottest", ())}
        for rule, measured in self._witness_costs.items():
            row = costs.setdefault(rule, {**measured, "seconds": 0.0})
            row["seconds"] += measured["seconds"]
            row["witness_seconds"] = measured["seconds"]
        if costs:
            merged["hottest"] = sorted(costs.values(), key=lambda row: -row["seconds"])[:top]
        return merged

    @contextmanager
    def _profile_witness(self, rule: Rule):
        started = monotonic()
        try:
            yield
        finally:
            # Scalar counters only: safe to read after the function deadline.
            row = self._witness_costs.setdefault(rule.identifier, {
                "rule": rule.identifier, "source": rule.source, "line": rule.line,
                "head": rule.head.relation, "text": rule.text[:240],
                "measurement": "provenance_join", "seconds": 0.0,
            })
            row["seconds"] += monotonic() - started

    def derived_by_rule(self) -> Mapping[str, int]:
        """Rows per clause: the backend's own count, or the eager witness pass's.

        A backend that counts (FlowLog under on-request witnesses, DESIGN 2.11)
        reports the rows each clause derives in the final fixpoint; a row two
        clauses derive counts for both.  The eager pass counts each row once,
        for the clause of its first witness.
        """

        counted = getattr(self._backend, "derived_by_rule", None)
        if callable(counted):
            counts = counted()
            if counts is not None:
                return dict(counts)
        return dict(self._landed_by_rule)

    def _native_landings(
        self,
        pending: list[tuple[str, tuple]],
        witnesses: tuple[tuple, ...],
        rules: dict[str, Rule],
    ) -> list["Landing"]:
        """Turn a backend's own witnesses into the derivations Ink records."""

        if len(witnesses) != len(pending):
            raise IncrementalError(
                f"the backend returned {len(pending)} facts but "
                f"{len(witnesses)} witnesses"
            )
        landings: list["Landing"] = []
        for (relation, values), witness in zip(pending, witnesses):
            if len(witness) == 2:
                rule_id, parents = witness
                witness_detail = ""
            elif len(witness) == 3:
                rule_id, parents, witness_detail = witness
            else:
                raise IncrementalError(
                    f"derived fact {relation}{values!r} has a malformed native "
                    f"witness {witness!r}"
                )
            rule = rules.get(rule_id)
            if rule is None:
                raise IncrementalError(
                    f"derived fact {relation}{values!r} cites rule {rule_id!r}, "
                    "which the active stage program does not contain"
                )
            landings.append(
                (
                    relation,
                    values,
                    Derivation(
                        "datalog",
                        source=rule.source,
                        line=rule.line,
                        column=rule.column,
                        rule_id=rule.identifier,
                        parents=tuple(parents),
                        detail=witness_detail or rule.text,
                        revision=self.program.revision,
                    ),
                )
            )
        return landings

    def advance(
        self, view: "StageView", *, max_new_facts: int | None = None
    ) -> tuple[int, list["Landing"]]:
        started = monotonic()
        self.turns += 1
        try:
            return self._advance(view, max_new_facts=max_new_facts)
        finally:
            # A turn that refused still spent the time, so it is charged for it:
            # a clause that made the stage unaffordable is exactly the clause
            # whose evaluation ends in a deadline.
            self.seconds += monotonic() - started

    def _advance(
        self, view: "StageView", *, max_new_facts: int | None = None
    ) -> tuple[int, list["Landing"]]:
        self._activity = "input_transfer"
        landings: list["Landing"] = []
        local: dict[str, list[tuple]] = {}
        check_deadline = getattr(self._backend, "check_evaluation_deadline", None)
        if not callable(check_deadline):
            check_deadline = None
        if callable(check_deadline):
            check_deadline()

        def visible_rows(relation: str) -> Iterator[tuple]:
            yield from view.rows(relation)
            yield from local.get(relation, ())

        # Witnesses re-join against this stage's OWN head relations through the
        # backend's current fixpoint when it can report one.  The knowledge
        # base is append-only across turns, so after an exempted retraction
        # (an aggregate group whose value moved, and its consumers) the view
        # holds superseded generations — a negation checked against those
        # refuses a fact the current fixpoint genuinely derives, and a
        # positive matched against them cites a stale parent.  Inputs are
        # add-only by contract and stay on the view.
        fixpoint = getattr(self._backend, "fixpoint_rows", None)

        visible = (
            (relation, tuple(row))
            for relation in sorted(self.reads - self.heads)
            for row in visible_rows(relation)
        )
        # Each turn offers what became visible and lands what is newly derived.
        # Reuse across evaluations is the engine's own cache (--cache-dir),
        # never a Python layer (DESIGN 2.11).
        self._backend.push(visible)
        native = getattr(self._backend, "derivations", None)
        on_request = not callable(native) and self._witness_mode == "on_request"
        try:
            self._activity = "native_evaluation"
            # These rows are already counted in shared knowledge. A backend
            # may return their seed derivations, so reserve budget for them
            # here and omit them from landings below.
            if on_request:
                # Compared by typed row, not by hashed identity: the same test
                # fact_id equality makes, without hashing every derived row.
                seeds = {
                    (fact.relation, _Witness._row_key(tuple(fact.terms)))
                    for fact in self.program.facts if fact.relation in self.heads
                }
            else:
                seeds = {
                    fact_id(fact.relation, fact.terms)
                    for fact in self.program.facts if fact.relation in self.heads
                }
            derived = self._backend.saturate(
                max_new_facts=(max_new_facts + len(seeds)
                               if max_new_facts is not None else None)
            )
        except FunctionError as error:
            raise IncrementalError(str(error)) from error
        self._activity = "landing" if on_request else "provenance"
        if callable(check_deadline):
            check_deadline()
        if not derived:
            return 0, landings

        if on_request:
            seed_relations = {relation for relation, _key in seeds}
            for relation, values in budget.checked(derived, check_deadline=check_deadline):
                if relation in seed_relations and (relation, _Witness._row_key(values)) in seeds:
                    continue
                landings.append((relation, values, ON_REQUEST))
            if max_new_facts is not None and len(landings) > max_new_facts:
                raise IncrementalError(
                    f"stage derived {len(landings)} new fact(s), exceeding the "
                    f"budget of {max_new_facts}"
                )
            self._facts_landed += len(landings)
            return 1, landings

        pending = list(derived)
        seed_rows = {index for index, row in enumerate(pending)
                     if fact_id(*row) in seeds}
        returned_count = len(pending) - len(seed_rows)
        if max_new_facts is not None and returned_count > max_new_facts:
            raise IncrementalError(
                f"stage derived {returned_count} new fact(s), exceeding the "
                f"budget of {max_new_facts}"
            )
        if callable(check_deadline):
            check_deadline()
        rules = {rule.identifier: rule for rule in self.program.rules}

        if callable(native):
            # A backend that keeps the parents its own joins read has already
            # done this work; re-deriving them in Python would be a second,
            # slower opinion about a question the evaluator answered.
            witnesses = native()
            if len(witnesses) != len(pending):
                raise IncrementalError(
                    f"the backend returned {len(pending)} facts but "
                    f"{len(witnesses)} witnesses"
                )
            kept = [(row, witness) for index, (row, witness)
                    in enumerate(zip(pending, witnesses)) if index not in seed_rows]
            return 1, self._native_landings(
                [row for row, _ in kept], tuple(w for _, w in kept), rules)

        pending = [row for index, row in enumerate(pending) if index not in seed_rows]

        pending_by_relation = {}
        for relation, values in budget.checked(pending, check_deadline=check_deadline):
            pending_by_relation.setdefault(relation, []).append(values)

        def complete_rows(relation):
            if relation in self.heads and callable(fixpoint):
                rows = fixpoint(relation)
                if rows is not None:
                    # This already includes the pending delta. Appending it
                    # again doubles indexes and multiplies witness joins.
                    return rows
            return (*visible_rows(relation), *pending_by_relation.get(relation, ()))

        shared = _WitnessData(complete_rows, check_deadline)

        # Aggregate landings cannot be re-joined the plain way — the head's
        # aggregate position holds a computed extremum or count, not a body
        # column — so they are witnessed first, by re-computing each group the
        # way the evaluator does.  The backends that refused aggregation never
        # exercised this path; the flowlog-interp backend does.
        pre_found: dict[int, tuple[Rule, tuple[str, ...]]] = {}
        aggregate_rules = {
            rule.head.relation: rule
            for rule in self.program.rules
            if head_aggregate(rule) is not None
        }
        if aggregate_rules:

            def aggregate(item):
                relation, rule = item
                with self._profile_witness(rule):
                    return relation, _aggregate_group_witnesses(
                        rule, shared.rows, check_deadline=check_deadline)

            group_caches = dict(ordered_map(aggregate, [
                (relation, rule) for relation, rule in aggregate_rules.items()
                if relation in pending_by_relation]))
            for index, (relation, values) in enumerate(
                budget.checked(pending, check_deadline=check_deadline)
            ):
                rule = aggregate_rules.get(relation)
                if rule is None:
                    continue
                position = head_aggregate(rule)[0]
                group = tuple(
                    value
                    for column, value in enumerate(values)
                    if column != position
                )
                held = group_caches[relation].get(_Witness._row_key(group))
                if held is not None and _Witness._row_key((held[0],)) == (
                    _Witness._row_key((values[position],))
                ):
                    pre_found[index] = (rule, held[1])

        found_all: list[tuple[Rule, tuple[str, ...]] | None] = [None] * len(pending)
        for index, found in pre_found.items():
            found_all[index] = found
        missing = [
            row
            for index, row in enumerate(pending)
            if found_all[index] is None
        ]
        missing_indexes = [
            index
            for index in range(len(pending))
            if found_all[index] is None
        ]

        if missing:
            groups = {}
            for index, row in zip(missing_indexes, missing):
                groups.setdefault(row[0], []).append((index, row))
            rules_by_head = {}
            for rule in self.program.rules:
                rules_by_head.setdefault(rule.head.relation, []).append(rule)

            def explain(item):
                relation, group = item
                indexes, rows = zip(*group)
                witnesses = _Witness(
                    shared.rows, tuple(rules_by_head[relation]), list(rows), (),
                    check_deadline, profile_rule=self._profile_witness, shared=shared)
                return indexes, witnesses.find_all()

            for indexes, findings in ordered_map(explain, groups.items()):
                for index, found in zip(indexes, findings):
                    found_all[index] = found

        for index, ((relation, values), found) in enumerate(
            zip(pending, found_all), 1
        ):
            if (
                callable(check_deadline)
                and index % 4_096 == 0
            ):
                check_deadline()
            if found is None:
                # The one divergence with a known shape gets named: min/max
                # over a text column.  This backend orders interned text by
                # handle, not by content, so its extremum matches the
                # evaluator's only while the group holds one distinct value --
                # measured 2026-08-27, `highest(max(S))` over three symbols
                # returned the middle one and this refusal carried no cause.
                detail = ""
                divergent = aggregate_rules.get(relation)
                measured = head_aggregate(divergent) if divergent else None
                if measured is not None:
                    position, aggregate = measured
                    if aggregate.function in ("min", "max") and isinstance(
                        values[position], str
                    ):
                        detail = (
                            f". Likely cause: {aggregate.function}() over a "
                            "text column -- this backend orders interned text "
                            "by handle, not by content, so its extremum can "
                            "differ from the evaluator's wherever a group "
                            "holds more than one distinct value. Aggregate "
                            "over an integer key instead (clause "
                            f"{divergent.identifier})"
                        )
                raise IncrementalError(
                    f"derived fact {relation}{values!r} has no witness under "
                    "the active rules; the backend and the rules disagree"
                    + origin_notes(values)
                    + detail
                )
            rule, parents = found
            self._facts_landed += 1
            self._landed_by_rule[rule.identifier] = (
                self._landed_by_rule.get(rule.identifier, 0) + 1
            )
            derivation = Derivation(
                "datalog",
                source=rule.source,
                line=rule.line,
                column=rule.column,
                rule_id=rule.identifier,
                parents=parents,
                detail=rule.text,
                revision=self.program.revision,
            )
            landings.append((relation, values, derivation))
            local.setdefault(relation, []).append(values)
        return 1, landings


__all__ = [
    "Backend",
    "BackendFactory",
    "IncrementalError",
    "IncrementalEvaluator",
]
