"""The pinned toolchain's dynamic std, indexed by name.

Language knowledge, not evidence about a program (README.md beside this
file). The relation a later milestone publishes from this index:

    library_function(library, function, name, symbol)

    library   "std": the toolchain's libstd-<hash>.so, which links core,
              alloc and std (and their private dependencies) into one shared
              object; an input's PLT calls into std land there;
    function  the function's identity in that library, its address in the
              shared object, so symbols folded onto one body share it;
    name      the demangled path without the hash, for example
              core::panicking::panic_bounds_check;
    symbol    the exported symbol as linked.

DESIGN.md 8.3 item 1 names the fourth column Signature. The dynamic symbol
table carries no signature, so this first cut publishes the symbol; a
signature column waits for a reader of the rlib metadata or debuginfo.

The index file, ``datasets/rust/library/std-<toolchain>.json`` (git-ignored),
holds one row per exported function symbol, ``(library, symbol, demangled,
address, size)``, and a receipt: the toolchain, the shared object's path and
SHA-256, the lister, the demanglers and the counts. ``load_library`` reads it
back as ``library_function`` rows and refuses, by name, a file of another
format or one whose shared object changed after it was built.

Build, from the repository root::

    PYTHONPATH=. python -m rlcrafter.library.std_index [--toolchain <rustup name>] [--output PATH]

Demangling: the legacy scheme (``_ZN``, length-prefixed path segments, a
final ``17h<16 hex>`` hash segment, ``E``) is decoded here as rustc-demangle
prints it without the hash. v0 symbols (``_R...``) go to ``rustfilt`` when it
is installed, else to the toolchain's ``llvm-cxxfilt`` (see ``v0_demangler``);
with neither they keep their mangled name and are counted. A symbol
in neither scheme (``__rust_alloc``, ``rust_eh_personality``) is its own name.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unicodedata


FORMAT = 'rlcrafter.library.std-index.v1'
COLUMNS = {'library_function': ('library', 'function', 'name', 'symbol')}
ROW = ('library', 'symbol', 'demangled', 'address', 'size')
LIBRARY = 'std'
from ..toolchain import rust_toolchain

TOOLCHAIN = rust_toolchain()
TARGET = 'x86_64-unknown-linux-gnu'
ROOT = Path(__file__).resolve().parents[2]


class LibraryError(ValueError):
    """The library index could not be built or read without guessing."""


def default_output(toolchain: str = TOOLCHAIN) -> Path:
    return ROOT / 'datasets' / 'rust' / 'library' / f'std-{toolchain}.json'


def _run(command: list[str], stdin: str | None = None) -> str:
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LibraryError(f'{command[0]}: {error}') from error
    if done.returncode:
        raise LibraryError(f'{" ".join(command)} exited with status {done.returncode}: '
                           f'{done.stderr.strip()[:400]}')
    return done.stdout


def toolchain_receipt(toolchain: str) -> dict[str, str]:
    """rustc's own account of the pinned toolchain."""
    lines = _run(['rustup', 'run', toolchain, 'rustc', '--version', '--verbose']).splitlines()
    fields = dict(line.split(': ', 1) for line in lines[1:] if ': ' in line)
    return {'toolchain': toolchain, 'rustc': lines[0] if lines else '',
            'commit': fields.get('commit-hash', ''), 'llvm': fields.get('LLVM version', ''),
            'host': fields.get('host', '')}


def find_libstd(sysroot: Path) -> Path:
    directory = sysroot / 'lib' / 'rustlib' / TARGET / 'lib'
    found = sorted(directory.glob('libstd-*.so'))
    if len(found) != 1:
        raise LibraryError(f'{directory}: expected exactly one libstd-*.so, found {len(found)}')
    return found[0]


# readelf --dyn-syms --wide: "Num: Value Size Type Bind Vis [other] Ndx Name".
_DYNSYM = re.compile(r'\s*\d+:\s+([0-9a-fA-F]+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(?:\[[^\]]*\]\s+)?(\S+)\s+(\S+)')


