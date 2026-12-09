"""A Rust-specific reading beside Oxidizer-eval (DESIGN 18.5): counts the harness does not take, each beside the
source function's own count.

Chang, 2026-10-20, asked what readability measures and whether it is effective, then: "add a small Rust-specific
reading beside it". The harness (DESIGN 18) counts lines, operators, complexity, matched calls, strings and macros,
and recovers types; it is blind to what separates readable Rust from C in Rust syntax. This reading counts, on an
emitted Rust text and on the function's original source alike, with one tokenizer (the corpus recipe's):

- ``unsafe_blocks``: ``unsafe`` blocks and ``unsafe`` items (not the ``#[unsafe(...)]`` attribute form);
- ``raw_pointer_uses``: raw pointer types (``*const``, ``*mut``), ``ptr::`` paths and the pointer methods
  (``offset``, ``byte_add``, ``read_unaligned``, ``cast``, ``as_ptr``, ``from_raw_parts``, ``null`` and kin);
- ``casts``: explicit ``as`` casts to a scalar or pointer type (the casts ``rlcrafter.emit.count_casts`` counts for
  20.32, taken here on code tokens, so a cast spelled inside a string literal does not count);
- ``transmutes``: ``transmute`` and ``transmute_copy`` calls;
- ``wrapping_arithmetic``: ``wrapping_*``, ``overflowing_*`` and ``unchecked_*`` calls;
- ``labeled_jumps``: ``break`` and ``continue`` with a label;
- ``loops``: ``loop``, ``while`` and ``for ... in`` loops;
- ``matches``: ``match`` expressions;
- ``question_marks``: uses of the ``?`` operator;
- ``iterator_adaptors``: calls of the iterator methods (``iter``, ``map``, ``filter``, ``collect``, ``fold`` and kin);
- ``shared_borrows``: ``&`` borrows, in expressions, patterns and types alike (``&x``, ``&'a T``, ``&self``);
- ``exclusive_borrows``: ``&mut`` borrows, likewise (a ``&raw const`` or ``&raw mut`` place is neither);
- ``uninitialized_memory``: the ``MaybeUninit`` name, ``assume_init*`` calls, ``mem::zeroed`` and
  ``mem::uninitialized``;
- ``manual_ownership``: the ``ManuallyDrop`` name and ``forget``, ``from_raw``, ``into_raw`` and ``drop_in_place``
  calls.

``LOWER_IS_BETTER`` names the counts that read lower is better; the others read toward the source: the source
function's own count is the direction, as the Source row is for the harness. Like the harness's numbers, the reading
decides nothing but its unsafe count (DESIGN 20.202): acceptance stays emit, compile, tests (DESIGN 18). It is taken
for every emitted Rust level, ground truth or not, so a function the harness cannot grade still has it. Everything is
counted on code tokens: comments and string contents never count. A count is a count of spellings, never a proof:
the borrow counts do not show that a loan is sound, nor the ownership ones that a value is moved or dropped once.

Chang, 2026-11-16: the learned output overuses ``unsafe`` and leaves Rust's own properties unrecovered; the
properties are a learning metric of their own. ``PROPERTIES`` reads every count under one of six: safety, types,
borrowing, ownership and initialization, control flow, library idiom. The last four counts above were added for the
two properties nothing measured (DESIGN 20.208).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

VERSION = "rlcrafter-rust-reading-v2"
COUNTS: tuple[str, ...] = ("unsafe_blocks", "raw_pointer_uses", "casts", "transmutes", "wrapping_arithmetic",
                           "labeled_jumps", "loops", "matches", "question_marks", "iterator_adaptors",
                           "shared_borrows", "exclusive_borrows", "uninitialized_memory", "manual_ownership")
LOWER_IS_BETTER = frozenset({"unsafe_blocks", "raw_pointer_uses", "casts", "transmutes", "wrapping_arithmetic",
                             "labeled_jumps", "uninitialized_memory", "manual_ownership"})
TOWARD_THE_SOURCE = frozenset(COUNTS) - LOWER_IS_BETTER
# The six Rust properties, each with the counts read under it (DESIGN 20.208); every count belongs to exactly one.
PROPERTIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("safety", ("unsafe_blocks", "raw_pointer_uses", "transmutes")),
    ("types", ("casts",)),
    ("borrowing", ("shared_borrows", "exclusive_borrows")),
    ("ownership and initialization", ("uninitialized_memory", "manual_ownership")),
    ("control flow", ("labeled_jumps", "loops", "matches", "question_marks", "iterator_adaptors")),
    ("library idiom", ("wrapping_arithmetic",)),
)
if sorted(count for _, counts in PROPERTIES for count in counts) != sorted(COUNTS):
    raise RuntimeError("rust_reading.PROPERTIES must name every count of COUNTS exactly once")

_POINTER_METHODS = frozenset({
    "offset", "offset_from", "byte_add", "byte_sub", "byte_offset", "read_unaligned", "write_unaligned",
    "read_volatile", "write_volatile", "cast", "cast_mut", "cast_const", "as_ptr", "as_mut_ptr", "from_raw_parts",
    "from_raw_parts_mut", "null", "null_mut", "copy_nonoverlapping", "addr", "with_addr", "dangling",
})
_WRAPPING_PREFIXES = ("wrapping_", "overflowing_", "unchecked_")
_SCALARS = frozenset({"i8", "i16", "i32", "i64", "i128", "isize", "u8", "u16", "u32", "u64", "u128", "usize",
                      "f32", "f64", "bool", "char"})
_ITERATOR_METHODS = frozenset({
    "iter", "iter_mut", "into_iter", "map", "filter", "filter_map", "flat_map", "flatten", "fold", "enumerate", "zip",
    "rev", "chars", "bytes", "lines", "split", "splitn", "rsplit", "split_whitespace", "any", "all", "find",
    "position", "sum", "product", "count", "collect", "take", "skip", "take_while", "skip_while", "chain", "cloned",
    "copied", "max", "min", "max_by_key", "min_by_key", "max_by", "min_by", "windows", "chunks", "peekable", "last",
    "nth", "for_each", "step_by", "unzip", "partition", "scan", "inspect", "extend", "sort", "sort_by", "sort_by_key",
    "dedup", "retain",
})
_OWNERSHIP_CALLS = frozenset({"forget", "from_raw", "into_raw", "drop_in_place"})
# An identifier token that cannot end an operand: an `&` after one of these begins a borrow, never a bit-and.
_NOT_OPERANDS = frozenset({
    "return", "in", "if", "else", "match", "while", "let", "mut", "as", "move", "break", "continue", "ref", "for",
    "where", "impl", "dyn", "const", "static", "unsafe", "loop", "pub", "fn", "type", "use", "yield", "box",
})


@dataclass(frozen=True)
class RustReading:
    """The counts of one emitted Rust text beside the source function's own."""

    values: Mapping[str, int]
    source: Mapping[str, int]
    version: str = VERSION
    notes: tuple[str, ...] = field(default_factory=tuple)

    @staticmethod
    def direction(name: str) -> str:
        return "lower" if name in LOWER_IS_BETTER else "source"


