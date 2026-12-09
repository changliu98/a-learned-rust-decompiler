"""Flat Capstone evidence and uninterpreted data bytes from stripped ELF.

ELF headers select executable bytes and their load addresses. Each executable
byte belongs to exactly one linear-sweep decode or an explicit undecoded span.
Capstone instructions are decode observations, not claims of reachability or
function membership. No symbol or region is recovered here.

Data bytes (M5r, 2026-10-06; DESIGN.md decision 11, section 8.3 item 2).
Every allocated, non-executable section of nonzero size is one row
``data_span(binary, section, address, size, writable, initialized)``: its
name, load address and size, its SHF_WRITE flag, and whether the file holds
its bytes (false for SHT_NOBITS: ``.bss``, ``.tbss``, ``.relro_padding``).
Every byte of an initialized section of readable program data -- ``.rodata``,
``.rodata1``, ``.rodata.*``, ``.data``, ``.data1``, ``.data.*`` (so
``.data.rel.ro``), ``.tdata`` -- is one row ``data_byte(binary, address,
value)``, uninterpreted: no string, pointer, object or jump-table claim is
made; those are for rules. A section that holds symbols, relocations, unwind
data or the dynamic linker's state (``_WITHHELD``, checked first), and a
section the reader does not know, keeps its span and never publishes a byte.
The stripped contract is otherwise unchanged: no symbols, no relocations, no
unwind data, no function boundaries, no object extents. A pointer the dynamic
linker fills (a reference into libstd.so, any pointer of a PIE) reads as its
file bytes, usually zero; its value needs the relocations the contract
withholds. Section names and the two flags are language cells (ELF
vocabulary a rule may name); addresses, sizes and byte values are program
data. Every published byte is accounted for: ``validate_raw`` refuses a
module whose ``data_byte`` rows do not cover exactly its readable spans.

Entry-rooted input (Chang, 2026-10-07; DESIGN.md 13). A real binary is
hundreds of thousands of instructions, and a decompiler is asked for one
function of it. Given the target's entry, the reader keeps the instructions
reachable from it by fallthrough and direct transfers, the bodies of its
direct callees read the same way, and every data byte; of each kept
instruction it publishes the whole Capstone detail, as of every instruction
before ("as long as it is from stripped binary, we provide all info capstone
can provide"). ``capstone_entry(binary, address)`` names the entry. The
reader still names no boundary: where the function ends, which kept code is
a callee's and what a jump table dispatches to are the rules' to derive.
Without an entry the whole binary is the input, as before.

Several entries at once (Chang, 2026-10-20; DESIGN.md 20.38: "only provide
the function facts"). The learning input is one ELF read from the entries
of every label the frozen set holds for it: ``entries=`` roots the same
read at each of them, the kept set is the union of their closures, and one
``capstone_entry`` row names each entry, in address order. The whole split
binary is 143,000 to 443,000 instructions; its sixteen labelled functions
with their direct callees are 2,400 to 3,000. An entry at which the sweep
holds no instruction keeps its row and roots nothing (a single ``entry=``
still refuses it by name): the label at it is then refused at evaluation,
by name, and the input's receipt lists it.

Basic analysis (Chang, 2026-10-07: "we also want to provide capstone provided
basic analysis as input"): what follows from Capstone's decode is published
as rows rather than left for rules to re-derive. ``capstone_flow(instruction,
kind, target)`` gives an instruction's successors as the reader computed
them: ``fallthrough``, a direct ``jump`` or ``call`` target, and each
``table`` entry of a jump table read as LLVM lays tables out (``_table_targets``);
an indirect transfer with no table has no row beyond its fallthrough.
``capstone_reference(instruction, position, address)`` resolves a
rip-relative memory operand to its absolute address. ``capstone_flag_effect
(instruction, field, flag, effect)`` decodes ``eflags``/``fpu_flags`` with
Capstone's own constant names (``X86_EFLAGS_MODIFY_CF`` is flag ``CF``,
effect ``modify``); the raw masks stay in ``capstone_flag_bits``.

Cache format ``ink.asm.capstone.v3`` (``CACHE_FORMAT``; was ``v2``, before
that ``v1``). A v1 cache has no data rows, a v2 cache is a whole binary with
no entry; ``refuse_retired_cache`` refuses both by the format's name. The
format name is the cache's only version: a change to the rows this module
writes is a new name, and the old one joins ``RETIRED_CACHE_FORMATS``. The
reader stamps nothing else on a cache (Chang, 2026-10-07: the loader loads
assembly, nothing else).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import threading
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .facts import AssemblyFact

from ..pipeline import budget
from ..engine.provenance import Derivation
from .machine import describe


COLUMNS = {
    'capstone_binary': ('binary', 'name', 'version', 'architecture', 'bits'),
    'capstone_entry': ('binary', 'address'),
    'capstone_instruction': ('binary', 'instruction', 'address', 'size', 'opcode_id', 'mnemonic'),
    'capstone_name': ('instruction', 'name'),
    'capstone_text': ('instruction', 'mnemonic', 'operands'),
    'capstone_bytes': ('binary', 'address', 'bytes'),
    'capstone_undecoded': ('binary', 'address', 'bytes'),
    'capstone_group': ('instruction', 'position', 'group_id', 'group_name'),
    'capstone_register_access': ('instruction', 'source', 'access', 'position', 'register_id', 'register'),
    'capstone_detail_error': ('instruction', 'operation', 'message'),
    'capstone_operand': ('instruction', 'position', 'type_id', 'kind', 'size', 'access', 'avx_bcast', 'avx_zero_opmask'),
    'capstone_operand_register': ('instruction', 'position', 'register_id', 'register'),
    'capstone_operand_immediate': ('instruction', 'position', 'value'),
    'capstone_operand_memory': ('instruction', 'position', 'segment_id', 'base_id', 'index_id', 'scale', 'displacement'),
    'capstone_operand_memory_register': ('instruction', 'position', 'role', 'register_id', 'register'),
    'capstone_prefix': ('instruction', 'position', 'value'),
    'capstone_opcode': ('instruction', 'position', 'value'),
    'capstone_x86': ('instruction', 'field', 'value'),
    'capstone_x86_register': ('instruction', 'field', 'register_id', 'register'),
    # Capstone exposes eflags/fpu_flags through a union: retain both verbatim,
    # without deciding which ISA effect the instruction means.
    'capstone_flag_bits': ('instruction', 'field', 'hex_value'),
    # Basic analysis (module docstring): successors, resolved rip-relative
    # references and named flag effects.
    'capstone_flow': ('instruction', 'kind', 'target'),
    'capstone_reference': ('instruction', 'position', 'address'),
    'capstone_flag_effect': ('instruction', 'field', 'flag', 'effect'),
    # Readable data (module docstring): one span per allocated, non-executable
    # section; one byte row per byte of its readable program data.
    'data_span': ('binary', 'section', 'address', 'size', 'writable', 'initialized'),
    'data_byte': ('binary', 'address', 'value'),
}
LANGUAGE_CELLS = frozenset({
    ('capstone_instruction', 'mnemonic'), ('capstone_instruction', 'opcode_id'),
    ('capstone_name', 'name'),
    ('capstone_group', 'group_id'), ('capstone_group', 'group_name'),
    ('capstone_register_access', 'source'), ('capstone_register_access', 'access'),
    ('capstone_register_access', 'register_id'), ('capstone_register_access', 'register'),
    ('capstone_operand', 'type_id'), ('capstone_operand', 'kind'), ('capstone_operand', 'size'),
    ('capstone_operand', 'access'), ('capstone_operand', 'avx_bcast'), ('capstone_operand', 'avx_zero_opmask'),
    ('capstone_operand_register', 'register_id'), ('capstone_operand_register', 'register'),
    ('capstone_operand_memory_register', 'role'), ('capstone_operand_memory_register', 'register_id'),
    ('capstone_operand_memory_register', 'register'), ('capstone_x86', 'field'),
    ('capstone_x86_register', 'field'), ('capstone_x86_register', 'register_id'),
    ('capstone_x86_register', 'register'), ('capstone_flag_bits', 'field'),
    ('capstone_flow', 'kind'), ('capstone_flag_effect', 'field'), ('capstone_flag_effect', 'flag'),
    ('capstone_flag_effect', 'effect'),
    ('data_span', 'section'), ('data_span', 'writable'), ('data_span', 'initialized'),
})

CACHE_FORMAT = 'ink.asm.capstone.v4'
# Compact formats this reader no longer writes, and what they lack: loading
# one would hand rules a binary without its data rows, or a whole binary
# where the entry-rooted input is expected.
RETIRED_CACHE_FORMATS = {
    'ink.asm.capstone.v3': 'does not bind the single-function input boundary',
    'ink.asm.capstone.v1': 'has no data_span/data_byte rows (written before M5r)',
    'ink.asm.capstone.v2': 'is a whole binary with no capstone_entry row (written before the entry-rooted input)',
}

_SHF_WRITE, _SHF_ALLOC, _SHT_NOBITS = 0x1, 0x2, 8
# Readable program data: where compilers and linkers put constants and
# variables (gABI .rodata1/.data1, GNU .data.rel.ro, TLS initial images).
_READABLE = frozenset({'.rodata', '.rodata1', '.data', '.data1', '.tdata'})
_READABLE_PREFIXES = ('.rodata.', '.data.', '.tdata.')
# Withheld by the stripped contract: symbols with their hashes and versions,
# relocations, unwind and exception tables, the dynamic linker's state,
# function-pointer arrays (they spell function entries), notes, the
# interpreter path. The .plt sections are executable and never reach here.
_WITHHELD = frozenset({
    '.eh_frame', '.eh_frame_hdr', '.gcc_except_table', '.dynamic', '.dynsym',
    '.dynstr', '.hash', '.interp', '.comment', '.init_array', '.fini_array',
    '.preinit_array', '.ctors', '.dtors', '.tm_clone_table', '.jcr',
})
_WITHHELD_PREFIXES = ('.rela.', '.rel.', '.relr.', '.got', '.note', '.gnu.', '.plt',
                      '.init_array.', '.fini_array.', '.ctors.', '.dtors.')


def publishes_bytes(section: str) -> bool:
    """Whether an initialized section's bytes are readable program data."""
    if section in _WITHHELD or section.startswith(_WITHHELD_PREFIXES):
        return False
    return section in _READABLE or section.startswith(_READABLE_PREFIXES)


