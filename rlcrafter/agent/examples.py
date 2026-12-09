"""One training function at a time: the cursor a round walks.

Chang, 2026-09-24: "present training function 1 by 1. Model can make tool
call to rotate to next example ... set some threshold when we want to move to
next example, like some amount of try, ops, or r2i/test passes."  Then, the
same day: "the worker can call check, if check pass test and r2i threshold,
it will rotate to next, otherwise stays. remove the max ops. allow like 50
check."

A round still loads its corpus object whole -- the learn list the corpus
dealt it, in the corpus's order -- and this cursor says which of those
functions is in hand and how many checks have been spent on it.  ``check``
(``tools/evaluation.py``) judges that function and moves the cursor; the
verdict it moves on is ``tools/examples.py``'s.  Under a time budget
(``RLCRAFTER_EXAMPLE_MAX_SECONDS``) the controller also moves it, at the first turn
boundary after the function's time has run out.  Nothing here decides what a
function's C looks like.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import time
from typing import Mapping, Sequence


def duration_text(seconds: int) -> str:
    """A time budget as the prompt, the tool description and the notes say it."""

    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} seconds"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} minutes" + (f" {rest} seconds" if rest else "")


@dataclass
class ExampleCursor:
    """Which function of the round's list is presented, and what it has cost."""

    functions: tuple[str, ...]
    # Checks on one function after which the cursor moves on without a pass.
    # Zero means no such budget: the function is held until it passes.
    max_checks: int
    index: int = 0
    checks: int = 0
    started_at: float = field(default_factory=time.time)
    # Every function this round has closed: name, outcome, checks spent,
    # the closing check's verdict.
    history: list[dict] = field(default_factory=list)
    # Wall-clock seconds one function may stay in hand, counted from when it
    # was presented; once they have run out it closes unsolved at the next
    # turn boundary (Chang, 2026-09-25: "enforce the humaneval and mbpp
    # rotation like every 15 min").  Zero means no such budget.
    max_seconds: int = 0
    # Independently bound native tool calls, including unsuccessful attempts.
    # The controller enforces this between complete response/tool batches.
    max_tool_calls: int = 0
    tool_calls: int = 0
    # A sample can contain several prepared variants of one source function.
    # A presented group holds source functions, each with its listed variants.
    groups: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    sample_unit: str = "source_functions_with_listed_variants"
    # The published rule revision, and its staged_rules position, that the last
    # measured check of the input in hand judged -- the automatic opening check
    # included.  A learner check on the same revision could only repeat that
    # verdict, so it is refused uncounted (Chang, 2026-10-06: "change our check
    # tool call, if no rule edit compared to last check, just reject").  Empty
    # while the input in hand has not been checked.
    checked_revision: str = ""
    checked_sequence: int = 0
    _active_seconds: float | None = field(default=None, init=False, repr=False)
    _active_started: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.functions = tuple(str(name) for name in self.functions)
        if not self.functions:
            raise ValueError("an example cursor needs at least one function")
        for name, value in (("max_checks", self.max_checks), ("index", self.index), ("checks", self.checks),
                            ("max_seconds", self.max_seconds),
                            ("max_tool_calls", self.max_tool_calls), ("tool_calls", self.tool_calls),
                            ("checked_sequence", self.checked_sequence)):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not isinstance(self.checked_revision, str):
            raise ValueError("checked_revision must be a string")
        if self.index >= len(self.functions):
            raise ValueError("example cursor index is past the end of its list")

    # ------------------------------------------------------------ position
    @property
    def function(self) -> str:
        return self.functions[self.index]

    @property
    def position(self) -> int:
        return self.index + 1

    @property
    def total(self) -> int:
        return len(self.functions)

    @property
    def last(self) -> bool:
        return self.index + 1 >= len(self.functions)

    # -------------------------------------------------------------- budget
    def budget(self) -> dict[str, int | None]:
        return {"used": self.checks, "limit": self.max_checks or None}

    @property
    def spent(self) -> bool:
        """Whether the presented function's check budget is used up."""

        return bool(self.max_checks) and self.checks >= self.max_checks

    def bind_active_clock(self, seconds: float, started_monotonic: float) -> None:
        """Use the native round's carried runtime, excluding time between attempts."""
        if any(not math.isfinite(value) or value < 0 for value in (seconds, started_monotonic)):
            raise ValueError("invalid active batch clock")
        self._active_seconds = seconds
        self._active_started = started_monotonic

    def elapsed_seconds(self) -> float:
        if self._active_seconds is not None:
            return self._active_seconds + max(0.0, time.monotonic() - self._active_started)
        return max(0.0, time.time() - self.started_at)

    def time_budget(self) -> dict[str, int | None]:
        return {"used_seconds": int(self.elapsed_seconds()), "limit_seconds": self.max_seconds or None}

    @property
    def timed_out(self) -> bool:
        """Whether the presented function has been in hand for its whole time budget."""

        return bool(self.max_seconds) and self.elapsed_seconds() >= self.max_seconds

    def count_check(self) -> None:
        self.checks += 1

    def record_check(self, revision: str, sequence: int) -> None:
        """Remember the published rules a measured check of this input judged."""

        self.checked_revision = str(revision)
        self.checked_sequence = int(sequence)

    def tool_budget(self) -> dict[str, int | None]:
        return {"used": self.tool_calls, "limit": self.max_tool_calls or None}

    @property
    def tools_spent(self) -> bool:
        return bool(self.max_tool_calls) and self.tool_calls >= self.max_tool_calls

    def count_tool_call(self) -> None:
        self.tool_calls += 1

    # ------------------------------------------------------------- moving
    def close(self, outcome: str, *, verdict: Mapping[str, object] | None = None) -> dict:
        record = {
            "function": self.function,
            **({"sample_unit": self.sample_unit,
                "batch_functions": list(self.groups[self.function]),
                "variants": self.groups[self.function]} if self.groups else {}),
            "position": self.position,
            "outcome": outcome,
            "checks": self.checks,
            **({"tool_calls": self.tool_calls, "max_tool_calls": self.max_tool_calls}
               if self.max_tool_calls else {}),
            "seconds": round(self.elapsed_seconds(), 1),
            **({"verdict": dict(verdict)} if verdict else {}),
        }
        self.history.append(record)
        return record

    def advance(self) -> str:
        if self.last:
            raise ValueError("the example cursor is at the last function of its list")
        self.index += 1
        self.checks = 0
        self.tool_calls = 0
        self.checked_revision = ""
        self.checked_sequence = 0
        self.started_at = time.time()
        self._active_seconds = None
        return self.function

    # ---------------------------------------------------------- durability
    def snapshot(self) -> dict:
        return {
            "functions": list(self.functions),
            "index": self.index,
            "checks": self.checks,
            "max_checks": self.max_checks,
            "max_seconds": self.max_seconds,
            "tool_calls": self.tool_calls,
            "max_tool_calls": self.max_tool_calls,
            "started_at": self.started_at,
            **({"active_seconds": self.elapsed_seconds()} if self._active_seconds is not None else {}),
            "history": [dict(item) for item in self.history],
            "sample_unit": self.sample_unit,
            **({"groups": self.groups} if self.groups else {}),
            **({"checked_revision": self.checked_revision, "checked_sequence": self.checked_sequence}
               if self.checked_revision else {}),
        }

    @classmethod
    def restore(
        cls, value: object, functions: Sequence[str], *, max_checks: int, max_seconds: int = 0,
        max_tool_calls: int = 0,
        groups: Mapping[str, Mapping[str, Mapping[str, str]]] | None = None,
        sample_unit: str = "source_functions_with_listed_variants",
    ) -> "ExampleCursor | None":
        """The saved cursor, if it walks exactly this list; else None.

        A checkpoint from another round's object is another list: the cursor
        starts over rather than pointing into a list it never walked.  The
        budgets are this launch's, not the checkpoint's.
        """

        if not isinstance(value, Mapping):
            return None
        if value.get("sample_unit", "source_functions_with_listed_variants") != sample_unit:
            return None
        groups = {name: dict(variants) for name, variants in (groups or {}).items()}
        if value.get("groups", {}) != groups:
            return None
        saved = value.get("functions")
        if not isinstance(saved, list) or [str(x) for x in saved] != [str(x) for x in functions]:
            return None
        names = [str(x) for x in functions]
        history = [dict(item) for item in value.get("history") or () if isinstance(item, Mapping)]
        try:
            index = int(value.get("index") or 0)
        except (TypeError, ValueError):
            return None
        if index >= len(names) - 1 and any(str(item.get("function")) == names[-1] for item in history):
            # The saved round walked this list to its end: the check that
            # closed its last function ended it.  A new round on the same
            # list -- ExeBench presents one batch at its next mixture --
            # starts over.  Restored as saved, it presented the last function
            # alone, checked it once and ended, round after round (ExeBench
            # worker_03, 2026-09-25: 35 such rounds in two hours, each one
            # check on the same function, its check count climbing to 36).
            return None
        try:
            cursor = cls(
                tuple(functions), max_checks,
                index=index,
                checks=int(value.get("checks") or 0),
                started_at=float(value.get("started_at") or time.time()),
                history=history,
                max_seconds=max_seconds,
                max_tool_calls=max_tool_calls,
                tool_calls=int(value.get("tool_calls") or 0),
                groups=groups,
                sample_unit=sample_unit,
                checked_revision=str(value.get("checked_revision") or ""),
                checked_sequence=int(value.get("checked_sequence") or 0),
            )
            if "active_seconds" in value:
                cursor.bind_active_clock(float(value["active_seconds"]), time.monotonic())
        except (TypeError, ValueError):
            return None
        return cursor
