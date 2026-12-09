"""The trusted text assembler: the Rust text from its ``rust_emit_*`` rows (DESIGN 10.2).

The agent writes its Rust as rows; this module turns them into the
:class:`~rlcrafter.emit.LevelEmission` the judge, the oracle and the readability
instrument consume.  The rows of the one text level, ``rust``, are
(``contracts/emit.yaml``):

* ``rust_emit_unit(function, root, symbol)``: the function's text at this level is
  the assembly of node ``root``; ``symbol`` is a node whose assembled text is
  the identifier the harness binds.  At most one unit per function per level.
* ``rust_emit_node(function, node, template)``: a node spelled from ``template``.
* ``rust_emit_edge(function, node, slot, ordinal, child)``: ``child`` fills
  ``slot`` of ``node``; one slot's children are spelled in ascending
  ``ordinal``.
* ``rust_emit_text(function, node, value, format)``: a leaf, ``value`` (a string
  or an integer) spelled under ``format``: ``text`` (as is, an integer in
  decimal), ``decimal``, ``hex`` (a non-negative integer as lowercase hex
  digits, no prefix).

Template syntax: ``${slot}`` spells the slot's children concatenated;
``${slot:sep}`` joins them with ``sep``, which runs to the first ``}`` and may
contain ``\\}``; ``$$`` is one ``$``.  In a template and in a separator the
two-character sequences ``\\n``, ``\\t`` and ``\\\\`` become newline, tab and
one backslash; any other backslash sequence is kept as written.  A placeholder
for a slot with no edge spells nothing.

The assembler walks from the root, substitutes, and returns the text, its
lines (each attributed to the emission rows that spelled a visible character
of it, for ``trace_fact(line=)``) and its counts (``nodes``, ``leaves``,
``lines``, ``unreachable``).  It refuses by name, with the row,
what it cannot assemble -- :data:`REFUSALS`, the contract's list -- and checks
nothing else: no grammar, no spelling table, no name scheme, no completeness
rule; what the text says is the compiler's, the linker's and the tests' to
judge.  A refusal is returned in ``LevelEmission.refusals``, never raised; only
a pipeline budget running out propagates.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Iterable, Mapping, Sequence

from ..pipeline import budget
from ..engine.engine import with_origin
from . import LEVELS, LevelEmission, LevelRefusal

# The four relations of one level, by suffix, with their columns (contracts/emit.yaml).
SUFFIXES: tuple[str, ...] = ("unit", "node", "edge", "text")
COLUMNS: Mapping[str, tuple[str, ...]] = {
    "unit": ("function", "root", "symbol"),
    "node": ("function", "node", "template"),
    "edge": ("function", "node", "slot", "ordinal", "child"),
    "text": ("function", "node", "value", "format"),
}
FORMATS: tuple[str, ...] = ("text", "decimal", "hex")
# What emission publishes after the assembler ran: reserved, derived by no
# clause (contracts/emit.yaml ``published``, checked by steps.verify_contracts).
PUBLISHED: dict[str, tuple[str, ...]] = {
    "emit_count": ("function", "metric", "value"),
    "emit_count_at": ("function", "line", "metric", "value"),
}


class EmitError(Exception):
    """A rule base states what emission publishes, or an emission cannot be assembled."""


def validate_publications(program) -> None:
    """Refuse a program that authors or derives what emission publishes.

    The assembler writes every relation in :data:`PUBLISHED` after the complete
    Datalog fixed point and the printer, so Datalog can neither state nor derive one.
    Checked wherever a program is accepted, when a pipeline is assembled and on
    every staged rule edit, so the refusal names the boundary at the edit rather
    than letting a rule quietly shadow a measurement.
    """
    for fact in program.facts:
        if fact.relation in PUBLISHED:
            raise EmitError(
                f"Datalog cannot author reserved emission publication "
                f"{fact.relation!r}; the printer measures it after emission"
            )
    for rule in program.rules:
        if rule.head.relation in PUBLISHED:
            raise EmitError(
                f"Datalog cannot derive reserved emission publication "
                f"{rule.head.relation!r}; the printer measures it after emission"
            )
# What a unit's symbol must assemble to.
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# A control character other than newline and tab (Unicode category Cc), or a
# lone surrogate, which no UTF-8 text can hold.
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
# How many instances of one kind of refusal travel in full; the rest are
# counted in one closing refusal of that kind, never cut silently.
FAMILY_LISTED = 4

# Every refusal, by kind, as contracts/emit.yaml lists them.  The first eleven
# are DESIGN 10.2's; the rest are what the columns' own types and an empty text
# leave the assembler unable to assemble or judge.
REFUSALS: Mapping[str, str] = {
    "both": "a node that is both a template and a leaf, when reached",
    "neither": "a node that is neither a template nor a leaf, when reached",
    "slot": "an edge whose slot has no placeholder in its node's template (a leaf has none)",
    "duplicate": "two templates, two texts or two formats for one node",
    "ordinal": "two children of one slot at one ordinal",
    "cycle": "a cycle, naming the path",
    "negative_hex": "a hex of a negative value",
    "symbol": "a symbol whose text is not an identifier ([A-Za-z_][A-Za-z0-9_]*)",
    "units": "two units for one function at one level",
    "control": "a control character other than newline and tab, or a lone surrogate",
    "empty": "a unit whose text is empty or only whitespace",
    "absent": "a function no unit row names at this level",
    "malformed": (
        "a row the assembler cannot read: a relation of the wrong arity, a template, slot or "
        "format that is not text, an unknown format, an ordinal that is not an integer, a "
        "value that is neither a string nor an integer, a decimal or hex of text, a template "
        "whose ${ is never closed or names no slot"
    ),
}


def emit_relation(level: str, suffix: str) -> str:
    """``rust_emit_node`` for (``rust``, ``node``)."""

    return f"{level}_emit_{suffix}"


def emit_relations(level: str) -> tuple[str, ...]:
    """The five relations of one level, in contract order."""

    return tuple(emit_relation(level, suffix) for suffix in SUFFIXES)


def language_of(level: str) -> str:
    """The level's language: Rust, the one text level (DESIGN 20.132)."""

    del level
    return "rust"