# Entry-rooted input (module docstring). A body is filled forward from its
# entry to the farthest instruction it reaches within this many bytes, so the
# cases a jump table dispatches to are kept even when the table is not read;
# a direct jump out of the window is a tail call, read as a callee.
FILL_WINDOW = 0x8000
TABLE_ENTRIES = 4096
_STOPS = frozenset({'hlt', 'ud2', 'ud1', 'ud0', 'int3'})


def _sweep(image, sections, decoder, cs):
    """Pass one: every instruction start of the linear sweep, with what a closure needs of it."""
    from capstone import x86 as x86_constants
    rip = x86_constants.X86_REG_RIP
    insns = {}
    for section in sections:
        data = image.section_bytes(section)
        end = section.address
        for ins in decoder.disasm(data, section.address):
            budget.check()
            if ins.address != end or ins.size <= 0:
                raise AssemblyError('Capstone did not preserve contiguous executable-byte coverage')
            end += ins.size
            if ins.id == 0:
                insns[ins.address] = (ins.size, 'undecoded', None, False, '', ())
                continue
            groups = set(ins.groups)
            if cs.CS_GRP_RET in groups or cs.CS_GRP_IRET in groups:
                kind = 'ret'
            elif cs.CS_GRP_CALL in groups:
                kind = 'call'
            elif cs.CS_GRP_JUMP in groups:
                kind = 'jump'
            elif ins.mnemonic in _STOPS:
                kind = 'stop'
            else:
                kind = 'next'
            operands = []
            for op in ins.operands:
                if op.type == cs.CS_OP_IMM:
                    operands.append(('imm', int(op.imm)))
                elif op.type == cs.CS_OP_REG:
                    operands.append(('reg', op.reg))
                elif op.type == cs.CS_OP_MEM:
                    m = op.mem
                    absolute = ins.address + ins.size + int(m.disp) if m.base == rip else None
                    operands.append(('mem', m.base, m.index, m.scale, int(m.disp), absolute))
            target = operands[0][1] if kind in ('call', 'jump') and operands and operands[0][0] == 'imm' else None
            insns[ins.address] = (ins.size, kind, target, kind == 'jump' and ins.mnemonic not in ('jmp', 'ljmp'),
                                  ins.mnemonic, tuple(operands))
        if end != section.address + len(data):
            raise AssemblyError(f'Capstone omitted executable bytes at {end:#x}')
    return insns


