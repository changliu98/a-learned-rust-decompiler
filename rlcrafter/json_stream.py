"""Sequential reads of framework JSON without materializing unwanted values.

Used for compatibility with historical artifacts. New artifacts have their own
small indexes. In particular, a JSON string can be copied in bounded chunks
even when it is a multi-gigabyte observation section.
"""
from __future__ import annotations

import json
import re

_SPECIAL = re.compile(r'["\\\x00-\x1f]')
_SPACE = re.compile(r'\s*')
CHUNK = 64 * 1024


class Reader:
    def __init__(self, stream):
        self.stream, self.buffer, self.position = stream, '', 0

    def peek(self, size=1):
        while len(self.buffer) - self.position < size:
            tail = self.stream.read(CHUNK)
            self.buffer = self.buffer[self.position:] + tail
            self.position = 0
            if not tail:
                break
        return self.buffer[self.position:self.position + size]

    def take(self, size=1):
        value = self.peek(size)
        if len(value) != size:
            raise ValueError('unexpected end of JSON artifact')
        self.position += size
        return value

    def space(self):
        while self.peek():
            self.position = _SPACE.match(self.buffer, self.position).end()
            if self.position < len(self.buffer):
                break

    def expect(self, token):
        self.space()
        if self.take(len(token)) != token:
            raise ValueError(f'expected {token!r} in JSON artifact')

    def string_chunks(self):
        self.expect('"')
        while self.peek():
            match = _SPECIAL.search(self.buffer, self.position)
            end = match.start() if match else len(self.buffer)
            if end > self.position:
                value = self.buffer[self.position:end]
                self.position = end
                yield value
            if match is None:
                continue
            token = self.take()
            if token == '"':
                return
            if token != '\\':
                raise ValueError('unescaped control character in JSON artifact')
            escape = self.take()
            if escape == 'u':
                value = json.loads('"\\u' + self.take(4) + '"')
                # json.loads joins a UTF-16 surrogate pair, including one split
                # across input chunks. Preserve unpaired surrogates as it does.
                if 0xD800 <= ord(value) <= 0xDBFF and self.peek(2) == '\\u':
                    following = self.peek(6)
                    if len(following) == 6:
                        low = json.loads('"' + following + '"')
                        if 0xDC00 <= ord(low) <= 0xDFFF:
                            self.take(6)
                            value = chr(0x10000 + ((ord(value) - 0xD800) << 10) + ord(low) - 0xDC00)
                yield value
            else:
                yield json.loads('"\\' + escape + '"')
        raise ValueError('unterminated string in JSON artifact')

    def object(self):
        self.expect('{')
        self.space()
        if self.peek() == '}':
            self.take()
            return
        while True:
            key = ''.join(self.string_chunks())
            self.expect(':')
            yield key  # caller consumes exactly this value before advancing
            self.space()
            if self.peek() == '}':
                self.take()
                return
            self.expect(',')

    def array(self):
        self.expect('[')
        self.space()
        if self.peek() == ']':
            self.take()
            return
        while True:
            yield None  # caller consumes exactly one element
            self.space()
            if self.peek() == ']':
                self.take()
                return
            self.expect(',')

    def value(self, *, discard=False):
        self.space()
        token = self.peek()
        if token == '"':
            chunks = self.string_chunks()
            if not discard:
                return ''.join(chunks)
            for _ in chunks:
                pass
        elif token == '{':
            result = {} if not discard else None
            for key in self.object():
                value = self.value(discard=discard)
                if not discard:
                    result[key] = value
            return result
        elif token == '[':
            result = [] if not discard else None
            for _ in self.array():
                value = self.value(discard=discard)
                if not discard:
                    result.append(value)
            return result
        else:
            literal = []
            while self.peek() and self.peek() not in ' \r\n\t,]}':
                literal.append(self.take())
            value = json.loads(''.join(literal))
            return None if discard else value
