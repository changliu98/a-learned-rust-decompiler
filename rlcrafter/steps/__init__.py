"""The trusted contracts and the learner's own stages (DESIGN 20.120, 20.131, 20.132).

The pipeline is the learner's: every **stage** is one source in the rule log,
``interfaces/<name>.yaml``, declaring its phase (``compute``, ``resolve``,
``emit``, ``reconstruct``; ``contracts/resolve.yaml``), guideline, inputs,
outputs, vocabulary and control.  Its clauses file under ``<name>.90_llm.dl``.
Nothing ships: with an empty log there is no stage, and the pipeline emits
nothing.  :func:`substeps_for` builds the stage set from a program's own
interface sources and refuses, by name, every declaration the contracts do not
admit: a reserved name; a reserved relation; a relation with two owners; a
stage reading what a contract publishes after the fixed point; a stage reading
across phases (:func:`_phase_faults`); reconstruction steps that do not form
one chain (:func:`_step_faults`).

The **contracts**, ``rlcrafter/contracts/<name>.yaml``, state what stays
trusted around the stages: the reader's relations, the binary context, the
library module, the text assembler, the function plan, the item placements,
the signature rows, the oracle and the stage controls.  Each names the
relations it reserves, by exact name or by family prefix, and those are what no
stage may own, state or derive.

The interface is the whole contract between a stage and the rest of the run.
``inputs`` name the relations its clauses read across its boundary (the
evidence and other stages' declared outputs, within its phase's reads);
``outputs`` name what it derives for others, one owner per relation; a relation
it derives and does not declare is private to it.  ``vocabulary`` names its
relations whose rows are language data rather than claims about the program
being decompiled; only those may be *stated* as ground facts.  ``control``
attaches a trusted stage control: ``fixpoint`` (the default) evaluates the
stage's rules to one stratified fixpoint, ``imperative`` runs a relation pass
(``contracts/imperative.md``), and ``pass: reconstruction`` declares a
reconstruction step over complete Rust (``contracts/reconstruction.md``;
``pass: optimization`` is the spelling published before DESIGN 20.224 and
reads as the same thing).

The engine runs every stage as its own Datalog program in the dependency order
the declarations imply (``rlcrafter/engine/engine.py``, ``assemble_pipeline``);
each stage's ``run`` receives a :class:`SubstepRun` bound to its own program
and evaluator, seeing exactly the rows its boundary admits.  The class is still
called :class:`Substep` and a stage's phase is its ``step`` field: the names
the engine, the tools and the rule log grew up with.
"""

from __future__ import annotations

import copy
import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Protocol

import yaml

from ..input_kind import STEP_DIRECTORY
from ..kept import MISSING, Kept

if TYPE_CHECKING:
    from ..engine import Value


class SubstepError(Exception):
    """A step, contract or substep declaration, or a program's use of one, is invalid."""


class SubstepRun(Protocol):
    """What a substep's ``run`` may touch during its stage of one run.

    The handle is the stage's whole world.  ``rows`` reads within the declared
    boundary -- the substep's own relations and its declared inputs, as landed
    when the stage was scheduled, plus whatever this turn added.  ``add``
    asserts a fact as trusted control code into one of the substep's declared
    private controls -- never into a relation the substep's own rules derive;
    ``publish`` projects a derived parent onto an explicitly declared trusted
    output; ``evaluate`` advances the substep's own evaluator over its own rules.
    Everything derived, asserted, or projected here reaches shared knowledge only
    when the stage completes and the scheduler lands its result.
    """

    @property
    def revision(self) -> str: ...

    def rows(self, relation: str) -> tuple[tuple["Value", ...], ...]: ...

    def add(
        self,
        relation: str,
        *values: "Value",
        parents: tuple[str, ...] = (),
        detail: str = "",
    ) -> bool: ...

    def publish(
        self,
        relation: str,
        *values: "Value",
        parents: tuple[str, ...],
        detail: str = "",
    ) -> bool: ...

    def evaluate(self) -> int:
        """Evaluate the substep's own rules to a stratified fixpoint."""
        ...

    def check_evaluation_deadline(self) -> None:
        """Fail when the selected backend's whole-pipeline budget is spent."""
        ...


CONTRACT_NAMES: tuple[str, ...] = (
    "reader",
    "library",
    "emit",
    "oracle",
    "controls",
    "signature",
    "function_plan",
    "rust_items",
    "binary_context",
    "resolve",
    "declared",
)
CONTROLS: tuple[str, ...] = ("fixpoint", "optimization", "imperative")
# The phases of a learned pipeline (contracts/resolve.yaml): compute recovers structure
# and values from the input facts, resolve settles one statement, type and name per node,
# emit writes the resolved program as text rows: machine-level Rust with every target
# instruction accounted for. Reconstruct turns that Rust into source-level Rust (DESIGN
# 20.224): its relation stages are analyses over all the evidence and every earlier
# phase's outputs, and its reconstruction steps (``pass: reconstruction``,
# contracts/reconstruction.md) rewrite the complete Rust after emission, in one chain.
# ``PHASE_READS`` is what each phase may read beyond its own phase's outputs; ``evidence``
# is every relation no stage produces (the reader's facts and clauses, the library
# module). ``EMIT_OWNED`` is what only an emit stage may own: the text rows
# (contracts/emit.yaml), the statement spans (contracts/function_plan.yaml) and the item
# placements (contracts/rust_items.yaml).
PHASES: tuple[str, ...] = ("compute", "resolve", "emit", "reconstruct")
PHASE_READS: dict[str, tuple[str, ...]] = {
    "compute": ("evidence",),
    "resolve": ("evidence", "compute"),
    "emit": ("resolve",),
    "reconstruct": ("evidence", "compute", "resolve", "emit"),
}
# The phase of a reconstruction step, and the spellings of its ``pass:`` field. The second
# is what the rule log holds from before DESIGN 20.224; no published document is rewritten.
STEP_PHASE = "reconstruct"
PASSES: tuple[str, ...] = ("reconstruction", "optimization")
EMIT_OWNED: frozenset[str] = frozenset({
    "rust_emit_unit", "rust_emit_node", "rust_emit_edge", "rust_emit_text", "rust_emit_span", "rust_emit_item",
})
CONTRACT_DIRECTORY = Path(__file__).resolve().parent.parent / "contracts"


