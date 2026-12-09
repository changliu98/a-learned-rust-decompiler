"""Immutable observations with compressed, seekable section text.

New observations use one SQLite file. Historical JSON.gz files stay intact;
their first read creates a derived index by streaming, never json.load. Each
compressed chunk has Unicode line/column coordinates, including giant lines.
"""
from __future__ import annotations

from contextlib import closing
import fcntl
import gzip
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
import zlib

from ..json_stream import CHUNK, Reader
from .paging import LINE_ENDS, chunk_window


def _chunks(pieces):
    parts, size = [], 0
    for piece in pieces:
        while piece:
            take = min(CHUNK - size, len(piece))
            parts.append(piece[:take])
            size += take
            piece = piece[take:]
            if size == CHUNK:
                text = ''.join(parts)
                # Python splitlines treats CRLF as one terminator.
                tail = '\r' if text.endswith('\r') else ''
                yield text[:-1] if tail else text
                parts, size = [tail], len(tail)
    if size:
        yield ''.join(parts)


def _schema(db):
    db.executescript('''
        CREATE TABLE metadata (value TEXT NOT NULL);
        CREATE TABLE sections (number INTEGER PRIMARY KEY, key TEXT NOT NULL,
            title TEXT NOT NULL, characters INTEGER NOT NULL, lines INTEGER NOT NULL);
        CREATE TABLE chunks (section INTEGER NOT NULL, part INTEGER NOT NULL,
            line INTEGER NOT NULL, column INTEGER NOT NULL, text BLOB NOT NULL,
            PRIMARY KEY (section, part));
        CREATE INDEX cursor ON chunks(section, line, column);
    ''')


def _section(db, number, pieces):
    line, column, characters = 1, 0, 0
    for part, text in enumerate(_chunks(pieces)):
        db.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
                   (number, part, line, column, zlib.compress(text.encode('utf-8', errors='surrogatepass'))))
        characters += len(text)
        for segment in text.splitlines(keepends=True):
            if segment[-1] in LINE_ENDS:
                line, column = line + 1, 0
            else:
                column += len(segment)
    return characters, line - 1 + bool(column), column


class ObservationStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory).resolve()
        self._lock = threading.Lock()
        self._next = None

    def _numbers(self):
        return {int(match.group(1)) for pattern in ('obs-*.json.gz', 'obs-*.sqlite')
                for path in self.directory.glob(pattern)
                if (match := re.fullmatch(r'obs-(\d+)\.(?:json\.gz|sqlite)', path.name))}

    def _number(self):
        if self._next is None:
            self._next = max(self._numbers(), default=0) + 1
        number = self._next
        self._next += 1
        return number

    def latest(self, count):
        return [f'obs-{number}' for number in sorted(self._numbers(), reverse=True)[:count]]

    def save(self, observation, *, meta=None):
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            identifier = f'obs-{self._number()}'
            path = self.directory / f'{identifier}.sqlite'
            temporary = self.directory / f'.{identifier}-{uuid.uuid4().hex}.tmp'
            try:
                with closing(sqlite3.connect(temporary)) as db, db:
                    _schema(db)
                    db.execute('INSERT INTO metadata VALUES (?)', (json.dumps(dict(
                        meta or {}, id=identifier, kind=observation.kind, at=time.time())),))
                    for number, section in enumerate(observation.sections):
                        pieces = (section.text[start:start + CHUNK]
                                  for start in range(0, len(section.text), CHUNK))
                        characters, lines, _ = _section(db, number, pieces)
                        db.execute('INSERT INTO sections VALUES (?,?,?,?,?)',
                                   (number, section.key, section.title, characters, lines))
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        observation.identifier = identifier
        return identifier

    def _path(self, identifier):
        if not re.fullmatch(r'obs-\d+', str(identifier)):
            return None
        path = self.directory / f'{identifier}.sqlite'
        if path.is_file():
            return path
        old = self.directory / f'{identifier}.json.gz'
        if not old.is_file():
            return None
        # The immutable original is also a cross-process conversion lock. No
        # second reader decodes it while the first publishes the derived index.
        with old.open('rb') as source:
            fcntl.flock(source, fcntl.LOCK_EX)
            if path.is_file():
                return path
            temporary = self.directory / f'.{identifier}-{uuid.uuid4().hex}.tmp'
            try:
                with closing(sqlite3.connect(temporary)) as db, db:
                    _schema(db)
                    meta = {}
                    with gzip.open(source, 'rt', encoding='utf-8') as stream:
                        reader = Reader(stream)
                        for key in reader.object():
                            if key != 'sections':
                                meta[key] = reader.value()
                                continue
                            for number, _ in enumerate(reader.array()):
                                item, characters, lines = {}, 0, 0
                                for field in reader.object():
                                    if field == 'text':
                                        characters, lines, _ = _section(db, number, reader.string_chunks())
                                    else:
                                        item[field] = reader.value()
                                db.execute('INSERT INTO sections VALUES (?,?,?,?,?)',
                                           (number, item['key'], item.get('title', ''), characters, lines))
                    if meta.get('id') != identifier:
                        raise ValueError('observation index names a different observation')
                    db.execute('INSERT INTO metadata VALUES (?)', (json.dumps(meta),))
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    def metadata(self, identifier):
        path = self._path(identifier)
        if path is None:
            return None
        with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
            record = json.loads(db.execute('SELECT value FROM metadata').fetchone()[0])
            record['sections'] = [dict(key=key, title=title, characters=characters, lines=lines)
                for key, title, characters, lines in db.execute(
                    'SELECT key,title,characters,lines FROM sections ORDER BY number')]
        return record

    def page(self, identifier, key, *, start=None, count=None, start_char=None, budget):
        path = self._path(identifier)
        if path is None:
            raise ValueError(f'no stored observation {identifier!r}')
        first, column = (1 if start is None else start), (0 if start_char is None else start_char)
        # Validate before passing user-supplied cursor objects to SQLite.
        chunk_window((), start, count, identifier, key, budget,
                     total_lines=0, start_char=0 if type(column) is int and column >= 0 else column)
        with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
            section = db.execute('SELECT number,lines,characters FROM sections WHERE key=? ORDER BY number LIMIT 1',
                                 (key,)).fetchone()
            if section is None:
                raise ValueError(f'observation {identifier!r} has no section {key!r}')
            number, lines, characters = section
            initial = db.execute('SELECT part,line,column FROM chunks WHERE section=? AND (line,column)<=(?,?) '
                                 'ORDER BY line DESC,column DESC LIMIT 1', (number, first, column)).fetchone()
            part, initial_line, initial_char = initial or (0, 1, 0)
            cursor = db.execute('SELECT text FROM chunks WHERE section=? AND part>=? ORDER BY part', (number, part))
            chunks = (zlib.decompress(blob).decode('utf-8', errors='surrogatepass') for (blob,) in cursor)
            page = chunk_window(chunks, start, count, identifier, key, budget, total_lines=lines,
                                initial_line=initial_line, initial_char=initial_char, start_char=start_char)
            # A budget ending exactly at an unterminated EOF has no continuation.
            if page.get('next_start') == lines:
                end = db.execute('SELECT line,column,text FROM chunks WHERE section=? ORDER BY part DESC LIMIT 1',
                                 (number,)).fetchone()
                if end:
                    segments = zlib.decompress(end[2]).decode('utf-8', errors='surrogatepass').splitlines(keepends=True)
                    final_column = (end[1] if len(segments) == 1 else 0) + len(segments[-1])
                    if page['next_start_char'] == final_column:
                        for name in ('next_start', 'next_start_char', 'continue_with'):
                            page.pop(name, None)
            return page

    def load(self, identifier):
        """Explicit whole-record compatibility; native paging uses metadata/page."""
        record = self.metadata(identifier)
        if record is not None:
            for section in record['sections']:
                section['text'] = self.page(identifier, section['key'], budget=max(1, section['characters']))['text']
        return record