def _tokens(text: str):
    from ..compiler_probe import corpus_recipe

    recipe = corpus_recipe()
    return recipe.code(recipe.tokens(text or ""))


def _ends_operand(token) -> bool:
    """Whether an `&` right after this token is an operator (bit-and, `&=`, `&&`) rather than a borrow."""

    if token.kind == "ident":
        return token.text not in _NOT_OPERANDS
    return token.kind in ("number", "string", "char") or token.text in (")", "]", "?")


def counts(text: str) -> dict[str, int]:
    """The counts of one Rust text (``COUNTS``), on its code tokens."""

    toks = _tokens(text)
    n = len(toks)
    text_at = lambda i: toks[i].text if 0 <= i < n else ""
    kind_at = lambda i: toks[i].kind if 0 <= i < n else ""
    found = dict.fromkeys(COUNTS, 0)
    path_sep = lambda i: text_at(i + 1) == ":" and text_at(i + 2) == ":"   # the tokenizer splits `::` into two
    called = lambda i: text_at(i + 1) == "(" or (path_sep(i) and text_at(i + 3) == "<")   # `name(` or `name::<T>(`
    second_halves: set[int] = set()   # the second `&` of an `&&` operator
    for i, t in enumerate(toks):
        if t.kind == "ident":
            after, before = text_at(i + 1), text_at(i - 1)
            if t.text == "as" and (after in _SCALARS or (after == "*" and text_at(i + 2) in ("const", "mut"))):
                found["casts"] += 1
            elif t.text == "unsafe" and after in ("{", "fn", "impl", "trait", "extern"):
                found["unsafe_blocks"] += 1
            elif t.text in ("transmute", "transmute_copy") and (after == "(" or path_sep(i)):
                found["transmutes"] += 1
            elif t.text.startswith(_WRAPPING_PREFIXES) and after == "(":
                found["wrapping_arithmetic"] += 1
            elif t.text in ("break", "continue") and kind_at(i + 1) == "lifetime":
                found["labeled_jumps"] += 1
            elif t.text == "loop" and after == "{":
                found["loops"] += 1
            elif t.text == "while":
                found["loops"] += 1
            elif t.text == "for" and before != "impl" and after != "<":
                # a loop names its iterable with `in` before its block; `impl X for Y` and `for<'a>` do not
                depth, j = 0, i + 1
                while j < n:
                    if toks[j].text in "([":
                        depth += 1
                    elif toks[j].text in ")]":
                        depth -= 1
                    elif depth == 0 and toks[j].text == "{":
                        break
                    elif depth == 0 and toks[j].text == "in":
                        found["loops"] += 1
                        break
                    j += 1
            elif t.text == "match" and after != "!":
                found["matches"] += 1
            elif t.text == "ptr" and path_sep(i) and text_at(i + 3) in ("read", "write", "null", "null_mut", "copy",
                                                                        "copy_nonoverlapping", "read_unaligned",
                                                                        "write_unaligned", "swap", "replace",
                                                                        "addr_of", "addr_of_mut"):
                found["raw_pointer_uses"] += 1
            elif t.text == "MaybeUninit" or (t.text.startswith("assume_init") and called(i)) or (
                    t.text in ("zeroed", "uninitialized") and called(i) and before == ":" and text_at(i - 3) == "mem"):
                found["uninitialized_memory"] += 1
            elif t.text == "ManuallyDrop" or (t.text in _OWNERSHIP_CALLS and called(i) and before in (":", ".")):
                found["manual_ownership"] += 1
            elif before == "." and called(i):   # `.collect::<T>(` too
                if t.text in _POINTER_METHODS:
                    found["raw_pointer_uses"] += 1
                elif t.text in _ITERATOR_METHODS:
                    found["iterator_adaptors"] += 1
        elif t.kind == "punct":
            if t.text == "*" and text_at(i + 1) in ("const", "mut"):
                found["raw_pointer_uses"] += 1
            elif t.text == "?" and kind_at(i + 1) != "ident":   # `?Sized` is a bound, not the operator
                found["question_marks"] += 1
            elif t.text == "&" and i not in second_halves:
                if i and _ends_operand(toks[i - 1]):
                    # an operator, not a borrow; an adjacent second `&` is the rest of `&&`
                    if text_at(i + 1) == "&" and toks[i + 1].start == t.end:
                        second_halves.add(i + 1)
                else:
                    j = i + 2 if kind_at(i + 1) == "lifetime" else i + 1
                    if text_at(j) == "mut":
                        found["exclusive_borrows"] += 1
                    elif not (text_at(j) == "raw" and text_at(j + 1) in ("const", "mut")):
                        found["shared_borrows"] += 1
    return found


