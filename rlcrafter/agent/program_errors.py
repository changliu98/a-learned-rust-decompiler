"""What a program error is, read off its type, for wording a measurement (DESIGN 20.50).

Chang, 2026-10-22: "i dont think we should give these agents blockers, just
give it topics and let it explore itself"; and, asked whether the team check
should still tag a failing label with what its first failing stage reported:
remove the tags too.  No classification of a label's failure reaches a
learner: a check, a reading and the team check carry its raw measurement
(emitted or not, rustc's errors, the tests that failed), and the categories,
their routing to lanes and the lane queues are gone (they were DESIGN 20.24).

Two questions about a program error remain, because they decide how the
measurement is worded and what the framework does, never what a learner
works on: whether a memory limit or a kill ended the program, and whether the
native engine refused the published rule base itself (every label of every
ELF then reads the engine's own words, with the authors who published since
the last clean check, DESIGN 20.28).
"""
from __future__ import annotations

import re


# The native engine's own refusal of a program, as it reads when only text
# crossed a boundary (the type is the answer where the error object survives).
_ENGINE_REFUSAL = re.compile(r"flowlog-interp exited with|flowlog-interp engine cannot|validation error: |"
                             r"unsafe var detected|the native engine refuses")


def _error_kind(error: object) -> str | None:
    """``rule_base``, ``label`` (evidence about one label, a spent budget or a
    machinery fault) or None when the exception's type says neither."""
    from ..pipeline.decompiler import _EvidenceError
    from ..engine import EngineError
    from ..engine.evaluator import _BudgetExhausted
    from ..steps import SubstepError

    seen: set[int] = set()
    kind = None
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (_EvidenceError, _BudgetExhausted, OSError)):
            return "label"
        if isinstance(error, (EngineError, SubstepError)):
            kind = "rule_base"
        error = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
    return kind


def rule_base_error(error: object, text: str | None = None) -> bool:
    """Whether a program error is its rule base refusing itself, not evidence about one label.

    The native engine's validation and translation, and a learner pass or
    function that raised, refuse the whole published program for every label
    of every ELF (on 2026-10-17 a zero-arity relation and a ground negation
    each did). A label's own refusal (no recovered target, nothing emitted)
    is evidence about that label, and a spent budget or a machinery fault is
    neither. When the type says nothing (an error that crossed a boundary as
    text), the engine's own wording does.
    """
    kind = _error_kind(error)
    if kind is not None:
        return kind == "rule_base"
    return bool(_ENGINE_REFUSAL.search(str(error) if text is None else text))


_MEMORY = re.compile(r"\bout of memory\b|^OutOfMemory\b|exceeded its memory limit|died under the RLCRAFTER_MEMORY_MAX")


def out_of_memory(error: object, text: str | None = None) -> bool:
    """Whether a program ended for memory: a memory limit stopped it (``MemoryExhausted``) or a kill ended it
    (``OutOfMemory``); by type where the exception survived, else by its own wording."""
    seen: set[int] = set()
    link = error
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if type(link).__name__ in ("MemoryExhausted", "OutOfMemory"):
            return True
        link = getattr(link, "__cause__", None) or getattr(link, "__context__", None)
    return bool(_MEMORY.search(str(error) if text is None else text))
