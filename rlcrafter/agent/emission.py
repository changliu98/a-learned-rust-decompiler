"""What was spelled, and everything a later reader needs to know about it.

One value instead of eleven parallel attributes.  ``read_rust``, ``get_readability_score``,
``try_oracle`` and ``promote`` all answer questions about "the C that is
currently in hand", and each of them used to reconstruct which C that was out
of ``_pending_result``/``_emitted``/``last_result``/``_spelled`` plus four
provenance dicts kept in step by hand.  Eight copies of the same assignment
block in one file, five of one line of it: every "two tools described two
programs" defect in this package's history is one missed copy -- ``read_rust``
preferring a trial while ``try_oracle`` judged the last check, ``get_readability_score``
scoring the previous round's C because ``check`` cleared one field and not
another, a scoped emission handed to the launcher as the round's whole draw.

So the emission is a value, it is replaced whole, and every question about it
is answered from the value rather than from a field a caller has to remember
to update.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from ..pipeline.decompiler import RunResult
from ..pipeline.perfunction import Aggregate, FunctionRun


@dataclass(frozen=True)
class Emission:
    """One evaluation's spelled C, with the base and the run behind it."""

    result: RunResult
    # Which tool produced it: check, try_emit or try_rule.  A score three peer
    # operations old and a score from a private trial are different claims and
    # read identically without this.
    tool: str
    # The shared-base sequence the evaluation read.  A dry run is evidence
    # about that base and no other, which is what ``promote`` publishes onto.
    sequence: int
    at: float = field(default_factory=time.monotonic)
    # Every function's own program, when this came from the fan-out.  Empty
    # for a single-program run, which is what every pre-split path still is.
    runs: tuple[FunctionRun, ...] = ()
    # The functions the evaluation was narrowed to, empty for the whole draw.
    # A reading over three of a hundred functions is evidence about three.
    scope: tuple[str, ...] = ()
    # Functions of the draw that did not spell.  The emission is still real --
    # it is what the functions that spelled produced on this base -- and
    # saying how much of the draw is missing is the difference between "this
    # is your draw" and "this is the part of it that exists".
    refused: int = 0
    # A private ``try_rule`` trial: no peer holds this, and ``promote`` is
    # what would publish the clauses behind it.
    private: bool = False
    # Rows each clause landed in the evaluation that produced this, summed
    # over its function programs.  None when the backend keeps no counters --
    # an all-zeros reading served anyway would say "nothing derives", which is
    # an attribution.
    derived: Mapping[str, int] | None = None
    # Whether a compiler has seen this emission (a finished ``try_oracle``).
    # A dry run evaluates and emits and never compiles, so a clean trial says
    # nothing about rustc; ``promote`` reports the gap rather than refusing.
    compiled: Mapping[str, object] | None = None
    # Clause identities of the exact evaluated program, including a private
    # trial. No clause bodies or independent rule store are retained here.
    rule_ids: Mapping[str, str] | None = None

    @property
    def partial(self) -> bool:
        return self.refused > 0

    @property
    def scoped(self) -> bool:
        return bool(self.scope)

    @property
    def functions(self) -> int:
        """How many functions this emission covers, spelled or not."""

        return int(self.result.functions_total or 0) or len(self.runs)

    def run(self, function: str) -> FunctionRun | None:
        for item in self.runs:
            if item.function == function:
                return item
        return None

    def with_oracle(self, verdict) -> "Emission":
        """The same emission, carrying the verdict reached about it.

        The verdict travels ON the result, so ``_result_snapshot`` spells the
        oracle block the same way for a complete draw, a partial one and a
        single program -- one shape for one thing.
        """

        from dataclasses import replace

        return replace(self, result=replace(self.result, oracle=verdict))

    def compiled_by(self, report: Mapping[str, object]) -> "Emission":
        from dataclasses import replace

        return replace(self, compiled=dict(report))

    def provenance(self, now: int) -> dict[str, object]:
        """Which run produced the C a reader is being handed.

        Both ``get_readability_score`` and ``try_oracle`` judge "whatever was last spelled",
        and neither used to say which base that was, so a score could silently
        describe an emission three peer operations old -- on a shared base,
        minutes.  The staleness is not a defect; saying nothing about it was.
        """

        report: dict[str, object] = {"staged_rules": self.sequence, "tool": self.tool}
        notes: list[str] = []
        if self.private:
            report["pending"] = True
            notes.append(
                "Historical measurement from the retired private-trial workflow. "
                "This is not evidence about the current published rule base."
            )
        if self.partial:
            report["partial"] = True
            report["functions_missing"] = self.refused
            notes.append(
                f"{self.refused} function(s) of this draw refused and are absent "
                "from what is scored here: this describes the functions that "
                "spelled, not the whole draw."
            )
        if self.scope:
            report["functions"] = list(self.scope)
            report["scoped"] = True
        age = round(time.monotonic() - float(self.at), 1)
        if age >= 0:
            report["age_s"] = age
        if self.sequence != now:
            report["base_now"] = now
            notes.append(
                "The base has moved since this was spelled, so this judges an "
                "emission no worker now holds. try_emit re-spells it."
            )
        if notes:
            # Appended, never replacing: a partial emission that is ALSO stale
            # is two facts about it, and the second overwriting the first is how
            # a worker reads a hundred-function score as its whole draw.
            report["note"] = " ".join(notes)
        return report


