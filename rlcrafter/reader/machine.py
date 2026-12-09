"""The machine the assembly reader reads: one description, selected by evidence.

Everything the reader knows about a machine -- its registers, calling
convention, flags, condition codes, prefixes, mnemonic spellings, the
relocations a linker leaves in its ELF, what the disassembler cannot
represent, and which instructions the printer must refuse to let a function
own -- is a field of one frozen description.  The reader selects the
description from the ELF header's machine number; trusted code consults the
selected description and names no register, flag or mnemonic of its own.

There is one description, x86-64 Linux under the System V convention, and
no registry: a second machine would be a second instance of the same shape,
selected by its own number.  The instruction set's own definition -- the
hidden register and flag effects, operand kinds and accesses, instruction
groups -- still comes from the disassembler's tables at decode time; this
file holds only what the tables do not say.
"""

from __future__ import annotations

from dataclasses import dataclass
import functools
import re


class UnknownMachine(LookupError):
    """No description covers the machine an input names."""


@dataclass(frozen=True, eq=False)
class Machine:
    # The name spelled in prompts, artifact headers and provenance details.
    name: str
    # The calling convention, spelled in the provenance of the asm_abi_* rows.
    convention: str
    # e_machine in the ELF header: the evidence the reader selects this by.
    elf_machine: int
    # The target text assembly is assembled for (there is no ELF header yet).
    triple: str
    # Flag names, in the order asm_flag rows report them.
    flags: tuple[str, ...]
    # The disassembler's names for the whole flag register in regs_access();
    # individual flag effects replace them.
    flag_registers: frozenset[str]
    # Canonical condition codes, and every spelling that names one.
    condition_codes: tuple[str, ...]
    condition_aliases: tuple[tuple[str, str], ...]
    # Mnemonic stems a condition code is split from: `cmovne` is `cmov` + `ne`.
    condition_stems: tuple[str, ...]
    # Instruction prefixes as words of the disassembler's mnemonic, to their
    # canonical asm_prefix spelling.
    prefixes: tuple[tuple[str, str], ...]
    # Mnemonic spellings normalised to one asm_instruction mnemonic.
    mnemonic_aliases: tuple[tuple[str, str], ...]
    # Base registers that make a memory operand program-counter relative.
    pc_registers: frozenset[str]
    # Pseudo index registers the disassembler prints for an absent index.
    phantom_registers: frozenset[str]
    # Register-name prefixes of the vector file, and of vector mask registers.
    vector_prefixes: tuple[str, ...]
    mask_prefix: str
    # Mnemonics whose memory operand is an address computation, never an access.
    address_only: frozenset[str]
    # Mnemonics whose position-0 function reference makes that function a
    # direct callee: read-only context for the target's program.
    context_transfers: frozenset[str]
    # Index scales a memory operand may carry.
    scales: frozenset[int]
    # Reference modifiers the relocation table can attach.
    reference_modifiers: frozenset[str]
    # ELF relocation number -> (field bytes, PC-relative, source modifier).
    relocations: tuple[tuple[int, tuple[int, bool, str]], ...]
    # Prefix words of the assembler's source syntax that precede the operands.
    source_prefixes: frozenset[str]
    # String instructions carry architectural operands the encoding does not
    # spell; the reader publishes their counter effects and no operands.
    string_instructions: re.Pattern
    # Of those, the ones that write program memory: the printer refuses a
    # function-owned one even with no memory operand row to see.
    implicit_stores: re.Pattern
    # Control transfers and traps the printer never lets a function own, by
    # mnemonic and by mnemonic prefix.
    control_transfers: frozenset[str]
    control_prefixes: tuple[str, ...]
    # Mnemonics that write the stack through no memory operand.
    stack_pushers: frozenset[str]
    # asm_register rows: (register, full, offset, width, class).
    registers: tuple[tuple[str, str, int, int, str], ...]
    # asm_abi_* rows: (relation, values).
    abi: tuple[tuple[str, tuple], ...]

    def canonical_condition(self, spelling: str) -> str | None:
        return dict(self.condition_aliases).get(spelling)

    def canonical_prefix(self, word: str) -> str | None:
        return dict(self.prefixes).get(word)

    def canonical_mnemonic(self, mnemonic: str) -> str:
        return dict(self.mnemonic_aliases).get(mnemonic, mnemonic)

    def relocation(self, kind: int) -> tuple[int, bool, str] | None:
        return dict(self.relocations).get(kind)

    def is_control(self, mnemonic: str) -> bool:
        return mnemonic in self.control_transfers or mnemonic.startswith(self.control_prefixes)

    def string_counter(self, address_size: int) -> str:
        """The count register of a repeated string instruction."""
        return "ecx" if address_size == 4 else "rcx"

    def float_type(self, mnemonic: str, width: int, vector: bool) -> str:
        """The C floating type a scalar vector-register read of a literal has."""
        if not vector or width not in {32, 64}:
            return ""
        name = mnemonic.removeprefix("v")
        if name in {"cvtsi2ss", "cvtsi2sd", "cvtsi2ssq", "cvtsi2sdq"}:
            return ""
        if name in {"cvtss2sd", "cvttss2si", "cvtss2si"}:
            return "float"
        if name in {"cvtsd2ss", "cvttsd2si", "cvtsd2si"}:
            return "double"
        if name.endswith("ss") and width == 32:
            return "float"
        if name.endswith("sd") and width == 64:
            return "double"
        return ""

    # ---- What needs the disassembler: opened lazily, as the reader opens it.

    def decoder(self, cs):
        """A Capstone decoder for this machine, detail off until the reader arms it."""
        return cs.Cs(cs.CS_ARCH_X86, cs.CS_MODE_64)

    def flag_effects_of(self, instruction) -> list[tuple[str, str]]:
        """(flag, effect) for every flag the instruction's tables say it touches."""
        name = instruction.mnemonic
        if name in _X87_STACK:
            # Capstone overlays eflags and fpu_flags in one union, and some
            # x87 register-access entries are incomplete. Do not interpret
            # FPU condition-code bits as integer flags.
            if name in {"fcomi", "fcompi", "fucomi", "fucompi"}:
                return [(f, "modify") for f in ("cf", "pf", "zf")] + [(f, "reset") for f in ("of", "sf", "af")]
            if name.startswith("fcmov"):
                tested = {"fcmovb": ("cf",), "fcmove": ("zf",), "fcmovbe": ("cf", "zf"), "fcmovu": ("pf",),
                          "fcmovnb": ("cf",), "fcmovne": ("zf",), "fcmovnbe": ("cf", "zf"), "fcmovnu": ("pf",)}
                return [(f, "test") for f in tested[name]]
            return []  # x87 status/control words are explicit register effects
        table, _mask = _x86_flag_table(self.flags)
        return [(flag, effect) for mask, flag, effect in table if instruction.eflags & mask]

    def x87_stack(self, instruction):
        """Normal-completion pop/push counts; mnemonics retain operation semantics."""
        return _X87_STACK.get(instruction.mnemonic)

    def x87_register_effects(self, instruction):
        name = instruction.mnemonic
        if name not in _X87_STACK:
            return None
        # Addresses are still read from Capstone. Logical ST registers and
        # control/status effects come from the ISA, not its incomplete table.
        from capstone import CS_OP_REG, CS_OP_MEM
        regs = [instruction.reg_name(op.reg) for op in instruction.operands if op.type == CS_OP_REG]
        reads, writes = {"fpcw", "fpsw", "fptag", "fptop"}, {"fpsw"}
        pop, push = _X87_STACK[name]
        if name in {"fld", "fild", "fld1", "fldz"}:
            reads.update(regs)
            writes.add("st(0)")
        elif name == "fldcw":
            reads.clear(); writes = {"fpcw"}
        elif name == "fnstcw":
            reads = {"fpcw"}; writes.clear()
        elif name.startswith(("fst", "fist")):
            reads.add("st(0)"); writes.update(regs)
        elif name == "fxch":
            reads.update(regs); reads.add("st(0)")
            writes.update(reads & {f"st({i})" for i in range(8)})
        elif name.startswith(("fcom", "fucom")):
            reads.update(regs); reads.add("st(0)")
        elif name.startswith("fcmov"):
            reads.update(regs); reads.add("st(0)"); writes.add("st(0)")
        else:
            reads.update(regs); reads.add("st(0)")
            writes.add(regs[0] if regs else "st(0)")
        if pop or push:
            writes.update({"fptop", "fptag"})
        return reads, writes

    def x87_operand_access(self, instruction, position, access):
        from capstone import CS_OP_REG
        if instruction.mnemonic not in _X87_STACK or instruction.operands[position].type != CS_OP_REG:
            return access
        name = instruction.mnemonic
        if name.startswith(("fst", "fist")):
            return "write"
        if name == "fxch" or (name.startswith("fcmov") and position == 0):
            return "readwrite"
        if name.startswith(("fadd", "fsub", "fmul", "fdiv")) and position == 0:
            return "readwrite"
        return "read"

    def unrepresentable(self, instruction, cs) -> str:
        """Why the fact columns cannot carry this instruction, or the empty string."""
        from capstone import x86_const as x86

        if instruction.mnemonic in _X87_STACK:
            return ""
        if getattr(x86, "X86_GRP_FPU", -1) in instruction.groups:
            return "x87 status/stack effects are outside the assembly fact contract"
        _table, mask = _x86_flag_table(self.flags)
        if cs.CS_GRP_PRIVILEGE in instruction.groups or instruction.eflags & ~mask:
            return "privileged state or flag effects are outside the assembly fact contract"
        if instruction.avx_sae or instruction.avx_rm or any(
            op.avx_bcast or op.avx_zero_opmask for op in instruction.operands
        ):
            return "AVX broadcast, masking or rounding modifiers need explicit fact columns"
        return ""


