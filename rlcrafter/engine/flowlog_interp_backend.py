"""FlowLog-interpreter evaluation for one Ink stage.

This backend runs a stage's Datalog on the FlowLog interpreter at
``rlcrafter/backend/flowlog-interp`` — a general-purpose, collaborator-owned engine
whose value domain is a single ``i64`` column type.  Everything Ink-specific
therefore lives HERE, in the translation, and never in the engine:

- Ink's schema-free scalars (str | bignum int | bool | null) cross the boundary
  as i64 *cells* under the encoding specified beside
  :func:`rlcrafter.engine.provenance.scalar_cell`: integers with magnitude below 2**61
  are their own cell, everything else is interned to a content-stable handle in
  [2**62, 2**63).  Decoding a result cell is a dictionary lookup for the handle
  range and the identity everywhere else.
- ``uuid`` and arithmetic are compiled to ``@call`` externs inside a generated
  ``.code rust`` block.  The Rust twin of :func:`provenance.structure_id`
  hashes the same bytes over the same cells, so the engine and this process
  mint identical identities — including for nested mints, whose cell is the
  minted id itself.
- Constants in head position become a join against a one-row auxiliary
  relation, computed terms inside atoms become equality filters, computed terms
  inside negated atoms become an auxiliary relation that is then negated, and
  an aggregate rule that needs any call is split into a compute rule plus a
  plain aggregate rule — each a shape the engine supports natively.

Both execution paths request the engine's general row representation
(``--fat-mode``). Its fixed-size operator tables do not cover every legal
projection: a unary-key antijoin emitting ``result(X, X)`` panics despite
having only two output columns. General rows preserve the same set semantics
without restricting the agent's relation arities or rewriting its clauses.

The engine is a one-shot batch process (read facts, fix point, write CSVs),
and this backend implements the required protocol: ``push`` + ``saturate``.
FlowLog result caches, compiled-helper caches and resident daemon reuse are
disabled project-wide (DESIGN 20.74). Old cache/daemon environment flags cannot
re-enable them. Every stage uses a fresh process, passes no cache directory,
and compiles its Rust helpers in private temporary storage. The race-safe
rustc wrapper remains. Historical stores are preserved but never opened.
`RLCRAFTER_FLOWLOG_WORKERS` still selects timely workers per engine; the
workspace profile uses four per independent function.

Every evaluation offers its complete inputs and runs the
engine; the engine decides what to recompute.

Rule incrementality reuses contribution sets; it does not retain dataflows or
incrementally update recursive fixed points. Every reload re-parses and
re-stratifies the program and re-reads the facts; correctness never depends on
a hit. Recursive and aggregate misses are evaluated as whole units.

Under on-request witnesses (the default, DESIGN 2.11) the translation also
counts each clause's rows: a clause of a head several clauses derive writes a
declared ``inkx_clause_*`` tag relation, the head is the union of its tags, and
:meth:`FlowLogInterpBackend.derived_by_rule` reads the counts from the size
table the engine writes after every run.  No Python pass re-joins rule bodies,
so a minted id's origin is known in-process only once something re-mints it
(an on-request witness search, emission, the reference evaluator).
"""

from __future__ import annotations

from ..limits import get as get_limit

import atexit
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from time import monotonic, sleep
from typing import Iterable, Iterator
import weakref

from ..pipeline import budget
from .engine import (
    ARITHMETIC,
    COMPARISONS,
    Atom,
    Call,
    Expression,
    FunctionError,
    Program,
    Rule,
    Variable,
    apply_call,
    apply_operator,
    head_aggregate,
    is_aggregate,
    is_function,
    is_operator,
)
from .evaluator import MemoryExhausted, PipelineTimeout, _memory_limit, _stratify


def _with_breakdown(error: MemoryExhausted, report: dict | None = None) -> MemoryExhausted:
    """A memory limit ended the stage's FlowLog run: the run's report (DESIGN 20.64) and what the evaluation held
    around it (DESIGN 20.37)."""

    from ..pipeline.memory import current_watch, sample_now
    error.limit = "flowlog_memory"
    if report is not None:
        error.flowlog = report
        watch = current_watch()
        if watch is not None:
            # The evaluation's memory sample carries it (``flowlog_report``), so read_memory and the checks read it.
            watch.flowlog_report = report
    error.breakdown = sample_now("flowlog_memory")
    return error


def _run_stats(out_dir: Path) -> dict | None:
    """The engine's accounting for one finished run, as it left it, or None.

    Since flowlog-interp ``ee475b2`` (DESIGN 20.108) the engine writes
    ``csvs/stats.json``: strata, rules, the planning, compile, build, execution,
    settle and total times, its peak memory and the rows it materialized.  The
    cached engines before it wrote ``csvs/cache-stats.json`` with unit and cache
    counters; that file is still read, and its names are kept, so an old run's
    accounting reads the same way.
    """

    for name in ("stats.json", "cache-stats.json"):
        try:
            run = json.loads((out_dir / "csvs" / name).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(run, dict):
            run = dict(run)
            # The cacheless engine: every stratum is a unit computed here.
            run.setdefault("units", int(run.get("strata") or 0))
            run.setdefault("rules_evaluated", int(run.get("rules") or 0))
            run.setdefault("hits", 0)
            run.setdefault("misses", int(run["units"]) - int(run["hits"]))
            return run
    return None


def _cache_counts(out_dir: Path) -> dict[str, object]:
    """How one finished run was computed: its strata, rules, rows and the engine's times (DESIGN 20.66, 20.108).

    The engine has no stage cache since flowlog-interp ``ee475b2``: ``loaded`` is
    0 and ``computed`` counts every stratum.  A run that left no accounting says
    so.
    """

    run = _run_stats(out_dir)
    if run is None:
        return dict(used=False, note="no engine accounting for this run: every stratum was computed")
    units, loaded = int(run.get("units") or 0), int(run.get("hits") or 0)
    counts = dict(
        # used: the engine left its accounting for this run (every stratum computed in it).
        used=True, units=units, loaded=loaded, computed=int(run.get("misses") or 0),
        rows_loaded=int(run.get("rows_loaded") or 0), rows_stored=int(run.get("rows_cached") or 0),
        rules_evaluated=int(run.get("rules_evaluated") or 0),
        materialized_rows=int(run.get("materialized_rows") or 0),
        peak_memory_bytes=int(run.get("peak_memory_bytes") or 0),
        **{label: round(int(run.get(key) or 0) / 1e6, 3) for label, key in (
            ("planning_s", "planning_micros"), ("compile_s", "compile_micros"), ("build_s", "build_micros"),
            ("execution_s", "execution_micros"), ("settle_s", "settle_micros"), ("total_s", "total_micros"))
           if key in run},
        note=("units: the stage's strata; computed: strata derived in this run (every one: the engine keeps no "
              "stage cache); loaded, rows_loaded and rows_stored stay 0; rules_evaluated: the program's clauses "
              "after translation; materialized_rows: rows the dataflow settled; the times are the engine's own: "
              "planning, the embedded block's compile, building the dataflow, execution and settling."))
    return counts


def _report_brief(report: dict) -> str:
    """The sentences of a FlowLog memory report a refusal quotes; the whole report is the sample's ``flowlog_report``."""

    parts = []
    active = report.get("active") or []
    if active:
        parts.append("Running at the end: " + ", ".join(
            f"{row.get('rule')} ({row.get('source')}:{row.get('source_line')}, deriving {row.get('head')})"
            for row in active[:2]))
    relations = report.get("relations") or []
    if relations:
        parts.append(("the" if parts else "The") + " rows FlowLog's rules had sent when it ended, by the relation "
                     "they derive: " + ", ".join(f"{row['relation']} {int(row['records']):,}" for row in relations[:5]))
    rules = report.get("rules") or []
    if rules:
        top = rules[0]
        parts.append(f"the rule that had sent the most is {top.get('rule')} ({top.get('source')}:"
                     f"{top.get('source_line')}, deriving {top.get('head')}): {int(top.get('operator_records') or 0):,} rows")
    if not relations and not rules:
        parts.append("FlowLog's profile names no rule: " + str((report.get("profile") or {}).get("why")
                                                                 or "its snapshot held none"))
    given = report.get("inputs") or {}
    if given.get("relations"):
        largest = given.get("largest") or []
        parts.append(f"the stage was given {int(given['rows']):,} rows in {given['relations']} relations"
                     + (f", the largest {largest[0]['relation']} ({int(largest[0]['rows']):,})" if largest else ""))
    return "; ".join(parts) + ". read_memory gives the whole report (flowlog_report)."
from .incremental import IncrementalError, witness_mode
from .provenance import (
    _HANDLE_BASE,
    _SELF_INT_BOUND,
    Scalar,
    scalar_cell,
)

Value = str | int | bool | None
Fact = tuple[str, tuple[Value, ...]]

_RUN_POLL_SECONDS = 0.25
_STDERR_TAIL = 4_000
_DEFAULT_BINARY = (
    Path(os.environ["RLCRAFTER_FLOWLOG_INTERP_BIN"]) if os.environ.get("RLCRAFTER_FLOWLOG_INTERP_BIN")
    else Path(__file__).resolve().parent.parent
    / "backend"
    / "flowlog-interp"
    / "target"
    / "release"
    / "executing"
)

# The auxiliary vocabulary this translation adds to a generated program.  All
# of it uses one reserved prefix so a stage relation can never collide with it;
# a stage relation that itself starts with the prefix is refused at
# construction rather than silently shadowed.
#
# Constants deliberately never become a join: a constants relation shares no
# variable with the rest of a body, which makes every use a Cartesian product —
# the one join shape the engine supports only at small arities.  A head
# constant is instead bound by a @call that ignores a driver variable and
# returns the baked cell, and a fully ground clause becomes rows of a seed
# relation plus a variable-sharing copy rule.
_AUX_PREFIX = "inkx"

# A disconnected join is reported once its parts form this many combinations
# (FlowLogInterpBackend._cross_join_report).
_CROSS_JOIN_REPORT = 10_000_000

_PIPELINE_DEADLINE: ContextVar[float | None] = ContextVar(
    "ink_flowlog_interp_deadline", default=None
)


def _pipeline_timeout() -> float:
    """The default window of a direct engine caller that opened none (``pipeline.seconds``).

    A program evaluated by ``perfunction`` runs under its own window -- the
    per-function ``pipeline.seconds``
    -- and that window, not this default, bounds the native run (DESIGN 21,
    item 5).  Until 2026-10-14 the subprocess timeout was the smaller of the
    two, so every whole-ELF evaluation was cut at 600 s inside a 7,200 s
    window: in the dd campaign o0/dd and o1/dd timed out in every check.
    """

    seconds = get_limit("pipeline.seconds")
    return float("inf") if seconds == 0 else seconds


def _budget_text() -> str:
    """The window that bounds this evaluation, named with its setting and variable."""

    return budget.describe(_pipeline_timeout())


# ---------------------------------------------------------------- the codec


class _Codec:
    """Scalars to i64 cells and back, remembering every handle it issued.

    Encoding is pure content (``provenance.scalar_cell``), so two workers
    encoding the same scalar agree without coordination; the instance dict
    exists only to decode results, and a result cell in the handle range that
    was never encoded by this process is an internal error rather than a
    guess — engine-minted identities land in the self range by construction.
    """

    def __init__(self) -> None:
        self._decode: dict[int, Scalar] = {}
        # Text cells by value: a stage offers the same mnemonics, register and
        # kind names millions of times, and each handle is a SHA-256.
        self._text: dict[str, int] = {}

    def encode(self, value: Scalar) -> int:
        if type(value) is str:
            cell = self._text.get(value)
            if cell is None:
                cell = scalar_cell(value)
                self._decode[cell] = value
                self._text[value] = cell
            return cell
        cell = scalar_cell(value)
        if cell >= _HANDLE_BASE:
            self._decode[cell] = value
        return cell

    def forget(self) -> None:
        """Drop the handles issued for a program that is over.

        Encoding is pure content (``scalar_cell``), so forgetting costs a
        re-encode and can never change a value: the same scalar maps to the
        same cell in every process, every time.  What the table buys is
        decoding THIS program's results, and a program's results are decoded
        into Python before the next one starts.  Keeping it whole instead
        made a held-out cell grow by the identifiers of every function it had
        already finished -- 2,817 ExeBench functions in one process, tens of
        megabytes each (2026-09-16).
        """

        self._decode.clear()
        self._text.clear()

    def decode(self, cell: int) -> Scalar:
        if cell >= _HANDLE_BASE:
            try:
                return self._decode[cell]
            except KeyError:
                raise IncrementalError(
                    f"flowlog-interp returned handle cell {cell} that this "
                    "process never encoded; the translation and the engine "
                    "disagree about the value domain"
                ) from None
        return cell


# ------------------------------------------------------------- translation


@dataclass
class _Extern:
    """One generated Rust export: a value or a boolean over i64 cells."""

    name: str
    parameters: tuple[str, ...]
    returns: str  # "i64" | "bool"
    body: str  # a Rust expression over the parameters


@dataclass
class _Translation:
    program_text: str = ""
    # Ink relation name -> FlowLog relation name (identity for conforming
    # names); heads and inputs are tracked under their Ink names everywhere
    # outside the generated text.
    relation_names: dict[str, str] = field(default_factory=dict)
    inputs: dict[str, int] = field(default_factory=dict)
    heads: dict[str, int] = field(default_factory=dict)
    # Generated seed relations backing fully ground clauses:
    # spelled name -> (arity, rows of cells).  Written as fact files by the
    # backend, never pushable from outside.
    seeds: dict[str, tuple[int, list[tuple[int, ...]]]] = field(
        default_factory=dict
    )
    # Head relations exempt from the add-only refusal: aggregate heads and
    # everything derived downstream of one, where a moved group value is a
    # replacement rather than a retraction.
    aggregate_cone: frozenset[str] = frozenset()
    # (first line, last line, definition) of every defined function's body
    # inside the embedded Rust source, for saying a panic in the author's
    # own line numbers.
    functions: tuple[tuple[int, int, object], ...] = ()
    # Generated program line -> original clause, including translated helpers.
    rule_sources: dict[int, Rule] = field(default_factory=dict)
    # Rule attribution from the engine (DESIGN 2.11): whether this program
    # counts each clause's rows, the declared per-clause relations of heads
    # several clauses derive (spelled tag -> clause id), the heads one clause
    # derives (spelled head -> clause id), and ground clauses' fixed counts.
    counted: bool = False
    rule_tags: dict[str, str] = field(default_factory=dict)
    head_counts: dict[str, str] = field(default_factory=dict)
    ground_counts: dict[str, int] = field(default_factory=dict)
    # Clauses whose positive body parts share no variable even after join
    # planning, with each part's relations: every combination of the parts is
    # formed before any comparison runs (FlowLogInterpBackend.cost_report).
    cross_joins: tuple[tuple[Rule, tuple[tuple[str, ...], ...]], ...] = ()


class _RuleRefused(IncrementalError):
    """A clause uses a construct this backend does not translate."""


# The built-in computed functions beside uuid, each with a Rust twin of the
# reference evaluator's apply_function in _RUST_COMMON: the same arity, the
# same refusals, the same values.  Until 2026-09-23 only sdiv and srem were
# translated; the other eleven, all advertised in the prompt and all computed
# by the reference evaluator, refused under the pool engine alone as "unused
# by the rule corpus" -- a worker met udiv that day and wrote a Rust function
# around it.  A capability only the reference engine has is not one the pool
# has.
_BUILTIN_ARITY = {
    "band": 2,
    "bor": 2,
    "bxor": 2,
    "bnot": 1,
    "shl": 2,
    "ashr": 2,
    "lshr": 3,
    "sdiv": 2,
    "srem": 2,
    "udiv": 2,
    "urem": 2,
    "trunc": 2,
    "sext": 2,
}
_BUILTIN_RUST = {
    name: {"sdiv": "tdiv", "srem": "trem"}.get(name, f"ink_{name}")
    for name in _BUILTIN_ARITY
}


def _refuse(rule: Rule, reason: str) -> "IncrementalError":
    where = f"{rule.source}:{rule.line}" if rule.source else f"rule {rule.identifier}"
    return _RuleRefused(
        f"{where}: the flowlog-interp backend cannot translate this clause: "
        f"{reason}\n  {rule.text.strip() or rule.identifier}"
    )


_FLOWLOG_KEYWORDS = {"count", "sum", "min", "max"}


def _flowlog_identifier(name: str, taken: set[str]) -> str:
    """A FlowLog-legal, collision-free spelling of one relation name."""

    legal = (
        name
        and (name[0].isalpha() or (name[0] == "_" and len(name) > 1 and name[1].isalpha()))
        and all(ch.isalnum() or ch == "_" for ch in name)
        and name.isascii()
        and name not in _FLOWLOG_KEYWORDS
    )
    candidate = name if legal else f"q{hashlib.sha256(name.encode()).hexdigest()[:10]}"
    while candidate in taken:
        candidate += "_"
    taken.add(candidate)
    return candidate


def _rust_bytes(text: str) -> str:
    """A Rust ``&[u8]`` literal for arbitrary string content."""

    return "&[" + ", ".join(f"{byte}u8" for byte in text.encode("utf-8")) + "]"


def _where(rule: Rule) -> str:
    # The head relation rides beside file:line because the line is an offset
    # into the composed overlay text and no tool takes one -- a worker handed
    # "ast.90_llm.dl:2092" spent its turn reconstructing which clause that was
    # from a 687-clause stage dump, while `read_rules(head=...)` answers the
    # name directly (glm5.3flash-migrated round 1, 2026-08-27).
    head = rule.head.relation
    if rule.source:
        return f"{rule.source}:{rule.line} ({head})"
    return f"{rule.identifier} ({head})"


def _rust_str(text: str) -> str:
    """A Rust string literal; the refusal that carries it names the clause."""

    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in escaped) + '"'


