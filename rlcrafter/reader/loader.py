"""Stripped ELF Capstone input, and the prepared fact caches the corpus builder writes.

An ELF input exposes flat Capstone evidence only. Function and data boundaries
and symbolic references are recovered by rules.
The machine is selected from the ELF header and described in machine.py;
this file names no register, flag, mnemonic or relocation of its own.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Iterable

from ..pipeline import budget
from ..engine.provenance import Derivation
from .frontend import FrontendContext, FrontendError, FrontendResult
from .facts import AssemblyError, AssemblyFact, AssemblyModule
from .capstone_input import _DecodeCache


_SHARED_DATA = _DecodeCache(8)


def _shared_data(rows: tuple[tuple, ...], source: str) -> tuple[AssemblyFact, ...]:
    """Share immutable data evidence; each function's derived graph remains independent."""
    def build():
        provenance = Derivation('frontend', source=source, detail='readable data bytes of the stripped ELF')
        return tuple(AssemblyFact(row[0], row[1:], provenance) for row in rows)
    # lru_cache permits simultaneous misses to construct separate copies.
    # Coalesce them as the binary decoder does, preserving shared data facts
    # even when the cohort's prepared inputs are loaded together.
    return _SHARED_DATA.get((rows, source), build)


def load_asm(
    source: str | Path, *, functions: Iterable[str] = (), reference: str | Path | None = None,
    entry: int | None = None, entries: Iterable[int] | None = None,
    function_entry: int | None = None,
    function_end: int | None = None, function_ranges=None,
) -> AssemblyModule:
    """Load a stripped linked ELF as raw Capstone evidence, or a prepared fact cache.

    An ELF names its machine in its header and the reader selects the
    description from it (machine.py). With ``entry``, the target's entry address,
    an ELF is read entry-rooted (capstone_input.py, DESIGN 13); with ``entries``,
    from several entries at once (the learning read, DESIGN 20.38); a prepared
    cache was read at its own entries, which the given ones must equal.
    """
    path = Path(source).resolve()
    if sum(value is not None for value in (entry, entries, function_entry)) > 1:
        raise AssemblyError("choose one function input or one diagnostic entry mode")
    requested = ({function_entry} if function_entry is not None else {entry} if entry is not None
                 else set(entries) if entries is not None else None)
    if path.suffix in {".json", ".gz"}:
        module = _load_snapshot(path, functions=functions, reference=reference)
        if function_entry is not None and module.function_entry != function_entry:
            raise AssemblyError(f"{path}: not prepared as this single function; rebuild the artifact")
        if requested is not None:
            read_at = {f.values[1] for f in module.facts if f.relation == 'capstone_entry'}
            if read_at != requested:
                raise AssemblyError(f"{path}: prepared at entry {', '.join(f'{a:#x}' for a in sorted(read_at)) or 'none'}, "
                                    f"not {', '.join(f'{a:#x}' for a in sorted(requested))}; rebuild this prepared artifact")
        return module
    reference_text = Path(reference).read_text(encoding="utf-8") if reference is not None else ""
    with path.open("rb") as stream:
        magic = stream.read(4)
    if magic == b"\x7fELF":
        from .capstone_input import load_capstone
        return load_capstone(path, reference_text, entry=entry, entries=entries,
                             function_entry=function_entry, function_end=function_end,
                             function_ranges=function_ranges).scope(tuple(functions))
    raise AssemblyError(f"{path}: not a stripped ELF or a prepared fact cache (.json, .gz)")


def load_input(binary, function_addr, function_endaddr, *, ranges=None):
    """Decode one selected function; additional binary evidence remains on demand."""
    if type(function_addr) is not int or type(function_endaddr) is not int:
        raise AssemblyError('load_input addresses must be integers')
    with Path(binary).open('rb') as stream:
        if stream.read(4) != b'\x7fELF':
            raise AssemblyError('load_input requires the original stripped ELF')
    return load_asm(binary, function_entry=function_addr, function_end=function_endaddr,
                    function_ranges=ranges)


