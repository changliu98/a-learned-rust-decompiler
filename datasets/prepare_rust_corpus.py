#!/usr/bin/env python3
"""Prepare the Rust corpus: HumanEvalPack's Rust split and the witness functions.

DESIGN.md sections 4, 4.1, 5 (2, 3, 4, 7) and 6; datasets/README.md has the
layout. Subcommands, in order:

    fetch      download HumanEvalPack's Rust split (164 rows) into
               datasets/raw/humanevalpack-rust.jsonl with a receipt
    select     classify every problem into the tiers of DESIGN 6.2 from its
               `fn` header (nothing is held out: every problem whose programs
               build trains, Chang 2026-10-07) and write datasets/SELECTION.json
    build      build every selected problem at O0-O3 with the toolchain's rustc, strip,
               verify, decode through the shared Capstone reader, run the
               tests natively, and publish
    batch      deal the TRAIN list into batches of 8 source functions with
               their four levels together (corpus.b8.json, grouped-b8/)
    witnesses  build the witness pairs of datasets/witnesses/ the same way;
               --check also runs the admission checks of DESIGN 6.3.1

The input binary is the target and a minimal `main` that only takes the
target's address (`std::hint::black_box(<target> as usize)`): the reader
publishes readable data bytes, so no test assertion may be compiled into an
input. The tests live only in the per-problem test file the oracle harness
uses, split into one `pub fn test_<name>_<k>()` per assertion (the oracle
runs one case per process), and are run here the same way in a separate,
private test build. Every rustc invocation remaps its build directory to
/src, so panic locations carry no local path, and no masked id appears in
any program text. `--out` moves the whole tree (public and private) to a
directory below datasets/rust, as tests/campaign/test_corpus_pipeline.py does.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATASETS = ROOT / 'datasets'
RAW = DATASETS / 'raw' / 'humanevalpack-rust.jsonl'
RAW_RECEIPT = DATASETS / 'raw' / 'humanevalpack-rust.receipt.json'
SELECTION = DATASETS / 'SELECTION.json'
WITNESS_SOURCES = DATASETS / 'witnesses'
OUT = DATASETS / 'rust'
PRIVATE = OUT / 'private'

LEVELS = ('o0', 'o1', 'o2', 'o3')
from rlcrafter.toolchain import rust_toolchain  # noqa: E402  (one toolchain, the image's; DESIGN 17)

TOOLCHAIN = rust_toolchain()
RUSTC = ('rustup', 'run', TOOLCHAIN, 'rustc')
EDITION = '2021'
# -C debuginfo=2 (2026-10-07, DESIGN 18): the unstripped build carries DWARF for Oxidizer-eval's
# ground truth; --strip-all takes it off the input and the section check holds the two to the same
# allocated bytes.  It is part of the one build line because debuginfo changes O0 code (every
# argument gets a stack slot of its own), so the probe and the checks must build with it too.
BINARY_FLAGS = ('-C', 'codegen-units=1', '-C', 'prefer-dynamic',
                '-C', 'relocation-model=static', '-C', 'link-arg=-no-pie', '-C', 'debuginfo=2')
REFERENCE_FLAGS = ('-C', 'codegen-units=1', '-C', 'relocation-model=static', '-C', 'panic=abort')
CRATES = ('rand', 'regex', 'md5')
SOURCE_NAME = 'main.rs'
CRATE_NAME = 'main'
REMAPPED = '/src'

API = ('https://datasets-server.huggingface.co/rows?dataset=bigcode%2Fhumanevalpack'
       '&config=rust&split=test&offset={offset}&length=100')
FIELDS = ('task_id', 'declaration', 'canonical_solution', 'test', 'entry_point')
PROBLEMS = 164

BATCH_SEED = 24

SCALARS = frozenset('i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize f32 f64 bool char'.split())
TIER_DEFINITIONS = {
    'A': 'scalars only',
    'B': 'references and slices, no owned heap types',
    'C': 'Vec/String by value or returned',
    'D': 'maps, options, tuples',
}
INPUT_CONTRACT = ('stripped ELF read from the target entry (capstone_entry): Capstone evidence of the entry\'s '
                  'body and its direct callees\' bodies, the basic analysis rows, every data byte; no boundary')


# --------------------------------------------------------------------------
# Files


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value, *, private: bool = False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    from rlcrafter.artifacts import without_checksums
    temp.write_text(json.dumps(without_checksums(value), indent=2, sort_keys=True) + '\n', encoding='utf-8')
    if private:
        temp.chmod(0o600)
    temp.replace(path)


def write_text(path, text: str):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(text, encoding='utf-8')
    temp.replace(path)


def compressed(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with gzip.open(temp, 'wt', encoding='utf-8', compresslevel=1) as stream:
        from rlcrafter.artifacts import without_checksums
        json.dump(without_checksums(value), stream, separators=(',', ':'))
    temp.replace(path)


def binding(path) -> dict:
    return {'path': str(Path(path).resolve())}


def relative(path) -> str:
    return str(Path(path).resolve().relative_to(ROOT))


# --------------------------------------------------------------------------
# A Rust lexer, enough for item boundaries, brackets and identifiers.


@dataclass(frozen=True)
class Token:
    kind: str
    start: int
    end: int
    text: str


_RAW_STRING = re.compile(r'b?r(#*)"')
_TOKEN = re.compile(r'''
    (?P<ws>\s+)
  | (?P<comment>//[^\n]*)
  | (?P<string>b?"(?:\\.|[^"\\])*")
  | (?P<char>b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)|[^'\\\n])')
  | (?P<lifetime>'[A-Za-z_][A-Za-z0-9_]*)
  | (?P<ident>r\#[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*)
  | (?P<number>0x[0-9a-fA-F_]+[a-z0-9]*|0o[0-7_]+[a-z0-9]*|0b[01_]+[a-z0-9]*
               |[0-9][0-9_]*(?:\.[0-9][0-9_]*)?(?:[eE][+-]?[0-9_]+)?(?:[iuf](?:8|16|32|64|128|size))?)
  | (?P<punct>.)
''', re.X | re.S)
_OPEN, _CLOSE = '([{', ')]}'


def tokens(text: str) -> list[Token]:
    """Every token but whitespace; comments are kept so spans stay exact."""
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith('/*', i):
            depth, j = 1, i + 2
            while depth and j < n:
                if text.startswith('/*', j):
                    depth, j = depth + 1, j + 2
                elif text.startswith('*/', j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                raise ValueError('unterminated block comment')
            out.append(Token('comment', i, j, text[i:j]))
            i = j
            continue
        raw = _RAW_STRING.match(text, i)
        if raw:
            close = '"' + raw.group(1)
            j = text.find(close, raw.end())
            if j < 0:
                raise ValueError('unterminated raw string')
            out.append(Token('string', i, j + len(close), text[i:j + len(close)]))
            i = j + len(close)
            continue
        match = _TOKEN.match(text, i)
        if match.lastgroup != 'ws':
            out.append(Token(match.lastgroup, i, match.end(), match.group()))
        i = match.end()
    return out


def code(toks: list[Token]) -> list[Token]:
    return [t for t in toks if t.kind != 'comment']


def matching(toks: list[Token], index: int) -> int:
    """Index of the bracket closing the one at ``index``."""
    depth = 0
    for j in range(index, len(toks)):
        if toks[j].kind != 'punct':
            continue
        if toks[j].text in _OPEN:
            depth += 1
        elif toks[j].text in _CLOSE:
            depth -= 1
            if depth == 0:
                return j
    raise ValueError('unbalanced brackets')


@dataclass(frozen=True)
class Item:
    kind: str          # fn, enum, struct, use, impl, mod, ...
    name: str | None
    start: int         # first character, attributes and doc comments included
    keyword: int       # first character after the attributes (`pub`, `fn`, ...)
    end: int           # one past the closing `}` or `;`
    complete: bool


_ITEM_KEYWORDS = ('fn', 'enum', 'struct', 'union', 'trait', 'type', 'const', 'static',
                  'mod', 'impl', 'use', 'extern', 'macro_rules')
_SEMICOLON_ITEMS = frozenset({'use', 'const', 'static', 'type', 'extern'})


def items(text: str) -> list[Item]:
    """Top-level items of ``text``; a final unterminated item is kept, open."""
    every = tokens(text)
    toks = code(every)
    docs_all = [t for t in every if t.kind == 'comment' and t.text.startswith('///')]
    text_at = lambda k: toks[k].text if k < len(toks) else ''
    found, i = [], 0
    while i < len(toks):
        start = i
        while text_at(i) == '#' and text_at(i + 1) in ('[', '!'):
            bracket = i + 1 if text_at(i + 1) == '[' else i + 2
            i = matching(toks, bracket) + 1
        keyword_index, j = i, i
        if text_at(j) == 'pub':
            j += 1
            if text_at(j) == '(':
                j = matching(toks, j) + 1
        while text_at(j) in ('unsafe', 'async', 'default') or (
                text_at(j) == 'const' and text_at(j + 1) in ('fn', 'unsafe')):
            j += 1
        kind = text_at(j) if text_at(j) in _ITEM_KEYWORDS else 'other'
        name = None
        if kind in ('fn', 'enum', 'struct', 'union', 'trait', 'type', 'const', 'mod', 'macro_rules'):
            k = j + 1 + (text_at(j + 1) == '!')
            name = text_at(k) if k < len(toks) and toks[k].kind == 'ident' else None
        elif kind == 'static':
            name = text_at(j + 1 + (text_at(j + 1) == 'mut'))
        elif kind == 'impl':
            k, last, depth = j + 1, None, 0
            while k < len(toks) and (depth or toks[k].text != '{'):
                depth += {'<': 1, '>': -1}.get(toks[k].text, 0) if text_at(k - 1) != '-' else 0
                if depth == 0 and toks[k].kind == 'ident' and toks[k].text not in ('for', 'where', 'dyn'):
                    last = toks[k].text
                k += 1
            name = last
        k, complete = j, False
        while k < len(toks):
            t = toks[k]
            if t.text == ';':
                complete = True
                break
            if t.text in ('(', '['):
                k = matching(toks, k) + 1
                continue
            if t.text == '{':
                try:
                    close = matching(toks, k)
                except ValueError:
                    k = len(toks)
                    break
                if kind in _SEMICOLON_ITEMS:
                    k = close + 1
                    continue
                k, complete = close, True
                break
            k += 1
        end = toks[k].end if complete else len(text)
        begin = toks[start].start
        docs = [c for c in docs_all if c.end <= begin]
        while docs and not text[docs[-1].end:begin].strip():
            begin = docs.pop().start
        found.append(Item(kind, name, begin, toks[keyword_index].start, end, complete))
        i = k + 1
    return found


def apply(text: str, edits) -> str:
    for start, end, replacement in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def body_open(text: str, item: Item) -> int:
    """Offset of the `{` that opens a `fn` item's body."""
    toks = code(tokens(text[item.keyword:item.end]))
    depth = 0
    for t in toks:
        if t.text in '([':
            depth += 1
        elif t.text in ')]':
            depth -= 1
        elif t.text == '{' and depth == 0:
            return item.keyword + t.start
    raise ValueError('the function has no body')


# --------------------------------------------------------------------------
# Programs: a target, its support items and a test module.