@dataclass(frozen=True)
class Evaluation:
    """Which run the reading tools and the rule annotations describe.

    ``read_rules`` annotates each clause with the rows it landed, and a count
    with no run behind it reads as "this clause is dead" when it means
    "nothing has been evaluated yet".  So the counts travel with the base they
    were measured at and the tool that measured them.
    """

    tool: str
    sequence: int
    ran: bool
    # Whether this was the per-function fan-out, which is every evaluation the
    # tools make now; False is the pre-split shape and the round's opening
    # state before anything has run.
    draw: bool = True
    derived: Mapping[str, int] | None = None
    # The functions whose own programs refused.  Kept because it is what makes
    # a trial's failure attributable: a base that spells 104 of 130 functions
    # is the ordinary state of a learning base, so "the dry run did not run"
    # says nothing on its own -- what says something is which functions this
    # stack refused that the base at the same sequence did not.
    refused: tuple[str, ...] = ()
    # The functions the evaluation was narrowed to, empty for the whole draw.
    # A reading over three functions can say which of THOSE the base spells
    # and nothing about the rest -- so a trial compared against it must know
    # how far it reaches.  Adopting a scoped try_emit as the whole draw's
    # baseline charged a harmless clause with every function the base was
    # already refusing outside that scope (12 of 15 on the g3 fixture).
    scope: tuple[str, ...] = ()

    def snapshot(self) -> dict[str, object]:
        report: dict[str, object] = {
            "derived_measured_at_staged_rules": self.sequence,
            "measured_by": self.tool,
            "evaluation_ran": self.ran,
            # False when this evaluation kept no per-clause counts: `derived`
            # is then absent on every clause, never 0, because 0 says "this
            # clause never fired" and absent says "nobody counted".
            "derived_counted": self.derived is not None,
        }
        if self.scope:
            report["scoped_to"] = list(self.scope)
        return report


def from_draw(
    draw: Aggregate,
    *,
    tool: str,
    sequence: int,
    scope: Sequence[str] = (),
    private: bool = False,
    verdict=None,
) -> Emission | None:
    """The draw's emission, or None when not one function spelled.

    None rather than an empty emission: "nothing spelled on this base" is the
    state ``read_rust`` must answer with the last C that DID spell, marked stale,
    and an empty emission would let a score be reported for a program that
    does not exist.
    """

    from ..pipeline.perfunction import as_run_result

    if not draw.emitted:
        return None
    return Emission(
        result=as_run_result(draw, verdict),
        tool=tool,
        sequence=sequence,
        runs=tuple(draw.runs),
        scope=tuple(scope),
        refused=len(draw.refused),
        private=private,
        derived=draw.derived,
    )


__all__ = ["Emission", "Evaluation", "from_draw"]