@functools.cache
def _x86_flag_table(flags: tuple[str, ...]) -> tuple[tuple[tuple[int, str, str], ...], int]:
    """Capstone's eflags bits for each (flag, effect), and the mask of every bit named."""
    from capstone import x86_const as x86

    table: list[tuple[int, str, str]] = []
    mask = 0
    for flag in flags:
        for prefix, effect in (("MODIFY", "modify"), ("RESET", "reset"), ("SET", "set"),
                               ("UNDEFINED", "undefined"), ("TEST", "test"), ("PRIOR", "")):
            bit = getattr(x86, f"X86_EFLAGS_{prefix}_{flag.upper()}", 0)
            mask |= bit
            if bit and effect:
                table.append((bit, flag, effect))
    return tuple(table), mask


def _x86_registers() -> tuple[tuple[str, str, int, int, str], ...]:
    rows: list[tuple[str, str, int, int, str]] = []
    groups = (
        ("rax", "eax", "ax", "al", "ah"), ("rbx", "ebx", "bx", "bl", "bh"),
        ("rcx", "ecx", "cx", "cl", "ch"), ("rdx", "edx", "dx", "dl", "dh"),
        ("rsi", "esi", "si", "sil", ""), ("rdi", "edi", "di", "dil", ""),
        ("rbp", "ebp", "bp", "bpl", ""), ("rsp", "esp", "sp", "spl", ""),
        *((f"r{i}", f"r{i}d", f"r{i}w", f"r{i}b", "") for i in range(8, 16)),
    )
    for full, dword, word, low, high in groups:
        for name, offset, width in ((full, 0, 64), (dword, 0, 32), (word, 0, 16),
                                    (low, 0, 8), (high, 8, 8)):
            if name:
                rows.append((name, full, offset, width, "general"))
    for i in range(32):
        for prefix, width in (("xmm", 128), ("ymm", 256), ("zmm", 512)):
            rows.append((f"{prefix}{i}", f"zmm{i}", 0, width, "vector"))
    rows.extend((name, "rip", 0, width, "instruction_pointer")
                for name, width in (("rip", 64), ("eip", 32), ("ip", 16)))
    rows.extend((name, name, 0, 16, "segment") for name in ("cs", "ds", "es", "fs", "gs", "ss"))
    for i in range(8):
        rows.extend(((f"mm{i}", f"mm{i}", 0, 64, "mmx"), (f"k{i}", f"k{i}", 0, 64, "mask")))
    for prefix in ("cr", "dr"):
        rows.extend((f"{prefix}{i}", f"{prefix}{i}", 0, 64, "system") for i in range(16))
    rows.extend((f"st({i})", f"st({i})", 0, 80, "x87") for i in range(8))
    rows.extend((name, name, 0, 16, "x87_control") for name in ("fpsw", "fpcw", "fptag"))
    rows.append(("fptop", "fpsw", 11, 3, "x87_control"))
    return tuple(rows)