@dataclass
class Unit:
    """One source function as the build sees it."""
    source_id: str             # Rust/13, or witness:clamp3/a
    original: str              # the name masked into an opaque id
    name: str                  # the target's name in the source
    text: str                  # the source without tests: items in order, crate imports dropped
    header: str                # the target's `fn` header, as written (whitespace normalized)
    tests: str                 # the test module, as written
    uses: list[str]            # kept `use` items
    dropped_uses: list[str]
    tier: str | None = None
    entry_point: str | None = None


def strip_attribute(text: str, pattern: str) -> str:
    """Remove attributes whose tokens spell ``pattern`` (e.g. ``cfg(test)``)."""
    toks = code(tokens(text))
    edits, i = [], 0
    while i < len(toks):
        if toks[i].text == '#' and i + 1 < len(toks) and toks[i + 1].text == '[':
            close = matching(toks, i + 1)
            if ''.join(t.text for t in toks[i + 2:close]) == pattern:
                start, end = toks[i].start, toks[close].end
                line_start = text.rfind('\n', 0, start) + 1
                line_end = text.find('\n', end)
                line_end = len(text) if line_end < 0 else line_end
                if not text[line_start:start].strip() and not text[end:line_end].strip():
                    edits.append((line_start, min(line_end + 1, len(text)), ''))
                else:
                    edits.append((start, end, ''))
            i = close + 1
            continue
        i += 1
    return apply(text, edits)


ASSERT_MACROS = frozenset({'assert', 'assert_eq', 'assert_ne', 'debug_assert', 'debug_assert_eq', 'debug_assert_ne'})


def block_statements(toks: list[Token], open_: int, close: int) -> list[tuple[int, int]]:
    """Token spans (first, last) of the statements directly inside toks[open_]..toks[close]."""
    spans, i = [], open_ + 1
    while i < close:
        start = i
        while toks[i].text == '#' and i + 1 < close and toks[i + 1].text == '[':
            i = matching(toks, i + 1) + 1
        head = toks[i].text
        block_like = head in ('for', 'while', 'loop', 'if', 'match', 'unsafe', '{') or toks[i].kind == 'lifetime'
        item = head in ('fn', 'struct', 'enum', 'impl', 'mod', 'trait', 'union')
        j = i
        while j < close:
            t = toks[j].text
            if t in ('(', '['):
                j = matching(toks, j) + 1
                continue
            if t == '{':
                end = matching(toks, j)
                after = toks[end + 1].text if end + 1 < close else ''
                if block_like and after in ('else', '.', '?'):
                    j = end + 1
                    continue
                if block_like or item:
                    j = end + 1 if after == ';' else end
                    break
                j = end + 1
                continue
            if t == ';':
                break
            j += 1
        end = min(j, close - 1)
        spans.append((start, end))
        i = end + 1
    return spans


# Methods that only read their receiver; a call of any other method on a
# local counts as a possible mutation of it.
READ_ONLY_METHODS = frozenset("""
    as_ptr as_bytes as_str as_slice len is_empty iter chars bytes char_indices windows chunks get
    first last contains starts_with ends_with clone to_vec to_string to_owned eq ne cmp partial_cmp
    abs min max copied cloned
""".split())


def _mutated(toks: list[Token], locals_: set[str]) -> set[str]:
    """Locals a statement may mutate: `&mut x`, `x = ...`, `x op= ...`,
    `x[...] = ...`, or a call of a method not known to only read `x`."""
    out = set()
    for k, t in enumerate(toks):
        if t.kind != 'ident' or t.text not in locals_ or (k and toks[k - 1].text == '.'):
            continue
        nxt = [x.text for x in toks[k + 1:k + 4]] + ['', '', '']
        if k >= 2 and toks[k - 1].text == 'mut' and toks[k - 2].text == '&':
            out.add(t.text)
        elif nxt[0] == '.' and k + 2 < len(toks) and toks[k + 2].kind == 'ident' \
                and nxt[2] in ('(', ':') and nxt[1] not in READ_ONLY_METHODS:
            out.add(t.text)
        elif nxt[0] == '=' and nxt[1] != '=':
            out.add(t.text)
        elif nxt[0] in '+-*/%^&|' and nxt[0] and nxt[1] == '=':
            out.add(t.text)
        elif nxt[0] == nxt[1] and nxt[0] in ('<', '>') and nxt[2] == '=':
            out.add(t.text)
        elif nxt[0] == '[':
            close = matching(toks, k + 1)
            after = [x.text for x in toks[close + 1:close + 3]] + ['', '']
            if (after[0] == '=' and after[1] != '=') or (after[0] in '+-*/%^&|' and after[0] and after[1] == '='):
                out.add(t.text)
    return out


def _statement(toks: list[Token], locals_: set[str]) -> dict:
    """What a test-body statement binds, assigns, reads and may mutate, and whether it asserts."""
    reads = lambda part: {t.text for k, t in enumerate(part) if t.kind == 'ident' and t.text in locals_
                          and (k == 0 or part[k - 1].text != '.')}
    asserts = any(t.text in ASSERT_MACROS and k + 1 < len(toks) and toks[k + 1].text == '!'
                  for k, t in enumerate(toks))
    head = toks[0].text
    if head in ('fn', 'struct', 'enum', 'impl', 'mod', 'trait', 'union', 'use', 'const', 'static', '#'):
        return {'kind': 'item', 'reads': set(), 'mutates': set()}
    if head == 'let' and not asserts:
        binds, depth, split = set(), 0, len(toks)
        for k, t in enumerate(toks[1:], 1):
            if t.text in '([{':
                depth += 1
            elif t.text in ')]}':
                depth -= 1
            elif depth == 0 and t.text in ('=', ';') or (
                    depth == 0 and t.text == ':' and toks[k + 1].text != ':' and toks[k - 1].text != ':'):
                split = k
                break
            elif t.kind == 'ident' and t.text not in ('mut', 'ref', '_') and not t.text[0].isupper():
                binds.add(t.text)
        return {'kind': 'let', 'binds': binds, 'reads': reads(toks[split:]),
                'mutates': _mutated(toks[split:], locals_)}
    if (not asserts and len(toks) > 2 and toks[0].kind == 'ident' and toks[0].text in locals_
            and toks[1].text == '=' and toks[2].text != '='):
        return {'kind': 'assign', 'assigns': toks[0].text, 'reads': reads(toks[2:]),
                'mutates': _mutated(toks[2:], locals_)}
    return {'kind': 'assert' if asserts else 'other', 'reads': reads(toks), 'mutates': _mutated(toks, locals_)}


def _needed(statements: list[dict], p: int) -> list[int]:
    """The earlier statements assertion ``p`` depends on: the `let`s that
    bind what it reads (back to the last full reassignment), every statement
    that may mutate what it reads, items, and side-effecting statements that
    read no local at all."""
    values = set(statements[p]['reads'])
    declared = set(values)
    chosen = []
    for j in range(p - 1, -1, -1):
        s = statements[j]
        if s['kind'] == 'item':
            chosen.append(j)
        elif s['kind'] == 'let':
            if s['binds'] & (values | declared) or s['mutates'] & values:
                chosen.append(j)
                values = (values - s['binds']) | s['reads']
                declared = (declared - s['binds']) | s['reads']
        elif s['kind'] == 'assign':
            if s['assigns'] in values or s['mutates'] & values:
                chosen.append(j)
                values = (values - {s['assigns']}) | s['reads']
                declared |= s['reads'] | {s['assigns']}
        elif s['mutates'] & values or (s['kind'] == 'other' and not s['reads']):
            chosen.append(j)
            values |= s['reads']
            declared |= s['reads']
    return sorted(chosen)


def _reindent(text: str, column: int, indent: str) -> str:
    lines = text.split('\n')
    out = [indent + lines[0].strip()]
    for line in lines[1:]:
        cut = min(column, len(line) - len(line.lstrip(' ')))
        out.append(indent + line[cut:] if line.strip() else '')
    return '\n'.join(out)


def split_tests(text: str, name: str) -> tuple[str, list[str]]:
    """The test module the oracle runs: one `pub fn test_<name>_<k>()` per
    assertion, each with the setup statements that assertion depends on, no
    `cfg(test)`/`test` attributes; and the case names in order."""
    toks = code(tokens(text))
    marked = set()
    for i, t in enumerate(toks):
        if t.text == '#' and [x.text for x in toks[i + 1:i + 4]] == ['[', 'test', ']']:
            j = i + 4
            while toks[j].text != 'fn':
                j += 1
            marked.add(toks[j + 1].text)
    text = strip_attribute(strip_attribute(text, 'cfg(test)'), 'test')
    modules = [it for it in items(text) if it.kind == 'mod']
    if len(modules) != 1 or modules[0].name != 'tests':
        raise ValueError('expected exactly one `mod tests`')
    module = modules[0]
    inner = text[text.index('{', module.keyword) + 1:module.end - 1]
    kept, cases, bodies = [], [], []
    found = items(inner)
    tests_ = [it for it in found if it.kind == 'fn' and (it.name in marked or not marked and it.name.startswith('test'))]
    if not tests_:
        raise ValueError('the test module defines no test function')
    ftoks = code(tokens(inner))
    for it in found:
        if it not in tests_:
            column = it.start - inner.rfind('\n', 0, it.start) - 1
            kept.append(_reindent(inner[it.start:it.end], column, '    '))
            continue
        open_ = next(i for i, t in enumerate(ftoks) if t.start >= it.keyword and t.text == '{')
        close = matching(ftoks, open_)
        spans = block_statements(ftoks, open_, close)
        locals_ = set()
        for first, last in spans:
            locals_ |= _statement(ftoks[first:last + 1], set()).get('binds', set())
        statements = [_statement(ftoks[first:last + 1], locals_) for first, last in spans]
        texts = []
        for first, last in spans:
            start = ftoks[first].start
            column = start - inner.rfind('\n', 0, start) - 1
            texts.append(_reindent(inner[start:ftoks[last].end], column, '        '))
        for p, statement in enumerate(statements):
            if statement['kind'] != 'assert':
                continue
            case = f'test_{name}_{len(cases)}'
            cases.append(case)
            lines = [texts[j] for j in _needed(statements, p)] + [texts[p]]
            bodies.append(f'    pub fn {case}() {{\n' + '\n'.join(lines) + '\n    }\n')
    if not cases:
        raise ValueError('the test functions contain no assertion')
    module_text = 'mod tests {\n' + ''.join(k + '\n' for k in kept)
    module_text += '\n' + '\n'.join(bodies) + '}\n'
    return module_text, cases


def signature_parts(header: str) -> tuple[list[tuple[str, str]], str]:
    """(parameter pattern, type) pairs and the return type of a `fn` header."""
    toks = code(tokens(header))
    open_ = next(i for i, t in enumerate(toks) if t.text == '(')
    close = matching(toks, open_)
    params, depth, current = [], 0, []
    for index in range(open_ + 1, close):
        t = toks[index]
        arrow = t.text == '>' and toks[index - 1].text == '-'
        if t.text in '<([':
            depth += 1
        elif t.text in '>)]' and not arrow:
            depth -= 1
        if t.text == ',' and depth == 0:
            params.append(current)
            current = []
        else:
            current.append(t)
    if current:
        params.append(current)
    pairs = []
    for param in params:
        colon = next(i for i, t in enumerate(param) if t.text == ':'
                     and (i + 1 >= len(param) or param[i + 1].text != ':')
                     and (i == 0 or param[i - 1].text != ':'))
        pattern = header[param[0].start:param[colon - 1].end]
        kind = header[param[colon + 1].start:param[-1].end]
        pairs.append((' '.join(pattern.split()), ' '.join(kind.split())))
    rest = toks[close + 1:]
    returned = '()'
    if len(rest) >= 2 and rest[0].text == '-' and rest[1].text == '>':
        end = next((i for i, t in enumerate(rest) if t.text in ('{', 'where')), len(rest))
        returned = ' '.join(header[rest[2].start:rest[end - 1].end].split())
    return pairs, returned


