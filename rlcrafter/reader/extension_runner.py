"""The sandbox side of a reader clause: run once per (clause, binary), alone.

Started by ``rlcrafter/reader/extension.py`` as ``python -I -S extension_runner.py``
inside a sibling container, bubblewrap sandbox, or the training container's
Landlock file boundary, with a clean environment, scratch working directory,
memory limit and deadline. It imports nothing of rlcrafter on purpose: the only inputs a
reader clause may have are the stripped binary's bytes and Capstone
("as long as it is from stripped binary", Chang 2026-10-07), so this file
carries its own ELF64 section reader and binds the repository nowhere.

The job arrives on stdin as JSON: ``binary`` (a path inside the sandbox),
``entry`` (the target's entry of a single-entry read, else null), ``entries`` (every entry the read was rooted at), ``machine`` (``x86-64``), ``source``
(the clause's Python), ``relations`` (name -> columns, as the clause
declared them), ``limits`` (``rows``, ``memory_mib``).  The clause's
``read(image, cs)`` runs with ``image`` an :class:`Image` and ``cs`` the
capstone module, emits rows through ``image.row(relation, *values)`` and the
result goes to stdout as JSON: ``{"rows": {relation: [[...], ...]},
"notes": [...]}``, or ``{"error": "..."}`` naming what went wrong.
"""
from __future__ import annotations

import json
import contextlib
import resource
import struct
import sys
import traceback

_SECTION_HEADER = struct.Struct("<IIQQQQIIQQ")
_ELF_HEADER = struct.Struct("<16sHHIQQQIHHHHHH")
SHF_WRITE, SHF_ALLOC, SHF_EXECINSTR = 0x1, 0x2, 0x4
SHT_NOBITS = 8


class Section:
    """One ELF section: its header fields and, for a file-backed one, its bytes."""

    __slots__ = ("index", "name", "kind", "flags", "address", "offset", "size", "link", "info",
                 "alignment", "entry_size", "_data")

    def __init__(self, index, name, kind, flags, address, offset, size, link, info, alignment, entry_size, data):
        self.index, self.name, self.kind, self.flags = index, name, kind, flags
        self.address, self.offset, self.size = address, offset, size
        self.link, self.info, self.alignment, self.entry_size = link, info, alignment, entry_size
        self._data = data

    @property
    def executable(self) -> bool:
        return bool(self.flags & SHF_EXECINSTR)

    @property
    def writable(self) -> bool:
        return bool(self.flags & SHF_WRITE)

    @property
    def allocated(self) -> bool:
        return bool(self.flags & SHF_ALLOC)

    @property
    def initialized(self) -> bool:
        return self.kind != SHT_NOBITS

    @property
    def data(self) -> bytes:
        """The section's file bytes (empty for a NOBITS section)."""
        return self._data

    def contains(self, address: int) -> bool:
        return self.size > 0 and self.address <= address < self.address + self.size

    def __repr__(self) -> str:
        return f"Section({self.name!r}, address={self.address:#x}, size={self.size}, flags={self.flags:#x})"