def has_unit(rows: Iterable[tuple], function: object) -> bool:
    """Whether one ``<level>_emit_unit`` relation's rows name ``function``.

    This is what "a level holds rows for a target" means (DESIGN 10.2).  A
    row of the wrong arity still names its function, so the assembler is
    asked and refuses the relation by name instead of the level reading as
    holding no rows.
    """

    return any(row and _same(row[0], function) for row in rows)


def _same(left: object, right: object) -> bool:
    # True == 1 in Python, but a boolean, an integer and a string are three cells.
    return type(left) is type(right) and left == right


def _key(value: object) -> tuple[str, object]:
    return (type(value).__name__, value)


def _row_key(row: Sequence[object]) -> tuple:
    return tuple(_key(value) for value in row)


def _distinct(rows: Iterable[tuple]) -> list[tuple]:
    return sorted({_row_key(row): tuple(row) for row in rows}.values(), key=repr)


def _cell(value: object) -> str:
    shown = repr(value)
    return shown if len(shown) <= 72 else shown[:60] + "..." + shown[-8:]


def _row(relation: str, row: Sequence[object]) -> str:
    return f"{relation}({', '.join(_cell(value) for value in row)})"


def _id(value: object) -> str:
    return with_origin(value)


def _ordinal_order(row: tuple) -> tuple:
    return (row[3], type(row[4]).__name__, repr(row[4]))


# ------------------------------------------------------------------ templates


@dataclass(frozen=True)
class _Placeholder:
    slot: str
    separator: str | None  # None: the children concatenated


class TemplateError(ValueError):
    """A template the assembler cannot read."""


_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\"}
_TEMPLATES: dict[str, tuple[str | _Placeholder, ...]] = {}