def source_function_text(record) -> str:
    """The original definition of the record's function: a Cargo record's bound original, or the ``fn`` item of
    the record's name in a standalone program (the HumanEval records), or the record's source as a whole."""

    cargo = getattr(record, "cargo", None)
    if cargo and cargo.get("original"):
        return str(cargo["original"])
    program = getattr(record, "program", "") or getattr(record, "source", "") or ""
    name = getattr(record, "name", "")
    if program and name:
        from ..compiler_probe import corpus_recipe

        recipe = corpus_recipe()
        items = [p for p in recipe.items(program) if p.kind == "fn" and p.name == name]
        if len(items) == 1:
            return program[items[0].start:items[0].end]
    return getattr(record, "source", "") or program


def reading(text: str, source: str, *, notes: tuple[str, ...] = ()) -> RustReading:
    """One emitted text's counts beside its source function's."""

    return RustReading(values=counts(text), source=counts(source), notes=tuple(notes))


def entry(found: RustReading) -> dict[str, object]:
    """The reading in the per-level result schema: each count with the source's and its direction."""

    return {
        "instrument": "rlcrafter rust reading",
        # A reading that was not taken has no counts, only its notes: never ten zeros.
        "counts": {name: {"value": int(found.values.get(name, 0)), "source": int(found.source.get(name, 0)),
                          "better": RustReading.direction(name)} for name in COUNTS} if found.values else {},
        "decides": "nothing: acceptance is emit, compile, tests (DESIGN 18.5)",
        **({"notes": list(found.notes)} if found.notes else {}),
    }


def summary(found: RustReading) -> dict[str, list[int]]:
    """The compact form a cohort check carries per label: name -> [value, source]."""

    return {name: [int(found.values.get(name, 0)), int(found.source.get(name, 0))] for name in COUNTS}


def line(found: RustReading) -> str:
    """One line for a progress log: ``name value/source`` per count."""

    return ", ".join(f"{name} {found.values.get(name, 0)}/{found.source.get(name, 0)}" for name in COUNTS)