@dataclass(frozen=True)
class Substep:
    """One agent-declared substep behind a declared semantic boundary.

    ``step`` is the stage's phase (``compute``, ``resolve``, ``emit`` or
    ``reconstruct``; a reconstruction step is in the last) and ``control`` the stage
    control it attaches (``optimization`` is the control of a reconstruction step, the
    name the contracts' revision holds).  ``controls`` and ``publishes`` are the trusted control's own
    relations -- private seeds only its ``run`` asserts, and outputs only its
    ``run`` projects -- and are set by the control, never declared.
    """

    name: str
    guideline: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    controls: tuple[str, ...] = ()
    publishes: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    vocabulary: tuple[str, ...] = ()
    topics: tuple[tuple[str, str], ...] = ()
    step: str = ""
    control: str = "fixpoint"
    role: str = "analysis"
    group: str = ""
    representation: str = ""

    def __post_init__(self) -> None:
        if self.role not in ('step', 'analysis'):
            raise SubstepError('stage role must be step or analysis')
        if self.role == 'step' and self.control == 'optimization':
            raise SubstepError('representation steps belong to compute, resolve and emit; a reconstruction step has '
                               'its own lineage contract (contracts/reconstruction.md)')
        if self.role == 'step' and self.step == STEP_PHASE:
            raise SubstepError(f'stage {self.name!r}: a reconstruct stage declared with a phase is an analysis; the '
                               'Rust it reads is rewritten by a reconstruction step (pass: reconstruction, '
                               'contracts/reconstruction.md)')
        if self.role == 'step' and (not self.representation or self.representation not in self.outputs):
            raise SubstepError('a representation step must declare its representation output')
        if self.role == 'analysis' and self.representation:
            raise SubstepError('an analysis cannot declare a full representation')
        if not self.name or not self.name.isidentifier():
            raise SubstepError(f"substep name {self.name!r} must be an identifier")
        if not isinstance(self.guideline, str) or not self.guideline.strip():
            raise SubstepError(f"substep {self.name!r} must declare its guideline")
        if self.step and self.control != "optimization" and self.step not in PHASES:
            raise SubstepError(
                f"stage {self.name!r} declares phase {self.step!r}; a stage's phase is one of "
                f"{', '.join(PHASES)} (contracts/resolve.yaml)"
            )
        if self.control not in CONTROLS:
            raise SubstepError(
                f"substep {self.name!r} attaches control {self.control!r}; the "
                f"stage controls are {', '.join(CONTROLS)} (contracts/controls.yaml)"
            )
        for label, relations in (
            ("input", self.inputs),
            ("output", self.outputs),
            ("control", self.controls),
            ("publication", self.publishes),
            ("optional output", self.optional),
            ("vocabulary", self.vocabulary),
        ):
            seen: set[str] = set()
            for relation in relations:
                if not isinstance(relation, str) or not relation:
                    raise SubstepError(
                        f"substep {self.name!r} has an invalid {label} relation"
                    )
                if relation in seen:
                    raise SubstepError(
                        f"substep {self.name!r} declares {label} {relation!r} twice"
                    )
                seen.add(relation)
        crossed = sorted(
            (set(self.inputs) & set(self.outputs))
            | (set(self.inputs) & set(self.controls))
            | (set(self.outputs) & set(self.controls))
        )
        if crossed:
            raise SubstepError(
                f"substep {self.name!r} declares relations in more than one of "
                f"inputs, outputs, and controls: {', '.join(crossed)}"
            )
        undeclared_publications = sorted(set(self.publishes) - set(self.outputs))
        if undeclared_publications:
            raise SubstepError(
                f"substep {self.name!r} publishes relations it does not declare "
                f"as outputs: {', '.join(undeclared_publications)}"
            )
        undeclared_optional = sorted(set(self.optional) - set(self.outputs))
        if undeclared_optional:
            raise SubstepError(
                f"substep {self.name!r} declares optional outputs it does not "
                f"declare as outputs: {', '.join(undeclared_optional)}"
            )
        both = sorted(set(self.optional) & set(self.publishes))
        if both:
            raise SubstepError(
                f"substep {self.name!r} declares {', '.join(both)} as both a "
                "trusted publication and an optional output"
            )
        # Vocabulary is what this substep's own clauses may state.  A declared
        # input is owned by another stage, and a control or a publication is
        # written by trusted ``run`` alone, so none of them can also be a
        # relation these rules state.
        misowned = sorted(
            set(self.vocabulary)
            & (set(self.inputs) | set(self.controls) | set(self.publishes))
        )
        if misowned:
            raise SubstepError(
                f"substep {self.name!r} declares {', '.join(misowned)} as "
                "vocabulary its rules may state, but also as an input, a "
                "control, or a trusted publication"
            )

    def run(self, step: SubstepRun) -> int:
        """Control one run of this substep; the default is a single fixpoint."""
        return step.evaluate()