@dataclass(frozen=True)
class _DecodedELF:
    """Immutable binary-wide observations, never a target's fact base."""

    instructions: Mapping[int, tuple]
    order: tuple[int, ...]
    data_facts: tuple[AssemblyFact, ...]


class _DecodeCache:
    """A bounded, process-local reader memo that coalesces concurrent hits.

    Keys bind the exact bytes, source provenance and decoder contract. Entry
    closures and jump-table discoveries remain local to each load: sharing
    those discoveries could expose a table row that this entry never read.
    The prepared-input loader also uses it to share immutable readable-data
    facts. No derived facts, rules, oracle output or prepared-cache format live here.
    """

    def __init__(self, capacity=4):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('decoded ELF capacity must be a positive integer')
        self.capacity = capacity
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key, build):
        with self.lock:
            future = self.entries.get(key)
            owner = future is None
            if owner:
                future = Future()
                self.entries[key] = future
            self.entries.move_to_end(key)
            # Pending callers keep their Future even when an unrelated input
            # evicts its memo. The store itself always has a bounded size.
            while len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
        if owner:
            try:
                value = build()
            except BaseException as error:
                with self.lock:
                    if self.entries.get(key) is future:
                        del self.entries[key]
                future.set_exception(error)
                raise
            future.set_result(value)
            return value
        while True:
            budget.check()
            try:
                return future.result(timeout=0.1)
            except TimeoutError:
                # A builder may itself have raised TimeoutError. Do not turn
                # that completed refusal into an endless wait.
                if future.done():
                    return future.result()


_DECODE_CACHE = _DecodeCache()


def _decoded_elf(image, sections, decoder, cs, machine, provenance):
    from .facts import AssemblyFact

    # Provenance preserves the caller's path spelling, including aliases of
    # one resolved file. Reusing rows must preserve that exact observation.
    key = (provenance, hashlib.sha256(image.data).digest(),
           cs.__version__, machine.name, CACHE_FORMAT)

    def build():
        insns = _sweep(image, sections, decoder, cs)
        data = []
        for section in image.sections:
            if section.executable or not section.flags & _SHF_ALLOC or not section.size:
                continue
            budget.check()
            initialized = section.kind != _SHT_NOBITS
            data.append(AssemblyFact('data_span', (
                0, section.name, section.address, section.size,
                bool(section.flags & _SHF_WRITE), initialized), provenance))
            if initialized and publishes_bytes(section.name):
                data.extend(AssemblyFact('data_byte', (0, section.address + offset, value), provenance)
                            for offset, value in enumerate(image.section_bytes(section)))
        return _DecodedELF(MappingProxyType(insns), tuple(sorted(insns)), tuple(data))

    return _DECODE_CACHE.get(key, build)


