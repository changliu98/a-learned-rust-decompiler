"""The assembly reader's own columns, immutable facts and scoped input.

These columns describe source evidence only. Derived relations keep the shapes
of the rules that define them; this is not a global Datalog schema.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import json
import re
from typing import Iterable

from ..engine.provenance import Derivation, Scalar, fact_id
from .machine import UnknownMachine, describe_name
from .capstone_input import COLUMNS as CAPSTONE_COLUMNS, LANGUAGE_CELLS as CAPSTONE_LANGUAGE_CELLS


_COLUMNS = {
    # The stripped reader's relations: the capstone_* evidence and the
    # data_span/data_byte rows (capstone_input.COLUMNS). Their language cells
    # join LANGUAGE_CELLS below; their binary column is an identity.
    **CAPSTONE_COLUMNS,
    "asm_scope": ("function", "role"),
    "asm_function": ("function", "symbol", "c_name"),
    "asm_external": ("external", "symbol", "c_name"),
    "asm_instruction": ("function", "instruction", "ordinal", "mnemonic"),
    "asm_condition": ("instruction", "code"),
    "asm_prefix": ("instruction", "prefix"),
    "asm_operand": ("instruction", "position", "kind", "width", "access"),
    "asm_register_operand": ("instruction", "position", "register"),
    "asm_immediate": ("instruction", "position", "value"),
    "asm_memory_operand": (
        "instruction", "position", "segment", "base", "index", "scale", "displacement",
    ),
    "asm_reference": ("instruction", "position", "kind", "target", "addend", "modifier"),
    "asm_reads": ("instruction", "register"),
    "asm_writes": ("instruction", "register"),
    "asm_flag": ("instruction", "flag", "effect"),
    "asm_x87_stack": ("instruction", "pops", "pushes"),
    "asm_c_label": ("function", "instruction", "spelling"),
    "asm_text": ("instruction", "text"),
    "asm_object": ("object", "symbol", "c_name", "section", "size", "binding"),
    "asm_data": ("object", "offset", "width", "value"),
    "asm_data_reference": ("object", "offset", "width", "kind", "target", "addend", "form"),
    "asm_cstring": ("object", "offset", "text"),
    "asm_float": ("object", "offset", "type", "spelling"),
    "asm_register": ("register", "full", "offset", "width", "class"),
    "asm_abi_argument": ("class", "index", "register"),
    "asm_abi_result": ("class", "index", "register"),
    "asm_abi_preserved": ("register",),
    "asm_abi_variadic_count": ("register",),
    "asm_abi_property": ("key", "value"),
}

# ISA/ABI tokens, as opposed to the program's names, addresses and literals.
# The staging guard resolves these against the same columns validation uses.
LANGUAGE_CELLS = frozenset(
    (relation, column)
    for relation, columns in {
        "asm_scope": ("role",),
        "asm_instruction": ("mnemonic",),
        "asm_condition": ("code",),
        "asm_prefix": ("prefix",),
        "asm_operand": ("position", "kind", "width", "access"),
        "asm_register_operand": ("register",),
        "asm_memory_operand": ("segment", "base", "index", "scale"),
        "asm_reference": ("kind", "modifier"),
        "asm_reads": ("register",),
        "asm_writes": ("register",),
        "asm_flag": ("flag", "effect"),
        "asm_x87_stack": ("pops", "pushes"),
        "asm_object": ("section", "binding"),
        "asm_data": ("width",),
        "asm_data_reference": ("width", "kind", "form"),
        "asm_float": ("type",),
        **{name: columns for name, columns in _COLUMNS.items()
           if name == "asm_register" or name.startswith("asm_abi_")},
    }.items()
    for column in columns
) | CAPSTONE_LANGUAGE_CELLS
IDENTITY_COLUMNS = frozenset({"binary", "function", "instruction", "object", "external", "target"})


def fact_schema() -> dict[str, tuple[str, ...]]:
    return dict(_COLUMNS)


class AssemblyError(ValueError):
    """Assembly evidence could not be read or represented without guessing."""


@dataclass(frozen=True)
class AssemblyFact:
    relation: str
    values: tuple[Scalar, ...]
    provenance: Derivation

    def __post_init__(self) -> None:
        columns = _COLUMNS.get(self.relation)
        if columns is None:
            raise AssemblyError(f"unknown assembly reader relation {self.relation!r}")
        if not isinstance(self.values, tuple) or len(self.values) != len(columns):
            raise AssemblyError(f"{self.relation} requires columns {', '.join(columns)}")
        if any(value is not None and type(value) not in (str, int, bool) for value in self.values):
            raise AssemblyError(f"{self.relation}: values must be scalar cells")
        if not isinstance(self.provenance, Derivation):
            raise AssemblyError(f"{self.relation}: source provenance is required")

    def at_revision(self, revision: str) -> AssemblyFact:
        return replace(self, provenance=replace(self.provenance, revision=revision))


@dataclass(frozen=True)
class AssemblyModule:
    source_name: str
    text: str
    facts: tuple[AssemblyFact, ...]
    # Whole-unit LLVM belongs exclusively to the oracle. It is never parsed
    # for names/ids, included in text, or serialized with the reader's facts.
    reference_text: str = field(default="", repr=False)
    _whole: AssemblyModule | None = field(default=None, repr=False, compare=False)
    # The machine these facts describe, by the name of the reader's description
    # of it (rlcrafter/reader/machine.py); the reader selected it from the ELF header.
    # Validation checks the vocabulary columns against that description.
    machine: str = field(kw_only=True)
    # The stripped binary these facts were read from, when there is one: what
    # a reader clause (rlcrafter/reader/extension.py) is run over. Empty for a
    # text assembly input.
    binary_path: str = field(default="", kw_only=True, compare=False)
    # One-function pipeline input. Other entry modes remain reader diagnostics.
    function_entry: int | None = field(default=None, kw_only=True)
    function_end: int | None = field(default=None, kw_only=True)
    demand_binary: bool = field(default=False, kw_only=True)

    @cached_property
    def code_ranges(self) -> tuple[tuple[int, int], ...]:
        """Complete executable byte ranges supplied to this function's readers."""
        ranges: list[tuple[int, int]] = []
        for address, size in sorted((int(f.values[1]), len(f.values[2]) // 2)
                                    for f in self.facts if f.relation == "capstone_bytes"):
            if ranges and ranges[-1][0] + ranges[-1][1] == address:
                ranges[-1] = (ranges[-1][0], ranges[-1][1] + size)
            else:
                ranges.append((address, size))
        return tuple(ranges)

    @cached_property
    def source_digest(self) -> str:
        digest = hashlib.sha256()
        digest.update(f"function_entry:{self.function_entry}\0".encode())
        if self.demand_binary:
            digest.update(f"demand:{self.function_end}\0".encode())
        for fact in self.facts:
            digest.update(fact_id(fact.relation, fact.values).encode())
        # Oracle memos must not survive a change to the hidden specification.
        digest.update(hashlib.sha256(self.reference_text.encode()).digest())
        return digest.hexdigest()

    def __post_init__(self) -> None:
        if not isinstance(self.source_name, str) or not self.source_name or not isinstance(self.text, str) or not self.text.strip():
            raise AssemblyError("assembly source_name and text are required")
        if not isinstance(self.reference_text, str):
            raise AssemblyError("assembly oracle reference must be LLVM text or empty")
        if not isinstance(self.facts, tuple) or any(not isinstance(f, AssemblyFact) for f in self.facts):
            raise AssemblyError("assembly facts must be a tuple of AssemblyFact rows")
        if not isinstance(self.machine, str) or not self.machine:
            raise AssemblyError("assembly facts must name the machine they describe")
        self._validate()

    def _validate(self) -> None:
        try:
            machine = describe_name(self.machine)
        except UnknownMachine as error:
            raise AssemblyError(str(error)) from error
        flags, condition_codes = set(machine.flags), set(machine.condition_codes)
        prefixes = {canonical for _word, canonical in machine.prefixes}
        rows: dict[str, list[tuple]] = {}
        for fact in self.facts:
            rows.setdefault(fact.relation, []).append(fact.values)
        if 'capstone_binary' in rows:
            from .capstone_input import validate_raw
            validate_raw(rows, data_required=not self.demand_binary)
            if self.function_entry is not None:
                if (type(self.function_entry) is not int or self.function_entry < 0
                        or rows.get('capstone_entry') != [(0, self.function_entry)]):
                    raise AssemblyError("a function input contains exactly its one entry row")
                if not any(row[2] == self.function_entry for row in rows.get('capstone_instruction', ())):
                    raise AssemblyError("a function input contains an instruction at its entry")
            return
        identities: dict[int, str] = {}
        functions: dict[int, str] = {}
        function_names: set[str] = set()
        instructions: dict[int, int] = {}
        objects: dict[int, int] = {}
        externals: set[int] = set()
        names: set[str] = set()
        ordinals: dict[int, list[int]] = {}

        def identity(value: Scalar, kind: str) -> int:
            if type(value) is not int or value < 0 or value in identities:
                raise AssemblyError(f"{kind}: duplicate or invalid module identity {value!r}")
            identities[value] = kind
            return value

        def name(symbol: Scalar, c_name: Scalar) -> None:
            if not isinstance(symbol, str) or not symbol or not isinstance(c_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c_name) or c_name in names:
                raise AssemblyError("assembly symbols require distinct C identifier spellings")
            names.add(c_name)

        for function, symbol, c_name in rows.get("asm_function", ()):
            identity(function, "function")
            functions[function] = symbol
            name(symbol, c_name)
            if symbol in function_names:
                raise AssemblyError(f"duplicate function symbol {symbol!r} makes name-based scoping ambiguous")
            function_names.add(symbol)
        for external, symbol, c_name in rows.get("asm_external", ()):
            externals.add(identity(external, "external"))
            name(symbol, c_name)
        for obj, symbol, c_name, section, size, binding in rows.get("asm_object", ()):
            identity(obj, "object")
            name(symbol, c_name)
            if type(size) is not int or size < 0:
                raise AssemblyError("invalid assembly object extent")
            if section not in {"rodata", "data", "bss"} or binding not in {"local", "global"}:
                raise AssemblyError("invalid assembly object section or binding")
            objects[obj] = size
        scopes: dict[int, str] = {}
        for function, role in rows.get("asm_scope", ()):
            if function not in functions or function in scopes or role not in {"target", "context"}:
                raise AssemblyError("invalid or duplicate assembly scope")
            scopes[function] = role
        for function, instruction, ordinal, mnemonic in rows.get("asm_instruction", ()):
            identity(instruction, "instruction")
            if function not in scopes or type(ordinal) is not int or ordinal < 0 or not mnemonic:
                raise AssemblyError("invalid assembly instruction owner, order or mnemonic")
            instructions[instruction] = function
            ordinals.setdefault(function, []).append(ordinal)
        for function in scopes:
            order = sorted(ordinals.get(function, ()))
            if not order or order != list(range(len(order))):
                raise AssemblyError(f"{functions[function]}: instruction order is not contiguous from zero")
        register_details = {row[0]: row[1:] for row in rows.get("asm_register", ())}
        registers = set(register_details)
        for register, (full, offset, width, kind) in register_details.items():
            if not isinstance(register, str) or full not in registers or type(offset) is not int or offset < 0 or type(width) is not int or width <= 0 or not kind:
                raise AssemblyError("invalid assembly register description")
            full_width = register_details[full][2]
            if type(full_width) is not int or offset + width > full_width:
                raise AssemblyError(f"register {register} extends beyond {full}")
        operands: dict[tuple[int, int], str] = {}
        for instruction, position, kind, width, access in rows.get("asm_operand", ()):
            key = (instruction, position)
            if instruction not in instructions or type(position) is not int or position < 0 or key in operands:
                raise AssemblyError("invalid or duplicate assembly operand")
            if kind not in {"register", "immediate", "memory", "target"} or type(width) is not int or width <= 0:
                raise AssemblyError("invalid assembly operand kind or width")
            if access not in {"read", "write", "readwrite", "address", "none"}:
                raise AssemblyError("invalid assembly operand access")
            operands[key] = kind
        details: dict[str, set[tuple[int, int]]] = {}
        for relation in ("asm_register_operand", "asm_memory_operand", "asm_immediate", "asm_reference"):
            seen = details.setdefault(relation, set())
            for instruction, position, *values in rows.get(relation, ()):
                key = (instruction, position)
                if key not in operands or key in seen:
                    raise AssemblyError(f"{relation}: duplicate detail or no corresponding operand")
                seen.add(key)
                expected = {"asm_register_operand": "register", "asm_memory_operand": "memory", "asm_immediate": "immediate"}.get(relation)
                if expected is not None and operands[key] != expected:
                    raise AssemblyError(f"{relation}: wrong operand kind")
                if relation == "asm_register_operand" and values[0] not in registers:
                    raise AssemblyError(f"{relation}: unknown register {values[0]!r}")
                if relation == "asm_memory_operand" and any(r and r not in registers for r in values[:3]):
                    raise AssemblyError("asm_memory_operand: unknown segment/base/index register")
                if relation == "asm_memory_operand" and (values[3] not in machine.scales or type(values[4]) is not int):
                    raise AssemblyError("asm_memory_operand: invalid scale or displacement")
        for key, kind in operands.items():
            if kind == "register" and key not in details["asm_register_operand"]:
                raise AssemblyError("register operand has no register")
            if kind == "memory" and key not in details["asm_memory_operand"]:
                raise AssemblyError("memory operand has no address")
            if kind == "target" and key not in details["asm_reference"]:
                raise AssemblyError("direct control target is unresolved")
            if kind == "immediate" and ((key in details["asm_immediate"]) == (key in details["asm_reference"])):
                raise AssemblyError("immediate operand needs exactly one literal or symbolic reference")
        targets = {"function": functions, "instruction": instructions, "object": objects, "external": externals}
        for relation in ("asm_reference", "asm_data_reference"):
            for row in rows.get(relation, ()):
                kind, target = row[2:4] if relation == "asm_reference" else row[3:5]
                if kind not in targets or target not in targets[kind]:
                    raise AssemblyError(f"{relation}: unresolved {kind} target {target}")
                addend, form = row[-2:]
                forms = machine.reference_modifiers if relation == "asm_reference" else {"absolute", "relative"}
                if type(addend) is not int or form not in forms:
                    raise AssemblyError(f"{relation}: invalid addend or reference form")
        for relation in ("asm_data", "asm_data_reference", "asm_cstring", "asm_float"):
            for obj, offset, *values in rows.get(relation, ()):
                if obj not in objects or type(offset) is not int or not 0 <= offset < objects[obj]:
                    raise AssemblyError(f"{relation}: data outside its object")
                if relation in {"asm_data", "asm_data_reference"}:
                    width = values[0]
                    if width not in {8, 16, 32, 64, 128} or offset + width // 8 > objects[obj]:
                        raise AssemblyError(f"{relation}: invalid datum extent")
        for relation in ("asm_condition", "asm_prefix", "asm_reads", "asm_writes", "asm_flag", "asm_text"):
            for instruction, *values in rows.get(relation, ()):
                if instruction not in instructions:
                    raise AssemblyError(f"{relation}: unknown instruction")
                if relation in {"asm_reads", "asm_writes"} and values[0] not in registers:
                    raise AssemblyError(f"{relation}: unknown register {values[0]!r}")
                if relation == "asm_flag" and (values[0] not in flags or values[1] not in {"test", "modify", "reset", "set", "undefined"}):
                    raise AssemblyError("invalid assembly flag effect")
                if relation == "asm_condition" and values[0] not in condition_codes:
                    raise AssemblyError("invalid assembly condition code")
                if relation == "asm_prefix" and values[0] not in prefixes:
                    raise AssemblyError("invalid assembly instruction prefix")
        labels: dict[int, set[str]] = {}
        for instruction, pops, pushes in rows.get("asm_x87_stack", ()):
            if instruction not in instructions or type(pops) is not int or type(pushes) is not int or not (0 <= pops <= 2 and 0 <= pushes <= 1):
                raise AssemblyError("invalid x87 stack effect")
        labelled: set[int] = set()
        for function, instruction, spelling in rows.get("asm_c_label", ()):
            used = labels.setdefault(function, set())
            if instructions.get(instruction) != function or instruction in labelled or not isinstance(spelling, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", spelling) or spelling in used:
                raise AssemblyError("invalid or duplicate assembly C label")
            used.add(spelling)
            labelled.add(instruction)
        if labelled != set(instructions):
            raise AssemblyError("every instruction requires a C label")

    @property
    def function_identities(self) -> dict[str, tuple[int, int]]:
        if self.raw_disassembly:
            # These are dispatch/sample identities, never recovered functions;
            # the target's entry is a capstone_entry fact, not a name.
            return {str(f.values[1]): (int(f.values[0]), 0)
                    for f in self.facts if f.relation == 'capstone_binary'}
        first = {f.values[0]: f.values[1] for f in self.facts
                 if f.relation == "asm_instruction" and f.values[2] == 0}
        return {str(f.values[1]): (int(f.values[0]), int(first[f.values[0]]))
                for f in self.facts if f.relation == "asm_function" and f.values[0] in first}

    @cached_property
    def raw_disassembly(self) -> bool:
        return any(f.relation == 'capstone_binary' for f in self.facts)

    def scope(self, functions: Iterable[str]) -> AssemblyModule:
        """Keep targets, their direct callees, and transitively referenced data."""
        whole = self._whole or self
        requested = set(functions)
        if whole.raw_disassembly:
            if not requested:
                return whole
            from .capstone_input import raw_listing
            names = {str(f.values[1]): f.values[0] for f in whole.facts if f.relation == 'capstone_binary'}
            if requested - names.keys():
                raise AssemblyError('unknown raw binary sample(s): ' + ', '.join(sorted(requested - names.keys())))
            selected = {names[n] for n in requested} if requested else set(names.values())
            instructions = {f.values[1] for f in whole.facts
                            if f.relation == 'capstone_instruction' and f.values[0] in selected}
            kept = tuple(f for f in whole.facts
                         if (_COLUMNS[f.relation][0] == 'binary' and f.values[0] in selected)
                         or (_COLUMNS[f.relation][0] == 'instruction' and f.values[0] in instructions)
                         or _COLUMNS[f.relation][0] not in {'binary', 'instruction'})
            return AssemblyModule(whole.source_name, raw_listing(kept) or 'raw undecoded executable bytes',
                                  kept, whole.reference_text, whole, machine=whole.machine,
                                  binary_path=whole.binary_path, function_entry=whole.function_entry)
        by_name = {str(f.values[1]): int(f.values[0]) for f in whole.facts if f.relation == "asm_function"}
        unknown = requested - by_name.keys()
        if unknown:
            raise AssemblyError("unknown assembly function(s): " + ", ".join(sorted(unknown)))
        defined = {f.values[0] for f in whole.facts if f.relation == "asm_scope"}
        targets = ({by_name[name] for name in requested} if requested else
                   {f.values[0] for f in whole.facts if f.relation == "asm_scope" and f.values[1] == "target"})
        if not targets <= defined:
            raise AssemblyError("a requested assembly function has metadata but no body in this input")
        owner = {int(f.values[1]): int(f.values[0]) for f in whole.facts if f.relation == "asm_instruction"}
        mnemonics = {int(f.values[1]): str(f.values[3]) for f in whole.facts if f.relation == "asm_instruction"}
        transfers = describe_name(whole.machine).context_transfers
        contexts = {int(f.values[3]) for f in whole.facts
                    if f.relation == "asm_reference" and f.values[2] == "function"
                    and owner.get(f.values[0]) in targets and f.values[1] == 0
                    and mnemonics.get(f.values[0]) in transfers} - targets
        bodies = targets | contexts
        instructions = {i for i, function in owner.items() if function in bodies}
        objects: set[int] = set()
        externals: set[int] = set()
        declarations = set(bodies)

        def reference(kind: str, target: int) -> None:
            if kind == "object":
                objects.add(target)
            elif kind == "external":
                externals.add(target)
            elif kind == "function":
                declarations.add(target)
            elif target not in instructions:
                raise AssemblyError("scoped data refers to an instruction outside the target/callee bodies")

        for f in whole.facts:
            if f.relation == "asm_reference" and f.values[0] in instructions:
                reference(str(f.values[2]), int(f.values[3]))
        data_refs = [f for f in whole.facts if f.relation == "asm_data_reference"]
        visited: set[int] = set()
        while objects - visited:
            current = objects - visited
            visited.update(current)
            for f in data_refs:
                if f.values[0] in current:
                    reference(str(f.values[3]), int(f.values[4]))
        facts: list[AssemblyFact] = []
        for f in whole.facts:
            columns = _COLUMNS[f.relation]
            if f.relation == "asm_scope":
                if f.values[0] in bodies:
                    facts.append(replace(f, values=(f.values[0], "target" if f.values[0] in targets else "context")))
                continue
            if f.relation == "asm_function":
                keep = f.values[0] in declarations
            elif f.relation == "asm_external":
                keep = f.values[0] in externals
            elif f.relation in {"asm_instruction", "asm_c_label"}:
                keep = f.values[0] in bodies
            elif columns[0] == "instruction":
                keep = f.values[0] in instructions
            elif columns[0] == "object":
                keep = f.values[0] in objects
            else:
                keep = True
            if keep:
                facts.append(f)
        text_by_instruction = {f.values[0]: str(f.values[1]) for f in facts if f.relation == "asm_text"}
        listing: dict[int, list[tuple[int, int]]] = {}
        for f in facts:
            if f.relation == "asm_instruction":
                function, instruction, ordinal, _mnemonic = f.values
                listing.setdefault(function, []).append((ordinal, instruction))
        chunks = []
        for f in facts:
            if f.relation == "asm_function" and f.values[0] in bodies:
                body = "\n".join(f"  [{instruction}] {text_by_instruction[instruction]}"
                                 for _ordinal, instruction in sorted(listing[f.values[0]]))
                chunks.append(f"{f.values[1]}:\n{body}")
        display = "\n\n".join(chunks)
        return AssemblyModule(whole.source_name, display, tuple(facts), whole.reference_text, whole,
                              binary_path=whole.binary_path, function_entry=whole.function_entry,
                              machine=whole.machine)

    def with_facts(self, facts: Iterable[AssemblyFact]) -> AssemblyModule:
        whole = self._whole or self
        enriched = replace(whole, facts=(*whole.facts, *tuple(facts)))
        if self._whole is None:
            return enriched
        if self.raw_disassembly:
            return enriched.scope(self.function_identities)
        targets = {f.values[0] for f in self.facts if f.relation == "asm_scope" and f.values[1] == "target"}
        names = [str(f.values[1]) for f in self.facts if f.relation == "asm_function" and f.values[0] in targets]
        return enriched.scope(names)

    def snapshot(self) -> dict[str, object]:
        """A worker-visible export: source facts and columns, never oracle IR."""
        return {
            "frontend": "asm", "source": self.source_name, "machine": self.machine,
            "schema": fact_schema(),
            "facts": [{"fact_id": fact_id(f.relation, f.values), "relation": f.relation,
                       "values": f.values, "provenance": f.provenance.snapshot()} for f in self.facts],
        }
