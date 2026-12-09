"""A small, schema-free Datalog engine: rules, knowledge, scheduled evaluation.

Relations are created when facts or rules mention them.  Their arity is inferred for the
current rule set; there is no catalogue to update when a rule introduces a relation.

Evaluation is scheduled: :func:`assemble_pipeline` splits the program into stages —
the uncontracted base stage (top-level overlay ``.dl`` files) and one stage per
learned stage declared in ``interfaces/<name>.yaml`` — checks every declared input/output
boundary, and gives
each stage its own :class:`Program` along with the schedule the declarations imply:
which stages produce its inputs, and which relations it may ever observe.  The
scheduler in ``rlcrafter/engine/scheduler.py`` combines ordinary fixpoint stages
into one stratified program, keeping custom control drivers as barriers. Logical
stage contracts are checked before combining; clause identities and provenance
stay intact. The engine evaluates nothing itself.

The engine owns nothing beyond that: what a decompiler run is — stripped-ELF evidence in,
emission, the oracle — lives in rlcrafter/pipeline/decompiler.py, which drives
this engine and holds the backends it never sees.
"""

from __future__ import annotations

from ..limits import get as get_limit

import ast
from bisect import bisect_right
from collections import OrderedDict, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import TYPE_CHECKING, Iterable, Iterator, Mapping, Sequence

from ..pipeline import budget
from ..input_kind import STEP_DIRECTORY
from .provenance import ON_REQUEST, Derivation, FactRef, fact_id, structure_id
from ..steps import (
    Substep,
    SubstepError,
    check_reader_ownership,
    filed_stage,
    interface_contract,
    interface_paths_for,
    interface_step,
    substeps_for,
)

if TYPE_CHECKING:
    from .incremental import BackendFactory


Value = str | int | bool | None


class EngineError(Exception):
    """Base error for rule loading, evaluation, and decompilation."""


class OperatorError(EngineError):
    """An operator was applied to values it cannot combine or compare."""


class FunctionError(EngineError):
    """A rule-language function could not compute a value from its arguments."""


class RuleSyntaxError(EngineError):
    """A Datalog source file is malformed."""


@dataclass(frozen=True)
class Variable:
    name: str
    anonymous: bool = False


# Arithmetic and comparison are the rule language's own operators, not names a
# vocabulary has to declare: the parser knows them because they are syntax, and
# whoever evaluates a body computes them on the fly from the operator itself.
# ``+`` adds numbers and joins text; ``-`` and ``*`` are numeric.
ARITHMETIC = ("+", "-", "*")
COMPARISONS = ("=", "!=", "<", "<=", ">", ">=")


# Functions are the rule language's other syntax: a name applied to terms,
# written wherever a term is written and computed once its arguments are bound.
# Aggregates use the same parsed ``Call`` shape, but are admitted only directly
# in a rule head and are evaluated over a completed rule body by the evaluator.
#
# It is deliberately *not* random.  A fixpoint language re-derives a clause
# whenever its premises are re-offered, so a fresh identity per call would mint a
# new tuple every round and never converge.  ``uuid`` is a pure function of its
# typed origin instead: independent rules that name the same origin mint the same
# id and can therefore join on it without any rule ever having to pass identities
# to one another.  The whole rule corpus depends on that — a statement rule and a
# placement rule reach the same node id by naming the same instruction — so the
# determinism is the feature, and the "uuid" spelling names the shape of the
# result (a stable u64 identity), not a source of entropy.
FUNCTIONS = (
    "uuid",
    "band",
    "bor",
    "bxor",
    "bnot",
    "shl",
    "ashr",
    "lshr",
    "sdiv",
    "srem",
    "udiv",
    "urem",
    "trunc",
    "sext",
)
AGGREGATES = ("min", "max", "count")


def is_function(name: str) -> bool:
    return name in FUNCTIONS


def is_aggregate(name: str) -> bool:
    return name in AGGREGATES


# Identity is content, so the memo is process-wide, not run-scoped: the same
# origin yields the same id everywhere, and two origins hashing to one id is a
# genuine collision no matter which runs produced them.  The reverse map exists
# only to make that astronomically unlikely silent merge fail loudly.
#
# It is bounded, because it was not.  Both maps are insert-only and `reset` does
# not clear them, so a worker process -- one per round, many rounds, 130 function
# programs each -- accumulated every origin it ever hashed, strings included,
# for its whole life.  `_check_memory` reads the WHOLE process's resident size,
# so that growth eventually surfaces as `out_of_memory` naming the clause staged
# this round: a refusal on evidence about something else entirely (recurring
# lesson 8).  The cap is far above what one function program mints, so the
# collision check still covers every run whole; what a clear gives up is
# detecting a collision between two runs, and two programs' ids never meet.
_UUID_MEMO_MAX = 200_000
_UUID_IDS: dict[tuple[str, tuple[tuple[type, object], ...]], int] = {}
_UUID_ORIGINS: dict[
    int, tuple[tuple[str, tuple[tuple[type, object], ...]], tuple[str, tuple]]
] = {}


def apply_uuid(values: tuple) -> int:
    """Derive one structure identity from a kind and its origin values."""

    if not values:
        raise FunctionError("uuid needs a kind and at least one origin value")
    kind = values[0]
    if not isinstance(kind, str) or not kind:
        raise FunctionError("uuid kind must be a non-empty string")
    # A non-scalar origin value used to reach the identity hash and come back as
    # a bare Python TypeError from the JSON encoder -- "first argument must be a
    # string, not float" -- which names neither the rule nor the term, is not in
    # the evaluator's refusal net, and reads to a model as a defect in its own
    # call rather than in its clause.  It reached six workers 37 times on
    # 2026-08-23.  As a FunctionError it is caught where every other computed-term
    # failure is caught, so the refusal names the clause and the term.
    for position, value in enumerate(values[1:], 1):
        if value is not None and not isinstance(value, (bool, int, str)):
            raise FunctionError(
                f"uuid origin value {position} must be an integer, string, "
                f"boolean or null, not {type(value).__name__} ({value!r})"
            )
    origin = (kind, tuple(values[1:]))
    typed_origin = (
        kind,
        tuple((type(value), value) for value in origin[1]),
    )
    cached = _UUID_IDS.get(typed_origin)
    if cached is not None:
        return cached
    identity = structure_id(*origin)
    previous_key, previous = _UUID_ORIGINS.setdefault(
        identity, (typed_origin, origin)
    )
    if previous_key != typed_origin:
        raise FunctionError(
            f"structure id collision: {origin!r} and {previous!r} both yield "
            f"{identity}"
        )
    if len(_UUID_IDS) >= _UUID_MEMO_MAX:
        # Content-addressed, so dropping the memo costs re-hashing and nothing
        # else: no id moves.  Cleared together, or the reverse map would keep
        # reporting collisions against origins the forward map no longer has.
        _UUID_IDS.clear()
        _UUID_ORIGINS.clear()
        _UUID_ORIGINS[identity] = (typed_origin, origin)
    _UUID_IDS[typed_origin] = identity
    return identity


# A minted id is the top eight bytes of a SHA-256, so the chance a real one
# falls below this floor is 2**-32, while below it sit every position, arity,
# block number and count a diagnostic would otherwise probe -- and occasionally
# annotate with an unrelated coincidence.  The floor buys message quality, not
# speed: the lookup itself is one dict hit.
_MINTED_FLOOR = 1 << 32


def variable_uuid_kind(term: object) -> "Call | None":
    """The first ``uuid`` call under ``term`` whose kind is not a literal, or None.

    ``X = uuid("kind", A, B)`` names a structure by a literal kind and lists its
    origins after it (DESIGN.md, "Structure identity").  Every engine reads the
    kind when it translates the clause -- the FlowLog backend mints with its
    bytes -- so a variable or a number in that position is a clause no engine
    can run, even when the variable would be bound to a string at run time.
    Measured on elf-humaneval-8-preflight, 2026-09-23: ``C = uuid(T, N)`` with
    T bound to "i32" evaluated here and staged, and the pool engine then
    refused every function program of every worker for a quarter of an hour
    until a peer edited it.  One predicate, asked at staging (rule_overlay)
    and when the reference evaluator compiles a rule, so both engines refuse
    the same clause at the same moment.
    """

    if isinstance(term, Call):
        first = term.arguments[0] if term.arguments else None
        if term.function == "uuid" and not (isinstance(first, str) and first):
            return term
        for argument in term.arguments:
            found = variable_uuid_kind(argument)
            if found is not None:
                return found
    elif isinstance(term, Expression):
        return variable_uuid_kind(term.left) or variable_uuid_kind(term.right)
    return None


def variable_uuid_kind_in(clause: object) -> "Call | None":
    """:func:`variable_uuid_kind` over every term of a rule or fact clause."""

    if isinstance(clause, Rule):
        atoms = (clause.head, *clause.body)
    elif isinstance(clause, FactClause):
        atoms = (clause.atom,)
    else:
        return None
    for atom in atoms:
        for term in atom.terms:
            found = variable_uuid_kind(term)
            if found is not None:
                return found
    return None


def uuid_origin(value: object) -> tuple[str, tuple] | None:
    """The kind and origin values ``uuid`` hashed to mint ``value``, or ``None``.

    This is a reader, not a registry.  ``_UUID_ORIGINS`` above is the reverse map
    the collision check already keeps for every id this process has minted, so
    there is nothing new to record and no second source of truth about identity;
    it is process-wide for the same reason that map is, because identity is
    content and the same origin inverts to the same tuple in every run that
    computed it.

    What it is for: an emitter or evaluator refusal that names a node used to
    print a bare u64 and nothing else.  Measured on the 2026-08-23 pool, workers
    wrote "I can't invert uuid" three times and 209 refusals naming an
    uninvertible node id ended in no edit at all, because the id says nothing
    about which rule minted it or from what.
    """

    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < _MINTED_FLOOR
    ):
        return None
    found = _UUID_ORIGINS.get(value)
    return None if found is None else found[1]


def spell_term(term: "Term") -> str:
    """One parsed term back as the rule text that would write it.

    Diagnostics need to name a term, and until this existed they named a rule's
    whole clause text or nothing at all.  It is deliberately the inverse of what
    the parser accepts -- ``null``/``true``/``false``, JSON string quoting, infix
    operators, ``f(a, b)`` calls -- so a message can be pasted back into a
    clause.
    """

    if isinstance(term, Variable):
        return "_" if term.anonymous else term.name
    if isinstance(term, Expression):
        return f"{spell_term(term.left)} {term.operator} {spell_term(term.right)}"
    if isinstance(term, Call):
        arguments = ", ".join(spell_term(argument) for argument in term.arguments)
        return f"{term.function}({arguments})"
    if term is None:
        return "null"
    if isinstance(term, bool):
        return "true" if term else "false"
    if isinstance(term, int):
        return str(term)
    return json.dumps(term)


# How many minted ids deep an origin is unfolded.  One level is not enough: a
# rewrite rule mints from another minted node (`N2 = uuid("rewrite", N1)`), so
# stopping at the first number leaves the reader holding a different u64 it
# still cannot invert.  Three is where a real chain ends, and truncating at the
# number below that is honest rather than unbounded.
_ORIGIN_DEPTH = 3


def spell_uuid(value: object, *, depth: int = _ORIGIN_DEPTH) -> str:
    """``uuid("copy", 4711)`` for a minted id, ``''`` for anything else."""

    origin = uuid_origin(value)
    if origin is None:
        return ""
    kind, arguments = origin
    spelled = [
        (spell_uuid(argument, depth=depth - 1) if depth > 1 else "")
        or spell_term(argument)
        for argument in arguments
    ]
    return f"uuid({spell_term(kind)}, {', '.join(spelled)})"


def with_origin(value: object) -> str:
    """``<id> = uuid("copy", 4711)`` where the id inverts, ``repr(value)`` else.

    The one spelling every refusal that names a node should use, so a worker
    reads the origin the rules named rather than a hash it cannot invert.
    """

    spelled = spell_uuid(value)
    return f"{value!r}" if not spelled else f"{value!r} = {spelled}"


def origin_notes(values: Iterable[object], *, limit: int = 4) -> str:
    """``' where <id> = uuid(...)'`` for the minted ids inside one row.

    A row is spelled as it always was and the notes are appended, so a caller
    matching on the old text still matches: the annotation is additive by
    construction, and absent entirely when nothing in the row inverts.
    """

    seen: dict[object, str] = {}
    for value in values:
        if value in seen:
            continue
        spelled = spell_uuid(value)
        if spelled:
            seen[value] = f"{value!r} = {spelled}"
        if len(seen) == limit:
            break
    if not seen:
        return ""
    return " where " + ", ".join(seen.values())


def _function_arity(name: str, values: tuple, expected: int) -> None:
    if len(values) != expected:
        raise FunctionError(
            f"{name} needs {expected} argument(s), got {len(values)}"
        )


def _function_int(name: str, value: object, position: int) -> int:
    # Booleans are distinct Ink values, despite being ``int`` subclasses in
    # Python. Bit-vector arithmetic therefore accepts integers, not booleans.
    if not isinstance(value, int) or isinstance(value, bool):
        raise FunctionError(
            f"{name} argument {position} must be an integer, got {value!r}"
        )
    return value


def _function_width(name: str, value: object, position: int) -> int:
    width = _function_int(name, value, position)
    if width < 1:
        raise FunctionError(f"{name} width must be at least 1, got {width}")
    return width


def _truncating_quotient(dividend: int, divisor: int) -> int:
    """C signed division without a float conversion, including for bignums."""

    magnitude = abs(dividend) // abs(divisor)
    return -magnitude if (dividend < 0) != (divisor < 0) else magnitude


def apply_function(name: str, values: tuple) -> object:
    """Compute one pure scalar function, refusing every invalid application."""

    if name == "uuid":
        return apply_uuid(values)

    arity = 1 if name == "bnot" else 3 if name == "lshr" else 2
    if name not in FUNCTIONS:
        raise FunctionError(f"unknown function {name!r}")
    _function_arity(name, values, arity)

    left = _function_int(name, values[0], 1)
    if name == "bnot":
        return ~left
    right = _function_int(name, values[1], 2)

    if name == "band":
        return left & right
    if name == "bor":
        return left | right
    if name == "bxor":
        return left ^ right
    if name in ("shl", "ashr"):
        if right < 0:
            raise FunctionError(f"{name} shift count must be nonnegative, got {right}")
        return left << right if name == "shl" else left >> right
    if name == "lshr":
        width = _function_width(name, values[2], 3)
        if right < 0:
            raise FunctionError(f"lshr shift count must be nonnegative, got {right}")
        return (left % (1 << width)) >> right
    if name in ("sdiv", "srem"):
        if right == 0:
            raise FunctionError(f"{name} divisor must not be zero")
        quotient = _truncating_quotient(left, right)
        if name == "sdiv":
            return quotient
        # C's remainder is defined from truncating division, so it carries the
        # dividend's sign rather than Python ``%``'s divisor sign.
        return left - quotient * right
    if name in ("udiv", "urem"):
        if left < 0 or right < 0:
            raise FunctionError(f"{name} operands must be nonnegative")
        if right == 0:
            raise FunctionError(f"{name} divisor must not be zero")
        return left // right if name == "udiv" else left % right
    if name == "trunc":
        width = _function_width(name, right, 2)
        return left % (1 << width)
    if name == "sext":
        width = _function_width(name, right, 2)
        unsigned = left % (1 << width)
        sign = 1 << (width - 1)
        return unsigned - (1 << width) if unsigned & sign else unsigned
    raise FunctionError(f"unknown function {name!r}")