def fn_pointer_type(header: str) -> str:
    """The `fn` pointer type a harness transmutes the candidate's entry to."""
    pairs, returned = signature_parts(header)
    qualifiers = []
    for t in code(tokens(header)):
        if t.text == 'fn':
            break
        if t.text == 'unsafe':
            qualifiers.append(t.text)
    lifetimes = re.findall(r"'[A-Za-z_]\w*", header[:header.index('(')])
    prefix = f"for<{', '.join(lifetimes)}> " if lifetimes else ''
    tail = '' if returned == '()' else f' -> {returned}'
    return f"{prefix}{' '.join(qualifiers + ['fn'])}({', '.join(kind for _, kind in pairs)}){tail}"


def classify(header: str) -> tuple[str, str]:
    """DESIGN 6.2's signature classes, from the `fn` header alone."""
    pairs, returned = signature_parts(header)
    kinds = [kind for _, kind in pairs]
    words = lambda kind: {t.text for t in code(tokens(kind)) if t.kind == 'ident'}
    every = set().union(*(words(k) for k in kinds + [returned]))
    tuples = [k for k in kinds + [returned] if k.startswith('(') and k != '()']
    maps = sorted(every & {'HashMap', 'HashSet', 'BTreeMap', 'BTreeSet', 'Option'})
    if maps or tuples:
        return 'D', 'maps, options or tuples: ' + ', '.join(maps + tuples)
    heap = {'Vec', 'String', 'Box'}
    owned = [f'{p}: {k}' for p, k in pairs if re.match(r'(Vec|String|Box)\b', k)]
    if owned or words(returned) & heap:
        reason = owned + ([f'returns {returned}'] if words(returned) & heap else [])
        return 'C', 'Vec/String by value or returned: ' + '; '.join(reason)
    indirect = [k for k in kinds + [returned] if re.search(r'[&\[]|\bdyn\b|\*const|\*mut', k)]
    if indirect:
        return 'B', 'references or slices: ' + ', '.join(indirect)
    if every <= SCALARS:
        return 'A', 'scalars only'
    return 'C', 'owned user type: ' + returned


def parse_problem(row: dict) -> Unit:
    declaration, solution = row['declaration'], row['canonical_solution']
    source = declaration + solution
    found = items(source)
    fns = [it for it in found if it.kind == 'fn' and it.start < len(declaration)]
    if not fns:
        raise ValueError(f'{row["task_id"]}: no `fn` in the declaration')
    target = fns[-1]
    if not target.complete or target.end <= len(declaration):
        raise ValueError(f'{row["task_id"]}: the target body does not continue into the solution')
    uses = [it for it in found if it.kind == 'use']
    dropped = [it for it in uses
               if re.match(r'use\s+(?:::)?(' + '|'.join(CRATES) + r')\b', source[it.keyword:it.end])]
    kept = [source[it.start:it.end] for it in uses if it not in dropped]
    edits = [(it.start, it.end + (source[it.end:it.end + 1] == '\n'), '') for it in dropped]
    header = ' '.join(source[target.keyword:body_open(source, target)].split())
    number = int(row['task_id'].split('/')[1])
    return Unit(row['task_id'], f'humanevalpack_rust_{number:04d}', target.name, apply(source, edits), header,
                row['test'], kept, [' '.join(source[it.start:it.end].split()) for it in dropped],
                entry_point=row['entry_point'])


def inline_never(unit: Unit) -> str:
    targets = [it for it in items(unit.text) if it.kind == 'fn' and it.name == unit.name]
    if len(targets) != 1:
        raise ValueError(f'{unit.source_id}: expected one `fn {unit.name}`')
    return apply(unit.text, [(targets[0].keyword, targets[0].keyword, '#[inline(never)]\n')]).rstrip() + '\n'


def input_program(unit: Unit) -> str:
    """The input binary's program: the target kept out of line, a minimal main."""
    return (inline_never(unit) + '\nfn main() {\n'
            f'    std::hint::black_box({unit.name} as usize);\n}}\n')


def test_program(unit: Unit) -> tuple[str, list[str]]:
    """The private test build: the same source and the split test module;
    `main` runs the case whose index it is given, one case per process, as
    the oracle does."""
    tests, cases = split_tests(unit.tests, unit.name)
    main = ('fn main() {\n    let cases: &[fn()] = &[\n'
            + ''.join(f'        tests::{case},\n' for case in cases)
            + '    ];\n    let index: usize = std::env::args().nth(1).and_then(|a| a.parse().ok()).unwrap_or(usize::MAX);\n'
              '    cases[index]();\n}\n')
    return inline_never(unit) + '\n' + tests + '\n' + main, cases


def reference_fields(unit: Unit) -> dict:
    """The level-independent fields of the oracle's `Reference` (rlcrafter/oracle/rust.py on
    m3-oracle): the original header, the name, the split test module, and the prelude
    (the std `use` lines, then any items the tests or the signature name)."""
    tests, cases = split_tests(unit.tests, unit.name)
    names = {t.text for t in code(tokens(tests + '\n' + unit.header)) if t.kind == 'ident'}
    support = [unit.text[it.start:it.end].strip() for it in items(unit.text)
               if it.kind != 'use' and it.name and it.name != unit.name and it.name in names]
    prelude = ''.join(u.strip() + '\n' for u in unit.uses)
    if support:
        prelude += ('\n' if prelude else '') + '\n\n'.join(support) + '\n'
    return {'signature': unit.header, 'name': unit.name, 'tests': tests, 'prelude': prelude,
            'cases': cases, 'fn_type': fn_pointer_type(unit.header), 'support_items': len(support)}


def shipped_tests(fields: dict) -> str:
    """The readable copy of a sample's tests: the signature as a comment, the prelude, the module."""
    return ('// rlcrafter shipped tests, a readable copy; the oracle\'s Reference is built from the\n'
            '// record beside this file (<sample>.json: name, signature, prelude, tests, source, levels).\n'
            f"// signature: {fields['signature']}\n"
            + fields['prelude'] + ('\n' if fields['prelude'] else '') + fields['tests'])


# --------------------------------------------------------------------------
# Masked identities.


class Mask:
    """`obj_<12 hex>` over a salted hash; salt and map private, mode 0600."""

    def __init__(self, private: Path | None = None):
        private = private or PRIVATE
        self.salt_path, self.map_path = private / '.salt', private / 'MASK.json'
        private.mkdir(parents=True, exist_ok=True)
        private.chmod(0o700)
        if not self.salt_path.exists():
            self.salt_path.write_text(secrets.token_hex(16) + '\n', encoding='utf-8')
            self.salt_path.chmod(0o600)
        self.salt = self.salt_path.read_text(encoding='utf-8').strip()
        self.names = read(self.map_path)['names'] if self.map_path.exists() else {}

    def __call__(self, original: str) -> str:
        digest = hashlib.sha256((self.salt + '\x00' + original).encode('utf-8')).hexdigest()
        masked = 'obj_' + digest[:12]
        if self.names.setdefault(original, masked) != masked:
            raise ValueError(f'masked identity changed for {original}')
        return masked

    def save(self):
        if len(set(self.names.values())) != len(self.names):
            raise ValueError('masked identity collision')
        write(self.map_path, {'format': 'rlcrafter.mask.v1', 'scheme': 'obj_ + sha256(salt NUL original)[:12]',
                              'names': self.names}, private=True)


# --------------------------------------------------------------------------
# Toolchain.


def run(command, *, cwd=None, timeout=600, env=None, check=False):
    return subprocess.run(list(map(str, command)), cwd=cwd, timeout=timeout, env=env,
                          capture_output=True, text=True, check=check)


def toolchain() -> dict:
    verbose = run([*RUSTC, '-vV'], check=True).stdout
    fields = dict(line.split(': ', 1) for line in verbose.splitlines()[1:] if ': ' in line)
    sysroot = run([*RUSTC, '--print', 'sysroot'], check=True).stdout.strip()
    target_libdir = run([*RUSTC, '--print', 'target-libdir'], check=True).stdout.strip()
    levels = {}
    for level in LEVELS:
        cfg = run([*RUSTC, '--print', 'cfg', '-C', f'opt-level={level[1]}'], check=True).stdout.split()
        # -C overflow-checks follows -C debug-assertions unless set; nothing here sets either.
        debug = 'debug_assertions' in cfg
        levels[level] = {'debug_assertions': debug, 'overflow_checks': debug}
    strip, nm, cc = shutil.which('strip'), shutil.which('nm'), shutil.which('cc')
    return {
        'rustc': verbose.splitlines()[0], 'commit_hash': fields.get('commit-hash'),
        'llvm': fields.get('LLVM version'), 'host': fields.get('host'), 'sysroot': sysroot,
        'target_libdir': target_libdir,
        'libstd': sorted({p.name for d in (target_libdir, Path(sysroot) / 'lib') for p in Path(d).glob('libstd-*.so')}),
        'levels': levels, 'edition': EDITION,
        'binary_flags': list(BINARY_FLAGS), 'reference_flags': list(REFERENCE_FLAGS),
        'strip': {'path': strip, 'version': run([strip, '--version']).stdout.splitlines()[0]},
        'nm': {'path': nm, 'version': run([nm, '--version']).stdout.splitlines()[0]},
        'linker': {'path': cc, 'version': run([cc, '--version']).stdout.splitlines()[0]},
    }


def rustc(directory: Path, level: str, flags, emit: list[str]) -> list[str]:
    """One rustc command of the toolchain over ``directory``/main.rs, remapped to /src."""
    return [*RUSTC, '--edition', EDITION, '--crate-name', CRATE_NAME, '--error-format=json',
            '-C', f'opt-level={level[1]}', *flags, f'--remap-path-prefix={directory}={REMAPPED}',
            *emit, str(directory / SOURCE_NAME)]


def first_error(stderr: str) -> str | None:
    """The first error rustc reported, decoded from its JSON diagnostics."""
    for line in stderr.splitlines():
        try:
            diagnostic = json.loads(line)
        except ValueError:
            continue
        if not isinstance(diagnostic, dict) or diagnostic.get('level') != 'error':
            continue
        code_ = (diagnostic.get('code') or {}).get('code')
        spans = [s for s in diagnostic.get('spans') or () if s.get('is_primary')]
        where = f" at {spans[0]['file_name']}:{spans[0]['line_start']}:{spans[0]['column_start']}" if spans else ''
        message = diagnostic.get('message', '').splitlines()[0]
        return f"{code_ + ': ' if code_ else ''}{message}{where}"
    tail = [line for line in stderr.splitlines() if line.strip()]
    return tail[-1] if tail else None