class _Translator:
    """Compile one stage-sliced Ink program into a FlowLog program."""

    def __init__(self, program: Program, codec: _Codec):
        self.program = program
        self.codec = codec
        self.externs: dict[str, _Extern] = {}  # keyed by body+signature digest
        # Rust module name -> the defined function it holds, for every
        # function a clause of this stage calls.
        self.modules: dict[str, object] = {}
        self.lines: list[str] = []
        self.aux_rules: list[str] = []
        self.names: dict[str, str] = {}
        self._taken: set[str] = set()
        self._fresh = 0
        # Ink relation -> (spelled seed relation, rows) for ground clauses.
        self.seeds: dict[str, tuple[str, list[tuple[int, ...]]]] = {}
        # Stratum levels and derived heads, for deciding which body atoms an
        # auxiliary negation rule may copy without creating a negation inside
        # a recursive component the source program does not have.
        self._heads = frozenset(rule.head.relation for rule in program.rules)
        self._levels, _ = _stratify(program)
        # Rule attribution from the engine (DESIGN 2.11).  Under on-request
        # witnesses no Python pass learns which clause derived a row, so each
        # clause of a head that several clauses derive writes a declared tag
        # relation, the head is the union of its tags, and the size table the
        # engine writes after every run counts each clause's rows.
        self.count_rules = witness_mode() == "on_request"
        self._clauses_by_head: dict[str, list[Rule]] = {}
        for clause in program.rules:
            self._clauses_by_head.setdefault(clause.head.relation, []).append(clause)
        self.rule_tags: dict[str, Rule] = {}
        self.ground_counts: dict[str, int] = {}
        # Join planning (_join_plan): the key relations issued so far, and
        # the clauses whose positive parts still share no variable.
        self.key_relations: list[str] = []
        self.cross_joins: list[tuple[Rule, tuple[tuple[str, ...], ...]]] = []

    # -- small helpers ------------------------------------------------------

    def fresh_var(self) -> str:
        self._fresh += 1
        return f"ikv{self._fresh}"

    def relation(self, name: str) -> str:
        if name not in self.names:
            self.names[name] = _flowlog_identifier(name, self._taken)
        return self.names[name]

    def extern(self, parameters: tuple[str, ...], returns: str, body: str) -> str:
        key = hashlib.sha256(
            f"{returns}|{','.join(parameters)}|{body}".encode()
        ).hexdigest()[:12]
        name = f"ink_f{key}"
        self.externs.setdefault(
            key, _Extern(name=name, parameters=parameters, returns=returns, body=body)
        )
        return name

    # -- term compilation ---------------------------------------------------

    def _ground(self, term) -> bool:
        return not any(True for _ in _term_variables(term))

    def _fold(self, rule: Rule, term) -> Scalar:
        """Evaluate a variable-free computed term at translation time."""

        try:
            return _evaluate_ground(term)
        except (FunctionError, Exception) as error:  # noqa: BLE001 - named below
            raise _refuse(rule, f"constant term failed to evaluate: {error}")

    def _rust_value(self, rule: Rule, term, cells: dict[str, str]) -> str:
        """A Rust i128 expression computing ``term`` over bound parameter cells.

        ``cells`` maps Ink variable names to Rust parameter names.  Integer
        operands are guarded to the self-represented range — arithmetic over an
        interned handle has no meaning and refuses at run time; ``uuid``
        deliberately consumes raw cells, handles included, because hashing the
        cell IS its definition.
        """

        if isinstance(term, Variable):
            return f"gi({cells[term.name]}, {_rust_str(_where(rule))})"
        if isinstance(term, Expression):
            left = self._rust_value(rule, term.left, cells)
            right = self._rust_value(rule, term.right, cells)
            op = {"+": "+", "-": "-", "*": "*"}.get(term.operator)
            if op is None:
                raise _refuse(
                    rule, f"operator {term.operator!r} inside a computed term"
                )
            return f"({left} {op} {right})"
        if isinstance(term, Call):
            if term.definition is not None:
                # A defined function yields a cell; inside arithmetic it is
                # guarded like a variable, so a handle it handed back cannot
                # be added to.
                return f"gi({self._rust_call(rule, term, cells)}, {_rust_str(_where(rule))})"
            if term.function == "uuid":
                return f"({self._rust_uuid(rule, term, cells)} as i128)"
            arity = _BUILTIN_ARITY.get(term.function)
            if arity is not None:
                if len(term.arguments) != arity:
                    raise _refuse(
                        rule,
                        f"{term.function} takes {arity} argument(s) and this "
                        f"call passes {len(term.arguments)}",
                    )
                values = ", ".join(
                    self._rust_value(rule, argument, cells)
                    for argument in term.arguments
                )
                return f"{_BUILTIN_RUST[term.function]}({values})"
            raise _refuse(
                rule,
                f"function {term.function!r} is not supported by the "
                "flowlog-interp backend",
            )
        # A ground scalar inside a computed term: bake its arithmetic value.
        if isinstance(term, bool) or not isinstance(term, int):
            raise _refuse(
                rule,
                f"non-integer constant {term!r} inside arithmetic; "
                "string concatenation is not supported by this backend",
            )
        return f"({term}i128)"

    def _rust_uuid(self, rule: Rule, call: Call, cells: dict[str, str]) -> str:
        kind = call.arguments[0] if call.arguments else None
        if not isinstance(kind, str) or not kind:
            raise _refuse(
                rule, "uuid kind must be a literal non-empty string"
            )
        parts: list[str] = []
        for argument in call.arguments[1:]:
            parts.append(self._rust_cell(rule, argument, cells))
        return f"mint({_rust_bytes(kind)}, &[{', '.join(parts)}])"

    def _rust_cell(self, rule: Rule, term, cells: dict[str, str]) -> str:
        """A Rust i64 expression for one term as a raw cell: a variable's own,
        a defined function's result, a constant's encoding, or a checked
        arithmetic value."""

        if isinstance(term, Variable):
            return cells[term.name]
        if isinstance(term, Call) and term.definition is not None:
            return self._rust_call(rule, term, cells)
        if isinstance(term, (Expression, Call)):
            inner = self._rust_value(rule, term, cells)
            return f"chk({inner}, {_rust_str(_where(rule))})"
        return f"{self.codec.encode(term)}i64"

    def module(self, definition) -> str:
        """The Rust module holding one defined function, spelled once per program."""

        name = f"u_{definition.identifier[len('fn:'):][:12]}"
        if name not in self.modules:
            self.modules[name] = definition
        return name

    def _rust_call(self, rule: Rule, call: Call, cells: dict[str, str]) -> str:
        """A Rust i64 cell expression calling one defined function.

        Arguments are raw cells -- a string reaches the function as its
        handle, which is what lets it be compared for equality inside -- and
        the result passes ``fnret``: an integer in range, or one of the
        inputs handed back, or a panic that names the function and the
        clause.  A bool result is the boolean's own cell, so ``f(X) = true``
        and a head carrying it mean what they say under both backends.
        """

        definition = call.definition
        module = self.module(definition)
        parts = [self._rust_cell(rule, argument, cells) for argument in call.arguments]
        count = len(parts)
        arguments = ", ".join(f"inputs[{index}]" for index in range(count))
        invocation = f"{module}::{definition.name}({arguments})"
        if definition.returns == "bool":
            yes, no = self.codec.encode(True), self.codec.encode(False)
            result = f"if {invocation} {{ {yes}i64 }} else {{ {no}i64 }}"
        else:
            result = (
                f"fnret({invocation}, &inputs, {_rust_str(definition.name)}, "
                f"{_rust_str(_where(rule))})"
            )
        return f"{{ let inputs: [i64; {count}] = [{', '.join(parts)}]; {result} }}"

    def _value_extern(self, rule: Rule, term, bound: dict[str, None]) -> tuple[str, list[str]]:
        """An i64-returning extern computing ``term``; returns (name, arg vars)."""

        variables = _ordered_term_variables(term, bound)
        parameters = tuple(f"a{i}" for i in range(len(variables)))
        cells = {name: parameter for name, parameter in zip(variables, parameters)}
        if isinstance(term, Call) and term.function == "uuid":
            body = self._rust_uuid(rule, term, cells)
        elif isinstance(term, Call) and term.definition is not None:
            body = self._rust_call(rule, term, cells)
        else:
            body = (
                f"chk({self._rust_value(rule, term, cells)}, "
                f"{_rust_str(_where(rule))})"
            )
        return self.extern(parameters, "i64", body), variables

    def _filter_extern(
        self, rule: Rule, operator: str, left, right, bound: dict[str, None]
    ) -> tuple[str, list[str]]:
        """A bool-returning extern for one comparison over computed values."""

        variables = _ordered_term_variables((left, right), bound)
        parameters = tuple(f"a{i}" for i in range(len(variables)))
        cells = {name: parameter for name, parameter in zip(variables, parameters)}

        def side(term) -> str:
            if isinstance(term, Variable):
                # Raw cell: equality over handles is content equality.
                return f"({cells[term.name]} as i128)"
            if isinstance(term, Call) and term.definition is not None:
                # Likewise a defined function's result: its cell compares by
                # content, and the ordered guard below still refuses a handle.
                return f"({self._rust_call(rule, term, cells)} as i128)"
            if isinstance(term, (Expression, Call)):
                return self._rust_value(rule, term, cells)
            return f"({self.codec.encode(term)}i128)"

        ordered = operator in ("<", "<=", ">", ">=")
        left_rust, right_rust = side(left), side(right)
        if ordered:
            where = _rust_str(_where(rule))
            left_rust = f"gi128({left_rust}, {where})"
            right_rust = f"gi128({right_rust}, {where})"
        op = {"=": "==", "!=": "!="}.get(operator, operator)
        return (
            self.extern(parameters, "bool", f"{left_rust} {op} {right_rust}"),
            variables,
        )

    # -- rule compilation ---------------------------------------------------

    def _dealias(self, rule: Rule) -> Rule:
        """Substitute pure variable aliases (`V = VA`) away before lowering.

        Ink's ``=`` between two variables where one is unbound is a renaming,
        not a computation: the value may be any scalar, strings included.
        Lowering it as an identity extern would drag the cell through the
        arithmetic guard, which rightly refuses interned values.  An ``=``
        whose both sides are relationally bound stays what it is — an
        equality filter over cells.
        """

        head, body = rule.head, list(rule.body)
        changed = True
        while changed:
            changed = False
            positive_vars = {
                term.name
                for atom in body
                if not is_operator(atom.relation) and not atom.negated
                for term in atom.terms
                if isinstance(term, Variable) and not term.anonymous
            }
            for index, atom in enumerate(body):
                if is_operator(atom.relation) and atom.relation == "=":
                    left, right = atom.terms
                    if (
                        isinstance(left, Variable)
                        and isinstance(right, Variable)
                        and not left.anonymous
                        and not right.anonymous
                        and left.name != right.name
                        and not (
                            left.name in positive_vars
                            and right.name in positive_vars
                        )
                    ):
                        keep, drop = (
                            (left, right)
                            if left.name in positive_vars
                            else (right, left)
                            if right.name in positive_vars
                            else (left, right)
                        )
                        substitute = _substitute_variable(drop.name, keep)
                        head = Atom(
                            head.relation,
                            tuple(substitute(term) for term in head.terms),
                            head.negated,
                        )
                        body = [
                            Atom(
                                other.relation,
                                tuple(
                                    substitute(term) for term in other.terms
                                ),
                                other.negated,
                            )
                            for position, other in enumerate(body)
                            if position != index
                        ]
                        changed = True
                        break
        if head is rule.head and list(rule.body) == body:
            return rule
        return Rule(
            head=head,
            body=tuple(body),
            source=rule.source,
            line=rule.line,
            column=rule.column,
            start=rule.start,
            end=rule.end,
            text=rule.text,
            identifier=rule.identifier,
            doc=rule.doc,
            doc_start=rule.doc_start,
        )

    # -- join planning -------------------------------------------------------

    def _join_plan(self, rule: Rule) -> tuple[Rule, Rule, list[Rule]]:
        """Compute an equality-derived join key before the join that reads it.

        The engine plans a clause's positive atoms as one join and applies its
        comparisons and @call filters to the joined rows.  When the positive
        atoms fall into parts that share no variable and only an equality
        relates them -- ``mir_block(F, B, _), thir_expr(P, _, _),
        P = uuid("return_place", F)`` -- the engine forms every combination of
        the parts and then tests each one: 3,472 x 729,553 = 2.5 billion
        SHA-256 checks for 3,472 rows on o0/dd (63 min, 122 GB, measured
        2026-10-14).  The Python evaluators read the same clause in body order,
        compute ``P`` first and look it up.  So here a key ``V = e``, where
        ``V`` is a column of one part and ``e`` is computable from another
        part alone, is computed in an auxiliary relation over that other part
        (``inkx_key_*(its variables..., V) :- its atoms, V = e``), which the
        clause then joins on ``V``; an equality between two parts' plain
        variables becomes the shared variable it states.  Datalog meaning is
        unchanged: the auxiliary relation carries every named variable of the
        part it replaces.  The clause stays the unit of rule attribution,
        on-request witnesses and refusal lines.

        Returns ``(flat, keyed, auxiliary)``: ``flat`` is the clause with the
        computed arguments of its positive atoms named (the body the negation
        helper searches for generators), ``keyed`` is the clause to translate
        and ``auxiliary`` its key rules.  A clause needing none of this comes
        back unchanged.  Parts that still share no variable are recorded in
        ``self.cross_joins`` and reported with their sizes after each run.
        """

        positives = [
            atom for atom in rule.body
            if not is_operator(atom.relation) and not atom.negated
        ]
        if len(positives) < 2 or len(_join_parts(positives)) < 2:
            return rule, rule, []

        # Name each computed argument of a positive atom, exactly what the
        # translation does anyway (a fresh column plus an equality filter), so
        # that a computed argument can serve as a key too.  The names are
        # local to this clause; uppercase or `_` starts every author variable.
        named = 0
        body: list[Atom] = []
        for atom in rule.body:
            if is_operator(atom.relation) or atom.negated:
                body.append(atom)
                continue
            terms, extra = [], []
            for term in atom.terms:
                if isinstance(term, (Expression, Call)) and not self._ground(term):
                    variable = Variable(f"ikn{named}")
                    named += 1
                    terms.append(variable)
                    extra.append(Atom("=", (variable, term)))
                else:
                    terms.append(term)
            body.append(Atom(atom.relation, tuple(terms), atom.negated, atom.line, atom.column))
            body.extend(extra)
        head = rule.head
        flat = _with_body(rule, head, body)

        covers: dict[str, tuple[str, ...]] = {}  # key relation -> relations it reads
        auxiliary: list[Rule] = []
        changed = False
        while True:
            positives = [
                (index, atom) for index, atom in enumerate(body)
                if not is_operator(atom.relation) and not atom.negated
            ]
            parts = _join_parts([atom for _index, atom in positives])
            if len(parts) < 2:
                break
            part_of: dict[str, int] = {}
            for number, members in enumerate(parts):
                for member in members:
                    for name in _plain_variables(positives[member][1]):
                        part_of[name] = number
            # Bindings: `T = e` whose T no positive atom names.
            bindings = []
            for index, atom in enumerate(body):
                if atom.relation != "=":
                    continue
                for target, expression in (atom.terms, atom.terms[::-1]):
                    if (
                        isinstance(target, Variable)
                        and not target.anonymous
                        and target.name not in part_of
                        and not isinstance(expression, Variable)
                    ):
                        bindings.append((index, target.name, expression))
                        break
            # What each part alone can compute: its variables, then every
            # binding whose inputs it already has, to a fixpoint.
            derivable: list[tuple[set[str], dict[str, tuple[int, object]]]] = []
            for members in parts:
                known = {
                    name for member in members
                    for name in _plain_variables(positives[member][1])
                }
                sources: dict[str, tuple[int, object]] = {}
                progressed = True
                while progressed:
                    progressed = False
                    for index, target, expression in bindings:
                        if target in known:
                            continue
                        if set(_term_variables(expression)) <= known:
                            known.add(target)
                            sources[target] = (index, expression)
                            progressed = True
                derivable.append((known, sources))
            binding_atoms = {index for index, _target, _expression in bindings}

            candidate = None
            for index, atom in enumerate(body):
                if atom.relation != "=" or index in binding_atoms:
                    continue
                for column, expression in (atom.terms, atom.terms[::-1]):
                    if not (
                        isinstance(column, Variable)
                        and not column.anonymous
                        and column.name in part_of
                    ):
                        continue
                    if isinstance(expression, Variable):
                        if (
                            not expression.anonymous
                            and expression.name in part_of
                            and part_of[expression.name] != part_of[column.name]
                        ):
                            candidate = ("alias", index, column, expression)
                            break
                        continue
                    if not isinstance(expression, (Expression, Call)) or self._ground(expression):
                        continue
                    needs = set(_term_variables(expression))
                    for number, (known, _used) in enumerate(derivable):
                        if number != part_of[column.name] and needs <= known:
                            candidate = ("key", index, column, expression, number)
                            break
                    if candidate is not None:
                        break
                if candidate is not None:
                    break
            if candidate is None:
                break
            changed = True

            if candidate[0] == "alias":
                # Two parts' plain variables declared equal: one shared variable.
                _kind, index, keep, drop = candidate
                substitute = _substitute_variable(drop.name, keep)
                head = Atom(head.relation, tuple(substitute(t) for t in head.terms),
                            head.negated, head.line, head.column)
                body = [
                    Atom(atom.relation, tuple(substitute(t) for t in atom.terms),
                         atom.negated, atom.line, atom.column)
                    for position, atom in enumerate(body) if position != index
                ]
                continue

            _kind, index, column, expression, number = candidate
            members = [positives[member][0] for member in parts[number]]
            carried: list[str] = []
            for position in members:
                for name in _plain_variables(body[position]):
                    if name not in carried:
                        carried.append(name)
            # Only the bindings the key reads move with it; every other
            # computation stays on the joined rows, where it was.
            producing = derivable[number][1]
            used: list[int] = []
            wanted = [name for name in _term_variables(expression) if name not in carried]
            while wanted:
                name = wanted.pop()
                position, value = producing[name]
                if position in used:
                    continue
                used.append(position)
                carried.append(name)
                wanted.extend(n for n in _term_variables(value) if n not in carried)
            relation = f"{_AUX_PREFIX}_key_{len(self.key_relations)}"
            self.key_relations.append(relation)
            read = tuple(dict.fromkeys(
                name for position in members
                for name in covers.get(body[position].relation, (body[position].relation,))
            ))
            covers[relation] = read
            terms = tuple(Variable(name) for name in carried) + (column,)
            key_atom = Atom(relation, terms)
            moved = set(members) | set(used) | {index}
            auxiliary.append(Rule(
                head=key_atom,
                body=tuple(body[position] for position in sorted(moved)),
                source=rule.source,
                line=rule.line,
                column=rule.column,
                start=rule.start,
                end=rule.end,
                text=rule.text,
                identifier=f"{rule.identifier}#key{len(auxiliary)}",
            ))
            first = min(members)
            body = [
                key_atom if position == first else atom
                for position, atom in enumerate(body)
                if position == first or position not in moved
            ]

        if not changed:
            keyed = flat
        else:
            keyed = _with_body(rule, head, body)
        positives = [
            atom for atom in keyed.body
            if not is_operator(atom.relation) and not atom.negated
        ]
        parts = _join_parts(positives)
        if len(parts) > 1:
            self.cross_joins.append((rule, tuple(
                tuple(dict.fromkeys(
                    name for member in members
                    for name in covers.get(positives[member].relation,
                                           (positives[member].relation,))
                ))
                for members in parts
            )))
        if not changed:
            return rule, rule, []
        return flat, keyed, auxiliary

    def rule(self, rule: Rule, *, auxiliary: bool = False) -> None:
        rule = self._dealias(rule)
        generators = rule
        if not auxiliary:
            generators, rule, keys = self._join_plan(rule)
            for key in keys:
                self.rule(key, auxiliary=True)
        aggregate = head_aggregate(rule)
        if aggregate is not None and aggregate[0] != len(rule.head.terms) - 1:
            raise _refuse(
                rule,
                "an aggregate must be the last head argument for this backend "
                "(the engine's aggregation reads the final column)",
            )

        atoms = [atom for atom in rule.body if not is_operator(atom.relation)]
        operators = [atom for atom in rule.body if is_operator(atom.relation)]
        positives = [atom for atom in atoms if not atom.negated]
        negatives = [atom for atom in atoms if atom.negated]
        if not positives:
            # The retired `:- 1 = 1.` table dialect: a fully ground clause is a
            # fact wearing a rule's syntax.  Fold the body; a true one derives
            # its head through constant joins, a false one derives nothing.
            self._ground_clause(rule, operators, negatives, aggregate)
            return

        bound: dict[str, None] = {}  # insertion-ordered set of bound variables
        literals: list[str] = []
        call_bound: set[str] = set()

        # Positive atoms: plain variables bind, constants inline, computed
        # terms become a fresh column variable plus an equality filter.
        #
        # Every positive atom must name at least one variable.  An atom of
        # nothing but wildcards and constants is an existential guard, and the
        # engine's planner mishandles a fully-unretained side of a cross join
        # (`Transformation::kv_to_kv: null signatures`); naming one dead
        # variable is the identical relation with a signature the planner can
        # carry.  It also guarantees the driver variable that constant
        # bindings and the @call rules need.
        deferred_filters: list[tuple[str, object, object]] = []
        for atom in positives:
            upgrade = not any(
                isinstance(term, Variable) and not term.anonymous
                for term in atom.terms
            )
            spelled: list[str] = []
            for term in atom.terms:
                if upgrade:
                    upgrade = False
                    fresh = self.fresh_var()
                    bound.setdefault(fresh, None)
                    spelled.append(fresh)
                    if not (isinstance(term, Variable) and term.anonymous):
                        deferred_filters.append(("=", Variable(fresh), term))
                    continue
                if isinstance(term, Variable):
                    if term.anonymous:
                        spelled.append("_")
                    else:
                        bound.setdefault(term.name, None)
                        spelled.append(term.name)
                elif isinstance(term, (Expression, Call)):
                    if self._ground(term):
                        spelled.append(str(self.codec.encode(self._fold(rule, term))))
                    else:
                        fresh = self.fresh_var()
                        bound.setdefault(fresh, None)
                        spelled.append(fresh)
                        deferred_filters.append(("=", Variable(fresh), term))
                else:
                    spelled.append(str(self.codec.encode(term)))
            literals.append(f"{self.relation(atom.relation)}({', '.join(spelled)})")

        # Ink bodies are unordered: an `=` whose one side is an unbound plain
        # variable and whose other side is computable from what is bound is a
        # binding; everything else is a filter.  Iterate to a fixpoint so
        # chained bindings resolve regardless of their source order.
        pending = list(operators)
        bindings: list[tuple[str, object]] = []
        filters: list[tuple[str, object, object]] = list(deferred_filters)
        while pending:
            progressed = False
            remaining = []
            for atom in pending:
                operator, (left, right) = atom.relation, atom.terms
                target, expression = None, None
                if operator == "=":
                    if (
                        isinstance(left, Variable)
                        and not left.anonymous
                        and left.name not in bound
                        and _computable(right, bound)
                    ):
                        target, expression = left.name, right
                    elif (
                        isinstance(right, Variable)
                        and not right.anonymous
                        and right.name not in bound
                        and _computable(left, bound)
                    ):
                        target, expression = right.name, left
                if target is not None:
                    bindings.append((target, expression))
                    bound.setdefault(target, None)
                    call_bound.add(target)
                    progressed = True
                else:
                    remaining.append(atom)
            pending = remaining
            if not progressed:
                for atom in pending:
                    filters.append((atom.relation, atom.terms[0], atom.terms[1]))
                break

        # Head arguments, before deciding whether the rule must split around
        # an aggregate: plain bound variables pass through, constants join the
        # auxiliary constants relation, computed terms become bindings.
        head_vars: list[str] = []
        for position, term in enumerate(rule.head.terms):
            if aggregate is not None and position == aggregate[0]:
                inner = aggregate[1].arguments[0]
                if not isinstance(inner, Variable) or inner.anonymous:
                    raise _refuse(rule, "aggregate over a non-variable")
                head_vars.append(f"{aggregate[1].function}({inner.name})")
                continue
            if isinstance(term, Variable):
                if term.anonymous or term.name not in bound:
                    raise _refuse(rule, f"unbound head variable {term!r}")
                head_vars.append(term.name)
            elif isinstance(term, (Expression, Call)):
                if self._ground(term):
                    fresh = self._const_value(
                        self.codec.encode(self._fold(rule, term)),
                        literals,
                        bound,
                        call_bound,
                    )
                else:
                    fresh = self.fresh_var()
                    bindings.append((fresh, term))
                    bound.setdefault(fresh, None)
                    call_bound.add(fresh)
                head_vars.append(fresh)
            else:
                head_vars.append(
                    self._const_value(
                        self.codec.encode(term), literals, bound, call_bound
                    )
                )

        # Bindings, in dependency order, as @call assignments.
        emitted: set[str] = set()
        binding_literals: list[str] = []
        remaining_bindings = list(bindings)
        while remaining_bindings:
            progressed = False
            deferred = []
            for target, expression in remaining_bindings:
                needs = set(_term_variables(expression))
                if needs & {t for t, _ in deferred} or needs & {
                    t for t, _ in remaining_bindings if t != target
                } - emitted:
                    deferred.append((target, expression))
                    continue
                name, arguments = self._value_extern(rule, expression, bound)
                binding_literals.append(
                    f"{target} = @call({name}{''.join(', ' + a for a in arguments)})"
                )
                emitted.add(target)
                progressed = True
            if not progressed and deferred:
                raise _refuse(rule, "cyclic computed-term bindings")
            remaining_bindings = deferred
        literals.extend(binding_literals)

        # Filters: native comparisons where both sides are plain relational
        # values, bool externs whenever a computed term or a call-bound
        # variable participates (the engine refuses comparisons on call
        # results by design; the test belongs inside the call).
        for operator, left, right in filters:
            if self._ground(left) and self._ground(right):
                held = apply_operator(
                    operator, self._fold(rule, left), self._fold(rule, right)
                )
                if held is True:
                    continue
                return  # a ground false filter: the clause derives nothing
            plain = (
                _plain_operand(left, bound, call_bound) is not None
                and _plain_operand(right, bound, call_bound) is not None
            )
            if plain:
                left_spelled = _plain_operand(left, bound, call_bound)
                right_spelled = _plain_operand(right, bound, call_bound)
                if operator in ("<", "<=", ">", ">=") and (
                    _is_handle_constant(left, self.codec)
                    or _is_handle_constant(right, self.codec)
                ):
                    raise _refuse(
                        rule,
                        "ordered comparison against a non-integer constant",
                    )
                literals.append(f"{left_spelled} {operator} {right_spelled}")
            else:
                name, arguments = self._filter_extern(
                    rule, operator, left, right, bound
                )
                literals.append(
                    f"@call({name}{''.join(', ' + a for a in arguments)})"
                )

        # Negated atoms: plain arguments inline; computed arguments through an
        # auxiliary relation that carries the outer bindings and is negated in
        # their place.  Its generators come from the clause's own atoms, never
        # from a key relation (which may sit in the head's recursive component).
        for atom in negatives:
            literals.append(self._negation(generators, atom, bound))

        head_relation = self.relation(rule.head.relation)
        if auxiliary:
            # A key rule (see _join_plan): computed once per row of its part.
            self.aux_rules.append(
                f"{head_relation}({', '.join(head_vars)}) :- {', '.join(literals)}."
            )
            return
        uses_calls = any("@call(" in literal for literal in literals)
        if aggregate is not None and uses_calls:
            # The engine refuses @call combined with an aggregate head; split
            # into a compute rule (plain head over the same body) and an
            # aggregate rule over its output.  Both relations are sets, so
            # distinct-value aggregation is unchanged.
            carrier = _flowlog_identifier(
                f"{_AUX_PREFIX}_agg_{rule.identifier[-10:] or len(self.aux_rules)}",
                self._taken,
            )
            carried = [v for v in head_vars[:-1]]
            inner = aggregate[1].arguments[0].name
            self.aux_rules.append(
                f"{carrier}({', '.join(carried + [inner])}) :- "
                + ", ".join(literals)
                + "."
            )
            self.lines.append(
                f"{head_relation}({', '.join(head_vars)}) :- "
                f"{carrier}({', '.join(carried + [inner])})."
            )
            return
        if (
            self.count_rules
            and aggregate is None
            and len(self._clauses_by_head.get(rule.head.relation, ())) > 1
        ):
            tag = _flowlog_identifier(
                f"{_AUX_PREFIX}_clause_{len(self.rule_tags)}", self._taken
            )
            self.rule_tags[tag] = rule
            columns = [f"tv{i}" for i in range(len(head_vars))]
            self.lines.append(
                f"{tag}({', '.join(head_vars)}) :- {', '.join(literals)}."
            )
            self.lines.append(
                f"{head_relation}({', '.join(columns)}) :- "
                f"{tag}({', '.join(columns)})."
            )
            return
        self.lines.append(
            f"{head_relation}({', '.join(head_vars)}) :- {', '.join(literals)}."
        )

    def _ground_clause(self, rule: Rule, operators, negatives, aggregate) -> None:
        if negatives or aggregate is not None:
            raise _refuse(
                rule,
                "a clause with no positive body atom may carry only ground "
                "comparisons",
            )
        for atom in operators:
            if not (self._ground(atom.terms[0]) and self._ground(atom.terms[1])):
                raise _refuse(rule, "a clause with no positive body atom")
            held = apply_operator(
                atom.relation,
                self._fold(rule, atom.terms[0]),
                self._fold(rule, atom.terms[1]),
            )
            if held is not True:
                self.ground_counts[rule.identifier] = 0
                return  # a ground false body derives nothing, permanently
        self.ground_counts[rule.identifier] = 1
        row = []
        for term in rule.head.terms:
            if not self._ground(term):
                raise _refuse(rule, "unbound head variable in a ground clause")
            value = (
                self._fold(rule, term)
                if isinstance(term, (Expression, Call))
                else term
            )
            row.append(self.codec.encode(value))
        relation = rule.head.relation
        if relation not in self.seeds:
            seed = _flowlog_identifier(
                f"{_AUX_PREFIX}_seed_{relation}", self._taken
            )
            self.seeds[relation] = (seed, [])
            columns = [f"sv{i}" for i in range(len(row))]
            self.lines.append(
                f"{self.relation(relation)}({', '.join(columns)}) :- "
                f"{seed}({', '.join(columns)})."
            )
        self.seeds[relation][1].append(tuple(row))

    def _const_value(
        self,
        cell: int,
        literals: list[str],
        bound: dict[str, None],
        call_bound: set[str],
    ) -> str:
        """Bind one baked cell through a driver-fed call, never a join."""

        driver = next(iter(bound))
        name = self.extern(("a0",), "i64", f"{{ let _ = a0; {cell}i64 }}")
        fresh = self.fresh_var()
        bound.setdefault(fresh, None)
        call_bound.add(fresh)
        literals.append(f"{fresh} = @call({name}, {driver})")
        return fresh

    def _negation(self, rule: Rule, atom: Atom, bound: dict[str, None]) -> str:
        computed = [
            term for term in atom.terms if isinstance(term, (Expression, Call))
        ]
        if not computed:
            spelled = []
            for term in atom.terms:
                if isinstance(term, Variable):
                    if term.anonymous:
                        raise _refuse(rule, "anonymous variable in a negated atom")
                    spelled.append(term.name)
                else:
                    spelled.append(str(self.codec.encode(term)))
            return f"!{self.relation(atom.relation)}({', '.join(spelled)})"

        ground = [term for term in computed if self._ground(term)]
        if len(ground) == len(computed):
            spelled = []
            for term in atom.terms:
                if isinstance(term, Variable):
                    spelled.append(term.name)
                elif isinstance(term, (Expression, Call)):
                    spelled.append(str(self.codec.encode(self._fold(rule, term))))
                else:
                    spelled.append(str(self.codec.encode(term)))
            return f"!{self.relation(atom.relation)}({', '.join(spelled)})"

        # aux(outer...) :- relation(copy...), computed positions matched by a
        # bool extern; the main clause negates aux over the outer variables.
        outer: dict[str, None] = {}
        for term in atom.terms:
            for name in _term_variables(term):
                if name not in bound:
                    raise _refuse(
                        rule, "negated atom with an unbound variable"
                    )
                outer.setdefault(name, None)
        # The auxiliary rule's own body must bind every variable its eq
        # externs read.  The copied atom binds the negated atom's plain
        # positions; a computed term's variable bound elsewhere in the outer
        # rule needs its binding atoms copied in beside it, or the engine's
        # planner meets the @call unbound (and negating a call-bound variable
        # directly is refused by the engine as unsafe).  Copy the minimal
        # strictly-lower-stratum plain atoms that bind those variables: the
        # aux may over-generate outside the main rule's full join, but the
        # negation is a membership test at the main row's own values, which
        # the copied atoms always admit.
        plain = {
            term.name
            for term in atom.terms
            if isinstance(term, Variable) and not term.anonymous
        }
        needed: set[str] = set()
        for term in computed:
            needed.update(
                name for name in _term_variables(term) if name not in plain
            )
        generators: list[Atom] = []
        if needed:
            head_level = self._levels.get(rule.head.relation, 0)
            uncovered = set(needed)
            for candidate in rule.body:
                if not uncovered:
                    break
                if (
                    candidate is atom
                    or candidate.negated
                    or is_operator(candidate.relation)
                ):
                    continue
                if any(
                    isinstance(term, (Expression, Call))
                    for term in candidate.terms
                ):
                    continue
                derived_here = candidate.relation in self._heads
                if derived_here and (
                    self._levels.get(candidate.relation, 0) >= head_level
                ):
                    continue
                binds = {
                    term.name
                    for term in candidate.terms
                    if isinstance(term, Variable) and not term.anonymous
                }
                if binds & uncovered:
                    generators.append(candidate)
                    uncovered -= binds
            if uncovered:
                raise _refuse(
                    rule,
                    "a computed term in a negated atom reads "
                    f"{', '.join(sorted(uncovered))}, and no plain "
                    "lower-stratum body atom binds it, so the auxiliary "
                    "negation rule cannot bind it either",
                )
        copy_terms: list[str] = []
        eq_filters: list[str] = []
        for term in atom.terms:
            if isinstance(term, Variable):
                copy_terms.append(term.name)
            elif isinstance(term, (Expression, Call)):
                fresh = self.fresh_var()
                copy_terms.append(fresh)
                probe = dict(outer)
                probe.setdefault(fresh, None)
                name, arguments = self._filter_extern(
                    rule, "=", Variable(fresh), term, probe
                )
                eq_filters.append(
                    f"@call({name}{''.join(', ' + a for a in arguments)})"
                )
            else:
                copy_terms.append(str(self.codec.encode(term)))
        generator_atoms: list[str] = []
        for candidate in generators:
            spelled = []
            for term in candidate.terms:
                if isinstance(term, Variable):
                    spelled.append(
                        self.fresh_var() if term.anonymous else term.name
                    )
                else:
                    spelled.append(str(self.codec.encode(term)))
            generator_atoms.append(
                f"{self.relation(candidate.relation)}({', '.join(spelled)})"
            )
        aux = _flowlog_identifier(
            f"{_AUX_PREFIX}_not_{len(self.aux_rules)}", self._taken
        )
        outer_list = list(outer)
        self.aux_rules.append(
            f"{aux}({', '.join(outer_list)}) :- "
            + "".join(f"{spelling}, " for spelling in generator_atoms)
            + f"{self.relation(atom.relation)}({', '.join(copy_terms)}), "
            + ", ".join(eq_filters)
            + "."
        )
        return f"!{aux}({', '.join(outer_list)})"

    # -- assembly -----------------------------------------------------------

    def translate(self) -> _Translation:
        heads = {rule.head.relation for rule in self.program.rules}
        for name in sorted(heads):
            if name.startswith(_AUX_PREFIX):
                raise IncrementalError(
                    f"relation {name!r} collides with the backend's reserved "
                    f"prefix {_AUX_PREFIX!r}"
                )
        reads = {
            atom.relation
            for rule in self.program.rules
            for atom in rule.body
            if not is_operator(atom.relation)
        }
        inputs = sorted(reads - heads)
        auxiliary_owners: list[Rule] = []
        clause_owners: list[Rule] = []
        for rule in self.program.rules:
            auxiliary_before, clauses_before = len(self.aux_rules), len(self.lines)
            self.rule(rule)
            auxiliary_owners.extend([rule] * (len(self.aux_rules) - auxiliary_before))
            clause_owners.extend([rule] * (len(self.lines) - clauses_before))

        arity = dict(self.program.arities)
        for name in sorted(heads | reads):
            if name not in arity:
                arity[name] = _inferred_arity(self.program, name)
            if arity[name] == 0:
                raise IncrementalError(
                    f"relation {name!r} has arity 0, which the flowlog-interp "
                    "engine cannot declare"
                )

        blocks: list[str] = [".code rust", _RUST_COMMON]
        # Each defined function in its own module: its `use`s and private
        # helpers cannot collide with another block's or with the prelude,
        # and the engine exports only top-level `pub fn`s, so the function
        # itself is reached through the generated extern and never named
        # by a @call directly.
        for name in sorted(self.modules):
            definition = self.modules[name]
            blocks.append(f"// {_MODULE_MARK} {name} {definition.identifier}")
            blocks.append(f"mod {name} {{")
            blocks.append(_MODULE_ALLOW)
            blocks.append(definition.body)
            blocks.append("}")
        for extern in sorted(self.externs.values(), key=lambda e: e.name):
            parameters = ", ".join(f"{p}: i64" for p in extern.parameters)
            blocks.append(
                f"pub fn {extern.name}({parameters}) -> {extern.returns} "
                f"{{ {extern.body} }}"
            )
        blocks.append(".endcode")
        # Where each function's body sits in the embedded source (line 1 is
        # the first line after `.code rust`), so a panic location the engine
        # reports can be said as a line of the function as written.
        functions: list[tuple[int, int, object]] = []
        # Counted over LINES of the joined text, where the prelude is one
        # block element of a hundred and forty of them; line 0 is the
        # `.code rust` marker, so a line's index is its embedded number.
        for index, line in enumerate("\n".join(blocks).split("\n")):
            if line.startswith(f"// {_MODULE_MARK} "):
                definition = self.modules[line.split()[2]]
                first = index + 3  # marker, `mod`, the allow attribute, body
                functions.append(
                    (first, first + definition.body.count("\n"), definition)
                )
        blocks.append("")
        blocks.append(".in")
        for ink_name in sorted(inputs):
            spelled = self.relation(ink_name)
            attrs = ", ".join(f"c{i}: number" for i in range(arity[ink_name]))
            blocks.append(f".decl {spelled}({attrs})")
            blocks.append(f".input {spelled}.facts")
        for relation in sorted(self.seeds):
            seed, rows = self.seeds[relation]
            attrs = ", ".join(
                f"c{i}: number" for i in range(arity[relation])
            )
            blocks.append(f".decl {seed}({attrs})")
            blocks.append(f".input {seed}.facts")
        blocks.append("")
        blocks.append(".printsize")
        for ink_name in sorted(heads):
            spelled = self.relation(ink_name)
            attrs = ", ".join(f"c{i}: number" for i in range(arity[ink_name]))
            blocks.append(f".decl {spelled}({attrs})")
        for tag, owner in self.rule_tags.items():
            attrs = ", ".join(
                f"c{i}: number" for i in range(arity[owner.head.relation])
            )
            blocks.append(f".decl {tag}({attrs})")
        blocks.append("")
        blocks.append(".rule")
        generated_line = 1 + sum(part.count("\n") + 1 for part in blocks)
        rule_sources = {}
        for text, owner in zip(
            [*self.aux_rules, *self.lines], [*auxiliary_owners, *clause_owners]
        ):
            rule_sources[generated_line] = owner
            generated_line += text.count("\n") + 1
        blocks.extend(self.aux_rules)
        blocks.extend(self.lines)
        blocks.append("")

        return _Translation(
            program_text="\n".join(blocks),
            relation_names=dict(self.names),
            inputs={
                name: arity[name] for name in inputs
            },
            heads={name: arity[name] for name in sorted(heads)},
            seeds={
                seed: (arity[relation], rows)
                for relation, (seed, rows) in self.seeds.items()
            },
            aggregate_cone=_aggregate_cone(self.program),
            functions=tuple(functions),
            rule_sources=rule_sources,
            counted=self.count_rules,
            rule_tags={tag: rule.identifier for tag, rule in self.rule_tags.items()},
            head_counts={
                self.relation(relation): clauses[0].identifier
                for relation, clauses in self._clauses_by_head.items()
                if len(clauses) == 1 and clauses[0].identifier not in self.ground_counts
            } if self.count_rules else {},
            ground_counts=dict(self.ground_counts) if self.count_rules else {},
            cross_joins=tuple(self.cross_joins),
        )