def _table_targets(insns, order, address, image, readable):
    """The instructions a jump table dispatches to, read as LLVM lays tables out; nothing when no table is found.

    ``jmp qword ptr [index*8 + table]`` and ``mov reg, qword ptr [index*8 + table]; jmp reg`` hold
    absolute entries; ``lea base, [rip + table]`` followed by a 4-byte ``movsxd``/``mov`` load through
    ``base`` holds entries relative to the table, an 8-byte load absolute ones. Reading stops at the
    first entry that is no instruction start.
    """
    from bisect import bisect_left
    operands = insns[address][5]
    operand = operands[0] if operands else None
    if operand is None:
        return ()
    table, width = None, 0
    if operand[0] == 'mem' and operand[1] == 0 and operand[3] == 8 and operand[5] is None:
        table, width = operand[4], 8
    elif operand[0] == 'reg':
        position = bisect_left(order, address)
        lea, load = {}, None
        for previous in reversed(order[max(0, position - 12):position]):
            mnemonic, ops = insns[previous][4], insns[previous][5]
            if mnemonic == 'lea' and len(ops) == 2 and ops[1][0] == 'mem' and ops[1][5] is not None:
                lea[ops[0][1]] = ops[1][5]
            elif mnemonic in ('movsxd', 'mov') and len(ops) == 2 and ops[1][0] == 'mem' and ops[1][3] in (4, 8) and load is None:
                load = (ops[1][1], ops[1][3], ops[1][4], ops[1][5])
        if load is not None and load[0] == 0 and load[1] == 8 and load[3] is None:
            table, width = load[2], 8
        elif load is not None and load[0] in lea:
            table, width = lea[load[0]], load[1]
    if table is None:
        return ()
    section = next((s for s in readable if s.address <= table < s.address + s.size), None)
    if section is None:
        return ()
    data, offset, targets = image.section_bytes(section), table - section.address, []
    for _ in range(TABLE_ENTRIES):
        chunk = data[offset:offset + width]
        if len(chunk) < width:
            break
        value = int.from_bytes(chunk, 'little', signed=width == 4)
        target = table + value if width == 4 else value
        if target not in insns:
            break
        targets.append(target)
        offset += width
    return targets


def _closure(insns, order, entry, image, readable, tables, extent=None, *, strict_extent=False):
    """The instructions reachable from ``entry`` by fallthrough and direct transfers, and its direct callees.

    A direct jump leaving the function's extent (the unwind tables' when known, else the fill
    window) is a tail call, read as a callee.
    """
    own, callees, work = set(), set(), [entry]
    low, high = entry, entry + (extent or FILL_WINDOW)
    while work:
        address = work.pop()
        if strict_extent and not low <= address < high:
            continue
        if address in own:
            continue
        record = insns.get(address)
        if record is None:
            continue
        own.add(address)
        size, kind, target, conditional = record[:4]
        following = address + size
        if kind in ('ret', 'stop'):
            continue
        if kind == 'jump':
            if target is not None:
                if low <= target < high:
                    work.append(target)
                else:
                    callees.add(target)
            else:
                if address not in tables:
                    tables[address] = tuple(_table_targets(insns, order, address, image, readable))
                work.extend(t for t in tables[address] if low <= t < high)
            if conditional:
                work.append(following)
            continue
        if kind == 'call' and target is not None:
            callees.add(target)
        work.append(following)
    address, farthest = entry, max(own)
    while address <= farthest:
        record = insns.get(address)
        if record is None:
            break
        own.add(address)
        address += record[0]
    return own, callees


def _readable(image):
    return [s for s in image.sections
            if not s.executable and s.flags & _SHF_ALLOC and s.size and s.kind != _SHT_NOBITS]


def _uleb(data: bytes, pos: int) -> tuple[int, int]:
    value, shift = 0, 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        shift += 7
        if not byte & 0x80:
            return value, pos


def _sleb(data: bytes, pos: int) -> tuple[int, int]:
    value, shift = 0, 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        shift += 7
        if not byte & 0x80:
            if byte & 0x40:
                value -= 1 << shift
            return value, pos


_POINTER_SIZES = {0x00: 8, 0x02: 2, 0x03: 4, 0x04: 8, 0x0a: 2, 0x0b: 4, 0x0c: 8}


def _encoded_pointer(data: bytes, pos: int, encoding: int, address: int) -> tuple[int | None, int]:
    """One DWARF EH pointer: its value (None when omitted or unreadable) and the position after it."""
    if encoding == 0xff:
        return None, pos
    form, application = encoding & 0x0f, encoding & 0x70
    if form == 0x01:
        value, after = _uleb(data, pos)
    elif form == 0x09:
        value, after = _sleb(data, pos)
    elif form in _POINTER_SIZES:
        size = _POINTER_SIZES[form]
        value = int.from_bytes(data[pos:pos + size], 'little', signed=form >= 0x09)
        after = pos + size
    else:
        return None, pos
    if application == 0x10:
        value += address + pos
    elif application:
        return None, after
    return (None if encoding & 0x80 else value), after


