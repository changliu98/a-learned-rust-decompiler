"""The round-opening payload trusted code hands the worker."""

from __future__ import annotations

import functools
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from .errors import LLMIssue
from ..rulebase.repository import RepositoryError, RuleRepository


@functools.lru_cache(maxsize=1)
def _harness_revision() -> str:
    """A digest of the trusted code this worker's observations were taken under.

    Every `.py` under `rlcrafter/`, sorted, hashed whole.  Crude on purpose: a list of
    "the files that matter" is a second source of truth that goes stale the
    first time a fix lands outside it, and the failure this answers is a worker
    unable to tell its own stale observation from a changed measurement -- which
    a false negative reintroduces in full.

    Cached for the process, which is exactly per round: a worker restarts every
    round, so the value is re-read whenever it could have changed and never
    while a turn is in flight.  Unreadable source degrades to `"unknown"` rather
    than raising; this is a hint the model reads, and nothing depends on it.
    """

    # parents[1] is the `rlcrafter` package root: this file sits one level below it,
    # and the digest must keep covering all of trusted code, not this package.
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    try:
        for path in sorted(root.rglob("*.py")):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    except OSError:
        return "unknown"
    return digest.hexdigest()[:16]


@dataclass(frozen=True)
class LLMTrigger:
    run_id: str
    source_name: str
    rule_revision: str
    track: str
    staged_rules: int
    issues: tuple[LLMIssue, ...]
    sample: int = 0
    held_out: int = 0
    substeps: tuple = ()
    claims: dict = field(default_factory=dict)
    assigned: str = ""
    r2i_threshold: float = 0.0
    staging: dict = field(default_factory=dict)
    # The oracle's standing this round (reporting._oracle_standing): rebuilt
    # from current measurements, initially unmeasured, never an issue.
    oracle: dict = field(default_factory=dict)
    rotation: dict = field(default_factory=dict)
    stop_after_tests: int = 0
    # One-function-at-a-time presentation: which function is in hand, its
    # position in the round's list, the spend on it and the advance rule.
    example: dict = field(default_factory=dict)

    def snapshot(self) -> dict[str, object]:
        value: dict[str, object] = {
            "run_id": self.run_id,
            "track": self.track,
            "you_are": self.track,
            "rule_revision": self.rule_revision,
            # The other half of what decides a result.  `rule_revision` says
            # when the rules moved, so a worker can always tell a stale
            # observation of its own from a current one -- and nothing said the
            # same about trusted code, which is repaired mid-run by design
            # here.  Measured on the glm5.3flash-migrated pool 2026-08-27: a
            # scoring fix landed between two rounds of one session, the worker
            # met its own checkpointed 9-function readability block against a
            # 1-function one, and spent a turn on "maybe the R2I scoring is
            # nondeterministic about which functions it scores" and "a
            # BUG/variation?" before parking the question unresolved.  It
            # recovered, and the belief it came close to adopting -- that the
            # measurements are not reproducible -- would have poisoned every
            # reading after it.  A digest cannot say what changed, and should
            # not: it says only which of a worker's own observations were taken
            # under different code, which is the question it could not ask.
            "harness_revision": _harness_revision(),
            "staged_rules": self.staged_rules,
            "issues": [issue.snapshot() for issue in self.issues],
        }
        if self.oracle:
            # Beside the issues, not among them: whether a correctness verdict
            # exists this round.  Every refusal the candidate cannot cause is
            # kept out of `issues` so a correct candidate can be clean, and
            # that left the trigger silent for a whole session while the gate
            # was off for an environment reason.
            value["oracle"] = dict(self.oracle)
        if self.rotation:
            value["function_rotation"] = dict(self.rotation)
        if self.example:
            value["example"] = {
                key: item for key, item in self.example.items() if key != "cursor"
            }
        if self.staging:
            value["staging"] = self.staging
        # No readability bar (DESIGN 18): the objective block that carried one is gone with it
        # (prompt cleanup, 2026-10-21); `r2i_threshold` stays for the callers that pass it.
        if self.stop_after_tests:
            value["objective"] = {
                "metric": "shipped_tests", "required_passes": self.stop_after_tests,
                "fixed_train_functions": self.sample,
                "passes": "One fresh check must report shipped_tests=pass for at least "
                          f"{self.stop_after_tests} distinct functions of this fixed TRAIN input "
                          "under the current published rule revision. The controller then stops immediately.",
                "note": "Compilation is a prerequisite. Missing, refused, unfinished and failing tests "
                        "do not pass. Publication alone does not count. This stop target does not require "
                        "every function to pass or to meet a readability target.",
            }
        # The stage block is present on a cold start too -- that is when it matters most.
        #
        # Assignment, not deliberation.  Left to choose, six workers first all
        # chose 'base' and then spent seventeen turns each reasoning about which
        # substep to take without editing anything (2026-08-21).  Trusted code
        # decides and the model is told.  `all` is the launcher's assignment
        # for a single worker: every declared substep, and every one it
        # declares, is its own.
        yours = _boxes(self.assigned)
        everything = [box.lower() for box in yours] == ["all"]
        # Arithmetic over the roster that is already in this payload, done
        # here rather than left to be inferred.  `maxsmt` sat unowned for 38
        # minutes while every evaluation in the pool died on that stage, and
        # two workers reached "nobody is on maxsmt" by reading the roster and
        # neither acted on it: a conclusion a worker derived itself is not
        # something it will spend a peer's turn on.  A claim of `all` covers
        # the whole declared set.
        claimed = [
            name for substep in self.claims.values() for name in _boxes(substep)
        ]
        declared = list(self.substeps)
        if any(name.lower() == "all" for name in claimed):
            unowned: list[str] = []
        else:
            unowned = [name for name in declared if name not in set(claimed)]
        note = ('Every declared stage is yours to edit. add_step, edit_step and delete_step change the '
                'pipeline; a stage declares its phase, inputs, outputs and a guideline, and read_guidance '
                'describes the fixed contracts.')
        value["substeps"] = {
            "steps": declared,
            "declared": declared,
            "yours": "all" if everything else (yours[0] if len(yours) == 1 else yours),
            "assigned": dict(self.claims),
            "unowned": unowned,
            "note": note,
        }
        if self.sample:
            # Only claim a judged draw when there is one.  A curriculum round
            # runs `--test-functions 0`, and the block still reported
            # "functions_you_are_judged_on: 0" beside a note promising the
            # judged functions were "drawn again every round" -- the same
            # contradiction the system prompt carried above it.
            sample: dict[str, object] = {
                "functions_you_see": self.sample,
                "check_draw": (
                    "Partitioned corpora keep the round-start function count. "
                    "Whole-module layouts take all TRAIN functions of one "
                    "uniformly selected module; its actual count can vary."
                ),
            }
            if self.held_out:
                sample["functions_you_are_judged_on"] = self.held_out
                sample["note"] = (
                    "A separate set is withheld from inspection. check runs "
                    "only its random TRAIN batch; it does not measure that "
                    "held-out set. Write rules that hold for the language."
                )
            else:
                sample["judged_sample"] = "none this round"
                sample["note"] = (
                    "check selects a fresh random TRAIN batch and "
                    "makes it the current input for inspection and repair. "
                    "Its receipt names exactly what was measured. This is "
                    "training feedback, not a held-out evaluation."
                )
            value["sample"] = sample
        return value