def _load_snapshot(path: Path, *, functions: Iterable[str], reference: str | Path | None) -> AssemblyModule:
    """Read the dataset builder's source-fact cache, bound to its real inputs."""
    if path.suffix == '.gz':
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            document = json.load(stream)
    else:
        document = json.loads(path.read_text(encoding="utf-8"))
    from .capstone_input import CACHE_FORMAT, refuse_retired_cache
    if isinstance(document, dict):
        refuse_retired_cache(document, path)
    if not isinstance(document, dict) or document.get("format") not in {"ink.asm.facts.v1", CACHE_FORMAT}:
        raise AssemblyError(f"{path}: expected an assembly fact artifact")
    machine = document.get("machine")
    if not isinstance(machine, str) or not machine:
        raise AssemblyError(f"{path}: assembly artifact names no machine; rebuild this prepared artifact")

    def bound_file(record: dict) -> tuple[Path, bytes]:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            raise AssemblyError(f"{path}: malformed assembly artifact source binding")
        source = Path(record["path"])
        if not source.is_absolute():
            source = path.parent / source
        data = source.read_bytes()
        return source, data

    sources = document.get("sources")
    if not isinstance(sources, list) or not sources:
        raise AssemblyError(f"{path}: assembly cache has no source bindings")
    for record in sources:
        budget.check()
        bound_file(record)
    reference_path, reference_bytes = (bound_file(document["reference"]) if document.get("reference")
                                       else (None, b""))
    if reference is not None and (reference_path is None or Path(reference).resolve() != reference_path.resolve()):
        raise AssemblyError("a prepared assembly artifact's oracle reference cannot be replaced")
    rows = document.get("facts")
    if not isinstance(rows, list):
        raise AssemblyError(f"{path}: assembly facts must be a list")
    facts = []
    compact = document['format'] == CACHE_FORMAT
    provenance_source = str(document.get('source', path))
    data_rows = []
    for row in rows:
        if compact:
            if not isinstance(row, list) or not row or not isinstance(row[0], str):
                raise AssemblyError(f'{path}: malformed compact Capstone fact')
            if row[0] in ('data_span', 'data_byte'):
                data_rows.append(tuple(row))
                continue
            facts.append(AssemblyFact(row[0], tuple(row[1:]), Derivation('frontend', source=provenance_source,
                detail='Capstone detail API; no symbols, relocations, unwind metadata, or function recovery')))
            continue
        if not isinstance(row, dict) or not isinstance(row.get("values"), list):
            raise AssemblyError(f"{path}: malformed assembly fact")
        provenance = row.get("provenance") or {}
        if provenance.get("kind") != "frontend":
            raise AssemblyError(f"{path}: assembly caches may contain frontend evidence only")
        facts.append(AssemblyFact(row.get("relation"), tuple(row["values"]), Derivation(
            "frontend", source=str(provenance.get("source", path)),
            line=int(provenance.get("line", 0)), detail=str(provenance.get("detail", "")),
        )))
    if data_rows:
        facts.extend(_shared_data(tuple(data_rows), provenance_source))
    if compact and not any(f.relation == 'capstone_binary' for f in facts):
        raise AssemblyError(f'{path}: raw artifact has no Capstone binary identity')
    if compact:
        import capstone
        versions = {f.values[2] for f in facts if f.relation == 'capstone_binary'}
        if versions != {capstone.__version__}:
            raise AssemblyError(f'{path}: cached Capstone version differs from {capstone.__version__}; rebuild the raw artifact')
    # The first source binding is the stripped binary the cache was read from (bound by hash above).
    binary_path = str(Path(sources[0]["path"]) if Path(sources[0]["path"]).is_absolute() else path.parent / sources[0]["path"])
    module = AssemblyModule(str(path), "assembly source-fact artifact", tuple(facts), reference_bytes.decode("utf-8"),
                            machine=machine, binary_path=binary_path if compact else "",
                            function_entry=document.get("function_entry"),
                            function_end=document.get('function_end'), demand_binary=document.get('demand_binary', False))
    return module.scope(functions)


class AssemblyFrontend:
    name = "asm"

    def load(self, source: Path, context: FrontendContext) -> FrontendResult:
        try:
            if context.options.get("entries") is not None:
                raise AssemblyError("multiple entry inputs are retired; use one --entry per function")
            with source.open("rb") as stream:
                is_elf = stream.read(4) == b"\x7fELF"
            if is_elf and context.options.get("entry") is None:
                raise AssemblyError("an ELF pipeline input requires --entry ADDRESS for exactly one function")
            if is_elf and context.options.get('end') is None:
                raise AssemblyError('function-context ELF input requires --entry ADDRESS and --end EXCLUSIVE_ADDRESS')
            module = load_asm(source, functions=context.options.get("functions") or (),
                              reference=context.options.get("asm_reference"),
                              function_entry=context.options.get("entry"), function_end=context.options.get('end'))
            from .contract import require_function
            require_function(module)
        except (AssemblyError, OSError, UnicodeError) as error:
            raise FrontendError(str(error)) from error
        return FrontendResult(module)