def parse_template(template: str) -> tuple[str | _Placeholder, ...]:
    """A template as literal text and placeholders, its escapes resolved (module docstring)."""

    cached = _TEMPLATES.get(template)
    if cached is not None:
        return cached
    pieces: list[str | _Placeholder] = []
    buffer: list[str] = []
    index, size = 0, len(template)
    while index < size:
        char = template[index]
        following = template[index + 1] if index + 1 < size else ""
        if char == "\\" and following:
            buffer.append(_ESCAPES.get(following, char + following))
            index += 2
            continue
        if char == "$" and following == "$":
            buffer.append("$")
            index += 2
            continue
        if char == "$" and following == "{":
            end = index + 2
            while end < size and template[end] not in ":}":
                end += 1
            if end >= size:
                raise TemplateError(f"the placeholder at character {index} is never closed with }}")
            slot = template[index + 2:end]
            if not slot:
                raise TemplateError(f"the placeholder at character {index} names no slot")
            separator: str | None = None
            if template[end] == ":":
                spelled: list[str] = []
                cursor = end + 1
                while cursor < size and template[cursor] != "}":
                    if template[cursor] == "\\" and cursor + 1 < size:
                        escaped = template[cursor + 1]
                        spelled.append("}" if escaped == "}" else _ESCAPES.get(escaped, "\\" + escaped))
                        cursor += 2
                        continue
                    spelled.append(template[cursor])
                    cursor += 1
                if cursor >= size:
                    raise TemplateError(
                        f"the separator of slot {slot!r} (character {index}) is never closed: a "
                        "separator ends at the first } not written \\}"
                    )
                separator = "".join(spelled)
                end = cursor
            if buffer:
                pieces.append("".join(buffer))
                buffer = []
            pieces.append(_Placeholder(slot, separator))
            index = end + 1
            continue
        buffer.append(char)
        index += 1
    if buffer:
        pieces.append("".join(buffer))
    parsed = tuple(pieces)
    if len(_TEMPLATES) < 65_536:
        _TEMPLATES[template] = parsed
    return parsed


# ------------------------------------------------------------------ the walk


@dataclass(frozen=True)
class _Spelled:
    """One node's assembly: literal pieces ``(text, owner)`` and child references ``(None, key)``."""

    items: tuple[tuple[str | None, object], ...]
    length: int


_FAILED = object()
_WAITING = object()