def sections(path) -> dict:
    """name -> (type, flags, address, size, content sha256), ELF64 LE."""
    data = Path(path).read_bytes()
    if data[:6] != b'\x7fELF\x02\x01':
        raise ValueError(f'expected ELF64 little endian: {path}')
    header = struct.unpack_from('<16sHHIQQQIHHHHHH', data)
    offset, width, count, strings = header[6], header[11], header[12], header[13]
    if width != 64 or count == 0 or not 0 < strings < count:
        raise ValueError('unsupported section header table')
    rows = [struct.unpack_from('<IIQQQQIIQQ', data, offset + width * i) for i in range(count)]
    names = data[rows[strings][4]:rows[strings][4] + rows[strings][5]]
    found = {}
    for row in rows[1:]:
        name = names[row[0]:names.find(b'\0', row[0])].decode()
        contents = b'' if row[1] == 8 else data[row[4]:row[4] + row[5]]
        found[name] = (row[1], row[2], row[3], row[5], hashlib.sha256(contents).hexdigest())
    return found


def target_symbol(name: str) -> tuple[re.Pattern, re.Pattern]:
    """The mangled names of `main::<name>` as a crate-root function: the exact
    symbol and its family (clones, closures, suffixed copies), under legacy
    mangling (`_ZN4main3gcd17h<16 hex>E`, rustc before 1.97) and under v0
    (`_RNvCs<disambiguator>_4main3gcd`, the default since rustc 1.97)."""
    path = f'{len(CRATE_NAME)}{CRATE_NAME}{len(name)}{name}'
    exact = re.compile(rf'(?:_ZN{path}17h[0-9a-f]{{16}}E|_RNvCs[0-9A-Za-z]+_{path})$')
    family = re.compile(rf'(?:_ZN{path}17h|_RNvCs[0-9A-Za-z]+_{path})')
    return exact, family


def entry(binary: Path, name: str) -> tuple[int, int, str, list[str]]:
    """The target's entry from the unstripped symbol table (nm): the one
    defined text symbol `main::<name>` (legacy or v0 mangling) that
    `#[inline(never)]` kept out of line; suffixed clones are reported."""
    listing = run(['nm', '-S', '--defined-only', binary], check=True).stdout
    exact, family = target_symbol(name)
    found, clones = [], []
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 4 and family.match(fields[3]):
            (found if exact.match(fields[3]) and fields[2] in 'tT' else clones).append(fields)
        elif len(fields) == 3 and family.match(fields[2]):
            clones.append(fields)
    if len(found) != 1:
        raise ValueError(f'expected one out-of-line target body, found {len(found)} ({len(clones)} clones)')
    address, size, _kind, symbol = found[0]
    if int(size, 16) == 0:
        raise ValueError('the target symbol has no body')
    return int(address, 16), int(size, 16), symbol, [c[-1] for c in clones]


def ir_definition(text: str, symbol: str) -> str | None:
    for line in text.splitlines():
        if line.startswith('define') and f'@{symbol}(' in line:
            return line.rstrip(' {')
    return None


# --------------------------------------------------------------------------
# Building one source function at four levels.


class Refused(Exception):
    def __init__(self, level, stage, error):
        super().__init__(f'{level} {stage}: {error}')
        self.level, self.stage, self.error = level, stage, error


def build_unit(unit: Unit, masked: str, dataset: str, split: str, tools: dict, *, force: bool = False,
               extra: dict | None = None) -> dict:
    """Build, verify and decode one unit at O0-O3; raise Refused at the first failure."""
    from rlcrafter.reader.capstone_input import CACHE_FORMAT, load_capstone, snapshot
    from rlcrafter.reader.loader import load_asm

    public = OUT / dataset
    program_dir = (PRIVATE / 'programs' / dataset / masked).resolve()
    test_dir = (PRIVATE / 'test-programs' / dataset / masked).resolve()
    write_text(program_dir / SOURCE_NAME, input_program(unit))
    test_text, cases = test_program(unit)
    write_text(test_dir / SOURCE_NAME, test_text)
    readability = PRIVATE / 'readability' / dataset / (masked + '.rs')
    write_text(readability, unit.text.strip() + '\n')
    fields = reference_fields(unit)
    tests_path = public / 'tests' / (masked + '.rs')
    write_text(tests_path, shipped_tests(fields))
    program_sha, test_sha = sha(program_dir / SOURCE_NAME), sha(test_dir / SOURCE_NAME)
    # -C prefer-dynamic binaries load the toolchain's libstd-<hash>.so: the target libdir holds it
    # (every release), <sysroot>/lib only up to 1.8x.
    env = {**os.environ, 'LD_LIBRARY_PATH': f"{tools['target_libdir']}:{Path(tools['sysroot']) / 'lib'}"}
    receipts = {}
    for level in LEVELS:
        receipt_path = PRIVATE / 'receipts' / dataset / level / (masked + '.json')
        binary = public / 'elf' / level / (masked + '.elf')
        facts = public / 'facts' / level / (masked + '.json.gz')
        if receipt_path.exists() and not force:
            saved = read(receipt_path)
            if (saved.get('cache_format') == CACHE_FORMAT and saved.get('split') == split
                    and binary.exists() and facts.exists()
                    and saved.get('cache_key') == hashlib.sha256(
                        (program_sha + test_sha + sha(binary) + sha(facts)).encode()).hexdigest()):
                receipts[level] = saved
                continue
        started = time.monotonic()
        original = PRIVATE / 'originals' / dataset / level / (masked + '.elf')
        references = PRIVATE / 'references' / dataset / level
        bitcode, ir, mir = (references / (masked + suffix) for suffix in ('.bc', '.ll', '.mir'))
        test_binary = test_dir / f'tests-{level}'
        for path in (original, bitcode):
            path.parent.mkdir(parents=True, exist_ok=True)
        commands = {
            'binary': rustc(program_dir, level, BINARY_FLAGS, ['-o', str(original.resolve())]),
            'mir': rustc(program_dir, level, BINARY_FLAGS, [f'--emit=mir={mir.resolve()}']),
            'reference': rustc(program_dir, level, REFERENCE_FLAGS,
                               [f'--emit=llvm-bc={bitcode.resolve()},llvm-ir={ir.resolve()}']),
            'tests': rustc(test_dir, level, BINARY_FLAGS, ['-o', str(test_binary)]),
        }
        for stage, command in commands.items():
            result = run(command, cwd=program_dir if stage != 'tests' else test_dir, timeout=900)
            if result.returncode:
                raise Refused(level, f'compile {stage}', first_error(result.stderr) or f'rustc exited {result.returncode}')
        try:
            address, size, symbol, clones = entry(original, unit.name)
        except ValueError as error:
            raise Refused(level, 'entry', str(error)) from None
        ir_text = ir.read_text(encoding='utf-8')
        exact, _family = target_symbol(unit.name)
        reference_symbol = re.search(r'(?m)^define [^@]*@"?(' + exact.pattern.rstrip('$') + r')"?\(', ir_text)
        if reference_symbol is None:
            raise Refused(level, 'reference', 'the reference bitcode does not define the target')
        for index, case in enumerate(cases):
            tested = run([test_binary, index], env=env, timeout=120)
            if tested.returncode:
                tail = [line for line in (tested.stderr or tested.stdout).splitlines() if line.strip()][-2:]
                raise Refused(level, 'native tests', f'{case}: exit {tested.returncode}: ' + ' | '.join(tail))
        binary.parent.mkdir(parents=True, exist_ok=True)
        temporary = binary.with_name(binary.name + '.tmp')
        stripped = run([tools['strip']['path'], '--strip-all', '-o', temporary, original])
        if stripped.returncode:
            raise Refused(level, 'strip', stripped.stderr.strip())
        before, after = sections(original), sections(temporary)
        allocated = lambda rows: {k: v for k, v in rows.items() if v[1] & 2}
        if allocated(before) != allocated(after):
            raise Refused(level, 'strip', 'stripping changed allocated bytes or their addresses')
        # .debug_gdb_scripts is an allocated string naming gdb's pretty-printer script, which
        # rustc emits with debuginfo and --strip-all keeps with every allocated section; it is
        # not debug information (DESIGN 18).
        if any(v[0] == 2 or (k.startswith(('.debug', '.zdebug')) and k != '.debug_gdb_scripts')
               for k, v in after.items()):
            raise Refused(level, 'strip', 'static symbols or debug information remain')
        data = temporary.read_bytes()
        leaks = [masked, str(program_dir), str(ROOT)] + [f'{n}(' for n in {unit.name, unit.entry_point} if n and len(n) >= 4]
        leaked = [s for s in leaks if s.encode() in data]
        if leaked:
            raise Refused(level, 'leak', f'the stripped binary spells {leaked[0]!r}')
        temporary.replace(binary)
        try:
            module = load_capstone(binary, entry=address)
        except Exception as error:  # the reader refuses by raising; report it by name
            raise Refused(level, 'load_capstone', f'{type(error).__name__}: {error}') from None
        kept = {f.values[2]: f.values[3] for f in module.facts if f.relation == 'capstone_instruction'}
        covered = sum(s for a, s in kept.items() if address <= a < address + size)
        if covered != size:
            raise Refused(level, 'scope', f'the code reachable from the entry covers {covered} of the target\'s {size} bytes')
        compressed(facts, snapshot(module, sources=[binding(binary)], reference=binding(ir)))
        restored = load_asm(facts)
        if [(f.relation, f.values) for f in restored.facts] != [(f.relation, f.values) for f in module.facts]:
            raise Refused(level, 'cache', 'lossy raw cache round trip')
        stats = {'fact_count': len(module.facts), 'instructions': 0, 'undecoded_bytes': 0, 'kept_bytes': 0}
        for fact in module.facts:
            if fact.relation == 'capstone_instruction':
                stats['instructions'] += 1
            elif fact.relation == 'capstone_undecoded':
                stats['undecoded_bytes'] += len(fact.values[2]) // 2
            elif fact.relation == 'capstone_bytes':
                stats['kept_bytes'] += len(fact.values[2]) // 2
        if stats['kept_bytes'] != sum(kept.values()):
            raise Refused(level, 'cache', 'kept-byte coverage differs')
        settings = tools['levels'][level]
        receipt = {
            'dataset': dataset, 'split': split, 'function': masked, 'level': level,
            'source_id': unit.source_id, 'source_function': unit.name, 'tier': unit.tier,
            'binary': str(binary.resolve()),
            'original_binary': str(original.resolve()),
            'facts': str(facts.resolve()),
            'cache_key': hashlib.sha256((program_sha + test_sha + sha(binary) + sha(facts)).encode()).hexdigest(),
            'reference': binding(ir), 'reference_bitcode': binding(bitcode), 'reference_mir': binding(mir),
            'readability_reference': binding(readability), 'tests': binding(tests_path),
            'program': str(program_dir / SOURCE_NAME),
            'test_program': str(test_dir / SOURCE_NAME),
            'entry': address, 'entry_symbol': symbol, 'target_bytes': size, 'target_clones': clones,
            'scope': {'entry': address, 'kept_instructions': len(kept), 'kept_bytes': sum(kept.values()),
                      'executable_bytes': sum(v[3] for v in after.values() if v[1] & 2 and v[1] & 4)},
            'reference_symbol': reference_symbol.group(1),
            'reference_definition': ir_definition(ir_text, reference_symbol.group(1)),
            'kept_by': 'inline(never); main takes the address through std::hint::black_box',
            'native_tests': {'cases': cases, 'passed': len(cases), 'one_process_per_case': True},
            'signature': fields['signature'], 'fn_type': fields['fn_type'],
            'overflow_checks': settings['overflow_checks'], 'debug_assertions': settings['debug_assertions'],
            'commands': {k: ' '.join(map(str, v)) for k, v in commands.items()},
            'strip': f"{tools['strip']['path']} --strip-all", 'rustc': tools['rustc'],
            'cache_format': CACHE_FORMAT, 'removed_sections': sorted(before.keys() - after.keys()),
            'allocated_sections_identical': True,
            'capstone_version': next(f.values[2] for f in module.facts if f.relation == 'capstone_binary'),
            'seconds': round(time.monotonic() - started, 3), **stats, **(extra or {}),
        }
        write(receipt_path, receipt, private=True)
        receipts[level] = receipt
    write(test_record_path(dataset, masked), test_record(fields, unit, receipts, tools))
    return receipts