def _typed_equal(left: object, right: object) -> bool:
    """Cell equality, the way an i64-domain engine holds it.

    Python makes ``1 == True``; ``provenance.scalar_cell`` does not -- an integer
    below the self-representing bound is its own cell and a boolean is a hashed
    handle -- so under flowlog-interp ``1 = true`` is false while here it was
    true.  One rule, two answers, no diagnostic.  This is the same predicate the
    reference evaluator already uses for a repeated variable (`evaluator._same`);
    the comparison operators now use it too, so a clause cannot mean one thing
    per backend.
    """

    if left is right:
        return True
    if (left is True or left is False) != (right is True or right is False):
        return False
    return left == right


def apply_operator(operator: str, left: object, right: object) -> object:
    """Compute one operation, here, from the operator itself."""

    try:
        if operator == "+":
            # Text absorbs: with BOTH sides strings this concatenates, which is
            # how a rule spells a tagged identity without a separate operation to
            # do it.  Numbers add.
            #
            # A mixed pair is refused rather than formatted.  `"x" + null` used
            # to produce the Python string `"xNone"` and `"x" + true` `"xTrue"`:
            # a repr of an internal value, silently, inside the one operation
            # whose purpose is to build a name -- and a name reaches emitted C.
            # Every other value-domain fault in this module raises; this one
            # invented a value instead.
            if isinstance(left, str) or isinstance(right, str):
                if not isinstance(left, str) or not isinstance(right, str):
                    text, other = (
                        (left, right) if isinstance(left, str) else (right, left)
                    )
                    raise OperatorError(
                        f"{left!r} + {right!r}: concatenation joins two strings, "
                        f"and {other!r} is "
                        + (
                            "null"
                            if other is None
                            else f"a {type(other).__name__}"
                        )
                        + f". Text {text!r} would otherwise absorb it as its "
                        "Python spelling, which is not a value this program "
                        "computed. Convert it first, or build the name from "
                        "columns that are already text"
                    )
                return f"{left}{right}"
            return left + right  # type: ignore[operator]
        if operator == "-":
            return left - right  # type: ignore[operator]
        if operator == "*":
            return left * right  # type: ignore[operator]
        if operator == "=":
            return _typed_equal(left, right)
        if operator == "!=":
            return not _typed_equal(left, right)
        if operator == "<":
            return left < right  # type: ignore[operator]
        if operator == "<=":
            return left <= right  # type: ignore[operator]
        if operator == ">":
            return left > right  # type: ignore[operator]
        if operator == ">=":
            return left >= right  # type: ignore[operator]
    except TypeError as error:
        raise OperatorError(f"{left!r} {operator} {right!r}: {error}") from error
    raise OperatorError(f"unknown operator {operator!r}")


def evaluate(term: "Term", lookup) -> object:
    """One term's value: a variable through ``lookup``, a computation computed."""

    if isinstance(term, Expression):
        return apply_operator(
            term.operator, evaluate(term.left, lookup), evaluate(term.right, lookup)
        )
    if isinstance(term, Call):
        return apply_call(
            term, tuple(evaluate(argument, lookup) for argument in term.arguments)
        )
    if isinstance(term, Variable):
        return lookup(term)
    return term


def apply_call(term: "Call", values: tuple) -> object:
    """Compute one call: the base's own definition when the name has one, else
    a builtin.  Every evaluator goes through here, so a defined function is
    computed by the same native code wherever the call is met."""

    if term.definition is not None:
        from .native import call_function

        return call_function(term.definition, values)
    return apply_function(term.function, values)


def expression_variables(term: "Term") -> "Iterator[Variable]":
    """Every variable a computed term reads, so safety can require them bound."""

    if isinstance(term, Expression):
        yield from expression_variables(term.left)
        yield from expression_variables(term.right)
    elif isinstance(term, Call):
        for argument in term.arguments:
            yield from expression_variables(argument)
    elif isinstance(term, Variable):
        yield term


def is_operator(name: str) -> bool:
    """True for an atom whose relation is a comparison rather than a relation."""

    return name in COMPARISONS


@dataclass(frozen=True)
class Expression:
    """One operation on two terms, computed when both are ground."""

    operator: str
    left: "Term"
    right: "Term"


@dataclass(frozen=True)
class Call:
    """One function applied to terms, computed when all of them are ground.

    ``definition`` is set when the name is a function the rule base itself
    defines (a ``.code rust`` block, :class:`FunctionClause`); it is resolved
    by :func:`load_program_sources` over the whole source set and carried on
    the term so that whoever evaluates it -- the reference evaluator, the
    witness re-join, the FlowLog translation -- computes the same definition
    without a registry to consult.  It is outside identity and equality: two
    calls spelling the same name are the same term, and which definition the
    name has is the program's, not the clause's.
    """

    function: str
    arguments: tuple["Term", ...]
    definition: "FunctionClause | None" = field(
        default=None, compare=False, hash=False, repr=False
    )


Term = Value | Variable | Expression | Call


@dataclass(frozen=True)
class Atom:
    relation: str
    terms: tuple[Term, ...]
    negated: bool = False
    line: int = field(default=0, compare=False)
    column: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Rule:
    head: Atom
    body: tuple[Atom, ...]
    source: str
    line: int = 0
    column: int = 0
    start: int = 0
    end: int = 0
    text: str = ""
    identifier: str = ""
    # The contiguous full-line comment block directly above the clause is its
    # doc: explanation travels with the clause but never enters its identity,
    # because identity is the token stream and comments are not tokens.
    doc: str = ""
    doc_start: int = -1  # file offset of the doc block; -1 means no doc


@dataclass(frozen=True)
class FactClause:
    atom: Atom
    source: str
    line: int
    column: int
    start: int
    end: int
    text: str
    identifier: str
    doc: str = ""
    doc_start: int = -1

    @property
    def relation(self) -> str:
        return self.atom.relation

    @property
    def terms(self) -> tuple[Term, ...]:
        return self.atom.terms

    @property
    def negated(self) -> bool:
        return self.atom.negated


Clause = FactClause | Rule


@dataclass(frozen=True)
class FunctionClause:
    """One imperative function the rule base defines, called as a computed term.

    Written in a ``.dl`` file as a ``.code rust`` ... ``.endcode`` block whose
    one ``pub fn name(a: i64, ...) -> i64|bool`` is the computed term
    ``name(...)`` every clause of the program may write where it writes
    ``uuid(...)``; private items in the same block are its helpers.  It is a
    clause of the rule base in every sense that matters: staged, tried,
    promoted, read, replayed and deleted by the same operations, addressed by
    the same kind of content identity (``fn:`` over its canonical text, so
    re-indenting it or fixing its doc keeps the id), and owned by the substep
    whose file holds it.  What it is NOT is a relation: it has no rows, it is
    never queried, and it never appears in a body as an atom.

    Arguments and results are the engine's scalar cells (``provenance``): an
    integer with magnitude below 2**61 is itself, and every other scalar --
    a string, a boolean, null, a wider integer -- arrives as an opaque handle
    in [2**62, 2**63) that means only "equal handles are equal values".  A
    result must be an integer in that range, or one of the function's own
    inputs handed back.  The same native code runs under both backends, so a
    function cannot mean one thing per engine.
    """

    name: str
    parameters: tuple[str, ...]
    returns: str  # "i64" | "bool"
    body: str  # canonical text of the block: what the identity hashes
    source: str
    line: int
    column: int
    start: int
    end: int
    text: str
    identifier: str
    doc: str = ""
    doc_start: int = -1

    @property
    def arity(self) -> int:
        return len(self.parameters)

    @property
    def signature(self) -> str:
        spelled = ", ".join(f"{name}: i64" for name in self.parameters)
        return f"{self.name}({spelled}) -> {self.returns}"


@dataclass(frozen=True)
class ReaderClause:
    """One reader the rule base defines in Python, run over the stripped binary.

    Written in a ``.dl`` file as a ``.code python`` ... ``.endcode`` block
    that declares ``RELATIONS = {relation: (column, ...), ...}`` and defines
    ``def read(image, cs)``: ``image`` is the stripped binary (its sections and
    bytes, the target's entry, a Capstone decoder) and ``cs`` the capstone
    module; ``image.row(relation, *values)`` emits one row.  Trusted code runs
    it in a sandbox once per binary (rlcrafter/reader/extension.py) and the rows
    enter the function program as initial facts beside the reader's own: the
    Capstone interface of Chang's 2026-10-07 decision ("allow llms to add
    initial fact ... as long as it is from stripped binary").  It is a clause
    of the rule base like a function: staged, tried, promoted, read, replayed
    and deleted by the same operations, identified by ``reader:`` over its
    canonical text. It owns input relations independently of every stage;
    consumers declare those relations as inputs. It is never evaluated by
    the Datalog engine.
    """

    name: str  # the first declared relation, for display
    relations: tuple[tuple[str, tuple[str, ...]], ...]
    body: str  # canonical text of the block: what the identity hashes
    source: str
    line: int
    column: int
    start: int
    end: int
    text: str
    identifier: str
    doc: str = ""
    doc_start: int = -1

    @property
    def relation_names(self) -> tuple[str, ...]:
        return tuple(name for name, _columns in self.relations)

    @property
    def signature(self) -> str:
        return "; ".join(f"{name}({', '.join(columns)})" for name, columns in self.relations)


# Every user-facing spelling of "a function the base defines" is one word so
# that a refusal, a tool result and a doc cannot name the same thing three ways.
FUNCTION_ID_PREFIX = "fn:"
READER_ID_PREFIX = "reader:"
CODE_OPEN = ".code rust"
READER_OPEN = ".code python"
CODE_CLOSE = ".endcode"


@dataclass(frozen=True)
class Program:
    facts: tuple[FactClause, ...]
    rules: tuple[Rule, ...]
    arities: Mapping[str, int]
    sources: Mapping[str, str] = field(default_factory=dict)
    revision: str = ""
    # Not part of rule identity. It selects the centralized live or frozen
    # boundary profile for a loaded rule tree.
    rule_directory: str = ""
    functions: tuple[FunctionClause, ...] = ()
    readers: tuple[ReaderClause, ...] = ()

    @property
    def clauses(self) -> tuple[Clause, ...]:
        return (*self.facts, *self.rules)

    @property
    def items(self) -> tuple["Clause | FunctionClause | ReaderClause", ...]:
        """Everything a staged operation can address by identity."""

        return (*self.facts, *self.rules, *self.functions, *self.readers)

    def clause(self, identifier: str) -> "Clause | FunctionClause | ReaderClause | None":
        return next(
            (item for item in self.items if item.identifier == identifier),
            None,
        )

    def function(self, name: str) -> FunctionClause | None:
        return next(
            (function for function in self.functions if function.name == name),
            None,
        )

    @property
    def called_functions(self) -> tuple[FunctionClause, ...]:
        """The definitions this program's clauses actually call, by identity.

        A stage carries the functions its files DEFINE (ownership); what its
        rules COMPUTE with may be defined in another stage's file, and any
        cache keyed on this program has to move when one of those bodies
        moves, so the two sets are distinguished on purpose.
        """

        found: dict[str, FunctionClause] = {}
        for clause in self.clauses:
            atoms = (
                (clause.head, *clause.body)
                if isinstance(clause, Rule)
                else (clause.atom,)
            )
            for atom in atoms:
                for term in atom.terms:
                    for call in _calls(term):
                        if call.definition is not None:
                            found.setdefault(call.definition.identifier, call.definition)
        return tuple(found[key] for key in sorted(found))


def _calls(term: "Term") -> Iterator[Call]:
    """Every call nested anywhere below one parsed term, itself included."""

    if isinstance(term, Expression):
        yield from _calls(term.left)
        yield from _calls(term.right)
    elif isinstance(term, Call):
        yield term
        for argument in term.arguments:
            yield from _calls(argument)


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    line: int
    column: int
    start: int
    end: int


_TOKEN = re.compile(
    r"(?P<space>\s+)"
    r"|(?P<comment>\#[^\n]*|//[^\n]*)"
    r"|(?P<arrow>:-)"
    r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
    r"|(?P<number>-?\d+)"
    r"|(?P<operator>!=|<=|>=|[<>=+*-])"
    r"|(?P<identifier>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<punct>[(),.])"
    r"|(?P<invalid>.)",
)


# The one retired spelling the parser still accepts, rewritten on sight.  It is
# not part of the language: no other module knows the name.
_MINT = "mint"


@dataclass(frozen=True)
class _CodeBlock:
    """One ``.code rust``/``.code python`` ... ``.endcode`` span of a source, before parsing."""

    start: int  # offset of the first character of the opening line
    end: int  # offset just past ``.endcode``
    line: int  # 1-based line of the opening marker
    body: str  # the raw text between the two marker lines
    language: str = "rust"


def _extract_code_blocks(
    text: str, source: str, line_starts: tuple[int, ...]
) -> tuple[str, list[_CodeBlock]]:
    """Cut every function block out of ``text``, blanked in place.

    The markers are the FlowLog engine's own (``.code rust``/``.endcode``), so
    a block reads the same in a rule file and in the program the translation
    hands the engine.  A marker line is exactly the marker, whitespace aside,
    and a Rust body cannot contain one, so the span is unambiguous.
    """

    blanked: list[str] = []
    blocks: list[_CodeBlock] = []
    opened: tuple[int, int, int, str] | None = None  # start offset, line, body start, language
    for number, line_start in enumerate(line_starts, 1):
        line_end = text.find("\n", line_start)
        if line_end < 0:
            line_end = len(text)
        content = text[line_start:line_end]
        newline = text[line_end : line_end + 1]
        stripped = content.strip()
        if opened is None:
            if stripped == CODE_OPEN:
                # Rust computed functions left the rule language (DESIGN 20.215); no rulebase4 operation
                # ever defined one, so nothing the log holds is refused here.
                raise RuleSyntaxError(
                    f"{source}:{number}:1: a {CODE_OPEN!r} function block is not part of the rule "
                    "language. The rule base's implementation languages are Datalog and Python: write "
                    "the computation as Datalog clauses or in a Python relation pass"
                )
            if stripped == READER_OPEN:
                opened = (line_start, number, line_end + len(newline), "python")
                blanked.append(" " * len(content) + newline)
            elif stripped.startswith(".code"):
                raise RuleSyntaxError(
                    f"{source}:{number}:1: only {READER_OPEN!r} opens a block, "
                    f"a reader block; got {stripped!r}"
                )
            elif stripped == CODE_CLOSE:
                raise RuleSyntaxError(
                    f"{source}:{number}:1: {CODE_CLOSE!r} closes no "
                    f"{READER_OPEN!r} block above it"
                )
            else:
                blanked.append(content + newline)
            continue
        blanked.append(" " * len(content) + newline)
        if stripped == CODE_CLOSE:
            start, opening_line, body_start, language = opened
            blocks.append(
                _CodeBlock(
                    start,
                    line_start + len(content.rstrip()),
                    opening_line,
                    text[body_start:line_start],
                    language,
                )
            )
            opened = None
    if opened is not None:
        marker = CODE_OPEN if opened[3] == "rust" else READER_OPEN
        raise RuleSyntaxError(
            f"{source}:{opened[1]}:1: this {marker!r} block has no "
            f"{CODE_CLOSE!r} line; the block runs to the end of the source"
        )
    return "".join(blanked), blocks


