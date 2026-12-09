"""read_source: the corpus record of a function of the draw (DESIGN 10.4).

A record is the training set's own label: the Rust source the input binary
was built from, the program as the corpus built it, the original signature,
the prelude the harness places beside it, the test module whose cases judge
it, and the build (level, opt level, overflow checks, debug assertions, the
rustc and strip lines).  The agent may read it for any function of its draw;
held-out functions never enter a draw, so memorization is measured there
(DESIGN 8.4), not hidden here. Focused views and searches expose only that
record's admitted source context; draw membership is checked before access.
Refused by name when the run has no corpus records or the function is of no
record. Nothing read here is added to the learned program's input facts.
"""

from __future__ import annotations

from pathlib import Path

from ..errors import LLMError
from ..inputs import _module_functions


_VIEWS = ('record', 'summary', 'source', 'program', 'tests', 'prelude', 'file')


def _bounds(offset, limit, default, maximum):
    count = default if limit is None else limit
    if type(offset) is not int or offset < 0 or type(count) is not int or not 1 <= count <= maximum:
        raise LLMError(f'offset must be nonnegative and limit must be between 1 and {maximum}')
    return offset, count


def _inside(root, path):
    if not isinstance(path, str):
        raise LLMError('path must be a relative source path')
    relative = Path(path)
    if relative.is_absolute() or '..' in relative.parts:
        raise LLMError('source path must stay relative to the selected Cargo context')
    target = root / relative
    try:
        if not target.resolve().is_relative_to(root):
            raise LLMError('source path escapes the selected Cargo context through a link')
    except (OSError, ValueError) as error:
        raise LLMError(f'invalid source path: {error}') from None
    return target


def _text(path):
    try:
        if not path.is_file():
            raise LLMError('source path is not a regular file; use search_source to list source files')
        return path.read_bytes().decode('utf-8')
    except (OSError, UnicodeError) as error:
        raise LLMError(f'cannot read source text: {error}') from None


def _cargo_source(record):
    """Read only the declared context and validate the target's prepared span."""
    context = record.cargo
    try:
        root = Path(context['root']).resolve()
        path = _inside(root, context['file'])
        text = _text(path)
        start, end = context['start'], context['end']
        # Prepared character offsets follow Path.read_text's universal-newline convention.
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        if (type(start) is not int or type(end) is not int or
                not 0 <= start < end <= len(text) or text[start:end] != context['original']):
            raise LLMError('the target source span differs from its prepared definition')
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise LLMError(f'the prepared Cargo source context is invalid: {error}') from None
    location = dict(path=context['file'], start=start, end=end,
                    start_line=text.count('\n', 0, start) + 1,
                    start_column=start - text.rfind('\n', 0, start),
                    end_line=text.count('\n', 0, end) + 1,
                    end_column=end - text.rfind('\n', 0, end),
                    offsets='zero-based characters in LF-normalized prepared text; end exclusive; lines and columns one-based')
    return root, text, location


def _documents(record):
    if record.cargo is not None:
        root, program, location = _cargo_source(record)
        return root, location, dict(source=record.source, program=program,
            tests=record.tests, prelude=record.prelude)
    from ...compiler_probe import ProbeError, corpus_program
    try:
        program = record.program or corpus_program(record.source, record.name)
    except (ProbeError, ValueError) as error:
        raise LLMError(f'the corpus build recipe cannot state the source program: {error}') from None
    return None, None, dict(source=record.source, program=program,
                           tests=record.tests, prelude=record.prelude)


def source_reference(tools, name: str) -> dict | None:
    """The original function beside a measurement (DESIGN 20.125): its prepared text, place, tests
    and build. None when the run has no record for it; never an error in a measurement's path."""
    try:
        _name, record, level = tools._source_record(name)
    except LLMError:
        return None
    build = record.build(level)
    reference = dict(function=name, record=record.identifier, level=level, entry=build.entry,
                     elf=Path(build.elf).name if build.elf else '', signature=record.signature)
    if record.cargo is None:
        reference.update(original=record.source, tests=record.tests, prelude=record.prelude, path='standalone record')
        return reference
    try:
        _root, _text, location = _cargo_source(record)
        cases = list(record.reference(level).cases)
    except Exception as error:  # noqa: BLE001 - the measurement stands; the reference says what it lacks
        reference.update(original='', unavailable=str(error))
        return reference
    context = record.cargo
    reference.update(package=context.get('package'), owner=context.get('owner'), path=location['path'],
                     start_line=location['start_line'], end_line=location['end_line'],
                     original=context['original'], target_tests=cases)
    return reference