_MODULE_MARK = "ink:function"
_MODULE_ALLOW = (
    "#![allow(dead_code, unused_imports, unused_variables, unused_mut, "
    "unused_parens, non_snake_case, non_upper_case_globals, unused_assignments)]"
)


def _plain_variables(atom: Atom) -> list[str]:
    """One atom's named plain-variable arguments, in order."""

    return [
        term.name
        for term in atom.terms
        if isinstance(term, Variable) and not term.anonymous
    ]


def _join_parts(atoms: list[Atom]) -> list[list[int]]:
    """Positive atoms grouped into the parts that share variables, in order.

    Two atoms are in one part when a chain of shared plain variables links
    them; the engine joins inside a part and forms every combination across
    parts.
    """

    parent = list(range(len(atoms)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    first: dict[str, int] = {}
    for index, atom in enumerate(atoms):
        for name in _plain_variables(atom):
            if name in first:
                left, right = find(index), find(first[name])
                if left != right:
                    parent[max(left, right)] = min(left, right)
            else:
                first[name] = index
    parts: dict[int, list[int]] = {}
    for index in range(len(atoms)):
        parts.setdefault(find(index), []).append(index)
    return list(parts.values())


def _with_body(rule: Rule, head: Atom, body) -> Rule:
    """The same clause, identity included, with another head and body."""

    return Rule(
        head=head,
        body=tuple(body),
        source=rule.source,
        line=rule.line,
        column=rule.column,
        start=rule.start,
        end=rule.end,
        text=rule.text,
        identifier=rule.identifier,
        doc=rule.doc,
        doc_start=rule.doc_start,
    )


def _substitute_variable(name: str, replacement: "Variable"):
    def substitute(term):
        if isinstance(term, Variable):
            return replacement if term.name == name else term
        if isinstance(term, Expression):
            return Expression(
                term.operator, substitute(term.left), substitute(term.right)
            )
        if isinstance(term, Call):
            return Call(
                term.function,
                tuple(substitute(argument) for argument in term.arguments),
                term.definition,
            )
        return term

    return substitute


def _calls_in(term) -> Iterator[Call]:
    if isinstance(term, Expression):
        yield from _calls_in(term.left)
        yield from _calls_in(term.right)
    elif isinstance(term, Call):
        yield term
        for argument in term.arguments:
            yield from _calls_in(argument)


def _term_variables(term) -> Iterator[str]:
    if isinstance(term, Variable):
        if not term.anonymous:
            yield term.name
    elif isinstance(term, Expression):
        yield from _term_variables(term.left)
        yield from _term_variables(term.right)
    elif isinstance(term, Call):
        for argument in term.arguments:
            yield from _term_variables(argument)
    elif isinstance(term, tuple):
        for part in term:
            yield from _term_variables(part)


def _ordered_term_variables(term, bound: dict[str, None]) -> list[str]:
    names = set(_term_variables(term))
    ordered = [name for name in bound if name in names]
    missing = names - set(ordered)
    if missing:
        raise IncrementalError(
            f"computed term reads unbound variable(s) {sorted(missing)}"
        )
    return ordered


def _computable(term, bound: dict[str, None]) -> bool:
    return all(name in bound for name in _term_variables(term))


def _plain_operand(term, bound: dict[str, None], call_bound: set[str]) -> str | None:
    """The native FlowLog spelling of a comparison side, or None."""

    if isinstance(term, Variable):
        if term.anonymous or term.name in call_bound or term.name not in bound:
            return None
        return term.name
    if isinstance(term, (Expression, Call)):
        return None
    return str(scalar_cell(term))


def _is_handle_constant(term, codec: _Codec) -> bool:
    return not isinstance(term, (Variable, Expression, Call)) and (
        codec.encode(term) >= _HANDLE_BASE
    )


def _evaluate_ground(term) -> Scalar:
    if isinstance(term, Expression):
        return apply_operator(
            term.operator,
            _evaluate_ground(term.left),
            _evaluate_ground(term.right),
        )
    if isinstance(term, Call):
        return apply_call(
            term, tuple(_evaluate_ground(argument) for argument in term.arguments)
        )
    if isinstance(term, Variable):
        raise FunctionError(f"unbound variable {term.name!r} in a ground term")
    return term


def _inferred_arity(program: Program, relation: str) -> int:
    for rule in program.rules:
        if rule.head.relation == relation:
            return len(rule.head.terms)
        for atom in rule.body:
            if atom.relation == relation:
                return len(atom.terms)
    return 0


def _aggregate_cone(program: Program) -> frozenset[str]:
    """Aggregate heads plus every relation derived downstream of one.

    A moved aggregate value is a replacement, not a retraction, and its
    consumers legitimately lose rows when the group's value moves; refusing
    those retractions would re-create the 2026-08-22 pool stop.  Everything
    outside the cone keeps the strict add-only refusal.
    """

    cone = {
        rule.head.relation
        for rule in program.rules
        if head_aggregate(rule) is not None
    }
    grew = True
    while grew:
        grew = False
        for rule in program.rules:
            if rule.head.relation in cone:
                continue
            if any(
                not is_operator(atom.relation) and atom.relation in cone
                for atom in rule.body
            ):
                cone.add(rule.head.relation)
                grew = True
    return frozenset(cone)


# The shared prelude of every generated ``.code rust`` block.  ``mint`` is the
# byte-exact Rust twin of :func:`rlcrafter.engine.provenance.structure_id`; the
# parity test drives both through the real engine.  SHA-256 is written out
# here because embedded blocks compile with rustc alone — no crates.
_RUST_COMMON = r"""
const SHA_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1,
    0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
    0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
    0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
    0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
    0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
    0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
    0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
    0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256(data: &[u8]) -> [u8; 32] {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f,
        0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut message = data.to_vec();
    let bit_length = (data.len() as u64).wrapping_mul(8);
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bit_length.to_be_bytes());
    for chunk in message.chunks(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4], chunk[i * 4 + 1], chunk[i * 4 + 2], chunk[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d) = (state[0], state[1], state[2], state[3]);
        let (mut e, mut f, mut g, mut h) = (state[4], state[5], state[6], state[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(SHA_K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let mj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(mj);
            h = g; g = f; f = e; e = d.wrapping_add(t1);
            d = c; c = b; b = a; a = t1.wrapping_add(t2);
        }
        state[0] = state[0].wrapping_add(a); state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c); state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e); state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g); state[7] = state[7].wrapping_add(h);
    }
    let mut out = [0u8; 32];
    for (i, word) in state.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

const SELF_BOUND: i64 = 1 << 61;
const MINT_BASE: u64 = 1 << 32;
const MINT_SPAN: u64 = (1u64 << 61) - (1u64 << 32);

// Mint one structure identity from a kind and the raw cells of its origins.
// Byte-exact twin of rlcrafter.engine.provenance.structure_id: b"u" + kind + NUL +
// each cell as 8-byte big-endian two's complement, hashed, placed in
// [2**32, 2**61).
fn mint(kind: &[u8], cells: &[i64]) -> i64 {
    let mut buffer = Vec::with_capacity(2 + kind.len() + cells.len() * 8);
    buffer.push(b'u');
    buffer.extend_from_slice(kind);
    buffer.push(0u8);
    for cell in cells {
        buffer.extend_from_slice(&cell.to_be_bytes());
    }
    let digest = sha256(&buffer);
    let hashed = u64::from_be_bytes([
        digest[0], digest[1], digest[2], digest[3],
        digest[4], digest[5], digest[6], digest[7],
    ]);
    (MINT_BASE + (hashed % MINT_SPAN)) as i64
}

// Guard: arithmetic and ordered comparison are defined over self-represented
// integers only; a cell in the handle range is an interned non-integer
// (string, boolean, null or out-of-range integer) and computing with it
// would be silently wrong.  The refusal names the clause.
fn gi(cell: i64, at: &str) -> i128 {
    if cell <= -SELF_BOUND || cell >= SELF_BOUND {
        panic!(
            "{}: arithmetic over a non-integer value (interned cell {})",
            at, cell
        );
    }
    cell as i128
}

fn gi128(value: i128, at: &str) -> i128 {
    if value <= -(SELF_BOUND as i128) || value >= SELF_BOUND as i128 {
        panic!("{}: ordered comparison over a non-integer value ({})", at, value);
    }
    value
}

// Result check: a computed value must land back inside the self range or it
// would be misread as a handle.
fn chk(value: i128, at: &str) -> i64 {
    if value <= -(SELF_BOUND as i128) || value >= SELF_BOUND as i128 {
        panic!(
            "{}: computed value {} is outside the engine's integer range",
            at, value
        );
    }
    value as i64
}

// C-convention truncating division and remainder, as Ink's sdiv/srem define.
fn tdiv(left: i128, right: i128) -> i128 {
    if right == 0 { panic!("sdiv divisor must not be zero"); }
    let magnitude = left.abs() / right.abs();
    if (left < 0) != (right < 0) { -magnitude } else { magnitude }
}

fn trem(left: i128, right: i128) -> i128 {
    if right == 0 { panic!("srem divisor must not be zero"); }
    left - tdiv(left, right) * right
}

// The other built-in computed functions, twins of the reference evaluator's
// apply_function (rlcrafter/engine/engine.py): the same refusals in the same words,
// the same values over the self-represented range.  Widths are bits; the
// evaluator computes over bignums, this side over 128-bit cells, so a width
// beyond 128 is refused here rather than misread.
fn ink_band(left: i128, right: i128) -> i128 { left & right }
fn ink_bor(left: i128, right: i128) -> i128 { left | right }
fn ink_bxor(left: i128, right: i128) -> i128 { left ^ right }
fn ink_bnot(value: i128) -> i128 { !value }

fn ink_shl(left: i128, right: i128) -> i128 {
    if right < 0 { panic!("shl shift count must be nonnegative, got {}", right); }
    if left == 0 { return 0; }
    // A product that leaves i128 could wrap back into range unnoticed; the
    // checked multiply refuses it, as chk() would refuse the true value.
    let refused = || -> i128 {
        panic!("shl: computed value {} << {} is outside the engine's integer range", left, right)
    };
    if right > 126 { return refused(); }
    match left.checked_mul(1i128 << (right as u32)) {
        Some(value) => value,
        None => refused(),
    }
}

fn ink_ashr(left: i128, right: i128) -> i128 {
    if right < 0 { panic!("ashr shift count must be nonnegative, got {}", right); }
    if right >= 127 { return if left < 0 { -1 } else { 0 }; }
    left >> (right as u32)
}

// value mod 2^width as the evaluator computes it: the nonnegative residue,
// which is the two's-complement truncation of the value to `width` bits.
fn ink_bits(name: &str, value: i128, width: i128) -> u128 {
    if width < 1 { panic!("{} width must be at least 1, got {}", name, width); }
    if width > 128 { panic!("{} width {} is beyond the engine's 128-bit cells", name, width); }
    let mask: u128 = if width == 128 { u128::MAX } else { (1u128 << (width as u32)) - 1 };
    (value as u128) & mask
}

fn ink_narrow(name: &str, value: u128) -> i128 {
    if value > (i128::MAX as u128) {
        panic!("{}: computed value {} is outside the engine's integer range", name, value);
    }
    value as i128
}

fn ink_lshr(left: i128, right: i128, width: i128) -> i128 {
    let bits = ink_bits("lshr", left, width);
    if right < 0 { panic!("lshr shift count must be nonnegative, got {}", right); }
    let shifted = if right >= 128 { 0 } else { bits >> (right as u32) };
    ink_narrow("lshr", shifted)
}

fn ink_udiv(left: i128, right: i128) -> i128 {
    if left < 0 || right < 0 { panic!("udiv operands must be nonnegative"); }
    if right == 0 { panic!("udiv divisor must not be zero"); }
    left / right
}

fn ink_urem(left: i128, right: i128) -> i128 {
    if left < 0 || right < 0 { panic!("urem operands must be nonnegative"); }
    if right == 0 { panic!("urem divisor must not be zero"); }
    left % right
}

fn ink_trunc(left: i128, width: i128) -> i128 {
    ink_narrow("trunc", ink_bits("trunc", left, width))
}

fn ink_sext(left: i128, width: i128) -> i128 {
    let bits = ink_bits("sext", left, width);
    if width == 128 { return left; }
    let sign: u128 = 1u128 << ((width - 1) as u32);
    if bits & sign != 0 {
        // bits - 2^width, in wrapping u128 so that width 127 fits too.
        bits.wrapping_sub(1u128 << (width as u32)) as i128
    } else {
        ink_narrow("sext", bits)
    }
}

// The result of a function the rule base defines: an integer in the self
// range, or one of the call's own input cells handed back (a string or a
// wider integer the function chose among its arguments).  Anything else
// would be misread as an interned handle, so it refuses by name.
fn fnret(value: i64, inputs: &[i64], name: &str, at: &str) -> i64 {
    if value > -SELF_BOUND && value < SELF_BOUND {
        return value;
    }
    if inputs.iter().any(|&cell| cell == value) {
        return value;
    }
    panic!(
        "{}: function {} returned {}, which is neither an integer in the engine's range nor one of its own inputs",
        at, name, value
    );
}
"""


# ------------------------------------------------------- the resident daemon


def _daemon_enabled() -> bool:
    """Every stage uses a fresh process; old daemon flags cannot restore reuse."""

    return False


def _cache_enabled() -> bool:
    """FlowLog caching is disabled project-wide (DESIGN 20.74).

    Historical environment flags are ignored, including inherited opt-ins.
    Prepared inputs and framework rule/measurement identities are separate.
    """

    return False


def _cache_dir() -> str | None:
    """No persistent FlowLog store is opened, even when an old directory is set."""

    return None


def _cache_arguments() -> list[str]:
    """Every engine invocation recomputes its stage without a state cache."""

    return []


def _engine_environment(workdir: Path) -> dict[str, str]:
    """Private helper compilation, with inherited cache opt-ins removed.

    The rustc wrapper gives simultaneous engines separate intermediate files
    and atomically publishes each requested temporary library.
    """

    environment = os.environ.copy()
    environment.pop("FLOWLOG_CALL_CACHE", None)
    environment.pop("RLCRAFTER_FLOWLOG_CACHE_DIR", None)
    environment["RLCRAFTER_FLOWLOG_CACHE"] = "0"
    environment["RLCRAFTER_FLOWLOG_DAEMON"] = "0"
    environment["TMPDIR"] = str(workdir.resolve())
    wrapper = _rustc_wrapper()
    real = environment.get("RLCRAFTER_REAL_RUSTC") or environment.get("RUSTC") or "rustc"
    if real != str(wrapper):
        environment["RLCRAFTER_REAL_RUSTC"] = real
    environment["RUSTC"] = str(wrapper)
    return environment


_RUSTC_WRAPPER = """
import os, shutil, subprocess, sys, tempfile
real = os.environ.get("RLCRAFTER_REAL_RUSTC") or "rustc"
arguments = sys.argv[1:]
if "-o" not in arguments:
    os.execvp(real, [real, *arguments])
index = arguments.index("-o")
requested = os.path.abspath(arguments[index + 1])
private = tempfile.mkdtemp(prefix=".rustc-", dir=os.path.dirname(requested))
try:
    produced = os.path.join(private, "artifact")
    code = subprocess.call([real, *arguments[:index], "-o", produced, *arguments[index + 2:]])
    if code == 0:
        os.replace(produced, requested)
    sys.exit(code)
finally:
    shutil.rmtree(private, ignore_errors=True)
"""
_RUSTC_LOCK = threading.Lock()
_RUSTC_PATH: Path | None = None


def _rustc_wrapper() -> Path:
    """This process's rustc wrapper (see _engine_environment), written once."""

    global _RUSTC_PATH
    with _RUSTC_LOCK:
        if _RUSTC_PATH is None or not _RUSTC_PATH.is_file():
            directory = Path(tempfile.mkdtemp(prefix="rlcrafter-rustc-",
                                              dir=os.environ.get("RLCRAFTER_FLOWLOG_TMPDIR")))
            atexit.register(shutil.rmtree, str(directory), ignore_errors=True)
            path = directory / "rustc"
            path.write_text(f"#!{sys.executable} -I\n" + _RUSTC_WRAPPER)
            path.chmod(0o755)
            _RUSTC_PATH = path
        return _RUSTC_PATH


_ENGINE_EXEC = """
import ctypes, os, resource, signal, sys
limit, parent = int(sys.argv[1]), int(sys.argv[2])
try:
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0)
except Exception:
    pass
if os.getppid() != parent:
    os._exit(125)
if limit:
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
os.execvp(sys.argv[3], sys.argv[3:])
"""


def _address_space_backstop(limit: int) -> int:
    """The address space a FlowLog process may map: a backstop well above the memory limit, never the limit itself.

    Until 2026-10-24 it was the limit (128 GiB), and FlowLog's allocator maps
    address space ahead of what it touches: dd O2/O3's combined
    ``mir_expressions``+``thir_to_hir`` stage died at 73 GiB resident with
    89.6 GiB mapped, every team check for 14 hours, reported as "died under
    the 128 GiB ceiling" (DESIGN 20.64).  The limit is the process's resident
    size, which the wait reads once a second (``_wait_engine``), and FlowLog's
    own count of what it holds (``--memory-limit-mib``); this only stops a
    process whose wait no longer ticks.
    """
    return limit * _ADDRESS_SPACE_FACTOR + _ADDRESS_SPACE_HEADROOM if limit else 0


def _engine_command(command: list[str], limit: int) -> list[str]:
    """Set process limits in a fresh interpreter, then exec the engine.

    Python preexec_fn callbacks can deadlock after a multithreaded fork,
    before Popen returns and before communicate's timeout can start. The
    function fan-out exposed this as children stuck on inherited Python
    locks. Exec a fresh process first; it owns its locks and keeps the same
    PID through the engine exec, preserving the timeout and death signal.
    ``limit`` is the memory limit; the address-space rlimit is its backstop.
    """
    return [sys.executable, "-c", _ENGINE_EXEC, str(_address_space_backstop(limit)), str(os.getpid()), *command]


class _DaemonSilent(IncrementalError):
    """The daemon closed the connection without answering.

    Raised where the socket notices, caught where the daemon's log is
    readable.  It exists because the socket knows only that the reply was
    empty, while the *reason* -- an allocation abort under RLCRAFTER_MEMORY_MAX, a
    dialect refusal, a planner hole -- is in the log slice the one-shot
    classifier already reads.  Measured 2026-08-30 on oseq-o1: 213 evaluations
    (every `check` for seven hours) reached workers as "the flowlog-interp
    cache daemon closed the connection without answering", which named the
    transport instead of the diverging `restructure` fixpoint that caused it,
    so no worker could act on it.  CLAUDE.md: a failure reported in the
    vocabulary of the caller's own mistake is one the model cannot act on.
    """


class _StratumDaemon:
    """One resident engine process serving the programs of one stage.

    The daemon holds relation states in memory, LRU-bounded engine-side, over
    the shared on-disk store when one is configured.  Each evaluation writes
    its program and facts into its own backend instance's workdir and sends
    one ``evaluate`` request naming those paths and its memory budget. The
    daemon runs it on its own thread, so instances of one stage evaluate
    concurrently against one cache. The engine re-reads and re-hashes every
    request, so correctness never depends on this process's idea of what changed.
    """

    def __init__(self, binary: Path, stage: str):
        self.stage = stage
        self.lock = threading.Lock()
        # Set once, by the first ``wait_ready`` whose probe connected.  A
        # daemon on the map is not yet a daemon that answers.
        self.ready = False
        # Why this process was ended by a request's own memory tick (the
        # container's soft limit, DESIGN 20.63): the evaluations whose
        # requests die with it read this reason, not an engine exit.
        self.ended_by: str | None = None
        self.workdir = Path(tempfile.mkdtemp(prefix="rlcrafter-flowlog-interp-", dir=os.environ.get("RLCRAFTER_FLOWLOG_TMPDIR")))
        self.socket_path = self.workdir / "daemon.sock"
        self.program_path = self.workdir / "program.dl"
        self.facts_dir = self.workdir / "facts"
        self.out_dir = self.workdir / "out"
        self.log_path = self.workdir / "daemon.log"
        self.program_path.write_text("")
        self.facts_dir.mkdir()
        self.out_dir.mkdir()
        limit = int(_memory_limit() or 0)

        workers = str(get_limit("concurrency.flowlog_workers"))
        with open(self.log_path, "ab") as log:
            self.process = subprocess.Popen(
                _engine_command([
                    str(binary),
                    "-p", str(self.program_path),
                    "-f", str(self.facts_dir),
                    "-c", str(self.out_dir),
                    "-w", workers,
                    "--fat-mode",
                    "--daemon-socket", str(self.socket_path),
                    *_cache_arguments(),
                ], limit),
                stdout=log,
                stderr=log,
                env=_engine_environment(self.workdir),
            )
        # atexit runs LIFO: the shutdown registered second runs before the
        # rmtree registered first.  Both are by value, not by self-method
        # closure over anything reloadable, so nothing here pins a backend.
        atexit.register(shutil.rmtree, str(self.workdir), ignore_errors=True)
        atexit.register(self.stop)

    def alive(self) -> bool:
        return self.process.poll() is None

    def log_size(self) -> int:
        try:
            return self.log_path.stat().st_size
        except OSError:
            return 0

    def log_since(self, offset: int) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(offset)
                return handle.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def wait_ready(self, deadline_remaining: float) -> None:
        seconds = min(10.0, max(deadline_remaining, 0.0))
        deadline = monotonic() + seconds
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                self.kill()
                budget.check()
                raise IncrementalError(
                    "the flowlog-interp cache daemon did not open its socket "
                    f"within {seconds:.0f}s"
                )
            if self.socket_path.exists():
                try:
                    with socket.socket(
                        socket.AF_UNIX, socket.SOCK_STREAM
                    ) as probe:
                        probe.settimeout(min(1.0, remaining))
                        probe.connect(str(self.socket_path))
                    self.ready = True
                    return
                except OSError:
                    pass
            if not self.alive():
                text = _ANSI.sub("", self.log_since(0))
                hint = ""
                if "--daemon-socket" in text and "unexpected argument" in text:
                    hint = (
                        "; the engine binary predates daemon mode — rebuild "
                        "it with: cargo build --release (in "
                        "rlcrafter/backend/flowlog-interp)"
                    )
                raise IncrementalError(
                    "the flowlog-interp cache daemon exited during startup"
                    f"{hint}: {text[-_STDERR_TAIL:].strip() or 'no output'}"
                )
            sleep(min(0.1, max(0.0, deadline - monotonic())))

    def request(self, command: str, timeout: float, **fields: object) -> dict:
        deadline = monotonic() + timeout

        def remaining() -> float | None:
            if deadline == float("inf"):
                return None
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise TimeoutError("flowlog-interp daemon request exceeded its deadline")
            return seconds

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(remaining())
            stream.connect(str(self.socket_path))
            stream.settimeout(remaining())
            stream.sendall(
                json.dumps({"command": command, **fields}).encode() + b"\n"
            )
            chunks: list[bytes] = []
            while True:
                # A partial reply must not renew the complete request's budget.
                # The wait wakes about once a second to tick the pipeline
                # budget and the memory watch of this thread's evaluation
                # (DESIGN 20.63): until 2026-10-24 an evaluation inside a
                # daemon request ticked nothing, so a stage whose daemons
                # outgrew the container was noticed by the kernel alone.
                left = remaining()
                stream.settimeout(_WAKE_SECONDS if left is None else min(left, _WAKE_SECONDS))
                try:
                    chunk = stream.recv(65536)
                except socket.timeout:
                    self._tick()
                    continue
                if not chunk:
                    break
                chunks.append(chunk)
                if chunk.endswith(b"\n"):
                    break
        text = b"".join(chunks).decode("utf-8", "replace").strip()
        if not text:
            raise _DaemonSilent(
                "the flowlog-interp cache daemon closed the connection "
                "without answering"
            )
        try:
            reply = json.loads(text)
        except ValueError as error:
            raise IncrementalError(
                "the flowlog-interp cache daemon answered non-JSON: "
                f"{text[:400]!r}"
            ) from error
        if not isinstance(reply, dict):
            raise IncrementalError(
                "the flowlog-interp cache daemon answered a non-object: "
                f"{text[:400]!r}"
            )
        remaining()
        return reply

    def _tick(self) -> None:
        """Between a request's partial replies: the budget, and the memory watch of this thread's evaluation.

        A soft-limit stop raised here ends this daemon as well: a request
        cannot be taken back, and the process is where the memory the stop
        is about sits, so killing it is what releases that memory.  The
        reason is kept for the sibling evaluations whose requests die with it
        (``_classify_daemon``).  A budget deadline keeps the request's own
        timeout path, which kills the daemon and names the budget.
        """

        try:
            budget.check()
        except PipelineTimeout as error:
            raise TimeoutError(str(error)) from error
        except MemoryExhausted as error:
            if getattr(error, "limit", None) == "soft_limit" and self.ended_by is None:
                from ..pipeline.memory import current_watch, gib

                watch = current_watch()
                daemon = watch.flowlog() if watch is not None else None
                served = daemon["evaluations"] if daemon else 1
                elf = watch.evaluation.get("elf") if watch is not None else None
                self.ended_by = (
                    f"the container's soft limit ended the FlowLog daemon of stage {self.stage} while it served "
                    f"{served} evaluation{'s' if served != 1 else ''}"
                    + (f"; the evaluation of {elf} held the most ({daemon['share']} of the daemon's "
                       f"{daemon['resident']}, {gib(watch.measured)} measured in its process)"
                       if daemon else "; the evaluation that stopped held the most")
                )
                self.kill()
            raise

    def stop(self) -> None:
        """Clean shutdown for process exit; quiet on a daemon already gone."""

        if self.alive():
            try:
                self.request("shutdown", timeout=2.0)
            except Exception:  # noqa: BLE001 - best-effort on the exit path
                pass
            try:
                self.process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.kill()

    def kill(self) -> None:
        try:
            self.process.kill()
        except OSError:
            pass


_DAEMONS: dict[str, _StratumDaemon] = {}
_DAEMONS_LOCK = threading.Lock()
_WAKE_SECONDS = 1.0   # how often a wait on a FlowLog process ticks the budget and the memory watch
_REAP_SECONDS = 10.0  # how long a killed run's output is collected before its pipes are given up
_ADDRESS_SPACE_FACTOR = 2           # the address-space backstop: twice the memory limit ...
_ADDRESS_SPACE_HEADROOM = 32 << 30  # ... and what FlowLog maps before it holds anything (about 6 GiB, measured)
_GROWTH_SECONDS = 10.0  # how often a FlowLog process's resident size is kept in its growth record
_GROWTH_KEPT = 90       # growth entries kept: the first and the last 89, 15 minutes at that spacing


def _profile_enabled() -> bool:
    """FlowLog's per-rule profile: on unless ``RLCRAFTER_FLOWLOG_PROFILE=0`` (DESIGN 20.64; on request before, 2.14).

    It is what names the rules whose rows filled a FlowLog process a limit
    ended: the engine rewrites its snapshot every half second, so the last
    one survives the kill.
    """
    return os.environ.get("RLCRAFTER_FLOWLOG_PROFILE", "1").strip() != "0"


def _status(pid: int) -> dict[str, int]:
    """The resident, peak resident, mapped and peak mapped bytes of a process, from one read of its status."""
    values: dict[str, int] = {}
    try:
        with open(f"/proc/{pid}/status", "rb") as handle:
            for line in handle:
                key, _, rest = line.partition(b":")
                if key in (b"VmRSS", b"VmHWM", b"VmSize", b"VmPeak"):
                    values[key.decode()] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return {}
    return values


class _EngineProcess:
    """One FlowLog run's process as its wait reads it (DESIGN 20.64).

    Resident, peak resident and mapped sizes, read once a tick, and how the
    resident size grew; the last reading outlives the process, so a run a
    limit ended still says what it held.
    """

    def __init__(self, pid: int, limit: int, stage: str | None):
        from ..pipeline.memory import oom_kills

        self.pid, self.limit, self.stage = pid, limit, stage
        self.started = monotonic()
        self.resident = self.peak = self.mapped = self.peak_mapped = 0
        self.growth: list[tuple[float, int]] = []
        self.ended_by: str | None = None
        self.kernel_kills = oom_kills()

    def observe(self) -> int | None:
        """Read the process now; its resident bytes, or None once it is gone."""
        values = _status(self.pid)
        if "VmRSS" not in values:
            return None
        self.resident = values["VmRSS"]
        self.peak = max(self.peak, self.resident, values.get("VmHWM", 0))
        self.mapped = values.get("VmSize", self.mapped)
        self.peak_mapped = max(self.peak_mapped, self.mapped, values.get("VmPeak", 0))
        seconds = round(monotonic() - self.started, 1)
        if not self.growth or seconds - self.growth[-1][0] >= _GROWTH_SECONDS:
            self.growth.append((seconds, self.resident))
            if len(self.growth) > _GROWTH_KEPT:
                del self.growth[1:len(self.growth) - _GROWTH_KEPT + 1]
        return self.resident

    def killed_by_kernel(self) -> bool:
        """Whether the kernel's out-of-memory killer fired in this container since the run began."""
        from ..pipeline.memory import oom_kills

        after = oom_kills()
        return self.kernel_kills is not None and after is not None and after > self.kernel_kills

    def record(self) -> dict[str, object]:
        from ..pipeline.memory import gib

        seconds = round(monotonic() - self.started, 1)
        return dict(
            pid=self.pid, stage=self.stage, seconds=seconds,
            resident=gib(self.resident), resident_bytes=self.resident,
            peak_resident=gib(self.peak), peak_resident_bytes=self.peak,
            mapped=gib(self.mapped), mapped_bytes=self.mapped,
            peak_mapped=gib(self.peak_mapped), peak_mapped_bytes=self.peak_mapped,
            growth=[dict(seconds=at, resident=gib(size), resident_bytes=size) for at, size in self.growth],
            measured="read from the process's /proc status once a second while the run was waited on; the last "
                     "reading before it ended")


class _ResidentLimit(Exception):
    """The wait ended a FlowLog process whose resident size reached the memory limit; what it wrote."""

    def __init__(self, stdout: str, stderr: str):
        super().__init__("the FlowLog process reached its memory limit")
        self.stdout, self.stderr = stdout, stderr


def _wait_engine(process: subprocess.Popen, remaining: float, stage: str | None,
                 engine: _EngineProcess | None = None, cancelled=None) -> tuple[str, str]:
    """Wait for one-shot engine run, ticking the budget and this evaluation's memory watch about once a second.

    Until 2026-10-24 the wait was ``subprocess.run(timeout=...)``: an
    evaluation inside a FlowLog run ticked nothing, and its FlowLog process
    counted for no evaluation.  At the team check of 19,971 four of them (58
    to 70 GiB each, dd O2/O3's combined ``mir_expressions``+``thir_to_hir``
    stage for the check and a reading at once) held 250 GiB, and the
    container's soft limit stopped the evaluations measuring the most in
    Python, o0/dd and o0/split, instead (DESIGN 20.63).  The process is this
    evaluation's own (``waiting_on``), so its resident size counts as the
    evaluation's.  A stop the tick raises (the soft limit, a cancellation)
    kills the process, which is where that memory sits, before the error
    propagates; the budget's deadline raises ``subprocess.TimeoutExpired``
    with what the run wrote, as ``subprocess.run`` did, so the caller reads
    the output for a fault before blaming the clock.

    ``engine`` reads the process once a tick (DESIGN 20.64): when its
    resident size reaches the memory limit the wait ends it and raises
    ``_ResidentLimit``, so the limit the run reports is the one that fired,
    with what the process held.
    """

    from ..pipeline.memory import waiting_on

    deadline = None if remaining == float("inf") else monotonic() + remaining
    with waiting_on(process.pid, stage=stage):
        while True:
            wait = _WAKE_SECONDS if deadline is None else max(0.0, min(_WAKE_SECONDS, deadline - monotonic()))
            try:
                return process.communicate(timeout=wait)
            except subprocess.TimeoutExpired:
                pass
            if engine is not None:
                resident = engine.observe()
                if engine.limit and resident is not None and resident >= engine.limit:
                    engine.ended_by = "memory_limit"
                    stdout, stderr = _reap(process)
                    raise _ResidentLimit(stdout, stderr)
            try:
                if cancelled is not None and cancelled():
                    raise InterruptedError("FlowLog evaluation cancelled")
                if deadline is not None and monotonic() >= deadline:
                    raise PipelineTimeout("flowlog-interp evaluation exceeded the pipeline budget")
                budget.check()
            except PipelineTimeout:
                stdout, stderr = _reap(process)
                raise subprocess.TimeoutExpired(process.args, remaining, output=stdout, stderr=stderr) from None
            except BaseException:
                _reap(process)
                raise


def _reap(process: subprocess.Popen) -> tuple[str, str]:
    """Kill a one-shot engine run and collect what it wrote; a helper still holding its pipes is given up on."""

    try:
        process.kill()
    except OSError:
        pass
    try:
        return process.communicate(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired as error:
        process.wait()

        def text(raw: str | bytes | None) -> str:
            return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else (raw or "")

        return text(error.stdout), text(error.stderr)


def _daemon_for(stage: str, binary: Path, remaining: float) -> _StratumDaemon:
    """The stage's live daemon, spawned or respawned as needed.

    One daemon per stage per process: every backend instance of a stage —
    adopted across rule edits, forked for a private trial, or opened cold —
    shares it, which is what lets an unchanged upstream fixed point outlive
    the instance that computed it.  A dead daemon is replaced with a fresh
    workdir (its socket file dies with the old one), and its cache is gone,
    which is correct: what killed it was the last thing it computed.
    """

    with _DAEMONS_LOCK:
        daemon = _DAEMONS.get(stage)
        if daemon is not None and daemon.alive():
            if daemon.ready:
                return daemon
        else:
            if daemon is not None:
                daemon.kill()
            daemon = _StratumDaemon(binary, stage)
            _DAEMONS[stage] = daemon
    # Every caller waits for the socket, not only the thread that spawned the
    # daemon.  A sibling that took a just-spawned daemon off the map and went
    # straight to ``request`` connected before the daemon had bound its
    # socket: "[Errno 2] No such file or directory" against a live daemon,
    # reported as a failed request of the function program that drew the
    # short straw.  Measured 2026-09-12: 3-4 of 16 concurrent function
    # programs per draw under free-threaded Python, and once in a 2-function
    # draw under 3.12 -- the GIL only made the window narrow.
    daemon.wait_ready(remaining)
    return daemon


# ---------------------------------------------------------------- the backend


class FlowLogInterpBackend:
    """Two-method stage backend over the batch FlowLog interpreter."""

    def forget_handles(self) -> None:
        """Release the handles of the program that just finished.

        Called by ``Engine.reset`` between function programs, never inside
        one: a stage hands the next stage cells, and only the run that issued
        them can say what they were.
        """

        self.codec.forget()

    # Read off the factory by the stage store's key builder; a stable string
    # keeps the shared on-disk cache namespace independent of module paths.
    name = "flowlog-interp"

    def __init__(self, program: Program, *, memory_limit_bytes: int | None = None, cancelled=None):
        self.program = program
        self._memory_limit_bytes = memory_limit_bytes
        self._cancelled = cancelled
        self.codec = _Codec()
        translator = _Translator(program, self.codec)
        self.translation = translator.translate()
        self._edb: dict[str, set[tuple[int, ...]]] = {
            name: set() for name in self.translation.inputs
        }
        self._prev: dict[str, set[tuple[int, ...]]] = {}
        self._snapshot_next = True
        self._sticky: IncrementalError | None = None
        self._workdir: Path | None = None
        self._stage: str | None = None
        self._cache_run_totals: dict | None = None
        self._profile_data: dict | None = None
        self._profile_costs: dict[str, dict] = {}
        self._rule_counts: dict[str, int] | None = None
        self._daemon_mode = _daemon_enabled()
        # The last one-shot run's process as its wait read it (DESIGN 20.64).
        self._engine: _EngineProcess | None = None

    def _process_limit(self) -> int:
        limit = _memory_limit()
        if self._memory_limit_bytes is not None:
            limit = min(limit, self._memory_limit_bytes)
        return 0 if limit == float("inf") else int(limit)

    # -- protocol -----------------------------------------------------------

    def stage_hint(self, stage: str | None) -> None:
        """The owning stage's name, probed and passed by the incremental layer.

        The daemon pool is keyed on it, so every instance of one stage shares
        one resident engine across rule edits and forks.  An instance that
        never receives a hint stays on the one-shot path: a daemon that
        cannot be shared would multiply per instance instead of per stage.
        """

        self._stage = stage or "(base)"

    def _record_cache_run(self, run: dict) -> None:
        """Account for completed engine executions in this stage's current run.

        Restructure can advance a stage more than once. Retaining only the
        last reload hid earlier work; a no-op saturate must not count it twice.
        Optional counters stay absent when an older engine did not measure them.
        """

        if self._cache_run_totals is None:
            self._cache_run_totals = {"runs": 0}
        total = self._cache_run_totals
        total["runs"] += 1
        for key in (
            "strata", "units", "hits", "misses", "disk_hits", "cutoff_hits",
            "contribution_hits", "contribution_misses", "contribution_disk_hits",
            "contribution_rows_loaded", "contribution_rows_cached", "rules_evaluated",
            "rows_loaded", "rows_cached", "planning_micros", "execution_micros",
            "compile_micros", "build_micros", "settle_micros", "materialized_rows",
            "total_micros", "cache_micros", "output_micros", "disk_sweep_micros",
            "disk_sweeps", "disk_sweep_skips", "disk_files_examined",
            "disk_files_removed", "disk_bytes_removed",
            "disk_reads", "disk_read_bytes", "disk_written_bytes", "disk_shared_states",
        ):
            if key in run:
                total[key] = total.get(key, 0) + run[key]
        total["resident_bytes"] = max(
            total.get("resident_bytes", 0), run.get("resident_bytes", 0)
        )
        total["peak_memory_bytes"] = max(
            total.get("peak_memory_bytes", 0), int(run.get("peak_memory_bytes") or 0)
        )

    def _cache_cost_report(self, top: int = 8) -> dict[str, object]:
        """This stage run's engine accounting, in the ``stratum_cache`` block its readers know.

        Merged into the stage's cost block by the incremental layer.  The
        engine keeps no stage cache since flowlog-interp ``ee475b2`` (DESIGN
        20.108): ``hits`` stays 0, ``misses`` counts the strata computed, and
        the times are the engine's own -- ``planning_s``, ``compile_s`` (the
        embedded block), ``build_s`` (the dataflow), ``execution_s``,
        ``settle_s`` and ``total_s`` for the whole native run; ``peak_memory_mib``
        is the largest peak the engine measured of itself and
        ``materialized_rows`` the rows its dataflows settled.  The cache
        counters and ``resident_mib`` (cache occupancy) remain for the accounting
        of the cached engines before it and read 0 now.  ``runs`` counts completed
        engine executions with returned measurements.
        """

        if self._cache_run_totals is None:
            return {}
        run = self._cache_run_totals
        return {
            "stratum_cache": {
                "runs": run["runs"],
                "strata": run.get("strata", 0),
                "units": run.get("units", 0),
                "hits": run.get("hits", 0),
                "misses": run.get("misses", 0),
                "disk_hits": run.get("disk_hits", 0),
                "cutoff_hits": run.get("cutoff_hits", 0),
                **{
                    key: run[key] for key in (
                        "contribution_hits", "contribution_misses", "contribution_disk_hits",
                        "contribution_rows_loaded", "contribution_rows_cached", "rules_evaluated",
                        "disk_sweeps", "disk_sweep_skips", "disk_files_examined",
                        "disk_files_removed", "disk_bytes_removed",
                        "disk_reads", "disk_read_bytes", "disk_written_bytes", "disk_shared_states",
                    ) if key in run
                },
                "rows_loaded": run.get("rows_loaded", 0),
                "rows_cached": run.get("rows_cached", 0),
                "planning_s": round(run.get("planning_micros", 0) / 1e6, 3),
                "execution_s": round(run.get("execution_micros", 0) / 1e6, 3),
                **{
                    label: round(run[key] / 1e6, 3)
                    for label, key in (
                        ("total_s", "total_micros"), ("cache_s", "cache_micros"),
                        ("output_s", "output_micros"), ("disk_sweep_s", "disk_sweep_micros"),
                        ("compile_s", "compile_micros"), ("build_s", "build_micros"),
                        ("settle_s", "settle_micros"),
                    ) if key in run
                },
                **({"materialized_rows": run["materialized_rows"]} if "materialized_rows" in run else {}),
                **({"peak_memory_mib": round(run["peak_memory_bytes"] / (1024 * 1024), 1)}
                   if run.get("peak_memory_bytes") else {}),
                "resident_mib": round(
                    run.get("resident_bytes", 0) / (1024 * 1024), 1
                ),
            }
        }

    def cost_report(self, top: int = 8) -> dict[str, object]:
        report = self._cache_cost_report(top)
        if self._profile_data is not None:
            report["flowlog_profile"] = self._profile_data
            report["hottest"] = sorted(
                self._profile_costs.values(), key=lambda row: -row["seconds"]
            )[:max(top, 0)]
        crossed = self._cross_join_report(top)
        if crossed:
            report["cross_joins"] = crossed
        return report

    def _relation_rows(self, relation: str) -> int | None:
        """Rows of a stage input as offered, or of a head in the last fixpoint."""

        if relation in self._edb:
            return len(self._edb[relation])
        rows = self._prev.get(relation)
        return None if rows is None else len(rows)

    def _cross_join_report(self, top: int = 8) -> list[dict[str, object]]:
        """Clauses whose positive parts share no variable, sized on this input.

        The engine forms every combination of such parts before any comparison
        runs, and the image's engine profiles rules only on request
        (``RLCRAFTER_FLOWLOG_PROFILE=1``, DESIGN 2.14), so this is the
        learner's standing view of that cost (the 2026-10-14 `control_return` product
        cost 63 minutes and was invisible).  A part's size is its largest
        relation; ``combinations`` is the product over parts, counting an
        unsized head (one that a timed-out run never produced) as 1.  Reported
        when that reaches ``_CROSS_JOIN_REPORT`` and multiplies the largest
        part at least twofold, so a one-row guard is not named.
        """

        found = []
        for rule, parts in self.translation.cross_joins:
            sized = [
                [{"relation": relation, "rows": self._relation_rows(relation)}
                 for relation in part]
                for part in parts
            ]
            sizes = [
                max((row["rows"] for row in part if row["rows"] is not None), default=None)
                for part in sized
            ]
            known = [size for size in sizes if size is not None]
            if not known:
                continue
            combinations = 1
            for size in known:
                combinations *= size
            if combinations < _CROSS_JOIN_REPORT or combinations < 2 * max(known):
                continue
            found.append({
                "rule": rule.identifier, "source": rule.source, "line": rule.line,
                "head": rule.head.relation, "text": rule.text[:240],
                "parts": sized, "combinations": combinations,
            })
        found.sort(key=lambda row: -row["combinations"])
        return found[:max(top, 0)]

    def _read_profile(self, out_dir: Path) -> None:
        """Read a bounded, atomic native snapshot without walking partial facts."""
        path = out_dir / "rule-profile.json"
        try:
            if path.stat().st_size > 2_000_000:
                return
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        counted: set[int] = set()
        for field in ("hottest", "most_records"):
            translated = []
            for row in raw.get(field, ()):
                line = row.get("line")
                rule = self.translation.rule_sources.get(line)
                if rule is None:
                    continue
                row = {
                    **row, "rule": rule.identifier, "source": rule.source,
                    "source_line": rule.line, "head": rule.head.relation,
                    "text": rule.text[:240], "measurement": "native_operator",
                }
                translated.append(row)
                if line not in counted:
                    counted.add(line)
                    total = self._profile_costs.setdefault(rule.identifier, {
                        "rule": rule.identifier, "source": rule.source,
                        "line": rule.line, "head": rule.head.relation,
                        "text": rule.text[:240], "seconds": 0.0,
                        "native_operator_seconds": 0.0,
                        "operator_records": 0, "activations": 0,
                        "measurement": "native_operator",
                    })
                    seconds = float(row.get("seconds") or 0.0)
                    total["seconds"] += seconds
                    total["native_operator_seconds"] += seconds
                    total["operator_records"] += int(row.get("operator_records") or 0)
                    total["activations"] += int(row.get("activations") or 0)
                    total["recursive"] = bool(total.get("recursive")) or bool(row.get("recursive"))
            raw[field] = translated
        for field in ("operators", "last_observed_active"):
            for row in raw.get(field, ()):
                rule = self.translation.rule_sources.get(row.get("rule_line"))
                if rule is not None:
                    row.update(rule=rule.identifier, head=rule.head.relation,
                               source=rule.source, source_line=rule.line)
        self._profile_data = raw

    # Rows per concurrent encoding or decoding job.
    _CHUNK = 65_536

    def push(self, facts: Iterable[Fact]) -> None:
        """Offer input rows: encoded concurrently per relation chunk.

        A stage offers every visible row on every turn (8.8 M on o1/dd), and
        encoding them on one thread cost 14-19 s per stage (2026-10-15).  A
        refused row is named in offering order, as a single pass would.
        """
        from ..pipeline.parallel import ordered_map

        groups: dict[str, list] = {}
        for relation, values in self._checked(facts):
            rows = groups.get(relation)
            if rows is None:
                if relation not in self._edb:
                    raise IncrementalError(
                        f"pushed relation {relation!r} is not an input of this "
                        f"stage; inputs are {sorted(self._edb)}"
                    )
                rows = groups[relation] = []
            rows.append(values)
        chunk = self._CHUNK
        units = [(relation, start) for relation, rows in groups.items()
                 for start in range(0, len(rows), chunk)]
        encode = self.codec.encode

        def encoded(unit):
            relation, start = unit
            expected = self.translation.inputs[relation]
            cells = []
            for values in groups[relation][start:start + chunk]:
                if len(values) != expected:
                    raise IncrementalError(
                        f"pushed {relation!r} row has {len(values)} value(s), "
                        f"declared arity is {expected}"
                    )
                row = []
                for value in values:
                    if value is not None and not isinstance(value, (str, int, bool)):
                        raise IncrementalError(
                            f"pushed {relation!r} value {value!r} is not a rule-language "
                            "scalar (string, integer, boolean or null)"
                        )
                    row.append(encode(value))
                cells.append(tuple(row))
            return relation, cells

        try:
            for relation, cells in ordered_map(encoded, units):
                self._edb[relation].update(cells)
        except IncrementalError:
            for unit in units:  # the first refusal in offering order
                encoded(unit)
            raise

    def saturate(
        self, *, max_new_facts: int | None = None
    ) -> tuple[Fact, ...]:
        self.check_evaluation_deadline()
        if self._sticky is not None:
            raise self._sticky
        # Every turn runs the engine; whether anything is recomputed is the
        # engine's own cache's decision (--cache-dir), never a Python skip.
        current = self._run()

        retracted = [
            (relation, row)
            for relation, rows in self._checked(self._prev.items())
            for row in self._checked(rows - current.get(relation, set()))
        ]
        snapshot = self._snapshot_next
        if retracted:
            offending = [
                (relation, row)
                for relation, row in self._checked(retracted)
                if relation not in self.translation.aggregate_cone
            ]
            if offending:
                relation, row = offending[0]
                values = tuple(self.codec.decode(cell) for cell in row)
                error = IncrementalError(
                    f"retracted {relation}{values!r} during an add-only stage "
                    "turn: a fact that had been derived stopped holding; the "
                    "stage's rules are non-monotone outside an aggregate"
                )
                self._sticky = error
                raise error
            # A moved aggregate value is a replacement: report the complete
            # snapshot so consumers re-read the group rather than believing
            # the old value still holds.
            snapshot = True

        previous = self._prev
        fresh = {
            relation: rows - previous[relation] if relation in previous else rows
            for relation, rows in self._checked(current.items())
        }
        genuinely_new = sum(len(rows) for rows in fresh.values())
        if max_new_facts is not None and genuinely_new > max_new_facts:
            raise IncrementalError(
                f"stage derived {genuinely_new} new fact(s), exceeding the "
                f"budget of {max_new_facts}"
            )
        landed = current if snapshot else fresh
        self._prev = current
        self._snapshot_next = False
        return tuple(self._decoded(landed))

    def _decoded(self, landed: dict[str, set[tuple[int, ...]]]) -> Iterator[Fact]:
        """Rows in (relation, row) order, sorted and decoded per relation concurrently.

        One global sort and decode of every derived row cost up to 27 s per
        stage on o1/dd (2026-10-15); sorted relations of sorted rows are the
        same sequence.
        """
        from ..pipeline.parallel import ordered_map

        table = self.codec._decode
        handles = _HANDLE_BASE

        def decoded(relation):
            rows = []
            for row in sorted(self._checked(landed[relation])):
                cells = []
                for cell in row:
                    if cell >= handles:
                        try:
                            cell = table[cell]
                        except KeyError:
                            raise IncrementalError(
                                f"flowlog-interp returned handle cell {cell} that this "
                                "process never encoded; the translation and the engine "
                                "disagree about the value domain"
                            ) from None
                    cells.append(cell)
                rows.append((relation, tuple(cells)))
            return rows

        for rows in ordered_map(decoded, sorted(relation for relation, rows in landed.items() if rows)):
            yield from rows

    def fixpoint_rows(self, relation: str):
        """This stage's complete current rows for one of its head relations.

        The incremental layer's witness re-join prefers this over the
        append-only knowledge view: a batch engine recomputes each turn from
        scratch, so after an exempted aggregate-cone retraction the view holds
        generations this fixpoint no longer derives, and a negation checked
        against those would refuse a fact the rules genuinely derive now.
        """

        self.check_evaluation_deadline()
        rows = self._prev.get(relation)
        if rows is None:
            return None
        return tuple(
            tuple(self.codec.decode(cell) for cell in row)
            for row in self._checked(sorted(self._checked(rows)))
        )

    # -- deadline hooks (probed by the incremental layer and the scheduler) --

    def _checked(self, items):
        return budget.checked(items, check_deadline=self.check_evaluation_deadline)

    @classmethod
    @contextmanager
    def evaluation_scope(cls):
        # The program's open window when there is one; the default otherwise.
        held = budget.deadline()
        deadline = held if held is not None else monotonic() + _pipeline_timeout()
        outer = _PIPELINE_DEADLINE.get()
        token = _PIPELINE_DEADLINE.set(
            deadline if outer is None else min(outer, deadline)
        )
        try:
            yield
        finally:
            _PIPELINE_DEADLINE.reset(token)

    @classmethod
    def check_evaluation_deadline(cls) -> None:
        budget.check()
        if cls._remaining() <= 0:
            raise PipelineTimeout(
                "flowlog-interp evaluation exceeded the pipeline budget "
                f"({_budget_text()})"
            )

    @classmethod
    def _remaining(cls) -> float:
        deadline = _PIPELINE_DEADLINE.get()
        if deadline is None:
            # Under a program window that window is the whole bound; the
            # default applies only to a direct caller that opened none.
            return budget.remaining() if budget.window() is not None else _pipeline_timeout()
        return min(deadline - monotonic(), budget.remaining())

    # -- running the engine --------------------------------------------------

    def _binary(self) -> Path:
        override = os.environ.get("RLCRAFTER_FLOWLOG_INTERP_BIN", "").strip()
        binary = Path(override) if override else _DEFAULT_BINARY
        if not binary.is_file():
            raise IncrementalError(
                f"the flowlog-interp engine binary is missing at {binary}; "
                "build it with: cargo build --release (in "
                "rlcrafter/backend/flowlog-interp), or point RLCRAFTER_FLOWLOG_INTERP_BIN "
                "at an existing build"
            )
        return binary

    def _run(self) -> dict[str, set[tuple[int, ...]]]:
        binary = self._binary()
        if self._daemon_mode and self._stage is not None:
            return self._run_daemon(binary)
        return self._run_once(binary)

    def _write_facts(self, facts_dir: Path) -> None:
        # Rows are written sorted, so identical inputs are identical bytes —
        # which is also what the daemon's content-hashed cache keys need.
        # Each relation's file is sorted and written by its own worker.
        from ..pipeline.parallel import ordered_map

        def write(relation):
            spelled = self.translation.relation_names.get(relation, relation)
            rows = sorted(self._checked(self._edb[relation]))
            with open(facts_dir / f"{spelled}.facts", "w") as handle:
                handle.writelines(
                    ",".join(map(str, row)) + "\n" for row in self._checked(rows)
                )

        for _written in ordered_map(write, list(self.translation.inputs)):
            pass
        for seed, (_, rows) in self._checked(self.translation.seeds.items()):
            with open(facts_dir / f"{seed}.facts", "w") as handle:
                for row in self._checked(rows):
                    handle.write(",".join(str(cell) for cell in row) + "\n")

    def _read_results(self, out_dir: Path) -> dict[str, set[tuple[int, ...]]]:
        from ..pipeline.parallel import ordered_map

        def read_relation(relation):
            spelled = self.translation.relation_names.get(relation, relation)
            path = out_dir / "csvs" / f"{spelled}.csv"
            rows: set[tuple[int, ...]] = set()
            if path.is_file():
                with open(path) as handle:
                    for line in self._checked(handle):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rows.add(
                                tuple(
                                    int(cell.strip())
                                    for cell in line.split(",")
                                )
                            )
                        except ValueError as error:
                            raise IncrementalError(
                                f"flowlog-interp wrote a malformed row for "
                                f"{relation!r}: {line!r}"
                            ) from error
            return relation, rows

        return dict(ordered_map(read_relation, self.translation.heads))

    def _stage_files(self) -> tuple[Path, Path, Path]:
        """This instance's program, facts and output paths, freshly written.

        One workdir per backend instance, for the one-shot engine and the
        daemon alike: a daemon reload names these paths, so instances of one
        stage never overwrite each other's inputs.
        """

        self.check_evaluation_deadline()
        if self._workdir is None:
            self._workdir = Path(
                tempfile.mkdtemp(prefix="rlcrafter-flowlog-interp-", dir=os.environ.get("RLCRAFTER_FLOWLOG_TMPDIR"))
            )
            # Removed when this instance dies, and at exit (weakref.finalize,
            # by path, so the registration keeps no backend alive).  Until
            # 2026-10-18 this was an atexit registration alone, and a native
            # process that lived for a day kept the workdir of every backend
            # of every evaluation it ran: 34,821 under one campaign's
            # state/tmp, 111 GiB in 33 million files (DESIGN 20.30);
            # 2026-08-27 had measured
            # 541 of them from a pool restarting every round.  A SIGKILL still
            # leaks the live instances', the one case a process cannot fix
            # from inside itself.
            weakref.finalize(self, shutil.rmtree, str(self._workdir), ignore_errors=True)
        # Rewritten every run: what runs is always the translation this
        # instance holds.
        program_path = self._workdir / "program.dl"
        program_path.write_text(self.translation.program_text)
        facts_dir = self._workdir / "facts"
        out_dir = self._workdir / "out"
        for stale in (facts_dir, out_dir):
            shutil.rmtree(stale, ignore_errors=True)
        facts_dir.mkdir()
        out_dir.mkdir()
        self._write_facts(facts_dir)
        return program_path, facts_dir, out_dir

    def derived_by_rule(self) -> dict[str, int] | None:
        """Rows each clause derives in the last run's fixpoint, from the engine.

        ``None`` when this program does not count (eager witnesses) or no run
        has reported its size table.
        """

        return None if self._rule_counts is None else dict(self._rule_counts)

    def _read_rule_counts(self, out_dir: Path) -> None:
        """Per-clause row counts from the size table the engine writes."""

        translation = self.translation
        if not translation.counted:
            self._rule_counts = None
            return
        try:
            table = (out_dir / "csvs" / "size.txt").read_text()
        except OSError:
            self._rule_counts = None
            return
        sizes: dict[str, int] = {}
        for line in table.splitlines():
            name, separator, rest = line.partition(":")
            if not separator:
                continue
            count = rest.strip().rstrip(")").rsplit(",", 1)[-1].strip()
            if count.isdigit():
                sizes[name.strip()] = int(count)
        counts = dict(translation.ground_counts)
        for spelled, clause in translation.head_counts.items():
            counts[clause] = sizes.get(spelled, 0)
        for tag, clause in translation.rule_tags.items():
            counts[clause] = sizes.get(tag, 0)
        self._rule_counts = counts

    def _read_cache_stats(self, out_dir: Path) -> None:
        """The engine's accounting for a finished one-shot run, when it left one (``_run_stats``)."""

        run = _run_stats(out_dir)
        if run is not None:
            self._record_cache_run(run)

    def _run_once(self, binary: Path) -> dict[str, set[tuple[int, ...]]]:
        program_path, facts_dir, out_dir = self._stage_files()

        remaining = self._remaining()
        if remaining <= 0:
            self.check_evaluation_deadline()
        limit = self._process_limit()

        workers = str(get_limit("concurrency.flowlog_workers"))
        command = [
            str(binary),
            "-p", str(program_path),
            "-f", str(facts_dir),
            "-c", str(out_dir),
            "-w", workers,
            "--fat-mode",
            *_cache_arguments(),
        ]
        if _profile_enabled():
            command.extend(["--profile-json", str(out_dir / "rule-profile.json")])
        if limit:
            # The CLI accepts MiB; the process guard retains the exact byte
            # limit for callers that requested a non-integral number of MiB.
            command.extend(
                ["--memory-limit-mib", str((limit + 1024**2 - 1) // 1024**2)]
            )
        self._engine = None
        # A memory end of this run, raised once the profile below is read, so
        # its report names the rules that filled the process (DESIGN 20.64).
        stopped: BaseException | None = None
        try:
            # The run is this evaluation's own FlowLog process: its wait ticks
            # the budget and the memory watch about once a second, and the
            # process's memory counts as the evaluation's (``_wait_engine``,
            # DESIGN 20.63).
            with subprocess.Popen(
                _engine_command(command, limit),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_engine_environment(program_path.parent),
            ) as process:
                self._engine = _EngineProcess(process.pid, limit, self._stage)
                stdout, stderr = _wait_engine(process, remaining, self._stage, self._engine, self._cancelled)
            completed = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        except _ResidentLimit as limited:
            stopped = limited
        except MemoryExhausted as error:
            # The container's soft limit or the native process's own limit,
            # raised by a tick of the wait, which ended this run's process.
            stopped = error
        except subprocess.TimeoutExpired as error:
            stopped = error
        finally:
            self._read_profile(out_dir)
        if isinstance(stopped, subprocess.TimeoutExpired):
            # The deadline is what noticed; it is rarely what happened.  A
            # panic inside a defined function kills one timely worker, and
            # above `-w 1` that death never reaches main (measured 2026-09-07:
            # at `-w 1` the same panic exits 101 in 16.8s and decodes to the
            # author's line; at `-w 2` the process never exits and only the
            # budget fires), so the panic hook's own report sits in what we
            # captured while the run waits out the whole budget.  Ask the
            # classifier before blaming the clock: "the budget" is a true
            # sentence in the wrong vocabulary (recurring lesson 3) and sends
            # the author of the block hunting a slow rule instead of their
            # own panicking line.  A signal death says nothing here -- the
            # kill was ours -- so only the text may speak.
            fault = self._recognize(_merged_output(stopped.stdout, stopped.stderr), False)
            if fault is not None:
                raise fault from stopped
            raise PipelineTimeout(
                "flowlog-interp evaluation exceeded the pipeline budget "
                f"({_budget_text()})"
            ) from stopped
        if isinstance(stopped, _ResidentLimit):
            raise self._memory_error("memory_limit") from None
        if isinstance(stopped, MemoryExhausted):
            raise self._with_report(stopped, getattr(stopped, "limit", None) or "soft_limit")
        if completed.returncode != 0:
            raise self._classify(completed)
        self._note_run(out_dir)
        self._read_cache_stats(out_dir)
        self._read_rule_counts(out_dir)
        return self._read_results(out_dir)

    def _note_run(self, out_dir: Path) -> None:
        """A finished FlowLog run's own size and the rules that sent the most rows, in the evaluation's memory sample.

        DESIGN 20.65: what a stage costs is read before it fails, not only in
        the report of a run a limit ends (20.64). A run the wait never read
        (under a second) is not kept; its size is too small to matter. With
        how many of the stage's units the engine loaded from its stage cache
        and how many it computed (DESIGN 20.66): a run that loaded every unit
        measures loading, not what deriving the stage costs.
        """

        from ..pipeline.memory import current_watch, gib

        watch, engine = current_watch(), self._engine
        if watch is None or engine is None or not engine.peak:
            return
        profile = self._profile_data or {}
        fields = ("rule", "source", "source_line", "head", "operator_records", "seconds")
        rules = [{key: row[key] for key in fields if row.get(key) is not None}
                 for row in (profile.get("most_records") or ())[:3] if isinstance(row, dict) and row.get("rule")]
        record = engine.record()
        watch.note_flowlog_run(dict(
            stage=self._stage, seconds=record["seconds"],
            peak_resident=gib(engine.peak), peak_resident_bytes=engine.peak,
            peak_mapped=gib(engine.peak_mapped), peak_mapped_bytes=engine.peak_mapped,
            given_rows=sum(len(rows) for rows in self._edb.values()), rules=rules,
            cache=_cache_counts(out_dir)))

    def _run_daemon(self, binary: Path) -> dict[str, set[tuple[int, ...]]]:
        daemon = _daemon_for(self._stage, binary, self._remaining())
        # This instance's own files, named in the request: the daemon serves
        # evaluations concurrently, and nothing here is shared but the cache.
        program_path, facts_dir, out_dir = self._stage_files()
        log_offset = daemon.log_size()
        limit = self._process_limit()
        from ..pipeline.memory import waiting_on

        try:
            # The daemon's memory is the container's: while this request
            # runs, the evaluation's share of it counts as the evaluation's
            # (DESIGN 20.63).
            with waiting_on(daemon.process.pid, stage=self._stage, shared=True):
                reply = daemon.request(
                    "evaluate",
                    timeout=self._remaining(),
                    program={"path": str(program_path)},
                    inputs={"facts": str(facts_dir)},
                    output={"csvs": str(out_dir)},
                    options={
                        "cache": bool(_cache_dir()),
                        **({"profile_path": str(out_dir / "rule-profile.json")}
                           if _profile_enabled() else {}),
                        **({"memory_limit_bytes": limit} if limit else {}),
                    },
                )
        except TimeoutError as error:
            # A reload past the budget is a runaway evaluation -- unless the
            # log already says otherwise.  A panicking defined function hangs
            # a reload exactly as it hangs a one-shot run, and the daemon's
            # log carries the same report, so read it before blaming the
            # clock; the one-shot path makes the identical distinction.
            fault = self._recognize(_merged_output("", daemon.log_since(log_offset)), False)
            # The in-memory layer dies with the daemon either way, which is
            # correct: what filled it last is the derivation that outgrew the
            # budget, or the one that panicked.  The on-disk store keeps only
            # units that finished.
            daemon.kill()
            if fault is not None:
                raise fault from error
            raise PipelineTimeout(
                "flowlog-interp evaluation exceeded the pipeline budget "
                f"({_budget_text()})"
            ) from error
        except _DaemonSilent as error:
            # The daemon aborted mid-reload; its log slice carries the
            # panic or allocation failure, so the one-shot classifier
            # answers in the vocabulary of the fault, not the socket.
            raise self._classify_daemon(
                daemon, log_offset, str(error)
            ) from error
        except OSError as error:
            raise self._classify_daemon(
                daemon, log_offset, str(error)
            ) from error
        finally:
            self._read_profile(out_dir)
        if not reply.get("ok", False):
            raise self._classify_daemon(
                daemon, log_offset, str(reply.get("error") or "")
            )
        run = reply.get("run")
        if isinstance(run, dict):
            self._record_cache_run(run)
        self._read_rule_counts(out_dir)
        return self._read_results(out_dir)

    def _classify_daemon(
        self, daemon: _StratumDaemon, log_offset: int, detail: str
    ) -> Exception:
        """A failed reload, said through the one-shot classifier.

        The daemon catches a reload panic and answers its payload, but the
        panic hook has already printed the full ``panicked at <file:line>``
        report into the daemon's log — the identical text a one-shot run
        carries on stderr — so the established classification (dialect
        refusals, memory, planner-hole decoding) reads this reload's log
        slice plus the response's own error, and daemon mode invents no
        second failure vocabulary.  A daemon that is still running is
        reported as such -- a failed request against a live daemon is not
        an engine exit, and the message never claims one.
        """

        returncode = daemon.process.poll()
        if returncode is None:
            # A daemon on its way out -- its spawning thread ended and the
            # death signal fired, or a sibling's budget cleanup took its
            # socket -- still polls as running for a moment.  Give it that
            # moment, so "exited" below is said only of a process that has.
            try:
                returncode = daemon.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                returncode = None
        if returncode is not None:
            # A dead daemon serves nobody; drop it so the next run respawns.
            with _DAEMONS_LOCK:
                if _DAEMONS.get(daemon.stage) is daemon:
                    del _DAEMONS[daemon.stage]
        if returncode is not None and daemon.ended_by:
            # The container's soft limit ended it from another evaluation's
            # tick (DESIGN 20.63): this request died with it.  Said as that
            # stop, with this evaluation's own breakdown, never as FlowLog's
            # limit, which did not fire.
            from ..pipeline.memory import sample_now

            ended = MemoryExhausted(
                f"{daemon.ended_by}; this evaluation's request ended with it (stage {daemon.stage})"
            )
            ended.limit = "soft_limit"
            ended.breakdown = sample_now("soft_limit")
            return ended
        text = daemon.log_since(log_offset)
        stderr = "\n".join(part for part in (text, detail) if part)
        if returncode is None:
            # The daemon is alive, so this is a failed REQUEST, not an engine
            # exit, and it must not be spelled as one: until 2026-09-11 this
            # path stamped a made-up return code 101 on the message, and three
            # programs of a 65-function draw cut by the pipeline budget at
            # 1,808 s reached the worker as "flowlog-interp exited with 101:
            # [Errno 2] No such file or directory" -- a true sentence in the
            # wrong vocabulary (recurring lessons 2 and 3).  Read the log
            # slice for a fault it names, exactly as the dead-daemon path
            # does; when it names none, say what is known, and if the budget
            # has run out say that first, because it is the cause.
            merged = _merged_output("", stderr)
            failure = self._recognize(merged, False)
            if failure is None:
                budget = ""
                if self._remaining() <= 0:
                    budget = (
                        "flowlog-interp evaluation exceeded the pipeline budget "
                        f"({_budget_text()}); "
                    )
                # A live daemon whose request failed past the budget is a
                # timeout wearing a socket error: say so in the type as well
                # as the sentence, or the worker reads only the socket.
                failure = (PipelineTimeout if budget else IncrementalError)(
                    f"{budget}the flowlog-interp cache daemon for stage "
                    f"{daemon.stage} (pid {daemon.process.pid}) is still running "
                    f"and this request failed: {merged.strip()[-1500:] or 'no output'}"
                )
        else:
            failure = self._classify(
                subprocess.CompletedProcess(
                    args=[], returncode=returncode, stdout="", stderr=stderr
                )
            )
        if isinstance(failure, MemoryExhausted):
            # Name the stage.  Which stage outgrew the ceiling is the whole
            # actionable content: the worker owns that stage's clauses and can
            # delete or bound the one that diverged, while "a daemon died"
            # names nothing it can edit.
            wrapped = MemoryExhausted(f"{failure} (stage {daemon.stage})")
            for name in ("limit", "breakdown", "flowlog"):
                if hasattr(failure, name):
                    setattr(wrapped, name, getattr(failure, name))
            return wrapped
        return failure

    def _memory_report(self, ended_by: str, *, held: int | None = None, ceiling: int | None = None,
                       requested: int | None = None) -> dict[str, object]:
        """What a FlowLog run a memory limit ended held, and where (DESIGN 20.64).

        The process's own size and growth as its wait read it; the rows each
        rule sent, summed by the relation it derives, and the rules running
        at the end, from the engine's profile snapshot (rewritten every half
        second, so it survives the kill); the rows the stage was given; the
        clauses whose parts share no variable, sized on this input.
        """

        from ..pipeline.memory import gib

        limit = self._process_limit()
        profile = self._profile_data or {}
        fields = ("rule", "source", "source_line", "head", "text", "operator_records", "seconds",
                  "activations", "recursive")
        rules = [{key: row[key] for key in fields if row.get(key) is not None}
                 for row in profile.get("most_records") or () if isinstance(row, dict) and row.get("rule")]
        by_relation: dict[str, dict[str, object]] = {}
        for row in rules:
            entry = by_relation.setdefault(str(row.get("head")), dict(relation=row.get("head"), records=0, rules=0))
            entry["records"] += int(row.get("operator_records") or 0)
            entry["rules"] += 1
        relations = sorted(by_relation.values(), key=lambda entry: -int(entry["records"]))
        active = list({row["rule"]: {key: row.get(key) for key in ("rule", "head", "source", "source_line")}
                       for row in profile.get("last_observed_active") or ()
                       if isinstance(row, dict) and row.get("rule")}.values())
        given = sorted(((name, len(rows)) for name, rows in self._edb.items() if rows), key=lambda item: -item[1])
        return dict(
            schema="rlcrafter.flowlog-memory.v1", stage=self._stage, ended_by=ended_by,
            **({"limit": gib(limit), "limit_bytes": limit,
                "address_space_backstop": gib(_address_space_backstop(limit))} if limit else {}),
            **({"held": gib(held), "held_bytes": held} if held else {}),
            **({"flowlog_limit": gib(ceiling), "flowlog_limit_bytes": ceiling} if ceiling else {}),
            **({"allocation_refused": gib(requested), "allocation_refused_bytes": requested} if requested else {}),
            process=self._engine.record() if self._engine is not None else None,
            relations=relations, rules=rules[:10], active=active[:4],
            profile=(dict(phase=profile.get("phase"), elapsed_seconds=profile.get("elapsed_seconds"),
                          evaluation_complete=profile.get("evaluation_complete")) if profile else
                     dict(read=False, why="FlowLog left no profile snapshot (RLCRAFTER_FLOWLOG_PROFILE=0, or the run "
                                          "ended before its first)")),
            inputs=dict(relations=len(given), rows=sum(count for _, count in given),
                        largest=[dict(relation=name, rows=count) for name, count in given[:12]]),
            cross_joins=self._cross_join_report(5),
            note=("ended_by names the limit that ended the run: memory_limit (the process's resident size reached "
                  "the memory limit, read once a second), flowlog_limit (FlowLog's own count of what it holds passed "
                  "the same limit), address_space (an allocation would have passed the address-space backstop), "
                  "kernel (the kernel's out-of-memory killer), soft_limit (the container's soft limit), "
                  "pipeline_memory (the native process's own limit). process: the FlowLog process's resident, peak "
                  "and mapped sizes and its growth. active: the rules whose operators were running at the end; what "
                  "an operator is still producing is held there and not yet sent. relations and rules: the rows "
                  "FlowLog's rules had sent through their operators when it ended (intermediate join results, "
                  "duplicates and retractions included; not distinct facts), by the relation each rule derives, from "
                  "the engine's profile at most half a second before the end, its 16 rules that had sent the most; a "
                  "rule's rows are held in the indexes of the joins that read them. inputs: the rows the stage was "
                  "given. cross_joins: clauses whose parts share no variable, sized on this input."),
        )

    def _memory_error(self, ended_by: str, *, held: int | None = None, ceiling: int | None = None,
                      requested: int | None = None) -> MemoryExhausted:
        """A FlowLog run a memory limit ended, said as the limit that fired and what the process held (DESIGN 20.64).

        Until 2026-10-24 every signal death was "died under the 128 GiB
        ceiling; the stage's rules derived more than the run allows", while
        the process died at 73 GiB resident on the address-space rlimit, and
        nothing said what it held.
        """

        from ..pipeline.memory import gib

        limit = self._process_limit()
        setting = "optimization.memory_mib" if limit == self._memory_limit_bytes else "RLCRAFTER_MEMORY_MAX"
        engine = self._engine
        stage = self._stage or "(base)"
        size = (f"{gib(engine.resident)} resident (peak {gib(engine.peak)}, {gib(engine.mapped)} mapped) after "
                f"{engine.record()['seconds']} s" if engine is not None and engine.resident else "an unread size")
        if ended_by == "memory_limit" and engine is not None:
            text = (f"out of memory: the FlowLog process of stage {stage} reached {gib(engine.resident)} resident, "
                    f"at its memory limit of {gib(limit)} ({setting}), and was ended after "
                    f"{engine.record()['seconds']} s (peak {gib(engine.peak)}, {gib(engine.mapped)} mapped)")
        elif ended_by == "flowlog_limit":
            text = (f"out of memory: FlowLog stopped stage {stage} when it held {gib(held)}, more than its memory "
                    f"limit of {gib(ceiling)} ({setting}); its process was {size}")
        elif ended_by == "address_space":
            wanted = f"{gib(requested)} more" if requested else "more memory"
            text = (f"out of memory: the FlowLog process of stage {stage} could not allocate {wanted}: its address "
                    f"space would have passed the {gib(_address_space_backstop(limit))} backstop (twice the "
                    f"{gib(limit)} memory limit, {setting}, and 32 GiB); it held {size}")
        else:
            text = (f"out of memory: the kernel's out-of-memory killer ended the FlowLog process of stage {stage} "
                    f"(the container reached its memory limit); it held {size}")
        report = self._memory_report(ended_by, held=held, ceiling=ceiling, requested=requested)
        return _with_breakdown(MemoryExhausted(f"{text}. {_report_brief(report)}"), report)

    def _with_report(self, error: MemoryExhausted, ended_by: str) -> MemoryExhausted:
        """A memory stop raised by a tick of the wait (the soft limit, the native process's limit), with the report of
        the FlowLog run it ended (DESIGN 20.64)."""

        from ..pipeline.memory import current_watch

        report = self._memory_report(ended_by)
        text = str(error).rstrip()
        error.args = (f"{text}{' ' if text.endswith('.') else '. '}{_report_brief(report)}",)
        error.flowlog = report
        watch = current_watch()
        if watch is not None:
            watch.flowlog_report = report
        return error

    def _classify(self, completed: subprocess.CompletedProcess) -> Exception:
        # The engine logs through tracing with color on, so its stderr carries
        # raw ANSI escapes -- which then sat verbatim inside JSON tool results
        # (measured 2026-08-27: every panic a worker was handed embedded
        # `\x1b[2m...` sequences around the timestamps).
        merged = _merged_output(completed.stdout, completed.stderr)
        fault = self._recognize(merged, completed.returncode < 0)
        if fault is not None:
            return fault
        if completed.returncode < 0:
            # A signal no memory limit sent (DESIGN 20.64): said as the signal.
            try:
                name = f"{signal.Signals(-completed.returncode).name} ({-completed.returncode})"
            except ValueError:
                name = f"signal {-completed.returncode}"
            engine = self._engine
            held = ""
            if engine is not None and engine.resident:
                from ..pipeline.memory import gib
                held = f" while it held {gib(engine.resident)} resident"
            return IncrementalError(
                f"the FlowLog process of stage {self._stage or '(base)'} died on {name}{held}; no memory limit "
                f"ended it: {merged.strip()[-1500:] or 'no output'}"
            )
        return IncrementalError(
            "flowlog-interp exited with "
            f"{completed.returncode}: {merged.strip()[-1500:] or 'no output'}"
        )

    def _recognize(self, merged: str, died_on_signal: bool) -> Exception | None:
        """The fault this output names, or None when it names none.

        Split out of `_classify` on 2026-09-07 so the budget path can ask the
        same question.  A run that outgrew the budget and a run that printed a
        panic and then hung are indistinguishable from the outside -- both
        end at the deadline -- and only the output tells them apart, so the
        two paths must read it through one vocabulary or the same fault gets
        two names (recurring lesson 5).
        """
        exceeded = re.search(
            r"the evaluation holds (\d+) bytes, more than its memory ceiling of (\d+)",
            merged,
        )
        if exceeded:
            held, ceiling = (int(value) for value in exceeded.groups())
            return self._memory_error("flowlog_limit", held=held, ceiling=ceiling)
        # Each memory end said as the limit that fired (DESIGN 20.64): an
        # allocation the address-space backstop refused, or the kernel's
        # out-of-memory killer; any other signal is not a memory limit.
        refused = re.search(r"memory allocation of (\d+) bytes failed", merged)
        if refused or (died_on_signal and "allocat" in merged.lower()):
            return self._memory_error("address_space", requested=int(refused.group(1)) if refused else None)
        if died_on_signal and self._engine is not None and self._engine.killed_by_kernel():
            return self._memory_error("kernel")
        if "an embedded Rust block does not compile" in merged:
            locations = []
            for found in re.finditer(r"--> line (\d+) of the block", merged):
                line = int(found.group(1))
                for first, last, definition in self.translation.functions:
                    if first <= line <= last:
                        location = f"function {definition.name} ({definition.identifier}), line {line - first + 1}"
                        if location not in locations:
                            locations.append(location)
            errors = re.findall(r"(?m)^error(?:\[[^\]\n]+\])?: (.+)$", merged)
            types = re.findall(r"expected `[^`]+`, found `[^`]+`", merged)
            details = "; ".join(dict.fromkeys([*errors, *types]))
            return FunctionError(
                f"{'; '.join(locations) or 'the generated Rust helper block'} does not compile: "
                f"{details or 'rustc refused the embedded block'}"
            )
        for marker in (
            "computed value",
            "arithmetic over a non-integer",
            "ordered comparison over a non-integer",
            "divisor must not be zero",
            "operands must be nonnegative",
            "shift count must be nonnegative",
            "width must be at least 1",
            "is beyond the engine's 128-bit cells",
            "neither an integer in the engine's range",
        ):
            if marker in merged:
                return FunctionError(
                    f"a computed term refused during evaluation: "
                    f"{_panic_line(merged, marker)}"
                )
        inside = self._function_panic(merged)
        if inside is not None:
            return inside
        for marker, label in (
            ("not stratifiable", "the stage program is not stratifiable"),
            ("unsafe var", "a negated atom is unsafe"),
            ("can't parse program", "the generated program did not parse"),
            ("expected", "an input row did not match its declared arity"),
        ):
            if marker in merged:
                return IncrementalError(
                    f"flowlog-interp refused the stage: {label}: "
                    f"{_panic_line(merged, marker)}"
                )
        panic = _engine_panic(merged)
        if panic is not None:
            return IncrementalError(self._planner_fault(*panic))
        return None

    def _function_panic(self, merged: str) -> FunctionError | None:
        """A panic inside a defined function, said as a line of that function.

        The current engine reports the embedded block's line explicitly.
        Older engines report a source-file panic. Both are mapped through the
        translation's module table onto the author's function and line.
        """

        if not self.translation.functions:
            return None
        diagnostic = re.search(
            r"embedded function (\w+) panicked at line (\d+) of its block: ([^\n]*)", merged
        )
        if diagnostic:
            line = int(diagnostic.group(2))
            message = diagnostic.group(3).split(f" [function {diagnostic.group(1)}]", 1)[0]
        else:
            panic = _engine_panic(merged)
            if panic is None:
                return None
            location, message = panic
            match = re.search(r"(?:module|block)(?:\.[^/:]+)?\.rs:(\d+):(\d+)$", location)
            if match is None:
                return None
            line = int(match.group(1))
        for first, last, definition in self.translation.functions:
            if first <= line <= last:
                callers = [
                    _where(rule)
                    for rule in self.program.rules
                    if any(
                        call.definition is not None
                        and call.definition.identifier == definition.identifier
                        for atom in (rule.head, *rule.body)
                        for term in atom.terms
                        for call in _calls_in(term)
                    )
                ]
                named = ", ".join(callers[:4]) + (
                    f" and {len(callers) - 4} more" if len(callers) > 4 else ""
                )
                return FunctionError(
                    f"function {definition.name} ({definition.identifier}) "
                    f"panicked at line {line - first + 1} of its definition: "
                    f"{message or 'panic'}. A panic refuses every row that "
                    f"reaches the call; it is called by {named or 'no clause'}. "
                    "Guard the condition in the function or in the clause"
                )
        return None

    def _planner_fault(self, location: str, message: str) -> str:
        """An engine-internal panic, said in the caller's vocabulary.

        The dialect limits above each name the clause they refuse; a planner
        or executor hole reached the model as the raw envelope instead --
        ``flowlog-interp exited with 101: thread 'timely:work-0' panicked at
        src/executing/src/dataflow.rs:416:50: Missing head signature for:
        NjKvK(JnKvKv(Kv(llvm_instruction)...`` -- and the worker that hit it
        (glm5.3flash-migrated round 15, three identical trials) spent four
        turns reasoning about mangled plan-node names, concluding "possibly
        nondeterministic".  The mangled text does carry the one thing this
        side can decode: the relation names in the failed plan.  Decoding
        them, and naming the clause whose body joins exactly those relations,
        turns an engine defect report into the same shape as a dialect
        refusal -- evidence about a clause, not advice.
        """

        spelled_to_ink = {
            self.translation.relation_names.get(name, name): name
            for name in (*self.translation.inputs, *self.translation.heads)
        }
        named: list[str] = []
        for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", message):
            ink_name = spelled_to_ink.get(token)
            if ink_name is not None and ink_name not in named:
                named.append(ink_name)
        suspects: list[Rule] = []
        if named:
            wanted = set(named)
            for rule in self.program.rules:
                bodies = {
                    atom.relation
                    for atom in rule.body
                    if not is_operator(atom.relation)
                }
                if wanted <= bodies:
                    suspects.append(rule)
        parts = [
            "the flowlog-interp engine failed inside its own planner/executor "
            f"(a panic at {location}). This is an engine defect the rule shape "
            "triggered, not a verdict on any clause's logic, and it will "
            f"recur on an identical retry. Engine message: {message[:400]}"
        ]
        if named:
            parts.append(
                "the plan it could not build joins these relations: "
                + ", ".join(named)
            )
        if suspects:
            parts.append(
                "the clause(s) whose bodies join all of them:\n"
                + "\n".join(
                    f"  {_where(rule)}: {rule.text.strip()[:200]}"
                    for rule in suspects[:4]
                )
                + (
                    f"\n  ...and {len(suspects) - 4} more"
                    if len(suspects) > 4
                    else ""
                )
            )
            parts.append(
                "rephrasing that clause -- splitting the join, or binding "
                "the constant-filtered atom through a shared variable -- "
                "usually sidesteps a planner hole"
            )
        return "; ".join(parts)


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _merged_output(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    """The run's output as one string the classifier can read.

    A run that exited hands back text; a run the budget killed hands back the
    bytes ``communicate`` had buffered when it gave up (``TimeoutExpired``
    decodes nothing, whatever ``text=True`` asked for).  Both carry the same
    report, so both are normalised the same way and neither gets its own
    failure vocabulary.
    """

    def text(raw: str | bytes | None) -> str:
        if raw is None:
            return ""
        if isinstance(raw, (bytes, bytearray)):
            return raw.decode("utf-8", "replace")
        return raw

    return _ANSI.sub("", text(stderr))[-_STDERR_TAIL:] + _ANSI.sub("", text(stdout))[-_STDERR_TAIL:]


def _engine_panic(text: str) -> tuple[str, str] | None:
    """The first Rust panic's location and message, or None.

    Format is rustc's own: ``thread '...' panicked at <file>:<line>:<col>:``
    with the message on the following line.  The first panic is the worker
    thread's and carries the fault; the ``timely worker panicked: "Any"`` that
    follows is the runtime reporting the first one and says nothing.
    """

    lines = text.splitlines()
    for index, line in enumerate(lines):
        found = line.find("panicked at ")
        if found < 0:
            continue
        location = line[found + len("panicked at ") :].strip().rstrip(":")
        message = ""
        if index + 1 < len(lines):
            follower = lines[index + 1].strip()
            if follower and not follower.startswith("note:"):
                message = follower
        return location, message
    return None


def _panic_line(text: str, marker: str) -> str:
    # A Rust panic spans lines — the marker line plus the detail beneath it —
    # and the detail is usually the actionable half.
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if marker in line:
            window = [
                part.strip()
                for part in lines[index : index + 4]
                if part.strip() and not part.strip().startswith("note:")
            ]
            return " | ".join(window)[:800]
    return text.strip()[:800]


__all__ = ["FlowLogInterpBackend"]
