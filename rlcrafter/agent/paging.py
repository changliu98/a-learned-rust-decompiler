"""Lossless text pages, including a continuation inside an oversized line."""
from __future__ import annotations

import json

from .errors import LLMError

LINE_ENDS = '\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029'


def chunk_window(chunks, start, count, identifier, key, budget, *, total_lines,
                 initial_line=1, initial_char=0, start_char=None):
    """Read an indexed stream of bounded chunks; chunks never split CRLF.

    Unlike splitlines on the complete section, this also bounds memory for a
    single enormous line. Cursors have the same Unicode semantics as line_window.
    """
    first = 1 if start is None else start
    offset = 0 if start_char is None else start_char
    if type(first) is not int or first < 1:
        raise LLMError('start must be a line number, 1 or more')
    if type(offset) is not int or offset < 0:
        raise LLMError('start_char must be a character offset, 0 or more')
    if count is not None and (type(count) is not int or count < 1):
        raise LLMError('count must be a number of lines, 1 or more')
    if type(budget) is not int or budget < 1:
        raise ValueError('page budget must be positive')
    if offset and first > total_lines:
        raise LLMError('start_char must be within the selected line; use the returned continuation cursor')
    last_allowed = total_lines if count is None else min(total_lines, first + count - 1)
    row, column, used, last = initial_line, initial_char, 0, first - 1
    selected, reached = [], False
    for chunk in chunks:
        for segment in chunk.splitlines(keepends=True):
            end = segment[-1] in LINE_ENDS
            if row < first:
                column += len(segment)
                if end:
                    row, column = row + 1, 0
                continue
            if row > last_allowed or used >= budget:
                break
            skip = max(0, offset - column) if row == first else 0
            if skip >= len(segment):
                column += len(segment)
                if end:
                    raise LLMError('start_char must be within the selected line; use the returned continuation cursor')
                continue
            reached = True
            piece = segment[skip:skip + budget - used]
            selected.append(piece)
            used += len(piece)
            last = row
            column += skip + len(piece)
            if skip + len(piece) == len(segment) and end:
                row, column = row + 1, 0
            if used >= budget:
                break
        if row > last_allowed or used >= budget:
            break
    if offset and not reached:
        raise LLMError('start_char must be within the selected line; use the returned continuation cursor')
    if first > total_lines:
        row, column = first, 0
    window = dict(total_lines=total_lines, from_line=first, from_char=offset, to_line=last,
                  text=''.join(selected))
    # An unterminated final line ends at EOF, not at a synthetic newline.
    more = row <= total_lines and (used >= budget or row > last_allowed)
    if more:
        window.update(next_start=row, next_start_char=column,
                      continue_with='read_observation(' + ', '.join((
                          f'id={json.dumps(identifier)}', f'section={json.dumps(key)}',
                          f'start={row}', f'start_char={column}')) + ')')
    return window


def line_window(text: str, start: object, count: object, identifier: str, key: str,
                budget: int, *, start_char: object = None) -> dict[str, object]:
    """Bound characters even with count=; preserve every original text byte.

    The cursor is a one-based line and a zero-based Unicode character within
    that line (including its terminator). Concatenating successive text pages
    reconstructs the section exactly, without inserted pagination newlines.
    """
    first = 1 if start is None else start
    offset = 0 if start_char is None else start_char
    if type(first) is not int or first < 1:
        raise LLMError('start must be a line number, 1 or more')
    if type(offset) is not int or offset < 0:
        raise LLMError('start_char must be a character offset, 0 or more')
    if count is not None and (type(count) is not int or count < 1):
        raise LLMError('count must be a number of lines, 1 or more')
    if type(budget) is not int or budget < 1:
        raise ValueError('page budget must be positive')
    lines = text.splitlines(keepends=True)
    if offset and (first > len(lines) or offset >= len(lines[first - 1])):
        raise LLMError('start_char must be within the selected line; use the returned continuation cursor')
    end = len(lines) if count is None else min(len(lines), first - 1 + count)
    row, column, used = first - 1, offset, 0
    chunks: list[str] = []
    last = first - 1
    while row < end and used < budget:
        chunk = lines[row][column:column + budget - used]
        chunks.append(chunk)
        used += len(chunk)
        column += len(chunk)
        last = row + 1
        if column == len(lines[row]):
            row, column = row + 1, 0
    window: dict[str, object] = dict(total_lines=len(lines), from_line=first,
                                    from_char=offset, to_line=last, text=''.join(chunks))
    if row < len(lines):
        window.update(next_start=row + 1, next_start_char=column,
                      continue_with='read_observation(' + ', '.join((
                          f'id={json.dumps(identifier)}', f'section={json.dumps(key)}',
                          f'start={row + 1}', f'start_char={column}')) + ')')
    return window
