"""Validated private edits over the shared rule program and its interfaces.

The overlay is the mutable rule tree.  It stages ordered add/edit/delete
operations, materializes their effective :class:`Program` in memory, and never
writes the shipped defaults. Interface YAML is a source in that same program;
publication and replay use the existing append-only ``rlcrafter.rulebase.repository`` log.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

from ..engine import (
    Clause,
    Program,
    RuleSyntaxError,
    Variable,
    assemble_pipeline,
    load_program_sources,
)
from ..engine.engine import (
    CODE_CLOSE,
    Call,
    Expression,
    FunctionClause,
    ReaderClause,
    READER_OPEN,
    FunctionError,
    is_operator,
    parse_program_source,
    variable_uuid_kind_in,
)
from ..emit.assemble import EmitError, validate_publications
from ..engine.evaluator import stratification_error
from ..engine.native import check_function
from ..reader.machine import register_names
from ..reader.facts import fact_schema
from ..steps import (
    TOMBSTONE,
    SubstepError,
    apply_interface_patch,
    check_program,
    check_removals,
    declared_documents,
    interface_patch,
    interface_step,
    substep_document,
)
from ..pipeline import budget


class RuleOverlayError(Exception):
    """A staged rule operation or its resulting program is invalid.

    ``index`` names the operation of a batch that failed when the failure is
    attributable to one -- an unknown rule id, a clause that does not parse.
    It is ``None`` when what failed is the tree the whole batch produces,
    because that failure belongs to no single entry and reordering cannot
    move it.
    """

    def __init__(self, message: str, *, index: int | None = None):
        super().__init__(message)
        self.index = index


@dataclass(frozen=True)
class RuleEdit:
    """One ordered tree operation, addressed by stable clause identity.

    ``interface`` carries one ``interfaces/<substep>.yaml`` document: the
    whole declaration when it creates a stage (add_step), a patch of
    some of its fields (edit_step), or the tombstone ``removed: true``
    (remove_substep).  Creation and removal are therefore logged, replayed
    and diffed exactly like every other interface source.
    """

    operation: str  # add | edit | delete | interface
    rule_id: str = ""
    file: str = ""
    source: str = ""

    def __post_init__(self) -> None:
        if self.operation not in {"add", "edit", "delete", "interface"}:
            raise RuleOverlayError(f"invalid rule operation {self.operation!r}")
        if not all(
            isinstance(value, str) for value in (self.rule_id, self.file, self.source)
        ):
            raise RuleOverlayError("rule edit fields must be strings")
        if self.operation == "interface":
            try:
                if self.rule_id or interface_step(self.file) is None:
                    raise SubstepError("interface edits name a substep file, not a clause id")
                interface_patch(self.source)
            except SubstepError as error:
                raise RuleOverlayError(str(error)) from error
        elif self.operation == "add":
            if self.rule_id:
                raise RuleOverlayError("an added rule cannot name an existing rule id")
            object.__setattr__(self, "file", _safe_file(self.file))
            object.__setattr__(self, "source", _one_clause(self.source))
        elif self.operation == "edit":
            if not self.rule_id:
                raise RuleOverlayError("an edited rule needs a rule id")
            if self.file:
                raise RuleOverlayError("an edited rule keeps its existing file")
            object.__setattr__(self, "source", _one_clause(self.source))
        else:
            if not self.rule_id:
                raise RuleOverlayError("a deleted rule needs a rule id")
            if self.file or self.source:
                raise RuleOverlayError("a deleted rule contains only its rule id")

    def snapshot(self) -> dict[str, str]:
        result = {"operation": self.operation}
        for name in ("rule_id", "file", "source"):
            value = getattr(self, name)
            if value:
                result[name] = value
        return result

    @classmethod
    def load(cls, value: object) -> "RuleEdit":
        if not isinstance(value, dict):
            raise RuleOverlayError("commit edit must be an object")
        allowed = {"operation", "rule_id", "file", "source"}
        if set(value) - allowed:
            raise RuleOverlayError("commit edit contains unknown fields")
        fields = {
            name: value.get(name, "")
            for name in ("operation", "rule_id", "file", "source")
        }
        if not all(isinstance(item, str) for item in fields.values()):
            raise RuleOverlayError("commit edit fields must be strings")
        return cls(**fields)


def _safe_file(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or ".." in path.parts
        or path.suffix != ".dl"
        or any(part in {"", "."} for part in path.parts)
    ):
        raise RuleOverlayError(
            f"invalid rule file {value!r}: expected a relative path ending in '.dl'"
        )
    return path.as_posix()


# Column names whose values are the language's own tokens -- types, opcodes,
# comparison predicates, intrinsic families, property keys -- rather than text
# the compiled program brought with it.  A head constant repeated out of one of
# these is a rule about LLVM, which is what rules are for; repeated out of any
# other column it is a rule about one program.  Resolved against the frontend's
# own schema so the two cannot drift; a relation the schema does not name
# (another frontend's ``lift_*`` vocabulary) exempts nothing.
_LANGUAGE_COLUMNS = {
    "type",
    "return_type",
    "source_type",
    "allocated_type",
    "aggregate_type",
    "address_space",
    "predicate",
    "opcode",
    "kind",
    "family",
    "key",
    "ordering",
}

# The frontend spells some language values under column names outside that
# set.  Its type tables key on `spelling` and `element` -- `i32`, `[4 x i8]`,
# `ptr addrspace(128)` -- and the lifter's access relations carry a
# `direction` (read/write) and a `register` (RAX, PC) that are the ISA's
# vocabulary, not one program's.  Measured on the plainloop08 base 2026-09-01:
# the column rule alone refused 19 of its 1,759 clauses, and 16 of them were
# rules about the language -- `llvm_type_size("i512", SZ)`,
# `llvm_array_type(ST, "i8", _)`, `lift_register_access(I, "read", V, RG, OF)`
# -- refused by a message promising that types were exempt.  Named by
# (relation, column) and resolved against the schema at import, so a renamed
# column fails here rather than silently re-arming the refusal.  The struct
# tables (`llvm_struct_field`, `llvm_field_offset`) are not here: their
# `spelling` is one program's struct.
_LANGUAGE_CELLS = frozenset(
    {
        ("llvm_type", "spelling"),
        ("llvm_type_size", "spelling"),
        ("llvm_integer_width", "spelling"),
        ("llvm_pointer_element", "spelling"),
        ("llvm_pointer_element", "pointee"),
        ("llvm_array_type", "spelling"),
        ("llvm_array_type", "element"),
        ("llvm_vector_type", "spelling"),
        ("llvm_vector_type", "element"),
        ("lift_register_access", "direction"),
        ("lift_register_access", "register"),
        ("lift_register_pointer", "register"),
        ("lift_parameter_register", "register"),
        ("lift_result_register", "register"),
        ("lift_guest_memory", "direction"),
        ("lift_temporary_access", "direction"),
    }
)


# The frontend's minted identities.  A function, instruction, block or value
# id is an integer the frontend assigns per program, so an integer constant
# in one of these columns names one program's object as surely as a label
# string does -- and the check below read only strings.  Measured
# 2026-09-02 on qwen-he130: the first operations staged after a restart were
# eight clauses of the shape `ast_node(...) :- llvm_instruction(119, _, 9288,
# _, _).`, one instruction of one function, and the gate passed them because
# 119 and 9288 are integers.  On the frozen base (1,759 clauses) the integer
# rule refuses nothing; on that live base it refuses exactly those eight.
# Column NAMES, not cells: the same name carries an identity in every
# relation it appears in, and positions, ordinals, counts, sizes and widths
# keep their own names and stay unpoliced -- `llvm_parameter(_, 0, ...)` is
# "the first parameter", a language distinction.
_IDENTITY_COLUMNS = frozenset(
    {
        "function", "instruction", "block", "value", "result", "pointer",
        "base", "callee", "callee_value", "condition", "selector", "left",
        "right", "true_value", "false_value", "true_block", "false_block",
        "default_block", "aggregate", "vector", "first", "second", "mask",
        "operand", "state_pointer",
    }
)


from ..reader.facts import IDENTITY_COLUMNS as _IDENTITY_COLUMNS, LANGUAGE_CELLS as _LANGUAGE_CELLS


def _check_language_cells() -> None:
    schema = fact_schema()
    missing = sorted(
        f"{relation}.{column}"
        for relation, column in _LANGUAGE_CELLS
        if column not in schema.get(relation, ())
    )
    if missing:
        raise RuntimeError(
            "rule_overlay._LANGUAGE_CELLS names columns the frontend schema "
            f"does not have: {', '.join(missing)}"
        )
    known = {name for names in schema.values() for name in names}
    unknown = sorted(_IDENTITY_COLUMNS - known)
    if unknown:
        raise RuntimeError(
            "rule_overlay._IDENTITY_COLUMNS names columns no frontend relation "
            f"has: {', '.join(unknown)}"
        )


_check_language_cells()

# The empty string is not program text.  It is how the frontend spells "this
# column has no value" -- `llvm_call.result` is `""` exactly when the call
# returns void -- so a clause guarding on it is making a language distinction,
# not naming one program's symbol.  Measured on the live ojoint base: every one
# of the four clauses the extended check refused was `Result = ""`, and all four
# are general rules (a void call spells an expression statement).
_NOT_PROGRAM_TEXT = frozenset({""})

# LLVM's own constant keywords are language, not program text.  They share a
# column with program values -- ``llvm_constant.spelling`` carries `null` and
# `poison` beside a numeric literal or a symbol -- so the column cannot be
# exempted, only these words in it.  Measured on the live ojoint and exeb0
# bases: all nine clauses the widened check refused were exactly this, and
# every one of them is a general rule (`null` spells `0`, `true` spells `1`).
# The frontend's normalised non-finite float spellings belong here for the same
# reason: DESIGN.md's rule boundary names them as the evidence an identity rule
# reads so that no per-spelling table can come back.
_LLVM_KEYWORDS = frozenset(
    "null none true false undef poison zeroinitializer INFINITY NAN".split()
)

# The three integers the language itself singles out: `xor X, X` and
# `sub X, X` are 0, `xor X, -1` is LLVM's `not`, `mul X, 1` is X.  A rule that
# recognises one of these is a rule about the language, and
# `llvm_constant.spelling` is the only column that carries the literal.
# `null` spells 0 and `true` spells 1 in the set above already; these are the
# same values in their numeric spelling.  Measured on plainloop08: both
# refused constant clauses were `xor X, X` / `sub X, X` spelling `0`.
_IDENTITY_NUMERALS = frozenset({"0", "1", "-1"})

# The machine's register names are the reader's own vocabulary
# (`asm/machine.py` `register_names`), not one program's: every function has
# an RAX.  They reach rules through derived columns that also carry
# instruction ids (`points_to`'s object column), so no cell can exempt them;
# the words do, as the LLVM keywords do.
_REGISTER_NAMES = frozenset(register_names())

# C standard library names are language knowledge, not program text: a clause
# recognising ``strlen`` generalises to every program that calls strlen.  The
# math set carries its f-suffixed float variants.
_C_LIBRARY_NAMES = frozenset(
    """
    strlen strcmp strncmp strcpy strncpy strcat strncat strchr strrchr strstr
    strtok strspn strcspn strpbrk strdup
    memcpy memmove memset memcmp memchr
    malloc calloc realloc free abs labs llabs atoi atol atoll strtol strtoul
    strtod strtof exit abort qsort bsearch rand srand
    isalpha isdigit isalnum isspace isupper islower ispunct isxdigit
    toupper tolower
    printf fprintf sprintf snprintf scanf fscanf sscanf puts putchar fputs
    fgets getchar fopen fclose fread fwrite fseek ftell
    fmod hypot cbrt expm1 log1p nearbyint atan2 main __assert_fail
    """.split()
) | frozenset(
    name + suffix
    for name in (
        "sqrt pow exp exp2 log log2 log10 sin cos tan asin acos atan sinh "
        "cosh tanh floor ceil round trunc fabs fmax fmin fma copysign rint"
    ).split()
    for suffix in ("", "f")
)


def _term_strings(terms) -> set[str]:
    """Every string constant these terms hold, however deeply nested.

    A constant inside ``uuid("lbl", "for.cond5")`` or ``"blk_" + L`` is not a
    ``str`` term -- it is an argument of a :class:`Call` or an operand of an
    :class:`Expression` -- so reading the head's terms alone saw none of them,
    and the ladders the frozen base still carries live in exactly that shape.
    """

    found: set[str] = set()
    stack = list(terms)
    while stack:
        term = stack.pop()
        if isinstance(term, str):
            found.add(term)
        elif isinstance(term, Expression):
            stack.extend((term.left, term.right))
        elif isinstance(term, Call):
            stack.extend(term.arguments)
    return found


def evidence_columns(rules) -> dict[tuple[str, int], str]:
    """Which (relation, position) carries program text, transitively.

    Seeded from the frontend's own schema -- every column that is not one of
    the language columns -- and then closed over the base: a rule that reads an
    evidence column into a variable and puts that variable in its head makes its
    own head column evidence too.  Without the closure the refusal is one hop
    deep and a clause launders the constant through an intermediate relation:
    ``mine(X) :- llvm_block(_, _, _, X).`` and then ``lbl("for_cond5") :-
    mine("for.cond5").`` is the same lookup table in two clauses.

    Computed once per staged batch by the caller, because it walks the whole
    base and a batch stages many clauses against one base.
    """

    schema = fact_schema()
    columns: dict[tuple[str, int], str] = {}
    for relation, names in schema.items():
        # The library module is the pinned toolchain's core, alloc and std as
        # facts (contracts/library.yaml): program-independent, so a name
        # matched out of a library_* cell is language knowledge, the way a C
        # library name is (DESIGN 8.3.1).
        if relation.startswith("library_"):
            continue
        for position, name in enumerate(names):
            if name in _LANGUAGE_COLUMNS or (relation, name) in _LANGUAGE_CELLS:
                continue
            columns[(relation, position)] = name
    rules = [rule for rule in rules if hasattr(rule, "head") and hasattr(rule, "body")]
    changed = True
    while changed:
        changed = False
        for rule in rules:
            source: dict[str, str] = {}
            for atom in rule.body:
                if atom.negated or is_operator(atom.relation):
                    continue
                for position, term in enumerate(atom.terms):
                    if isinstance(term, Variable) and not term.anonymous:
                        name = columns.get((atom.relation, position))
                        if name is not None:
                            source.setdefault(term.name, name)
            if not source:
                continue
            for position, term in enumerate(rule.head.terms):
                if not isinstance(term, Variable) or term.anonymous:
                    continue
                name = source.get(term.name)
                key = (rule.head.relation, position)
                if name is not None and key not in columns:
                    columns[key] = name
                    changed = True
    return columns


def _stated_cells(program: Program) -> dict[tuple[str, int], frozenset[str]]:
    """Every string the base itself states, by the cell it states it in.

    A stated row is the base's vocabulary, not evidence about a program:
    assembly admits ground facts only for the stage's declared language
    relations, so ``c_type("w7p_i32", "int *")`` is a word the base coined,
    and a clause reading it back -- ``w7p_of("i32", "w7p_i32") :-
    c_type("w7p_i32", "int *")`` -- restates nothing any program said.  The
    exemption is per cell because the same relation can also hold derived
    rows (``c_type`` for struct types, off ``llvm_type_definition``), which
    is what made the closure mark the column evidence in the first place: a
    constant not stated in exactly that column is still read as evidence, so
    stating program text into a vocabulary relation launders nothing --
    the ``llvm_*`` atom that reads the label is refused as before.  Measured
    on plainloop08: nine of the nineteen refused clauses were that ``w7p_of``
    table over stated ``c_type`` rows.
    """

    cells: dict[tuple[str, int], set[str]] = {}
    for fact in getattr(program, "facts", ()):
        relation = getattr(fact, "relation", None)
        if not isinstance(relation, str):
            continue
        for position, term in enumerate(getattr(fact, "terms", ())):
            if isinstance(term, str):
                cells.setdefault((relation, position), set()).add(term)
    return {cell: frozenset(values) for cell, values in cells.items()}


def _restated_program_text(
    rule: Clause,
    columns: Mapping[tuple[str, int], str] | None = None,
    stated: Mapping[tuple[str, int], frozenset[str]] | None = None,
) -> tuple[str, str, str] | None:
    """The (constant, relation, column) a clause restates, or None.

    The shape this refuses is the guarded enumeration: a clause that pins a
    string constant its own body read out of source evidence,
    ``blk_label_w4("for.cond5", "for_cond5") :- llvm_block(_, _, _,
    "for.cond5")``.  Each such clause is one entry of a lookup table that
    covers exactly the programs it was written against -- the plainloop base
    reached 361 of them, 69% deriving nothing on the held-out sample.  Legal
    Datalog, so no fact check sees it; the string's *origin* is what tells a
    rule about the language from a rule about one program, and the frontend's
    schema knows which columns carry which.

    Three routes past it were open and are closed here, all on that one
    principle rather than by enumerating spellings.  A constant nested in a
    ``uuid`` call or a concatenation is now read (:func:`_term_strings`).  A
    constant bound through a comparison -- ``... llvm_block(_, _, _, X), X =
    "for.cond5"`` -- pins the column exactly as writing it in the atom does, and
    needs no head constant at all to be one table entry.  And evidence is
    transitive: ``columns`` (see :func:`evidence_columns`) carries the closure,
    so laundering the column through an intermediate relation does not launder
    the constant.

    The exemptions do not move: a language column (a type, an opcode, a
    predicate) is what a rule *about LLVM* reads, and a C standard library name
    is language knowledge that generalises to every program that calls it.
    Three joined them on the same origin principle after the plainloop08
    measurement (2026-09-01): the cells where the frontend spells language
    under another column name (:data:`_LANGUAGE_CELLS`), the identity numerals
    and the lifter's register names as words beside the LLVM keywords, and --
    per cell, through ``stated`` -- a string the base itself states as a
    ground fact (:func:`_stated_cells`).
    """

    # A ground fact has no head/body split and no evidence route to restate;
    # whether its relation may carry stated rows at all is assembly's check,
    # not this one. (FactClause reached here first on the oseq-o1 seed, whose
    # batch re-stages the O0 base's 155 facts.)
    if not hasattr(rule, "head") or not hasattr(rule, "body"):
        return None
    if columns is None:
        columns = evidence_columns((rule,))

    exempt = (
        _C_LIBRARY_NAMES
        | _NOT_PROGRAM_TEXT
        | _LLVM_KEYWORDS
        | _IDENTITY_NUMERALS
        | _REGISTER_NAMES
    )
    stated = stated or {}
    # String enumeration depends on what the head or a guard names. Identity
    # pins do not: picked(119) :- llvm_function(119, _, _, _) selects the same
    # program-specific row as binding F and guarding on F = 119, even when
    # the head carries no string at all.
    pinned = _term_strings(rule.head.terms) - exempt
    # A comparison against a constant is a guard, and a guard on an evidence
    # column pins that column just as writing the constant into the atom does.
    # The value is read with `_term_strings` too: `Y = "blk_" + L` puts the
    # constant inside an Expression, which is not a `str` term.
    guarded: dict[str, set[str]] = {}
    # An integer guard (`F = 119`) pins an identity column the same way; kept
    # apart from the string guards because an integer is program text only
    # in an identity column (`_IDENTITY_COLUMNS`), never in a position.
    guarded_ids: dict[str, set[int]] = {}
    for atom in rule.body:
        if atom.negated or atom.relation != "=" or len(atom.terms) != 2:
            continue
        left, right = atom.terms
        for variable, value in ((left, right), (right, left)):
            if isinstance(variable, Variable) and not variable.anonymous:
                for text in _term_strings((value,)) - exempt:
                    guarded.setdefault(variable.name, set()).add(text)
                if isinstance(value, int) and not isinstance(value, bool):
                    guarded_ids.setdefault(variable.name, set()).add(value)
    # Every constant this clause names as data, head or guard.  A guard is the
    # same naming as a head constant -- `Y = "blk_" + L` produces one spelling
    # for one program -- so the two are one set here.
    named = set(pinned)
    for values in guarded.values():
        named |= values

    for atom in rule.body:
        if atom.negated or is_operator(atom.relation):
            continue
        for position, term in enumerate(atom.terms):
            column = columns.get((atom.relation, position))
            if column is None:
                continue
            # What the base states in this very cell is its vocabulary, not a
            # program's text (see `_stated_cells`).
            vocabulary = stated.get((atom.relation, position), frozenset())
            # A constant written straight into an evidence column, in a clause
            # whose head also names a constant.  The two constants need not be
            # the same one: `lbl("for_cond5") :- mine(_, "for.cond5")` restates
            # the label under a second spelling, which is the same table entry
            # with an extra hop, and requiring one string to be both is what
            # made this refusal one hop deep.
            if (
                isinstance(term, str)
                and named
                and term not in exempt
                and term not in vocabulary
            ):
                return term, atom.relation, column
            # An integer written into an identity column selects one
            # program's object regardless of what the head spells.
            if (
                column in _IDENTITY_COLUMNS
                and isinstance(term, int)
                and not isinstance(term, bool)
            ):
                return term, atom.relation, column
            # A constant bound to that column through a guard needs no head
            # constant at all: the guard alone selects one program's row.
            if isinstance(term, Variable) and not term.anonymous:
                for value in sorted(guarded.get(term.name, ())):
                    if value in vocabulary:
                        continue
                    return value, atom.relation, column
                if column in _IDENTITY_COLUMNS:
                    for value in sorted(guarded_ids.get(term.name, ())):
                        return value, atom.relation, column
    return None


def staging_guard() -> bool:
    """Whether the anti-enumeration guard refuses at staging (DESIGN 10.1, open issue 14).

    The guard is :func:`_restated_program_text` run over every added or edited
    clause of a batch.  Off by default since DESIGN 20.14; ``RLCRAFTER_STAGING_GUARD=1``
    (``learning.staging_guard`` in ``rlcrafter/limits.yaml``) turns it on.
    It is staging-only either way: replay never consults it.  A value other
    than 0 or 1 is refused by name.
    """

    from ..limits import LimitsError, get as get_limit

    try:
        return bool(get_limit("learning.staging_guard"))
    except LimitsError as error:
        raise RuleOverlayError(str(error)) from error


def doc_lines(doc: str) -> str:
    """Spell a doc as the comment block the parser reattaches to its clause."""
    if not doc:
        return ""
    return "".join(f"# {line}".rstrip() + "\n" for line in doc.splitlines())


def _one_clause(source: str) -> str:
    if not isinstance(source, str) or not source.strip():
        raise RuleOverlayError("a rule source must be a non-empty string")
    try:
        program = load_program_sources({"edit.dl": source})
    except RuleSyntaxError as error:
        raise RuleOverlayError(str(error)) from error
    # Zero and many are opposite mistakes with opposite repairs, and one
    # sentence served both.  Measured on the glm5.3flash-migrated pool
    # 2026-08-27: a worker staged a source holding a three-line doc block and
    # no clause, and "must contain exactly one" told it that it had written too
    # many -- pointing at a split it could not make.  The non-empty-string
    # guard above does not catch it, because a comment is not empty.
    if not program.items:
        raise RuleOverlayError(
            "this edit has a doc comment but no Datalog clause -- nothing was "
            "staged from it. A clause ends in '.'; the '# ...' lines above it "
            "are its doc and do not count. If you meant to write one, the "
            "source was probably cut off before it arrived"
        )
    if len(program.items) > 1:
        raise RuleOverlayError(
            f"this edit holds {len(program.items)} Datalog clauses and an "
            f"edit takes one. Stage them together with operations=[...], which "
            f"applies the whole list as one atomic append -- that is what a "
            f"consumer and its producer need"
        )
    # Normalizing through the parser keeps the doc the clause carries and drops
    # comments that would not reattach, so what is stored is what replays.
    clause = program.items[0]
    return doc_lines(clause.doc) + clause.text.strip()


def reader_block(source: str) -> str:
    """One Python reader as the clause text that defines it (the ``.code python`` fence)."""

    if not isinstance(source, str) or not source.strip():
        raise RuleOverlayError("a reader source must be a non-empty string")
    lines = source.strip("\n").split("\n")
    first = next((line.strip() for line in lines if line.strip()), "")
    if first == READER_OPEN:
        return source.strip()
    doc: list[str] = []
    while lines and lines[0].strip().startswith("#") and not lines[0].strip().startswith("#!"):
        # A leading comment block is the clause's doc, as above any clause;
        # a Python comment inside the block would be Python, so the doc is
        # only what precedes the first code line.
        doc.append(lines.pop(0).strip())
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        raise RuleOverlayError("this reader source holds a comment and no Python")
    return "\n".join((*doc, READER_OPEN, "\n".join(lines).strip("\n"), CODE_CLOSE))


def _find_clause(program: Program, identifier: str) -> "Clause | FunctionClause":
    matches = [item for item in program.items if item.identifier == identifier]
    if len(matches) > 1:
        raise RuleOverlayError(f"ambiguous rule id {identifier!r}; the intermediate tree contains duplicate clauses")
    clause = matches[0] if matches else None
    if clause is None:
        nearby = sorted(item.identifier for item in program.items)[:12]
        suffix = f"; current ids include {nearby!r}" if nearby else ""
        raise RuleOverlayError(f"unknown or stale rule id {identifier!r}{suffix}")
    return clause


def _apply_one_edit(
    updated: dict[str, str],
    edit: RuleEdit,
    current: Program,
    rule_directory: str | Path | None,
) -> tuple[Program, str]:
    """Apply one operation's text to ``updated`` and name the clause it left.

    Parsing happens here because an edit or a delete addresses a clause by id
    and an add has to be found again afterwards.  The *validators* deliberately
    do not: whether the rules are a valid program is a property of the tree a
    batch produces, not of each half-applied state on the way there.
    """

    if edit.operation == "interface":
        try:
            apply_interface_patch(updated, edit.file, edit.source)
            return replace(current, sources=dict(updated)), ""
        except (SubstepError, RuleSyntaxError) as error:
            raise RuleOverlayError(str(error)) from error
    if edit.operation == "add":
        file = _safe_file(edit.file)
        existing = updated.get(file, "")
        separator = "" if not existing else "\n" if existing.endswith("\n") else "\n\n"
        updated[file] = existing + separator + edit.source.strip() + "\n"
    else:
        clause = _find_clause(current, edit.rule_id)
        file = _safe_file(clause.source)
        text = updated[file]
        replacement = edit.source.strip() if edit.operation == "edit" else ""
        # The doc block above a clause is part of it: an edit replaces it and a
        # delete removes it, so explanations never orphan onto a neighbour.
        begin = clause.doc_start if clause.doc_start >= 0 else clause.start
        updated[file] = text[:begin] + replacement + text[clause.end :]

    try:
        # Only offsets in this file moved. Reparse it for the next operation's
        # identity lookup; resolving and validating the complete program here
        # used to repeat thousands of untouched clauses for every pending edit.
        facts, rules, functions, readers = parse_program_source(file, updated[file])
        program = replace(
            current,
            facts=tuple(c for c in current.facts if c.source != file) + facts,
            rules=tuple(c for c in current.rules if c.source != file) + rules,
            functions=tuple(c for c in current.functions if c.source != file) + functions,
            readers=tuple(c for c in current.readers if c.source != file) + readers,
            sources=dict(updated),
        )
    except RuleSyntaxError as error:
        raise RuleOverlayError(str(error)) from error

    replacement_id = ""
    if edit.operation != "delete":
        target_file = edit.file if edit.operation == "add" else file
        expected = next(c for group in parse_program_source("edit.dl", edit.source) for c in group)
        matches = [
            clause
            for clause in program.items
            if clause.source == target_file
            and clause.text.strip() == expected.text.strip()
            and clause.doc == expected.doc
        ]
        if not matches:
            raise RuleOverlayError("the edited rule could not be identified after parsing")
        replacement_id = matches[-1].identifier
    return program, replacement_id


def apply_rule_edits(
    sources: Mapping[str, str],
    edits: Sequence[RuleEdit],
    *,
    rule_directory: str | Path | None = None,
) -> tuple[dict[str, str], Program, tuple[str, ...]]:
    """Apply operations as one batch and validate the tree they produce.

    A batch is one transaction, so it is judged once, on its result.  It used
    to be judged after every operation -- the append was atomic and the
    validation was not -- which made the order of the entries load-bearing and
    reintroduced exactly the failure batch staging exists to end: a consumer
    staged before its producer.  Measured 2026-08-27 on the
    glm5.3flash-migrated pool, turns 68 and 69: the same nineteen operations,
    the two `edit`s moved from the front to the back and nothing else changed,
    went from ``substep 'restructure' reads undeclared relations: aw_wrap_w4``
    to a clean dry run.  The worker recovered by hand-topologically-sorting the
    batch, which is a sort it can only perform when one exists -- renaming a
    relation across its producer and its consumer has no admissible order at
    all, since whichever moves first leaves the other reading a head nothing
    derives.

    What does not change: nothing is published until the final tree validates,
    a failure attributable to one entry still names it via
    ``RuleOverlayError.index``, and an already-unstratifiable base stays
    editable.  The stratification comparison is against the tree as it stood
    before the batch, which is the same rule at batch granularity: the batch
    is refused when the batch is what breaks it.
    """

    updated = dict(sources)
    current = load_program_sources(updated, rule_directory=rule_directory)
    program = current
    identifiers: list[str] = []
    for index, edit in enumerate(edits):
        budget.check()
        if not isinstance(edit, RuleEdit):
            raise RuleOverlayError("only a RuleEdit can be applied", index=index)
        try:
            program, replacement_id = _apply_one_edit(
                updated, edit, program, rule_directory
            )
        except RuleOverlayError as error:
            raise RuleOverlayError(str(error), index=index) from error
        identifiers.append(replacement_id)

    try:
        # Bind Rust functions and validate cross-file syntax only on the final
        # atomic tree, including interface edits earlier in the same batch.
        program = load_program_sources(updated, rule_directory=rule_directory)
        validate_publications(program)
        # A removal is judged on what the whole batch leaves: its clauses and
        # its consumers may go in the same batch.  Checked before assembly so
        # the refusal names the removal rather than the orphan it would leave.
        check_removals(sources, updated, program, before_program=current)
        pipeline = assemble_pipeline(program)
        # The ownership the contracts state, over every clause head: reserved
        # relations are derived by no clause, and a final output only by the
        # stage that declares it.
        check_program(program, pipeline)
    except (RuleSyntaxError, EmitError, SubstepError) as error:
        raise RuleOverlayError(str(error)) from error

    # Stratifiability is part of "the complete Datalog is valid", and it was the
    # part staging did not check: a clause recursing through negation was
    # accepted, published to every worker at once, and then killed each of their
    # next checks -- minutes apiece, and never the check of the worker that
    # wrote it.  Measured 2026-08-23: 12 of 42 checks, seven of eight workers.
    # It costs 9ms over a 1,492-rule base against the 206s replay beside it.
    #
    # Refused only when this batch is what breaks it.  A base that is ALREADY
    # unstratifiable has to stay editable or the pool deadlocks -- the repair
    # would be refused for leaving the tree in the state it was already in, and
    # a two-clause fix could never land its first half.
    broken = stratification_error(program)
    if broken is not None and stratification_error(current) is None:
        subject = "this clause" if len(identifiers) == 1 else "this batch"
        raise RuleOverlayError(
            f"{subject} makes the shared rule base unstratifiable: {broken}"
        )

    # A defined function is compiled before it lands, staging-only like the
    # refusal below: the FlowLog engine compiles the whole stage's Rust as
    # one module on every worker's next evaluation, so one block that does
    # not build would refuse every function program of every peer at once
    # -- the same flatline the untranslatable-clause hole produced on
    # qwen3.8 at sequence 48, with no clause to delete in sight.  rustc's
    # diagnostics come back re-based onto the block's own lines; the policy
    # lint (no unsafe code, no I/O, no state, no identity literals) runs
    # first because its sentence is the one a reader can act on.
    for index, (edit, identifier) in enumerate(zip(edits, identifiers)):
        budget.check()
        if edit.operation not in {"add", "edit"}:
            continue
        landed = program.clause(identifier)
        if isinstance(landed, ReaderClause):
            # Input loaders are independent of relation stages. Their relation
            # ownership was checked with the whole program above.
            from ..reader.extension import ReaderError, check_reader
            try:
                check_reader(landed)
            except ReaderError as error:
                raise RuleOverlayError(str(error), index=index) from error
            continue
        if not isinstance(landed, FunctionClause):
            continue
        try:
            check_function(landed)
        except FunctionError as error:
            raise RuleOverlayError(str(error), index=index) from error

    # The guarded-enumeration refusal, staging-only on purpose: the log's
    # historical clauses replay untouched (replay_rule_edits does not come
    # here), so a base that grew tables stays replayable while no new entry
    # can land.  Deletions never fire it, which keeps the cleanup path open.
    # One of the two structural constraints DESIGN 10.1 keeps, behind
    # RLCRAFTER_STAGING_GUARD; the refusal names the constraint and what it
    # found, and says nothing about how to write the clause instead.
    if not staging_guard():
        return updated, program, tuple(identifiers)
    columns = evidence_columns(program.rules)
    stated = _stated_cells(program)
    for index, (edit, identifier) in enumerate(zip(edits, identifiers)):
        if edit.operation not in {"add", "edit"}:
            continue
        clause = program.clause(identifier)
        if clause is None or isinstance(clause, (FunctionClause, ReaderClause)):
            continue
        restated = _restated_program_text(clause, columns, stated)
        if restated is None:
            continue
        constant, relation, column = restated
        if isinstance(constant, int):
            raise RuleOverlayError(
                f"{constant} is one program's own identity: {relation}.{column} "
                "carries an id minted per program (a binary, function, "
                "instruction, block or value), and this clause pins it. The "
                "anti-enumeration guard refuses a clause that names one "
                "program's constant (RLCRAFTER_STAGING_GUARD, on in this run).",
                index=index,
            )
        raise RuleOverlayError(
            f"{constant!r} is one program's text: the clause names it in "
            f"{relation}.{column}, a column that carries program text, so the "
            "clause is one entry of a table over the programs it was written "
            "against. The anti-enumeration guard refuses a clause that names "
            "one program's constant (RLCRAFTER_STAGING_GUARD, on in this run). "
            "Exempt: language tokens (types, opcodes, predicates, families, "
            "register names, the constants 0, 1 and -1), library_* cells, C "
            "standard library names, and any value the base itself states as "
            "a fact in that column.",
            index=index,
        )
    return updated, program, tuple(identifiers)


def apply_rule_edit(
    sources: Mapping[str, str],
    edit: RuleEdit,
    *,
    rule_directory: str | Path | None = None,
) -> tuple[dict[str, str], Program, str]:
    """Apply one operation atomically and return its validated effective tree."""

    updated, program, identifiers = apply_rule_edits(
        sources, (edit,), rule_directory=rule_directory
    )
    return updated, program, identifiers[0]


def replay_rule_edits(
    sources: Mapping[str, str],
    edits: Sequence[RuleEdit],
    *,
    rule_directory: str | Path | None = None,
) -> tuple[dict[str, str], Program]:
    """Replay an already-validated ordered log and validate the result once.

    Every operation in the log was validated against the base it was staged on,
    so replaying does not re-prove them one at a time; it applies the text
    operations in order and validates what they produce. Only an operation that
    addresses an existing clause needs the tree parsed to find it, so a run of
    additions costs nothing, and a long shared log stays cheap to materialize.

    Use :func:`apply_rule_edit` for an operation that has not been validated yet.
    """

    updated = dict(sources)
    parsed: Program | None = None
    for edit in edits:
        if edit.operation == "interface":
            try:
                apply_interface_patch(updated, edit.file, edit.source)
            except SubstepError as error:
                raise RuleOverlayError(str(error)) from error
            parsed = None
            continue
        if edit.operation == "add":
            file = _safe_file(edit.file)
            existing = updated.get(file, "")
            separator = (
                "" if not existing else "\n" if existing.endswith("\n") else "\n\n"
            )
            updated[file] = existing + separator + edit.source.strip() + "\n"
            parsed = None
            continue
        if parsed is None:
            parsed = load_program_sources(updated, rule_directory=rule_directory)
        clause = _find_clause(parsed, edit.rule_id)
        file = _safe_file(clause.source)
        text = updated[file]
        replacement = edit.source.strip() if edit.operation == "edit" else ""
        begin = clause.doc_start if clause.doc_start >= 0 else clause.start
        updated[file] = text[:begin] + replacement + text[clause.end :]
        parsed = None
    try:
        program = load_program_sources(updated, rule_directory=rule_directory)
        validate_publications(program)
        pipeline = assemble_pipeline(program)
        check_program(program, pipeline)
    except (RuleSyntaxError, EmitError, SubstepError) as error:
        raise RuleOverlayError(str(error)) from error
    return updated, program


def build_rule_edit(
    *,
    operation: str,
    rule_id: str = "",
    file: str = "",
    source: str = "",
) -> RuleEdit:
    """Build one validated operation from the tool-facing arguments."""

    if operation == "interface":
        return RuleEdit("interface", file=file, source=source, rule_id=rule_id)
    if operation == "add":
        edit = RuleEdit("add", file=file, source=source)
    elif operation == "edit":
        edit = RuleEdit("edit", rule_id=str(rule_id), source=source)
    elif operation == "delete":
        return RuleEdit("delete", rule_id=str(rule_id))
    else:
        raise RuleOverlayError("operation must be add, edit, delete, or interface")
    _refuse_variable_uuid_kind(edit.source)
    return edit


def _interface_file(name: str) -> str:
    if not isinstance(name, str) or not name.isidentifier():
        raise RuleOverlayError(
            f"a substep's name is an identifier, not {name!r}; its interface "
            "lives at interfaces/<name>.yaml and its clauses at <name>.90_llm.dl"
        )
    return f"interfaces/{name}.yaml"


def build_substep_edit(
    *,
    name: str,
    step: str,
    guideline: str,
    inputs: object = None,
    outputs: object = None,
    vocabulary: object = None,
    control: str = "",
    implementation: object = None,
) -> RuleEdit:
    """The ``interface`` operation that creates substep ``name``, whole.

    What add_step logs: the creation document carries the phase, the
    guideline, the three relation lists and the control, so replaying the
    log rebuilds the declaration exactly.  Whether the declaration is
    admitted -- its name, its step, its routing -- is judged on the tree the
    batch produces (``steps.substeps_for``), like every other operation.
    """

    file = _interface_file(name)
    try:
        source = substep_document(
            step=step,
            guideline=guideline,
            inputs=inputs,
            outputs=outputs,
            vocabulary=vocabulary,
            control=control,
            implementation=implementation,
        )
    except SubstepError as error:
        raise RuleOverlayError(f"substep {name!r}: {error}") from error
    return RuleEdit("interface", file=file, source=source)


def build_removal_edit(name: str) -> RuleEdit:
    """The ``interface`` operation that removes substep ``name``: its tombstone."""

    return RuleEdit("interface", file=_interface_file(name), source=TOMBSTONE)


def _refuse_variable_uuid_kind(source: str) -> None:
    """Refuse, at staging, a ``uuid`` whose kind is not a literal string.

    Checked on the tool path (build_rule_edit) and not in the parser or in
    RuleEdit.load: a logged operation replays exactly as it was written, and
    the one preflight log that holds this shape (sequence 92, edited out at
    154) must keep replaying.  The reference evaluator refuses the same
    clause when it compiles the rule (engine.variable_uuid_kind), so what is
    admitted here runs under both engines.
    """

    program = load_program_sources({"edit.dl": source})
    for clause in program.items:
        if variable_uuid_kind_in(clause) is None:
            continue
        raise RuleOverlayError(
            f"edit.dl:{clause.line}: uuid kind must be a literal non-empty "
            'string. Write X = uuid("kind", Origin...) -- the literal names '
            "the structure and the origins follow it. Every engine reads the "
            "kind when it translates the clause, so a variable or a number in "
            "that position is a clause no engine can run, even one bound to a "
            "string"
        )


class RuleOverlay:
    """Mutable staged edits over one effective repository tree."""

    def __init__(
        self,
        program: Program,
        *,
        base_revision: str,
    ):
        self.base_revision = base_revision
        self.program = program
        self._sources = dict(program.sources)
        self._pending: list[RuleEdit] = []

    @property
    def pending(self) -> tuple[RuleEdit, ...]:
        return tuple(self._pending)

    def stage(self, edit: RuleEdit) -> dict[str, object]:
        return self.stage_all((edit,))[0]

    def stage_all(self, edits: Sequence[RuleEdit]) -> list[dict[str, object]]:
        """Stage operations as one batch, validated on the tree they produce.

        Staging them one at a time would judge every intermediate tree, which
        is what made a batch's order load-bearing -- see ``apply_rule_edits``.
        """

        items = tuple(edits)
        if not all(isinstance(edit, RuleEdit) for edit in items):
            raise RuleOverlayError("an overlay can stage only a RuleEdit")
        sources, program, identifiers = apply_rule_edits(
            self._sources,
            items,
            rule_directory=self.program.rule_directory or None,
        )
        self._sources = sources
        self.program = program
        first = len(self._pending) + 1
        self._pending.extend(items)
        results: list[dict[str, object]] = []
        for offset, (edit, replacement_id) in enumerate(zip(items, identifiers)):
            result: dict[str, object] = {
                "staged": True,
                "operation": edit.operation,
                "draft_revision": program.revision,
                "staged_edits": first + offset,
            }
            if replacement_id:
                result["rule_id"] = replacement_id
            results.append(result)
        return results

    def edit_rule(
        self,
        *,
        operation: str,
        rule_id: str = "",
        file: str = "",
        source: str = "",
    ) -> dict[str, object]:
        return self.stage(
            build_rule_edit(
                operation=operation, rule_id=rule_id, file=file, source=source
            )
        )

    def rebase(self, program: Program) -> None:
        """Adopt a new authoritative base, dropping what is now part of it.

        A worker's view of the shared rule base moves when it stages an
        operation and when a peer does; both land here, so the overlay never
        holds an edit the shared base already contains.
        """

        self.program = program
        self._sources = dict(program.sources)
        self._pending.clear()


__all__ = [
    "RuleEdit",
    "build_removal_edit",
    "build_rule_edit",
    "build_substep_edit",
    "replay_rule_edits",
    "RuleOverlay",
    "staging_guard",
    "RuleOverlayError",
    "apply_rule_edit",
    "apply_rule_edits",
    "doc_lines",
]
