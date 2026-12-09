"""compile_rust: the compiler probe as the learner's tool (DESIGN.md 10.5).

``compile_rust(source= | function=, opt_level=, view=, item=, pass=, offset=, limit=)`` hands one Rust
source to :func:`rlcrafter.compiler_probe.probe` and returns one page of the view asked for as text whose
first line names the view, the item, the pass, the level and the lines shown of the total.

* ``source=`` is the text, compiled as given (a binary crate, as every corpus input is), at
  ``opt_level`` (0 when not given).
* ``function=`` names a function of the input in hand (a corpus variant, ``<masked id>_o<N>``).  Its
  record is found the way the Rust judge finds it (``RustJudge.variant`` over the run's
  ``RecordDirectory``: ``variant_of`` on the name and the input's path), and its ``source`` is compiled
  as the corpus built that input: ``corpus_program`` (the corpus script's ``input_program``) keeps the
  record's function out of line with ``#[inline(never)]`` and adds the corpus's minimal ``main``.  The
  record's ``prelude`` is not added: it is the ``use`` lines and items the tests read, all of which the
  source already carries (all 124 records of the 2026-10-06 corpus).  The level defaults to the
  variant's own; the overflow-check and debug-assertion settings are the record's for the level asked
  (passed to rustc only where they differ from its default, so the line is the corpus's own); the item
  defaults to the record's function.  The machine view also compares the rebuilt stripped binary with
  the record's input binary at that level and says whether they are the same and where they differ.
  A run with no records, or a function that is not of the input in hand or has no record, is refused
  by name.

Results never enter a knowledge base: this tool reads nothing from and writes nothing to the worker's
state.  A refusal (an unknown view or pass, a missing item, the time limit) is
an ``LLMError`` naming it; rustc's errors are a result, decoded.  A page holds at most ``limit`` lines
(2000 at most) and three quarters of ``feedback.read_chars`` characters, so it is delivered whole.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from ..errors import LLMError
from ..inputs import _module_functions
from ...oracle.records import CorpusRecordError
from ...limits import get as get_limit

if TYPE_CHECKING:
    from ...compiler_probe import ProbeResult

# rlcrafter.compiler_probe is imported when the tool runs, not with the package: loaded with it,
# `python -m rlcrafter.compiler_probe` would find itself already imported and warn.
_PAGE_SHARE = 0.75  # of feedback.read_chars (compile_rust is a reading tool): a page, its header and its diagnostics arrive whole
_SHOWN_ERRORS = 20
_SHOWN_WARNINGS = 10
_RENDERED_CHARS = 2000


def _whole(value: object, name: str, *, least: int, most: int | None = None) -> int:
    """An integer argument as the model may send it (``2`` or ``"2"``), or a refusal naming it."""

    if isinstance(value, bool):
        raise LLMError(f"{name} must be a whole number, not {value!r}")
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value < least or (most is not None and value > most):
        bounds = f"{least} to {most}" if most is not None else f"{least} or more"
        raise LLMError(f"{name} must be a whole number, {bounds}, not {value!r}")
    return value


def _diagnostic(row) -> dict[str, object]:
    rendered = row.rendered.rstrip()
    if len(rendered) > _RENDERED_CHARS:
        rendered = rendered[:_RENDERED_CHARS] + f"\n[... {len(row.rendered) - _RENDERED_CHARS} more characters]"
    found: dict[str, object] = {"level": row.level, "message": row.message}
    if row.code:
        found["code"] = row.code
    if row.line:
        found["line"], found["column"] = row.line, row.column
    found["part"] = row.part
    found["rendered"] = rendered
    return found


class ProbeTools:
    """compile_rust: compile a Rust source with the pinned toolchain and read one view of it."""

    def compile_rust(
        self,
        view: str,
        source: object = None,
        function: object = None,
        opt_level: object = None,
        item: object = None,
        offset: object = 0,
        limit: object = None,
        **options: object,
    ) -> dict[str, object]:
        """One page of one view of one compiled Rust source (``pass`` arrives in ``options``: a keyword)."""

        from ...compiler_probe import DEFAULT_LIMIT, MAX_PAGE_LINES, probe

        pass_name = options.pop("pass", None)
        crate_type = options.pop("crate_type", "bin")
        if options:
            raise LLMError(f"compile_rust does not take {sorted(options)}")
        if (source is None) == (function is None):
            raise LLMError("compile_rust takes exactly one of source= (Rust text) or function= (a function of "
                           "the input in hand, whose corpus record is compiled as the corpus built it); this "
                           + ("call gave both" if source is not None else "call gave neither"))
        page_offset = _whole(offset, "offset", least=0)
        page_limit = _whole(DEFAULT_LIMIT if limit is None else limit, "limit", least=1, most=MAX_PAGE_LINES)
        level = None if opt_level is None else _whole(opt_level, "opt_level", least=0, most=3)
        if item is not None and not isinstance(item, str):
            raise LLMError(f"item must be a function's name, not {item!r}")
        notes: list[str] = []
        settings: dict[str, object] = {}
        record_entry: int | None = None
        if function is not None:
            text, level, item, settings, record_entry, notes = self._record_program(str(function), level, item, view)
        else:
            if not isinstance(source, str):
                raise LLMError(f"source must be Rust text, not {type(source).__name__}")
            text = source
            level = 0 if level is None else level
        result = probe(
            text, opt_level=level, view=view, item=item, pass_name=pass_name, offset=page_offset,
            limit=page_limit, page_chars=int(get_limit("feedback.read_chars") * _PAGE_SHARE), **settings,
            crate_type=crate_type,
        )
        if result.refused:
            raise LLMError(f"compile_rust refused ({result.refused}): {result.refusal}")
        if record_entry is not None:
            notes.append(_entry_note(result, record_entry, level))
        return _payload(result, notes)

    def _record_program(
        self, function: str, level: int | None, item: object, view: object,
    ) -> tuple[str, int, object, dict[str, object], int | None, list[str]]:
        """The corpus input program of a function in hand, its level, item, check settings and entry."""

        from ...compiler_probe import ProbeError, corpus_program

        name = function.strip().removeprefix("@")
        functions = _module_functions(self.llvm)
        if name not in functions:
            raise LLMError(f"function={name!r} is not a function of the input in hand; its functions are "
                           f"{sorted(functions)}")
        judge = getattr(self.decompiler, "oracle", None)
        variant = getattr(judge, "variant", None)
        if not callable(variant):
            raise LLMError("this run has no corpus test records (--corpus-records), so function= has no "
                           "source to compile; give the Rust text as source=")
        try:
            record, variant_level = variant(name, self.llvm.source_name)
        except CorpusRecordError as error:
            raise LLMError(f"function={name!r} has no corpus record to compile: {error}") from error
        try:
            program = record.program or corpus_program(record.source, record.name)
        except (ValueError, ProbeError) as error:
            raise LLMError(f"the corpus record of {name} cannot be rebuilt as the corpus built it: {error}") from error
        own = record.build(variant_level).opt_level
        level = own if level is None else level
        build = record.levels.get(f"o{level}")
        settings: dict[str, object] = {}
        entry: int | None = None
        default = level == 0  # rustc: debug assertions, and overflow checks with them, on at O0 only
        if build is not None:
            if build.overflow_checks != default:
                settings["overflow_checks"] = build.overflow_checks
            if build.debug_assertions != default:
                settings["debug_assertions"] = build.debug_assertions
            if view == "machine":
                entry = build.entry
                if build.elf and Path(build.elf).is_file():
                    settings["reference_binary"] = build.elf
        if item is None:
            item = record.name
        notes = [
            f"function={name}: its corpus record's source, built as the corpus built the input (fn {record.name} "
            f"kept out of line with #[inline(never)], and a main that takes its address) at O{level}"
            + (" (the variant's own level)" if level == own else f" (the variant is O{own})")
            + ("; overflow checks and debug assertions as the record has them at this level"
               if build is not None else "; the record has no build at this level, so rustc's defaults")
        ]
        return program, level, item, settings, entry, notes


def _entry_note(result: ProbeResult, entry: int, level: int) -> str:
    symbols = result.details.get("symbols") if isinstance(result.details, Mapping) else None
    if not symbols:
        return f"the record's O{level} input has its entry at {entry:#x}"
    address = int(symbols[0]["address"])
    same = "the same address" if address == entry else "a different address"
    return f"the record's O{level} input has its entry at {entry:#x}; this build places it at {address:#x}, {same}"


def _payload(result: ProbeResult, notes: list[str]) -> dict[str, object]:
    payload: dict[str, object] = {"text": result.text, "total_lines": result.total_lines,
                                  "compiled": bool(result.compiled), "crate_type": result.crate_type}
    if result.next_offset is not None:
        payload["next_offset"] = result.next_offset
    errors, warnings = result.errors, result.warnings
    if errors:
        payload["errors"] = [_diagnostic(row) for row in errors[:_SHOWN_ERRORS]]
        if len(errors) > _SHOWN_ERRORS:
            payload["more_errors"] = len(errors) - _SHOWN_ERRORS
    if warnings:
        payload["warnings"] = [_diagnostic(row) for row in warnings[:_SHOWN_WARNINGS]]
        if len(warnings) > _SHOWN_WARNINGS:
            payload["more_warnings"] = len(warnings) - _SHOWN_WARNINGS
    shown = [*notes, *result.notes]
    if shown:
        payload["notes"] = shown
    payload["command"] = result.command
    return payload


__all__ = ["ProbeTools"]