def _relations(names: str) -> tuple[str, ...]:
    return tuple(names.split())


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that refuses silently shadowed interface entries."""


def _unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    values: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in values:
            raise SubstepError(f"duplicate YAML key {key!r}")
        values[key] = loader.construct_object(value_node, deep=deep)
    return values


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _unique_mapping,
)


# libyaml's parser under the reference loader's own resolver and constructors, where PyYAML
# was built with it. The pure-Python scanner took a third of every pipeline assembly on the
# 55 interface documents of sequence 15745 (5.6 MB with their Python sources; DESIGN 20.222).
_FAST_LOADERS: dict[type, type | None] = {}
# Text both parsers are given alike: printable ASCII and line feeds. Any other text is the
# reference loader's alone.
_NOT_PLAIN = re.compile(r"[^\n\x20-\x7e]")


def _fast_loader(reference: type) -> type | None:
    try:
        return _FAST_LOADERS[reference]
    except KeyError:
        pass
    base = getattr(yaml, "CSafeLoader", None)
    fast = None
    if base is not None and reference is yaml.SafeLoader:
        fast = base
    elif base is not None and reference is _UniqueKeyLoader:
        fast = type("_FastUniqueKeyLoader", (base,), {"__doc__": _UniqueKeyLoader.__doc__})
        fast.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)
    _FAST_LOADERS[reference] = fast
    return fast


def load_yaml(text: object, reference: type = _UniqueKeyLoader) -> object:
    """Read one YAML document as ``reference`` reads it.

    Plain text is parsed by libyaml and constructed by the reference loader's
    constructors. Text that is not plain, and text libyaml does not read without
    an error, is read by the reference loader itself: a refusal is the reference
    loader's refusal, word for word.
    """

    fast = _fast_loader(reference)
    if fast is not None and isinstance(text, str) and _NOT_PLAIN.search(text) is None:
        try:
            return yaml.load(text, Loader=fast)
        except Exception:  # the reference loader reads it again and answers
            pass
    return yaml.load(text, Loader=reference)


def _reading_bound() -> int:
    from ..limits import get as get_limit

    return int(get_limit("pipeline.reading_cache_mib")) << 20


# What one interface text reads as, what one stage builds as, and the stage set of one tree
# (DESIGN 20.222). Each is a function of the texts named in its key and of nothing else.
_PATCHES = Kept(_reading_bound)
_STAGES = Kept(_reading_bound)
_STAGE_SETS = Kept(_reading_bound)
_MERGED = Kept(_reading_bound)


def _load_mapping(path: Path, what: str) -> dict[str, object]:
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except (OSError, yaml.YAMLError, SubstepError) as error:
        raise SubstepError(f"cannot load {what} {path}: {error}") from error
    if not isinstance(document, dict) or not all(
        isinstance(field, str) for field in document
    ):
        raise SubstepError(f"{what} {path} must be a string-keyed mapping")
    if document.get("version") != 1:
        raise SubstepError(f"{what} {path} must declare version 1")
    return document


def _relation_text(path: Path, field: str, value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, str):
        raise SubstepError(f"{path} field {field!r} must be whitespace-separated text")
    names = _relations(value)
    bad = [name for name in names if not name.isidentifier()]
    if bad:
        raise SubstepError(f"{path} field {field!r} names non-identifiers: {', '.join(bad)}")
    doubled = sorted({name for name in names if names.count(name) > 1})
    if doubled:
        raise SubstepError(f"{path} field {field!r} names {', '.join(doubled)} twice")
    return names


def _column_table(path: Path, field: str, value: object) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise SubstepError(f"{path} field {field!r} must map relation names to columns")
    table: list[tuple[str, tuple[str, ...]]] = []
    for name, columns in value.items():
        if not isinstance(name, str) or not name.isidentifier():
            raise SubstepError(f"{path} field {field!r} has an invalid relation name {name!r}")
        if not isinstance(columns, str) or not columns.split():
            raise SubstepError(f"{path} relation {name!r} must list its columns as text")
        names = tuple(columns.split())
        if not all(column.isidentifier() for column in names):
            raise SubstepError(f"{path} relation {name!r} has a non-identifier column")
        table.append((name, names))
    return tuple(table)

# ------------------------------------------------------------ the contracts


@dataclass(frozen=True)
class Contract:
    """One trusted contract: prose, the relations it documents, what it reserves."""

    name: str
    summary: str
    prose: str
    relations: tuple[tuple[str, tuple[str, ...]], ...] = ()
    published: tuple[tuple[str, tuple[str, ...]], ...] = ()
    reserved: tuple[str, ...] = ()
    reserved_prefixes: tuple[str, ...] = ()
    unrouted: tuple[str, ...] = ()
    versions: tuple[tuple[str, int], ...] = ()
    controls: tuple[tuple[str, str], ...] = ()

    def reserves(self, relation: str) -> bool:
        """Whether no substep may own, state or derive ``relation``."""

        return (
            relation in self.reserved
            or any(name == relation for name, _columns in self.published)
            or any(relation.startswith(prefix) for prefix in self.reserved_prefixes)
        )

    @property
    def reserved_names(self) -> tuple[str, ...]:
        """Every exact name this contract reserves (prefix families excluded)."""

        names = [name for name, _columns in self.published]
        names += [name for name in self.reserved if name not in names]
        names += [
            name
            for name, _columns in self.relations
            if self.reserves(name) and name not in names
        ]
        return tuple(names)


_CONTRACT_FIELDS = frozenset(
    {
        "version",
        "summary",
        "prose",
        "relations",
        "published",
        "reserved",
        "reserved_prefixes",
        "unrouted",
        "versions",
        "controls",
    }
)


def contract_paths(directory: Path = CONTRACT_DIRECTORY) -> tuple[Path, ...]:
    """The trusted contract files, in their fixed order."""

    found = {path.stem: path for path in Path(directory).glob("*.yaml")}
    unknown = sorted(set(found) - set(CONTRACT_NAMES))
    if unknown:
        raise SubstepError(
            f"{directory} holds contract files no trusted code reads: {', '.join(unknown)}"
        )
    missing = [name for name in CONTRACT_NAMES if name not in found]
    if missing:
        raise SubstepError(f"{directory} lacks contract files: {', '.join(missing)}")
    return tuple(found[name] for name in CONTRACT_NAMES)




def _load_contract(path: Path) -> Contract:
    document = _load_mapping(path, "contract")
    unknown = sorted(set(document) - _CONTRACT_FIELDS)
    if unknown:
        raise SubstepError(f"contract {path} has unknown fields: {', '.join(unknown)}")
    texts = {}
    for field in ("summary", "prose"):
        value = document.get(field)
        if not isinstance(value, str) or not value.strip():
            raise SubstepError(f"contract {path} must carry {field} prose")
        texts[field] = value.strip()
    prefixes = tuple(str(document.get("reserved_prefixes") or "").split())
    if not all(prefix.endswith("_") and prefix[:-1].isidentifier() for prefix in prefixes):
        raise SubstepError(f"contract {path} reserved_prefixes must be identifiers ending in _")
    versions = document.get("versions") or {}
    if not isinstance(versions, dict) or not all(
        isinstance(key, str) and isinstance(number, int) and not isinstance(number, bool)
        for key, number in versions.items()
    ):
        raise SubstepError(f"contract {path} versions must map names to integers")
    controls = document.get("controls") or {}
    if not isinstance(controls, dict) or not all(
        isinstance(key, str) and isinstance(text, str) and text.strip()
        for key, text in controls.items()
    ):
        raise SubstepError(f"contract {path} controls must map control names to prose")
    return Contract(
        name=path.stem,
        summary=texts["summary"],
        prose=texts["prose"],
        relations=_column_table(path, "relations", document.get("relations")),
        published=_column_table(path, "published", document.get("published")),
        reserved=_relation_text(path, "reserved", document.get("reserved")),
        reserved_prefixes=prefixes,
        unrouted=_relation_text(path, "unrouted", document.get("unrouted")),
        versions=tuple(sorted(versions.items())),
        controls=tuple((key, " ".join(text.split())) for key, text in controls.items()),
    )


def _load_contracts(directory: Path = CONTRACT_DIRECTORY) -> tuple[Contract, ...]:
    contracts = tuple(_load_contract(path) for path in contract_paths(directory))
    by_name = {contract.name: contract for contract in contracts}
    controls = by_name["controls"]
    if set(controls.reserved) != {"optimization_receipt"}:
        raise SubstepError("contracts/controls.yaml must reserve optimization_receipt and nothing else")
    if {name for name, _prose in controls.controls} != set(CONTROLS):
        raise SubstepError(
            f"contracts/controls.yaml must describe the controls {', '.join(CONTROLS)}"
        )
    return contracts


CONTRACTS: tuple[Contract, ...] = _load_contracts()
CONTRACT_BY_NAME: dict[str, Contract] = {contract.name: contract for contract in CONTRACTS}
UNROUTED: frozenset[str] = frozenset(
    relation for contract in CONTRACTS for relation in contract.unrouted
)
# Stage names that would read as something else: a phase, the base stage,
# the interface directory, a contract, or the stem of a reserved relation
# family (``capstone``, ``data``, ``library``).
RESERVED_NAMES: frozenset[str] = (
    frozenset(PHASES)
    | frozenset({"base", "interfaces", *PASSES})
    | frozenset(CONTRACT_NAMES)
    | frozenset(
        prefix[:-1] for contract in CONTRACTS for prefix in contract.reserved_prefixes
    )
)


def reserving_contract(relation: str) -> str:
    """The contract that reserves ``relation``, or '' when none does."""

    for contract in CONTRACTS:
        if contract.reserves(relation):
            return contract.name
    return ""


@functools.lru_cache(maxsize=1)
def verify_contracts() -> bool:
    """Refuse a contract that disagrees with the trusted code it describes.

    Imported lazily: the reader and the assembler import the engine, which
    imports this module.  The reader's, the binary context's, the function
    plan's, the item placements' and the emission contract's relations and
    publications are checked whole against the code that reads them.  A
    disagreement is a harness fault named here, never a candidate's.
    """

    from ..reader.capstone_input import COLUMNS

    def compare(contract: Contract, table, code: Mapping[str, tuple[str, ...]], where: str) -> None:
        documented = dict(table)
        for relation, columns in code.items():
            if documented.get(relation) != tuple(columns):
                raise SubstepError(
                    f"contracts/{contract.name}.yaml documents {relation}"
                    f"({', '.join(documented.get(relation, ()))}) but {where} has "
                    f"{relation}({', '.join(columns)}); the contract and the code "
                    "must agree"
                )

    reader = CONTRACT_BY_NAME["reader"]
    compare(reader, reader.relations, COLUMNS, "rlcrafter/reader/capstone_input.py")
    stray = sorted(
        name
        for name, _columns in reader.relations
        if name.startswith("capstone_") and name not in COLUMNS
    )
    if stray:
        raise SubstepError(
            f"contracts/reader.yaml documents {', '.join(stray)}, which the reader "
            "does not publish"
        )
    from ..reader.declared import COLUMNS as DECLARED_COLUMNS

    declared = CONTRACT_BY_NAME["declared"]
    compare(declared, declared.relations, DECLARED_COLUMNS, "rlcrafter/reader/declared.py")
    undeclared = sorted(name for name, _columns in declared.relations if name not in DECLARED_COLUMNS)
    if undeclared:
        raise SubstepError(
            f"contracts/declared.yaml documents {', '.join(undeclared)}, which the declared-interface "
            "reader does not publish"
        )
    from ..emit.assemble import COLUMNS as EMIT_COLUMNS, PUBLISHED as EMIT_PUBLISHED

    from ..emit.function_plan import COLUMNS as PLAN_COLUMNS
    from ..emit.rust_spans import COLUMNS as RUST_SPAN_COLUMNS
    plan = CONTRACT_BY_NAME['function_plan']
    compare(plan, plan.relations, {**PLAN_COLUMNS, **RUST_SPAN_COLUMNS}, 'rlcrafter/emit/function_plan.py and rust_spans.py')
    from ..emit.rust_items import COLUMNS as ITEM_COLUMNS
    compare(CONTRACT_BY_NAME['rust_items'], CONTRACT_BY_NAME['rust_items'].relations,
            ITEM_COLUMNS, 'rlcrafter/emit/rust_items.py')

    emit = CONTRACT_BY_NAME["emit"]
    if {name for name, _columns in emit.published} != set(EMIT_PUBLISHED):
        raise SubstepError(
            "contracts/emit.yaml must publish exactly what rlcrafter/emit/assemble.py "
            f"PUBLISHED names: {', '.join(sorted(EMIT_PUBLISHED))}"
        )
    compare(emit, emit.published, EMIT_PUBLISHED, "rlcrafter/emit/assemble.py")
    compare(
        emit,
        emit.relations,
        {f"rust_emit_{suffix}": columns for suffix, columns in EMIT_COLUMNS.items()},
        "rlcrafter/emit/assemble.py",
    )
    return True


def interface_contract(path: Path) -> str:
    """What one shipped file promises the rules staged against it.

    The shipped revision is a hash over this text, one per contract file, and
    NOT over the file's bytes.  A contract carries the relations it documents
    with their columns, what it publishes and reserves, the reader's unrouted
    relations, its version numbers and its control names, and prose.  A staged
    rule is a delta against the reserved names and the columns: replay it onto
    changed ones and it may build a wrong program, so that moves the revision
    and refuses the log by name.  Replay it under different prose and nothing
    about the program changes, so that does not.  (Bytes were hashed until
    2026-09-03, when a paragraph of guidance refused 3,007 logged operations.)

    Every program load computes the revision, so the projection is cached
    per file state (path, modification time, size): parsing the contract
    files on each load cost 28 ms, paid on every staging and replay step.
    """

    path = Path(path)
    try:
        state = path.stat()
    except OSError as error:
        raise SubstepError(f"cannot read shipped interface {path}: {error}") from error
    return _interface_contract(str(path.resolve()), state.st_mtime_ns, state.st_size)


@functools.lru_cache(maxsize=64)
def _interface_contract(location: str, _mtime_ns: int, _size: int) -> str:
    path = Path(location)
    if path.parent.name == "contracts" and path.stem in CONTRACT_NAMES:
        contract = _load_contract(path)
        projection: dict[str, object] = {
            "version": 1,
            "contract": contract.name,
            "relations": {name: list(columns) for name, columns in contract.relations},
            "published": {name: list(columns) for name, columns in contract.published},
            "reserved": list(contract.reserved),
            "reserved_prefixes": list(contract.reserved_prefixes),
            "unrouted": list(contract.unrouted),
            "versions": dict(contract.versions),
            "controls": [name for name, _prose in contract.controls],
        }
    else:
        raise SubstepError(f"{path} is not a shipped contract")
    return json.dumps(projection, sort_keys=True, separators=(",", ":"))


def interface_paths_for(directory: str | Path) -> tuple[Path, ...]:
    """The shipped files whose contracts move the revision of a rule tree: every contract."""

    del directory  # one contract set for every rule tree
    return contract_paths()


# ------------------------------------------------ the agent's interface files

_INTERFACE_FIELDS = ("phase", "pass", "guideline", "inputs", "outputs", "vocabulary", "control", "implementation", "role", "group", "representation")
_RELATION_FIELDS = ("inputs", "outputs", "vocabulary")
TOMBSTONE = "removed: true\n"


def interface_step(source: str) -> str | None:
    """The substep an ``interfaces/<name>.yaml`` source declares, or None."""

    if not source.startswith("interfaces/"):
        return None
    path = Path(source)
    if (
        path.as_posix() != source
        or len(path.parts) != 2
        or path.suffix != ".yaml"
        or not path.stem.isidentifier()
    ):
        raise SubstepError(f"invalid learned interface path {source!r}")
    return path.stem


def _relation_list(field: str, value: object) -> list[str]:
    if value is None:
        return []
    names = value.split() if isinstance(value, str) else value
    if not isinstance(names, list) or any(
        not isinstance(name, str) or not name.isidentifier() for name in names
    ):
        raise SubstepError(
            f"interface {field} must be a list of relation names or whitespace-separated text"
        )
    doubled = sorted({name for name in names if names.count(name) > 1})
    if doubled:
        raise SubstepError(f"interface {field} names {', '.join(doubled)} twice")
    return sorted(names)


def interface_patch(source: str) -> dict[str, object]:
    """Read one interface document: a creation, a patch, or the removal tombstone.

    A document naming ``phase`` (or ``pass``, for a reconstruction step) creates a
    stage and must carry its
    ``guideline``; ``removed: true`` alone removes one; anything else patches
    an existing one, its supplied fields replacing those fields whole.

    One text reads as one document, so a reading is kept and each caller is
    handed its own copy (DESIGN 20.222): an assembly read and validated every
    stage's document again, the 1.6 MB and 2.2 MB Python sources included.
    """

    if not isinstance(source, str):
        return _read_interface_patch(source)
    kept = _PATCHES.get(source)
    if kept is MISSING:
        kept = _PATCHES.put(source, _read_interface_patch(source), 2 * len(source))
    return copy.deepcopy(kept)


def _read_interface_patch(source: str) -> dict[str, object]:
    try:
        document = load_yaml(source)
    except (yaml.YAMLError, SubstepError) as error:
        raise SubstepError(f"invalid interface YAML: {error}") from error
    if not isinstance(document, dict) or not document:
        raise SubstepError("an interface document is a nonempty YAML mapping")
    if "removed" in document:
        if document != {"removed": True}:
            raise SubstepError(
                "a removal is the tombstone `removed: true` and nothing else"
            )
        return {"removed": True}
    unknown = sorted(str(field) for field in document if field not in _INTERFACE_FIELDS)
    if unknown:
        raise SubstepError(
            f"an interface document takes {', '.join(_INTERFACE_FIELDS)} (or the "
            f"tombstone removed: true); {', '.join(unknown)} is not one of them"
        )
    result: dict[str, object] = {}
    for field, value in document.items():
        if field in _RELATION_FIELDS:
            result[field] = _relation_list(field, value)
        elif field == "phase":
            if value not in PHASES:
                raise SubstepError(
                    f"phase {value!r} is not one of {', '.join(PHASES)} (contracts/resolve.yaml)"
                )
            result[field] = value
        elif field == "pass":
            if value not in PASSES:
                raise SubstepError("pass: reconstruction declares a reconstruction step (contracts/reconstruction.md); "
                                   f"{value!r} is no pass kind")
            result[field] = value
        elif field == "implementation":
            if isinstance(value, dict) and value.get('protocol') in ('rlcrafter.relations.v1', 'rlcrafter.relations.v2', 'rlcrafter.relations.v3'):
                from ..rulebase.imperative import specification
            else:
                from ..rulebase.optimization import specification
            result[field] = specification(value)
        elif field == "guideline":
            if not isinstance(value, str) or not value.strip():
                raise SubstepError("a substep's guideline is nonempty prose")
            result[field] = value.strip()
        elif field in ('role', 'group', 'representation'):
            if not isinstance(value, str):
                raise SubstepError(f'{field} must be text')
            if field == 'role' and value not in ('step', 'analysis'):
                raise SubstepError('role must be step or analysis')
            if field == 'representation' and value and not value.isidentifier():
                raise SubstepError('representation must name a relation')
            result[field] = value
        else:
            if value not in ("fixpoint", "imperative"):
                raise SubstepError(
                    f"control {value!r} is not a stage control; choose fixpoint or imperative. "
                    "A reconstruction step is declared with pass: reconstruction (contracts/controls.yaml)"
                )
            result[field] = value
    if "phase" in result and "pass" in result:
        raise SubstepError("an interface declares a phase or a reconstruction step (pass), never both; "
                           "a reconstruction step is in the reconstruct phase")
    if ("phase" in result or "pass" in result) and "guideline" not in result:
        raise SubstepError(
            "a document naming phase creates a stage, and a creation carries "
            "its guideline too"
        )
    return result


def _dump(document: Mapping[str, object]) -> str:
    return yaml.safe_dump(dict(document), sort_keys=True, allow_unicode=True, width=78)


def substep_document(
    *,
    step: str,
    guideline: str,
    inputs: object = None,
    outputs: object = None,
    vocabulary: object = None,
    control: str = "",
    implementation: object = None,
) -> str:
    """The creation document ``add_step`` logs: the whole declaration (``step`` is the phase)."""

    document = {
        "phase": step,
        "guideline": guideline,
        "inputs": inputs if inputs is not None else [],
        "outputs": outputs if outputs is not None else [],
        "vocabulary": vocabulary if vocabulary is not None else [],
        "control": control or "fixpoint",
    }
    if implementation is not None:
        document['implementation'] = implementation
    return _dump(interface_patch(_dump(document)))


def patch_document(fields: Mapping[str, object]) -> str:
    """A patch document from the fields ``edit_step`` was given."""

    supplied = {field: value for field, value in fields.items() if value is not None}
    if not supplied:
        raise SubstepError(
            "an interface edit changes at least one of inputs, outputs, "
            "vocabulary, guideline or control"
        )
    if "phase" in supplied or "pass" in supplied:
        raise SubstepError(
            "a stage's phase is fixed at creation; moving it is delete_step plus add_step, "
            "which one edit_rule batch may carry together with the stage's clauses"
        )
    return _dump(interface_patch(_dump(supplied)))


def _declared_names(sources: Mapping[str, str]) -> list[str]:
    return sorted(
        name for file in sources if (name := interface_step(file)) is not None
    )


def apply_interface_patch(sources: dict[str, str], file: str, source: str) -> None:
    """Apply one interface document to a rule tree's sources, in place.

    A creation writes the whole declaration; a patch merges into the stored
    one; the tombstone deletes the file, so a removed substep leaves no source
    behind and a later creation of the same name starts clean.
    """

    name = interface_step(file)
    if name is None:
        raise SubstepError("an interface edit needs interfaces/<substep>.yaml")
    existing = sources.get(file)
    # The stored text a document makes of the stored text it meets is a function of the two
    # (DESIGN 20.222): a publication wrote the same merged document, Python source and all,
    # when it was prepared, when it landed and when each process replayed it.
    merged = _MERGED.get((existing, source)) if isinstance(source, str) else MISSING
    if merged is not MISSING:
        sources[file] = merged  # type: ignore[assignment]
        return
    patch = interface_patch(source)
    if patch.get("removed"):
        if existing is None:
            raise SubstepError(
                f"there is no stage {name!r} to remove; the declared stages "
                f"are {_declared_names(sources)!r}"
            )
        del sources[file]
        return
    if "phase" in patch or "pass" in patch:
        if existing is not None:
            held = interface_patch(existing)
            raise SubstepError(
                f"stage {name!r} already exists in phase {held.get('phase', STEP_PHASE)!r}: a "
                "document naming phase creates a stage, and a phase is fixed at "
                "creation. edit_step changes its other fields (leave phase "
                "out) and delete_step removes it"
            )
        document: dict[str, object] = {
            "inputs": [],
            "outputs": [],
            "vocabulary": [],
            "control": "fixpoint",
            **patch,
        }
    else:
        if existing is None:
            raise SubstepError(
                f"stage {name!r} is not declared; add_step(name, phase, "
                "guideline, inputs, outputs, vocabulary, control) declares one. "
                f"The declared stages are {_declared_names(sources)!r}"
            )
        document = interface_patch(existing)
        document.update(patch)
    sources[file] = _dump(document)
    if isinstance(source, str):
        _MERGED.put((existing, source), sources[file], len(existing or "") + len(source) + len(sources[file]))


def declared_documents(sources: Mapping[str, str] | None) -> dict[str, dict[str, object]]:
    """Every stage a tree's interface sources declare, by name, unvalidated; ``step`` holds the phase."""

    documents: dict[str, dict[str, object]] = {}
    for file, text in (sources or {}).items():
        name = interface_step(file)
        if name is None:
            continue
        document = dict(interface_patch(text))
        if "phase" in document:
            document["step"] = document.pop("phase")
        if "step" not in document and "pass" not in document:
            raise SubstepError(f"{file} is not a stage declaration: it names no phase (contracts/resolve.yaml)")
        documents[name] = {
            "inputs": [],
            "outputs": [],
            "vocabulary": [],
            "control": "fixpoint",
            **document,
        }
    return documents