def test_record_path(dataset: str, masked: str) -> Path:
    return OUT / dataset / 'tests' / (masked + '.json')


def test_record(fields: dict, unit: Unit, receipts: dict, tools: dict) -> dict:
    """The record the oracle's `Reference` is built from (coordinator contract,
    2026-10-06): exactly these keys, and per level exactly the seven below
    plus `original` (2026-10-07, DESIGN 17): the unstripped build the
    stripped `elf` was copied from, the learning-time twin the agent's shell
    may copy in; held out of every test beyond learning.
    `program` (2026-10-07) is the text rustc compiled into the input binary:
    `input_program(unit)`, so a rebuild from the record is byte-identical."""
    return {
        'name': fields['name'], 'signature': fields['signature'], 'prelude': fields['prelude'],
        'tests': fields['tests'], 'source': unit.text.strip() + '\n',
        'program': input_program(unit),
        'levels': {level: {'opt_level': int(level[1]),
                           'overflow_checks': tools['levels'][level]['overflow_checks'],
                           'debug_assertions': tools['levels'][level]['debug_assertions'],
                           'entry': receipts[level]['entry'], 'elf': receipts[level]['binary'],
                           'reference_bitcode': receipts[level]['reference_bitcode']['path'],
                           'mir_text': receipts[level]['reference_mir']['path'],
                           'original': receipts[level]['original_binary']}
                   for level in LEVELS},
    }


def discard(dataset: str, masked: str):
    """Remove a refused unit's partial outputs so nothing publishes it."""
    for level in LEVELS:
        for path in (OUT / dataset / 'elf' / level / (masked + '.elf'),
                     OUT / dataset / 'facts' / level / (masked + '.json.gz'),
                     PRIVATE / 'receipts' / dataset / level / (masked + '.json')):
            path.unlink(missing_ok=True)
    (OUT / dataset / 'tests' / (masked + '.rs')).unlink(missing_ok=True)
    test_record_path(dataset, masked).unlink(missing_ok=True)


def build_all(jobs_list, dataset: str, tools: dict, jobs: int, force: bool) -> tuple[dict, list]:
    """jobs_list: (unit, masked, split, extra). Returns built receipts and refusals."""
    built, refused = {}, []

    def one(job):
        unit, masked, split, extra = job
        try:
            return unit, masked, build_unit(unit, masked, dataset, split, tools, force=force, extra=extra), None
        except Refused as error:
            discard(dataset, masked)
            return unit, masked, None, error
        except Exception as error:  # anything unforeseen still names its unit
            discard(dataset, masked)
            return unit, masked, None, Refused('-', 'prepare', f'{type(error).__name__}: {error}')

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for unit, masked, receipts, error in pool.map(one, jobs_list):
            if error is None:
                built[masked] = receipts
                print(f'{dataset}: built {unit.source_id} at {len(receipts)} levels', flush=True)
            else:
                refused.append({'source_id': unit.source_id, 'tier': unit.tier, 'level': error.level,
                                'stage': error.stage, 'error': error.error})
                print(f'{dataset}: excluded {unit.source_id} ({error.level} {error.stage}): {error.error}', flush=True)
    return built, refused


# --------------------------------------------------------------------------
# Publication: per-dataset views, the shipped-test manifest, bindings.


def receipts_of(dataset: str) -> dict[str, dict[str, dict]]:
    found: dict[str, dict[str, dict]] = {}
    for level in LEVELS:
        directory = PRIVATE / 'receipts' / dataset / level
        for path in sorted(directory.glob('*.json')) if directory.exists() else ():
            found.setdefault(path.stem, {})[level] = read(path)
    return {m: r for m, r in found.items() if set(r) == set(LEVELS)}


def publish(dataset: str, tools: dict):
    from rlcrafter.reader.capstone_input import CACHE_FORMAT

    public = OUT / dataset
    complete = receipts_of(dataset)
    counts = {}
    stale = public / 'validation.json'  # the held-out split of before 2026-10-07; none exists now
    if stale.exists():
        stale.unlink()
    for split in ('train',):
        chosen = [(m, r) for m, r in sorted(complete.items()) if r['o0']['split'] == split]
        objects = [{'name': m, 'module': r[level]['facts'],
                    'learn': [m], 'level': level, 'binary': r[level]['binary'],
                    'entry': r[level]['entry']}
                   for m, r in chosen for level in LEVELS]
        write(public / (split + '.json'), {'frontend': 'asm', 'input_contract': INPUT_CONTRACT, 'split': split,
                                          'objects': objects, 'learning_authorized': False})
        counts[split] = {'functions_or_units': len(chosen), 'variants': len(objects)}
    manifest = {
        'format': 'rlcrafter.rust-shipped-tests.v2', 'dataset': dataset, 'private_to_evaluator': True,
        'runner': 'one case per process: every `pub fn test_*()` of the module is one assertion; the native '
                  'test build ran each case alone at every level. <sample>.json is the record the oracle '
                  'Reference is built from; <sample>.rs is a readable copy.',
        'functions': {m: {'path': r['o0']['tests']['path'],
                          'record': str(test_record_path(dataset, m).resolve()),
                          'cases': len(r['o0']['native_tests']['cases'])}
                      for m, r in sorted(complete.items())}}
    write(public / 'tests' / 'MANIFEST.json', manifest)
    write(PRIVATE / 'readability' / dataset / 'MANIFEST.json',
          {'format': 'rlcrafter.readability-references.v1',
           'references': {m: r['o0']['readability_reference'] for m, r in sorted(complete.items())}}, private=True)
    write(public / 'PREPARED.json', {
        'cache_format': CACHE_FORMAT, 'counts': counts, 'capstone_only': True,
        'learning_authorized': False, 'learners_launched': False, 'tests_executed_natively': True,
        'tests': str((public / 'tests').resolve()),
        'rustc': tools['rustc'], 'rustc_commit': tools['commit_hash'], 'llvm': tools['llvm'],
        'flags': {'binary': list(BINARY_FLAGS), 'reference': list(REFERENCE_FLAGS), 'edition': EDITION,
                  'remap_path_prefix': f'<build directory>={REMAPPED}'},
        'input_main': 'fn main() { std::hint::black_box(<target> as usize); }',
        'overflow_checks': {level: tools['levels'][level]['overflow_checks'] for level in LEVELS},
        'strip': tools['strip'], 'linker': tools['linker'],
    })
    bindings()
    return counts


def bindings():
    """ORACLE_BINDINGS.json over every published variant and grouped module."""
    modules, counts, lookup = {}, {}, {}
    root = PRIVATE / 'receipts'
    for directory in sorted(root.iterdir()) if root.exists() else ():
        dataset = directory.name
        for masked, by_level in receipts_of(dataset).items():
            for level, r in by_level.items():
                target = {'entry': r['entry'], 'reference_symbol': r['reference_symbol'],
                          'reference': r['reference'], 'reference_bitcode': r['reference_bitcode'],
                          'reference_mir': r['reference_mir'], 'readability_reference': r['readability_reference'],
                          'tests': r['tests'],
                          'test_record': binding(record) if (record := test_record_path(dataset, masked)).exists()
                          else None,
                          'function': r['source_function'], 'signature': r['signature'],
                          'fn_type': r['fn_type'], 'overflow_checks': r['overflow_checks'],
                          'debug_assertions': r['debug_assertions'],
                          'binary': r['binary'], 'dataset': dataset, 'level': level}
                lookup[dataset, masked, level] = target
                for field in ('facts', 'binary'):
                    modules[r[field]] = {'targets': {masked: target}}
                counts[dataset] = counts.get(dataset, 0) + 1
    for grouping in sorted(PRIVATE.glob('GROUPING.*.json')):
        dataset = grouping.name.split('.')[1]
        for row in read(grouping):
            module = row['module']
            if not Path(module).exists():
                continue
            targets = {variant: lookup[(dataset, *variant.rsplit('_', 1))] for variant in row['learn']
                       if (dataset, *variant.rsplit('_', 1)) in lookup}
            if len(targets) == len(row['learn']):
                modules[module] = {'targets': targets}
    destination = PRIVATE / 'ORACLE_BINDINGS.json'
    write(destination, {'format': 'ink.stripped-oracle-bindings.v1',
                        'matching': 'exact function entry address in func_<hex>; no nearest-address fallback',
                        'private_to_evaluator': True, 'variants': counts, 'modules': modules}, private=True)
    write(PRIVATE / 'ORACLE_BINDINGS_PREPARED.json', {
        'manifest': str(destination.resolve()), 'variants': counts,
        'modules': len(modules), 'learner_input_files_changed': 0}, private=True)


# --------------------------------------------------------------------------
# fetch


def fetch(args):
    if RAW.exists() and RAW_RECEIPT.exists() and not args.refresh:
        receipt = read(RAW_RECEIPT)
        print(f"fetch: reusing {relative(RAW)} ({receipt['rows']} rows, fetched {receipt['fetched_at']})")
        return receipt
    rows, pages = [], []
    for offset in (0, 100):
        url = API.format(offset=offset)
        request = urllib.request.Request(url, headers={'User-Agent': 'rlcrafter-corpus/1'})
        with urllib.request.urlopen(request, timeout=120) as response:
            page = json.load(response)
        pages.append({'url': url, 'rows': len(page['rows']), 'num_rows_total': page.get('num_rows_total')})
        if page.get('num_rows_total') != PROBLEMS:
            raise SystemExit(f'expected {PROBLEMS} rows in total, the server reports {page.get("num_rows_total")}')
        for row in page['rows']:
            if row.get('truncated_cells'):
                raise SystemExit(f'row {row["row_idx"]} has truncated cells: {row["truncated_cells"]}')
            rows.append((row['row_idx'], {k: row['row'][k] for k in FIELDS}))
    rows.sort(key=lambda pair: pair[0])
    if [i for i, _ in rows] != list(range(PROBLEMS)) or any(r['task_id'] != f'Rust/{i}' for i, r in rows):
        raise SystemExit('row indexes or task ids are not Rust/0..Rust/163 in order')
    write_text(RAW, ''.join(json.dumps(r, sort_keys=True) + '\n' for _, r in rows))
    receipt = {'format': 'rlcrafter.raw-receipt.v1', 'dataset': 'bigcode/humanevalpack', 'config': 'rust',
               'split': 'test', 'api': 'https://datasets-server.huggingface.co/rows', 'pages': pages,
               'fields': list(FIELDS), 'rows': len(rows), 'path': relative(RAW),
               'fetched_at': now()}
    write(RAW_RECEIPT, receipt)
    print(f'fetch: wrote {relative(RAW)} ({len(rows)} rows)')
    return receipt


def problems() -> list[dict]:
    if not RAW_RECEIPT.exists():
        raise SystemExit('run `fetch` first')
    return [json.loads(line) for line in RAW.read_text(encoding='utf-8').splitlines()]


# --------------------------------------------------------------------------
# select