def fde_ranges(image) -> dict[int, int]:
    """Function extents the unwind tables hold: start address -> size, one per FDE of ``.eh_frame``.

    The stripped binary keeps ``.eh_frame`` (it is allocated; the unwinder needs it), so a
    function's extent, landing pads included, is in the input. The reader uses it to bound
    the entry's body and its callees' and publishes nothing of it: the extent stays a claim
    the rules make.
    """
    section = next((s for s in image.sections if s.name == '.eh_frame' and s.size and s.kind != _SHT_NOBITS), None)
    if section is None:
        return {}
    data, base = image.section_bytes(section), section.address
    ranges, encodings, offset = {}, {}, 0
    while offset + 4 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], 'little')
        if length == 0:
            break
        start = offset + 4
        if length == 0xffffffff:
            length, start = int.from_bytes(data[offset + 4:offset + 12], 'little'), offset + 12
        end = start + length
        if end > len(data) or end <= start + 4:
            break
        try:
            cie_id = int.from_bytes(data[start:start + 4], 'little')
            if cie_id == 0:
                pos = start + 4
                version, pos = data[pos], pos + 1
                terminator = data.index(b'\0', pos)
                augmentation, pos = data[pos:terminator].decode('latin-1'), terminator + 1
                if 'eh' in augmentation:
                    pos += 8
                pos = _uleb(data, pos)[1]
                pos = _sleb(data, pos)[1]
                pos = pos + 1 if version == 1 else _uleb(data, pos)[1]
                encoding = 0x00
                if augmentation.startswith('z'):
                    pos = _uleb(data, pos)[1]
                    for letter in augmentation[1:]:
                        if letter == 'R':
                            encoding, pos = data[pos], pos + 1
                        elif letter == 'L':
                            pos += 1
                        elif letter == 'P':
                            personality, pos = data[pos], pos + 1
                            pos = _encoded_pointer(data, pos, personality, base)[1]
                        elif letter not in ('S', 'B'):
                            break
                encodings[offset] = encoding
            else:
                encoding = encodings.get(start - cie_id)
                if encoding is not None:
                    begin, pos = _encoded_pointer(data, start + 4, encoding, base)
                    size, pos = _encoded_pointer(data, pos, encoding & 0x0f, base)
                    if begin is not None and size:
                        ranges[begin] = size
        except (IndexError, ValueError):
            break
        offset = end
    return ranges


def _extent(insns, order, start: int, size: int) -> set[int]:
    """Every instruction start of the sweep inside [start, start + size)."""
    from bisect import bisect_left
    kept, index = set(), bisect_left(order, start)
    while index < len(order) and order[index] < start + size:
        kept.add(order[index])
        index += 1
    return kept


def entries_closure(insns, image, entries, tables: dict, *, decoded=None) -> tuple[dict[int, int], tuple[int, ...]]:
    """The union of ``entry_closure`` over ``entries``, and the entries the sweep holds no instruction at.

    The learning read (DESIGN.md 20.38): every label's entry of one ELF roots the same
    read at once.  An entry that is not an instruction of the sweep roots nothing and
    is returned, so the caller can publish its ``capstone_entry`` row and report it.
    """
    kept: dict[int, int] = {}
    unread = []
    for entry in sorted(set(entries)):
        if entry not in insns or insns[entry][1] == 'undecoded':
            unread.append(entry)
            continue
        kept.update(entry_closure(insns, image, entry, tables, decoded=decoded))
    return kept, tuple(unread)


def entry_closure(insns, image, entry: int, tables: dict, *, decoded=None,
                  include_callees: bool = True) -> dict[int, int]:
    """Kept instruction starts and their sizes: the entry's body and its direct callees' bodies.

    A body is the closure by fallthrough and direct transfers (``_closure``) joined with the
    extent the unwind tables give the function (``fde_ranges``): the closure finds the callees and
    serves a function without an FDE; the extent adds what only the unwinder reaches, the
    cleanup landing pads, and what an unread jump table reaches.
    """
    if entry not in insns or insns[entry][1] == 'undecoded':
        raise AssemblyError(f'entry {entry:#x} is not an instruction of the linear sweep')
    order = decoded.order if decoded is not None else sorted(insns)
    ranges = fde_ranges(image)
    readable = _readable(image)
    kept, callees = _closure(insns, order, entry, image, readable, tables, ranges.get(entry),
                             strict_extent=not include_callees)
    if entry in ranges:
        kept |= _extent(insns, order, entry, ranges[entry])
    for callee in sorted(callees) if include_callees else ():
        if callee in insns and callee not in kept and insns[callee][1] != 'undecoded':
            kept |= _closure(insns, order, callee, image, readable, tables, ranges.get(callee))[0]
            if callee in ranges:
                kept |= _extent(insns, order, callee, ranges[callee])
    return {address: insns[address][0] for address in kept}


def _flag_names(cs):
    """Capstone's named flag effects, by bit: X86_EFLAGS_MODIFY_CF is ('CF', 'modify')."""
    from capstone import x86 as x86_constants
    names = {'eflags': {}, 'fpu_flags': {}}
    for name in dir(x86_constants):
        for prefix, field in (('X86_EFLAGS_', 'eflags'), ('X86_FPU_FLAGS_', 'fpu_flags')):
            if name.startswith(prefix):
                effect, _, flag = name[len(prefix):].partition('_')
                names[field][int(getattr(x86_constants, name))] = (flag, effect.lower())
    return names


def _runs(kept: dict[int, int], section) -> list[tuple[int, int]]:
    """Maximal runs of consecutive kept instructions inside one section: (start, length)."""
    runs = []
    for address in sorted(a for a in kept if section.contains(a)):
        if runs and runs[-1][0] + runs[-1][1] == address:
            runs[-1] = (runs[-1][0], runs[-1][1] + kept[address])
        else:
            runs.append((address, kept[address]))
    return runs


