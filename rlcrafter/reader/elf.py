"""Native ELF evidence, conservative lift roots, and rule-driven recovery.

The reader reports observations and does not call a disassembler.  A native
frontend nevertheless needs a few symbols before LLVM exists, so
``bootstrap_symbols`` mechanically turns only strong ELF metadata into temporary
lift roots.  Those roots make the rule-free cold start possible; they are not the
``recovered_symbol`` claims that the functions substep derives after lifting.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import struct
from typing import Iterable

from ..engine import EngineError, Value


ELF_MAGIC = b"\x7fELF"
_ELF_HEADER = struct.Struct("<16sHHIQQQIHHHHHH")
_SECTION_HEADER = struct.Struct("<IIQQQQIIQQ")
_SYMBOL = struct.Struct("<IBBHQQ")
_DYNAMIC = struct.Struct("<qQ")

EM_X86_64 = 62
_SHT_SYMTAB = 2
_SHT_STRTAB = 3
_SHT_DYNAMIC = 6
_SHT_NOBITS = 8
_SHT_DYNSYM = 11
_SHT_INIT_ARRAY = 14
_SHT_FINI_ARRAY = 15
_SHF_EXECINSTR = 0x4
_STT_FUNC = 2
_STT_GNU_IFUNC = 10
_SHN_UNDEF = 0

_DT_NULL = 0
_DT_INIT = 12
_DT_FINI = 13

_DW_EH_PE_OMIT = 0xFF
_DW_EH_PE_INDIRECT = 0x80
_DW_EH_PE_APPLICATION = 0x70
_DW_EH_PE_FORMAT = 0x0F
_DW_EH_PE_PCREL = 0x10
_DW_EH_PE_DATAREL = 0x30


class NativeError(EngineError):
    """The native input is unsupported or could not be lifted safely."""


@dataclass(frozen=True)
class Section:
    index: int
    name_offset: int
    name: str
    kind: int
    flags: int
    address: int
    offset: int
    size: int
    link: int
    info: int
    alignment: int
    entry_size: int

    @property
    def executable(self) -> bool:
        return bool(self.flags & _SHF_EXECINSTR)

    def contains(self, address: int) -> bool:
        return self.size > 0 and self.address <= address < self.address + self.size

    def packed(self) -> bytes:
        return _SECTION_HEADER.pack(
            self.name_offset,
            self.kind,
            self.flags,
            self.address,
            self.offset,
            self.size,
            self.link,
            self.info,
            self.alignment,
            self.entry_size,
        )


@dataclass(frozen=True)
class ExistingSymbol:
    address: int
    size: int
    name: str
    section_index: int


@dataclass(frozen=True)
class BinaryFact:
    relation: str
    values: tuple[Value, ...]
    detail: str


@dataclass(frozen=True)
class RecoveredSymbol:
    address: int
    size: int
    name: str
    section_index: int
    section: str
    offset: int


def bootstrap_symbols(facts: Iterable[BinaryFact]) -> tuple[RecoveredSymbol, ...]:
    """Build the conservative symbol set needed only to obtain LLVM.

    This is frontend plumbing, not function recovery.  It admits entries named
    by unwind metadata, the ELF entry point, an existing defined function symbol,
    a linker-created init/fini entry, or an init/fini-array pointer, and only when
    the address is in an executable section.  Bytewise E8/E9 observations are
    deliberately ignored: before disassembly they cannot prove an instruction
    boundary.  Zero sizes let the lifter bound each root at the next symbol or the
    section end.
    """

    rows = tuple(facts)
    executable_sections: set[int] = set()
    locations: dict[int, tuple[int, str, int]] = {}
    existing_names: dict[int, set[str]] = {}
    default_names: dict[int, str] = {}
    entries: set[int] = set()

    for fact in rows:
        values = fact.values
        if fact.relation == "binary_section" and len(values) == 5:
            section_index, _section, _address, _size, executable = values
            if (
                executable is True
                and isinstance(section_index, int)
                and not isinstance(section_index, bool)
            ):
                executable_sections.add(section_index)
        elif fact.relation == "binary_location" and len(values) == 4:
            address, section_index, section, offset = values
            if (
                isinstance(address, int)
                and not isinstance(address, bool)
                and isinstance(section_index, int)
                and not isinstance(section_index, bool)
                and isinstance(section, str)
                and isinstance(offset, int)
                and not isinstance(offset, bool)
            ):
                locations[address] = (section_index, section, offset)
        elif fact.relation == "binary_default_name" and len(values) == 2:
            address, name = values
            if (
                isinstance(address, int)
                and not isinstance(address, bool)
                and isinstance(name, str)
                and name
            ):
                default_names[address] = name
        elif fact.relation == "binary_existing_symbol" and len(values) == 3:
            address, _size, name = values
            if (
                isinstance(address, int)
                and not isinstance(address, bool)
                and isinstance(name, str)
                and name
            ):
                entries.add(address)
                existing_names.setdefault(address, set()).add(name)
        elif fact.relation in {
            "binary_fde",
            "binary_entry_point",
            "binary_special_entry",
        } and values:
            address = values[0]
            if isinstance(address, int) and not isinstance(address, bool):
                entries.add(address)
        elif fact.relation == "binary_function_pointer" and len(values) == 3:
            target = values[1]
            if isinstance(target, int) and not isinstance(target, bool):
                entries.add(target)

    symbols: list[RecoveredSymbol] = []
    for address in sorted(entries):
        location = locations.get(address)
        if location is None:
            continue
        section_index, section, offset = location
        if section_index not in executable_sections:
            continue
        names = existing_names.get(address)
        name = min(names) if names else default_names.get(address)
        if name is None:
            raise NativeError(
                f"ELF lift root 0x{address:x} has no existing or default name"
            )
        symbols.append(
            RecoveredSymbol(address, 0, name, section_index, section, offset)
        )

    if not symbols:
        raise NativeError("ELF metadata exposes no conservative function lift roots")
    return tuple(symbols)


def is_elf(path: str | Path) -> bool:
    with Path(path).open("rb") as stream:
        return stream.read(4) == ELF_MAGIC


def _align(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    return (value + alignment - 1) & -alignment


def _string(table: bytes, offset: int, label: str) -> str:
    if not 0 <= offset < len(table):
        raise NativeError(f"{label} string offset {offset} is outside its table")
    end = table.find(b"\0", offset)
    if end < 0:
        raise NativeError(f"{label} string at offset {offset} is unterminated")
    return table[offset:end].decode("utf-8", errors="replace")


class ELFImage:
    """A strict, dependency-free reader for little-endian ELF64 files.

    The header's machine is recorded, not judged: the assembly reader selects
    its machine description from it (rlcrafter/reader/machine.py), and the two x86-64
    evidence methods here, ``rel32_transfers`` and ``evidence``, check it
    for themselves.
    """

    def __init__(self, source: str | Path):
        self.source = Path(source).resolve()
        self.data = self.source.read_bytes()
        if len(self.data) < _ELF_HEADER.size:
            raise NativeError(f"{self.source}: truncated ELF header")
        header = _ELF_HEADER.unpack_from(self.data)
        ident = header[0]
        if ident[:4] != ELF_MAGIC:
            raise NativeError(f"{self.source}: not an ELF file")
        if ident[4] != 2 or ident[5] != 1:
            raise NativeError(
                f"{self.source}: only little-endian ELF64 inputs are supported"
            )
        (
            _ident,
            self.elf_type,
            self.machine,
            version,
            self.entry_point,
            self.program_header_offset,
            self.section_header_offset,
            self.flags,
            self.header_size,
            self.program_header_size,
            self.program_header_count,
            self.section_header_size,
            self.section_count,
            self.section_name_index,
        ) = header
        if version != 1:
            raise NativeError(f"{self.source}: only ELF version 1 is supported")
        if self.section_header_size != _SECTION_HEADER.size:
            raise NativeError(
                f"{self.source}: unsupported section-header size "
                f"{self.section_header_size}"
            )
        if self.section_count == 0 or self.section_name_index == 0xFFFF:
            raise NativeError(f"{self.source}: extended ELF section indexes are unsupported")
        table_end = self.section_header_offset + self.section_count * _SECTION_HEADER.size
        if self.section_header_offset < self.header_size or table_end > len(self.data):
            raise NativeError(f"{self.source}: section-header table is outside the file")

        raw_headers = [
            _SECTION_HEADER.unpack_from(
                self.data,
                self.section_header_offset + index * _SECTION_HEADER.size,
            )
            for index in range(self.section_count)
        ]
        if not 0 <= self.section_name_index < self.section_count:
            raise NativeError(f"{self.source}: invalid section-name table index")
        shstr_header = raw_headers[self.section_name_index]
        shstr_data = self._raw_section_bytes(shstr_header, ".shstrtab")
        sections: list[Section] = []
        for index, raw in enumerate(raw_headers):
            section = Section(
                index,
                raw[0],
                _string(shstr_data, raw[0], f"section {index}"),
                raw[1],
                raw[2],
                raw[3],
                raw[4],
                raw[5],
                raw[6],
                raw[7],
                raw[8],
                raw[9],
            )
            if section.kind != _SHT_NOBITS:
                self._checked_range(section.offset, section.size, section.name)
            sections.append(section)
        self.sections = tuple(sections)

    def _checked_range(self, offset: int, size: int, label: str) -> None:
        if offset < 0 or size < 0 or offset + size > len(self.data):
            raise NativeError(f"{self.source}: {label or 'unnamed section'} is truncated")

    def _raw_section_bytes(self, raw: tuple[int, ...], label: str) -> bytes:
        offset, size = raw[4], raw[5]
        self._checked_range(offset, size, label)
        return self.data[offset : offset + size]

    def section_bytes(self, section: Section) -> bytes:
        if section.kind == _SHT_NOBITS:
            return b""
        return self.data[section.offset : section.offset + section.size]

    def section(self, name: str) -> Section | None:
        return next((section for section in self.sections if section.name == name), None)

    def location(self, address: int) -> Section | None:
        matches = [section for section in self.sections if section.contains(address)]
        if not matches:
            return None
        return min(matches, key=lambda section: (not section.executable, section.size))

    def _symbols_in(self, symbol_table: Section) -> tuple[ExistingSymbol, ...]:
        if not 0 <= symbol_table.link < len(self.sections):
            raise NativeError(f"{self.source}: {symbol_table.name} has an invalid link")
        string_table = self.sections[symbol_table.link]
        if string_table.kind != _SHT_STRTAB:
            raise NativeError(
                f"{self.source}: {symbol_table.name} does not link to a string table"
            )
        strings = self.section_bytes(string_table)
        entry_size = symbol_table.entry_size or _SYMBOL.size
        if entry_size != _SYMBOL.size or symbol_table.size % entry_size:
            raise NativeError(f"{self.source}: malformed {symbol_table.name}")
        found: set[ExistingSymbol] = set()
        data = self.section_bytes(symbol_table)
        for offset in range(0, len(data), entry_size):
            name_offset, info, _other, section_index, value, size = _SYMBOL.unpack_from(
                data, offset
            )
            if info & 0xF not in {_STT_FUNC, _STT_GNU_IFUNC}:
                continue
            if section_index == _SHN_UNDEF or not 0 <= section_index < len(self.sections):
                continue
            name = _string(strings, name_offset, f"{symbol_table.name} symbol")
            if value and name and self.sections[section_index].executable:
                found.add(ExistingSymbol(value, size, name, section_index))
        return tuple(sorted(found, key=lambda item: (item.address, item.name, item.size)))

    def existing_symbols(self) -> tuple[ExistingSymbol, ...]:
        found: set[ExistingSymbol] = set()
        for symbol_table in self.sections:
            if symbol_table.kind in {_SHT_SYMTAB, _SHT_DYNSYM}:
                found.update(self._symbols_in(symbol_table))
        return tuple(sorted(found, key=lambda item: (item.address, item.name, item.size)))

    @staticmethod
    def _leb128(data: bytes, offset: int, *, signed: bool) -> tuple[int, int]:
        value = 0
        shift = 0
        while offset < len(data) and shift < 70:
            byte = data[offset]
            offset += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                if signed and byte & 0x40:
                    value -= 1 << shift
                return value, offset
        raise NativeError("malformed LEB128 value in .eh_frame_hdr")

    def _encoded_pointer(
        self,
        section: Section,
        data: bytes,
        offset: int,
        encoding: int,
    ) -> tuple[int, int]:
        if encoding == _DW_EH_PE_OMIT:
            raise NativeError("attempted to decode an omitted unwind pointer")
        if encoding & _DW_EH_PE_INDIRECT:
            raise NativeError("indirect .eh_frame_hdr encodings are unsupported")
        start = offset
        form = encoding & _DW_EH_PE_FORMAT
        if form == 0:
            width, signed = 8, False
        elif form in {2, 3, 4, 10, 11, 12}:
            width = {2: 2, 3: 4, 4: 8, 10: 2, 11: 4, 12: 8}[form]
            signed = form >= 10
        elif form in {1, 9}:
            raw, offset = self._leb128(data, offset, signed=form == 9)
            width = 0
            signed = form == 9
        else:
            raise NativeError(f"unsupported .eh_frame_hdr encoding 0x{encoding:02x}")
        if width:
            if offset + width > len(data):
                raise NativeError("truncated encoded pointer in .eh_frame_hdr")
            raw = int.from_bytes(data[offset : offset + width], "little", signed=signed)
            offset += width
        application = encoding & _DW_EH_PE_APPLICATION
        if application == 0:
            value = raw
        elif application == _DW_EH_PE_PCREL:
            value = section.address + start + raw
        elif application == _DW_EH_PE_DATAREL:
            value = section.address + raw
        else:
            raise NativeError(
                f"unsupported relative .eh_frame_hdr encoding 0x{encoding:02x}"
            )
        return value, offset

    def fde_starts(self) -> tuple[int, ...]:
        header = self.section(".eh_frame_hdr")
        if header is None or header.size == 0:
            return ()
        data = self.section_bytes(header)
        if len(data) < 4 or data[0] != 1:
            raise NativeError(f"{self.source}: unsupported .eh_frame_hdr version")
        frame_encoding, count_encoding, table_encoding = data[1:4]
        offset = 4
        if frame_encoding != _DW_EH_PE_OMIT:
            _frame, offset = self._encoded_pointer(
                header, data, offset, frame_encoding
            )
        count, offset = self._encoded_pointer(header, data, offset, count_encoding)
        if count < 0:
            raise NativeError(f"{self.source}: negative .eh_frame_hdr entry count")
        if table_encoding == _DW_EH_PE_OMIT:
            return ()
        starts: list[int] = []
        for _index in range(count):
            begin, offset = self._encoded_pointer(header, data, offset, table_encoding)
            _fde, offset = self._encoded_pointer(header, data, offset, table_encoding)
            starts.append(begin)
        return tuple(sorted(set(starts)))

    def special_entries(self) -> tuple[tuple[int, str], ...]:
        found: set[tuple[int, str]] = set()
        for name in (".init", ".fini"):
            section = self.section(name)
            if section is not None and section.executable and section.size:
                found.add((section.address, f"section:{name}"))
        for section in self.sections:
            if section.kind != _SHT_DYNAMIC:
                continue
            data = self.section_bytes(section)
            entry_size = section.entry_size or _DYNAMIC.size
            if entry_size != _DYNAMIC.size or len(data) % entry_size:
                raise NativeError(f"{self.source}: malformed dynamic section")
            for offset in range(0, len(data), entry_size):
                tag, value = _DYNAMIC.unpack_from(data, offset)
                if tag == _DT_NULL:
                    break
                if tag == _DT_INIT and value:
                    found.add((value, "dynamic:init"))
                elif tag == _DT_FINI and value:
                    found.add((value, "dynamic:fini"))
        return tuple(sorted(found))

    def function_pointers(self) -> tuple[tuple[int, int, str], ...]:
        found: set[tuple[int, int, str]] = set()
        for section in self.sections:
            if section.kind not in {_SHT_INIT_ARRAY, _SHT_FINI_ARRAY} and section.name not in {
                ".init_array",
                ".fini_array",
            }:
                continue
            data = self.section_bytes(section)
            entry_size = section.entry_size or 8
            if entry_size != 8 or len(data) % entry_size:
                raise NativeError(f"{self.source}: malformed {section.name}")
            kind = "init_array" if "init" in section.name else "fini_array"
            for offset in range(0, len(data), entry_size):
                target = struct.unpack_from("<Q", data, offset)[0]
                if target not in {0, 0xFFFFFFFFFFFFFFFF}:
                    found.add((section.address + offset, target, kind))
        return tuple(sorted(found))

    def _require_x86_64(self, what: str) -> None:
        if self.machine != EM_X86_64:
            raise NativeError(
                f"{self.source}: {what} reads x86-64 ELF; this image's machine is {self.machine}"
            )

    def rel32_transfers(self) -> tuple[tuple[int, int, str], ...]:
        """Expose possible x86 E8/E9 transfers without promoting their targets."""
        self._require_x86_64("rel32 transfer evidence")
        found: set[tuple[int, int, str]] = set()
        executable = tuple(section for section in self.sections if section.executable)
        for section in executable:
            data = self.section_bytes(section)
            for offset in range(max(0, len(data) - 4)):
                opcode = data[offset]
                if opcode not in {0xE8, 0xE9}:
                    continue
                displacement = struct.unpack_from("<i", data, offset + 1)[0]
                instruction = section.address + offset
                target = instruction + 5 + displacement
                if any(candidate.contains(target) for candidate in executable):
                    found.add(
                        (instruction, target, "call" if opcode == 0xE8 else "jump")
                    )
        return tuple(sorted(found))

    def evidence(self) -> tuple[BinaryFact, ...]:
        self._require_x86_64("binary evidence")
        facts: list[BinaryFact] = []

        def add(relation: str, *values: Value, detail: str) -> None:
            facts.append(BinaryFact(relation, tuple(values), detail))

        digest = hashlib.sha256(self.data).hexdigest()
        add(
            "binary_image",
            digest,
            "elf64-x86-64",
            self.elf_type,
            detail=f"ELF image {self.source}",
        )
        for section in self.sections:
            add(
                "binary_section",
                section.index,
                section.name,
                section.address,
                section.size,
                section.executable,
                detail=f"ELF section header {section.index} ({section.name or '<null>'})",
            )

        candidates: set[int] = set()
        if self.entry_point:
            candidates.add(self.entry_point)
            add(
                "binary_entry_point",
                self.entry_point,
                detail="ELF header entry point",
            )
        for index, address in enumerate(self.fde_starts()):
            candidates.add(address)
            add(
                "binary_fde",
                address,
                detail=f".eh_frame_hdr table entry {index}",
            )
        for symbol in self.existing_symbols():
            candidates.add(symbol.address)
            add(
                "binary_existing_symbol",
                symbol.address,
                symbol.size,
                symbol.name,
                detail=f"defined ELF function symbol in section {symbol.section_index}",
            )
        for address, kind in self.special_entries():
            candidates.add(address)
            add("binary_special_entry", address, kind, detail=f"ELF {kind}")
        for source, target, kind in self.function_pointers():
            candidates.add(target)
            add(
                "binary_function_pointer",
                source,
                target,
                kind,
                detail=f"pointer in {kind} at 0x{source:x}",
            )
        for instruction, target, kind in self.rel32_transfers():
            candidates.add(instruction)
            candidates.add(target)
            add(
                "binary_rel32_transfer",
                instruction,
                target,
                kind,
                detail=f"possible x86 {kind} rel32 at 0x{instruction:x}",
            )

        for address in sorted(candidates):
            section = self.location(address)
            if section is None:
                continue
            add(
                "binary_location",
                address,
                section.index,
                section.name,
                address - section.address,
                detail=f"0x{address:x} is in ELF section {section.name}",
            )
            # The name an unnamed entry falls back to.  It is spelled here, with
            # the rest of the ELF evidence, because it is a name the image
            # implies rather than one a rule computes — and because the rules
            # that override it (symbol_rename, symbol_reject) match the spelled
            # name, so the spelling has to exist before they can name it.
            add(
                "binary_default_name",
                address,
                f"FUN_{address:x}",
                detail=f"default name for the entry at 0x{address:x}",
            )
            if address % 16 == 0:
                add(
                    "binary_alignment",
                    address,
                    16,
                    detail=f"0x{address:x} is 16-byte aligned",
                )
        return tuple(facts)

    def write_with_symbols(
        self, symbols: Iterable[RecoveredSymbol], output: str | Path
    ) -> Path:
        rows = tuple(sorted(symbols, key=lambda symbol: (symbol.address, symbol.name)))
        if not rows:
            raise NativeError("the rules recovered no symbols to inject")
        for symbol in rows:
            if not symbol.name or "\0" in symbol.name:
                raise NativeError(f"invalid recovered symbol name {symbol.name!r}")
            if not 0 <= symbol.section_index < len(self.sections):
                raise NativeError(
                    f"symbol {symbol.name!r} has invalid section {symbol.section_index}"
                )
            section = self.sections[symbol.section_index]
            if not section.contains(symbol.address) or not section.executable:
                raise NativeError(
                    f"symbol {symbol.name!r} is outside executable section {section.name}"
                )

        symtabs = [section for section in self.sections if section.kind == _SHT_SYMTAB]
        if len(symtabs) > 1:
            raise NativeError(f"{self.source}: multiple static symbol tables are unsupported")
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if symtabs:
            data = self._augment_symbol_table(symtabs[0], rows)
        else:
            data = self._add_symbol_table(rows)
        output_path.write_bytes(data)
        output_path.chmod(self.source.stat().st_mode & 0o777)
        return output_path

    def _symbol_bytes(
        self,
        rows: Iterable[RecoveredSymbol],
        strings: bytearray,
        *,
        binding: int,
    ) -> bytes:
        result = bytearray()
        for symbol in rows:
            encoded = symbol.name.encode("utf-8")
            name_offset = len(strings)
            strings.extend(encoded + b"\0")
            result.extend(
                _SYMBOL.pack(
                    name_offset,
                    (binding << 4) | _STT_FUNC,
                    0,
                    symbol.section_index,
                    symbol.address,
                    symbol.size,
                )
            )
        return bytes(result)

    def _augment_symbol_table(
        self, symtab: Section, rows: tuple[RecoveredSymbol, ...]
    ) -> bytes:
        if not 0 <= symtab.link < len(self.sections):
            raise NativeError(f"{self.source}: .symtab has an invalid string-table link")
        strtab = self.sections[symtab.link]
        if strtab.kind != _SHT_STRTAB:
            raise NativeError(f"{self.source}: .symtab does not link to a string table")
        existing = {(symbol.address, symbol.name) for symbol in self._symbols_in(symtab)}
        missing = tuple(
            symbol for symbol in rows if (symbol.address, symbol.name) not in existing
        )
        if not missing:
            return self.data
        strings = bytearray(self.section_bytes(strtab))
        appended = self._symbol_bytes(missing, strings, binding=1)
        if (symtab.entry_size or _SYMBOL.size) != _SYMBOL.size:
            raise NativeError(f"{self.source}: malformed .symtab entry size")
        symbols = self.section_bytes(symtab) + appended

        data = bytearray(self.data)
        string_offset = len(data)
        data.extend(strings)
        symbol_offset = _align(len(data), 8)
        data.extend(b"\0" * (symbol_offset - len(data)))
        data.extend(symbols)
        updated = {
            strtab.index: replace(strtab, offset=string_offset, size=len(strings)),
            symtab.index: replace(symtab, offset=symbol_offset, size=len(symbols)),
        }
        for index, section in updated.items():
            position = self.section_header_offset + index * _SECTION_HEADER.size
            data[position : position + _SECTION_HEADER.size] = section.packed()
        return bytes(data)

    def _add_symbol_table(self, rows: tuple[RecoveredSymbol, ...]) -> bytes:
        if self.section_count + 2 >= 0xFF00:
            raise NativeError(f"{self.source}: too many sections to add a symbol table")
        old_shstr = self.sections[self.section_name_index]
        shstr = bytearray(self.section_bytes(old_shstr))
        strtab_name = len(shstr)
        shstr.extend(b".strtab\0")
        symtab_name = len(shstr)
        shstr.extend(b".symtab\0")

        strings = bytearray(b"\0")
        symbols = b"\0" * _SYMBOL.size + self._symbol_bytes(rows, strings, binding=0)
        data = bytearray(self.data)
        string_offset = len(data)
        data.extend(strings)
        symbol_offset = _align(len(data), 8)
        data.extend(b"\0" * (symbol_offset - len(data)))
        data.extend(symbols)
        shstr_offset = len(data)
        data.extend(shstr)
        section_offset = _align(len(data), 8)
        data.extend(b"\0" * (section_offset - len(data)))

        strtab_index = self.section_count
        symtab_index = self.section_count + 1
        sections = list(self.sections)
        sections[self.section_name_index] = replace(
            old_shstr, offset=shstr_offset, size=len(shstr)
        )
        sections.append(
            Section(
                strtab_index,
                strtab_name,
                ".strtab",
                _SHT_STRTAB,
                0,
                0,
                string_offset,
                len(strings),
                0,
                0,
                1,
                0,
            )
        )
        sections.append(
            Section(
                symtab_index,
                symtab_name,
                ".symtab",
                _SHT_SYMTAB,
                0,
                0,
                symbol_offset,
                len(symbols),
                strtab_index,
                len(rows) + 1,
                8,
                _SYMBOL.size,
            )
        )
        for section in sections:
            data.extend(section.packed())
        struct.pack_into("<Q", data, 40, section_offset)
        struct.pack_into("<H", data, 60, len(sections))
        return bytes(data)


__all__ = [
    "BinaryFact",
    "ELFImage",
    "NativeError",
    "RecoveredSymbol",
    "bootstrap_symbols",
    "is_elf",
]
