"""A reader-clause ELF containing only the input function's executable bytes.

Preserve file offsets, addresses, readable data and section indices. Erase
other code even from raw file reads, and crop executable section headers so
normal section iteration sees only this function. This is evidence for a
reader, never an executable used by an oracle.
"""
from __future__ import annotations

import struct

_HEADER = struct.Struct('<16sHHIQQQIHHHHHH')
_SECTION = struct.Struct('<IIQQQQIIQQ')


def function_image(data: bytes, entry: int, ranges: tuple[tuple[int, int], ...]) -> bytes:
    header = list(_HEADER.unpack_from(data))
    if header[0][:6] != b'\x7fELF\x02\x01' or header[2] != 62:
        raise ValueError('function reader requires a little-endian x86-64 ELF')
    if not ranges or not any(start <= entry < start + length for start, length in ranges):
        raise ValueError('function reader ranges do not contain its entry')
    result = bytearray(data)
    shoff, shentsize, shnum = header[6], header[11], header[12]
    covered = 0
    for index in range(shnum):
        position = shoff + index * shentsize
        section = list(_SECTION.unpack_from(data, position))
        _name, kind, flags, address, offset, size, *_rest = section
        if not flags & 4 or not size or kind == 8:
            continue
        # All executable sections are erased, including any non-allocated ones.
        result[offset:offset + size] = bytes(size)
        kept = []
        for start, length in ranges:
            low, high = max(start, address), min(start + length, address + size)
            if low < high and flags & 2:
                first, last = offset + low - address, offset + high - address
                result[first:last] = data[first:last]
                kept.append((low, high))
                covered += high - low
        if kept:
            low, high = min(x[0] for x in kept), max(x[1] for x in kept)
            section[3:6] = [low, offset + low - address, high - low]
        else:
            section[5] = 0
        _SECTION.pack_into(result, position, *section)
    if covered != sum(length for _start, length in ranges):
        raise ValueError('function reader ranges must be complete, disjoint executable bytes')
    header[4] = entry
    _HEADER.pack_into(result, 0, *header)
    return bytes(result)