def load_capstone(path: Path, reference_text: str = '', *, entry: int | None = None, entries=None,
                  function_entry: int | None = None, function_end: int | None = None,
                  function_ranges=None):
    """Read a stripped ELF: whole, from one ``entry`` (DESIGN.md 13), or from several ``entries`` (20.38)."""
    import capstone as cs
    from .elf import ELFImage, NativeError
    from .facts import AssemblyError, AssemblyFact, AssemblyModule
    if cs.CS_API_MAJOR != 5:
        raise AssemblyError('raw assembly input requires the Capstone 5 detail API')
    try:
        image = ELFImage(path)
        machine = describe(image.machine)
    except (NativeError, ValueError) as error:
        raise AssemblyError(str(error)) from error
    if image.elf_type not in (2, 3):
        raise AssemblyError('raw input requires a stripped linked ELF (ET_EXEC or ET_DYN)')
    if any(s.kind == 2 or (s.name.startswith(('.debug', '.zdebug')) and not s.flags & _SHF_ALLOC) for s in image.sections):
        raise AssemblyError('ELF input must be stripped; remove static symbols and debug sections with llvm-strip --strip-all')
    decoder = machine.decoder(cs)
    decoder.detail, decoder.skipdata = True, True
    decoder.syntax = cs.CS_OPT_SYNTAX_INTEL
    sections = [s for s in image.sections if s.executable and s.flags & _SHF_ALLOC and s.size]
    provenance = Derivation('frontend', source=str(path),
        detail='Capstone detail API; no symbols, relocations, unwind metadata, or function recovery')
    demand = function_end is not None
    if demand:
        if (type(function_entry) is not int or type(function_end) is not int
                or not 0 <= function_entry < function_end):
            raise AssemblyError('load_input requires nonnegative start < exclusive end virtual addresses')
        ranges = tuple(tuple(r) for r in (function_ranges or ((function_entry, function_end-function_entry),)))
        if (any(len(r) != 2 or any(type(v) is not int for v in r) or r[0] < 0 or r[1] <= 0 for r in ranges)
                or tuple(sorted(ranges)) != ranges
                or any(a+s > b for (a,s),(b,_) in zip(ranges, ranges[1:]))
                or not any(a <= function_entry < a+s for a,s in ranges)
                or max(a+s for a,s in ranges) != function_end):
            raise AssemblyError('function ranges must be ordered, disjoint, include the entry and match the exclusive end')
        selected = []
        for start, size in ranges:
            owner = next((s for s in sections if s.address <= start and start+size <= s.address+s.size), None)
            if owner is None:
                raise AssemblyError('function range must fit completely in an allocated executable section')
            selected.append(replace(owner, address=start, offset=owner.offset+start-owner.address, size=size))
        sections = selected
        insns = _sweep(image, sections, decoder, cs)
        data = tuple(AssemblyFact('data_span', (0, s.name, s.address, s.size,
                     bool(s.flags & _SHF_WRITE), s.kind != _SHT_NOBITS), provenance)
                     for s in image.sections if not s.executable and s.flags & _SHF_ALLOC and s.size)
        decoded = _DecodedELF(MappingProxyType(insns), tuple(sorted(insns)), data)
    else:
        decoded = _decoded_elf(image, sections, decoder, cs, machine, provenance)
    insns, tables, kept = decoded.instructions, {}, None
    if sum(value is not None for value in (entry, entries, function_entry)) > 1:
        raise AssemblyError('choose one function input or one diagnostic entry mode')
    roots = None
    if function_entry is not None:
        if type(function_entry) is not int or function_entry < 0:
            raise AssemblyError('the function entry must be a non-negative address')
        roots = (function_entry,)
        kept = ({address: record[0] for address, record in insns.items()} if demand else
                entry_closure(insns, image, function_entry, tables, decoded=decoded, include_callees=False))
        if demand:
            readable = _readable(image)
            for address, record in insns.items():
                if record[1] == 'jump' and record[2] is None:
                    tables[address] = tuple(_table_targets(insns, decoded.order, address, image, readable))
    elif entries is not None:
        roots = tuple(sorted(set(entries)))
        if not roots or any(type(root) is not int or root < 0 for root in roots):
            raise AssemblyError('the entries must be one or more non-negative addresses')
        kept, unread = entries_closure(insns, image, roots, tables, decoded=decoded)
        if not kept:
            raise AssemblyError('none of the entries ' + ', '.join(f'{root:#x}' for root in unread)
                                + ' is an instruction of the linear sweep')
    elif entry is not None:
        if type(entry) is not int or entry < 0:
            raise AssemblyError('the entry must be a non-negative address')
        roots = (entry,)
        kept = entry_closure(insns, image, entry, tables, decoded=decoded)
    else:
        order, readable = decoded.order, _readable(image)
        for address, record in insns.items():
            if record[1] == 'jump' and record[2] is None:
                tables[address] = tuple(_table_targets(insns, order, address, image, readable))
    flag_names = _flag_names(cs)
    facts, lines = [], []
    def add(relation, *values):
        facts.append(AssemblyFact(relation, tuple(values), provenance))
    add('capstone_binary', 0, path.stem, cs.__version__, machine.name, 64)
    for root in roots or ():
        add('capstone_entry', 0, root)
    for section in sections:
        data = image.section_bytes(section)
        runs = [(section.address, len(data))] if kept is None else _runs(kept, section)
        for start, length in runs:
            end = start
            offset = start - section.address
            for ins in decoder.disasm(data[offset:offset + length], start):
                budget.check()
                if ins.address != end or ins.size <= 0:
                    raise AssemblyError('Capstone did not preserve contiguous executable-byte coverage')
                end += ins.size
                raw = bytes(ins.bytes).hex()
                add('capstone_bytes', 0, ins.address, raw)
                if ins.id == 0:
                    add('capstone_undecoded', 0, ins.address, raw)
                    lines.append(f'{ins.address:#x}: {raw} .byte (undecoded)')
                    continue
                # IDs describe positions in the input file, not functions. The
                # dataset grouper namespaces them across different binaries.
                identity = section.offset + ins.address - section.address + 1
                add('capstone_instruction', 0, identity, ins.address, ins.size, ins.id, ins.mnemonic)
                add('capstone_name', identity, ins.insn_name() or '')
                add('capstone_text', identity, ins.mnemonic, ins.op_str)
                lines.append(f'{ins.address:#x} [{identity}]: {raw} {ins.mnemonic} {ins.op_str}'.rstrip())
                for i, group in enumerate(ins.groups):
                    add('capstone_group', identity, i, group, ins.group_name(group) or '')
                accesses = [('implicit', 'read', ins.regs_read), ('implicit', 'write', ins.regs_write)]
                try:
                    reads, writes = ins.regs_access()
                    accesses += [('combined', 'read', reads), ('combined', 'write', writes)]
                except cs.CsError as error:
                    add('capstone_detail_error', identity, 'regs_access', str(error))
                for origin, access, registers in accesses:
                    for i, register in enumerate(registers):
                        add('capstone_register_access', identity, origin, access, i, register, ins.reg_name(register) or '')
                for i, value in enumerate(ins.prefix): add('capstone_prefix', identity, i, value)
                for i, value in enumerate(ins.opcode): add('capstone_opcode', identity, i, value)
                for field in ('rex', 'addr_size', 'modrm', 'sib', 'disp', 'sib_scale', 'xop_cc',
                              'sse_cc', 'avx_cc', 'avx_sae', 'avx_rm', 'modrm_offset',
                              'disp_offset', 'disp_size', 'imm_offset', 'imm_size'):
                    add('capstone_x86', identity, field, int(getattr(ins, field)))
                for field in ('sib_base', 'sib_index'):
                    register = getattr(ins, field)
                    add('capstone_x86_register', identity, field, register, ins.reg_name(register) or '')
                for field in ('eflags', 'fpu_flags'):
                    add('capstone_flag_bits', identity, field, hex(getattr(ins, field)))
                for i, op in enumerate(ins.operands):
                    kind = {cs.CS_OP_REG: 'register', cs.CS_OP_IMM: 'immediate', cs.CS_OP_MEM: 'memory'}.get(op.type, 'invalid')
                    add('capstone_operand', identity, i, op.type, kind, op.size, op.access, op.avx_bcast, bool(op.avx_zero_opmask))
                    if op.type == cs.CS_OP_REG:
                        add('capstone_operand_register', identity, i, op.reg, ins.reg_name(op.reg) or '')
                    elif op.type == cs.CS_OP_IMM:
                        add('capstone_operand_immediate', identity, i, int(op.imm))
                    elif op.type == cs.CS_OP_MEM:
                        m = op.mem
                        add('capstone_operand_memory', identity, i, m.segment, m.base, m.index, m.scale, int(m.disp))
                        for role in ('segment', 'base', 'index'):
                            register = getattr(m, role)
                            add('capstone_operand_memory_register', identity, i, role, register, ins.reg_name(register) or '')
                add('capstone_x86', identity, 'op_count', len(ins.operands))
                # Basic analysis (module docstring): successors, references, named flag effects.
                size, kind, target, conditional, _mnemonic, operands = insns[ins.address]
                if kind not in ('ret', 'stop') and (kind != 'jump' or conditional):
                    add('capstone_flow', identity, 'fallthrough', ins.address + size)
                if kind in ('jump', 'call') and target is not None:
                    add('capstone_flow', identity, kind, target)
                for table_target in tables.get(ins.address, ()):
                    add('capstone_flow', identity, 'table', table_target)
                for position, operand in enumerate(operands):
                    if operand[0] == 'mem' and operand[5] is not None:
                        add('capstone_reference', identity, position, operand[5])
                for field in ('eflags', 'fpu_flags'):
                    mask = int(getattr(ins, field))
                    for bit, (flag, effect) in flag_names[field].items():
                        if mask & bit:
                            add('capstone_flag_effect', identity, field, flag, effect)
            if end != start + length:
                raise AssemblyError(f'Capstone omitted executable bytes at {end:#x}')
    if not lines:
        raise AssemblyError('stripped ELF has no executable bytes')
    facts.extend(decoded.data_facts)
    return AssemblyModule(str(path), '\n'.join(lines), tuple(facts), reference_text,
                          machine=machine.name, binary_path=str(path), function_entry=function_entry,
                          function_end=function_end, demand_binary=demand)