def filed_stage(source: str, declared: Iterable[str]) -> str:
    """The stage a clause source files under, resolved against the declared set.

    ``<name>.90_llm.dl`` files under substep ``name`` when ``name`` is
    declared, and under the undeclared ``name`` otherwise -- which assembly
    then refuses by name instead of reading the clause as the base's.  A
    top-level file with no stage prefix (``90_llm.dl``) is the base stage's;
    a nested legacy source files under its directory.
    """

    if "/" in source:
        return source.split("/", 1)[0]
    prefix, dot, rest = source.partition(".")
    if prefix in set(declared):
        return prefix
    if dot and "." in rest and prefix.isidentifier():
        return prefix
    return ""


def _reserved_name(name: str) -> str:
    if name in PHASES:
        return "it is a phase name"
    if name in PASSES:
        return "it names the reconstruction step kind (pass)"
    if name in CONTRACT_NAMES:
        return "it is a contract name"
    if name in {"base", "interfaces"}:
        return f"{name!r} names the base stage or the interface directory"
    if name in RESERVED_NAMES:
        return f"it is the stem of reserved relations ({name}_*)"
    return ""


def _beyond_routing(relation: str) -> str:
    """Why no clause reads ``relation`` under any routing, or '' when one may."""

    for contract in CONTRACTS:
        if any(name == relation for name, _columns in contract.published):
            return (
                f"contracts/{contract.name}.yaml publishes it after the fixed point, "
                "so no clause reads it"
            )
        if contract.name == "controls" and relation in contract.reserved:
            return "contracts/controls.yaml reserves it for a reconstruction step's receipt, which no clause reads"
    return ""