class _Assembly:
    """One function's assembly at one level; see :func:`assemble`."""

    def __init__(self, knowledge, function: object, level: str) -> None:
        self.knowledge = knowledge
        self.function = function
        self.level = level
        self.names = {suffix: emit_relation(level, suffix) for suffix in SUFFIXES}
        self.refusals: list[LevelRefusal] = []
        self.listed: dict[str, int] = defaultdict(int)
        self.omitted: dict[str, int] = defaultdict(int)
        self.seen_faults: set[object] = set()
        # Attribution: owners[i] is the (relation, row) of a template or a leaf.
        self.owners: list[tuple[str, tuple]] = []
        self.owner_of: dict[tuple, int] = {}
        self.done: dict[tuple[str, object], object] = {}
        self._steps = 0

    # -- refusals ---------------------------------------------------------

    def refuse(self, kind: str, message: str, rows: Sequence[tuple[str, tuple]] = (),
               related: Sequence[str] = ()) -> None:
        if self.listed[kind] >= FAMILY_LISTED:
            self.omitted[kind] += 1
            return
        self.listed[kind] += 1
        self.refusals.append(LevelRefusal(
            message, tuple((relation, tuple(row)) for relation, row in rows), tuple(dict.fromkeys(related)),
        ))

    def closed_refusals(self) -> tuple[LevelRefusal, ...]:
        closing = tuple(
            LevelRefusal(
                f"and {count} more refusal(s) of the same kind ({REFUSALS[kind]}); the first "
                f"{FAMILY_LISTED} are listed in full",
                related_relations=tuple(self.names.values()),
            )
            for kind, count in self.omitted.items() if count
        )
        return tuple(self.refusals) + closing

    # -- reading the rows ---------------------------------------------------

    def read(self) -> None:
        relations = getattr(self.knowledge, "relations", None)
        arities = {name: arity for name, arity, _count in relations()} if callable(relations) else {}
        self.rows: dict[str, list[tuple]] = {}
        for suffix in SUFFIXES:
            relation = self.names[suffix]
            columns = COLUMNS[suffix]
            arity = arities.get(relation)
            self.rows[suffix] = []
            if arity is not None and arity != len(columns):
                self.refuse(
                    "malformed",
                    f"{relation} has {arity} columns, but the assembler reads {relation}"
                    f"({', '.join(columns)}) (contracts/emit.yaml), so none of its rows can be read",
                    related=(relation,),
                )
                continue
            for row in budget.checked(self.knowledge.rows(relation)):
                row = tuple(row)
                if len(row) != len(columns):
                    if row and _same(row[0], self.function):
                        self.refuse(
                            "malformed",
                            f"{_row(relation, row)} has {len(row)} columns; the assembler reads "
                            f"{relation}({', '.join(columns)})",
                            ((relation, row),), (relation,),
                        )
                    continue
                if _same(row[0], self.function):
                    self.rows[suffix].append(row)
        self.templates: dict[tuple[str, object], list[tuple]] = defaultdict(list)
        self.texts: dict[tuple[str, object], list[tuple]] = defaultdict(list)
        self.edges: dict[tuple[str, object], list[tuple]] = defaultdict(list)
        self.values: dict[tuple[str, object], object] = {}
        for suffix, index in (("node", self.templates), ("text", self.texts), ("edge", self.edges)):
            for row in self.rows[suffix]:
                index[_key(row[1])].append(row)
                self.values.setdefault(_key(row[1]), row[1])
                if suffix == "edge":
                    self.values.setdefault(_key(row[4]), row[4])

    # -- spelling -----------------------------------------------------------------

    def owner(self, relation: str, row: tuple) -> int:
        identity = (relation, _row_key(row))
        found = self.owner_of.get(identity)
        if found is None:
            found = len(self.owners)
            self.owners.append((relation, tuple(row)))
            self.owner_of[identity] = found
        return found

    def leaf(self, key: tuple[str, object], rows: list[tuple]) -> object:
        relation = self.names["text"]
        node = self.values.get(key, key[1])
        distinct = _distinct(rows)
        if len(distinct) > 1:
            values = {_key(row[2]) for row in distinct}
            what = "two texts" if len(values) > 1 else "two formats"
            self.refuse(
                "duplicate",
                f"node {_id(node)} has {what}: " + "; ".join(_row(relation, row) for row in distinct[:4])
                + "; a leaf is one value under one format",
                tuple((relation, row) for row in distinct), (relation,),
            )
            return _FAILED
        row = distinct[0]
        _function, _node, value, form = row
        cited = ((relation, row),)
        edges = self.edges.get(key)
        if edges:
            edge_relation = self.names["edge"]
            self.refuse(
                "slot",
                f"{len(edges)} {edge_relation} row(s) fill a slot of node {_id(node)}, which is a leaf "
                f"({_row(relation, row)}) and so has no placeholder: "
                + "; ".join(_row(edge_relation, edge) for edge in sorted(edges, key=_ordinal_order)[:3]),
                (*cited, *((edge_relation, edge) for edge in edges)), (relation, edge_relation),
            )
            return _FAILED
        if not isinstance(form, str) or form not in FORMATS:
            self.refuse("malformed", f"{_row(relation, row)}: a format is one of {', '.join(FORMATS)}, "
                        f"not {form!r}", cited, (relation,))
            return _FAILED
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            self.refuse("malformed", f"{_row(relation, row)}: a value is a string or an integer, not "
                        f"{value!r}", cited, (relation,))
            return _FAILED
        if form == "text":
            spelled = value if isinstance(value, str) else str(value)
        elif not isinstance(value, int):
            self.refuse("malformed", f"{_row(relation, row)}: {form} spells an integer, and {value!r} is "
                        "text (the text format spells text as is)", cited, (relation,))
            return _FAILED
        elif form == "decimal":
            spelled = str(value)
        elif value < 0:
            self.refuse("negative_hex", f"{_row(relation, row)}: hex spells a non-negative integer, and "
                        f"{value} is negative", cited, (relation,))
            return _FAILED
        else:
            spelled = format(value, "x")
        return _Spelled(((spelled, self.owner(relation, row)),) if spelled else (), len(spelled))

    def prepare(self, key: tuple[str, object], via: tuple[str, tuple] | None):
        """A reached node: its leaf spelling, or its template's pieces and children; _FAILED after a refusal."""

        templates, texts = self.templates.get(key, []), self.texts.get(key, [])
        node = self.values.get(key, key[1])
        node_relation, text_relation = self.names["node"], self.names["text"]
        reached = f", reached by {_row(*via)}" if via is not None else ""
        cited_via = (via,) if via is not None else ()
        if templates and texts:
            self.refuse(
                "both",
                f"node {_id(node)} is both a template ({_row(node_relation, templates[0])}) and a leaf "
                f"({_row(text_relation, texts[0])}){reached}; a node is one or the other",
                ((node_relation, templates[0]), (text_relation, texts[0]), *cited_via),
                (node_relation, text_relation),
            )
            return _FAILED
        if not templates and not texts:
            self.refuse(
                "neither",
                f"node {_id(node)} has no {node_relation} row and no {text_relation} row{reached}, so it "
                "is neither a template nor a leaf and cannot be spelled",
                cited_via, (node_relation, text_relation),
            )
            return _FAILED
        if texts:
            return ("leaf", self.leaf(key, texts))
        distinct = _distinct(templates)
        if len(distinct) > 1:
            self.refuse(
                "duplicate",
                f"node {_id(node)} has two templates: "
                + "; ".join(_row(node_relation, row) for row in distinct[:4])
                + "; a node is spelled from one template",
                tuple((node_relation, row) for row in distinct), (node_relation,),
            )
            return _FAILED
        row = distinct[0]
        cited = ((node_relation, row),)
        template = row[2]
        if not isinstance(template, str):
            self.refuse("malformed", f"{_row(node_relation, row)}: a template is text, not {template!r}",
                        cited, (node_relation,))
            return _FAILED
        try:
            pieces = parse_template(template)
        except TemplateError as error:
            self.refuse("malformed", f"{_row(node_relation, row)}: {error}", cited, (node_relation,))
            return _FAILED
        slots = {piece.slot for piece in pieces if isinstance(piece, _Placeholder)}
        edge_relation = self.names["edge"]
        by_slot: dict[str, list[tuple]] = defaultdict(list)
        failed = False
        for edge in self.edges.get(key, ()):
            _function, _parent, slot, ordinal, _child = edge
            if not isinstance(slot, str) or not slot:
                self.refuse("malformed", f"{_row(edge_relation, edge)}: a slot is non-empty text, not "
                            f"{slot!r}", ((edge_relation, edge),), (edge_relation,))
                failed = True
            elif isinstance(ordinal, bool) or not isinstance(ordinal, int):
                self.refuse("malformed", f"{_row(edge_relation, edge)}: an ordinal is an integer, not "
                            f"{ordinal!r}", ((edge_relation, edge),), (edge_relation,))
                failed = True
            else:
                by_slot[slot].append(edge)
        for slot in sorted(set(by_slot) - slots):
            edges = sorted(by_slot[slot], key=_ordinal_order)
            more = f" and {len(edges) - 3} more" if len(edges) > 3 else ""
            self.refuse(
                "slot",
                f"{len(edges)} {edge_relation} row(s) fill slot {slot!r} of node {_id(node)}, whose template "
                f"({_row(node_relation, row)}) has no placeholder ${{{slot}}}: "
                + "; ".join(_row(edge_relation, edge) for edge in edges[:3]) + more,
                (*cited, *((edge_relation, edge) for edge in edges)), (node_relation, edge_relation),
            )
            failed = True
        children: dict[str, list[tuple[tuple[str, object], tuple]]] = {}
        for slot in sorted(slots):
            kept: dict[int, tuple] = {}
            for edge in sorted(by_slot.get(slot, ()), key=_ordinal_order):
                held = kept.get(edge[3])
                if held is not None:
                    self.refuse(
                        "ordinal",
                        f"slot {slot!r} of node {_id(node)} has two children at ordinal {edge[3]}: "
                        f"{_row(edge_relation, held)} and {_row(edge_relation, edge)}",
                        ((edge_relation, held), (edge_relation, edge)), (edge_relation,),
                    )
                    failed = True
                    continue
                kept[edge[3]] = edge
            children[slot] = [(_key(edge[4]), edge) for _ordinal, edge in sorted(kept.items())]
        if failed:
            return _FAILED
        return ("template", (pieces, children, self.owner(node_relation, row)))

    def walk(self, start: tuple[str, object], via: tuple[str, tuple]) -> object:
        """Assemble ``start`` and everything it reaches: its _Spelled, or _FAILED after a refusal."""

        if start in self.done:
            return self.done[start]
        edge_relation = self.names["edge"]
        on_path: dict[tuple[str, object], int] = {}
        # One frame per template on the path: key, (pieces, children, owner),
        # the children still to visit, the row that reached it, failed?
        stack: list[list] = []

        def enter(key: tuple[str, object], reached_by: tuple[str, tuple]) -> None:
            prepared = self.prepare(key, reached_by)
            if prepared is _FAILED or prepared[0] == "leaf":
                self.done[key] = _FAILED if prepared is _FAILED else prepared[1]
                return
            _pieces, children, _owner = prepared[1]
            pending = iter([item for slot in sorted(children) for item in children[slot]])
            self.done[key] = _WAITING
            on_path[key] = len(stack)
            stack.append([key, prepared[1], pending, reached_by, False])

        enter(start, via)
        while stack:
            self._steps += 1
            if self._steps % 256 == 0:
                budget.check()
            frame = stack[-1]
            key, prepared, pending = frame[0], frame[1], frame[2]
            descended = False
            for child, edge in pending:
                if child in on_path:
                    path = [entry[0] for entry in stack[on_path[child]:]] + [child]
                    cycle = frozenset(path)
                    if ("cycle", cycle) not in self.seen_faults:
                        self.seen_faults.add(("cycle", cycle))
                        rows = [entry[3] for entry in stack[on_path[child] + 1:]] + [(edge_relation, edge)]
                        self.refuse(
                            "cycle",
                            "these nodes form a cycle, so the text would never end: "
                            + " -> ".join(_id(self.values.get(item, item[1])) for item in path)
                            + f" (the last edge is {_row(edge_relation, edge)})",
                            rows, (edge_relation,),
                        )
                    frame[4] = True
                    continue
                if child in self.done:
                    continue
                enter(child, (edge_relation, edge))
                descended = True
                break
            if descended:
                continue
            stack.pop()
            on_path.pop(key, None)
            pieces, children, owner = prepared
            failed = frame[4]
            items: list[tuple[str | None, object]] = []
            length = 0
            for piece in pieces:
                if isinstance(piece, str):
                    items.append((piece, owner))
                    length += len(piece)
                    continue
                for index, (child, _edge) in enumerate(children.get(piece.slot, ())):
                    spelled = self.done.get(child, _FAILED)
                    if not isinstance(spelled, _Spelled):
                        failed = True
                        continue
                    if index and piece.separator:
                        items.append((piece.separator, owner))
                        length += len(piece.separator)
                    if spelled.length:
                        items.append((None, child))
                        length += spelled.length
            self.done[key] = _FAILED if failed else _Spelled(tuple(items), length)
        return self.done.get(start, _FAILED)

    def flatten(self, spelled: _Spelled) -> tuple[str, dict[int, list[int]]]:
        """One assembly's text and, per 1-based line, the owners that spelled a visible character on it."""

        parts: list[str] = []
        contributors: dict[int, list[int]] = defaultdict(list)
        line = 1
        stack = [iter(spelled.items)]
        while stack:
            item = next(stack[-1], None)
            if item is None:
                stack.pop()
                continue
            text, reference = item
            if text is None:
                stack.append(iter(self.done[reference].items))
                continue
            parts.append(text)
            for index, segment in enumerate(text.split("\n")):
                if index:
                    line += 1
                if segment.strip() and reference not in contributors[line]:
                    contributors[line].append(reference)
        return "".join(parts), contributors

    # -- one unit -------------------------------------------------------------------

    def run(self) -> LevelEmission:
        language = language_of(self.level)
        self.read()
        unit_relation = self.names["unit"]
        units = _distinct(self.rows["unit"])
        if not units:
            self.refuse("absent", f"no {unit_relation} row names function {_id(self.function)}, so there "
                        "is no unit to assemble at this level", related=(unit_relation,))
        elif len(units) > 1:
            self.refuse(
                "units",
                f"function {_id(self.function)} has {len(units)} units at this level: "
                + "; ".join(_row(unit_relation, row) for row in units[:4])
                + "; a function's text at one level is one unit",
                tuple((unit_relation, row) for row in units), (unit_relation,),
            )
        if len(units) != 1:
            return LevelEmission(self.level, language, self.function, refusals=self.closed_refusals())
        unit = units[0]
        _function, root, symbol = unit
        cited = (unit_relation, unit)
        spelled: dict[str, object] = {}
        for role, node in (("root", root), ("symbol", symbol)):
            key = _key(node)
            self.values.setdefault(key, node)
            spelled[role] = self.walk(key, cited)
        symbol_text = ""
        if isinstance(spelled["symbol"], _Spelled):
            symbol_text, _owners = self.flatten(spelled["symbol"])
            if not IDENTIFIER.fullmatch(symbol_text):
                self.refuse(
                    "symbol",
                    f"the symbol of {_row(unit_relation, unit)}, node {_id(symbol)}, assembles to "
                    f"{_cell(symbol_text)}, which is not an identifier ([A-Za-z_][A-Za-z0-9_]*); the "
                    "symbol is the name the harness binds",
                    (cited,), (unit_relation,),
                )
                symbol_text = ""
        text, contributors = "", {}
        if isinstance(spelled["root"], _Spelled):
            text, contributors = self.flatten(spelled["root"])
            self.check_text(text, contributors, unit)
        refusals = self.closed_refusals()
        if refusals:
            return LevelEmission(self.level, language, self.function, refusals=refusals, symbol=symbol_text)
        lines = tuple(
            (line, *self.owners[owner]) for line in sorted(contributors) for owner in contributors[line]
        )
        return LevelEmission(self.level, language, self.function, text=text, lines=lines,
                             counts=self.counts(text), symbol=symbol_text)

    def check_text(self, text: str, contributors: Mapping[int, list[int]], unit: tuple) -> None:
        unit_relation = self.names["unit"]
        cited = (unit_relation, unit)
        if not text.strip():
            self.refuse("empty", f"{_row(unit_relation, unit)} assembles to no text (nothing, or only "
                        "whitespace), so there is nothing to compile", (cited,), (unit_relation,))
            return
        breaks = [match.start() for match in re.finditer("\n", text)]
        lines_seen: set[int] = set()
        for match in _CONTROL.finditer(text):
            number = bisect_right(breaks, match.start()) + 1
            if number in lines_seen:
                continue
            lines_seen.add(number)
            column = match.start() - (breaks[number - 2] + 1 if number > 1 else 0) + 1
            char = match.group()
            owners = [self.owners[owner] for owner in contributors.get(number, ())][:3]
            what = "a lone surrogate" if "\ud800" <= char <= "\udfff" else "a control character"
            self.refuse(
                "control",
                f"line {number}, column {column} of the text holds {what} (U+{ord(char):04X}); a text "
                "holds no control character but newline and tab"
                + (", and this line was spelled by " + "; ".join(_row(*owner) for owner in owners)
                   if owners else ""),
                tuple(owners) or (cited,), (self.names["node"], self.names["text"]),
            )

    def counts(self, text: str) -> dict[str, float]:
        reached = set(self.done)
        defined = set(self.templates) | set(self.texts)
        return {
            "nodes": sum(1 for key in reached if key in self.templates),
            "leaves": sum(1 for key in reached if key in self.texts),
            "lines": len(text.splitlines()),
            "unreachable": len(defined - reached),
        }


