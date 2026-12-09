"""Read selected entry definitions with the image's pyelftools interpreter.

This is preparation/reference evidence only. Nothing here publishes reader
facts or supplies information to a learned rule application.
"""
from collections import defaultdict
import json
from pathlib import Path
import sys


def attribute(die, name, seen=None):
    seen = set() if seen is None else seen
    if die.offset in seen:
        return None
    seen.add(die.offset)
    if name in die.attributes:
        return die, die.attributes[name].value
    for key in ('DW_AT_abstract_origin', 'DW_AT_specification'):
        if key in die.attributes:
            found = attribute(die.get_DIE_from_attribute(key), name, seen)
            if found is not None:
                return found
    return None


def decode(value):
    return value.decode(errors='replace') if isinstance(value, bytes) else str(value)


def index(path, addresses):
    from elftools.elf.elffile import ELFFile
    wanted = set(addresses)
    sites, symbols = defaultdict(list), {}
    with Path(path).open('rb') as stream:
        elf = ELFFile(stream)
        for section in elf.iter_sections():
            if section.header.sh_type == 'SHT_SYMTAB':
                for symbol in section.iter_symbols():
                    if symbol.entry.st_value in wanted:
                        symbols[symbol.name] = symbol.entry.st_value
        dwarf = elf.get_dwarf_info()
        for cu in dwarf.iter_CUs():
            for die in cu.iter_DIEs():
                if die.tag != 'DW_TAG_subprogram':
                    continue
                low = attribute(die, 'DW_AT_low_pc')
                if low is None or low[1] not in wanted:
                    continue
                line = attribute(die, 'DW_AT_decl_line')
                file = attribute(die, 'DW_AT_decl_file')
                if line is None or file is None:
                    continue
                program = dwarf.line_program_for_CU(file[0].cu)
                if program is None:
                    continue
                version = program.header.version
                offset = 1 if version < 5 else 0
                number = file[1] - offset
                if not 0 <= number < len(program.header.file_entry):
                    continue
                entry = program.header.file_entry[number]
                directory = (decode(program.header.include_directory[entry.dir_index-offset])
                             if entry.dir_index > 0 or version >= 5 else '')
                linkage = attribute(die, 'DW_AT_linkage_name')
                sites[low[1]].append(dict(file=str(Path(directory) / decode(entry.name)),
                    line=line[1], linkage=decode(linkage[1]) if linkage else None, die=die.offset))
    return dict(sites=sites, symbols=symbols)


if __name__ == '__main__':
    print(json.dumps(index(sys.argv[1], json.load(sys.stdin))))