def _view(substep: Substep) -> dict[str, object]:
    result = {
        "guideline": substep.guideline,
        "inputs": list(substep.inputs),
        "outputs": list(substep.outputs),
        "vocabulary": list(substep.vocabulary),
        "control": substep.control,
        "role": substep.role,
        "group": substep.group,
        "representation": substep.representation,
        **({"pass": PASSES[0], "implementation": substep.spec}
           if substep.control == "optimization" else {}),
        **({"implementation": substep.spec} if substep.control == "imperative" else {}),
    }
    if substep.control == "optimization":
        result.pop("control")
    return result


def _phase_words(phase: str) -> str:
    """What a stage of ``phase`` may read, in words a refusal can carry."""

    words = {"evidence": "the input facts, the binary context and the library"}
    parts = [words.get(name, f"what {name} produced") for name in PHASE_READS.get(phase, ())]
    parts.append("its own phase's outputs")
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _phase_faults(ordered, owners) -> list[str]:
    """The phase rule (DESIGN 20.130, contracts/resolve.yaml): what a stage of each phase reads and owns.

    A relation no stage produces is evidence: compute, resolve and reconstruct read it,
    emit does not.  A relation a stage produces is read by stages of the same phase and of
    the phases ``PHASE_READS`` names.  The text rows, statement spans and item placements
    are an emit stage's to own.  A reconstruction step's tables exist after emission and
    are read by later steps alone (:func:`_step_faults`).  Every fault names the stage, the
    relation and the phase involved.
    """

    faults: list[str] = []
    phase_of = {stage.name: stage.step for stage in ordered if stage.control != "optimization"}
    steps = {stage.name for stage in ordered if stage.control == "optimization"}
    for stage in ordered:
        if stage.control == "optimization":
            continue
        phase = stage.step
        reads = PHASE_READS.get(phase, ())
        for relation in stage.outputs:
            if relation in EMIT_OWNED and phase != "emit":
                faults.append(
                    f"{phase} stage {stage.name!r} owns {relation!r}; the text rows, statement spans and item "
                    "placements are an emit stage's to own (contracts/resolve.yaml)"
                )
        for relation in stage.inputs:
            owner = owners.get(relation)
            if owner in steps:
                faults.append(
                    f"{phase} stage {stage.name!r} reads {relation!r}, which reconstruction step {owner!r} returns; "
                    "a step's tables exist after emission and are read by later steps only "
                    "(contracts/reconstruction.md)"
                )
                continue
            if owner is None or owner not in phase_of:
                if "evidence" not in reads:
                    faults.append(
                        f"{phase} stage {stage.name!r} reads {relation!r}, which no stage produces; evidence enters "
                        "through compute and resolve, and an emit stage reads only what resolve produced "
                        "(contracts/resolve.yaml)"
                    )
                continue
            source = phase_of[owner]
            if source != phase and source not in reads:
                faults.append(
                    f"{phase} stage {stage.name!r} reads {relation!r}, which {source} stage {owner!r} produces; "
                    f"{'an' if phase[0] in 'aeiou' else 'a'} {phase} stage reads {_phase_words(phase)} "
                    "(contracts/resolve.yaml)"
                )
    return faults