def _sysv_abi() -> tuple[tuple[str, tuple], ...]:
    arguments = ("rdi", "rsi", "rdx", "rcx", "r8", "r9")
    preserved = ("rbx", "rbp", "r12", "r13", "r14", "r15", "rsp")
    rows: list[tuple[str, tuple]] = [("asm_abi_argument", ("integer", i, name)) for i, name in enumerate(arguments)]
    rows.extend(("asm_abi_argument", ("float", i, f"xmm{i}")) for i in range(8))
    rows.extend(("asm_abi_result", (kind, i, name))
                for kind, names in (("integer", ("rax", "rdx")), ("float", ("xmm0", "xmm1")))
                for i, name in enumerate(names))
    rows.extend(("asm_abi_preserved", (name,)) for name in preserved)
    rows.append(("asm_abi_variadic_count", ("al",)))
    rows.append(("asm_abi_result", ("long_double", 0, "st(0)")))
    rows.extend(("asm_abi_property", (key, value)) for key, value in (
        ("return_address", -8), ("stack_arguments", 0), ("stack_alignment", 16), ("red_zone", 128),
    ))
    return tuple(rows)


_X87_STACK = {
    **{name: (0, 1) for name in ("fld", "fild", "fld1", "fldz")},
    **{name: (1, 0) for name in ("fstp", "fistp", "faddp", "fsubp", "fsubrp", "fmulp", "fdivp", "fdivrp", "fcompi", "fucompi")},
    **{name: (0, 0) for name in ("fst", "fist", "fldcw", "fnstcw", "fxch", "fadd", "fsub", "fsubr", "fmul", "fdiv", "fdivr", "fcomi", "fucomi",
                               "fcmovb", "fcmove", "fcmovbe", "fcmovu", "fcmovnb", "fcmovne", "fcmovnbe", "fcmovnu")},
}


