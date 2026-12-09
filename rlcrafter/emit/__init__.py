"""The learner's Rust text: the one level, its emission type and its refusals.

One text level, ``rust`` (DESIGN 20.132): the trusted assembler
(``rlcrafter/emit/assemble.py``, ``contracts/emit.yaml``) puts the learner's
``rust_emit_*`` rows together into one :class:`LevelEmission` per target, the
function plan and the item placements are attached (``function_plan.py``,
``rust_items.py``, ``rust_spans.py``), and the oracle compiles and runs what
emerged while the readability instrument grades it.  Nothing here adds
information or repairs anything: a row that cannot be spelled is a
:class:`LevelRefusal` naming the row, and an emission carries every refusal
it found rather than the first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

# One text level since DESIGN 20.132: the learner's Rust, assembled from its rust_emit_* rows.
LEVELS: tuple[str, ...] = ("rust",)
LANGUAGES: tuple[str, ...] = ("rust",)


@dataclass(frozen=True)
class LevelRefusal:
    """Why one row (or one absence) could not be spelled, by name."""

    message: str
    # (relation, row) evidence the refusal is about, for trace_fact.
    rows: tuple[tuple[str, tuple], ...] = ()
    related_relations: tuple[str, ...] = ()


@dataclass(frozen=True)
class LevelEmission:
    """What one level spelled for one function, or why it could not."""

    level: str
    language: str
    function: object
    text: str = ""
    # (1-based line, relation, row) for attributed lines, sorted by line.
    lines: tuple[tuple[int, str, tuple], ...] = ()
    # Counts of what was spelled (statements, locals, casts, unsafe, ...).
    counts: Mapping[str, float] = field(default_factory=dict)
    refusals: tuple[LevelRefusal, ...] = ()
    # The name the harness calls, for example ``func_401130``.
    symbol: str = ""
    # Final-source rewrite evidence; the IR and emission graph remain inputs.
    optimization: Mapping[str, object] = field(default_factory=dict)
    # Recovery claims/unknowns plus validated final statement IDs and instruction links.
    function_plan: Mapping[str, object] = field(default_factory=dict)
    # Explicit source placement of the selected target and supporting items.
    rust_items: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"unknown level {self.level!r}; levels are {LEVELS}")
        if self.language not in LANGUAGES:
            raise ValueError(f"unknown language {self.language!r}; languages are {LANGUAGES}")

    @property
    def emitted(self) -> bool:
        return not self.refusals and bool(self.text.strip())


import re as _re

# An explicit Rust cast, ``as <primitive>`` or ``as *const/*mut``, as spelled
# in a level's text. Counted by trusted code for every emitted Rust level
# (DESIGN 20.32): a diagnostic beside lines and nodes, never a bar. A cast
# inside a string literal or a comment counts too; the count is of the text.
_CAST = _re.compile(r"\bas\s+(?:[iu](?:8|16|32|64|128|size)|f(?:32|64)|bool|char|\*\s*(?:const|mut))\b")


def count_casts(text: str) -> int:
    """How many explicit ``as`` casts a Rust text spells."""

    return len(_CAST.findall(text or ""))


__all__ = ["LANGUAGES", "LEVELS", "LevelEmission", "LevelRefusal", "count_casts"]
