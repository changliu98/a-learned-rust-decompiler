"""The high-level learner goal and optional reference material.

Codex owns its instructions, tools, session and compaction. Domain interfaces
and metric definitions are available on demand through read_guidance; they
are not repeated as a procedural system prompt.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Callable
from ..limits import get as get_limit


@dataclass(frozen=True)
class Shape:
    track: str | None = None
    judged: bool = False
    workspace: bool = False
    auto_correctness: bool = False


@dataclass(frozen=True)
class Section:
    title: str
    text: str


def _purpose(shape: Shape) -> str:
    del shape
    template = Path(__file__).resolve().parents[2] / 'codex-sdk' / 'LEARNER_TASK.md'
    return Template(template.read_text()).substitute(topic='').strip()


OUTLINE: tuple[tuple[str, Callable[[Shape], str]], ...] = (("GOAL", _purpose),)
TITLES = tuple(title for title, _ in OUTLINE)


def sections(shape: Shape) -> list[Section]:
    return [Section(title, build(shape)) for title, build in OUTLINE]


def render(parts: list[Section]) -> str:
    return "\n\n".join(part.text for part in parts if part.text) + "\n"


def _system_prompt_for(track: str | None, **context) -> str:
    return render(sections(Shape(track=track)))


# Non-SDK provider compatibility only. The SDK never invokes these summaries.
_COMPACT_MAX_TOKENS = get_limit('llm.compact_output_tokens')
_READ_RULES_COMPACT_MAX_TOKENS = get_limit('llm.rules_summary_tokens')
_COMPACTION_PROMPT = "Summarize the current work, evidence, decisions and unfinished tasks for continuation."
_READ_RULES_COMPACTION_PROMPT = "Summarize the supplied rule evidence, preserving the exact identifiers needed for continuation."


# On-demand reference material; not part of OUTLINE.

def _metric_table() -> str:
    """The harness's metrics, each with its direction and its training target, from their one definition."""

    from ..oracle.oxidizer_eval import LOWER_IS_BETTER
    from ..oracle.readability_targets import BY_METRIC, METRIC_ORDER, TYPE_F1, UNTARGETED

    rows = [("metric", "direction", "training target (DESIGN 20.40)")]
    for metric in METRIC_ORDER:
        direction = "lower" if metric in LOWER_IS_BETTER else "higher"
        target = BY_METRIC[metric].text() if metric in BY_METRIC else UNTARGETED[metric]
        rows.append((metric + (" (cyclomatic complexity)" if metric == "MCC" else ""), direction, target))
    rows.append((f"{TYPE_F1} per category (primitive, struct, enum, Option, Result, array, reference) of the "
                 "argument, return and local types against DWARF, precision and recall beside it",
                 "higher", f"over every category {BY_METRIC[TYPE_F1].text()}"))
    width = max(len(row[0]) for row in rows[:-1])
    lines = []
    for name, direction, target in rows:
        if len(name) > width:
            lines.append(f"  {name}")
            lines.append(f"  {'':{width}}  {direction:9}  {target}")
        else:
            lines.append(f"  {name:{width}}  {direction:9}  {target}")
    return "\n".join(lines)


_RUST_READING = """
Beside the harness, every emitted Rust level carries our Rust reading (DESIGN 18.5), ground truth
or not: counts taken on the emitted text and on the source function alike. It says how far the
text is from Rust as the source wrote it. The counts are read as six Rust properties, each with
the harness rows that measure the same property (DESIGN 20.208):
  safety: unsafe blocks, raw pointer uses, transmutes;
  types: the source's types recovered, `as` casts;
  borrowing: shared (`&`) and exclusive (`&mut`) borrows;
  ownership and initialization: uses of uninitialized memory (`MaybeUninit`, `assume_init`,
    `mem::zeroed`) and of manual ownership (`ManuallyDrop`, `forget`, `from_raw`, `into_raw`,
    `drop_in_place`);
  control flow: labeled jumps, loops, matches, `?` uses, iterator adaptors;
  library idiom: wrapping arithmetic, matched calls, macros and strings, extraneous calls.
Borrows, loops, matches, `?` uses and iterator adaptors read toward the source function's own
count; recovered types and matched rows read higher is better; every other count reads lower is
better. A check's summary counts, per property, the labels at the source among those that meet
the test criterion, and each label's line names its properties at the source. Of the reading's
counts only the unsafe one is part of the rotation criteria: at most the source function's own
count.
"""


_RULE_LANGUAGE = """
THE RULE LANGUAGE. A clause is a head, `:-`, a comma-separated body of goals, and a final `.`.
Capitalised names are variables, quoted text and numbers are constants, and `_` is a variable you
do not name. A ground fact is a head with no body and no `:-`, written bare; it lands only in a
relation its substep declares as vocabulary, and a source holding several ground facts of one
relation, one per line, is the table form and publishes as one operation (a fact written with a
body is a rule, and a source of them publishes as one rule per line). Negation is `not R(...)` in a
body, and every variable in it must be bound by some positive goal in the same body; an unbound
variable in a negated goal is refused, by name. A `#` comment block on the lines directly above a
clause is that clause's doc: it travels into every trace_fact result that reaches the clause, and
it is not part of the clause's identity, so adding or fixing one does not change the rule id. The
engine that evaluates the published rules refuses four more shapes, which the reference evaluator
behind standalone scripts accepts: a relation with no columns; a negated goal whose every argument
is a constant or `_`, which would test whether a whole relation is empty; a relation derived both
by an aggregate rule and by a plain rule; and a negated goal with a variable bound only by a
computed term such as `K = name(F)` rather than by a positive goal. Publication asks that engine
before anything lands and refuses these by name, publishing nothing.
"""


_ARITHMETIC = """
Integer arithmetic is written infix: `+`, `-` and `*` are operators inside a goal's terms, not
named calls. The built-in computed functions are uuid, band, bor, bxor, bnot, shl, ashr, lshr, sdiv,
srem, udiv, urem, trunc and sext; there is no `add` or `mul` in that list because addition and
multiplication are not named calls. None of them operate on text: nothing concatenates, formats,
slices or rewrites a string, so a name Rust must accept cannot be built by a computed function.
`Result = uuid("kind", Origin...)` is the computed term binding a stable u64 structure identity; it
is a function and not a fact relation, so it never appears in query_facts. The aggregates are min,
max and count; each may appear once, directly in a rule head, in a relation with exactly one
defining rule that reads only completed lower strata. A body goal naming anything outside this
vocabulary is read as an ordinary relation with no rows: it derives nothing and reports no error,
so probing for a function that does not exist is indistinguishable from a query that matched
nothing, and a body goal with the wrong arity or a transposed column derives nothing the same way;
query_facts with no relation is where a column order comes from.
"""