class SourceTools:
    """read_source: what a function of the draw was built from and is judged by."""

    def _source_record(self, function):
        from ...oracle.records import CorpusRecordError

        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        if not callable(variant) or getattr(oracle, "records", None) is None:
            raise LLMError(
                "this run has no corpus test records (--corpus-records), so no function of its "
                "input has a source record to read"
            )
        own = list(_module_functions(self.llvm))
        drawn = list(dict.fromkeys([*own, *_module_functions(getattr(self, "round_module", self.llvm))]))
        if function is None:
            name = self.focus if self.focus in drawn else (own[0] if len(own) == 1 else "")
            if not name:
                raise LLMError(
                    "read_source takes function=: the input in hand has "
                    f"{len(own)} functions, {own!r}"
                )
        else:
            name = str(function).removeprefix("@")
        if name not in drawn:
            # Batch episodes (DESIGN 20.140) name each input by label, <function>_<level>; a source
            # function's name alone is in the draw only through its labels.
            labels = [label for label in drawn if label.rpartition("_")[0] == name
                      and label.rpartition("_")[2] in ("o0", "o1", "o2", "o3")]
            if labels:
                raise LLMError(
                    f"{name!r} is the source function of the labels {labels!r}; a record is read per "
                    "label, each one build at its own optimization level"
                )
            raise LLMError(
                f"{name!r} is not a function of your draw, so it has no record to read here; the "
                f"input's functions are {own!r}"
            )
        try:
            record, level = variant(name, self.llvm.source_name)
            record.build(level)
        except CorpusRecordError as error:
            raise LLMError(f"{name} is of no corpus record: {error}") from error
        return name, record, level

    def read_source(self, function: object = None, view: str = 'record', path: object = None,
                    offset: object = 0, limit: object = None) -> dict[str, object]:
        """Original record, focused source view, or a page in its admitted Cargo context."""
        from ...compiler_probe import ProbeError, corpus_program, corpus_recipe
        from ...oracle.harness import test_module

        if view not in _VIEWS:
            raise LLMError(f'view must be one of {", ".join(_VIEWS)}')
        start, count = _bounds(offset, limit, 200, 2000)
        if path is not None:
            if view not in ('record', 'file'):
                raise LLMError('path selects a file; use view=file or omit view')
            view = 'file'
        if view in ('record', 'summary') and (start or limit is not None):
            raise LLMError('offset and limit page source, program, tests, prelude or file views')
        name, record, level = self._source_record(function)
        build = record.build(level)
        if view != 'record':
            root, location, documents = _documents(record)
            header = dict(function=name, record=record.identifier, level=level, name=record.name,
                          signature=record.signature, view=view, location=location,
                          source_binding=(record.cargo or {}).get('binding'),
                          owner=(record.cargo or {}).get('owner'))
            if view == 'summary':
                return {**header, 'available_views': list(documents),
                        'documents': {key: dict(characters=len(text), lines=len(text.splitlines(keepends=True)))
                                      for key, text in documents.items()},
                        'source_files_available': root is not None,
                        'note': 'Source is authorized training supervision, not stripped-binary evidence. '
                                'Location is the verified definition for this optimization variant. '
                                'Cargo tests view is the prepared test mapping; search_source finds test bodies.'}
            if view == 'file':
                if root is None:
                    raise LLMError('this record has no Cargo source tree; read its source/program/tests/prelude views')
                if not isinstance(path, str) or not path:
                    raise LLMError('view=file needs path relative to the selected Cargo context')
                text = _text(_inside(root, path))
                header['path'] = Path(path).as_posix()
            else:
                text = documents[view]
                if location and view in ('source', 'program'):
                    header['path'] = location['path']
            lines = text.splitlines(keepends=True)
            end = min(start + count, len(lines))
            return {**header, 'text': ''.join(lines[start:end]), 'offset': start,
                    'total_lines': len(lines), 'next_offset': end if end < len(lines) else None,
                    'file_start_line': (location['start_line'] + start if location and view == 'source'
                                        else start + 1 if root is not None and view in ('file', 'program') else None),
                    'note': 'offset is zero-based within the selected view; text retains its exact line endings. '
                            'All pages are available through next_offset. Cargo tests view lists prepared test names; '
                            'search_source locates their implementation in the admitted source tree.'}
        if record.cargo is not None:
            _root, program, location = _cargo_source(record)
            return {"function": name, "record": record.identifier, "level": level,
                    "name": record.name, "signature": record.signature, "source": record.source,
                    "program": program, "cargo": dict(record.cargo), "location": location,
                    "cases": list(record.cargo['target_tests']),
                    "build": {"opt_level": build.opt_level, "overflow_checks": build.overflow_checks},
                    "source_binding": record.cargo.get('binding'),
                    "note": "This target belongs to its native Cargo crate. Emit a complete function item with "
                            "the symbol named by the emission; the oracle binds it with a direct compiler-checked "
                            "caller preserving the original signature and attributes, while keeping the candidate "
                            "unchanged in a private source copy "
                            "and runs the crate's native unit tests. The listed cases are the preparation's "
                            "target-test mapping. Rust source levels are supported; machine/LLVM replacement "
                            "requires a separate ABI bridge. No standalone main or synthetic tests are supplied."}
        # The program and the build line are the corpus script's own (input_program, rustc),
        # the recipe compile_rust(function=) compiles by, so the two tools state one build.
        try:
            program = record.program or corpus_program(record.source, record.name)
            program_note = ""
        except (ProbeError, ValueError) as error:
            program, program_note = None, f"the corpus build recipe cannot state it: {error}"
        try:
            recipe = corpus_recipe()
            rustc_line = " ".join(str(part) for part in recipe.rustc(
                Path("<build directory>"), level, recipe.BINARY_FLAGS, ["-o", "<binary>"]))
        except (ProbeError, AttributeError, TypeError, ValueError) as error:
            rustc_line = f"not stated: the corpus build recipe cannot state it: {error}"
        try:
            _module, cases = test_module(record.tests)
        except ValueError as error:
            cases, cases_note = (), f"the test module cannot be read case by case: {error}"
        else:
            cases_note = ""
        reference = record.reference(level)
        result: dict[str, object] = {
            "function": name,
            "record": record.identifier,
            "level": level,
            "name": record.name,
            "signature": record.signature,
            "prelude": record.prelude,
            "source": record.source,
        }
        if program is not None:
            result["program"] = program
        else:
            result["program_not_stated"] = program_note
        result["tests"] = record.tests
        result["cases"] = list(cases)
        if cases_note:
            result["cases_note"] = cases_note
        result["build"] = {
            "level": level,
            "opt_level": build.opt_level,
            "overflow_checks": build.overflow_checks,
            "debug_assertions": build.debug_assertions,
            "rustc": rustc_line,
            "strip": "strip --strip-all <binary>",
            "candidate_flags": " ".join(reference.flags()),
        }
        result["note"] = (
            f"The corpus record of {name}, the variant at {level} of source function "
            f"{record.name}. source is the function's Rust as the record keeps it, without its "
            "tests; program is what rustc compiled into the input binary: that source with "
            "#[inline(never)] on the target and a main that only takes its address (the record "
            "keeps the source without the blank lines it began with, so the binary's panic "
            "locations can name lines one or more below this program's). tests is the "
            "module whose cases judge every level: each case is one assertion, run in its own "
            "process by the Rust harness, which calls the recovered function in place of "
            f"{record.name} through the original signature. build is how the input was made "
            "(rustc's defaults set overflow checks and debug assertions at each level; the line "
            "passes neither) and candidate_flags the codegen flags your text is compiled with."
        )
        return result

    def search_source(self, function: object = None, query: str = '', path: object = None,
                      offset: object = 0, limit: object = None) -> dict[str, object]:
        """Literal source search, or file listing, within this draw's admitted source context."""
        start, count = _bounds(offset, limit, 50, 500)
        if not isinstance(query, str) or '\n' in query or '\r' in query:
            raise LLMError('query must be a single-line literal string; empty lists source files')
        if path is not None and not isinstance(path, str):
            raise LLMError('path must be a relative source path or a record view name')
        name, record, level = self._source_record(function)
        root, _location, documents = _documents(record)
        if root is None:
            if path is not None and path not in documents:
                raise LLMError('this record has source, program, tests and prelude views, not a Cargo tree')
            files = [(key, text) for key, text in sorted(documents.items()) if path is None or key == path]
        else:
            target = root if path is None else _inside(root, path)
            if target.is_dir():
                paths = sorted(target.rglob('*.rs'))
            elif target.is_file():
                paths = [target]
            else:
                raise LLMError('path is no file or directory of the selected Cargo source context')
            # Check each resolved path before opening it; a link cannot enlarge
            # the record's admitted tree. Directory searches include Rust files.
            files = ((str(file.relative_to(root)), _text(_inside(root, str(file.relative_to(root)))))
                     for file in paths)
        matches, total, scanned = [], 0, 0
        for file, text in files:
            scanned += 1
            if not query:
                if start <= total < start + count:
                    matches.append(dict(path=file, characters=len(text)))
                total += 1
                continue
            for number, line in enumerate(text.splitlines(), 1):
                column = line.find(query)
                if column < 0:
                    continue
                if start <= total < start + count:
                    left = max(0, column - 80)
                    right = min(len(line), max(column + len(query), left + 320))
                    matches.append(dict(path=file, line=number, column=column + 1,
                        text=line[left:right], preview_start_column=left + 1,
                        preview_truncated=left != 0 or right != len(line)))
                total += 1
        end = start + len(matches)
        return dict(function=name, record=record.identifier, level=level, query=query,
                    scope='selected Cargo source context and admitted dependencies' if root else 'record views',
                    mode='matching_lines' if query else 'files', files_scanned=scanned,
                    matches=matches, offset=start, total_matches=total,
                    next_offset=end if end < total else None,
                    note='Literal, case-sensitive search; one result per matching line. Lines and columns are '
                         'one-based. Read a Cargo match with read_source(function=, path=, offset=line-1); '
                         'for record views use view=path. Directory searches cover *.rs; path may name any '
                         'text file in the admitted context. Source supervision never becomes rule input facts.')


__all__ = ["SourceTools"]