_EXPORT = re.compile(
    r"^[ \t]*pub[ \t]+fn[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*"
    r"\((?P<params>[^()]*)\)[ \t]*(?:->[ \t]*(?P<returns>[^{\n]*?))?"
    r"[ \t]*(?:\{|where\b)",
    re.MULTILINE,
)
_EXPORT_OTHER = re.compile(
    r"^[ \t]*pub(?:\([^)]*\))?[ \t]+(?:(?:async|unsafe|const|extern(?:[ \t]+\"[^\"]*\")?)"
    r"[ \t]+)+fn\b",
    re.MULTILINE,
)
_PARAMETER = re.compile(
    r"^(?:mut[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*:[ \t]*(?P<type>.+)$"
)
_FUNCTION_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_EXPORT_SHAPE = "'pub fn name(a: i64, b: i64) -> i64' (or '-> bool')"


def function_signature(body: str, where: str) -> tuple[str, tuple[str, ...], str]:
    """The one export of a function block: its name, parameters and result.

    Read from the text with the same rule the engine applies when it loads
    the block (``parsing/src/embedded.rs``): a top-level ``pub fn`` whose
    every parameter is ``i64`` and whose result is ``i64`` or ``bool`` is an
    export; anything else in the block is a private helper.  One export per
    block, because a block is one clause with one identity and one name.
    """

    if _EXPORT_OTHER.search(body):
        raise RuleSyntaxError(
            f"{where}: the exported function must be a plain 'pub fn': not "
            "async, not unsafe, not const, not extern"
        )
    exports = list(_EXPORT.finditer(body))
    if not exports:
        raise RuleSyntaxError(
            f"{where}: a function block needs exactly one {_EXPORT_SHAPE} at "
            "the top level of the block, with the body opening on the same "
            "line; helpers are private 'fn' items beside it"
        )
    if len(exports) > 1:
        names = ", ".join(match.group("name") for match in exports)
        raise RuleSyntaxError(
            f"{where}: the block holds {len(exports)} 'pub fn' items ({names}); "
            "one block defines one function, and its helpers are private 'fn' "
            "items -- stage a second block for a second function"
        )
    match = exports[0]
    name = match.group("name")
    if not _FUNCTION_NAME.match(name):
        raise RuleSyntaxError(
            f"{where}: function names are lower_snake_case ASCII, so a call "
            f"cannot be mistaken for a variable; {name!r} is not"
        )
    parameters: list[str] = []
    for piece in match.group("params").split(","):
        piece = piece.strip()
        if not piece:
            continue
        parameter = _PARAMETER.match(piece)
        if parameter is None or parameter.group("type").strip() != "i64":
            raise RuleSyntaxError(
                f"{where}: parameter {piece!r} of {name}: every parameter is "
                "'name: i64', a cell of the engine's value domain -- an "
                "integer below 2**61 in magnitude is itself, and a string, "
                "boolean, null or wider integer arrives as an opaque i64 "
                "handle that is equal to another cell exactly when the "
                "values are equal"
            )
        parameters.append(parameter.group("name"))
    returns = (match.group("returns") or "").strip()
    if returns not in ("i64", "bool"):
        raise RuleSyntaxError(
            f"{where}: {name} returns {returns or 'nothing'!r}; a function "
            "returns i64 -- an integer cell, or one of its own inputs handed "
            "back -- or bool"
        )
    return name, tuple(parameters), returns


_RELATION_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def reader_declarations(body: str, where: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """What a reader block declares: ``RELATIONS = {name: (columns...)}`` and ``def read(image, cs)``.

    Read from the Python text's syntax tree, as :func:`function_signature`
    reads a Rust block's export from its text: the declaration is part of the
    clause, not something the sandbox reports after running it.
    """

    import ast as python_ast

    try:
        tree = python_ast.parse(body)
    except SyntaxError as error:
        raise RuleSyntaxError(
            f"{where}: the reader block is not Python: {error.msg} at line "
            f"{error.lineno} of the block"
        ) from None
    relations: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    reads = [node for node in tree.body if isinstance(node, python_ast.FunctionDef) and node.name == "read"]
    for node in tree.body:
        if not isinstance(node, python_ast.Assign):
            continue
        targets = [t.id for t in node.targets if isinstance(t, python_ast.Name)]
        if "RELATIONS" not in targets:
            continue
        if not isinstance(node.value, python_ast.Dict):
            raise RuleSyntaxError(f"{where}: RELATIONS must be a dict literal {{relation: (column, ...)}}")
        declared: list[tuple[str, tuple[str, ...]]] = []
        for key, value in zip(node.value.keys, node.value.values):
            if not (isinstance(key, python_ast.Constant) and isinstance(key.value, str)):
                raise RuleSyntaxError(f"{where}: a RELATIONS key must be a relation name as a string literal")
            if not isinstance(value, (python_ast.Tuple, python_ast.List)) or not all(
                isinstance(c, python_ast.Constant) and isinstance(c.value, str) for c in value.elts
            ):
                raise RuleSyntaxError(
                    f"{where}: RELATIONS[{key.value!r}] must be a tuple or list of column names as string literals"
                )
            name = key.value
            columns = tuple(str(c.value) for c in value.elts)
            if not _RELATION_NAME.match(name):
                raise RuleSyntaxError(f"{where}: relation name {name!r} is not lower_snake_case ASCII")
            if not columns:
                raise RuleSyntaxError(f"{where}: relation {name!r} declares no column")
            if len(set(columns)) != len(columns) or not all(_RELATION_NAME.match(c) for c in columns):
                raise RuleSyntaxError(f"{where}: relation {name!r}: columns are distinct lower_snake_case names")
            if name in {n for n, _ in declared}:
                raise RuleSyntaxError(f"{where}: relation {name!r} is declared twice")
            declared.append((name, columns))
        relations = tuple(declared)
    if relations is None:
        raise RuleSyntaxError(
            f"{where}: a reader block declares RELATIONS = {{relation: (column, ...), ...}} at its top level"
        )
    if not relations:
        raise RuleSyntaxError(f"{where}: RELATIONS declares no relation")
    if len(reads) != 1:
        raise RuleSyntaxError(
            f"{where}: a reader block defines exactly one top-level 'def read(image, cs)'; found {len(reads)}"
        )
    parameters = [a.arg for a in reads[0].args.args]
    if len(parameters) != 2 or reads[0].args.vararg or reads[0].args.kwonlyargs:
        raise RuleSyntaxError(
            f"{where}: read takes exactly two parameters, (image, cs); got ({', '.join(parameters)})"
        )
    return relations


def canonical_function_body(body: str) -> str:
    """The text a function's identity hashes: trailing whitespace and the
    blank lines around the block are not part of what it computes."""

    lines = [line.rstrip() for line in body.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


class _Parser:
    def __init__(self, text: str, source: str):
        self.text = text
        self.source = source
        self.comments: list[_Token] = []
        # Where every line begins, computed once.  Resolving a token's line by
        # counting newlines from byte 0 -- and its column by scanning back to
        # byte 0 -- is O(offset) per token and so O(n^2) per file, which is
        # paid on every parse and every log replay.  A 120 KB rule file cost
        # 2.4s to parse and 2ms per clause against 0.46ms for a small one.
        self._line_starts: tuple[int, ...] = (
            0,
            *(match.end() for match in re.finditer("\n", text)),
        )
        # Function blocks are cut out before the Datalog grammar sees the
        # text: Rust is not tokenizable as Datalog (`#[inline]` is not a
        # comment, `'a'` is not a string).  The copy handed to the tokenizer
        # keeps every newline and every offset, so a clause's line numbers
        # and spans are still the file's own.
        blanked, self.blocks = _extract_code_blocks(text, source, self._line_starts)
        self.tokens = tuple(self._tokens(blanked))
        # One comment token per line at most: the pattern runs to end of line.
        self._comments_by_line = {comment.line: comment for comment in self.comments}
        self.position = 0
        self.anonymous = 0

    def _line_of(self, offset: int) -> int:
        """The 1-based line holding ``offset``."""

        return bisect_right(self._line_starts, offset)

    def _line_start(self, line: int) -> int:
        """The offset of the first character of 1-based ``line``."""

        return self._line_starts[line - 1]

    def _lost_comment_marker(self, text: str, line: int) -> str:
        """Name a doc block whose continuation lines lost their ``#``.

        A doc block marks every one of its lines, and prose written across
        several lines keeps the marker only on the first.  The parser then
        reads line 2 as Datalog and reports a column inside what the author
        believes is a comment -- which is a true sentence in the wrong
        vocabulary, and the reader acts on the clause instead of the doc.
        Measured 2026-08-27: a worker submitted a nine-line doc carrying one
        ``#``, was told ``unexpected ':'`` at the colon of an English
        sentence, went to ``read_rules`` to check its syntax, found nothing
        wrong with the clause and re-issued the identical source.

        The tell is narrow on purpose, so an ordinary syntax error in the
        clause under a doc keeps the bare message: the previous line is a
        comment, this line is not, and this line holds no ``(`` -- every
        atom spells one, so a line without one is not a clause being typed
        wrong, it is prose.
        """

        marked = {comment.line for comment in self.comments}
        if line < 2 or line - 1 not in marked:
            return ""
        start = self._line_start(line)
        end = text.find("\n", start)
        body = text[start : end if end != -1 else len(text)]
        if "(" in body or body.lstrip().startswith("#"):
            return ""
        first = line - 1
        while first - 1 in marked:
            first -= 1
        return (
            f". Line {line} carries no '#' and no atom, and the comment block"
            f" above it starts at line {first}: a doc block needs '#' on"
            f" every line, so prose continued onto the next line is read as"
            f" Datalog. If lines {line} onward were meant as doc, mark each"
            f" one"
        )

    def _tokens(self, text: str) -> Iterator[_Token]:
        for match in _TOKEN.finditer(text):
            kind = match.lastgroup
            if kind == "comment":
                offset = match.start()
                line = self._line_of(offset)
                self.comments.append(
                    _Token("comment", match.group(), line, 0, offset, match.end())
                )
                continue
            if kind == "space":
                continue
            offset = match.start()
            line = self._line_of(offset)
            # The newline that ends the previous line sits one before this
            # line's first character; on line 1 that is -1, as ``rfind`` gave.
            column = offset - (self._line_start(line) - 1)
            if kind == "invalid":
                raise RuleSyntaxError(
                    f"{self.source}:{line}:{column}: unexpected {match.group()!r}"
                    f"{self._lost_comment_marker(text, line)}"
                )
            yield _Token(
                kind or "invalid",
                match.group(),
                line,
                column,
                match.start(),
                match.end(),
            )
        yield _Token("eof", "", len(self._line_starts), 1, len(text), len(text))

    @property
    def current(self) -> _Token:
        return self.tokens[self.position]

    def _fail(self, message: str) -> RuleSyntaxError:
        token = self.current
        return RuleSyntaxError(
            f"{self.source}:{token.line}:{token.column}: {message}; got {token.text!r}"
        )

    def _accept(self, kind: str, text: str | None = None) -> _Token | None:
        token = self.current
        if token.kind != kind or (text is not None and token.text != text):
            return None
        self.position += 1
        return token

    def _expect(self, kind: str, text: str | None = None) -> _Token:
        token = self._accept(kind, text)
        if token is None:
            wanted = text if text is not None else kind
            raise self._fail(f"expected {wanted!r}")
        return token

    def parse(self) -> tuple[list[FactClause], list[Rule], list[FunctionClause], list[ReaderClause]]:
        facts, rules = self._clauses()
        functions = [self._function(block) for block in self.blocks if block.language == "rust"]
        readers = [self._reader(block) for block in self.blocks if block.language == "python"]
        return facts, rules, functions, readers

    def _reader(self, block: "_CodeBlock") -> ReaderClause:
        where = f"{self.source}:{block.line}"
        relations = reader_declarations(block.body, where)
        body = canonical_function_body(block.body)
        identifier = READER_ID_PREFIX + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]
        doc, doc_start = self._doc_above(block.line)
        return ReaderClause(
            relations[0][0],
            relations,
            body,
            self.source,
            block.line,
            1,
            block.start,
            block.end,
            self.text[block.start : block.end],
            identifier,
            doc,
            doc_start,
        )

    def _function(self, block: "_CodeBlock") -> FunctionClause:
        where = f"{self.source}:{block.line}"
        name, parameters, returns = function_signature(block.body, where)
        body = canonical_function_body(block.body)
        identifier = (
            FUNCTION_ID_PREFIX
            + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]
        )
        doc, doc_start = self._doc_above(block.line)
        return FunctionClause(
            name,
            parameters,
            returns,
            body,
            self.source,
            block.line,
            1,
            block.start,
            block.end,
            self.text[block.start : block.end],
            identifier,
            doc,
            doc_start,
        )

    def _clauses(self) -> tuple[list[FactClause], list[Rule]]:
        facts: list[FactClause] = []
        rules: list[Rule] = []
        while self.current.kind != "eof":
            first = self.current
            first_position = self.position
            head = self._atom()
            period = self._accept("punct", ".")
            if period is not None:
                if any(isinstance(term, Variable) for term in head.terms):
                    raise self._fail("facts cannot contain variables")
                text, identifier = self._clause_identity(
                    first_position, first, period
                )
                doc, doc_start = self._doc_for(first)
                facts.append(
                    FactClause(
                        head,
                        self.source,
                        first.line,
                        first.column,
                        first.start,
                        period.end,
                        text,
                        identifier,
                        doc,
                        doc_start,
                    )
                )
                continue
            self._expect("arrow")
            body = [self._body_atom()]
            while self._accept("punct", ","):
                body.append(self._body_atom())
            period = self._expect("punct", ".")
            text, identifier = self._clause_identity(
                first_position, first, period
            )
            doc, doc_start = self._doc_for(first)
            rules.append(
                Rule(
                    head,
                    tuple(body),
                    self.source,
                    first.line,
                    first.column,
                    first.start,
                    period.end,
                    text,
                    identifier,
                    doc,
                    doc_start,
                )
            )
        return facts, rules

    def _clause_identity(
        self, first_position: int, first: _Token, period: _Token
    ) -> tuple[str, str]:
        # A clause is identified by what it says, not by where it is kept, so
        # moving a clause between files never changes its identity.  File and
        # line stay on the clause as reported provenance.
        canonical = " ".join(
            token.text for token in self.tokens[first_position : self.position]
        )
        identifier = "rule:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        return self.text[first.start : period.end], identifier

    def _full_line(self, comment: _Token) -> bool:
        line_start = self._line_start(comment.line)
        return not self.text[line_start : comment.start].strip()

    def _doc_for(self, first: _Token) -> tuple[str, int]:
        return self._doc_above(first.line)

    def _doc_above(self, line: int) -> tuple[str, int]:
        """The clause's doc: full-line comments directly above it, unbroken.

        A blank line ends the block, so a file header separated from the first
        clause stays the file's and is nobody's doc.  Comments are not tokens,
        so a doc never enters clause identity: annotating a rule keeps its id.
        """
        block: list[_Token] = []
        expected = line - 1
        # Walking the whole comment list per clause is O(clauses x comments);
        # the block wanted is always the run of lines directly above, so ask
        # for those lines by number instead.
        while True:
            comment = self._comments_by_line.get(expected)
            if comment is None or not self._full_line(comment):
                break
            block.append(comment)
            expected = comment.line - 1
        if not block:
            return "", -1
        block.reverse()
        lines = []
        for comment in block:
            text = comment.text[2:] if comment.text.startswith("//") else comment.text[1:]
            lines.append(text[1:] if text.startswith(" ") else text)
        doc_start = self._line_start(block[0].line)
        return "\n".join(line.rstrip() for line in lines), doc_start

    def _body_atom(self) -> Atom:
        negated = bool(self._accept("identifier", "not"))
        if not negated and not self._starts_relation():
            # A comparison: two terms and the operator between them.  It is held
            # as an Atom whose relation is the operator, which no relation name
            # can collide with, so nothing downstream mistakes one for the other.
            start = self.current
            left = self._term()
            token = self.current
            if token.kind != "operator" or token.text not in COMPARISONS:
                raise self._fail("expected a relation atom or a comparison")
            self.position += 1
            return Atom(
                token.text,
                (left, self._term()),
                line=start.line,
                column=start.column,
            )
        start = self.current
        atom = self._atom()
        following = self.current
        if (
            not negated
            and following.kind == "operator"
            and (following.text in COMPARISONS or following.text in ARITHMETIC)
        ):
            # A call on the left of a comparison -- `is_odd(X) = true`,
            # `popcount(X) + 1 > 3` -- parses as an atom up to here because a
            # name followed by '(' is what both look like; the operator is
            # what says it was a term.  Reread it as the call it is and
            # finish the comparison.  The tokens are the same either way, so
            # no clause identity moves.
            left = self._continue_term(Call(atom.relation, atom.terms))
            token = self.current
            if token.kind != "operator" or token.text not in COMPARISONS:
                raise self._fail("expected a comparison after the computed term")
            self.position += 1
            return Atom(
                token.text,
                (left, self._term()),
                line=start.line,
                column=start.column,
            )
        if is_function(atom.relation):
            raise RuleSyntaxError(
                f"{self.source}:{start.line}:{start.column}: {atom.relation!r} is a "
                f"function, not a relation; write X = {atom.relation}(...)"
            )
        if is_aggregate(atom.relation):
            raise RuleSyntaxError(
                f"{self.source}:{start.line}:{start.column}: aggregate "
                f"{atom.relation!r} may appear only directly in a rule head"
            )
        if atom.relation == _MINT:
            return self._desugared_mint(atom, start, negated)
        return Atom(
            atom.relation,
            atom.terms,
            negated,
            line=start.line,
            column=start.column,
        )

    def _desugared_mint(self, atom: Atom, start: _Token, negated: bool) -> Atom:
        """Read the retired ``mint`` atom as the equality it always meant.

        ``mint(Kind, Origin..., Out)`` bound its last term to ``uuid`` of the
        rest.  That is an equality over a computed term, so it is one now; the
        older spelling keeps parsing because rule identity is the token stream
        and rewriting the parse tree leaves every historical rid untouched.
        """

        if negated:
            raise RuleSyntaxError(
                f"{self.source}:{start.line}:{start.column}: mint cannot be negated"
            )
        if len(atom.terms) < 3:
            raise RuleSyntaxError(
                f"{self.source}:{start.line}:{start.column}: mint needs a kind, "
                "origin values, and one output"
            )
        *inputs, output = atom.terms
        return Atom(
            "=",
            (output, Call("uuid", tuple(inputs))),
            line=start.line,
            column=start.column,
        )

    def _starts_relation(self) -> bool:
        """A relation atom is an identifier immediately followed by '('."""

        token = self.current
        if token.kind != "identifier" or token.text in ("true", "false", "null"):
            return False
        following = self.tokens[self.position + 1]
        return following.kind == "punct" and following.text == "("

    def _atom(self) -> Atom:
        token = self._expect("identifier")
        return Atom(
            token.text,
            self._arguments(),
            line=token.line,
            column=token.column,
        )

    def _arguments(self) -> tuple[Term, ...]:
        """A parenthesised term list: an atom's row, or a call's arguments."""

        self._expect("punct", "(")
        terms: list[Term] = []
        if not self._accept("punct", ")"):
            terms.append(self._term())
            while self._accept("punct", ","):
                terms.append(self._term())
            self._expect("punct", ")")
        return tuple(terms)

    def _term(self) -> Term:
        return self._continue_term(self._factor())

    def _continue_term(self, left: Term) -> Term:
        """Finish a term whose first primary is already in hand."""

        while True:
            token = self.current
            if token.kind != "operator" or token.text != "*":
                break
            self.position += 1
            left = Expression("*", left, self._primary())
        while True:
            token = self.current
            if token.kind != "operator" or token.text not in ("+", "-"):
                return left
            self.position += 1
            left = Expression(token.text, left, self._factor())

    def _factor(self) -> Term:
        left = self._primary()
        while True:
            token = self.current
            if token.kind != "operator" or token.text != "*":
                return left
            self.position += 1
            left = Expression("*", left, self._primary())

    def _primary(self) -> Term:
        if self._accept("punct", "("):
            inner = self._term()
            self._expect("punct", ")")
            return inner
        token = self.current
        self.position += 1
        if token.kind == "string":
            value = ast.literal_eval(token.text)
            if not isinstance(value, str):
                raise self._fail("only string literals are supported")
            return value
        if token.kind == "number":
            return int(token.text)
        if token.kind == "identifier":
            following = self.tokens[self.position]
            if following.kind == "punct" and following.text == "(":
                # An identifier applied to arguments is a function call: the only
                # place a name is followed by '(' inside a term.  Which names
                # ARE functions is settled once the whole source set is parsed
                # -- load_program_sources binds the base's own definitions,
                # assembly refuses what is left unbound -- because a clause
                # staged on its own may call a function another file defines.
                return Call(token.text, self._arguments())
            if token.text == "true":
                return True
            if token.text == "false":
                return False
            if token.text == "null":
                return None
            if token.text == "_":
                self.anonymous += 1
                return Variable(f"__anonymous_{self.anonymous}", anonymous=True)
            if token.text[0].isupper() or token.text[0] == "_":
                return Variable(token.text)
            return token.text
        self.position -= 1
        raise self._fail("expected a variable or literal")