def validate_raw(rows, *, data_required=True):
    """Validate evidence identities/coverage; do not recover any regions."""
    from .facts import AssemblyError
    binaries = {row[0] for row in rows.get('capstone_binary', ())}
    if not binaries or len(binaries) != len(rows.get('capstone_binary', ())):
        raise AssemblyError('raw disassembly requires distinct binary identities')
    instructions = {}
    for binary, identity, address, size, opcode, mnemonic in rows.get('capstone_instruction', ()):
        if binary not in binaries or identity in instructions or type(address) is not int or address < 0 or not 0 < size <= 15:
            raise AssemblyError('invalid raw instruction identity/address/size')
        instructions[identity] = (binary, address, size)
    spans = {}
    for binary, address, encoded in rows.get('capstone_bytes', ()):
        try: data = bytes.fromhex(encoded)
        except (TypeError, ValueError) as error: raise AssemblyError('invalid raw instruction bytes') from error
        if binary not in binaries or not data or (binary, address) in spans:
            raise AssemblyError('invalid or duplicate raw byte span')
        spans[binary, address] = len(data)
    for binary, address, size in instructions.values():
        if spans.get((binary, address)) != size:
            raise AssemblyError('raw instruction size differs from its bytes')
    # One entry (DESIGN 13) or every label's entry of the binary (20.38), each
    # named once; an entry the sweep holds no instruction at keeps its row and
    # roots nothing, so the label at it is refused by name at evaluation.
    entries = rows.get('capstone_entry', ())
    if len({(row[0], row[1]) for row in entries}) != len(entries):
        raise AssemblyError('capstone_entry: an entry is named once per binary')
    for binary, address in entries:
        if binary not in binaries or type(address) is not int or address < 0:
            raise AssemblyError(f'capstone_entry: {address!r} is not an address of binary {binary!r}')
    readable, seen = {}, set()
    for row in rows.get('data_span', ()):
        binary, section, address, size, writable, initialized = row
        if (binary not in binaries or not isinstance(section, str) or not section
                or type(address) is not int or address < 0 or type(size) is not int or size <= 0
                or type(writable) is not bool or type(initialized) is not bool):
            raise AssemblyError(f'data_span: invalid row {row!r}')
        if (binary, section, address) in seen:
            raise AssemblyError(f'data_span: duplicate section {section} at {address:#x}')
        seen.add((binary, section, address))
        if data_required and initialized and publishes_bytes(section):
            readable.setdefault(binary, set()).update(range(address, address + size))
    published = {}
    if not data_required and rows.get('data_byte'):
        raise AssemblyError('demand input data bytes belong to binary query replies')
    for row in rows.get('data_byte', ()):
        binary, address, value = row
        if binary not in binaries or type(address) is not int or type(value) is not int or not 0 <= value <= 255:
            raise AssemblyError(f'data_byte: invalid row {row!r}')
        if address in published.setdefault(binary, set()):
            raise AssemblyError(f'data_byte: duplicate byte at {address:#x}')
        published[binary].add(address)
    for binary in binaries:
        have, want = published.get(binary, set()), readable.get(binary, set())
        if have - want:
            raise AssemblyError(f'data_byte: byte at {min(have - want):#x} lies in no readable data_span')
        if want - have:
            raise AssemblyError(f'data_byte: readable byte at {min(want - have):#x} has no row')
    for relation, values in rows.items():
        columns = COLUMNS.get(relation)
        if columns and columns[0] == 'instruction':
            for row in values:
                if row[0] not in instructions:
                    raise AssemblyError(f'{relation}: no corresponding decoded instruction')
    if set(rows) - COLUMNS.keys():
        raise AssemblyError('raw disassembly may contain only Capstone evidence and data bytes; '
                            'recovered facts and machine/ABI vocabulary belong to rules')