def _step_faults(ordered, owners) -> list[str]:
    """The chain rule of the reconstruction steps (DESIGN 20.224, contracts/reconstruction.md).

    A step reads the complete Rust, its statement spans and its item placements from one
    place: the emitted Rust, under the three canonical names, or the tables one other step
    returns under those schemas.  The steps form one chain from the emitted Rust, so the
    order is the declared inputs' and the last step's Rust is the judged one.  A step may
    read the lineage a step before it returned, and any relation that is evidence or a
    relation stage's output.  Every fault names the step and the table.
    """

    steps = {stage.name: stage for stage in ordered if stage.control == "optimization"}
    if not steps:
        return []
    from ..rulebase.rust_optimization import EVIDENCE, ITEM, ORIGIN, SOURCE, SPAN

    faults: list[str] = []
    text = (SOURCE, SPAN, ITEM)
    reads: dict[str, str] = {}  # step -> the step whose Rust it reads; '' is the emitted Rust
    for name, stage in steps.items():
        places: set[str] = set()
        for table, schema in stage.spec["inputs"].items():
            owner = owners.get(table)
            if schema in text:
                if table == schema:
                    places.add("")
                elif owner in steps and owner != name and steps[owner].spec["outputs"].get(table) == schema:
                    places.add(owner)
                else:
                    faults.append(
                        f"reconstruction step {name!r} reads {table!r} as {schema}: the emitted Rust is read under "
                        f"the name {schema!r}, a step's Rust under the name that step returns it by"
                    )
            elif schema == EVIDENCE:
                reason = _beyond_routing(table)
                if owner in steps:
                    faults.append(
                        f"reconstruction step {name!r} reads {table!r} as a relation, which step {owner!r} returns; "
                        "a step's tables are read under their own schemas"
                    )
                elif reason or table in UNROUTED:
                    faults.append(f"reconstruction step {name!r} cannot read {table!r}: {reason or 'unrouted reader text'}")
        if len(places) > 1:
            shown = ", ".join("the emitted Rust" if place == "" else f"step {place!r}" for place in sorted(places))
            faults.append(
                f"reconstruction step {name!r} reads its Rust, statement spans and item placements from more than one "
                f"place ({shown}); the three come from the emitted Rust or from one step"
            )
        elif places:
            reads[name] = next(iter(places))
    readers: dict[str, list[str]] = {}
    for name, place in sorted(reads.items()):
        readers.setdefault(place, []).append(name)
    for place, names in sorted(readers.items()):
        if len(names) > 1:
            what = "the emitted Rust" if place == "" else f"the Rust of step {place!r}"
            faults.append(
                f"reconstruction steps {', '.join(repr(n) for n in names)} all read {what}; the steps form one chain, "
                "each reading the emitted Rust or the step before it"
            )
    if faults:
        return faults
    chain, place = [], ""
    while place in readers:
        place = readers[place][0]
        chain.append(place)
    outside = sorted(set(steps) - set(chain))
    if outside:
        return [
            f"reconstruction steps {', '.join(repr(n) for n in outside)} read one another's Rust and none of them "
            "the emitted Rust; the chain starts at the emitted Rust"
        ]
    position = {name: index for index, name in enumerate(chain)}
    for name in chain:
        for table, schema in steps[name].spec["inputs"].items():
            if schema != ORIGIN:
                continue
            owner = owners.get(table)
            if (owner not in steps or steps[owner].spec["outputs"].get(table) != ORIGIN
                    or position[owner] >= position[name]):
                faults.append(
                    f"reconstruction step {name!r} reads lineage {table!r}; a step reads the {ORIGIN} table that a "
                    "step before it in the chain returns"
                )
    return faults