def check_build(unit: Unit) -> tuple[str | None, str | None]:
    """Do the input program and the test program build at O0? None, or rustc's first error."""
    errors = []
    for text in (input_program(unit), test_program(unit)[0]):
        with tempfile.TemporaryDirectory(prefix='rlcrafter-select-') as work:
            work = Path(work)
            (work / SOURCE_NAME).write_text(text, encoding='utf-8')
            result = run(rustc(work, 'o0', BINARY_FLAGS, ['-o', str(work / 'probe')]), cwd=work, timeout=600)
            errors.append(None if result.returncode == 0 else first_error(result.stderr) or f'rustc exited {result.returncode}')
    return errors[0], errors[1]


def witness_pairs() -> list[dict]:
    pairs = []
    for spec in WITNESSES:
        directory = WITNESS_SOURCES / spec['pair']
        sides = {side: relative(directory / f'{side}.rs') for side in ('a', 'b') if (directory / f'{side}.rs').exists()}
        pairs.append({'pair': spec['pair'], 'tier': spec['tier'], 'construct': spec['construct'],
                      'functions': {'a': spec['a'], 'b': spec['b']}, 'sources': sides,
                      'split': 'both sides train; nothing held out (Chang, 2026-10-07)'})
    return pairs


def select(args):
    rows = problems()
    units = [parse_problem(row) for row in rows]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        checks = list(pool.map(check_build, units))
    tools = toolchain()
    entries, train = [], []
    for row, unit, (error, test_error) in zip(rows, units, checks):
        tier, reason = classify(unit.header)
        usable = error is None and test_error is None
        side = 'train' if usable else 'unused'
        if side == 'train':
            train.append(row['task_id'])
        entries.append({'task_id': row['task_id'], 'entry_point': row['entry_point'], 'function': unit.name,
                        'signature': unit.header, 'tier': tier, 'tier_reason': reason,
                        'builds_o0': error is None, 'first_error': error,
                        'tests_build_o0': test_error is None, 'tests_first_error': test_error,
                        'test_cases': len(split_tests(unit.tests, unit.name)[1]),
                        'split': side, 'dropped_imports': unit.dropped_uses})
    tiers = {t: sum(e['tier'] == t for e in entries) for t in 'ABCD'}
    document = {
        'format': 'rlcrafter.rust-corpus-selection.v1', 'created_at': now(),
        'source': {k: read(RAW_RECEIPT)[k] for k in ('dataset', 'config', 'split', 'rows', 'path', 'fetched_at')},
        'toolchain': {k: tools[k] for k in ('rustc', 'commit_hash', 'llvm')},
        'tier_definitions': TIER_DEFINITIONS,
        'tier_rule': 'from the target `fn` header: D if any type names HashMap/HashSet/BTreeMap/BTreeSet/Option or '
                     'is a tuple; else C if a parameter is Vec/String/Box by value or the return type names '
                     'Vec/String/Box; else B if any type is a reference, slice, raw pointer or trait object; '
                     'else A (every type a scalar)',
        'dropped_imports': [f'use {crate}' for crate in CRATES],
        'build_check': 'O0 builds, with the binary flags of DESIGN 5 item 2, of the input program (target '
                       '#[inline(never)], main = black_box(<target> as usize)) and of the test program (the same '
                       'source, the test module without cfg(test)/test attributes, main calling every test)',
        'train_rule': 'every problem whose input and test programs both build, every tier, nothing held out '
                      '(Chang, 2026-10-07: "prepare all humaneval data, do not split training/held out")',
        'held_out_split': None,
        'batch': {'functions': 8, 'seed': BATCH_SEED,
                  'rule': 'TRAIN functions built at all four levels, sorted by source id, shuffled with the seed, '
                          'dealt 8 source functions per batch with all four levels; final short batch kept'},
        'counts': {'problems': len(entries), 'tiers': tiers, 'builds_o0': sum(e['builds_o0'] for e in entries),
                   'tests_build_o0': sum(e['tests_build_o0'] for e in entries), 'train': len(train),
                   'train_tiers': {t: sum(e['tier'] == t and e['split'] == 'train' for e in entries) for t in 'ABCD'},
                   'held_out': 0},
        'train': train,
        'held_out': [],
        'problems': entries,
        'witnesses': witness_pairs(),
    }
    def content(doc: dict) -> dict:
        """The selection without its timestamps: the raw file's sha256 identifies the rows, not the
        time it was fetched, so a re-fetch of the same bytes leaves the selection unchanged."""
        doc = json.loads(json.dumps({k: v for k, v in doc.items() if k != 'created_at'}))
        doc['source'] = {k: v for k, v in doc.get('source', {}).items() if k != 'fetched_at'}
        return doc
    unchanged = SELECTION.exists() and content(read(SELECTION)) == content(document)
    if unchanged:
        print(f'select: {relative(SELECTION)} unchanged')
    else:
        write(SELECTION, document)
    counts = document['counts']
    print(f"select: tiers {tiers}; {counts['builds_o0']}/{len(entries)} input programs and "
          f"{counts['tests_build_o0']}/{len(entries)} test programs build at O0; train {len(train)} "
          f"{counts['train_tiers']}; nothing held out")
    for e in entries:
        if e['first_error'] or e['tests_first_error']:
            what = 'input program' if e['first_error'] else 'test program'
            print(f"select: {e['task_id']} (tier {e['tier']}, {e['split']}) {what} does not build: "
                  f"{e['first_error'] or e['tests_first_error']}")
    return document


# --------------------------------------------------------------------------
# build


def build(args):
    selection = read(SELECTION)
    rows = {row['task_id']: row for row in problems()}
    mask = Mask()
    tools = toolchain()
    jobs = []
    for e in selection['problems']:
        if e['split'] != 'train' or (args.tier and e['tier'] not in args.tier):
            continue
        if args.problem and e['task_id'] not in args.problem:
            continue
        unit = parse_problem(rows[e['task_id']])
        unit.tier = e['tier']
        jobs.append((unit, mask(unit.original), 'train', {}))
    mask.save()
    print(f'build: {len(jobs)} problems x {len(LEVELS)} levels', flush=True)
    built, refused = build_all(jobs, 'humaneval', tools, args.jobs, args.force)
    counts = publish('humaneval', tools)
    summary_path = PRIVATE / 'BUILD.humaneval.json'
    previous = read(summary_path) if summary_path.exists() else {'refused': [], 'attempted': []}
    attempted = {unit.source_id for unit, *_ in jobs}
    complete = receipts_of('humaneval')
    built_ids = sorted((r['o0']['source_id'] for r in complete.values()), key=lambda s: int(s.split('/')[1]))
    refused_all = [r for r in previous['refused'] if r['source_id'] not in attempted] + refused
    summary = {'finished_at': now(), 'attempted': sorted(attempted | set(previous['attempted']),
                                                         key=lambda s: int(s.split('/')[1])),
               'built': built_ids, 'refused': sorted(refused_all, key=lambda r: int(r['source_id'].split('/')[1])),
               'built_per_level': {level: sum(level in r for r in complete.values()) for level in LEVELS},
               'counts': counts, 'rustc': tools['rustc'],
               'overflow_checks': {level: tools['levels'][level]['overflow_checks'] for level in LEVELS}}
    write(summary_path, summary, private=True)
    print(f"build: {len(built)} built, {len(refused)} excluded this run; published train "
          f"{counts['train']['functions_or_units']} (nothing held out)")
    return summary


# --------------------------------------------------------------------------
# batch


def batch(args):
    from rlcrafter.reader.capstone_input import COLUMNS, CACHE_FORMAT
    from rlcrafter.reader.loader import load_asm
    from rlcrafter.limits import get as get_limit

    size = args.batch_size or get_limit('learning.batch_functions')
    if size < 1:
        raise SystemExit('--batch-size must be positive')
    dataset, public = args.dataset, OUT / args.dataset
    seed = read(SELECTION)['batch']['seed']
    train = {m: r for m, r in receipts_of(dataset).items() if r['o0']['split'] == 'train'}
    if not train:
        raise SystemExit(f'{dataset}: no TRAIN function is built at all four levels')
    order = sorted(train, key=lambda m: train[m]['o0']['source_id'])
    random.Random(seed).shuffle(order)
    batches = [order[i:i + size] for i in range(0, len(order), size)]
    stale = public / f'grouped-b{size}'
    if stale.exists():
        shutil.rmtree(stale)
    shutil.rmtree(public / f'batches-b{size}', ignore_errors=True)
    grouped, receipts = [], []
    for position, names in enumerate(batches):
        variants = [f'{name}_{level}' for name in names for level in LEVELS]
        key = 'obj_' + hashlib.sha256(('capstone-v1:' + dataset + ':' + ','.join(names)).encode()).hexdigest()[:20]
        target = public / f'grouped-b{size}' / (key + '.json.gz')
        rows = {v: train[v.rsplit('_', 1)[0]][v.rsplit('_', 1)[1]] for v in variants}
        references = PRIVATE / 'grouped-references' / dataset / f'b{size}' / key / 'references.json'
        write(references, {'format': 'rlcrafter.grouped-references.v1',
                           'note': 'one reference per variant; the variants are separate programs (each defines '
                                   'main and its own monomorphized std code) and are not linked into one module',
                           'references': {v: {'llvm_ir': r['reference'], 'bitcode': r['reference_bitcode']}
                                          for v, r in rows.items()}}, private=True)
        facts, sources, next_identity, machine = [], {}, len(variants), None
        for binary_identity, variant in enumerate(variants):
            row = rows[variant]
            with gzip.open(row['facts'], 'rt', encoding='utf-8') as stream:
                document = json.load(stream)
            machine = document['machine']
            remap = {}
            for fact in document['facts']:
                if fact[0] == 'capstone_instruction':
                    remap[fact[2]] = next_identity
                    next_identity += 1
            for relation, *values in document['facts']:
                values = [binary_identity if column == 'binary' else remap[value] if column == 'instruction' else value
                          for column, value in zip(COLUMNS[relation], values)]
                if relation == 'capstone_binary':
                    values[1] = variant
                facts.append([relation, *values])
            sources[row['facts']] = {'path': row['facts']}
            for bound in document['sources']:
                sources[bound['path']] = bound
        compressed(target, {'format': CACHE_FORMAT, 'frontend': 'asm', 'source': str(target.resolve()),
                            'machine': machine, 'sources': list(sources.values()),
                            'reference': binding(references), 'facts': facts,
                            'schema': {k: list(v) for k, v in COLUMNS.items()}})
        loaded = load_asm(target)
        if set(loaded.function_identities) != set(variants):
            raise SystemExit('grouping changed raw binary sample membership')
        del loaded, facts
        standalone = public / f'batches-b{size}' / (key + '.json')
        write(standalone, {'format': 'ink.asm.batch.v1', 'dataset': dataset, 'name': key, 'position': position,
                           'builds': [{'label': v, 'function': rows[v]['function'], 'module': rows[v]['facts'],
                                       'level': rows[v]['level']}
                                      for v in variants]})
        groups = {name: {level: f'{name}_{level}' for level in LEVELS} for name in names}
        grouped.append({'name': key, 'module': str(target.resolve()), 'learn': variants,
                        'source_functions': names, 'function_levels': {v: v.rsplit('_', 1)[1] for v in variants},
                        'example_groups': {key: groups}, 'position': position, 'worker': 0, 'level': 'all'})
        receipts.append({'module': str(target.resolve()), 'learn': variants,
                         'standalone': binding(standalone), 'reference': binding(references),
                         'inputs': [{'path': rows[v]['facts']} for v in variants]})
        print(f'{dataset}: grouped {position + 1}/{len(batches)}, {len(names)} source functions / '
              f'{len(variants)} raw ELFs', flush=True)
    manifest = public / 'tests' / 'MANIFEST.json'
    available = [m for m in order if m in read(manifest)['functions']]
    tests = {'instrument': 'shipped_tests', 'directory': str((public / 'tests').resolve()),
             'source': f'{dataset}_rust_tests',
             'testable_train_inputs': len(available) * len(LEVELS), 'available_functions': len(available)}
    layout = {'stride': 1, 'workers': 1, 'positions': len(grouped), 'round_origin': 0,
              'rounds_per_cycle': len(grouped), 'functions_per_batch': size, 'variants_per_batch': size * len(LEVELS),
              'batch_sizes': list(map(len, batches)), 'unique_train_functions': len(order), 'padding_functions': [],
              'seed': seed, 'rule': 'one corpus pass; all four variants per function; retain final short batch'}
    corpus_path = public / f'corpus.b{size}.json'
    write(corpus_path, {'form': 'plain', 'frontend': 'asm', 'input_format': 'stripped ELF; raw Capstone detail',
                        'sample_unit': 'function_all_optimization_levels', 'optimization': 'O0-O3',
                        'layout': layout, 'objects': grouped, 'tests': tests, 'learning_authorized': False})
    prepared = read(public / 'PREPARED.json')
    write(public / f'PREPARED.b{size}.json', {
        'dataset': dataset, 'frontend': 'asm', 'cache_format': CACHE_FORMAT, 'corpus': str(corpus_path),
        'train': len(order), 'validation': 0,
        'function_level_pairs': len(order) * len(LEVELS), 'optimization_levels': list(LEVELS), 'layout': layout,
        'sample_unit': 'function_all_optimization_levels', 'capstone_only': True, 'learning_authorized': False,
        'learners_launched': False, 'tests': tests['directory'],
        'standalone_batches': str((public / f'batches-b{size}').resolve()),
        'readability_reference': str((PRIVATE / 'readability' / dataset / 'MANIFEST.json').resolve())})
    write(PRIVATE / f'GROUPING.{dataset}.json', receipts, private=True)
    bindings()
    print(f'batch: {dataset}: {len(grouped)} batches {layout["batch_sizes"]} -> {relative(corpus_path)}')
    return layout