# Below this, the block would ride every trigger of a healthy staging cadence
# as noise; above it, the quiet is the one fact a worker cannot see from
# inside its own session.  Twenty minutes is several evaluations at the
# measured 2-6 minute cost of one.
_STAGING_QUIET_MINUTES = 20.0


def _staging_progress(repository: RuleRepository, since_sequence: int | None = None) -> dict[str, object]:
    """How long this track has published nothing, measured off the log.

    Measured on the resumed one-worker pool 2026-08-26: after one correct
    delete at 21:29 UTC the worker spent eleven of twelve rounds declaring
    the base converged -- re-running a free score on an unchanged sequence,
    publishing a status note, and deferring every design it had named as
    "waits for a longer window" -- and nothing trusted ever said out loud
    that 84 minutes had passed with zero operations while the base sat
    still.  An empty diff has the same shape as a useful one; this is the
    `still` block's lesson applied to the worker's own output.  It reports
    and never refuses: the numbers are read off the log at round start, the
    judgement stays the worker's, and a quiet round on a base a peer is
    about to fix is still sometimes exactly right.
    """

    try:
        entries = repository.entries()
        sequence = repository.sequence()
        track = repository.track
        claims = repository.claims()
    except (RepositoryError, OSError, AttributeError, TypeError):
        return {}
    if not entries:
        return {}

    def minutes_since(created_at: object) -> float | None:
        try:
            stamp = datetime.fromisoformat(str(created_at))
        except ValueError:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - stamp).total_seconds()
        return max(0.0, elapsed / 60.0)

    base_age = minutes_since(entries[-1].created_at)
    # A run starts clean (DESIGN 20.48): "yours" is what this run published.
    yours = [entry for entry in entries if entry.track == track
             and (since_sequence is None or entry.sequence > since_sequence)]
    quiet = minutes_since(yours[-1].created_at) if yours else base_age
    if quiet is None or quiet < _STAGING_QUIET_MINUTES:
        return {}
    block: dict[str, object] = {}
    if yours:
        block["your_last_publish"] = {
            "sequence": yours[-1].sequence,
            "minutes_ago": round(quiet, 1),
        }
        block["published_since_by_peers"] = sum(
            1
            for entry in entries
            if entry.sequence > yours[-1].sequence and entry.track != track
        )
    else:
        block["your_last_publish"] = "nothing in this run" if since_sequence is not None else "never in this log"
    if base_age is not None:
        block["base"] = {
            "sequence": sequence,
            "unchanged_minutes": round(base_age, 1),
        }
    # A pool of one has no peer to wait for, and that is the case where the
    # neutral sentence would be false comfort.  Claims are how the roster is
    # known here; the block fires only after twenty quiet minutes, by which
    # time every live peer has published its assignment many rounds over.
    alone = not any(name != track for name in claims)
    block["note"] = (
        "Measured off the log, refusing nothing. A round that stages nothing "
        "leaves the base exactly as it was already measured."
        + (
            " Every substep here is yours, so there is no peer whose fix you "
            "could be waiting for."
            if alone
            else " Waiting on a peer's fix is sometimes right; which case "
            "this is stays yours to judge."
        )
    )
    return block


def _boxes(value: object) -> list[str]:
    """The substeps one assignment names.  A box may be compound.

    ``--llm-substep`` has taken a comma list since the six-worker pairings and
    the trigger has split ``assigned`` on commas ever since, but the two places
    that ask *which substeps have an owner* compared the whole claim string to
    a stage name.  So a worker on ``ast,memory`` owned a stage called
    "ast,memory" that does not exist, and both ``ast`` and ``memory`` were
    reported unowned -- in the one payload that exists to say out loud what a
    worker will not act on if it has to derive it (`maxsmt` sat unowned for 38
    minutes while every evaluation died on it).  Latent through oxgamma's waves
    2-4, where three of eight boxes were compound; total at a roster of one,
    where the single worker owns all eight substeps in one box and every one of
    them read as unowned.
    """

    return [part.strip() for part in str(value or "").split(",") if part.strip()]