def _learned_interfaces(built, faults):
    ordered = tuple(built[name] for name in sorted(built))
    owners = {}
    for stage in ordered:
        for relation in set(stage.outputs) | set(stage.vocabulary):
            contract = reserving_contract(relation)
            if contract:
                faults.append(f"stage {stage.name!r} exports reserved {contract} relation {relation!r}")
            owner = owners.setdefault(relation, stage.name)
            if owner != stage.name:
                faults.append(f"relation {relation!r} has two owners: {owner!r} and {stage.name!r}")
        if stage.control != 'optimization':
            for relation in stage.inputs:
                reason = _beyond_routing(relation)
                if reason or relation in UNROUTED:
                    faults.append(f"stage {stage.name!r} cannot read {relation!r}: {reason or 'unrouted reader text'}")
    faults.extend(_phase_faults(ordered, owners))
    faults.extend(_step_faults(ordered, owners))
    if faults:
        raise SubstepError('; '.join(faults))
    return ordered


def _build_substeps(
    documents: Mapping[str, Mapping[str, object]],
    texts: Mapping[str, str] | None = None,
) -> tuple[Substep, ...]:
    """Construct and check the substep set; refuse every fault by name, together.

    ``texts`` names the interface text each document was read from. A stage is
    built from its name and that text alone, so one already built from them is
    kept (DESIGN 20.222); the checks across stages always run.
    """

    faults: list[str] = []
    built: dict[str, Substep] = {}
    fresh: list[str] = []
    for name in sorted(documents):
        document = documents[name]
        if texts is not None and name in texts:
            kept = _STAGES.get((name, texts[name]))
            if kept is not MISSING:
                built[name] = kept  # type: ignore[assignment]
                continue
            fresh.append(name)
        reason = _reserved_name(name)
        if reason:
            faults.append(
                f"stage name {name!r} is reserved: {reason}. A stage's name is "
                "an identifier of the agent's own, never a phase "
                f"({', '.join(PHASES)}), base, interfaces, a contract "
                f"({', '.join(CONTRACT_NAMES)}) or the stem of a reserved "
                "relation family (capstone, data, library)"
            )
            continue
        if document.get("pass") in PASSES:
            from ..rulebase.optimization import build
            try:
                built[name] = build(name, document)
            except SubstepError as error:
                faults.append(str(error))
            continue
        fields = dict(
            name=name,
            guideline=str(document["guideline"]),
            inputs=tuple(document["inputs"]),  # type: ignore[arg-type]
            outputs=tuple(document["outputs"]),  # type: ignore[arg-type]
            vocabulary=tuple(document["vocabulary"]),  # type: ignore[arg-type]
            step=str(document["step"]),
            control=str(document["control"]),
            role=str(document.get("role", "analysis")),
            group=str(document.get("group", "")),
            representation=str(document.get("representation", "")),
        )
        try:
            if fields['control'] == 'imperative':
                from ..rulebase.imperative import build
                built[name] = build(fields, document.get('implementation'))
            elif 'implementation' in document:
                raise SubstepError(f'substep {name!r}: a relation implementation requires control: imperative')
            else:
                built[name] = Substep(**fields)  # type: ignore[arg-type]
        except SubstepError as error:
            faults.append(str(error))

    for name in fresh:
        if name in built:
            _STAGES.put((name, texts[name]), built[name], len(texts[name]))  # type: ignore[index]
    return _learned_interfaces(built, faults)


def substeps_for(
    directory: str | Path, *, sources: Mapping[str, str] | None = None
) -> tuple[Substep, ...]:
    """Build the stage set from a program's own ``interfaces/*.yaml`` sources.

    No stage ships: the set is exactly what the rule log declared, in name
    order.  Every declaration the contracts and the phase rule do not admit is
    refused by name (see :func:`_build_substeps`).  This function never changes
    process-global state or another pool.
    """

    del directory  # the stage set depends on the sources alone
    # The stage set is a function of the interface texts alone: the set built
    # from the same texts is kept, and a tree that differs in one text builds
    # that one stage (DESIGN 20.222). A tree the reading below refuses is never
    # kept: it is read again and refused again, by name.
    interfaces = texts = None
    try:
        interfaces = tuple(sorted(
            (file, text) for file, text in (sources or {}).items() if interface_step(file) is not None
        ))
    except (SubstepError, TypeError, AttributeError):
        interfaces = None
    if interfaces is not None and all(isinstance(text, str) for _file, text in interfaces):
        kept = _STAGE_SETS.get(interfaces)
        if kept is not MISSING:
            return kept  # type: ignore[return-value]
        texts = {str(interface_step(file)): text for file, text in interfaces}
    documents = declared_documents(sources)
    if not documents:
        return ()
    verify_contracts()
    built = _build_substeps(documents, texts)
    if texts is not None:
        _STAGE_SETS.put(interfaces, built, sum(len(text) for _file, text in interfaces))  # type: ignore[union-attr]
    return built


def check_reader_ownership(program, substeps) -> None:
    """Reader input relations have one owner, regardless of a stage's backend."""
    from ..engine.engine import declared_relation

    readers = {relation: reader.identifier for reader in program.readers
               for relation in reader.relation_names}
    if not readers:
        return
    stages = tuple(substeps)
    writes: dict[str, set[str]] = {}
    for stage in stages:
        writes[stage.name] = set(stage.outputs) | set(stage.vocabulary) | set(stage.publishes) | set(stage.controls)
    declared = frozenset(stage.name for stage in stages)
    filed: dict[str, str] = {}  # each source resolved once (DESIGN 20.222)
    for clause in program.clauses:
        relation = clause.head.relation if hasattr(clause, 'head') else clause.atom.relation
        name = filed.get(clause.source)
        if name is None:
            name = filed[clause.source] = filed_stage(clause.source, declared)
        writes.setdefault(name, set()).add(relation)
    faults = []
    for name, relations in sorted(writes.items()):
        for relation in sorted({declared_relation(r) for r in relations} & readers.keys()):
            label = f"stage {name!r}" if name else "the base stage"
            faults.append(f"{label} writes or declares {relation!r}, owned by reader {readers[relation]}; "
                          "reader input relations cannot be stage outputs, vocabulary or derived rows")
    if faults:
        raise SubstepError('; '.join(faults))


