from __future__ import annotations

import difflib
import json
from typing import Mapping
from ..schema import TOOL_PARAMETERS, _decoded_arguments, _missing_required
from ...pipeline import phase
from ...engine import EngineError
from ...rulebase.repository import RepositoryError
from ...rulebase.overlay import RuleOverlayError
from ...steps import SubstepError
from ...toolchain import ToolchainError
from .workspace import WORKSPACE_TOOLS, EVALUATION_TOOLS
from contextlib import nullcontext


# These handlers read immutable evidence or mutate only their own worker's
# view. Team messages have their own repository transaction. They may wait
# for graph paging, GC admission or a publication lock, none of which may
# hold the conversation gate. Publication/edit handlers keep their existing
# serialization; each controller still dispatches its calls sequentially.
_INDEPENDENT_TOOLS = frozenset({
    'load_input', 'read_binary', 'rust_syntax',
    'query_facts', 'trace_fact', 'read_rules', 'read_source',
    'search_source', 'read_contract', 'read_attributes', 'read_rust', 'read_feedback',
    'read_observation', 'read_std', 'search_std', 'demangle',
    'explain_error', 'read_tool_schema', 'read_guidance', 'read_notes',
    'read_team_messages', 'team_message', 'workspace_context', 'read_job_artifact',
    'read_memory', 'feedback_policy', 'read_optimization_inputs',
})


def _near_tools(name: str, known: "Mapping[str, object]", limit: int = 3) -> list[str]:
    """The tools whose names are nearest a name that does not exist.

    A shared WORD counts for more than a shared spelling: `write_rule` and
    `edit_rule` are the same request under a different verb, and that is the
    shape a model actually produces.  Returns nothing rather than a bad guess
    when the name is near nothing -- the caller lists the whole surface anyway.
    """

    mine = set(name.split("_"))
    scored: dict[str, float] = {}
    for candidate in known:
        ratio = difflib.SequenceMatcher(None, name, candidate).ratio()
        theirs = set(candidate.split("_"))
        shared = mine & theirs
        if shared:
            ratio += 0.5 * len(shared) / max(len(theirs), 1)
        scored[candidate] = ratio
    ranked = sorted(scored, key=lambda candidate: (-scored[candidate], candidate))
    return [candidate for candidate in ranked[:limit] if scored[candidate] >= 0.45]