# --------------------------------------------------------------------------
# witnesses


# One row per pair (DESIGN 6.3.1). `mir` lists patterns that must all occur
# in the target's own body in the O0 `--emit=mir` text; `{name}` stands for
# the target's name. datasets/witnesses/README.md shows the same table.
WITNESSES = [
    {'pair': 'wrapping_mix', 'tier': 'A', 'a': 'wrapping_mix', 'b': 'wrapping_checksum',
     'construct': 'explicit wrapping_add/wrapping_mul beside checked +',
     'mir': [r'AddWithOverflow\(', r'::wrapping_add\(', r'::wrapping_mul\(']},
    {'pair': 'saturate_f64', 'tier': 'A', 'a': 'saturate_f64', 'b': 'to_channel',
     'construct': 'float-to-int saturating `as`', 'mir': [r'\(FloatToInt\)']},
    {'pair': 'widen_mix', 'tier': 'A', 'a': 'widen_mix', 'b': 'pack_widths',
     'construct': 'sign- and zero-extending casts, widths below 64', 'mir': [r'\(IntToInt\)']},
    {'pair': 'div_rem', 'tier': 'A', 'a': 'div_rem', 'b': 'split_amount',
     'construct': 'division and remainder checks (MIN / -1), a tuple return',
     'mir': [r'attempt to divide `\{\}` by zero', r'attempt to compute `\{\} / \{\}`, which would overflow',
             r'attempt to calculate the remainder']},
    {'pair': 'shift_mask', 'tier': 'A', 'a': 'shift_mask', 'b': 'rotate_bits',
     'construct': 'shift-amount checks, bit operators, `!` as bitwise not',
     'mir': [r'attempt to shift (left|right) by `\{\}`, which would overflow', r'= Not\(']},
    {'pair': 'clamp3', 'tier': 'A', 'a': 'clamp3', 'b': 'median3',
     'construct': '`min`/`max` method calls lowered to `cmov`', 'mir': [r'as Ord>::max\(', r'as Ord>::min\(']},
    {'pair': 'collatz_steps', 'tier': 'A', 'a': 'collatz_steps', 'b': 'find_run',
     'construct': '`while` with an early `return`', 'mir': [r'switchInt\(', r'goto -> bb\d+;', r'return;']},
    {'pair': 'gcd_rec', 'tier': 'A', 'a': 'gcd_rec', 'b': 'pow_mod',
     'construct': 'recursion', 'mir': [r'= {name}\(']},
    {'pair': 'digit_class', 'tier': 'A', 'a': 'digit_class', 'b': 'month_days',
     'construct': '`match` on integer ranges and `|` patterns', 'mir': [r'switchInt\(']},
    {'pair': 'array_sum', 'tier': 'A', 'a': 'array_sum', 'b': 'weighted_sum',
     'construct': 'a fixed-size array by value (copy semantics, no decay)', 'mir': [r'_1: \[[iu]\d+; \d+\]']},
    {'pair': 'color_code', 'tier': 'A', 'a': 'color_code', 'b': 'turn_cost',
     'construct': 'a fieldless `#[repr(u8)]` enum with custom discriminants', 'mir': [r'discriminant\(']},
    {'pair': 'raw_sum', 'tier': 'A', 'a': 'raw_sum', 'b': 'raw_count',
     'construct': '`unsafe` raw-pointer reads with `.add()`', 'mir': [r'\*const [iu]\d+', r'\(\*_\d+\)']},
    {'pair': 'raw_fill', 'tier': 'A', 'a': 'raw_fill', 'b': 'raw_copy_rev',
     'construct': '`unsafe` raw-pointer writes', 'mir': [r'\*mut [iu]\d+', r'\(\*_\d+\) = ']},
    {'pair': 'bump_counter', 'tier': 'A', 'a': 'bump_counter', 'b': 'record_max',
     'construct': 'a `static mut` read and write inside `unsafe`', 'mir': [r'const \{alloc\d+: \*mut [iu]\d+\}']},
    {'pair': 'sum_for', 'tier': 'B', 'a': 'sum_for', 'b': 'count_rises',
     'construct': '`for` over a range with bounds checks',
     'mir': [r'Range<usize> as Iterator>::next', r'index out of bounds']},
    {'pair': 'sum_iter', 'tier': 'B', 'a': 'sum_iter', 'b': 'count_rises_iter',
     'construct': 'the `sum_for` pair as iterator chains (the idiom choice is a readability difference)',
     'mir': [r'as Iterator>::']},
    {'pair': 'nested_search', 'tier': 'B/D', 'a': 'nested_search', 'b': 'first_pair_sum',
     'construct': 'labeled `break`/`continue`, `Option` of a tuple',
     'mir': [r'Option::<\(usize, usize\)>::Some\(', r'goto -> bb\d+;']},
    {'pair': 'find_byte', 'tier': 'B/D', 'a': 'find_byte', 'b': 'last_space',
     'construct': '`Some`/`None` construction, the niche-free `Option<usize>` layout',
     'mir': [r'Option::<usize>::Some\(', r'Option::<usize>::None']},
    {'pair': 'checked_get', 'tier': 'B/D', 'a': 'checked_get', 'b': 'parse_hex_digit',
     'construct': '`Result` with a user error enum', 'mir': [r'Result::<[^>]+>::Err\(', r'Result::<[^>]+>::Ok\(']},
    {'pair': 'sum_at', 'tier': 'B/D', 'a': 'sum_at', 'b': 'parse_hex_word',
     'construct': 'the `?` operator over the previous function',
     'mir': [r'as Try>::branch\(', r'as FromResidual<.*>>::from_residual\(']},
    {'pair': 'shape_area', 'tier': 'D', 'a': 'shape_area', 'b': 'command_cost',
     'construct': 'a data-carrying user enum, `match` with bindings, variant layouts',
     'mir': [r'discriminant\(', r'switchInt\(', r' as \w+\)\.\d+: ']},
    {'pair': 'point_dist2', 'tier': 'B', 'a': 'point_dist2', 'b': 'rect_contains',
     'construct': 'a `#[repr(C)]` struct by reference', 'mir': [r'\(\(\*_\d+\)\.\d+: [iu]\d+\)']},
    {'pair': 'record_key', 'tier': 'B', 'a': 'record_key', 'b': 'packet_score',
     'construct': 'a default-repr struct whose fields rustc reorders',
     'mir': [r'\(\(\*_1\)\.\d+: u8\)', r'\(\(\*_1\)\.\d+: u16\)']},
    {'pair': 'count_char', 'tier': 'B', 'a': 'count_char', 'b': 'vowel_weight',
     'construct': '`&str` as pointer and length, `chars()` UTF-8 decoding, a `char`',
     'mir': [r'str>::chars\(', r"Chars<'_> as Iterator>::next", r': char']},
    {'pair': 'fill_pattern', 'tier': 'B', 'a': 'fill_pattern', 'b': 'clamp_in_place',
     'construct': '`&mut [T]` writes through a fat pointer', 'mir': [r'_1: &mut \[[iu]\d+\]']},
    {'pair': 'log_total', 'tier': 'B', 'a': 'log_total', 'b': 'log_max',
     'construct': '`println!` with format arguments (`Arguments` and `_print`)',
     # rustc 1.8x spells `= _print(` and `Arguments::<'_>::new_v1`; 1.99 `std::io::_print(` and `Arguments::<'_>::new::<N, M>`.
     'mir': [r'(= |::)_print\(', r"Arguments::<'_>::new(_v1|::<\d+, \d+>)"]},
    {'pair': 'greet_len', 'tier': 'C', 'a': 'greet_len', 'b': 'label_width',
     'construct': '`format!` building a `String` that is dropped (resource release)',
     'mir': [r'= format\(', r'drop\(_\d+\)']},
    {'pair': 'has_prefix', 'tier': 'C', 'a': 'has_prefix', 'b': 'sum_prefix',
     'construct': 'deref coercion from `&String` to `&str` (`&Vec<T>` to `&[T]` in b)',
     'mir': [r'as Deref>::deref\(']},
    {'pair': 'reverse_words', 'tier': 'C', 'a': 'reverse_words', 'b': 'sorted_csv',
     'construct': 'a returned `String` (sret) built from a `Vec<&str>`', 'mir': [r'Vec<&str>', r'-> String']},
]


def witness_unit(spec: dict, side: str) -> Unit:
    path = WITNESS_SOURCES / spec['pair'] / f'{side}.rs'
    text = path.read_text(encoding='utf-8')
    modules = [it for it in items(text) if it.kind == 'mod' and it.name == 'tests']
    if len(modules) != 1:
        raise ValueError(f'{relative(path)}: expected one `pub mod tests`')
    module = modules[0]
    rest = (text[:module.start].rstrip() + '\n' + text[module.end:]).strip() + '\n'
    name = spec[side]
    targets = [it for it in items(rest) if it.kind == 'fn' and it.name == name]
    if len(targets) != 1:
        raise ValueError(f'{relative(path)}: expected one `fn {name}`')
    header = ' '.join(rest[targets[0].keyword:body_open(rest, targets[0])].split())
    uses = [rest[it.start:it.end] for it in items(rest) if it.kind == 'use']
    unit = Unit(f"witness:{spec['pair']}/{side}", f"witness_{spec['pair']}_{side}", name, rest, header,
                text[module.start:module.end], uses, [], entry_point=name)
    unit.tier = spec['tier']
    return unit


