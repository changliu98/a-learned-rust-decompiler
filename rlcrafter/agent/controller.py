"""The round loop: one worker's turns against the provider and the tools."""

from __future__ import annotations

from ..limits import get as get_limit

import json
import time
import uuid
from dataclasses import replace
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence
from .errors import LLMError, LLMIssue
from .inputs import _input_read, _module_functions, _module_is_lifted, _source_digest
from .prompts import _COMPACTION_PROMPT, _COMPACT_MAX_TOKENS, _READ_RULES_COMPACTION_PROMPT, _READ_RULES_COMPACT_MAX_TOKENS, _system_prompt_for
from .provider import LLMProvider, _MAX_TOOL_CALLS_PER_TURN
from .reporting import _DEFAULT_R2I_THRESHOLD, _cold_start_issue, _oracle_standing
from .schema import _tool_schemas_for
from .observation import MessageDesk
from .session import TRIGGER_LABEL, _PROSE_ONLY_LIMIT, _assistant_message, _closing_tool_messages, _compact_rejected_tool_result, _context_rejected, _drop_oldest_half, _estimated_tokens, _journal_tool_result, _journal_value, _near_context_limit, _past_read_rules_floor, _prose_only_nudge, _prose_tool_attempt, _raw_read_rules_results, _turn_cap, _turn_cut_note, _completion_tokens, _slim_restored_messages, _unsendable, _why_unsendable
from .session import _sdk_context
from .tools import LLMTools
from .trigger import LLMTrigger, _staging_progress
from ..pipeline.decompiler import Decompiler, RunResult
from ..rulebase.repository import RepositoryError, RuleRepository
from ..reader.facts import AssemblyModule
from ..pipeline import phase


def _intent(response, call) -> str:
    """What the worker was doing when it made a call: its own words and the call.

    Handed to a processing request with a result too large for the
    conversation, so the report it writes can answer the question asked.
    """

    said = (response.content or "").strip()
    try:
        arguments = json.dumps(call.arguments, sort_keys=True)
    except (TypeError, ValueError):
        arguments = str(call.arguments)
    return (f"{said}\n\n" if said else "") + f"It called {call.name}({arguments})."


def _closing_margin() -> int:
    """Pool turns (or staged edits) before a rotation boundary at which the closing notice goes out.

    About two responses per worker: the pool's worker count when the launcher
    says it (RLCRAFTER_POOL_WORKERS), eight otherwise.  Under the edits basis the
    same number of staged operations is the margin.
    """

    workers = get_limit("concurrency.pool_workers")
    return max(8, 2 * workers)