_X86_CONDITIONS = (
    ("o", "o"), ("no", "no"), ("b", "b"), ("c", "b"), ("nae", "b"),
    ("ae", "ae"), ("nb", "ae"), ("nc", "ae"), ("e", "e"), ("z", "e"),
    ("ne", "ne"), ("nz", "ne"), ("be", "be"), ("na", "be"), ("a", "a"),
    ("nbe", "a"), ("s", "s"), ("ns", "ns"), ("p", "p"), ("pe", "p"),
    ("np", "np"), ("po", "np"), ("l", "l"), ("nge", "l"), ("ge", "ge"),
    ("nl", "ge"), ("le", "le"), ("ng", "le"), ("g", "g"), ("nle", "g"),
)

X86_64_LINUX = Machine(
    name="x86-64",
    convention="System V AMD64",
    elf_machine=62,
    triple="x86_64-pc-linux-gnu",
    flags=("cf", "pf", "af", "zf", "sf", "of", "df"),
    flag_registers=frozenset({"eflags", "rflags", "flags"}),
    condition_codes=("o", "no", "b", "ae", "e", "ne", "be", "a", "s", "ns", "p", "np", "l", "ge", "le", "g"),
    condition_aliases=_X86_CONDITIONS,
    condition_stems=("cmov", "set", "j"),
    prefixes=(("rep", "rep"), ("repe", "rep"), ("repz", "rep"), ("repne", "repne"), ("repnz", "repne"), ("lock", "lock")),
    mnemonic_aliases=(("movabs", "mov"), ("sal", "shl"), ("retq", "ret")),
    pc_registers=frozenset({"rip", "eip"}),
    phantom_registers=frozenset({"eiz", "riz"}),
    vector_prefixes=("xmm", "ymm", "zmm"),
    mask_prefix="k",
    address_only=frozenset({"lea"}),
    context_transfers=frozenset({"call", "jmp"}),
    scales=frozenset({1, 2, 4, 8}),
    reference_modifiers=frozenset({"", "plt", "gotpcrel"}),
    # R_X86_64_64, PC32, PLT32, GOTPCREL, 32, 32S, PC64, GOTPCRELX, REX_GOTPCRELX.
    relocations=(
        (1, (8, False, "")), (2, (4, True, "")), (4, (4, True, "plt")),
        (9, (4, True, "gotpcrel")), (10, (4, False, "")), (11, (4, False, "")),
        (24, (8, True, "")), (41, (4, True, "gotpcrel")), (42, (4, True, "gotpcrel")),
    ),
    source_prefixes=frozenset({
        "rep", "repe", "repz", "repne", "repnz", "lock", "data16", "addr32",
        "bnd", "notrack", "xacquire", "xrelease", "rex64",
    }),
    string_instructions=re.compile(r"(?:movs|cmps|scas|lods|stos|ins|outs)[bwdq]"),
    implicit_stores=re.compile(r"(?:movs|stos|ins)[bwdq]"),
    control_transfers=frozenset({
        "call", "jmp", "j", "ret", "retf", "iret", "iretd", "iretq",
        "jcxz", "jecxz", "jrcxz", "ud2", "hlt", "int", "int1", "int3",
        "syscall", "sysenter", "sysret", "sysexit", "xbegin", "xend", "xabort",
    }),
    control_prefixes=("loop",),
    stack_pushers=frozenset({"push"}),
    registers=_x86_registers(),
    abi=_sysv_abi(),
)

# Every machine the reader describes.  Selection is by evidence: `describe`
# takes the ELF header's machine number, `describe_name` an artifact's or
# module's recorded name.  Text assembly carries no header, so a caller that
# assembles text without naming a machine gets the reader's one machine.
MACHINES: tuple[Machine, ...] = (X86_64_LINUX,)
DEFAULT_MACHINE = X86_64_LINUX


def describe(elf_machine: int) -> Machine:
    for machine in MACHINES:
        if machine.elf_machine == elf_machine:
            return machine
    known = ", ".join(f"{m.name} ({m.elf_machine})" for m in MACHINES)
    raise UnknownMachine(f"ELF machine {elf_machine} is not one the assembly reader describes: {known}")


def describe_name(name: str) -> Machine:
    for machine in MACHINES:
        if machine.name == name:
            return machine
    known = ", ".join(m.name for m in MACHINES)
    raise UnknownMachine(f"{name!r} is not a machine the assembly reader describes: {known}")


def register_names() -> frozenset[str]:
    """Register names of every described machine: language vocabulary, not program text."""
    return frozenset(row[0] for machine in MACHINES for row in machine.registers)