def check_program(program, pipeline) -> None:
    """Refuse a clause that derives a relation its stage does not own.

    A reserved relation -- the reader's, the binary context's, the library
    module's, what the assembler or the oracle publish, a reconstruction
    step's receipt -- is derived by no clause.  A final output (the text rows, the
    statement spans, the item placements, the function plan) is derived only
    by the stage that declares it: a helper of the same name would reach the
    assembler without a declaration routing it there.
    """

    from ..engine.engine import declared_relation
    from ..emit.function_plan import COLUMNS as PLAN_COLUMNS

    check_reader_ownership(program, (stage.substep for stage in pipeline if stage.substep is not None))
    faults: list[str] = []
    atoms = [fact.atom for fact in program.facts]
    atoms += [atom for rule in program.rules for atom in (rule.head, *rule.body)]
    for atom in atoms:
        if atom.relation in PLAN_COLUMNS and len(atom.terms) != len(PLAN_COLUMNS[atom.relation]):
            faults.append(f'{atom.relation} must use columns {PLAN_COLUMNS[atom.relation]}')
    for stage in pipeline:
        substep = stage.substep
        label = f"stage {stage.name!r}" if stage.name else "the base stage"
        heads = sorted(
            {declared_relation(rule.head.relation) for rule in stage.program.rules}
            | {declared_relation(fact.relation) for fact in stage.program.facts}
        )
        for relation in heads:
            contract = reserving_contract(relation)
            if contract:
                faults.append(
                    f"{label} derives {relation!r}, which "
                    f"contracts/{contract}.yaml reserves; no clause derives it"
                )
                continue
            if relation in EMIT_OWNED and (substep is None or relation not in substep.outputs):
                faults.append(f"{label} must declare final output {relation!r}")
            if relation in PLAN_COLUMNS and (substep is None or relation not in substep.outputs):
                faults.append(f"{label} must declare function-plan output {relation!r}")
    if faults:
        raise SubstepError("; ".join(faults))


def check_removals(
    before: Mapping[str, str], after: Mapping[str, str], program, *, before_program=None
) -> None:
    """Refuse a removal that would orphan clauses, functions or consumers.

    ``before`` and ``after`` are a batch's sources either side of it.  A
    removed stage must leave no clause or function filed under it, and no
    remaining stage may read one of its outputs that nothing else owns
    after the batch. Removing or renaming a reader relation follows the same
    rule; the loader and its consumers may change in one atomic batch.
    """

    old = declared_documents(before)
    new = declared_documents(after)
    removed = sorted(set(old) - set(new))
    owned_after = {
        relation for document in new.values() for relation in document["outputs"]  # type: ignore[union-attr]
    }
    owned_after.update(relation for reader in program.readers for relation in reader.relation_names)
    faults: list[str] = []
    if before_program is None:
        from ..engine.engine import load_program_sources
        before_program = load_program_sources(before)
    removed_inputs = {relation for reader in before_program.readers for relation in reader.relation_names} - owned_after
    for name, document in sorted(new.items()):
        missing = sorted(set(document['inputs']) & removed_inputs)
        if missing:
            faults.append(f"stage {name!r} still reads removed reader relation(s) {', '.join(missing)}; "
                          "change the loader and its consumers in the same batch")
    for name in removed:
        clauses = [
            clause
            for clause in (*program.rules, *program.facts)
            if filed_stage(clause.source, (name,)) == name
        ]
        functions = [
            function
            for function in program.functions
            if filed_stage(function.source, (name,)) == name
        ]
        if clauses or functions:
            files = sorted({item.source for item in (*clauses, *functions)})
            shown = [item.identifier for item in (*clauses, *functions)][:6]
            more = len(clauses) + len(functions) - len(shown)
            faults.append(
                f"delete_step({name!r}) is refused: {len(clauses)} clause(s) and "
                f"{len(functions)} function(s) still file under it in "
                f"{', '.join(files)} ({', '.join(shown)}"
                + (f" and {more} more" if more > 0 else "")
                + "); delete them in the same batch, or keep the stage"
            )
        outputs = set(old[name]["outputs"])  # type: ignore[arg-type]
        for other, document in sorted(new.items()):
            reads = sorted((set(document["inputs"]) & outputs) - owned_after)  # type: ignore[arg-type]
            if reads:
                faults.append(
                    f"delete_step({name!r}) is refused: stage {other!r} declares "
                    f"its output{'s' if len(reads) > 1 else ''} "
                    f"{', '.join(repr(r) for r in reads)} as input; change that "
                    "interface in the same batch, or keep the stage"
                )
    if faults:
        raise SubstepError("; ".join(faults))


def interface_changes(before, after) -> list[dict]:
    """Stages a program change created, removed or re-declared."""

    old_sources = {k: v for k, v in before.sources.items() if interface_step(k) is not None}
    new_sources = {k: v for k, v in after.sources.items() if interface_step(k) is not None}
    if old_sources == new_sources:
        return []
    old = {
        substep.name: substep
        for substep in substeps_for(
            before.rule_directory or STEP_DIRECTORY, sources=before.sources
        )
    }
    new = {
        substep.name: substep
        for substep in substeps_for(
            after.rule_directory or STEP_DIRECTORY, sources=after.sources
        )
    }
    changes: list[dict] = []
    for name in sorted(set(old) | set(new)):
        if name not in old:
            changes.append(
                {"substep": name, "phase": new[name].step, "change": "created", "after": _view(new[name])}
            )
        elif name not in new:
            changes.append(
                {"substep": name, "phase": old[name].step, "change": "removed", "before": _view(old[name])}
            )
        elif _view(old[name]) != _view(new[name]):
            changes.append(
                {
                    "substep": name,
                    "phase": new[name].step,
                    "change": "edited",
                    "before": _view(old[name]),
                    "after": _view(new[name]),
                }
            )
    return changes


def contract_guidance(name: str, *, whole: bool = True) -> dict[str, object]:
    """One contract as the agent reads it: summary, reserved names, and prose."""

    contract = CONTRACT_BY_NAME[name]
    view: dict[str, object] = {
        "file": f"contracts/{contract.name}.yaml",
        "summary": " ".join(contract.summary.split()),
    }
    if contract.reserved_prefixes:
        view["reserved_families"] = [f"{prefix}*" for prefix in contract.reserved_prefixes]
    reserved = list(contract.reserved_names)
    if reserved and not contract.reserved_prefixes:
        view["reserved"] = reserved
    if contract.unrouted:
        view["unrouted"] = list(contract.unrouted)
    if whole:
        view["prose"] = contract.prose
        if contract.relations:
            view["relations"] = {
                relation: list(columns) for relation, columns in contract.relations
            }
        if contract.published:
            view["published"] = {
                relation: list(columns) for relation, columns in contract.published
            }
        if contract.controls:
            view["controls"] = dict(contract.controls)
        if name == "controls":
            view["reconstruction_protocol"] = (CONTRACT_DIRECTORY / "reconstruction.md").read_text(encoding="utf-8")
    return view


__all__ = [
    "CONTRACTS",
    "CONTRACT_BY_NAME",
    "CONTRACT_NAMES",
    "CONTROLS",
    "Contract",
    "EMIT_OWNED",
    "PASSES",
    "PHASES",
    "PHASE_READS",
    "RESERVED_NAMES",
    "STEP_PHASE",
    "Substep",
    "SubstepError",
    "SubstepRun",
    "TOMBSTONE",
    "apply_interface_patch",
    "check_program",
    "check_reader_ownership",
    "check_removals",
    "contract_guidance",
    "contract_paths",
    "declared_documents",
    "filed_stage",
    "interface_changes",
    "interface_contract",
    "interface_paths_for",
    "interface_patch",
    "interface_step",
    "patch_document",
    "reserving_contract",
    "substep_document",
    "substeps_for",
    "verify_contracts",
]
