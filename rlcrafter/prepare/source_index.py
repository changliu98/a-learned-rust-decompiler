"""Bind preparation targets to definitions, never to short Rust method names.

Demangled names narrow the search only. An association requires a matching
DWARF source definition, or an exact export that the source preparer applied.
This module supplies reference metadata; it never publishes decompiler facts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess


class SourceBindingError(ValueError):
    pass


def symbols(binary: Path) -> list[dict]:
    """Read defined text symbols with the image's symbol tools."""
    from ..toolchain import llvm_tool
    try:
        listing = subprocess.run(['nm', '-S', '--defined-only', str(binary)],
                                 capture_output=True, text=True, check=True, timeout=180)
        rows = []
        for line in listing.stdout.splitlines():
            parts = line.split(maxsplit=3)
            if len(parts) == 4 and parts[2] in ('t', 'T'):
                rows.append(dict(address=int(parts[0], 16), size=int(parts[1], 16), symbol=parts[3]))
            elif len(parts) == 3 and parts[1] in ('t', 'T'):
                rows.append(dict(address=int(parts[0], 16), size=0, symbol=parts[2]))
        if not rows:
            return []
        demangled = subprocess.run([llvm_tool('llvm-cxxfilt')],
                                   input='\n'.join(r['symbol'] for r in rows) + '\n',
                                   capture_output=True, text=True, check=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as error:
        raise SourceBindingError(f'{binary}: symbol tools failed: {error}') from None
    names = demangled.stdout.splitlines()
    if len(names) != len(rows):
        raise SourceBindingError(f'{binary}: demangler returned {len(names)} names for {len(rows)} symbols')
    return [{**row, 'demangled': name} for row, name in zip(rows, names)]


def last_segment(demangled: str) -> str:
    s = re.sub(r'::h[0-9a-f]{16}$', '', demangled.strip())
    s = re.sub(r'(\.[A-Za-z_]+(\.\d+)?)+$', '', s)
    while s.endswith('>'):
        depth, k = 0, len(s) - 1
        while k >= 0:
            if s[k] == '>':
                depth += 1
            elif s[k] == '<':
                depth -= 1
                if depth == 0:
                    break
            k -= 1
        if k <= 0:
            break
        s = s[:k].rstrip(':')
    return s.rsplit('::', 1)[-1]


class SymbolIndex:
    def __init__(self, rows: list[dict], binary: Path):
        self.binary = Path(binary)
        self.by_symbol: dict[str, list[dict]] = {}
        self.by_last: dict[str, list[dict]] = {}
        for row in rows:
            self.by_symbol.setdefault(row['symbol'], []).append(row)
            self.by_last.setdefault(last_segment(row['demangled']), []).append(row)
        interpreter = os.environ.get('OXIDIZER_EVAL_PYTHON')
        if not interpreter:
            raise SourceBindingError('source binding needs the toolchain image and its DWARF interpreter')
        command = [interpreter, str(Path(__file__).with_name('dwarf_bindings.py')), str(self.binary)]
        try:
            result = subprocess.run(command, input=json.dumps(sorted({r['address'] for r in rows})),
                                    capture_output=True, text=True, timeout=180)
            if result.returncode:
                raise SourceBindingError(f'{self.binary}: DWARF reader failed: {result.stderr[-1500:]}')
            self.definitions = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            raise SourceBindingError(f'{self.binary}: DWARF reader unavailable: {error}') from None

    def _binding(self, row: dict, function) -> dict | None:
        symbol, address = row['symbol'], row['address']
        where = f'{self.binary}:{address:#x} ({symbol})'
        if self.definitions['symbols'].get(symbol) != address:
            raise SourceBindingError(f'{where}: ELF symbol does not name the proposed entry')
        sites = self.definitions['sites'].get(str(address), [])
        exact = [site for site in sites if site['linkage'] == symbol]
        candidates = exact or sites
        # Compiler folding may leave DWARF only for the canonical function.
        # An exact source-applied export still identifies this named alias.
        exported = function.export_name if not function.export_refused else None
        expected = (Path(function.file).as_posix(), function.line)
        positions = set()
        for site in candidates:
            file = Path(site['file']).as_posix()
            if file == expected[0] or file.endswith('/' + expected[0]):
                file = expected[0]
            positions.add((file, site['line']))
        if exported == symbol:
            status = 'verified' if positions == {expected} else 'export_alias_verified'
        else:
            if len(positions) != 1:
                raise SourceBindingError(f'{where}: source definition is absent or ambiguous '
                                         f'({len(positions)} locations); no name-only association allowed')
            if positions != {expected}:
                return None  # This is another impl's same-named method.
            status = 'verified'
        return dict(status=status, file=expected[0], line=expected[1],
                    exact_dwarf_symbol=bool(exact), dwarf_sites=candidates)

    def locate(self, function) -> list[dict]:
        if function.export_name and not function.export_refused:
            candidates = self.by_symbol.get(function.export_name, [])
        else:
            candidates = [row for row in self.by_last.get(function.name, [])
                          if re.search(rf'(^|[<\s]){re.escape(function.crate)}(\[[0-9a-f]+\])?::',
                                       row['demangled'])
                          and (function.owner is None or
                               re.search(rf'\b{re.escape(function.owner)}\b', row['demangled']))]
        hits = []
        for row in sorted(candidates, key=lambda r: (r['address'], r['symbol'])):
            binding = self._binding(row, function)
            if binding is not None:
                hits.append({**row, 'address_hex': hex(row['address']), 'source_binding': binding})
        return hits