class Image:
    """The stripped binary as a reader clause sees it: sections, bytes, the entries, a decoder.

    ``entry``, exclusive ``end`` and ``ranges`` (address, size) describe the frozen
    target. ``entries`` contains its entry. These bounds describe coverage; they
    do not restrict which context bytes the loader may select from the image.

    ``sections`` are every section header with its name; ``read(address, size)``
    returns bytes at a virtual address from whichever section holds it;
    ``section(name)`` finds one by name; ``decode(address, size)`` disassembles
    bytes at a virtual address with the reader's own Capstone configuration
    (detail on, Intel syntax, skipdata) and returns the instructions;
    ``row(relation, *values)`` emits one row of a declared relation.
    """

    def __init__(self, data: bytes, path: str, entry, machine: str, relations: dict, *,
                 entries=(), end=None, ranges=()):
        self.path = path
        self.entry = entry
        self.entries = tuple(entries) if entries else ((entry,) if entry is not None else ())
        self.end = end
        self.ranges = tuple(tuple(span) for span in ranges)
        self.machine = machine
        self.size = len(data)
        self._data = data
        self._relations = relations
        self._rows = {name: [] for name in relations}
        self.notes: list[str] = []
        header = _ELF_HEADER.unpack_from(data, 0)
        (_ident, self.elf_type, self.elf_machine, _version, self.entry_point, _phoff, shoff,
         _flags, _ehsize, _phentsize, _phnum, shentsize, shnum, shstrndx) = header
        raw = [_SECTION_HEADER.unpack_from(data, shoff + i * shentsize) for i in range(shnum)]
        names = raw[shstrndx] if shstrndx < len(raw) else None
        name_table = data[names[4]:names[4] + names[5]] if names else b""
        self.sections: list[Section] = []
        for index, fields in enumerate(raw):
            name_offset, kind, flags, address, offset, size, link, info, alignment, entry_size = fields
            end = name_table.find(b"\0", name_offset)
            name = name_table[name_offset:end if end >= 0 else None].decode("latin-1")
            section_data = b"" if kind == SHT_NOBITS else data[offset:offset + size]
            self.sections.append(Section(index, name, kind, flags, address, offset, size, link, info,
                                         alignment, entry_size, section_data))
        self._decoder = None

    def section(self, name: str):
        return next((s for s in self.sections if s.name == name), None)

    def symbols(self):
        """Raw ELF64 dynamic symbols from this stripped input, not callee identities."""
        result = []
        for table in self.sections:
            if table.kind != 11:  # SHT_DYNSYM; never seek an unstripped twin.
                continue
            if not 0 <= table.link < len(self.sections):
                raise ValueError('dynamic symbol table has an invalid string-table link')
            strings = self.sections[table.link].data
            stride = table.entry_size
            if stride < 24 or len(table.data) % stride:
                raise ValueError('invalid ELF64 dynamic symbol table entry size')
            for index, offset in enumerate(range(0, len(table.data), stride)):
                name, info, other, section, value, size = struct.unpack_from('<IBBHQQ', table.data, offset)
                end = strings.find(b'\0', name)
                if end < 0:
                    raise ValueError('unterminated dynamic symbol name')
                result.append(dict(table=table.name, index=index, name=strings[name:end].decode('utf-8', 'replace'),
                                   value=value, size=size, binding=info >> 4, kind=info & 15,
                                   visibility=other & 3, section_index=section))
        return result

    def relocations(self):
        """Raw ELF64 REL/RELA entries, linked to symbols when present; no call inference."""
        symbols = {(row['table'], row['index']): row for row in self.symbols()}
        result = []
        for table in self.sections:
            if table.kind not in (4, 9):
                continue
            width = 24 if table.kind == 4 else 16
            if table.entry_size < width or len(table.data) % table.entry_size:
                raise ValueError('invalid ELF64 relocation table entry size')
            if not 0 <= table.link < len(self.sections):
                raise ValueError('relocation table has an invalid symbol-table link')
            names = self.sections[table.link].name
            for offset in range(0, len(table.data), table.entry_size):
                address, info = struct.unpack_from('<QQ', table.data, offset)
                addend = struct.unpack_from('<q', table.data, offset+16)[0] if width == 24 else None
                symbol = symbols.get((names, info >> 32))
                result.append(dict(table=table.name, offset=address, kind=info & 0xffffffff,
                                   symbol_table=names, symbol_index=info >> 32,
                                   symbol=symbol['name'] if symbol else None, addend=addend))
        return result

    def section_at(self, address: int):
        return next((s for s in self.sections if s.allocated and s.contains(address)), None)

    def read(self, address: int, size: int) -> bytes:
        """Bytes at a virtual address; empty when no section holds it."""
        section = self.section_at(address)
        if section is None or not section.initialized:
            return b""
        start = address - section.address
        return section.data[start:start + size]

    def decode(self, address: int, size: int):
        """Capstone instructions for the bytes at ``address``, the reader's configuration."""
        import capstone as cs
        if self._decoder is None:
            if self.machine != "x86-64":
                raise ValueError(f"no decoder for machine {self.machine!r}")
            decoder = cs.Cs(cs.CS_ARCH_X86, cs.CS_MODE_64)
            decoder.detail, decoder.skipdata = True, True
            decoder.syntax = cs.CS_OPT_SYNTAX_INTEL
            self._decoder = decoder
        return list(self._decoder.disasm(self.read(address, size), address))

    def row(self, relation: str, *values) -> None:
        """Emit one row; the relation must be one the clause declared, with that many cells."""
        columns = self._relations.get(relation)
        if columns is None:
            raise ValueError(f"row of undeclared relation {relation!r}; RELATIONS declares "
                             f"{', '.join(sorted(self._relations)) or 'nothing'}")
        if len(values) != len(columns):
            raise ValueError(f"{relation} takes {len(columns)} cells ({', '.join(columns)}), got {len(values)}")
        for value in values:
            if type(value) not in (int, str, bool) and value is not None:
                raise ValueError(f"{relation}: cell {value!r} is not an int, str, bool or None")
            if type(value) is int and not -(1 << 62) < value < (1 << 62):
                raise ValueError(f"{relation}: integer cell {value} is outside the engine's range")
        rows = self._rows[relation]
        rows.append(list(values))

    def note(self, text: str) -> None:
        """Retain the whole note, also streaming it in case the process is stopped."""
        text = str(text)
        self.notes.append(text)
        print(json.dumps({'reader_note': text}), file=sys.stderr, flush=True)


def main() -> int:
    job = json.load(sys.stdin)
    memory = int(job.get("limits", {}).get("memory_mib", 2048)) << 20
    try:
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    except (ValueError, OSError):
        pass
    image = None
    result = {}
    try:
        with open(job["binary"], "rb") as stream:
            data = stream.read()
        image = Image(data, job["binary"], job.get("entry"), job.get("machine", "x86-64"),
                      {k: tuple(v) for k, v in job["relations"].items()}, entries=job.get("entries") or (),
                      end=job.get("end"), ranges=job.get("ranges") or ())
        import capstone
        namespace: dict = {"__name__": "reader_clause", "__builtins__": __builtins__}
        # stdout is the wire protocol. Diagnostic prints go to the captured
        # stderr pipe, so timeout/kill reports retain everything already written.
        with contextlib.redirect_stdout(sys.stderr):
            exec(compile(job["source"], "<reader clause>", "exec"), namespace)
            read = namespace.get("read")
            if not callable(read):
                raise ValueError("the clause defines no 'def read(image, cs)'")
            read(image, capstone)
        result['rows'] = image._rows
    except MemoryError:
        result.update(error='the clause ran out of memory (reader.extension_memory_mib)',
                      traceback=traceback.format_exc())
    except BaseException as error:
        result.update(error=f'{type(error).__name__}: {error}', traceback=traceback.format_exc())
    result['notes'] = image.notes if image is not None else []
    json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