class LLMController:
    """Start from source facts; evaluate and judge through the worker's tools."""

    def __init__(
        self,
        provider: LLMProvider,
        repository: RuleRepository,
        *,
        max_turns: int = get_limit("learning.model_turns"),
        context_window: int | None = None,
        substep: str = "",
        rotation_interval: int = 0,
        rotation_epoch: int = 0,
        rotation_basis: str = "turns",
        check_corpus: Path | None = None,
        stop_after_tests: int = 0,
        r2i_threshold: float = _DEFAULT_R2I_THRESHOLD,
        examples_one_by_one: bool = False,
        example_max_checks: int = get_limit("learning.batch_checks"),
        example_max_seconds: int = get_limit("learning.batch_seconds"),
        example_max_tool_calls: int = get_limit("learning.batch_tool_calls"),
    ):
        self.r2i_threshold = float(r2i_threshold)
        # An assignment may name more than one substep. There are eight
        # substeps and a pool is not always eight workers wide; the rule that
        # every substep gets a worker is the one CLAUDE.md calls absolute -- an
        # unowned substep publishes whatever its scaffolding publishes and that
        # silently becomes the shape of the output -- so a narrower pool pairs
        # substeps onto workers rather than leaving any unowned. The first name
        # is where the worker starts; the rest are also its own.
        self.substeps_assigned = tuple(
            part.strip() for part in str(substep or "").split(",") if part.strip()
        )
        self.substep = ",".join(self.substeps_assigned)
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 0:
            raise ValueError("max_turns must be a non-negative integer")
        for name, value in (("rotation_interval", rotation_interval), ("rotation_epoch", rotation_epoch)):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        # What the rotation interval counts: "turns" is main LLM responses
        # summed across the pool (POOL_TURNS.json); "edits" is operations
        # staged into the shared rule base by any worker (RULES.log lines).
        # Chang, 2026-09-24, for the ExeBench ELF pool: "rotate like 500 rule
        # edits".  A pool that stages nothing under the edits basis holds its
        # draw until it does; the ten-minute monitor is the guard there.
        if rotation_basis not in ("turns", "edits"):
            raise ValueError("rotation_basis must be 'turns' or 'edits'")
        if context_window is None:
            context_window = getattr(provider, "context_window", 0)
            if not context_window:
                discover = getattr(provider, "discover_context_window", None)
                if callable(discover):
                    context_window = discover()
        if (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or context_window < 0
        ):
            raise ValueError("context_window must be a non-negative integer")
        self.provider = provider
        self.repository = repository
        self.max_turns = max_turns
        self.context_window = context_window
        self.rotation_interval = rotation_interval
        self.rotation_epoch = rotation_epoch
        self.rotation_basis = rotation_basis
        self.check_corpus = check_corpus.resolve() if check_corpus is not None else None
        if type(stop_after_tests) is not int or stop_after_tests < 0:
            raise ValueError("stop_after_tests must be a non-negative integer")
        if stop_after_tests and (self.check_corpus or self.rotation_interval):
            raise ValueError("test-pass early stopping requires a fixed loaded input, without corpus sampling or rotation")
        self.stop_after_tests = stop_after_tests
        self.stop_result: dict | None = None
        # The sample this worker's rules are judged on. The model never reads
        # its facts: a rule that only fits what it inspected fails here.
        self.held_out: AssemblyModule | None = None
        # Whether the input is lifted, learned when run() receives the module;
        # it decides whether the prompt carries the de-lifting ladder.
        self.lifted = False
        # The assembly reader's name for the input's machine, learned the same
        # way; the prompt names it instead of assuming one.
        self.machine = ""
        # How the round's ELFs were read (DESIGN 20.38): whole, or from their
        # labels' entries; learned from the loaded input, said by the prompt.
        self.input_read = "function"
        # One function at a time (Chang, 2026-09-24): the round's list is
        # presented one function at a time, `check` judges the function in
        # hand and rotates to the next on a pass, or once this many checks
        # were spent on it (0 = no limit: it stays until it passes).
        if type(example_max_checks) is not int or example_max_checks < 0:
            raise ValueError("example_max_checks must be a non-negative integer")
        # And once it has been in hand this many seconds (0 = no time budget),
        # at the first turn boundary after (Chang, 2026-09-25: "enforce the
        # humaneval and mbpp rotation like every 15 min").
        if type(example_max_seconds) is not int or example_max_seconds < 0:
            raise ValueError("example_max_seconds must be a non-negative integer")
        if type(example_max_tool_calls) is not int or example_max_tool_calls < 0:
            raise ValueError("example_max_tool_calls must be a non-negative integer")
        if examples_one_by_one and stop_after_tests:
            raise ValueError(
                "test-pass early stopping needs a check over the whole fixed input; "
                "one-function-at-a-time presentation checks one function at a time"
            )
        self.examples_one_by_one = bool(examples_one_by_one)
        # Every message the model reads goes through this one desk
        # (rlcrafter/agent/observation.py); it is opened per round, with the
        # round's worker state.
        self._desk: MessageDesk | None = None
        self.example_max_checks = example_max_checks
        self.example_max_seconds = example_max_seconds
        self.example_max_tool_calls = example_max_tool_calls
        self.example_grouped = False

    def _store(self):
        return self._desk.store if self._desk is not None else None

    def _deliver(self, kind: str, payload: object, *, label: str = "") -> str:
        """A controller-built message, rendered and delivered by the desk."""

        assert self._desk is not None
        content, _info = self._desk.deliver(kind, payload, label=label)
        return content

    def _deliver_tool(self, name: str, outcome: Mapping[str, object], *, intent: str = "") -> tuple[str, dict]:
        """One tool result, rendered and delivered; the delivery is journalled beside it."""

        assert self._desk is not None
        return self._desk.deliver(
            name, outcome, intent=intent, label=f"{name} result",
            meta={"staged_rules": outcome.get("staged_rules"), "tool": name},
        )

    def _prompt_layout(self):
        """The member's lane layout with each lane's substeps as the base records them now (DESIGN 20.39)."""
        from .team import prompt_layout
        return prompt_layout(getattr(self, "team_layout", None), self.repository.directory)

    def _example_prompt(self) -> dict[str, object] | None:
        """What the system prompt says about one-at-a-time presentation."""

        if not self.examples_one_by_one:
            return None
        return {
            "max_checks": self.example_max_checks,
            "max_seconds": self.example_max_seconds,
            "max_tool_calls": self.example_max_tool_calls,
            "r2i_threshold": self.r2i_threshold,
            "grouped": self.example_grouped,
            "binary": getattr(self, "example_binary", None),
            "program": getattr(self, "example_program", None),
            "cohort": getattr(self, "example_cohort", None),
            "target_tests": getattr(self, "example_target_tests", None),
            "rotate_on_pass": get_limit("learning.batch_rotate_on_pass"),
        }

    def _compact_read_rules_results(
        self,
        messages: list[dict[str, object]],
        pending: Sequence[tuple[int, str, Mapping[str, object]]],
    ) -> list[dict[str, object]]:
        """Replace raw rule observations after the main continuation consumed them.

        Each request is a fork of the exact messages handed to the successful
        main completion.  The fork can therefore decide what matters in the
        context that caused the read without changing the continuation that saw
        the full result.  Replacements are applied only after every fork returns
        a valid checkpoint, so one bad summary leaves this in-memory turn
        untouched just as whole-context compaction does.

        **A fork that answers badly degrades; it does not end the round.**  Both
        failure branches used to raise, and a raise here kills the round --
        which cost the `hev23full` pool the *only* round in its life that ever
        logged an END line: worker_02, round 4, "LLM returned an empty
        read_rules checkpoint", status 1.  Nothing was wrong with the base, the
        session or the tools; a summarising fork returned nothing.  The raw
        result is worth keeping and the round is worth more, so the observation
        stays exactly as it was and the reason is returned for the journal.
        """

        fork_base = [dict(message) for message in messages]
        replacements: list[tuple[int, str]] = []
        skipped: list[dict[str, object]] = []
        for index, identifier, raw in pending:
            compact_input = [dict(message) for message in fork_base]
            compact_input.append(
                {
                    "role": "user",
                    "content": _READ_RULES_COMPACTION_PROMPT.format(
                        tool_call_id=json.dumps(identifier)
                    ),
                }
            )
            try:
                response = self.provider.complete(
                    compact_input,
                    (),
                    max_tokens=_READ_RULES_COMPACT_MAX_TOKENS,
                )
            except LLMError as error:
                skipped.append({"tool_call_id": identifier, "reason": str(error)})
                continue
            if response.tool_calls:
                skipped.append(
                    {
                        "tool_call_id": identifier,
                        "reason": "the read_rules checkpoint fork called a tool",
                    }
                )
                continue
            summary = response.content.strip() or response.reasoning.strip()
            if not summary:
                skipped.append(
                    {
                        "tool_call_id": identifier,
                        "reason": "the read_rules checkpoint fork returned nothing",
                    }
                )
                continue
            stored = raw.get("observation")
            if stored or "track" not in raw:
                replacements.append((index, (
                    "[read_rules record" + (f" · observation {stored}" if stored else "") + " · your summary]\n"
                    + summary + "\n\n"
                    + (f"The complete read_rules result is stored: read_observation(id=\"{stored}\"). "
                       if stored else "")
                    + "Call read_rules again when exact current clauses or operations are needed."
                )))
                continue
            replacement = {
                "read_rules_compacted": True,
                "track": raw["track"],
                "revision": raw["revision"],
                "staged_rules": raw["staged_rules"],
                "summary": summary,
                "instruction": (
                    "This is your compact record of a historical read_rules "
                    "observation. Call read_rules again when exact current "
                    "clauses or operations are needed."
                ),
            }
            replacements.append((index, json.dumps(replacement, sort_keys=True)))

        for index, content in replacements:
            messages[index]["content"] = content
        return skipped

    def _current_state(self, tools: LLMTools, trigger: LLMTrigger) -> dict[str, object]:
        """The state a fresh payload carries: the trigger re-read, the oracle standing, the base, the issues.

        A compaction and the start of a stateless run (DESIGN 20.43) both rebuild the conversation from it.
        """

        # Same snapshot as every other trigger: a compacted session that lost
        # `substeps.yours` had nothing left telling it what it owns.
        #
        # Re-read here rather than taken from the round-start trigger, because a
        # round is a restart boundary and not a work boundary: by the time a
        # session compacts, peers may have moved off the roster the round opened
        # with, and a stale roster is the same stale-payload failure as a stale
        # system prompt.
        current = trigger
        claim_rows = tools._live_claims()
        started = getattr(tools, "run_started", None)
        # Only when something came back: `claims()` answers `{}` for "no claims
        # file yet" and for a read that failed, and the two are not tellable
        # apart here.  Rebuilding off an empty read would blank the roster in
        # the one payload that carries it across a compaction.
        if claim_rows or started:
            current = replace(
                trigger,
                claims={
                    track: entry.get("substep")
                    for track, entry in sorted(claim_rows.items())
                },
                staging=_staging_progress(self.repository, (started or {}).get("sequence")),
            )
        # The function in hand, read now for the same reason: the round-start
        # trigger names the list's first function with nothing spent on it,
        # and re-served after a compaction it told workers the wrong function
        # (2026-09-25: three learning agents spent turns re-deriving which one
        # was in hand -- and under a time budget its clock would be wrong too).
        if tools.examples is not None:
            current = replace(current, example=tools.example_snapshot() or {})
        overview = tools.rulebase_overview()
        cohort = tools.workspace_cohort_current() if tools.workspace is not None else None
        return {
            **current.snapshot(),
            **({"example": {key: value for key, value in tools.example_snapshot().items()
                            if key != "cursor"}} if tools.examples is not None else {}),
            "oracle": _oracle_standing(tools.last_result) if tools.last_result is not None else {
                "status": "unmeasured", "note": "No C has been evaluated on this input yet."
            },
            "rule_revision": overview['revision'],
            "staged_rules": overview['sequence'],
            "rulebase_overview": overview,
            **({'team_cohort_check': cohort} if cohort else {}),
            "issues": [issue.snapshot() for issue in tools.issues],
            **({"last_evaluation": self._desk.last_evaluation()} if self._desk is not None
               and self._desk.last_evaluation() else {}),
        }

    def _system_message(self) -> dict[str, object]:
        return {
            "role": "system",
            "content": _system_prompt_for(
                self.repository.track,
                judged=self.held_out is not None,
                r2i_threshold=self.r2i_threshold,
                lifted=self.lifted,
                stop_after_tests=self.stop_after_tests,
                machine=self.machine,
                input_read=self.input_read,
                binary_unit=getattr(self, "binary_unit", None),
                examples=self._example_prompt(),
                layout=self._prompt_layout(),
                cohort_checks=getattr(self, "team_cohort_checks", False),
            ),
        }

    def _round_continues(self) -> bool:
        """Whether this process continues a round the kernel's out-of-memory kill interrupted (DESIGN 20.63).

        The relay marks the next attempt's ``ROUND.json`` with the kill's record (``continues_runs``,
        ``after_out_of_memory``); a launch after a stop is a new attempt of the round without a kill behind it, and
        its runs start clean (DESIGN 20.48). A mark without the kill's record is no continuation: the relay of
        2026-10-24 wrote one at every resume, and the relaunch of 18:57Z continued every track's run of 16:58Z.
        """

        try:
            state = json.loads((self.repository.directory.parent / "ROUND.json").read_text())
        except (OSError, ValueError, AttributeError):
            return False
        return isinstance(state, dict) and bool(state.get("continues_runs")) and bool(state.get("after_out_of_memory"))

    def _fresh_run_messages(self, tools: LLMTools, trigger: LLMTrigger) -> list[dict[str, object]]:
        """A new run's whole conversation (DESIGN 20.43, Chang 2026-10-21): the system prompt and the state now.

        Nothing of an earlier run's conversation is in it. What carries forward is the shared record the learner
        reads with its tools; the newest team cohort check comes with the state, and the lane's handoff record
        when its last run left one (DESIGN 20.63).
        """

        state = {"run_start": {"instruction": "A new run with a fresh conversation: nothing of an earlier run's "
                                              "conversation is in it. Read what you need with your tools."},
                 **self._current_state(tools, trigger)}
        handoff = tools.handoff_for_run() if hasattr(tools, "handoff_for_run") else None
        if handoff:
            state["handoff"] = handoff
        return [self._system_message(),
                {"role": "user", "content": self._deliver("run_start", state, label="run start")}]

    def _sdk_compacted_messages(self, tools: LLMTools, trigger: LLMTrigger, context) -> list[dict[str, object]]:
        """Refresh the native mirror after the SDK has summarized its own context.

        No second model summary and no new run: workspaces, claims, drafts and
        handoffs remain in place. Full prior messages are already journaled.
        The SDK retains its reasoning summary; this adds current measured state.
        """
        state = {**self._current_state(tools, trigger), 'context_refresh': {
            **context, 'instruction': 'The SDK compacted its conversation. Continue this same run with '
            'its summary and this refreshed state. Your workspaces and drafts are unchanged.'}}
        return [self._system_message(), {'role': 'user', 'content': self._deliver(
            'sdk_compaction', state, label='state after SDK compaction')}]

    def _compact_messages(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: LLMTools,
        trigger: LLMTrigger,
        *,
        rejection: LLMError | None = None,
    ) -> list[dict[str, object]]:
        compact_input = [dict(message) for message in messages]
        compact_input.append({"role": "user", "content": _COMPACTION_PROMPT})
        dropped_total = 0
        if rejection is not None:
            if _compact_rejected_tool_result(compact_input, rejection, self._store()) is None:
                # Nothing to trim, and the endpoint refused the size: a session
                # whose weight is assistant reasoning rather than tool results.
                # This used to `raise rejection` here, which ended the round
                # before the drop-oldest-half escape in the loop below could
                # run -- and a restored session that cannot be sent is restored
                # again next round, so every round died the same way: qwen-he130
                # worker_07, 2026-09-01, rounds 58-64 at 40s each, seven
                # compaction events carrying the same 400, until an operator
                # scrubbed SESSION.json by hand (663 KB, 66 messages, largest
                # 41 KB of assistant text).  Halve it here instead and let the
                # summary loop halve again if it must; only a session that
                # cannot be halved at all still raises.
                #
                # A silent endpoint arrives here for the same reason and gets
                # the same treatment: it refused the size without saying so,
                # and the hand-scrub above is exactly what an operator did
                # again on 2026-09-04 for mbpp/worker_02 and worker_03.  So
                # does an error that ENDS a silent episode: the same payload
                # drew nothing first, and the status that came after is that
                # refusal with a number on it.
                if not _unsendable(rejection):
                    raise rejection
                dropped = _drop_oldest_half(compact_input)
                if dropped is None:
                    raise rejection
                dropped_total += dropped
        # An empty or tool-calling checkpoint response is retried before it is
        # allowed to matter.  Ox-alpha returns the occasional zero-content
        # response as an ordinary habit -- 58 of 123 no-tool-call turns across
        # the earlier pools carried no content at all -- and the first time
        # the RLCRAFTER_LLM_COMPACT_AT floor made proactive compaction fire on this
        # endpoint (oxbeta, 2026-08-24 11:06), the summary call drew one and
        # the raise below ended a round that was mid-repair.  A model habit
        # cannot be a round-fatal event on a path trusted code chose to take.
        summary = ""
        for _attempt in range(3):
            while True:
                try:
                    response = self.provider.complete(
                        compact_input,
                        (),
                        max_tokens=_COMPACT_MAX_TOKENS,
                    )
                    break
                except LLMError as caught:
                    if _compact_rejected_tool_result(compact_input, caught, self._store()) is None:
                        # Nothing left worth trimming, and the endpoint still
                        # refuses the size.  Summarising a conversation that
                        # cannot be sent is not a thing that can succeed, so
                        # drop the oldest half of it and ask again: the whole
                        # point of this call is to replace old turns with a
                        # summary, and a summary of the recent half is worth
                        # more than a round that dies here.  Without this the
                        # loop had no exit at all -- ojoint worker_05,
                        # 2026-08-31, ~2,000 rejected requests in 50 minutes.
                        #
                        # Silence counts as a refusal of the size here for the
                        # same reason it does at the turn loop that sent us:
                        # the summary call carries the very conversation that
                        # went unanswered, so re-asking it whole is the repeat
                        # that already failed.  Halving is the one shrink that
                        # needs no endpoint.
                        if not _unsendable(caught):
                            raise
                        dropped = _drop_oldest_half(compact_input)
                        if dropped is None:
                            raise
                        dropped_total += dropped
                        continue
            if response.tool_calls:
                continue
            summary = response.content.strip() or response.reasoning.strip()
            if summary:
                break
        if not summary:
            # Proactive compaction (floor or 80% mark) degrades: the session
            # goes on uncompacted and the next turn tries again.  A compaction
            # forced by the endpoint rejecting the context cannot degrade --
            # re-sending the same messages would be re-sending the request
            # that was just refused -- so only that path still raises.
            if rejection is None:
                return [dict(message) for message in messages]
            raise LLMError(
                "LLM returned an empty context checkpoint three times while "
                "the endpoint rejects the uncompacted context"
            )
        checkpoint = {
            **self._current_state(tools, trigger),
            "context_checkpoint": {
                "summary": summary,
                "instruction": (
                    "Continue the repair with your tools. The shared rule base "
                    "is unchanged by this compaction and already holds everything "
                    "you and your peers staged; do not restage those rules. Use "
                    "read_rules when exact current clauses are needed."
                ),
            },
        }
        if dropped_total:
            # Said, not hidden: the summary above covers only what survived
            # the halving, and the worker should know its record has a hole.
            checkpoint["context_checkpoint"]["discarded_unsummarized"] = dropped_total
            checkpoint["context_checkpoint"]["instruction"] += (
                f" {dropped_total} older message(s) were discarded without a "
                "summary because the endpoint refused the session's size; "
                "nothing staged was lost, only your record of reading it."
            )
        return [
            {
                "role": "system",
                "content": _system_prompt_for(
                    self.repository.track,
                    judged=self.held_out is not None,
                    r2i_threshold=self.r2i_threshold,
                    lifted=self.lifted,
                    stop_after_tests=self.stop_after_tests,
                    machine=self.machine,
                    input_read=self.input_read,
                    binary_unit=getattr(self, "binary_unit", None),
                    examples=self._example_prompt(),
                    layout=self._prompt_layout(),
                    cohort_checks=getattr(self, "team_cohort_checks", False),
                ),
            },
            {
                "role": "user",
                "content": self._deliver("context_checkpoint", checkpoint, label="context checkpoint"),
            },
        ]

    def _at_shared_base(
        self, decompiler: Decompiler, program, llvm: AssemblyModule
    ) -> Decompiler:
        """Rebuild the run against the shared base as it stands right now."""

        return Decompiler(
            self.repository.shipped_rules,
            backend=decompiler.engine.backend,
            max_facts=decompiler.engine.max_facts,
            max_derivations=decompiler.engine.max_derivations,
            oracle=decompiler.oracle,
            program=program,
            evaluation_mode=decompiler.engine.evaluation_mode,
        )

    def _pool_turns(self, *, completed=False) -> int:
        # The counter has its own repository transaction. Waiting for a
        # publication to finish must not stall every peer conversation.
        gate = getattr(self, 'team_gate', None)
        with gate.model_wait() if gate is not None else nullcontext():
            return self.repository.pool_turns(completed=completed)

    def _rotation_total(self) -> int:
        """The pool-wide count the rotation boundary is measured against."""

        if self.rotation_basis == "edits":
            return self.repository.sequence()
        return self._pool_turns()

    def _rotation_unit(self) -> str:
        return "staged edits" if self.rotation_basis == "edits" else "pool turns"

    def _rotation_key(self) -> str:
        return "staged_edits" if self.rotation_basis == "edits" else "pool_turns"

    def _rotation_record(self, pool_turn: int | None) -> dict:
        """The opening trigger's statement of the boundary, in the basis's own words."""

        boundary = (self.rotation_epoch + 1) * self.rotation_interval
        if self.rotation_basis == "edits":
            return {
                "epoch": self.rotation_epoch,
                "basis": "staged_edits",
                "every_staged_edits": self.rotation_interval,
                "staged_edits_at_start": self.repository.sequence(),
                "pool_turns_at_start": pool_turn,
                "next_boundary": boundary,
                "note": (
                    "Operations staged into the shared rule base by any worker in "
                    "this pool count toward the boundary: every accepted edit_rule, "
                    "edit_reader, interface or delete entry is one, so the "
                    "staged_rules number in every result is the count. Main LLM "
                    "responses do not count. The run closes with check and advances "
                    "the function batch there. Published rules and "
                    "your saved design carry forward."
                ),
            }
        return {
            "epoch": self.rotation_epoch,
            "basis": "pool_turns",
            "every_pool_turns": self.rotation_interval,
            "pool_turns_at_start": pool_turn,
            "next_boundary": boundary,
            "note": (
                "Main LLM responses across all workers in this pool count "
                "toward the boundary. The run closes with check and advances "
                "the function batch there. Published rules "
                "and your saved design carry forward."
            ),
        }

    def run(self, decompiler: Decompiler, llvm: AssemblyModule) -> RunResult | None:
        from ..training_isolation import require_learning_boundary
        require_learning_boundary()
        if get_limit('learning.workspace') and getattr(self, 'workspace', None) is None:
            raise LLMError('the workspace profile requires the authorized shared two-worker controller')
        self.binary_unit = getattr(decompiler.oracle, 'binary_contract', None)
        if self.stop_after_tests > len(_module_functions(llvm)):
            raise ValueError("test-pass stop count exceeds the fixed input's function count")
        run_id = str(uuid.uuid4())
        self.lifted = _module_is_lifted(llvm)
        self.machine = getattr(llvm, "machine", "")
        self.input_read = _input_read(llvm)
        pool_turn = self._pool_turns() if self.rotation_interval else None
        overlay = self.repository.overlay()
        if overlay.program.revision != decompiler.program.revision:
            # Peers stage while this worker loads its input, and loading a real
            # lifted binary takes minutes. What this worker evaluates is the
            # shared base as it stands now, not whichever snapshot it happened to
            # read before the frontend ran; a stale snapshot is not an error.
            decompiler = self._at_shared_base(decompiler, overlay.program, llvm)
        # Resolve the presented input before its mandatory opening check.
        # Every learner starts with a measurement of this entire batch.
        tools = LLMTools(
            decompiler,
            self.repository,
            overlay,
            llvm,
            result=None,
            error=None,
            issues=(),
            r2i_threshold=self.r2i_threshold,
        )
        tools.held_out = self.held_out
        tools.check_corpus = self.check_corpus
        tools.team_shared = getattr(self, 'team_shared', None)
        tools.workspace = getattr(self, 'workspace', None)
        tools.team_gate = getattr(self, 'team_gate', None)
        tools.team_layout = self._prompt_layout()
        # The team's tracks, for a handover's member check; a lane routes nothing (DESIGN 20.50).
        tools.team_tracks = [str(lane.get('track')) for lane in (getattr(self, 'team_layout', None) or {}).get('lanes') or ()]

        def journal(**fields) -> None:
            self.repository.record_turn({
                "at": datetime.now(timezone.utc).isoformat(), "run_id": run_id,
                "track": self.repository.track or "(default)",
                **{key: _journal_value(value) for key, value in fields.items()},
            })

        self._desk = MessageDesk(self.provider, tools.observations, context_window=self.context_window,
                                 record=journal)
        # One map, shared: the desk writes which observation last rendered each
        # function, read_feedback reads it; and the page a reading tool returns
        # is what the desk would place whole.
        self._desk.latest_evaluation = tools.latest_evaluation
        tools.read_budget = self._desk.limit("read_observation")
        tools.stop_after_tests = self.stop_after_tests
        tools.stop_test_functions = _module_functions(llvm)
        restored = None
        if self.examples_one_by_one:
            # The checkpoint is read first: its cursor says which function of
            # this list was in hand, so the same one is presented again and
            # the chat can resume.  A checkpoint from another list starts over.
            restored = self.repository.restore_session(
                source_digest=_source_digest(llvm), allow_input_change=True,
            )
            tools.begin_examples(
                _module_functions(llvm),
                max_checks=self.example_max_checks,
                max_seconds=self.example_max_seconds,
                max_tool_calls=self.example_max_tool_calls,
                restored=getattr(restored, "cursor", None),
            )
            tools.present_example(self.repository.sequence())
            self.example_grouped = bool(tools.examples.groups)
            self.example_binary = getattr(tools.round_module, "draw", {}).get("binary")
            self.example_program = getattr(tools.round_module, "draw", {}).get("program")
            self.example_cohort = getattr(tools.round_module, "draw", {}).get("cohort")
            self.example_target_tests = getattr(tools.round_module, "draw", {}).get("target_tests")
        self.repository.record_turn(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "track": self.repository.track or "(default)",
                "source": llvm.source_name,
                "turn": 0,
                "staged_rules": self.repository.sequence(),
                "revision": overlay.program.revision,
                **({"pool_turn": pool_turn, "rotation_epoch": self.rotation_epoch}
                   if self.rotation_interval else {}),
                "event": "round_start",
                "evaluation": "opening_check_pending",
                "functions": list(_module_functions(llvm)),
                # The binaries drawn from the frozen training set for this
                # round (rlcrafter/reader/training.py): seed, functions, labels.
                **({"draw": dict(llvm.draw)} if getattr(llvm, "draw", None) else {}),
            }
        )
        opening_functions = list(_module_functions(tools.llvm))
        if (self.repository.directory.parent / "STOP").exists():
            raise LLMError("stop requested before the opening batch check")
        phase.note("opening_check", functions=len(opening_functions))
        journal(event="round_opening_check_started", by="controller", turn=0,
                functions=opening_functions, source=tools.llvm.source_name)
        opening_started = time.monotonic()
        # Chang, 2026-10-10: "reuse the last complete measurement".  When the
        # last complete check measured this exact input on this exact revision,
        # framework, toolchain and limits, serve it instead of evaluating again
        # (rlcrafter/agent/check_receipt.py); anything else measures as before.
        workspace_fault = None
        out_of_memory = False
        try:
            from .team_evidence import shared_opening
            if tools.workspace is not None:
                # Blocking style (2026-10-15): the first turn waits for the
                # complete opening measurement, run in an evaluation lane and
                # shared with the peer's opening of the same revision.
                try:
                    served = tools.workspace_opening('opening-' + run_id)
                except Exception as error:  # noqa: BLE001 - reported as the opening's harness fault
                    served, workspace_fault = None, f"{type(error).__name__}: {error}"
                    out_of_memory = type(error).__name__ == "OutOfMemory"
            else:
                served = shared_opening(tools)
            if served is None and tools.workspace is None:
                served = tools.served_opening_check()
        except Exception as error:  # noqa: BLE001 - a stored measurement never blocks a fresh one
            served = None
            tools.measurement_reuse = {"served": False, "why": f"{type(error).__name__}: {error}"}
        if workspace_fault is not None and out_of_memory:
            # DESIGN 20.37: the opening of this revision ran out of memory once;
            # it is not measured again here, and the learner gets its turn.
            opening = {"ok": False, "kind": "out_of_memory", "error": workspace_fault,
                       "opening_check": {"by": "controller", "functions": opening_functions},
                       "note": ("The opening measurement of this revision ran out of the container's memory and is "
                                "not measured again automatically; this is not a batch pass. The out-of-memory "
                                "notice says which evaluations ran and which relations held the memory.")}
            tools.issues = (LLMIssue("run", "out_of_memory", workspace_fault),)
        elif workspace_fault is not None:
            opening = {"ok": False, "kind": "harness_fault", "error": workspace_fault,
                       "opening_check": {"by": "controller", "functions": opening_functions},
                       "note": "The opening check failed inside the harness; this is not a batch pass."}
            tools.issues = (LLMIssue("run", "opening_check_failed", workspace_fault),)
        elif served is not None:
            opening = {"ok": True, **served}
        else:
            try:
                opening = {"ok": True, **tools.opening_check()}
            except Exception as error:  # noqa: BLE001 - infrastructure faults are feedback
                detail = f"{type(error).__name__}: {error}"
                opening = {"ok": False, "kind": "harness_fault", "error": detail,
                           "opening_check": {"by": "controller", "functions": opening_functions},
                           "note": "The opening check failed inside the harness; this is not a batch pass."}
                tools.issues = (LLMIssue("run", "opening_check_failed", detail),)
        from .team_evidence import keep_shared_opening
        keep_shared_opening(tools, opening)
        journal(event="round_opening_check", by="controller", turn=0,
                counted_as_check=False, counted_as_tool_call=False,
                measurement_scope=opening_functions,
                took_s=round(time.monotonic() - opening_started, 2),
                measurement_reuse=getattr(tools, "measurement_reuse", None),
                result=_journal_tool_result("check", opening))
        phase.note("opening_check_done",
                   functions=len(opening_functions), ok=opening["ok"])
        from ..rulebase.policy import empty_implementation
        if empty_implementation(tools.overlay.program):
            tools.issues = (_cold_start_issue(), *tools.issues)
        issues = tools.issues
        if self.substep:
            # Publish BEFORE the roster below is read, not after.  The other
            # order put this worker's own previous-launch substep into the
            # trigger it is handed now: worker_01 was told `yours:
            # restructure` beside `assigned: {worker_01: ast}` and spent its
            # first turn deciding which to believe, concluding the roster was
            # "perhaps intentional noise".  Eight workers start within seconds
            # of each other, so reading first made most of the map one launch
            # stale, and the system prompt's claim that the assignment "is
            # already published to your peers" was false exactly when the
            # worker first read it.  Publishing the assignment the same way a
            # declaration is published keeps a peer from having to tell the two
            # apart.
            try:
                # One claim carrying every name it owns: the roster is keyed by
                # track, so a second call would overwrite the first and a peer
                # would see half the assignment.
                #
                # `assigned=True`: this is the launcher's deal, not the worker's
                # declaration, and a worker restarts every round.  Written as a
                # claim it rewrote the roster back to the deal every round and
                # erased where the pool had actually gone -- CLAIMS.json showed
                # six workers neatly spread over six substeps while all six were
                # staging into `ast` (hev23full, 2026-08-24).  A roster peers act
                # on may be wrong about the plan; it must not be wrong about the
                # pool.
                self.repository.claim_substep(self.substep, assigned=True)
            except (RepositoryError, TypeError):
                pass
        claim_rows = self.repository.claims()
        trigger = LLMTrigger(
            run_id,
            llvm.source_name,
            str(opening.get("revision") or tools.overlay.program.revision),
            tools.track,
            int(opening.get("staged_rules", self.repository.sequence())),
            tuple(issues),
            sample=len(_module_functions(llvm)),
            held_out=(
                len(_module_functions(self.held_out))
                if self.held_out is not None
                else 0
            ),
            substeps=tuple(
                sorted(
                    stage.name
                    for stage in decompiler.engine.pipeline
                    if stage.name
                )
            ),
            assigned=self.substep,
            r2i_threshold=self.r2i_threshold,
            claims={
                track: entry.get("substep")
                for track, entry in sorted(claim_rows.items())
            },
            stop_after_tests=self.stop_after_tests,
            staging=_staging_progress(self.repository),
            oracle=_oracle_standing(tools.last_result) or {
                "status": "no_verdict", "note": "See the opening check for emission refusals or infrastructure faults."},
            rotation=self._rotation_record(pool_turn) if self.rotation_interval else {},
            example=tools.example_snapshot() or {},
        )
        source_digest = _source_digest(tools.llvm)
        if self.examples_one_by_one:
            # The chat resumes when it was about the function now in hand.
            input_changed = restored is not None and restored.source_digest != source_digest
        else:
            restored = self.repository.restore_session(
                source_digest=source_digest,
                allow_input_change=bool(self.rotation_interval or self.check_corpus),
            )
            input_changed = restored is not None and restored.input_changed
        tools.require_direct_checkpoint(getattr(restored, "pending", None))
        # DESIGN 20.43: under stateless runs a (re)started process opens a fresh run; the chat is not restored.
        stateless = bool(get_limit("learning.stateless_runs"))
        if stateless and restored is not None and not input_changed:
            journal(event="run_start", by="controller", reason="stateless runs: the checkpointed chat is not restored")
        if stateless:
            # DESIGN 20.48: the process's first run starts clean, as every later run does, and with the same
            # conversation: the system prompt and the state now, the current team check with it. DESIGN 20.63:
            # a process restarted inside a run (the relay's attempt continues the round the kernel's kill ended)
            # continues that run instead: its views, drafts and the notices it is owed stand.
            opened = tools.open_run(continues=self._round_continues())
            if opened.get("resumed"):
                journal(event="run_resumed", by="controller", reason=(
                    "the native process restarted inside this run; its views, drafts and owed notices stand"))
            self._desk.forget()
            messages = self._fresh_run_messages(tools, trigger)
            turns = 0
        elif restored is None or input_changed:
            messages: list[dict[str, object]] = [
                {
                    "role": "system",
                    "content": _system_prompt_for(
                        self.repository.track,
                        judged=self.held_out is not None,
                        r2i_threshold=self.r2i_threshold,
                        lifted=self.lifted,
                        stop_after_tests=self.stop_after_tests,
                        machine=self.machine,
                        input_read=self.input_read,
                        binary_unit=getattr(self, "binary_unit", None),
                        examples=self._example_prompt(),
                        layout=self._prompt_layout(),
                        cohort_checks=getattr(self, "team_cohort_checks", False),
                    ),
                },
                {
                    "role": "user",
                    "content": self._deliver("trigger", trigger.snapshot(), label=TRIGGER_LABEL),
                },
            ]
            turns = 0
            if input_changed:
                closing = _closing_tool_messages(restored[0])
                if closing:
                    messages[1:1] = [
                        {"role": "user", "content": (
                            "Final completed tool results from the PREVIOUS input "
                            f"(digest {restored.source_digest}). These calls already "
                            "ran before rotation; read their outcomes without repeating "
                            "the evaluation. They are historical feedback, not facts, C "
                            "or acceptance evidence for the new input. Its graph and "
                            "emission caches have been reset. The current input is "
                            "described in the trigger that follows."
                        )},
                        *closing,
                    ]
        else:
            messages, turns, seen = restored
            # The chat survives, so what the worker still has to be told is what
            # the pool staged while it was gone.
            tools.staged_seen = seen
            # The system prompt is trusted code's, not session state, so it is
            # rebuilt rather than restored.  Restoring it pinned whatever text
            # shipped on the day the session was first opened: a worker
            # restarts every round and never re-reads it, so when the tool
            # surface went from seven names to eleven, all eight live sessions
            # kept a prompt that described seven -- and still ended with "there
            # are no hidden tools".  The four new tools were in TOOL_SCHEMAS on
            # every request and were called zero times in 2,045 recorded turns.
            # Same failure as the hand-built trigger dicts above it: a payload
            # trusted code owns, frozen into a checkpoint and going stale there.
            system = {
                "role": "system",
                "content": _system_prompt_for(
                    self.repository.track,
                    judged=self.held_out is not None,
                    r2i_threshold=self.r2i_threshold,
                    lifted=self.lifted,
                    stop_after_tests=self.stop_after_tests,
                    machine=self.machine,
                    input_read=self.input_read,
                    binary_unit=getattr(self, "binary_unit", None),
                    examples=self._example_prompt(),
                    layout=self._prompt_layout(),
                    cohort_checks=getattr(self, "team_cohort_checks", False),
                ),
            }
            if messages and messages[0].get("role") == "system":
                messages[0] = system
            else:
                messages.insert(0, system)
            # A restored session's first request is a COLD prefill: the live
            # peers ride the provider's prompt cache and this worker re-sends
            # a quarter-million tokens the provider has to prefill from
            # nothing.  Measured on the oxbeta pool 2026-08-24 17:47-18:20:
            # the loaded free endpoint shed exactly those requests with its
            # "Provider returned error" 400, so worker_02 (245k) and
            # worker_07 (302k) died on their FIRST request, restarted,
            # re-sent the same cold prefill, and cycled 17-minute rounds
            # containing zero turns while six warm peers worked normally.
            # Old tool RESULTS are the bulk of the weight and are the one
            # part of a session that is re-fetchable by design -- exposure is
            # pull, and the compaction stub already tells the model to
            # re-read what it needs -- so they are slimmed mechanically, with
            # no model call, before the first send.
            slimmed = _slim_restored_messages(messages, store=self._store())
            if slimmed:
                messages = slimmed

        tools.restore_feedback(getattr(restored, "feedback", None))

        # Clear obsolete trial metadata from older roster checkpoints. All
        # current edits already live in the repository's append-only log.
        tools._publish_claim_state({})

        # Consecutive turns that produced no tool call.  Not checkpointed: a
        # restored session gets a fresh count, which is the point -- the streak
        # measures this session's grip on the tool channel, not the run's.
        prose_only = 0
        # The last response's usage, which is the next request's best prompt
        # estimate; None whenever the transcript was compacted since, because a
        # stale total would cap the first turn after compaction at almost
        # nothing.  Not checkpointed for the same reason a restore starts from
        # the transcript's own size.
        last_usage: Mapping[str, object] | None = None
        last_sdk_context = None

        if restored is not None and not stateless:
            # Derive from the trigger rather than rebuilding it.  Hand-built
            # copies of this dict silently dropped `you_are` and the whole
            # `substeps` block -- the assignment the system prompt promises is
            # "named in the trigger under substeps.yours".  A worker restarts
            # every round, so the restored path IS the path, and no worker had
            # been told its substep or the roster since the mechanism landed;
            # five of eight then piled into one peer's substep.  Spreading one
            # snapshot is what keeps the three builders from drifting again.
            checkpoint_note: dict[str, object] = {
                "restored_chat": not input_changed,
                "input_changed": input_changed,
                "publication_mode": "direct",
                "instruction": (
                    "The function batch rotated. This is a fresh conversation "
                    "and evaluation on the new input. Published rules and your "
                    "saved design carry forward. Previous facts, emissions and "
                    "measurements describe the previous input."
                    if input_changed else
                    "The process restarted from its atomic checkpoint and reran "
                    "the published rule base with the configured backend. Every "
                    "successful rule edit is already published; read_rules "
                    "returns it. Do not repeat completed writes."
                ),
            }
            resume = {
                **trigger.snapshot(),
                "rule_revision": overlay.program.revision,
                "staged_rules": self.repository.sequence(),
                "issues": [issue.snapshot() for issue in tools.issues],
                "process_checkpoint": checkpoint_note,
            }
            messages.append(
                {
                    "role": "user",
                    "content": self._deliver("trigger", resume, label=TRIGGER_LABEL + " -- the process restarted"),
                }
            )

        # Store and present the complete check through the ordinary feedback
        # desk before the first learner request. Large results retain every
        # function section; the deterministic summary names the full scope.
        opening_delivery_started = time.monotonic()
        content, delivery = self._deliver_tool("check", opening, intent=(
            "The controller checked every variant of the current batch before "
            "the learner's first turn. Report the full batch's initial failures "
            "and available locations, derivations and debugging evidence."))
        if tools.examples is not None and not tools.batch_episode():
            tools.examples.started_at += time.monotonic() - opening_delivery_started
        messages.append({"role": "user", "content": content})
        journal(event="round_opening_check_delivered", by="controller", turn=0,
                delivery=delivery, measurement_scope=opening_functions)
        # The complete report is now durable in the feedback desk. Only these
        # fields participate in rotation below; keeping either local alive
        # otherwise retains a separate multi-gigabyte report for every peer.
        opening = {key: opening[key] for key in ('ok', 'example', 'revision', 'staged_rules')
                   if key in opening}
        served = None
        from ..pipeline import collection
        collection.request('released_report')

        # The transcript (RuleRepository.transcript_path): every message that
        # enters this chat, exactly once and in order -- flushed before each
        # request and at every checkpoint -- and, whenever compaction or a
        # restore puts another list in the conversation's place, that list
        # whole, with the reason.
        transcribed: dict[str, object] = {"list": None, "count": 0}

        def log_transcript(reason: str = "") -> None:
            stamp = {
                "at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "track": self.repository.track or "(default)",
                "turn": turns,
            }
            if transcribed["list"] is not messages:
                entries = [{**stamp, "event": "context", "reason": reason or "replaced",
                            "messages": list(messages)}]
            else:
                entries = [{**stamp, "event": "message", "message": message}
                           for message in messages[int(transcribed["count"]):]]  # type: ignore[call-overload]
            self.repository.record_transcript(entries)
            transcribed["list"], transcribed["count"] = messages, len(messages)

        log_transcript("round_start" if restored is None or input_changed else "restored")

        def checkpoint() -> None:
            log_transcript()
            self.repository.checkpoint_session(
                source_digest=_source_digest(tools.llvm),
                staged_seen=tools.staged_seen,
                messages=messages,
                turns=turns,
                cursor=(tools.example_snapshot() or {}).get("cursor"),
                feedback=tools.feedback_snapshot(),
            )

        def record(**fields) -> None:
            """Append one line to this track's turn journal.

            The session checkpoint cannot serve as the record of a run: it is
            overwritten every turn, and compaction replaces the turns it
            summarised.  This is append-only and survives both.
            """

            self.repository.record_turn(
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "run_id": trigger.run_id,
                    "track": tools.track,
                    "source": tools.llvm.source_name,
                    "turn": turns,
                    "staged_rules": self.repository.sequence(),
                    "revision": tools.overlay.program.revision,
                    **({"pool_turn": pool_turn, "rotation_epoch": self.rotation_epoch}
                       if self.rotation_interval else {}),
                    **{k: _journal_value(v) for k, v in fields.items()},
                }
            )

        feedback_waiting_delivery = set()

        def correctness_feedback() -> None:
            if not tools.auto_correctness:
                return
            if (self.repository.directory.parent / "STOP").exists():
                checkpoint()
                raise LLMError("stop requested; automatic correctness work remains checkpointed")
            # Save the completed tool batch before the potentially slow oracle
            # work. A restart resumes its pending measurement, not a new edit.
            checkpoint()
            feedbacks = tools.workspace_feedback() if tools.workspace is not None else tools.finish_feedback()
            feedbacks = [f for f in feedbacks if f.get('job') not in feedback_waiting_delivery]
            for feedback in feedbacks:
                messages.append({"role": "user", "content": self._deliver(
                    "automatic_correctness", feedback, label="automatic correctness reading")})
                record(event="automatic_correctness", by="controller", result=feedback,
                       counted_as_check=False, measurement_scope=feedback.get("scope", []))
            checkpoint()
            if tools.workspace is not None:
                feedback_waiting_delivery.update(f['job'] for f in feedbacks
                                                 if f.get('action') == 'feedback' and f.get('job'))

        def notify_peers() -> None:
            """Tell this worker what the rest of the pool staged, before it acts.

            The tools already report a peer operation when one is called. This
            covers the rest: a worker that spent its turn reasoning still has to
            learn that the base it is reasoning about moved.
            """

            with tools.workspace_wait():
                notice = tools.peer_notice()
                if notice is None:
                    return
                tools.refresh()
            # Rendered like every other message (rlcrafter/agent/observation.py):
            # keys as words, no braces or quotes.  This is the payload that
            # repeats -- appended before every turn where anything moved and
            # re-sent on every later turn (290 notices carried 570,638 tokens
            # across eight oxbeta sessions, 2026-08-25, 16% of them JSON
            # indentation) -- and the rendering is deterministic, so two
            # copies of one notice still read identically.
            messages.append({"role": "user", "content": self._deliver("peers", notice, label="peer notice")})
            record(event="peers", peers=notice)

        def cohort_notice() -> None:
            """The newest team cohort check this worker has not read (DESIGN 20.25).

            Background measurements of the whole cohort after publications: never
            waited for, delivered once at a request boundary, the same for every lane (DESIGN 20.50).
            """

            if tools.workspace is None:
                return
            notice = tools.workspace_cohort()
            if not notice:
                return
            messages.append({"role": "user", "content": self._deliver(
                "team_cohort_check", notice, label="team cohort check")})
            record(event="team_cohort_check", by="controller", result=notice, counted_as_check=False)
            # The service counts it delivered; keep it across a restart.
            checkpoint()

        def oom_notice() -> None:
            """An out-of-memory kill of the native side this worker has not been told of (DESIGN 20.37).

            Once, at a request boundary: when, the container's limit, the
            evaluations that ended with it and the relations that held the memory.
            """

            if tools.workspace is None:
                return
            notice = tools.workspace_oom()
            if not notice:
                return
            messages.append({"role": "user", "content": self._deliver(
                "out_of_memory", notice, label="out-of-memory notice")})
            record(event="out_of_memory_notice", by="controller", result=notice, counted_as_check=False)
            checkpoint()

        warned_closing = False

        def warn_closing(total: int) -> None:
            """Say once, near the rotation boundary, what will not survive it.

            A round boundary is a fresh conversation: published rules, notes and the handoff record carry
            forward. The final completed tool batch is delivered as explicitly
            historical feedback, so rotation cannot hide its outcome.  The opening trigger states the
            boundary, but a worker that designs for a whole round and saves
            nothing loses the round's reasoning there -- worker_07 on the
            preflight spent sixty thousand tokens on the ast stage that way
            (2026-09-23).  One notice, when the pool is within about two of
            each worker's turns of the boundary, saying whether a design is
            saved.
            """

            nonlocal warned_closing
            boundary = (self.rotation_epoch + 1) * self.rotation_interval
            remaining = boundary - total
            if warned_closing or remaining > _closing_margin():
                return
            warned_closing = True
            notice = {
                "function_rotation": {
                    self._rotation_key(): total,
                    "basis": self._rotation_key(),
                    "next_boundary": boundary,
                    "remaining": remaining,
                    "note": (
                        (
                            f"The pool is {remaining} staged edit(s) from the "
                            "rotation boundary, counted over every worker's "
                            "operations on the shared base. "
                            if self.rotation_basis == "edits"
                            else f"The pool is {remaining} main response(s) from the "
                            "rotation boundary, counted across every worker. "
                        )
                        + "The round then closes with check and the next round is a "
                        "fresh conversation: published rules, your notes and your handoff record "
                        "carry forward, along with the last completed tool results labeled as "
                        "previous-input feedback. Record what you have designed now with write_note "
                        "or record_handoff, or it is lost at the boundary."
                    ),
                }
            }
            messages.append({"role": "user", "content": self._deliver("function_rotation", notice,
                                                                      label="rotation boundary notice")})
            record(event="rotation_closing", **notice["function_rotation"])

        # The opening check measured the published base. A later publication
        # or input rotation clears this, as it does after a model-called check.
        checked = opening.get("ok") is True
        # Whether any tool call succeeded this round -- what separates a round
        # that did work from one the degraded endpoint spun through on empty
        # responses, where the closing check would re-measure an unchanged base.
        any_tool_succeeded = False

        def scoped_candidate() -> bool:
            """Whether the candidate in hand covers only part of the draw.

            `try_emit(functions=[...])` spells the functions it was named and no
            others, and its emission becomes the round's candidate like any
            other.  A round ending on one handed the launcher's `-o` three
            functions of a hundred and called it the round's C.  The scope is
            part of the emission value, which is the same thing read_rust and
            get_readability_score read to say a reading was scoped.
            """

            return tools.emission is not None and tools.emission.scoped

        def close_with_check() -> None:
            """Run the gate once before the round ends, whatever ended it.

            Trusted code calling a tool, and said so in the transcript: the
            assistant message that carries the call states that the run made
            it, and the result carries `round_closing_check`.  Attributing it
            to the model would be a lie the model would then reason from.

            A failure may retain a previous emission only when it describes
            the same input. A sampled check never returns another batch's C.
            """

            nonlocal checked
            # A scoped emission still costs the closing gate, even when a check
            # has already run this round: what is in hand is not the draw, and
            # the whole point of this call is that the round ends on a reading
            # of the whole draw.
            if checked and not scoped_candidate():
                return
            checked = True
            # A failed or prose-only provider needs no extra closing evaluation.
            if not any_tool_succeeded:
                record(
                    event="round_closing_check", tools=[],
                    skipped="zero successful tool calls this round; no check was requested",
                )
                return
            previous = tools.emission
            previous_input = _source_digest(tools.llvm)
            # Captured with it: a failing closing check overwrites the scope,
            # and putting back a partial emission as the round's answer is the
            # thing this method just spent a full evaluation trying to avoid.
            previous_scoped = scoped_candidate()
            identifier = f"round-close-{uuid.uuid4().hex[:8]}"
            messages.append(
                {
                    "role": "assistant",
                    "content": (
                        "[the run is ending this round and no check had been "
                        "run on the current base, so the run itself called "
                        "check once -- this call is not the model's]"
                    ),
                    "tool_calls": [
                        {
                            "id": identifier,
                            "type": "function",
                            "function": {"name": "check", "arguments": "{}"},
                        }
                    ],
                }
            )
            started = time.monotonic()
            try:
                outcome = tools.call("check", {}, by_run=True)
            except Exception as error:  # noqa: BLE001 - a closing check never raises
                outcome = {"ok": False, "error": f"{type(error).__name__}: {error}"}
            outcome = {**outcome, "round_closing_check": True}
            if outcome.get("ok") is True and outcome.get("early_stop", {}).get("met") is True:
                self.stop_result = outcome["early_stop"]
            content, delivery = self._deliver_tool("check", outcome, intent=(
                "The run itself called check because the round is ending and no check had run on the current base."))
            messages.append({"role": "tool", "tool_call_id": identifier, "content": content})
            record(
                event="round_closing_check",
                tools=[
                    {
                        "tool": "check",
                        "arguments": {},
                        "by": "run",
                        "took_s": round(time.monotonic() - started, 2),
                        "result": outcome,
                        "delivery": delivery,
                    }
                ],
            )
            if (tools.emission is None and not previous_scoped
                    and _source_digest(tools.llvm) == previous_input):
                tools.emission = previous

        checkpoint()
        if self.rotation_interval:
            record(
                event="function_draw",
                functions=_module_functions(llvm),
                source_digest=source_digest,
                rotation_interval=self.rotation_interval,
                rotation_basis=self.rotation_basis,
                input_changed=input_changed,
                **({"presentation": "one_by_one",
                    "example": {key: item for key, item in (tools.example_snapshot() or {}).items() if key != "cursor"}}
                   if tools.examples is not None else {}),
            )
        # Rebuilt here, not stored: a tool description is trusted code's, and a
        # description restored from a session is the same stale payload the
        # system prompt used to be.
        offered = _tool_schemas_for(
            self.held_out is not None,
            examples=self._example_prompt() if tools.examples is not None else None,
        )
        tools.offered_tool_schemas = offered
        # A restart may lower an allowance below the saved work or elapsed time.
        # Enforce it before another model request or pending feedback job.
        opening_example = opening.get("example") or {}
        opening_goal = opening_example.get("goal") or {}
        opening_correctness = opening_example.get("correctness") or {}
        if (tools.batch_episode() and opening_goal.get("met")
                and opening_correctness.get("compiled")
                and opening_correctness.get("rotation", {}).get("eligible")):
            # The opening is already a complete cumulative measurement. A
            # second unchanged check is refused, so close on this evidence.
            tools.examples.record_check(opening["revision"], opening["staged_rules"])
            restored_budget = tools._close_batch(dict(opening_example), opening_goal,
                                                 closed_by="opening_check")
        else:
            restored_budget = (tools.rotate_on_check_budget(self.repository.sequence())
                               if tools.examples is not None else None)
        if restored_budget is None and tools.examples is not None:
            restored_budget = tools.rotate_at_boundary(self.repository.sequence())
        if restored_budget is not None:
            messages.append({"role": "user", "content": self._deliver(
                "restored_budget_rotation", restored_budget, label="budget rotation after restart")})
            record(event="example", **restored_budget)
            checkpoint()
            if restored_budget.get("round_ends"):
                record(event="round_end", reason="examples_exhausted",
                       functions=tools.examples.total,
                       closing_reason=restored_budget["closed"]["outcome"],
                       measurement_performed=False)
                if tools.last_result is not None or tools.batch_episode():
                    return tools.last_result
                raise LLMError("the saved work or elapsed time exhausts this round's allowance; "
                               "it closes unsolved without another check")
        correctness_feedback()
        while not self.max_turns or turns < self.max_turns:
            # Check time before every request, including after prose-only turns
            # or slow feedback/compaction, as well as after complete tool batches.
            forced = tools.rotate_on_tool_budget(self.repository.sequence()) if tools.examples is not None else None
            if forced is None and tools.examples is not None:
                forced = tools.rotate_at_boundary(self.repository.sequence())
            if forced is not None:
                messages.append({"role": "user", "content": self._deliver(
                    "budget_rotation",
                    {"budget_rotation": forced,
                     "example": {key: value for key, value in (tools.example_snapshot() or {}).items()
                                 if key != "cursor"}},
                    label="budget rotation")})
                record(event="example", **forced)
                checked = False
                checkpoint()
                if forced.get("round_ends"):
                    record(event="round_end", reason="examples_exhausted",
                           functions=tools.examples.total,
                           closing_reason=forced["closed"]["outcome"],
                           measurement_performed=False)
                    if tools.last_result is not None or tools.batch_episode():
                        return tools.last_result
                    raise LLMError("the round's function list is exhausted after a work or time "
                                   "budget, with no runnable candidate; no closing check was run")
            if self.rotation_interval:
                total = self._rotation_total()
                if total // self.rotation_interval > self.rotation_epoch:
                    close_with_check()
                    checkpoint()
                    record(
                        event="round_end",
                        reason="function_rotation",
                        rotation_basis=self.rotation_basis,
                        pool_turns=self._pool_turns(),
                        staged_edits=self.repository.sequence(),
                        next_epoch=total // self.rotation_interval,
                    )
                    if tools.last_result is not None:
                        return tools.last_result
                    raise LLMError(
                        f"function rotation at {total} {self._rotation_unit()}; "
                        "the closing check produced no runnable candidate"
                    )
                warn_closing(total)
            notify_peers()
            cohort_notice()
            oom_notice()
            pending_read_rules = _raw_read_rules_results(messages)
            # Every turn is capped at the room the compaction point leaves
            # below the window (session._turn_cap), so no single reply can
            # carry the session past the window and defeat the compaction
            # that only reads a finished response.
            cap = _turn_cap(self.context_window, last_usage, messages, _COMPACT_MAX_TOKENS, tools=offered)
            log_transcript()
            try:
                response = self.provider.complete(messages, offered, max_tokens=cap)
            except LLMError as caught:
                # An endpoint that takes the request and then answers nothing
                # has said what a context rejection says: THIS REQUEST CANNOT
                # BE SENT.  Nothing tells a permanently over-long request from
                # a wedged one from outside, which is why oversized payloads
                # are bounded at the source rather than classified at the
                # refusal -- and the source-bound could not fire here, because
                # proactive compaction reads a RESPONSE and a request that
                # never returns produces none.  So silence takes the same
                # compaction a rejection takes, and the round resumes on a
                # smaller request instead of ending.  The provider has already
                # spent its whole silence budget re-sending this payload
                # unchanged; without this the round dies and the next one
                # restores the same session and sends it again.
                #
                # Measured 2026-09-04, mbpp/worker_02 and worker_03 on
                # z-ai/glm-5.3-flash: ~950k-token sessions drew zero bytes for
                # 1200s on three attempts each, while a 296k-token prompt built
                # from the same session came back in 22s.
                if _sdk_context(last_usage) is not None or not _unsendable(caught):
                    record(event="provider_error", error=str(caught))
                    raise
                record(
                    event="compaction",
                    reason=str(caught),
                    because=_why_unsendable(caught),
                )
                messages = self._compact_messages(
                    messages,
                    tools,
                    trigger,
                    rejection=caught,
                )
                log_transcript("compaction")
                last_usage = None
                checkpoint()
                continue
            if response.finish_reason == "batch_boundary":
                # Transport control wakes an idle native request at the shared
                # goal/deadline. It is not a learned response or a measurement.
                if response.tool_calls or response.content:
                    raise LLMError("batch boundary must not contain model output")
                record(event="batch_boundary", source="transport")
                continue
            if stateless and response.finish_reason == "run_boundary":
                # DESIGN 20.43: a new run began (its session host answered the pending request with the boundary);
                # the next request is that run's whole conversation, and nothing of the previous run is in it.
                # DESIGN 20.48: and it starts clean, its views starting at its start. The ended run's record
                # closes first, so a restart after this point opens a clean run too (DESIGN 20.63).
                tools.end_run()
                tools.clean_start()
                self._desk.forget()
                messages = self._fresh_run_messages(tools, trigger)
                feedback_waiting_delivery.clear()
                record(event="run_start", reason="a new run began", staged_rules=self.repository.sequence())
                log_transcript("run_start")
                last_usage = None
                last_sdk_context = None
                checkpoint()
                continue
            turns += 1
            # What the response was, beside the message it becomes: its
            # content, reasoning and calls enter the transcript with that
            # message; its cost, its end and any malformed call are here.
            self.repository.record_transcript([{
                "at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "track": self.repository.track or "(default)",
                "turn": turns,
                "event": "response",
                "finish_reason": response.finish_reason,
                "usage": response.usage,
                "elapsed_s": round(response.elapsed_s, 2),
                "tool_calls": [
                    {"id": call.identifier, "name": call.name,
                     **({"invalid": call.invalid} if call.invalid else {})}
                    for call in response.tool_calls
                ],
            }])
            if tools.workspace is not None:
                # A normal model response confirms receipt. A transport batch
                # boundary above does not: leave those outcomes for the next
                # batch even if their native transcript was checkpointed.
                for identifier in feedback_waiting_delivery:
                    tools.workspace.jobs.acknowledge_feedback(self.repository.track, identifier)
                feedback_waiting_delivery.clear()
            if self.rotation_interval:
                # Count every main response once, including terminal prose and
                # empty responses. Tool calls and compaction are not turns.
                pool_turn = self._pool_turns(completed=True)
                record(event="llm_response")
            last_usage = response.usage
            sdk_context = _sdk_context(response.usage)
            if sdk_context is not None:
                identity = (sdk_context['thread_id'], sdk_context['generation'])
                if sdk_context['generation'] and identity != last_sdk_context:
                    log_transcript()
                    messages = self._sdk_compacted_messages(tools, trigger, sdk_context)
                    log_transcript('sdk_compaction')
                    pending_read_rules = []
                    record(event='sdk_compaction', context_management=dict(sdk_context),
                           native_summary_requested=False)
                last_sdk_context = identity
            if self._desk.process_enabled and pending_read_rules and _past_read_rules_floor(
                response, self.context_window
            ):
                # The normal continuation above saw the untouched result.  Only
                # now ask the same model on a private fork what is worth keeping
                # and replace the durable observation before any checkpoint.
                # Only past the size floor: below it the fork is a full-context
                # completion bought for nothing.
                skipped = self._compact_read_rules_results(
                    messages, pending_read_rules
                )
                if skipped:
                    record(event="read_rules_compaction_skipped", skipped=skipped)
                # The raw results are already in the transcript; what the
                # conversation holds in their place from now on goes beside.
                self.repository.record_transcript([
                    {"at": datetime.now(timezone.utc).isoformat(), "run_id": run_id,
                     "track": self.repository.track or "(default)", "turn": turns,
                     "event": "read_rules_replaced", "tool_call_id": identifier,
                     "message": messages[index]}
                    for index, identifier, _raw in pending_read_rules
                    if index < len(messages)
                ])
            messages.append(_assistant_message(response))
            near_limit = _near_context_limit(response, self.context_window, messages, tools=offered)
            # Where this turn's tool results begin, for the second reading of
            # the same rule once they are in the conversation.
            results_from = len(messages)
            if not response.tool_calls:
                # An empty response is a lost turn, not a decision to stop.
                # Ending the round on one returns the failing candidate the
                # loop was convened to repair and hands it to the emitter as
                # though the worker were finished.  Measured over 79 rounds:
                # 58 of 123 tool-less turns carried no content, no reasoning
                # and zero completion tokens -- a provider hiccup -- and six
                # rounds ended on one.  A response that actually said something
                # still ends the round when there is a result to return --
                # but only once the round has actually done something.  A prose
                # first response is a lost turn too: the model narrates a plan
                # it never issued.  Without the `any_tool_succeeded` term this
                # branch fires on the round's very first response (the result
                # is the pipeline's own candidate, so it is never None), the
                # nudge below is unreachable, and the prose is checkpointed for
                # the next round to read back and agree with.  Measured on
                # qwen-he130 2026-09-02: worker_02 and worker_07 ended 19 rounds
                # between them on one prose answer each, recording no `turn`
                # event at all, while the shared base sat at 130 operations for
                # seven hours.
                said_something = bool(response.content or response.reasoning)
                # Under one-function rotation "done" is check's verdict and
                # nothing the model says: a reply with no tool call is a lost
                # turn there, never a decision to stop, and ending the round on
                # it costs the whole chat and the list in hand.  Measured on
                # learn_run 2026-09-24, 42 minutes after a restart: mbpp
                # worker_07 answered with an eight-minute prose analysis and
                # exebench worker_03 with 5,083 reasoning tokens and empty
                # content, and both rounds ended here -- the second while its
                # function was mid-repair.  So under `examples_one_by_one` such
                # a reply takes the nudge below, and the streak limit is what
                # ends a session that has lost the tool-call channel.
                if (
                    said_something and any_tool_succeeded and tools.last_result is not None
                    and not self.examples_one_by_one
                    and not self.binary_unit
                ):
                    close_with_check()
                    checkpoint()
                    if not self.stop_after_tests or (self.stop_result and self.stop_result["met"]):
                        return tools.last_result
                if self.max_turns and turns >= self.max_turns:
                    # Out of budget.  Same answer as the bottom of the loop:
                    # hand back the candidate if there is one.  This used to
                    # raise unconditionally, and its message -- "without
                    # producing a runnable candidate" -- was then false
                    # whenever a check had already produced one.
                    close_with_check()
                    checkpoint()
                    if tools.last_result is not None:
                        return tools.last_result
                    raise LLMError("LLM ended without producing a runnable candidate")
                prose_only += 1
                # A session that has lost the tool channel never recovers by being
                # asked again: one worker answered this nudge 669 times, another
                # spent a single ninety-minute turn on it.  End the round instead
                # and let the supervisor start a fresh session, which does recover.
                if _PROSE_ONLY_LIMIT and prose_only >= _PROSE_ONLY_LIMIT:
                    # The gate first, even here.  A session that lost the tool
                    # channel still has a rule base its peers staged into, and
                    # ending the round with no C file punishes the pool for one
                    # worker's provider.
                    close_with_check()
                    checkpoint()
                    if tools.last_result is not None:
                        record(
                            event="round_end",
                            reason="prose_only_streak",
                            prose_only=prose_only,
                        )
                        return tools.last_result
                    raise LLMError(
                        f"LLM produced {prose_only} consecutive responses with no "
                        "tool call; the session has lost the tool-call channel"
                    )
                if near_limit:
                    messages = self._compact_messages(messages, tools, trigger)
                    log_transcript("compaction")
                    last_usage = None
                else:
                    # A reply the cap cut is not prose that "reached the run":
                    # it never finished.  The prose nudge would misdiagnose it
                    # and the model would answer the wrong correction.  It
                    # still counts toward the prose-only streak, which is the
                    # one bound a session that only produces filler needs.
                    if response.finish_reason == "length":
                        note = _turn_cut_note(cap, _completion_tokens(response.usage))
                    else:
                        note = _prose_only_nudge(
                            _prose_tool_attempt(response.content), prose_only
                        )
                    messages.append({"role": "user", "content": note})
                record(
                    event="turn",
                    tools=[],
                    content=response.content,
                    reasoning=response.reasoning,
                    usage=response.usage,
                    elapsed_s=round(response.elapsed_s, 2),
                    finish_reason=response.finish_reason,
                    compacted=bool(near_limit),
                )
                checkpoint()
                continue
            prose_only = 0
            observed: list[dict[str, object]] = []
            for call in response.tool_calls:
                started = time.monotonic()
                tool_budget = None
                if call.dropped:
                    # A turn that emits thousands of calls has stopped choosing
                    # them; running them costs the session rather than the
                    # round.  Say what was kept and what was dropped -- the
                    # model can re-issue anything it still wants.
                    outcome = {
                        "ok": False,
                        "error": (
                            f"this response carried "
                            f"{_MAX_TOOL_CALLS_PER_TURN + call.dropped} tool "
                            f"calls; the first {_MAX_TOOL_CALLS_PER_TURN} ran "
                            f"and {call.dropped} were dropped without running. "
                            f"A turn making this many calls is repeating "
                            f"itself rather than choosing, and every result "
                            f"stays in this session for the rest of the run. "
                            f"Re-issue only what you still need; 99% of turns "
                            f"need four calls or fewer."
                        ),
                        "tool": "unknown",
                    }
                elif call.invalid is not None:
                    # The call arrived cut off mid-JSON.  Nothing ran and
                    # nothing was staged; say what reached this side and how
                    # to make the next attempt survive.  The dominant cause is
                    # a very large `operations` batch outrunning the
                    # completion budget or the stream, so the advice is to
                    # split, not to retry verbatim.
                    outcome = {
                        "ok": False,
                        "error": (
                            f"this tool call arrived malformed and was not "
                            f"run: {call.invalid}. The argument object was "
                            f"cut off before it closed -- with a large "
                            f"operations batch that usually means the call "
                            f"outran the completion budget or the stream. "
                            f"Nothing was staged. Re-issue the same content "
                            f"split into smaller calls; batches of at most 8 "
                            f"operations have been reliable."
                        ),
                        "tool": call.name,
                    }
                else:
                    if tools.examples is not None and tools.examples.max_tool_calls:
                        tools.examples.count_tool_call()
                        tool_budget = {"function": tools.examples.function,
                                       **tools.examples.tool_budget()}
                    outcome = tools.call(call.name, call.arguments)
                if tool_budget is not None:
                    outcome = {**outcome, "operation_budget": tool_budget}
                if outcome.get("ok") is True:
                    any_tool_succeeded = True
                    if outcome.get("published") is True:
                        # The base the last check measured is not the base this
                        # worker just published, so the round no longer ends on
                        # a gate over what it staged.  `checked` latched on the
                        # first successful check and never cleared, so a round
                        # that checked early and staged for the next two hours
                        # closed with no reading of anything it had done.
                        checked = False
                delivering = time.monotonic()
                content, delivery = self._deliver_tool(call.name, outcome, intent=_intent(response, call))
                delivered = time.monotonic()
                observed.append(
                    {
                        "tool": call.name,
                        "arguments": dict(call.arguments),
                        "took_s": round(time.monotonic() - started, 2),
                        "call_s": round(delivering - started, 6),
                        "delivery_s": round(delivered - delivering, 6),
                        "result": _journal_tool_result(call.name, outcome),
                        "delivery": delivery,
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.identifier,
                        "content": content,
                    }
                )
                if call.name == "check" and outcome.get("ok") is True:
                    # The gate has run on this base, so the round-closing check
                    # would be a second full evaluation to learn what this one
                    # already reported.
                    checked = True
                example = (outcome.get("example")
                           if call.name == "check" and outcome.get("ok") is True else None)
                if isinstance(example, dict) and "closed" in example:
                    record(
                        event="example",
                        **{key: example[key] for key in ("rotated", "round_ends", "closed")
                           if key in example},
                        **({"now_presented": {key: example["now_presented"].get(key)
                                              for key in ("function", "position", "of")}}
                           if isinstance(example.get("now_presented"), dict) else {}),
                    )
                    if example.get("round_ends"):
                        if (tools.team_shared is not None and tools.batch_episode()
                                and example["closed"].get("outcome") == "goal_reached"):
                            # Workspace checks execute in the evaluator process;
                            # carry their measured closure into the native team.
                            tools.team_shared.setdefault("batch_goal", example["closed"]["verdict"])
                        # The last function of the round's list is closed by
                        # the check that just ran on this base, so the round
                        # ends on that reading; no second check is spent.
                        checkpoint()
                        record(
                            event="turn",
                            tools=observed,
                            content=response.content,
                            reasoning=response.reasoning,
                            usage=response.usage,
                            elapsed_s=round(response.elapsed_s, 2),
                            finish_reason=response.finish_reason,
                            outcome="examples_exhausted",
                        )
                        record(
                            event="round_end",
                            reason="examples_exhausted",
                            functions=tools.examples.total if tools.examples is not None else 0,
                            closing_reason=example["closed"].get("outcome"),
                        )
                        if tools.last_result is not None:
                            return tools.last_result
                        raise LLMError(
                            "the round's function list is exhausted and no check "
                            "this round produced a runnable candidate"
                        )
                if (
                    call.name == "check"
                    and outcome.get("ok") is True
                    # One function at a time: a clean check closes a function,
                    # never the round, which ends after the last of its list.
                    and tools.examples is None
                    and ((not self.stop_after_tests and outcome.get("clean") is True)
                         or outcome.get("early_stop", {}).get("met") is True)
                ):
                    assert tools.last_result is not None
                    self.stop_result = outcome.get("early_stop")
                    record(
                        event="turn",
                        tools=observed,
                        content=response.content,
                        reasoning=response.reasoning,
                        usage=response.usage,
                        elapsed_s=round(response.elapsed_s, 2),
                        finish_reason=response.finish_reason,
                        outcome="early_stop" if self.stop_result and self.stop_result["met"] else "clean",
                        early_stop=self.stop_result,
                    )
                    if self.binary_unit:
                        checkpoint()
                        record(event='round_end', reason='binary_unit_passed',
                               unit=self.binary_unit['unit'], functions=len(_module_functions(llvm)))
                    else:
                        self.repository.clear_session()
                    return tools.last_result
            # Delivery and rotation consumed the last tool result. Do not
            # retain its full report while the next model turn is idle.
            outcome = None
            correctness_feedback()
            # One function at a time under a time budget: once the function in
            # hand has been presented for RLCRAFTER_EXAMPLE_MAX_SECONDS without a
            # check passing it, it closes unsolved here, at the turn boundary --
            # never inside a turn, so every call of this turn ran on the
            # function it was written for -- and the next one is presented
            # (Chang, 2026-09-25: "enforce the humaneval and mbpp rotation like
            # every 15 min").  Said as Ink's own message before the next reply,
            # in the block a rotating check returns.
            # Operation and wall-clock limits are independent. A passed check
            # may already have advanced the cursor and reset both budgets.
            timed = tools.rotate_on_tool_budget(self.repository.sequence()) if tools.examples is not None else None
            if timed is None:
                timed = tools.rotate_at_boundary(self.repository.sequence()) if tools.examples is not None else None
            if timed is not None:
                checked = False
                messages.append({
                    "role": "user",
                    "content": self._deliver(
                        "budget_rotation", {"note": timed["note"],
                                            "example": {key: item for key, item in timed.items() if key != "note"}},
                        label="budget rotation"),
                })
                record(
                    event="example",
                    **{key: timed[key] for key in ("rotated", "round_ends", "closed") if key in timed},
                    **{key: timed[key] for key in ("rotation_basis", "measurement_performed", "check_performed", "tool_calls")
                       if key in timed},
                    **({"now_presented": {key: timed["now_presented"].get(key)
                                          for key in ("function", "position", "of")}}
                       if isinstance(timed.get("now_presented"), dict) else {}),
                )
                if timed.get("round_ends"):
                    # The last function of the list exhausted a budget: the round
                    # ends as it does when a check closes it.
                    checkpoint()
                    record(
                        event="turn",
                        tools=observed,
                        content=response.content,
                        reasoning=response.reasoning,
                        usage=response.usage,
                        elapsed_s=round(response.elapsed_s, 2),
                        finish_reason=response.finish_reason,
                        outcome="examples_exhausted",
                    )
                    record(
                        event="round_end",
                        reason="examples_exhausted",
                        functions=tools.examples.total,
                        closing_reason=timed["closed"]["outcome"],
                    )
                    if tools.last_result is not None or tools.batch_episode():
                        return tools.last_result
                    raise LLMError(
                        "the round's function list is exhausted and no check "
                        "this round produced a runnable candidate"
                    )
            if not near_limit:
                # The usage the rule read above predates this turn's tool
                # results; they are in `messages` now and in the next request.
                # Each is bounded (the message desk), but a turn of eight
                # bounded results on a session near the point still crosses
                # it, and a request the window cannot hold is never sendable.
                appended = _estimated_tokens(messages[results_from:])
                near_limit = _near_context_limit(
                    response, self.context_window, messages, extra_tokens=appended, tools=offered
                )
            record(
                event="turn",
                tools=observed,
                content=response.content,
                reasoning=response.reasoning,
                usage=response.usage,
                elapsed_s=round(response.elapsed_s, 2),
                finish_reason=response.finish_reason,
                compacted=bool(near_limit),
            )
            if near_limit:
                messages = self._compact_messages(messages, tools, trigger)
                log_transcript("compaction")
                last_usage = None
            checkpoint()
        # Out of turns.  Every round ends on the gate: if nothing called check
        # this round, the run calls it once here, so the round produces a scored
        # candidate and a C file rather than whatever the last try_emit left.
        close_with_check()
        checkpoint()
        if tools.last_result is not None:
            return tools.last_result
        raise LLMError(
            f"LLM reached its {self.max_turns}-turn limit without a runnable candidate"
        )