# Nothing here is a declared vocabulary: an operator and a function name are
# syntax the parser knows.  Both are excluded from relation accounting.
def _is_operation(name: str) -> bool:
    return is_operator(name) or is_function(name) or is_aggregate(name)


def _aggregate_calls(term: Term) -> Iterator[Call]:
    """Yield every aggregate nested anywhere below one parsed term."""

    if isinstance(term, Expression):
        yield from _aggregate_calls(term.left)
        yield from _aggregate_calls(term.right)
    elif isinstance(term, Call):
        if is_aggregate(term.function):
            yield term
        for argument in term.arguments:
            yield from _aggregate_calls(argument)


def head_aggregate(rule: Rule) -> tuple[int, Call] | None:
    """Return the rule's one direct head aggregate, after syntax validation."""

    for position, term in enumerate(rule.head.terms):
        if isinstance(term, Call) and is_aggregate(term.function):
            return position, term
    return None


def program_has_aggregation(program: Program) -> bool:
    return any(head_aggregate(rule) is not None for rule in program.rules)


def _validate_aggregate_syntax(rule: Rule) -> None:
    direct: list[tuple[int, Call]] = []
    for position, term in enumerate(rule.head.terms):
        nested = tuple(_aggregate_calls(term))
        if not nested:
            continue
        if not (
            isinstance(term, Call)
            and is_aggregate(term.function)
            and nested == (term,)
        ):
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: an aggregate may appear "
                "only directly in a rule head"
            )
        direct.append((position, term))
    for atom in rule.body:
        if any(next(_aggregate_calls(term), None) is not None for term in atom.terms):
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: an aggregate may not "
                "appear in a rule body"
            )
    if len(direct) > 1:
        raise RuleSyntaxError(
            f"{rule.source}:{rule.line}:{rule.column}: a rule head may contain at "
            "most one aggregate"
        )
    if direct:
        _position, call = direct[0]
        if len(call.arguments) != 1 or not isinstance(call.arguments[0], Variable):
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: {call.function} needs "
                "one plain variable"
            )
        if call.arguments[0].anonymous:
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: {call.function} cannot "
                "aggregate an anonymous variable"
            )


def _interface_sources(rule_directory: str | Path | None) -> dict[str, str]:
    """Trusted declarative data that executable rule commits are based on.

    Each interface contributes its CONTRACT -- the routing the engine
    consumes, canonically spelled by :func:`rlcrafter.steps.interface_contract` --
    and not its bytes.  The prose a step or frontend file carries for the
    model is outside the revision on purpose: it changes nothing about the
    programs a staged rule builds, so it must not refuse the log.  (Bytes
    were hashed until 2026-09-03; the docstring on ``interface_contract``
    records what that cost.)
    """

    if rule_directory is None:
        return {}
    return {
        f"@interface/{interface.name}": interface_contract(interface)
        for interface in interface_paths_for(rule_directory)
    }


def _revision(
    sources: Mapping[str, str], *, rule_directory: str | Path | None = None
) -> str:
    digest = hashlib.sha256()
    from ..rulebase.policy import identity
    revision_sources = {**sources, **_interface_sources(rule_directory)}
    if identity() != 'legacy':
        revision_sources['@pipeline-policy'] = identity()
    for name, text in sorted(revision_sources.items()):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(text.encode("utf-8"))
        digest.update(b"\0")
    return "rules:" + digest.hexdigest()[:24]


@lru_cache(maxsize=get_limit("pipeline.rule_parse_cache_files"))
def parse_program_source(name: str, text: str):
    """Immutable, unresolved clauses from one exact source, safe to reuse.

    Function binding, cross-file arities and validation remain whole-program
    operations. Never cache a resolved clause under only its source text.
    """
    budget.check()
    result = tuple(tuple(items) for items in _Parser(text, name).parse())
    budget.check()
    return result


def load_program_sources(
    sources: Mapping[str, str], *, rule_directory: str | Path | None = None
) -> Program:
    """Parse a named set of Datalog sources without imposing a relation catalogue."""
    facts: list[FactClause] = []
    rules: list[Rule] = []
    functions: list[FunctionClause] = []
    readers: list[ReaderClause] = []
    normalized = {str(name): str(text) for name, text in sources.items()}
    for name in sorted(normalized):
        budget.check()
        if interface_step(name) is not None:
            continue
        parsed_facts, parsed_rules, parsed_functions, parsed_readers = parse_program_source(name, normalized[name])
        facts.extend(parsed_facts)
        rules.extend(parsed_rules)
        functions.extend(parsed_functions)
        readers.extend(parsed_readers)

    arities: dict[str, int] = {}
    atoms = [fact.atom for fact in facts]
    for rule in rules:
        atoms.append(rule.head)
        atoms.extend(rule.body)
    for atom in atoms:
        if _is_operation(atom.relation):
            continue
        previous = arities.setdefault(atom.relation, len(atom.terms))
        if previous != len(atom.terms):
            raise RuleSyntaxError(
                f"relation {atom.relation!r} is used with arities "
                f"{previous} and {len(atom.terms)}"
            )
    # Identity is content, so a repeated clause is a duplicate, not a second rule.
    seen: dict[str, str] = {}
    for clause in (*facts, *rules, *functions, *readers):
        if clause.identifier in seen:
            raise RuleSyntaxError(
                f"{clause.source}: duplicate clause already defined in "
                f"{seen[clause.identifier]}: {' '.join(clause.text.split())[:80]}"
            )
        seen[clause.identifier] = clause.source
    for fact in facts:
        if any(next(_aggregate_calls(term), None) is not None for term in fact.terms):
            raise RuleSyntaxError(
                f"{fact.source}:{fact.line}:{fact.column}: aggregates may appear "
                "only in rule heads"
            )
        if _is_operation(fact.relation):
            raise RuleSyntaxError(
                f"{fact.relation!r} is an operation, not a relation, so it cannot "
                "be a fact"
            )
    for rule in rules:
        if _is_operation(rule.head.relation):
            raise RuleSyntaxError(
                f"{rule.head.relation!r} is an operation, not a relation, so it "
                "cannot be a rule head"
            )
        _validate_aggregate_syntax(rule)
        _validate_rule_safety(rule)

    # The base's own functions: bound onto every call that names one, here,
    # over the whole source set, so a call in one file reaches a definition
    # in another.  A call naming nothing defined stays unbound -- a clause
    # parsed on its own (an edit being staged) may call what the base
    # defines -- and assembly, which every staging, trial and replay runs,
    # refuses what is still unbound there.
    heads = {rule.head.relation for rule in rules} | {fact.relation for fact in facts}
    defined = _function_table(functions, heads)
    if defined:
        for clause in (*facts, *rules):
            for atom in _clause_atoms(clause):
                definition = defined.get(atom.relation)
                if definition is not None:
                    raise RuleSyntaxError(
                        f"{clause.source}:{atom.line}:{atom.column}: "
                        f"{atom.relation!r} is a function the base defines "
                        f"({definition.signature}), not a relation, so it has "
                        f"no rows to match; write Result = {atom.relation}(...) "
                        "as a body comparison and use Result where the row "
                        "was expected"
                    )
        facts = [_resolve_fact(fact, defined) for fact in facts]
        rules = [_resolve_rule(rule, defined) for rule in rules]
    declared_twice = {}
    for reader in readers:
        for relation in reader.relation_names:
            if relation in declared_twice:
                raise RuleSyntaxError(
                    f"{reader.source}:{reader.line}: reader relation {relation!r} is already declared by "
                    f"the reader block at {declared_twice[relation]}; one block declares a relation"
                )
            declared_twice[relation] = f"{reader.source}:{reader.line}"
    return Program(
        tuple(facts),
        tuple(rules),
        arities,
        normalized,
        _revision(normalized, rule_directory=rule_directory),
        str(Path(rule_directory).resolve()) if rule_directory is not None else "",
        tuple(functions),
        tuple(readers),
    )


# Names a defined function may not take: the language's own, and the prefix
# the FlowLog translation spells its generated Rust under.
_RESERVED_CALLEES = frozenset({*FUNCTIONS, *AGGREGATES, "not", "true", "false", "null", _MINT})