def assemble(knowledge, function: object, *, level: str) -> LevelEmission:
    """Assemble one function's text at one level from its ``<level>_emit_*`` rows.

    Every row is unconditional: a node is spelled from the one template or the
    one leaf its rows give it, and two of either are refused by name.  Every
    refusal is in the returned emission; nothing is raised but a pipeline
    budget running out (and ``ValueError`` for a level that is not one, a
    caller's fault).
    """

    if level not in LEVELS:
        raise ValueError(f"the assembler was asked for level {level!r}; a level is one of {', '.join(LEVELS)}")
    try:
        return _Assembly(knowledge, function, level).run()
    except Exception as error:  # noqa: BLE001 - decoded here, never raw
        if type(error).__name__ in {"PipelineTimeout", "StagingTimeout", "MemoryExhausted"}:
            raise
        return LevelEmission(level, language_of(level), function, refusals=(LevelRefusal(
            f"the {level} assembler stopped on an internal error ({type(error).__name__}: {error}); this is "
            "a fault in trusted code, not in the rules, and is reported rather than raised",
            related_relations=emit_relations(level),
        ),))


__all__ = [
    "COLUMNS",
    "FORMATS",
    "IDENTIFIER",
    "PUBLISHED",
    "REFUSALS",
    "SUFFIXES",
    "TemplateError",
    "assemble",
    "emit_relation",
    "emit_relations",
    "has_unit",
    "language_of",
    "parse_template",
]