def raw_listing(facts):
    text = {f.values[0]: f'{f.values[1]} {f.values[2]}'.rstrip() for f in facts if f.relation == 'capstone_text'}
    instructions = {(f.values[0], f.values[2]): f.values[1]
                    for f in facts if f.relation == 'capstone_instruction'}
    lines = []
    for fact in facts:
        if fact.relation != 'capstone_bytes': continue
        binary, address, encoded = fact.values
        identity = instructions.get((binary, address))
        detail = f'[{identity}] {text[identity]}' if identity is not None else '.byte (undecoded)'
        lines.append(f'{binary}:{address:#x}: {encoded} {detail}')
    return '\n'.join(lines)


def refuse_retired_cache(document, path) -> None:
    """Refuse, by its format's name, a compact cache this reader no longer writes."""
    from .facts import AssemblyError
    if isinstance(document, dict) and document.get('format') in RETIRED_CACHE_FORMATS:
        name = document['format']
        raise AssemblyError(f'{path}: cache format {name} {RETIRED_CACHE_FORMATS[name]}; '
                            f'this reader writes {CACHE_FORMAT}; rebuild the raw artifact')


def snapshot(module, *, sources, reference):
    """Lossless compact cache: common source provenance is stored once."""
    if not module.raw_disassembly:
        raise ValueError('compact raw cache requires Capstone-only evidence')
    entries = [f.values[1] for f in module.facts if f.relation == 'capstone_entry']
    return {'format': CACHE_FORMAT, 'frontend': 'asm',
            'source': module.source_name, 'machine': module.machine,
            'function_entry': module.function_entry,
            'function_end': module.function_end, 'demand_binary': module.demand_binary,
            'code_ranges': module.code_ranges,
            **({'entry': entries[0]} if entries else {}),
            'sources': [{'path': item['path']} for item in sources],
            'reference': {'path': reference['path']} if reference else None,
            'schema': {k: list(v) for k, v in COLUMNS.items()},
            'facts': [[f.relation, *f.values] for f in module.facts]}