class ToolDispatch:
    """The dispatch boundary: guards that turn transport faults into answers
    the model can act on."""

    def call(self, name: str, arguments: Mapping[str, object], *, by_run: bool = False) -> dict[str, object]:
        # ``by_run`` marks a call the run itself makes (the round-closing
        # check), which the refusals that guard the model's own calls skip.
        # Journalled before dispatch, refusals included: a monitor watching a
        # 10-minute silence needs "inside edit_rule" against "waiting on the
        # endpoint", and the tool name is that answer for every tool at once.
        phase.note("tool", tool=name)
        handlers = {
            'load_input': self.load_input,
            'read_binary': self.read_binary,
            'rust_syntax': self.rust_syntax,
            **{tool: getattr(self, tool) for tool in WORKSPACE_TOOLS},
            "read_tool_schema": self.read_tool_schema,
            "read_contract": self.read_contract,
            "compile_in_context": self.compile_in_context,
            "inspect_pipeline": self.inspect_pipeline,
            "check_fragment": self.check_fragment,
            "query_facts": self.query_facts,
            "trace_fact": self.trace_fact,
            "read_rules": self.read_rules,
            "edit_rule": self.edit_rule,
            "edit_pipeline": self.edit_pipeline,
            "edit_reader": self.edit_reader,
            "write_note": self.write_note,
            "read_notes": self.read_notes,
            "forget_note": self.forget_note,
            "record_handoff": self.record_handoff,
            "team_message": self.team_message,
            "read_team_messages": self.read_team_messages,
            "demangle": self.demangle,
            "explain_error": self.explain_error,
            "read_std": self.read_std,
            "search_std": self.search_std,
            "read_attributes": self.read_attributes,
            "run_toolchain": self.run_toolchain,
            "add_step": self.add_step,
            "edit_step": self.edit_step,
            "delete_step": self.delete_step,
            "add_reconstruction_step": self.add_reconstruction_step,
            "read_guidance": self.read_guidance,
            "read_rust": self.read_rust,
            "read_feedback": self.read_feedback,
            "read_observation": self.read_observation,
            "try_emit": self.try_emit,
            "get_readability_score": self.get_readability_score,
            "try_oracle": self.try_oracle,
            "check": self.check,
            "check_regression": self.check_regression,
            # ---- M9: the compiler probe (DESIGN.md 10.5; tools/probe.py) ----
            "compile_rust": self.compile_rust,
            # ---- end M9 ----
            # --- M8 (DESIGN 10.3, 10.4) ---
            "read_source": self.read_source,
            "search_source": self.search_source,
            # --- end M8 ---
        }
        handler = handlers.get(name)
        if name == "try_r2i":
            # Renamed, not retired (Chang, 2026-10-21: "this try r2i should be some other name like
            # get_readbility score"); earlier turns of a resumed conversation still name it.
            return {"ok": False, "kind": "renamed_tool", "error": (
                "try_r2i is now get_readability_score: the same grading of the most recent emission's "
                "readability, each metric beside the source's and its target (DESIGN 20.40), with our Rust "
                "reading. Call get_readability_score. Nothing was run by this call.")}
        if name == "workbench_context":
            # Renamed with the workbench (Chang, 2026-11-01: "change all workbench to workspace");
            # notes and handoffs of earlier runs still name it.
            return {"ok": False, "kind": "renamed_tool", "error": (
                "workbench_context is now workspace_context: the same overview of your assignment, "
                "workspace, admitted input and published revision. Call workspace_context. Nothing was "
                "run by this call.")}
        if name in {"try_rule", "promote", "discard"}:
            return {"ok": False, "kind": "retired_tool", "error": (
                f"{name} was retired with the private rule stack. Use edit_rule "
                "to add, edit or delete directly in the rule base. Edits publish "
                "atomically; use try_emit, try_oracle or check to evaluate them. "
                "Nothing was changed by this call.")}
        if handler is None:
            # The endpoint sometimes folds the model's own closing tag into the
            # NAME: measured 2026-08-31 on qwen-he130, worker_06 issued
            # 'check\n</parameter' 197 times in one round and never landed a
            # call.  This is decoding, not guessing -- the text before the
            # break is exactly one known tool and everything after it is
            # transport residue, so there is no second candidate to choose
            # between.  A merged call is the case that must NOT be repaired,
            # because there the arguments merge too and the repair would have
            # to invent which value belonged to which call.
            trimmed = name.split("<")[0].split("\n")[0].strip().strip('"\'')
            if trimmed in handlers and trimmed != name:
                name, handler = trimmed, handlers[trimmed]
            elif isinstance(arguments, Mapping):
                # A generic call envelope: the model wrapped the real call in
                # {"name": ..., "args": ...} instead of issuing it.  Measured
                # on qwen-he130 2026-08-31, eleven times in one round.  Decoded
                # only when the envelope names an actual tool and carries
                # nothing but the envelope's own keys -- otherwise a tool that
                # genuinely takes a `name` argument would be swallowed.
                inner = arguments.get("name")
                if (
                    isinstance(inner, str)
                    and inner in handlers
                    and set(arguments) <= {"name", "args", "arguments", "parameters"}
                ):
                    payload = (
                        arguments.get("args")
                        or arguments.get("arguments")
                        or arguments.get("parameters")
                        or {}
                    )
                    if isinstance(payload, str):
                        try:
                            payload = json.loads(payload)
                        except ValueError:
                            payload = {}
                    if isinstance(payload, Mapping):
                        name, handler, arguments = inner, handlers[inner], payload
        if handler is None:
            merged = [known for known in handlers if known in name]
            if len(merged) > 1:
                # Not an unknown tool: two calls arrived as one.  The stream
                # accumulates a call's name by index, so an endpoint that
                # re-uses an index across deltas -- or omits it, leaving every
                # call in the delta at index 0 -- concatenates the names, and
                # the arguments objects merge with them.  Observed on three of
                # eight workers' first turns as
                # 'read_guidance</tool_call><...>read_rules'.  The merge is not
                # reversible here, because the surviving arguments are one
                # object built from both calls, so say what happened and let
                # the model re-issue.  Reporting it as an unknown tool sent the
                # model looking for a tool it never named.
                return {
                    "ok": False,
                    "error": (
                        "the endpoint merged " + str(len(merged)) + " tool calls "
                        "into one: " + ", ".join(merged) + ". Their arguments "
                        "merged too, so this cannot be undone here. Re-issue "
                        "them as separate calls, one per block."
                    ),
                    "merged_tools": merged,
                }
            # A bare "unknown tool" names nothing the caller can use, and a
            # model that cannot find the tool it wants does not go and re-read
            # the schema -- it guesses again.  Measured on qwen-he130
            # 2026-08-30, round 1, from zero: worker_00 spent 111 turns and
            # worker_03 25 issuing `write_rules`, `stage_rules`,
            # `declare_rules`, `propose_rules`, `commit`, `publish`, `apply`
            # -- 100+ distinct names, never once `edit_rule` -- and neither
            # ever staged a clause.  Reproduced outside the pool in a single
            # clean request carrying all sixteen then-published schemas: asked to stage a
            # clause, the model invented `write_rule` with well-formed
            # arguments.  So the surface being IN the request is not the same
            # as the surface being available (recurring lesson 1), and the
            # refusal is where that gap has to be closed (lesson 2).
            #
            # The whole list, always: seventeen short names cost about as much
            # as this sentence, and the near-miss ranking alone answered only
            # half the guesses above -- `publish`, `submit`, `apply` and
            # `merge` are near nothing and are exactly what a model reaches
            # for when it wants to write.  Ranked candidates come first
            # because they are usually right; the list is what makes a way
            # back exist at all.
            suggestions = _near_tools(name, handlers)
            detail = f"unknown tool {name!r}."
            if suggestions:
                detail += " Did you mean " + ", ".join(suggestions) + "?"
            detail += (
                " The tools are: " + ", ".join(handlers) + ". To write a "
                "clause use edit_rule; to declare a stage use add_step, to change its "
                "interface edit_step, and to remove it delete_step (each also an entry "
                "kind of edit_rule operations: substep, interface, remove_substep). "
                "These tools write directly to the rule base."
            )
            return {
                "ok": False,
                "error": detail,
                "did_you_mean": suggestions,
                "tools": list(handlers),
            }
        if not isinstance(arguments, Mapping):
            return {"ok": False, "error": "tool arguments must be an object"}
        arguments = _decoded_arguments(name, arguments)
        accepted = TOOL_PARAMETERS.get(name, frozenset())
        foreign = sorted(set(arguments) - accepted)
        if foreign:
            # The other half of the merged-tool-call bug handled above.  There
            # the endpoint concatenated the NAMES and it was obvious; here only
            # the argument objects merged, so a well-formed call arrives
            # carrying another tool's keys.  It used to reach Python and come
            # back as "claim_substep() got an unexpected keyword argument
            # 'operation'", which reads as the model's mistake: worker_06 spent
            # three turns apologising for it and lost a delete it never
            # re-issued, and worker_05 hit the same with read_rules's `since`.
            #
            # Not repaired, only reported.  The surviving object is built from
            # both calls and `substep` belongs to either, so guessing which
            # value was meant for which tool could stage the wrong clause.
            owners = sorted(
                {
                    other
                    for key in foreign
                    for other, params in TOOL_PARAMETERS.items()
                    if other != name and key in params
                }
            )
            detail = (
                f"{name} does not take {foreign!r}; it takes {sorted(accepted)!r}."
            )
            if owners:
                detail += (
                    f" Those arguments belong to {owners!r}, so this looks like "
                    "the endpoint merging two tool calls into one -- the same "
                    "fault that concatenates their names. Nothing was run. "
                    "Re-issue them as separate calls, one per block."
                )
            return {"ok": False, "error": detail, "merged_tools": [name, *owners]}
        # The other direction of the same table: an argument this tool needs and
        # was not given.  It used to reach Python, which answered with the
        # callee's signature -- "LLMTools.edit_rule() missing 1 required
        # positional argument: 'operation'" -- and a model reads a signature
        # error as a description of itself.
        missing = _missing_required(name, arguments, handler)
        if missing:
            return {"ok": False, "error": missing}
        # Under the workspace the comparison is a background job of its own
        # lane; a pending one never defers the gate.
        if name == "check" and self.auto_correctness and getattr(self, "workspace", None) is None and (
            self._feedback_job is not None and not self._feedback_job.get("error")
        ):
            return {"ok": False, "error": "Automatic correctness feedback is pending for this "
                    f"published edit batch. Read it at the response boundary before requesting {name}; "
                    "no check allowance was spent and the input has not rotated."}
        # A check on the published rules the last check of this input judged
        # repeats that verdict (Chang, 2026-10-06: "change our check tool call,
        # if no rule edit compared to last check, just reject").
        unchanged = getattr(self, "unchanged_check", None)
        if name == "check" and not by_run and unchanged is not None and (reason := unchanged()) is not None:
            return {"ok": False, "error": reason}
        try:
            service = getattr(self, 'workspace', None)
            # Background evaluations use separate tools and immutable revisions.
            # Legacy blocking helpers retain their API but yield the peer gate
            # and submit to the same function queue as background jobs.
            waiting = service is not None and name in EVALUATION_TOOLS | {'run_toolchain'}
            independent = name in _INDEPENDENT_TOOLS
            with self.workspace_wait() if waiting or independent else nullcontext():
                lane = (service.jobs.evaluation_request(getattr(self.repository, 'track', None) or self.track)
                        if waiting and name in EVALUATION_TOOLS else nullcontext())
                with lane:
                    original = self.repository
                    try:
                        samples, directory = nullcontext(), None
                        if waiting and name in EVALUATION_TOOLS:
                            from ...workspace.service import PinnedRepository
                            sequence = original.effective_snapshot()[0]
                            self.repository = PinnedRepository(original, sequence)
                            ledger = getattr(service, 'memory_ledger', None)
                            if ledger is not None:
                                # This call's own memory samples (DESIGN 20.37), kept like a
                                # job's: read_memory reads them, and after an out-of-memory
                                # kill the notice quotes them.
                                from ...pipeline.memory import samples_into
                                track = getattr(original, 'track', None) or self.track
                                directory = ledger.call_directory(track, name)
                                samples = samples_into(directory, track=track, tool=name, call=directory.name,
                                                       sequence=sequence)
                        with samples:
                            return {"ok": True, **handler(**dict(arguments))}
                    finally:
                        self.repository = original
        except (EngineError, RepositoryError, RuleOverlayError, SubstepError, ToolchainError, TypeError,
                ValueError) as error:
            # A SubstepError is the candidate's own staging or interface fault
            # (a stage reading another stage's private relation, a pass that
            # raised): a refusal to repair, never a harness fault to retry.
            return {"ok": False, "error": str(error)}
        except Exception as error:  # noqa: BLE001 - a harness fault is an answer
            # Everything above is the tool refusing the call. This is the run
            # itself failing inside the tool, and it used to leave the round:
            # the exception went past `LLMController.run`, taking the session,
            # the accumulated context with it, for a fault
            # the model did not cause and cannot fix from its side. A raw Python
            # exception must not reach a worker undecoded -- and it must not end
            # the round either -- so it becomes an ordinary refusal that says
            # which half of the system broke.
            #
            # It does NOT claim nothing happened. A fault after `edit_rule` has
            # already appended would make that a lie, so the result names the
            # one tool that can answer the question instead.
            return {
                "ok": False,
                "kind": "harness_fault",
                "tool": name,
                "error": (
                    f"the run itself failed while executing {name}: "
                    f"{type(error).__name__}: {error}. That is a fault in the harness's "
                    f"own code, not in your arguments and not in the rule base, "
                    f"so re-spelling the call will not help. This result cannot "
                    f"say whether the call had taken effect before it failed: "
                    f"read_rules(since=<the staged_rules number from your last "
                    f"result>) is what says what the shared base actually holds "
                    f"now. Retry the call once -- a fault that does not repeat "
                    f"was transient. If it repeats, leave this tool alone, put "
                    f"what you were doing in write_note(...) so your "
                    f"peers and the operator can see it, and carry on with the "
                    f"other tools."
                ),
            }