def _function_table(
    functions: Sequence[FunctionClause], heads: set[str]
) -> dict[str, FunctionClause]:
    table: dict[str, FunctionClause] = {}
    for function in functions:
        where = f"{function.source}:{function.line}"
        if function.name in _RESERVED_CALLEES:
            raise RuleSyntaxError(
                f"{where}: {function.name!r} is the rule language's own name "
                "and cannot be redefined; name the function something else"
            )
        if function.name.startswith(("ink", "llvm_", "lift_")):
            raise RuleSyntaxError(
                f"{where}: function names beginning with 'ink' are reserved "
                "for the code the engine translation generates, and 'llvm_' "
                "and 'lift_' name the frontend's evidence relations"
            )
        if function.name in heads:
            raise RuleSyntaxError(
                f"{where}: {function.name!r} is also a relation this base "
                "derives; a function and a relation cannot share a name, "
                "because an atom and a call are told apart by the name alone"
            )
        previous = table.get(function.name)
        if previous is not None:
            raise RuleSyntaxError(
                f"{where}: function {function.name!r} is already defined at "
                f"{previous.source}:{previous.line} ({previous.identifier}); "
                "edit that one, or give this one another name"
            )
        table[function.name] = function
    return table


def _clause_atoms(clause: "Clause") -> tuple[Atom, ...]:
    return (clause.head, *clause.body) if isinstance(clause, Rule) else (clause.atom,)


def _resolve_term(term: Term, defined: Mapping[str, FunctionClause], where: str) -> Term:
    if isinstance(term, Expression):
        return Expression(
            term.operator,
            _resolve_term(term.left, defined, where),
            _resolve_term(term.right, defined, where),
        )
    if isinstance(term, Call):
        arguments = tuple(
            _resolve_term(argument, defined, where) for argument in term.arguments
        )
        definition = (
            None
            if is_function(term.function) or is_aggregate(term.function)
            else defined.get(term.function)
        )
        if definition is not None and len(arguments) != definition.arity:
            raise RuleSyntaxError(
                f"{where}: {definition.name} takes {definition.arity} "
                f"argument(s) -- {definition.signature} -- and this call "
                f"passes {len(arguments)}"
            )
        return Call(term.function, arguments, definition)
    return term


def _resolve_atom(atom: Atom, defined: Mapping[str, FunctionClause], where: str) -> Atom:
    return Atom(
        atom.relation,
        tuple(_resolve_term(term, defined, where) for term in atom.terms),
        atom.negated,
        line=atom.line,
        column=atom.column,
    )


def _resolve_rule(rule: Rule, defined: Mapping[str, FunctionClause]) -> Rule:
    where = f"{rule.source}:{rule.line}:{rule.column}"
    return replace(
        rule,
        head=_resolve_atom(rule.head, defined, where),
        body=tuple(_resolve_atom(atom, defined, where) for atom in rule.body),
    )


def _resolve_fact(fact: FactClause, defined: Mapping[str, FunctionClause]) -> FactClause:
    where = f"{fact.source}:{fact.line}:{fact.column}"
    return replace(fact, atom=_resolve_atom(fact.atom, defined, where))


def _check_calls(program: Program) -> None:
    """Every call names a builtin or a function the base defines.

    Refused at assembly rather than at parse because a clause parsed alone --
    an edit being validated -- legitimately calls what another file defines;
    assembly is where the whole tree is in hand, and it is the one check
    staging, trials and replay all run.  Every caller is named, so deleting
    a function that is still called is refused with its consumers listed.
    """

    unresolved: dict[str, list[str]] = {}
    for clause in program.clauses:
        for atom in _clause_atoms(clause):
            for term in atom.terms:
                for call in _calls(term):
                    if (
                        call.definition is None
                        and not is_function(call.function)
                        and not is_aggregate(call.function)
                    ):
                        unresolved.setdefault(call.function, []).append(
                            f"{clause.source}:{clause.line} ({clause.identifier})"
                        )
    if not unresolved:
        return
    name, callers = sorted(unresolved.items())[0]
    defined = ", ".join(function.signature for function in program.functions)
    listed = ", ".join(callers[:4]) + (
        f" and {len(callers) - 4} more" if len(callers) > 4 else ""
    )
    raise RuleSyntaxError(
        f"unknown function {name!r}, called by {listed}. The rule language's "
        f"functions are {', '.join(FUNCTIONS)} and the aggregates "
        f"{', '.join(AGGREGATES)}; the base defines "
        f"{defined or 'no function of its own'}. A computation the rule language "
        "does not have is written as Datalog clauses or in a Python relation pass"
    )


def _unbound_names(term: Term, bound: set[str]) -> list[str]:
    """Every variable this term reads that nothing has bound yet, in order."""

    names: list[str] = []
    for variable in expression_variables(term):
        name = "_" if variable.anonymous else variable.name
        if (variable.anonymous or variable.name not in bound) and name not in names:
            names.append(name)
    return names


def _unbound_refusal(names: list[str]) -> str:
    """Name the variables, and say what would bind them.

    Measured on the 2026-08-23 pool: 90 safety refusals named no variable at all
    -- "computed term has an unbound variable", "unsafe head variable in
    'next_edge'" -- while the names were sitting in ``expression_variables(term)``
    at the raise site and were discarded.  A refusal that does not name the thing
    it refuses is a refusal the model has to bisect a clause to act on.
    """

    named = ", ".join(repr(name) for name in names)
    word = "variable" if len(names) == 1 else "variables"
    detail = f"unbound {word} {named}"
    if "_" in names:
        # '_' is not a name that could be bound elsewhere, so "bind it first" is
        # advice that cannot be followed; say what it actually is.
        detail += (
            "; '_' matches anything and binds nothing, so it cannot be read back"
        )
    else:
        subject = "it" if len(names) == 1 else "them"
        detail += f"; bind {subject} in a positive body atom before this term"
    return detail


def _validate_rule_safety(rule: Rule) -> None:
    bound: set[str] = set()

    def shown(term: Term) -> str:
        # A bare variable is already the name the refusal is about; echoing it
        # as "the term" too reads as two facts and is one.
        return "" if isinstance(term, Variable) else f" {spell_term(term)!r}"

    def require(term: Term, label: str) -> None:
        names = _unbound_names(term, bound)
        if names:
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: {label}"
                f"{shown(term)} has {_unbound_refusal(names)}"
            )

    def bind(term: Term) -> None:
        # A computed term reads; only a bare variable is bound by a match.
        if isinstance(term, Variable) and not term.anonymous:
            bound.add(term.name)
        elif isinstance(term, (Expression, Call)):
            require(term, "computed term")

    for atom in rule.body:
        if is_operator(atom.relation):
            left, right = atom.terms
            if atom.relation == "=":
                unbound = [
                    term
                    for term in (left, right)
                    if isinstance(term, Variable)
                    and (term.anonymous or term.name not in bound)
                ]
                if len(unbound) > 1:
                    named = " and ".join(
                        repr(spell_term(term)) for term in unbound
                    )
                    raise RuleSyntaxError(
                        f"{rule.source}:{rule.line}:{rule.column}: '=' cannot bind "
                        f"two unknowns: {named} are both unbound here, so one of "
                        "them has to come from a positive body atom first"
                    )
                if unbound:
                    other = right if unbound[0] is left else left
                    require(other, "'=' value")
                    bind(unbound[0])
                    continue
            require(left, f"{atom.relation!r} left side")
            require(right, f"{atom.relation!r} right side")
            continue
        if atom.negated:
            for term in atom.terms:
                require(term, f"negated relation {atom.relation!r}")
        else:
            for term in atom.terms:
                bind(term)

    for position, term in enumerate(rule.head.terms):
        names = _unbound_names(term, bound)
        if names:
            raise RuleSyntaxError(
                f"{rule.source}:{rule.line}:{rule.column}: unsafe head variable in "
                f"{rule.head.relation!r}: argument {position}{shown(term)} has "
                f"{_unbound_refusal(names)}"
            )


def load_program(directory: str | Path) -> Program:
    """Load every ``.dl`` file, accepting the live pipeline's empty shipped base."""
    root = Path(directory)
    is_directory = root.is_dir()
    paths = sorted((*root.rglob("*.dl"), *(root / "interfaces").glob("*.yaml"))) if is_directory else [root]
    if any(not path.is_file() for path in paths):
        raise RuleSyntaxError(f"no Datalog files found at {root}")
    if is_directory:
        sources = {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in paths
        }
    else:
        sources = {root.name: root.read_text(encoding="utf-8")}
    return load_program_sources(sources, rule_directory=root if is_directory else None)


@dataclass(frozen=True)
class Stage:
    """One pipeline stage: a substep, or the uncontracted base, as its own program.

    ``program`` is the stage's clauses alone — its rules and facts, their sources,
    and the arities they mention — so a stage evaluates as a self-contained Datalog
    program.  ``after`` names the stages that produce its declared inputs; it is
    the schedule.  ``visible`` names every relation the stage may observe from its
    scheduled snapshot: its own and its declared inputs, runtime evidence included.
    Private controls are absent from that snapshot and enter only through the
    substep's run handle.  Beyond ``visible`` a stage is handed nothing, so the
    declared boundary holds dynamically, not just under the assembly-time checks.
    """

    name: str
    substep: Substep | None
    program: Program
    after: tuple[str, ...]
    visible: tuple[str, ...]
    # Physical evaluation groups retain their already-validated logical stages.
    # Empty for a single stage; never exposed as a new learner-owned substep.
    members: tuple[Stage, ...] = ()


def stage_name(source: str, substeps: Iterable[Substep | str]) -> str:
    """Resolve a clause's source to its stage against the declared substep set.

    No substep ships, so there is no default set to fall back on: the caller
    names the program's own declared set (``substeps_for``).  ``<name>.90_llm.dl``
    resolves to ``name`` whether or not ``name`` is declared, so a clause filed
    under a substep that does not exist -- or no longer does -- is refused by
    name in :func:`assemble_pipeline` instead of falling silently into the
    base stage (``rlcrafter.steps.filed_stage``).
    """

    return filed_stage(
        source,
        {step if isinstance(step, str) else step.name for step in substeps},
    )


class _Filing:
    """:func:`stage_name` for one substep set, each source resolved once.

    An assembly asked for the stage of every clause's source once per stage:
    618,700 questions for 55 stages and 10,993 clauses at sequence 15745, each
    building the set of declared names again (DESIGN 20.222). The answer depends
    on the source and the declared names alone.
    """

    def __init__(self, substeps: Iterable[Substep | str]):
        self._declared = frozenset(step if isinstance(step, str) else step.name for step in substeps)
        self._stages: dict[str, str] = {}

    def __call__(self, source: str) -> str:
        try:
            return self._stages[source]
        except KeyError:
            name = self._stages[source] = filed_stage(source, self._declared)
            return name


def _stage_label(name: str) -> str:
    return f"substep {name!r}" if name else "the base stage"


_TYPED_SUFFIX = "__t"


def declared_relation(name: str) -> str:
    """The interface name a typed relation routes as.

    A merged base keeps two row shapes of one declared relation apart by
    naming each after its argument types -- ``defines__t3f2a1b4c`` is
    ``defines`` with one particular shape (``condor/heldout/merge_typed.py``;
    Chang, 2026-09-17: same name and same argument types is one relation,
    anything else is two) -- while the stage boundary is declared in terms of
    the plain name.  Routing, ownership, vocabulary and the schedule compare
    this spelling; arity and evaluation keep the full name, so the shapes
    never mix.  A name without the suffix is its own declared name.
    """

    head, sep, tail = name.rpartition(_TYPED_SUFFIX)
    if sep and head and len(tail) == 8 and all(c in "0123456789abcdef" for c in tail):
        return head
    # The other spelling: one WHOLE base's private copy of every relation it
    # derives, ``ns<8 hex>__<name>``, so several bases' rule sets can live in
    # one program without sharing a single derived relation.
    if name.startswith("ns") and "__" in name:
        tag, _, rest = name.partition("__")
        body = tag[2:]
        if rest and len(body) == 8 and all(c in "0123456789abcdef" for c in body):
            return rest
    return name


def _stage_program(
    program: Program, name: str, substeps: tuple[Substep, ...], filed: _Filing | None = None
) -> Program:
    """The stage's clauses as their own program.

    The revision stays the whole program's: one string identifies the rule state
    of a run, and attribution names the producing file and line regardless.
    """
    stage_name = filed or _Filing(substeps)
    facts = tuple(
        fact for fact in program.facts if stage_name(fact.source) == name
    )
    rules = tuple(
        rule for rule in program.rules if stage_name(rule.source) == name
    )
    sources = {
        source: text
        for source, text in program.sources.items()
        if interface_step(source) is not None or stage_name(source) == name
    }
    mentioned = {fact.relation for fact in facts}
    for rule in rules:
        mentioned.add(rule.head.relation)
        mentioned.update(
            atom.relation
            for atom in rule.body
            if not _is_operation(atom.relation)
        )
    arities = {
        relation: arity
        for relation, arity in program.arities.items()
        if relation in mentioned
    }
    return Program(
        facts,
        rules,
        arities,
        sources,
        program.revision,
        program.rule_directory,
        tuple(
            function
            for function in program.functions
            if stage_name(function.source) == name
        ),
        (),  # Readers belong to the program's input loading, not a relation stage.
    )


# The assembled pipeline of each version of the rule base (DESIGN 20.59). The
# reading tools assembled the learner's base again on every call -- query_facts to
# say which stage declares a relation, read_rules, read_guidance, the claim and
# staging checks -- and on the 48-function campaign's base of 18,329 operations
# (12,432 rules, 43 stages) one assembly took 6.5 s, inside the gate that admits
# one lane's native work at a time (Chang, 2026-10-23: "cache the rebuilt
# pipeline for each version of the rule base").
_ASSEMBLED: OrderedDict[tuple, tuple[Program, tuple["Stage", ...]]] = OrderedDict()
_ASSEMBLED_LOCK = threading.Lock()
_ASSEMBLING: dict[tuple, threading.Event] = {}


def _assembly_key(program: Program) -> tuple | None:
    """The version a program's pipeline is kept under, or None for one kept under none.

    The revision digests the program's sources and the shipped interfaces; a
    stage's program keeps its whole program's revision over fewer sources and
    clauses, so the counts are part of the key and a hit still compares sources.
    """
    if not program.revision or not program.sources:
        return None
    return (program.revision, str(program.rule_directory or STEP_DIRECTORY),
            len(program.sources), len(program.rules), len(program.facts),
            len(program.functions), len(program.readers))