def exported_functions(shared_object: Path) -> list[tuple[str, int, int]]:
    """(symbol, address, size) of every function the shared object exports.

    Its .dynsym entries that are defined (not UND), typed FUNC or IFUNC,
    bound GLOBAL or WEAK and visible (DEFAULT or PROTECTED); sorted by
    address, then symbol.
    """
    found: dict[str, tuple[int, int]] = {}
    for line in _run(['readelf', '--dyn-syms', '--wide', str(shared_object)]).splitlines():
        match = _DYNSYM.match(line)
        if not match:
            continue
        value, size, kind, bind, visibility, index, name = match.groups()
        if (kind not in {'FUNC', 'IFUNC'} or index == 'UND' or bind not in {'GLOBAL', 'WEAK'}
                or visibility not in {'DEFAULT', 'PROTECTED'}):
            continue
        symbol = name.split('@', 1)[0]
        if symbol in found:
            raise LibraryError(f'{shared_object}: symbol {symbol} is exported twice')
        found[symbol] = (int(value, 16), int(size, 0))
    if not found:
        raise LibraryError(f'{shared_object}: readelf listed no exported function')
    return sorted(((symbol, address, size) for symbol, (address, size) in found.items()),
                  key=lambda row: (row[1], row[0]))


# rustc's legacy escapes (rustc_symbol_mangling/src/legacy.rs), as
# rustc-demangle reverses them; $uXX$ is a code point.
_LEGACY_ESCAPES = {'SP': '@', 'BP': '*', 'RF': '&', 'LT': '<', 'GT': '>',
                   'LP': '(', 'RP': ')', 'C': ','}
_HEX = frozenset('0123456789abcdef')


def _code_point(digits: str) -> str | None:
    value = int(digits, 16)
    if value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
        return None
    character = chr(value)
    return None if unicodedata.category(character) == 'Cc' else character


def _legacy_segment(text: str) -> str:
    if text.startswith('_$'):
        text = text[1:]
    out = []
    while text:
        if text.startswith('.'):
            double = text[1:2] == '.'
            out.append('::' if double else '.')
            text = text[2 if double else 1:]
        elif text.startswith('$'):
            end = text.find('$', 1)
            if end < 0:
                break
            escape = text[1:end]
            if escape in _LEGACY_ESCAPES:
                out.append(_LEGACY_ESCAPES[escape])
            elif (escape[:1] == 'u' and len(escape) > 1 and set(escape[1:]) <= _HEX
                  and (character := _code_point(escape[1:])) is not None):
                out.append(character)
            else:
                break
            text = text[end + 1:]
        else:
            stop = min(i for i in (text.find('$'), text.find('.'), len(text)) if i >= 0)
            if stop == len(text):
                break
            out.append(text[:stop])
            text = text[stop:]
    out.append(text)
    return ''.join(out)


def demangle_legacy(symbol: str) -> str | None:
    """A legacy-mangled symbol as rustc-demangle prints it without the hash.

    ``_ZN``, then length-prefixed segments, then ``E``; the last segment, when
    it is ``h`` and hex digits, is the hash and is dropped; ``..`` is ``::``
    and ``$LT$``, ``$GT$``, ``$RF$``, ``$BP$``, ``$u20$``... are their
    characters. None when the symbol is not in this scheme.
    """
    if not symbol.startswith('_ZN') or not symbol.isascii():
        return None
    inner, position, segments = symbol[3:], 0, []
    while True:
        if position >= len(inner):
            return None
        if inner[position] == 'E':
            break
        end = position
        while end < len(inner) and inner[end].isdigit():
            end += 1
        if end == position:
            return None
        length = int(inner[position:end])
        if end + length > len(inner):
            return None
        segments.append(inner[end:end + length])
        position = end + length
    suffix = inner[position + 1:]
    if suffix and not suffix.startswith('.'):
        return None
    last = segments[-1] if segments else ''
    if last[:1] == 'h' and all(c in '0123456789abcdefABCDEF' for c in last[1:]):
        segments.pop()
    return '::'.join(_legacy_segment(segment) for segment in segments) or None


def is_v0(symbol: str) -> bool:
    return symbol.startswith('_R') and len(symbol) > 2 and (symbol[2].isupper() or symbol[2].isdigit())


def v0_demangler() -> tuple[str, str] | None:
    """``(tool, version)``: rustfilt when it is installed, else the toolchain's llvm-cxxfilt (LLVM's
    demangler reads Rust v0, the scheme rustc 1.97 and later mangle in); None when neither is found."""
    tool = shutil.which('rustfilt')
    if tool is not None:
        return tool, _run([tool, '--version']).strip()
    from ..toolchain import llvm_tool
    tool = llvm_tool('llvm-cxxfilt')
    if shutil.which(tool) is None:
        return None
    lines = _run([tool, '--version']).splitlines()
    detail = next((line.strip() for line in lines if 'version' in line.lower()), lines[0].strip() if lines else '')
    return tool, f'{Path(tool).name} ({detail})'