def mir_body(text: str, name: str) -> str | None:
    """The target's own body in `--emit=mir` text."""
    match = re.search(r'(?m)^(?:unsafe )?fn ' + re.escape(name) + r'\(.*\{$', text)
    if not match:
        return None
    end = re.compile(r'(?m)^\}$').search(text, match.end())
    return text[match.start():end.end() if end else len(text)]


def admission(spec: dict, side: str, receipts: dict) -> dict:
    """DESIGN 6.3.1's mechanical checks for one witness."""
    path = WITNESS_SOURCES / spec['pair'] / f'{side}.rs'
    result = {'source': relative(path), 'function': spec[side], 'levels_built': sorted(receipts),
              'tests_pass': sorted(level for level, r in receipts.items()
                                   if r['native_tests']['passed'] == len(r['native_tests']['cases'])),
              'cases': len(receipts['o0']['native_tests']['cases']) if 'o0' in receipts else 0}
    with tempfile.TemporaryDirectory(prefix='rlcrafter-witness-') as work:
        fmt = run(['rustup', 'run', TOOLCHAIN, 'rustfmt', '--edition', EDITION, '--check', path])
        result['rustfmt'] = 'clean' if fmt.returncode == 0 and not fmt.stdout.strip() else \
            (fmt.stdout or fmt.stderr).strip()[:400]
        lint = run(['rustup', 'run', TOOLCHAIN, 'clippy-driver', '--edition', EDITION, '--crate-type', 'lib',
                    '--emit=metadata', '--out-dir', work, path])
        notes = [line for line in lint.stderr.splitlines() if line.startswith(('warning', 'error'))]
        result['clippy'] = 'clean' if lint.returncode == 0 and not notes else notes[:6]
    mir_text = Path(receipts['o0']['reference_mir']['path']).read_text(encoding='utf-8') if 'o0' in receipts else ''
    body = mir_body(mir_text, spec[side]) or ''
    result['mir'] = {p: bool(re.search(p.replace('{name}', re.escape(spec[side])), body)) for p in spec['mir']}
    result['admitted'] = (len(result['levels_built']) == len(LEVELS) and len(result['tests_pass']) == len(LEVELS)
                          and result['cases'] >= 8 and result['rustfmt'] == 'clean' and result['clippy'] == 'clean'
                          and bool(body) and all(result['mir'].values()))
    return result


def witnesses(args):
    selected = [s for s in WITNESSES if not args.only or s['pair'] in args.only]
    unknown = set(args.only or ()) - {s['pair'] for s in WITNESSES}
    if unknown:
        raise SystemExit(f'unknown witness pair(s): {", ".join(sorted(unknown))}')
    mask = Mask()
    tools = toolchain()
    jobs, missing = [], []
    for spec in selected:
        for side, split in (('a', 'train'), ('b', 'train')):  # nothing held out (Chang, 2026-10-07)
            if not (WITNESS_SOURCES / spec['pair'] / f'{side}.rs').exists():
                missing.append(f"{spec['pair']}/{side}")
                continue
            unit = witness_unit(spec, side)
            jobs.append((unit, mask(unit.original), split, {'witness': spec['pair'], 'side': side}))
    mask.save()
    print(f'witnesses: {len(jobs)} functions x {len(LEVELS)} levels', flush=True)
    built, refused = build_all(jobs, 'witnesses', tools, args.jobs, args.force)
    counts = publish('witnesses', tools)
    report = {'finished_at': now(), 'missing': missing, 'refused': refused, 'counts': counts}
    if args.check:
        rows = []
        for unit, masked, _split, extra in jobs:
            spec = next(s for s in WITNESSES if s['pair'] == extra['witness'])
            row = {'pair': spec['pair'], 'side': extra['side'], 'tier': spec['tier'],
                   **admission(spec, extra['side'], built.get(masked, {}))}
            refusal = next((r for r in refused if r['source_id'] == unit.source_id), None)
            failed = [k for k in ('rustfmt', 'clippy') if row[k] != 'clean']
            failed += [f'mir {p}' for p, ok in row['mir'].items() if not ok]
            if refusal:
                row['refused'] = refusal
                failed.insert(0, f"{refusal['level']} {refusal['stage']}: {refusal['error']}")
            rows.append(row)
            print(f"witnesses: {spec['pair']}/{extra['side']} {'admitted' if row['admitted'] else 'NOT ADMITTED'}"
                  + (f" ({'; '.join(failed)})" if failed else ''), flush=True)
        report['admission'] = rows
        report['admitted'] = sum(r['admitted'] for r in rows)
        report['tools'] = {'rustfmt': run(['rustup', 'run', TOOLCHAIN, 'rustfmt', '--version']).stdout.strip(),
                           'clippy': run(['rustup', 'run', TOOLCHAIN, 'clippy-driver', '--version']).stdout.strip()}
        write(OUT / 'witnesses' / 'ADMISSION.json', report)
    write(PRIVATE / 'BUILD.witnesses.json', report, private=True)
    print(f"witnesses: {len(built)} built, {len(refused)} excluded, {len(missing)} missing sources"
          + (f"; {report['admitted']}/{len(jobs)} admitted" if args.check else ''))
    if args.check and (missing or report['admitted'] != len(jobs)):
        raise SystemExit(1)
    return report


# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# oxidizer: the harness's own ground truth per record and level (DESIGN 18)


def oxidizer(args):
    """Oxidizer-eval's ground truth for every built record at every level, through the harness's
    own tools inside the toolchain image: its rustc-driver parser over the record's program (its
    keys rebased to /src, the path the DWARF names), its DWARF parser over the unstripped build,
    its merge; the record then names the directory per level (`levels.<level>.oxidizer`).
    Refusals are by name: not inside the image, a merge that lost the target, a driver failure."""
    from concurrent.futures import ThreadPoolExecutor
    from rlcrafter.oracle.oxidizer_eval import OxidizerEvalError, _run_driver, available, receipt as runner_receipt

    ok, detail = available()
    if not ok:
        raise SystemExit(f'oxidizer: {detail}')
    datasets = args.dataset or ['humaneval', 'witnesses']
    jobs = []
    for dataset in datasets:
        for masked, levels in receipts_of(dataset).items():
            for level, rec in levels.items():
                jobs.append((dataset, masked, level, rec))
    print(f'oxidizer: {len(jobs)} record levels of {", ".join(datasets)} through {detail}', flush=True)

    def one(job):
        dataset, masked, level, rec = job
        out_dir = PRIVATE / 'oxidizer' / dataset / level / masked
        entry = int(rec['entry'])
        function_file = out_dir / 'functions' / f'{entry:x}.json'
        if function_file.exists() and (out_dir / 'symbols.json').exists() and not args.force:
            return dataset, masked, level, str(out_dir), ''
        program_dir = Path(rec['program']).parent
        original = Path(rec['original_binary'])
        if not original.is_file():
            return dataset, masked, level, '', f'no unstripped build at {original}'
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        try:
            _run_driver(['ground-truth', str(program_dir), EDITION, str(original), str(out_dir), REMAPPED])
        except OxidizerEvalError as error:
            return dataset, masked, level, '', str(error)
        if not function_file.exists():
            index = read(out_dir / 'index.json') if (out_dir / 'index.json').exists() else {}
            found = ', '.join(f"{a}:{v.get('name')}" for a, v in (index.get('functions') or {}).items()) or 'none'
            return dataset, masked, level, '', (f'the merge kept no function at the entry {entry:#x} '
                                              f'({index.get("source_functions")} parsed, {index.get("dwarf_functions")} in DWARF, '
                                              f'merged: {found})')
        return dataset, masked, level, str(out_dir), ''

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(one, jobs))
    prepared, refused = {}, []
    for dataset, masked, level, out_dir, why in results:
        if why:
            refused.append({'dataset': dataset, 'function': masked, 'level': level, 'why': why})
            print(f'oxidizer: {dataset}/{masked} {level}: NOT PREPARED, {why}', flush=True)
        else:
            prepared.setdefault((dataset, masked), {})[level] = out_dir
    for (dataset, masked), levels in prepared.items():
        path = test_record_path(dataset, masked)
        record = read(path)
        for level, out_dir in levels.items():
            record['levels'][level]['oxidizer'] = out_dir
        write(path, record)
    for dataset in datasets:
        rows = [r for r in refused if r['dataset'] == dataset]
        done = sum(len(v) for (d, _), v in prepared.items() if d == dataset)
        write(OUT / dataset / 'OXIDIZER.json', {
            'finished_at': now(), 'runner': runner_receipt(), 'prepared_record_levels': done,
            'refused': rows, 'edition': EDITION, 'remapped_source': REMAPPED,
            'layout': 'private/oxidizer/<dataset>/<level>/<function>/{functions/<addr>.json, symbols.json, index.json}',
        })
        print(f'oxidizer: {dataset}: {done} record levels prepared, {len(rows)} refused', flush=True)


def main():
    global OUT, PRIVATE
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', type=Path, default=OUT,
                        help='corpus root (default datasets/rust); its private/ holds the salt and the map')
    commands = parser.add_subparsers(dest='command', required=True)
    jobs = max(1, min(32, os.cpu_count() or 1))
    p = commands.add_parser('fetch', help='download the HumanEvalPack Rust split')
    p.add_argument('--refresh', action='store_true', help='download again even if a receipt exists')
    p = commands.add_parser('select', help='tiers, held-out split, SELECTION.json')
    p.add_argument('--jobs', type=int, default=jobs)
    p = commands.add_parser('build', help='build, strip, verify and decode the selected problems')
    p.add_argument('--tier', action='append', choices=tuple('ABCD'))
    p.add_argument('--problem', action='append', help='a task id such as Rust/13; repeatable')
    p.add_argument('--jobs', type=int, default=jobs)
    p.add_argument('--force', action='store_true', help='rebuild variants whose receipts are current')
    p = commands.add_parser('batch', help='deal TRAIN into batches of source functions at four levels')
    p.add_argument('--dataset', default='humaneval', choices=('humaneval', 'witnesses'))
    p.add_argument('--batch-size', type=int, default=0, help='default: learning.batch_functions in limits.yaml')
    p = commands.add_parser('witnesses', help='build the witness pairs; --check runs admission')
    p.add_argument('--only', action='append', help='a witness pair name; repeatable')
    p.add_argument('--check', action='store_true')
    p.add_argument('--jobs', type=int, default=jobs)
    p.add_argument('--force', action='store_true')
    p = commands.add_parser('oxidizer', help="Oxidizer-eval's ground truth per record and level (DESIGN 18)")
    p.add_argument('--dataset', action='append', choices=('humaneval', 'witnesses'),
                   help='default: both')
    p.add_argument('--jobs', type=int, default=min(jobs, 8))
    p.add_argument('--force', action='store_true', help='regenerate ground truth that exists')
    args = parser.parse_args()
    OUT = args.out.resolve()
    PRIVATE = OUT / 'private'
    if not OUT.is_relative_to(DATASETS / 'rust'):
        parser.error('--out must be datasets/rust or a directory below it (git-ignored)')
    {'fetch': fetch, 'select': select, 'build': build, 'batch': batch, 'witnesses': witnesses,
     'oxidizer': oxidizer}[args.command](args)


if __name__ == '__main__':
    main()