def assemble_pipeline(
    program: Program, substeps: tuple[Substep, ...] | None = None
) -> tuple[Stage, ...]:
    """Split a program into per-stage programs and check every substep boundary.

    The base stage is the top-level ``.dl`` files; it is uncontracted, reads only
    runtime evidence, and so depends on nothing.  Substeps follow in dependency
    order inferred from their declarations — a substep whose input another stage
    derives runs after its producer, and the returned order breaks ties lexically —
    so declaring the interface is also declaring the schedule.
    Checked here, so a program that assembles is a program whose staging is sound:
    a relation is produced in exactly one stage, a substep reads only its declared
    inputs beyond its own relations, private run-control and projection relations
    are derived nowhere, no substep reads what another keeps internal, and the
    input dependencies form no cycle.  A declared output nothing derives is not an
    error but an empty relation — vocabulary with an owner, waiting for a clause —
    and its absence surfaces where a trusted consumer needs it, the printer's
    completeness check above all.
    A relation no stage produces is runtime evidence (LLVM, ELF, oracle) and stays
    undeclared here, like its arity.

    A program's own substep set (``substeps`` None) assembles once per version of
    the rule base and the same immutable stages serve every later call with that
    version, whichever lane's program object asks (DESIGN 20.59); the most recently
    used ``pipeline.assembled_pipelines`` versions are kept. A refusal is not kept.
    """
    key = _assembly_key(program) if substeps is None else None
    if key is None:
        return _assemble_pipeline(program, substeps)
    while True:
        with _ASSEMBLED_LOCK:
            kept = _ASSEMBLED.get(key)
            if kept is not None and (kept[0] is program or kept[0].sources == program.sources):
                _ASSEMBLED.move_to_end(key)
                return kept[1]
            pending = _ASSEMBLING.get(key)
            if pending is None:
                pending = _ASSEMBLING[key] = threading.Event()
                break
        # Coalesce a cold version without serializing different versions.
        # A failed owner wakes waiters too; refusals are never retained.
        budget.check()
        pending.wait(.1)
    try:
        stages = _assemble_pipeline(program, None)
        with _ASSEMBLED_LOCK:
            _ASSEMBLED[key] = (program, stages)
            _ASSEMBLED.move_to_end(key)
            while len(_ASSEMBLED) > max(0, int(get_limit("pipeline.assembled_pipelines"))):
                _ASSEMBLED.popitem(last=False)
        return stages
    finally:
        with _ASSEMBLED_LOCK:
            _ASSEMBLING.pop(key, None)
            pending.set()


def _assemble_pipeline(
    program: Program, substeps: tuple[Substep, ...] | None
) -> tuple[Stage, ...]:
    """:func:`assemble_pipeline`, assembled now."""
    steps = (
        substeps_for(program.rule_directory or STEP_DIRECTORY, sources=program.sources)
        if substeps is None
        else tuple(substeps)
    )
    by_name: dict[str, Substep] = {}
    for step in steps:
        if step.name in by_name:
            raise SubstepError(f"duplicate substep {step.name!r}")
        by_name[step.name] = step

    check_reader_ownership(program, steps)

    filed = _Filing(steps)
    stage_rules: dict[str, list[Rule]] = {}
    stage_heads: dict[str, set[str]] = {}
    stage_reads: dict[str, set[str]] = {}
    for rule in program.rules:
        name = filed(rule.source)
        stage_rules.setdefault(name, []).append(rule)
        stage_heads.setdefault(name, set()).add(rule.head.relation)
        stage_reads.setdefault(name, set()).update(
            atom.relation
            for atom in rule.body
            if not _is_operation(atom.relation)
        )
    for fact in program.facts:
        name = filed(fact.source)
        stage_rules.setdefault(name, [])
        stage_heads.setdefault(name, set()).add(fact.relation)
    for function in program.functions:
        # A function is owned by the stage whose file defines it and is
        # callable from every stage: it is vocabulary, not a relation, so no
        # boundary declares it and no stage keeps it internal.
        stage_rules.setdefault(filed(function.source), [])
    _check_calls(program)

    unknown = sorted(name for name in stage_rules if name and name not in by_name)
    if unknown:
        raise SubstepError(
            "rule sources name undeclared substeps: " + ", ".join(unknown)
            + "; a clause files under a substep the program declares "
            "(add_step), and the declared stages are "
            + (", ".join(sorted(by_name)) or "none yet")
        )

    # Authorship: which clauses may state a row rather than derive one.  A ground
    # fact is a conclusion — it holds by assertion, so its provenance names no
    # evidence and nothing links it to the program it is about.  That is right for
    # language data, which each substep declares as vocabulary,
    # and wrong for anything describing the input: there, stating the row moves the
    # inference out of the pipeline, so attribution stops at the assertion instead
    # of reaching the facts that justify it, and the row means nothing on the next
    # program.  The reason is expressible — it is what the body of a rule says — so
    # the boundary asks for the rule.  The base stage declares no vocabulary and so
    # may state nothing, which is also what keeps a rule from asserting the
    # frontend's own evidence.
    for fact in program.facts:
        name = filed(fact.source)
        step = by_name.get(name)
        allowed = set(step.vocabulary) if step is not None else set()
        if declared_relation(fact.relation) in allowed:
            continue
        declared = ", ".join(sorted(allowed)) if allowed else "no relations"
        raise SubstepError(
            f"{_stage_label(name)} states {fact.text.strip()} as a fact, but "
            f"declares {declared} as vocabulary; a row about the program being "
            f"decompiled must be derived from that program's evidence, so give "
            f"{fact.relation!r} a rule whose body says why it holds"
        )

    # Every declared substep is a stage whether or not any clause exists yet:
    # from zero, the pipeline is the declared vocabulary waiting for rules, and
    # a clause-less stage is where read_rules serves the goal's YAML guidance
    # and interface, and where an added clause will land.
    present = sorted(by_name)
    base = [""] if "" in stage_rules else []

    derived: dict[str, str] = {}
    for name in (*base, *present):
        for relation in sorted(stage_heads.get(name, ())):
            owner = derived.setdefault(relation, name)
            if owner != name:
                raise SubstepError(
                    f"relation {relation!r} is derived in both {_stage_label(owner)} "
                    f"and {_stage_label(name)}; one stage owns each relation"
                )
    for name in present:
        for relation in sorted(by_name[name].publishes):
            owner = derived.setdefault(relation, name)
            if owner != name or relation in stage_heads.get(name, ()):
                raise SubstepError(
                    f"substep {name!r} declares {relation!r} as a trusted "
                    "publication, but a rule stage also derives it"
                )

    for name in present:
        step = by_name[name]
        if step.control == "optimization":
            from ..rulebase.rust_optimization import schemas as rust_schemas
            available = rust_schemas()
            for relation, schema_name in {**step.spec['inputs'], **step.spec['outputs']}.items():
                if schema_name not in available:
                    continue  # a relation of the program, read with its own columns
                expected = len(available[schema_name])
                actual = program.arities.get(relation, expected)
                if actual != expected:
                    raise SubstepError(f"reconstruction step {name!r}: {relation} has arity {actual}, schema {schema_name} requires {expected}")
        if step.control in ("optimization", "imperative") and (
            stage_heads.get(name) or stage_reads.get(name)
            or any(filed(c.source) == name for c in program.functions)
        ):
            kind = "reconstruction step" if step.control == "optimization" else "imperative pass"
            raise SubstepError(f"{kind} {name!r} cannot also contain Datalog or computed functions")
        heads = stage_heads.get(name, set())
        inputs = set(step.inputs)
        controls = set(step.controls)
        confused = sorted(head for head in heads if declared_relation(head) in inputs)
        if confused:
            raise SubstepError(
                f"substep {name!r} derives its own declared inputs: "
                + ", ".join(confused)
            )
        forged_controls = sorted(
            controls & {declared_relation(relation) for relation in derived}
        )
        if forged_controls:
            raise SubstepError(
                f"substep {name!r} declares controls that rules derive: "
                + ", ".join(forged_controls)
            )
        undeclared = sorted(
            relation
            for relation in stage_reads.get(name, set())
            if relation not in heads
            and relation not in controls
            and declared_relation(relation) not in inputs
        )
        if undeclared:
            raise SubstepError(
                f"substep {name!r} reads undeclared relations: "
                + ", ".join(undeclared)
            )
        # A declared output is vocabulary with an owner, not a promise assembly
        # enforces: the substep owns the relation — an added clause has a stage
        # to land in and a trusted consumer has an owner to attribute — but no
        # clause has to derive it, and until one does the relation simply has no
        # rows.  Absent rows mean absent; the consumer's behaviour without them
        # is that consumer's to define, and the printer's completeness check is
        # where an absence a real input needed becomes an explicit failure.  A
        # derivedness check here would promise nothing anyway — a clause can
        # exist and never fire — while refusing the growth state, where declared
        # outputs are exactly the vocabulary rules do not derive yet.

    # The base stage runs first, so it can read only its own relations and runtime
    # evidence; everything a substep derives is later by construction.
    for relation in sorted(stage_reads.get("", set())):
        owner = derived.get(relation)
        if owner:
            raise SubstepError(
                f"the base stage reads {relation!r} before "
                f"{_stage_label(owner)} derives it"
            )

    # Declared inputs are the schedule: a stage waits on every stage that derives
    # one of its inputs — the uncontracted base included, without an export check.
    after: dict[str, set[str]] = {name: set() for name in (*base, *present)}
    for name in present:
        wanted = set(by_name[name].inputs)
        for relation, owner in sorted(derived.items()):
            declared = declared_relation(relation)
            if declared not in wanted or owner == name:
                continue
            if owner and declared not in by_name[owner].outputs:
                raise SubstepError(
                    f"substep {name!r} reads {relation!r}, which "
                    f"{_stage_label(owner)} keeps internal"
                )
            after[name].add(owner)

    # The returned order is one valid schedule — producers before consumers, ties
    # lexical — kept deterministic for presentation; the base stage has no inputs
    # and sorts first.
    optimizers = {s.name: s for s in steps if s.control == "optimization"}
    for optimizer in optimizers.values():
        # A reconstruction step is registered here for its interface and identity and executed after
        # emission by Decompiler: after every relation stage, and after the step whose tables it reads
        # (one chain, steps._step_faults). Its tables are not Datalog inputs or output facts.
        after[optimizer.name].update(s.name for s in steps if s.name not in optimizers)
        after[optimizer.name].update(other.name for other in optimizers.values()
                                     if other.name != optimizer.name and set(other.outputs) & set(optimizer.inputs))
        source_tables = set(optimizer.outputs) | {'rust_source', 'optimization_note'}
        if source_tables & set(derived):
            raise SubstepError("a reconstruction step's tables cannot be derived by Datalog")
        for consumer in steps:
            if consumer.name not in optimizers and set(consumer.inputs) & source_tables:
                raise SubstepError(f"a reconstruction step's tables are available after emission, not to {consumer.name!r}")
        if any(set(reads) & source_tables for reads in stage_reads.values()):
            raise SubstepError("a reconstruction step's tables cannot be read by Datalog")
    consumers: dict[str, list[str]] = {name: [] for name in present}
    blocking: dict[str, int] = {name: 0 for name in present}
    for name in present:
        for owner in after[name]:
            if owner:
                consumers[owner].append(name)
                blocking[name] += 1

    order = list(base)
    ready = sorted(name for name in present if not blocking[name])
    while ready:
        name = ready.pop(0)
        order.append(name)
        released = []
        for consumer in consumers[name]:
            blocking[consumer] -= 1
            if not blocking[consumer]:
                released.append(consumer)
        ready = sorted((*ready, *released))
    stuck = sorted(name for name in present if blocking[name])
    if stuck:
        raise SubstepError(
            "substep inputs form a dependency cycle: " + ", ".join(stuck)
        )

    stages = []
    for name in order:
        step = by_name.get(name)
        visible = set(stage_heads.get(name, ())) | stage_reads.get(name, set())
        if step is not None:
            # Controls enter only through this substep's run handle.  Do not copy
            # ambient rows of the same name into its scheduled snapshot.
            visible.difference_update(step.controls)
            visible.update(step.inputs)
        stages.append(
            Stage(
                name,
                step,
                _stage_program(program, name, steps, filed),
                tuple(sorted(after[name])),
                tuple(sorted(visible)),
            )
        )
    return tuple(stages)


def _forget_handles() -> bool:
    """Whether a reset releases the backend's handle table.

    OFF unless ``RLCRAFTER_ENGINE_FORGET_HANDLES=1``.  A reset does mean the program
    is over, but a cell picks its code up from the live tree the moment it
    starts, so a default change here reaches running work without being
    asked; the held-out launcher turns it on once it is measured.
    """

    return (os.environ.get("RLCRAFTER_ENGINE_FORGET_HANDLES") or "").strip() in {"1", "true", "yes", "on"}


def _row_key_type(value: Value) -> str:
    return (
        "null"
        if value is None
        else "bool"
        if isinstance(value, bool)
        else "int"
        if isinstance(value, int)
        else "string"
    )


_ROW_KEY_TYPES = {type(None): "null", bool: "bool", int: "int", str: "string"}