def demangle_v0(symbols: list[str]) -> tuple[dict[str, str], str | None]:
    """v0 symbols through v0_demangler(): (name by symbol, the demangler's version); a symbol the
    tool leaves as it is has no name."""
    demangler = v0_demangler()
    if demangler is None:
        return {}, None
    tool, version = demangler
    if not symbols:
        return {}, version
    output = _run([tool], stdin='\n'.join(symbols) + '\n').splitlines()
    if len(output) != len(symbols):
        raise LibraryError(f'{Path(tool).name} returned {len(output)} lines for {len(symbols)} symbols')
    return {symbol: name for symbol, name in zip(symbols, output) if name and name != symbol}, version


def build_index(toolchain: str = TOOLCHAIN, output: str | Path | None = None) -> dict:
    """Index the toolchain's libstd exports, write the index file, return its document."""
    sysroot = Path(_run(['rustup', 'run', toolchain, 'rustc', '--print', 'sysroot']).strip())
    shared_object = find_libstd(sysroot)
    data = shared_object.read_bytes()
    functions = exported_functions(shared_object)
    v0_names, v0_tool = demangle_v0([symbol for symbol, _address, _size in functions if is_v0(symbol)])
    counts = Counter(exported=len(functions), legacy=0, legacy_demangled=0, v0=0, v0_demangled=0,
                     unmangled=0)
    rows = []
    for symbol, address, size in functions:
        if symbol.startswith('_ZN'):
            name = demangle_legacy(symbol)
            counts['legacy'] += 1
            counts['legacy_demangled'] += name is not None
        elif is_v0(symbol):
            name = v0_names.get(symbol)
            counts['v0'] += 1
            counts['v0_demangled'] += name is not None
        else:
            name = symbol
            counts['unmangled'] += 1
        rows.append([LIBRARY, symbol, name or symbol, address, size])
    counts['demangled'] = counts['legacy_demangled'] + counts['v0_demangled']
    lister = _run(['readelf', '--version']).splitlines()[0]
    receipt = {
        **toolchain_receipt(toolchain), 'target': TARGET, 'sysroot': str(sysroot),
        'file': str(shared_object.relative_to(sysroot)), 'path': str(shared_object),
        'bytes': len(data),
        'lister': f'readelf --dyn-syms --wide ({lister})',
        'demangler': {'legacy': 'rlcrafter.library.std_index.demangle_legacy', 'v0': v0_tool},
        'counts': dict(counts),
    }
    document = {'format': FORMAT, 'columns': list(ROW), 'receipt': receipt, 'rows': rows}
    target = Path(output) if output is not None else default_output(toolchain)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.tmp')
    temporary.write_text(json.dumps(document, indent=1) + '\n', encoding='utf-8')
    os.replace(temporary, target)
    return document


def load_library(path: str | Path) -> tuple[tuple[str, int, str, str], ...]:
    """The index at ``path`` as library_function(library, function, name, symbol) rows."""
    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise LibraryError(f'{path}: unreadable library index: {error}') from error
    if not isinstance(document, dict) or document.get('format') != FORMAT:
        found = document.get('format') if isinstance(document, dict) else type(document).__name__
        raise LibraryError(f'{path}: expected a {FORMAT} library index, found {found!r}')
    receipt, rows = document.get('receipt'), document.get('rows')
    if document.get('columns') != list(ROW) or not isinstance(receipt, dict) or not isinstance(rows, list):
        raise LibraryError(f'{path}: a library index has columns {list(ROW)}, a receipt and rows')
    loaded, symbols = [], set()
    for row in rows:
        if (not isinstance(row, list) or len(row) != len(ROW)
                or not all(isinstance(value, str) and value for value in row[:3])
                or any(type(value) is not int or value < 0 for value in row[3:]) or row[1] in symbols):
            raise LibraryError(f'{path}: invalid or duplicate library row {row!r}')
        symbols.add(row[1])
        library, symbol, name, address, _size = row
        loaded.append((library, address, name, symbol))
    return tuple(loaded)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index the pinned toolchain's dynamic std exports.")
    parser.add_argument('--toolchain', default=TOOLCHAIN)
    parser.add_argument('--output', type=Path)
    options = parser.parse_args(argv)
    output = options.output or default_output(options.toolchain)
    try:
        document = build_index(options.toolchain, output)
    except LibraryError as error:
        print(f'std_index: {error}', file=sys.stderr)
        return 1
    receipt = document['receipt']
    counts = receipt['counts']
    print(f"{Path(receipt['file']).name} ({receipt['rustc']}): "
          f"{counts['exported']} exported functions, {counts['demangled']} demangled "
          f"(legacy {counts['legacy_demangled']}/{counts['legacy']}, v0 {counts['v0_demangled']}/{counts['v0']}, "
          f"unmangled {counts['unmangled']})")
    print(f'wrote {output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