class KnowledgeBase:
    """Dynamic relations plus out-of-band, schema-free fact provenance."""

    def __init__(
        self,
        arities: Mapping[str, int] = (),
        *,
        max_facts: int = get_limit("pipeline.max_facts"),
        max_derivations: int = get_limit("pipeline.max_derivations"),
    ):
        if type(max_facts) is not int or max_facts < 0:
            raise ValueError("max_facts must be nonnegative (0 means no cardinality ceiling)")
        if max_derivations < 1:
            raise ValueError("max_derivations must be positive")
        self._arities = dict(arities)
        self._relations: dict[
            str, dict[tuple[tuple[str, Value], ...], FactRef]
        ] = {
            name: {} for name in arities
        }
        self._facts: dict[str, FactRef] = {}
        self._derivations: dict[str, list[Derivation]] = defaultdict(list)
        self._omitted_derivations: dict[str, int] = defaultdict(int)
        # Witnesses whose parents have not been checked yet.  Checked at the end
        # of the landing call rather than as each row arrives, because a batch
        # may land a child before its parent and both are in the same call.
        self._cited_parents: list[tuple[str, Derivation]] = []
        # Rows landed with ON_REQUEST carry no derivation here.  Each such
        # relation keeps the ordered clauses (and their program revision) that
        # derive it, so a reader asking for one row's witness searches only
        # that row, in the rule and row order the eager re-join used (DESIGN
        # 2.11).  Answers are kept; the row indexes behind them are transient.
        self._witness_rules: dict[str, tuple["Rule", ...]] = {}
        self._witness_revisions: dict[str, str] = {}
        self._requested: dict[str, tuple[Derivation, ...]] = {}
        self._witness_index: tuple[int, object] | None = None
        self._aggregate_witnesses: dict[tuple[str, int], dict] = {}
        self.max_facts = max_facts
        self.max_derivations = max_derivations
        self.fact_count = 0

    def __getstate__(self) -> dict[str, object]:
        # Indexes hold locks and are rebuilt from the rows on the next request.
        state = dict(self.__dict__)
        state["_witness_index"] = None
        state["_aggregate_witnesses"] = {}
        return state

    def __setstate__(self, state: dict[str, object]) -> None:
        self.__dict__.update(state)
        for name, default in (("_witness_rules", {}), ("_witness_revisions", {}),
                              ("_requested", {}), ("_aggregate_witnesses", {})):
            self.__dict__.setdefault(name, default)
        self.__dict__.setdefault("_witness_index", None)

    def register_witnesses(self, rules: Iterable["Rule"], revision: str) -> None:
        """Name the clauses that derive this base's on-request Datalog rows.

        Called for every evaluated Datalog stage, in its program's clause
        order.  A relation has one producing stage, so a later registration of
        the same relation is the same stage's later turn.  Explicit derivations
        (reader, control, projection, oracle) are unaffected: they are stored
        per row and always answer first.
        """

        by_head: dict[str, list[Rule]] = {}
        for rule in rules:
            by_head.setdefault(rule.head.relation, []).append(rule)
        for relation, ordered in by_head.items():
            self._witness_rules[relation] = tuple(ordered)
            self._witness_revisions[relation] = revision

    def add(
        self,
        relation: str,
        *values: Value,
        provenance: Derivation | None = None,
    ) -> bool:
        landed = self._add_values(
            relation,
            tuple(values),
            provenance or Derivation("external", detail="added by the engine API"),
        )
        self._check_cited_parents()
        return landed

    def add_many(
        self, facts, *, revision=None, check_deadline=None, identifiers=None,
    ) -> int:
        """Build independent relation maps concurrently, then publish and validate.

        Small batches and updates to existing relations retain the serial path.
        Workers never mutate shared knowledge. Parent validation runs after all
        relation maps have landed, so cross-relation proofs remain intact.
        Cyclic collection pauses meanwhile: landing builds millions of acyclic
        objects, and each collection the free-threaded runtime started walked
        the whole heap (3-4 per o1/dd landing, about 9 s of 52, 2026-10-15).
        """
        from ..pipeline.parallel import gc_paused

        with gc_paused():
            return self._add_many(facts, revision=revision, check_deadline=check_deadline,
                                  identifiers=identifiers)

    def _add_many(self, facts, *, revision, check_deadline, identifiers) -> int:
        from itertools import chain, islice
        from ..pipeline.parallel import ordered_map, width

        if width() < 2:
            return self._add_many_serial(facts, revision=revision,
                check_deadline=check_deadline, identifiers=identifiers)
        iterator = iter(facts)
        prefix = list(islice(iterator, 4096))
        if len(prefix) < 4096:
            return self._add_many_serial(prefix, revision=revision,
                check_deadline=check_deadline, identifiers=identifiers)
        checkpoint = check_deadline or budget.check
        given = iter(identifiers) if identifiers is not None else None
        groups = {}
        # Per relation, where each run of one provenance object starts: chunk
        # workers then touch a provenance shared by millions of rows once per
        # run, never per row (free-threaded reference counts would contend).
        runs: dict[str, list[tuple[int, object]]] = {}
        for relation, values, provenance in budget.checked(
            chain(prefix, iterator), check_deadline=checkpoint
        ):
            group = groups.get(relation)
            if group is None:
                group = groups[relation] = ([], [])
                runs[relation] = []
            rows, ids = group
            relation_runs = runs[relation]
            if not relation_runs or relation_runs[-1][1] is not provenance:
                relation_runs.append((len(rows), provenance))
            rows.append((relation, values, provenance))
            if given is not None:
                identifier = next(given, None)
                if identifier is None:
                    raise EngineError("the precomputed fact identities are fewer than the facts they name")
                ids.append(identifier)
        if given is not None and next(given, None) is not None:
            raise EngineError("the precomputed fact identities outnumber the facts they name")

        # A fresh relation lands as one shard per chunk of rows, built
        # concurrently and folded together in order: one large relation (a
        # whole ELF's operands, a stage's main head) no longer lands on one
        # thread.  A relation that already holds rows keeps the serial path.
        existing = {relation for relation in groups if self._relations.get(relation)}
        chunk = self._LANDING_CHUNK
        units = []
        for relation, (rows, _ids) in groups.items():
            if relation in existing or len(rows) <= chunk:
                units.append((relation, 0, len(rows)))
            else:
                units.extend((relation, start, min(start + chunk, len(rows)))
                             for start in range(0, len(rows), chunk))

        def build(unit):
            relation, start, end = unit
            if relation in existing:
                return unit, None
            rows, ids = groups[relation]
            arity = self._arities.get(relation, len(rows[0][1]))
            shard = KnowledgeBase({relation: arity}, max_facts=self.max_facts,
                                  max_derivations=self.max_derivations)
            shard._land_fresh(relation, rows, ids if given is not None else None, runs[relation],
                              start, end, revision, checkpoint)
            return unit, shard

        added = 0
        assembling: dict[str, KnowledgeBase] = {}
        whole: set[str] = set()  # relations re-landed in one pass
        for (relation, _start, end), shard in ordered_map(build, units):
            checkpoint()
            rows, ids = groups[relation]
            if shard is None:
                added += self._add_many_serial(rows, revision=revision,
                    check_deadline=checkpoint, identifiers=ids if given is not None else None,
                    validate_parents=False)
                continue
            held = assembling.get(relation)
            if held is None:
                assembling[relation] = shard
            elif relation not in whole and not held._absorb(shard, relation):
                # A row repeated across chunks: one serial pass over the
                # relation, so its witnesses dedup and count exactly as before.
                held = KnowledgeBase({relation: held._arities[relation]}, max_facts=self.max_facts,
                                     max_derivations=self.max_derivations)
                held._add_many_serial(rows, revision=revision, check_deadline=checkpoint,
                                      identifiers=ids if given is not None else None,
                                      validate_parents=False)
                assembling[relation] = held
                whole.add(relation)
            if end < len(rows):
                continue  # this relation's later chunks follow, in order
            shard = assembling.pop(relation)
            whole.discard(relation)
            if self.max_facts and self.fact_count + shard.fact_count > self.max_facts:
                raise EngineError(f"knowledge limit of {self.max_facts} facts exceeded")
            for identifier in self._facts.keys() & shard._facts.keys():
                if self._facts[identifier] != shard._facts[identifier]:
                    raise EngineError(f"fact identity collision for {identifier}")
            self._arities[relation] = shard._arities[relation]
            self._relations[relation] = shard._relations[relation]
            self._facts.update(shard._facts)
            self._derivations.update(shard._derivations)
            self._omitted_derivations.update(shard._omitted_derivations)
            self._cited_parents.extend(shard._cited_parents)
            self.fact_count += shard.fact_count
            added += shard.fact_count
            # Release consumed row lists while subsequent shards are built.
            groups[relation][0].clear()
            groups[relation][1].clear()
        checkpoint()
        self._check_cited_parents()
        return added

    # Rows per concurrently built chunk of one fresh relation (add_many).
    _LANDING_CHUNK = 65_536

    def _land_fresh(self, relation, rows, identifiers, runs, start, end, revision, check_deadline) -> None:
        """Land ``rows[start:end]`` of one relation into this empty shard.

        The same rows, references, witnesses and refusals as
        ``_add_many_serial(..., validate_parents=False)``, in a loop meant for a
        worker thread: each row's values are read by index, and each run of one
        provenance object (``runs``: where each run starts) is revised and
        touched once, not per row.
        """

        arity = self._arities[relation]
        table = self._relations.setdefault(relation, {})
        facts, derivations, cited = self._facts, self._derivations, self._cited_parents
        key_of, limit = self._row_key, self.max_facts
        added = 0
        for number, (first, provenance) in enumerate(runs):
            last = runs[number + 1][0] if number + 1 < len(runs) else len(rows)
            low, high = max(first, start), min(last, end)
            if low >= high:
                continue
            derivation = provenance or Derivation("external", detail="added by the engine API")
            if (revision is not None and derivation is not ON_REQUEST
                    and derivation.revision != revision):
                derivation = self._revised(derivation, revision)
            record = derivation is not ON_REQUEST
            cites = record and bool(derivation.parents)
            for index in range(low, high):
                if not index & 4095:
                    check_deadline()
                values = rows[index][1]
                if type(values) is not tuple:
                    values = tuple(values)
                if len(values) != arity:
                    raise EngineError(
                        f"relation {relation!r} has inferred arity {arity}, not {len(values)}")
                key = key_of(values)
                try:
                    reference = table.get(key)
                except TypeError as error:
                    raise EngineError(f"facts must contain hashable scalar values: {values!r}") from error
                if reference is None:
                    if limit and self.fact_count + added >= limit:
                        raise EngineError(f"knowledge limit of {limit} facts exceeded")
                    identifier = (identifiers[index] if identifiers is not None
                                  else fact_id(relation, values))
                    reference = FactRef(identifier, relation, values)
                    previous = facts.setdefault(identifier, reference)
                    if previous is not reference and previous != reference:
                        raise EngineError(f"fact identity collision for {identifier}")
                    table[key] = reference
                    added += 1
                    if record:
                        derivations[identifier] = [derivation]
                        if cites:
                            cited.append((identifier, derivation))
                elif record:
                    self._record_derivation(reference.identifier, derivation)
        self.fact_count += added

    def _absorb(self, other: "KnowledgeBase", relation: str) -> bool:
        """Fold the next chunk of the same fresh relation into this shard, in order.

        True when done: rows and fact references stay in first-arrival order,
        exactly what one serial landing builds.  False, with nothing changed,
        when the chunk repeats a row this shard holds; the caller then lands
        the relation in one pass, so witness dedup and bounds stay exact.
        """

        rows, more = self._relations[relation], other._relations[relation]
        if more.keys() & rows.keys():
            return False
        for identifier in self._facts.keys() & other._facts.keys():
            if self._facts[identifier] != other._facts[identifier]:
                raise EngineError(f"fact identity collision for {identifier}")
        rows.update(more)
        self._facts.update(other._facts)
        self._derivations.update(other._derivations)
        for identifier, count in other._omitted_derivations.items():
            self._omitted_derivations[identifier] += count
        self._cited_parents.extend(other._cited_parents)
        self.fact_count += other.fact_count
        return True

    def fact_ids(self, relations: Iterable[str]) -> set[str]:
        """The landed identities of every row of the named relations, without rehashing."""

        found: set[str] = set()
        for relation in relations:
            found.update(reference.identifier
                         for reference in self._relations.get(relation, {}).values())
        return found

    def _add_many_serial(
        self,
        facts: Iterable[
            tuple[str, tuple[Value, ...], Derivation | None]
        ],
        *,
        revision: str | None = None,
        check_deadline=None,
        identifiers: Iterable[str] | None = None,
        validate_parents: bool = True,
    ) -> int:
        """Land a fact stream without rebuilding duplicate row identities.

        ``revision`` replaces the provenance revision only for derivations that
        survive the existing bounded-witness policy.  This matters for frontend
        imports: one LLVM module can offer the same row hundreds of thousands of
        times, while the knowledge base retains one row and at most a handful of
        distinct witnesses.  The return value is the number of newly added rows.

        A stream's rows usually share a handful of provenances (a whole ELF's
        22 M reader rows share one), so each distinct provenance is revised once,
        not once per row.  ``identifiers``, when given, is each fact's stable
        identity in the same order (``fact_id(relation, values)``), computed once
        for an input evaluated again and again (a whole ELF, DESIGN.md 21): the
        knowledge base takes it instead of hashing every row anew.
        """

        check_deadline = check_deadline or budget.check
        added = 0
        revised: dict[Derivation, Derivation] = {}
        # Rows of one stream usually repeat one provenance object: reuse its
        # revised form by identity instead of hashing the witness every row.
        last, last_stamped = None, None
        given = iter(identifiers) if identifiers is not None else None
        for index, (relation, values, provenance) in enumerate(facts, 1):
            if check_deadline is not None and index % 4_096 == 0:
                check_deadline()
            derivation = provenance or Derivation("external", detail="added by the engine API")
            if (revision is not None and derivation is not ON_REQUEST
                    and derivation.revision != revision):
                if derivation is last:
                    stamped = last_stamped
                else:
                    try:
                        stamped = revised.get(derivation)
                        if stamped is None:
                            stamped = revised[derivation] = self._revised(derivation, revision)
                    except TypeError:  # an unhashable witness is revised on its own
                        stamped = self._revised(derivation, revision)
                    last, last_stamped = derivation, stamped
                derivation = stamped
            identifier = None
            if given is not None:
                identifier = next(given, None)
                if identifier is None:
                    raise EngineError("the precomputed fact identities are fewer than the facts they name")
            if self._add_values(relation, tuple(values), derivation, identifier=identifier):
                added += 1
        if given is not None and next(given, None) is not None:
            raise EngineError("the precomputed fact identities outnumber the facts they name")
        if check_deadline is not None:
            check_deadline()
        if validate_parents:
            self._check_cited_parents()
        return added

    @staticmethod
    def _revised(derivation: Derivation, revision: str) -> Derivation:
        # The direct constructor is the same immutable value as
        # dataclasses.replace, without its per-row reflection overhead.
        return Derivation(
            derivation.kind,
            derivation.source,
            derivation.line,
            derivation.column,
            derivation.rule_id,
            derivation.parents,
            derivation.detail,
            revision,
        )

    @staticmethod
    def _row_key(values: tuple[Value, ...]) -> tuple[tuple[str, Value], ...]:
        # Exact scalar types by table, anything else by the type tests below;
        # a list comprehension, because this runs once per landed row.
        return tuple([
            (_ROW_KEY_TYPES.get(type(value)) or _row_key_type(value), value)
            for value in values
        ])

    def _add_values(
        self,
        relation: str,
        values: tuple[Value, ...],
        provenance: Derivation | None,
        *,
        revision: str | None = None,
        identifier: str | None = None,
    ) -> bool:
        arity = self._arities.setdefault(relation, len(values))
        if arity != len(values):
            raise EngineError(
                f"relation {relation!r} has inferred arity {arity}, not {len(values)}"
            )
        try:
            hash(values)
        except TypeError as error:
            raise EngineError(f"facts must contain hashable scalar values: {values!r}") from error
        rows = self._relations.setdefault(relation, {})
        row_key = self._row_key(values)
        reference = rows.get(row_key)
        exists = reference is not None
        if not exists and self.max_facts and self.fact_count >= self.max_facts:
            raise EngineError(f"knowledge limit of {self.max_facts} facts exceeded")

        if reference is None:
            if identifier is None:
                identifier = fact_id(relation, values)
            reference = FactRef(identifier, relation, values)
            previous = self._facts.setdefault(identifier, reference)
            if previous is not reference and previous != reference:
                raise EngineError(f"fact identity collision for {identifier}")
        else:
            identifier = reference.identifier
        if provenance is not None and provenance is not ON_REQUEST:
            self._record_derivation(identifier, provenance, revision=revision)

        if exists:
            return False
        rows[row_key] = reference
        self.fact_count += 1
        return True

    def _record_derivation(
        self,
        identifier: str,
        derivation: Derivation,
        *,
        revision: str | None = None,
    ) -> None:
        if revision is not None and derivation.revision != revision:
            # The direct constructor is the same immutable value as
            # dataclasses.replace, without its per-row reflection overhead.
            derivation = Derivation(
                derivation.kind,
                derivation.source,
                derivation.line,
                derivation.column,
                derivation.rule_id,
                derivation.parents,
                derivation.detail,
                revision,
            )
        rows = self._derivations[identifier]
        if derivation in rows:
            return
        if len(rows) >= self.max_derivations:
            self._omitted_derivations[identifier] += 1
            return
        rows.append(derivation)
        if derivation.parents:
            self._cited_parents.append((identifier, derivation))

    def _check_cited_parents(self) -> None:
        """Every parent a landed witness names must be a row this base holds.

        ``StageView.add`` and ``StageView.publish`` check this; the datalog
        landing path did not, so a witness could cite a fact id for a row the
        backend had in its fixpoint and never landed here.  Nothing failed at the
        time -- :meth:`trace` returned ``{"missing": True}`` for that id much
        later, to whoever happened to walk that far -- which makes the provenance
        chain silently incomplete exactly where it is being relied on.  Refused
        at land time instead, naming the row, the witness and the rule.
        """

        pending, self._cited_parents = self._cited_parents, []
        # Rows published together usually cite one shared parents tuple (an
        # imperative pass cites its whole input for every output row: M x N
        # checks, 25 s on o1/dd, 2026-10-15).  The facts only grow inside this
        # loop, so each distinct tuple object is checked once.
        checked: set[int] = set()
        for identifier, derivation in pending:
            parents = derivation.parents
            if id(parents) in checked:
                continue
            for parent in parents:
                if parent in self._facts:
                    continue
                child = self._facts.get(identifier)
                subject = (
                    f"{child.relation}{child.values!r}"
                    if child is not None
                    else identifier
                )
                where = (
                    f"{derivation.source}:{derivation.line}"
                    if derivation.source
                    else derivation.kind
                )
                raise EngineError(
                    f"the witness for {subject} names parent fact {parent} that "
                    f"this knowledge base does not hold, so the row cannot be "
                    f"traced back to the evidence it claims ({where}"
                    + (f", rule {derivation.rule_id}" if derivation.rule_id else "")
                    + ")"
                )
            checked.add(id(parents))

    def rows(self, relation: str) -> tuple[tuple[Value, ...], ...]:
        return tuple(
            reference.values
            for reference in budget.checked(self._relations.get(relation, {}).values())
        )

    def relations(self) -> tuple[tuple[str, int, int], ...]:
        return tuple(
            (name, self._arities[name], len(self._relations.get(name, ())))
            for name in sorted(self._arities)
        )

    def uuid_origin(self, value: object) -> tuple[str, tuple] | None:
        """The typed origin behind one minted node id, or ``None``.

        A method as well as a module function because a caller holding a
        knowledge base is exactly the caller looking at a node id in a row: it
        should not have to know that the reverse map lives beside the ``uuid``
        function.  It is the same map either way -- see :func:`uuid_origin` --
        so there is no per-base state to fall out of step.
        """

        return uuid_origin(value)

    def reference(self, identifier: str) -> FactRef | None:
        return self._facts.get(identifier)

    def references(self) -> tuple[FactRef, ...]:
        """Every fact in the base, in the order it landed."""
        return tuple(self._facts.values())

    def identifier(self, relation: str, values: tuple[Value, ...]) -> str | None:
        identifier = fact_id(relation, values)
        return identifier if identifier in self._facts else None

    def derivations(self, identifier: str) -> tuple[Derivation, ...]:
        """A fact's witnesses: its stored derivations, else its on-request one."""

        stored = self._derivations.get(identifier)
        if stored:
            return tuple(stored)
        return self._witness_on_request(identifier)

    def _witness_on_request(self, identifier: str) -> tuple[Derivation, ...]:
        found = self._requested.get(identifier)
        if found is not None:
            return found
        reference = self._facts.get(identifier)
        if reference is None:
            return ()
        rules = self._witness_rules.get(reference.relation)
        if not rules:
            return ()
        from .incremental import witness_on_request

        witness = witness_on_request(
            self,
            reference.relation,
            reference.values,
            rules,
            self._witness_revisions.get(reference.relation, ""),
        )
        found = (witness,)
        self._requested[identifier] = found
        return found

    def witness_data(self) -> object:
        """Shared row tables and lazy indexes for on-request witness searches.

        Rebuilt when the base has grown since they were made, so a witness is
        always searched over the rows the base holds now.
        """

        held = self._witness_index
        if held is None or held[0] != self.fact_count:
            from .incremental import _WitnessData

            held = self._witness_index = (self.fact_count, _WitnessData(self.rows, None))
            self._aggregate_witnesses = {}
        return held[1]

    def aggregate_witnesses(self, rule: "Rule", compute) -> dict:
        """One aggregate clause's group witnesses over the current rows, computed once."""

        self.witness_data()  # drops stale groups when the base has grown
        key = (rule.identifier, self.fact_count)
        groups = self._aggregate_witnesses.get(key)
        if groups is None:
            groups = self._aggregate_witnesses[key] = compute()
        return groups

    def trace(
        self,
        identifier: str,
        *,
        max_depth: int = get_limit("feedback.trace_depth"),
        max_derivations: int = get_limit("feedback.trace_derivations"),
    ) -> dict[str, object]:
        if identifier not in self._facts:
            raise EngineError(f"unknown fact id {identifier!r}")
        if max_depth < 0:
            raise EngineError("max_depth must be non-negative")
        if not 1 <= max_derivations <= self.max_derivations:
            raise EngineError(
                f"max_derivations must be between 1 and {self.max_derivations}"
            )

        nodes = 0

        def visit(current: str, depth: int, path: frozenset[str]) -> dict[str, object]:
            nonlocal nodes
            if nodes >= 1_000:
                return {
                    "fact_id": current,
                    "truncated": True,
                    "reason": "trace node limit reached",
                }
            nodes += 1
            reference = self._facts.get(current)
            if reference is None:
                return {"fact_id": current, "missing": True}
            result = reference.snapshot()
            if current in path:
                result["cycle"] = True
                return result
            if depth == 0:
                result["truncated"] = True
                return result
            witnesses = []
            available = self.derivations(current)
            for derivation in available[:max_derivations]:
                item = derivation.snapshot()
                if derivation.parents:
                    parents = derivation.parents[:64]
                    item["parents"] = list(parents)
                    item["inputs"] = [
                        visit(parent, depth - 1, path | {current})
                        for parent in parents
                    ]
                    if len(derivation.parents) > len(parents):
                        item["omitted_inputs"] = len(derivation.parents) - len(parents)
                witnesses.append(item)
            result["derivations"] = witnesses
            omitted = self._omitted_derivations.get(current, 0)
            visible_omitted = max(0, len(available) - max_derivations)
            if omitted or visible_omitted:
                result["omitted_derivations"] = omitted + visible_omitted
            return result

        return visit(identifier, max_depth, frozenset())

    def snapshot(self) -> dict[str, object]:
        return {
            "relations": {
                name: {
                    "arity": self._arities[name],
                    "rows": [list(row) for row in self.rows(name)],
                    "fact_ids": [fact_id(name, row) for row in self.rows(name)],
                }
                for name in sorted(self._arities)
            },
            "provenance": {
                identifier: {
                    **reference.snapshot(),
                    "derivations": [
                        derivation.snapshot()
                        for derivation in self.derivations(identifier)
                    ],
                    "omitted_derivations": self._omitted_derivations.get(identifier, 0),
                }
                for identifier, reference in sorted(self._facts.items())
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.snapshot(), indent=2, sort_keys=True) + "\n"


class Engine:
    """Own the editable rule program, its scheduled pipeline, and its knowledge."""

    def __init__(
        self,
        rules: str | Path | None = None,
        *,
        backend: "BackendFactory | None" = None,
        max_facts: int = get_limit("pipeline.max_facts"),
        max_derivations: int = get_limit("pipeline.max_derivations"),
        program: Program | None = None,
        evaluation_mode: str | None = None,
    ):
        self.evaluation_mode = (
            evaluation_mode or os.environ.get("RLCRAFTER_DATALOG_PLAN", "combined")
        )
        if self.evaluation_mode not in {"combined", "staged", "partitioned"}:
            raise EngineError(
                "Datalog evaluation plan must be 'combined', 'partitioned' or 'staged', got "
                f"{self.evaluation_mode!r}"
            )
        self.rule_directory = (
            Path(rules)
            if rules is not None
            else Path(program.rule_directory)
            if program is not None and program.rule_directory
            else STEP_DIRECTORY
        )
        self.program = program or load_program(self.rule_directory)
        self.max_facts = max_facts
        self.max_derivations = max_derivations
        if backend is None:
            from .evaluator import Evaluator

            backend = Evaluator
        self.backend = backend
        self.knowledge = KnowledgeBase(
            self.program.arities,
            max_facts=max_facts,
            max_derivations=max_derivations,
        )
        self._load_rule_facts()

    @property
    def program(self) -> Program:
        return self._program

    @program.setter
    def program(self, program: Program) -> None:
        # The pipeline and the stage runtimes derive from the program; swapping
        # one without the others would evaluate stale rules, so they move as one.
        try:
            own_directory = Path(program.rule_directory or STEP_DIRECTORY)
            if self.rule_directory == own_directory:
                pipeline = assemble_pipeline(program)
                # Assembly already parsed and validated these interfaces.
                # Rebuilding them here cost each concurrent evaluator over a
                # minute before it processed its function (DESIGN 20.80).
                substeps = tuple(stage.substep for stage in pipeline if stage.substep is not None)
            else:
                substeps = substeps_for(self.rule_directory, sources=program.sources)
                pipeline = assemble_pipeline(program, substeps)
        except SubstepError as error:
            raise EngineError(str(error)) from error
        self._program = program
        self._substeps = substeps
        self.pipeline = pipeline
        self._runtimes = None

    def _load_rule_facts(self) -> None:
        for fact in self.program.facts:
            self.knowledge.add(
                fact.relation,
                *fact.terms,  # type: ignore[arg-type]
                provenance=Derivation(
                    "rule_fact",
                    source=fact.source,
                    line=fact.line,
                    column=fact.column,
                    rule_id=fact.identifier,
                    detail=fact.text,
                    revision=self.program.revision,
                ),
            )

    def reset(self) -> None:
        self.knowledge = KnowledgeBase(
            self.program.arities,
            max_facts=self.max_facts,
            max_derivations=self.max_derivations,
        )
        self._runtimes = None
        # The backend remembers every string handle it issued so it can decode
        # results; across ONE program that is what makes decoding possible,
        # and across thousands in one process it is the whole draw's
        # identifiers held forever (a held-out cell grew ~66 MB per function
        # finished, 2026-09-16).  A program that is over has been decoded
        # into Python already, so its handles are re-encodable content.
        if _forget_handles():
            forget = getattr(self.backend, "forget_handles", None)
            if callable(forget):
                try:
                    forget()
                except Exception:  # noqa: BLE001 - never fail a run on housekeeping
                    pass
        self._load_rule_facts()

    def add(self, relation: str, *values: Value) -> bool:
        return self.knowledge.add(relation, *values)

    def rows(self, relation: str) -> tuple[tuple[Value, ...], ...]:
        return self.knowledge.rows(relation)

    def evaluate(self, *, through: str | None = None, capture_diagnostics: bool = False) -> int:
        """Evaluate the validated pipeline, combining ordinary Datalog stages.

        Stage runtimes persist between calls until :meth:`reset`, so evaluating
        again after asserting more facts lands only the rows newly derived.
        Nothing is cached across resets or engines: reuse is the FlowLog
        engine's own cache (DESIGN 2.11). ``staged`` retains the reference
        execution plan.
        """
        from .scheduler import build_runtimes, combine_stages, run_pipeline

        if self._runtimes is None:
            pipeline = self.pipeline
            if through is not None:
                by_name = {stage.name: stage for stage in pipeline}
                if through not in by_name:
                    raise EngineError(f'unknown pipeline stage {through!r}')
                selected = by_name[through]
                if selected.substep is not None and selected.substep.control == 'optimization':
                    raise EngineError('a reconstruction step runs after emission; inspect it through its saved inputs '
                                      '(read_optimization_inputs, replay_optimization_input)')
                needed = set()
                def include(name):
                    if name in needed:
                        return
                    needed.add(name)
                    for parent in by_name[name].after:
                        if parent in by_name:
                            include(parent)
                include(through)
                pipeline = tuple(stage for stage in pipeline if stage.name in needed)
            self._evaluation_target = through
            self._evaluation_capture = capture_diagnostics
            self._runtimes = build_runtimes(
                (combine_stages(pipeline, split_recovery=self.evaluation_mode == 'partitioned')
                 if self.evaluation_mode in ('combined', 'partitioned') else pipeline),
                backend=self.backend,
            )
            for runtime in self._runtimes:
                runtime.capture_diagnostics = capture_diagnostics
        elif self._evaluation_target != through or self._evaluation_capture != capture_diagnostics:
            raise EngineError('reset the engine before changing the evaluated stage scope or diagnostic capture')
        scope = getattr(self.backend, "evaluation_scope", None)
        evaluation = scope() if callable(scope) else nullcontext()
        with evaluation:
            return run_pipeline(self._runtimes, self.knowledge)

    def cost_report(self, top: int = 8) -> dict[str, object]:
        """Where the last evaluation's time and rows went, stage by stage.

        The measurement existed and nothing read it: ``Evaluator.counters()``
        has returned per-rule derived/proposed/seconds since it was written and
        had zero callers in ``rlcrafter/``.  A rule that proposed 2.16M rows to derive
        1,001 -- 16 of one stage's 18 seconds -- was invisible from every tool,
        so a dead rule and a working one read identically.  See
        :func:`rlcrafter.engine.scheduler.pipeline_cost_report` for the shape and the
        units.

        Empty before the first :meth:`evaluate`, and after :meth:`reset`, which
        drops the runtimes that hold the counters.
        """

        from .scheduler import pipeline_cost_report

        return {
            **pipeline_cost_report(self._runtimes or (), top=top),
            "evaluation_mode": self.evaluation_mode,
        }

    def stage_warnings(self) -> tuple[str, ...]:
        """Non-blocking diagnostics of the last evaluation, in stage order (DESIGN 20.24)."""

        return tuple(message for runtime in (self._runtimes or ()) for message in runtime.warnings)

    def derived_by_rule(self) -> Mapping[str, int]:
        """Rows each clause derives, keyed by its rule identifier (DESIGN 2.11).

        Across every stage of the last evaluation.  Clause identity is a content
        hash and a duplicate clause is refused program-wide, so one identifier
        names one clause and the stages cannot collide here.
        """

        from .scheduler import pipeline_derived_by_rule

        return pipeline_derived_by_rule(self._runtimes or ())


__all__ = [
    "AGGREGATES",
    "Atom",
    "CODE_CLOSE",
    "CODE_OPEN",
    "Clause",
    "Engine",
    "EngineError",
    "FUNCTION_ID_PREFIX",
    "FactClause",
    "FunctionClause",
    "KnowledgeBase",
    "Program",
    "Rule",
    "RuleSyntaxError",
    "Stage",
    "apply_call",
    "assemble_pipeline",
    "canonical_function_body",
    "function_signature",
    "head_aggregate",
    "load_program",
    "load_program_sources",
    "origin_notes",
    "program_has_aggregation",
    "spell_term",
    "spell_uuid",
    "uuid_origin",
    "with_origin",
]
