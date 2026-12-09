"""Conversation maintenance: restore slimming, compaction predicates,
journal bounding, and the prose-only nudge."""

from __future__ import annotations

from ..limits import get as get_limit

import json
import os
from typing import Mapping, Sequence
from .errors import LLMError, context_rejected as _context_rejected
from .provider import LLMResponse, _MAX_TOOL_CALLS_PER_TURN
from .schema import TOOL_NAMES
from .observation import header_of


# Consecutive prose-only turns tolerated before the round is ended.  Generous
# enough that an ordinary "let me think" turn costs nothing, small enough that a
# session which has lost the tool channel is recycled in minutes rather than
# holding a backend slot for hours.
_PROSE_ONLY_LIMIT = get_limit("llm.prose_only_turns")


# A model that cannot get its calls onto the tool channel writes them into prose
# instead, and every envelope it guesses looks like one of these.  Naming the
# count without naming the tools was worse than saying nothing: one worker read
# "five available tools", enumerated five of the seven from memory, and spent
# 100k output tokens over ninety minutes trying to find the invocation syntax
# for a set that was already wrong.
def _prose_tool_attempt(content: str | None) -> str | None:
    """The tool a prose-only turn was visibly trying to call, if any."""

    text = content or ""
    if not text:
        return None
    for name in TOOL_NAMES:
        if name in text:
            return name
    return None


def _prose_only_nudge(attempt: str | None, streak: int) -> str:
    """Tell a prose-only turn what it must do, and what it just did wrong."""

    listed = ", ".join(TOOL_NAMES)
    lines = [
        f"Your last message reached the run as prose. The {len(TOOL_NAMES)} tools "
        f"are {listed}, and they are callable only through this API's tool-call "
        "channel, which your response did not use.",
    ]
    if attempt is not None:
        lines.append(
            f"Your message body contains a {attempt} call written as text. Text is "
            "never parsed as a call, so rewriting it in another JSON shape will "
            "not help; emit a real tool call instead."
        )
    if streak >= 3:
        lines.append(
            f"This is {streak} prose-only turns in a row and nothing has been "
            "staged. If your client cannot emit tool calls, say so plainly in one "
            "short sentence and stop; the round will end and be restarted."
        )
    lines.append(
        "A prose-only response does not advance the shared rule base or produce a "
        "runnable candidate."
    )
    return " ".join(lines)


_COMPACT_AT_FRACTION = get_limit("llm.compact_fraction")



def _unsendable(error: LLMError) -> bool:
    """Whether the endpoint has said, one way or another, THIS CANNOT BE SENT.

    Three ways it says it, and one remedy for all three -- send less:

      * an explicit context rejection, which names the limit;
      * silence, which names nothing, because a request that draws zero bytes
        has still been refused;
      * a status that ENDS a silent episode.  The same payload already drew
        nothing, so a 502 arriving after it is the gateway putting a number on
        that refusal, not a fresh and unrelated blip.  Without this third case
        the round ended and the next one restored the session and sent the same
        payload again: measured 2026-09-04 on mbpp/worker_02 and worker_03,
        rounds of 15,316s and 15,854s that staged nothing between them.

    A transient status on its own is deliberately NOT here.  A 502 with no
    silence behind it is an ordinary blip, the provider already retries it, and
    compacting on one would throw away context for a hiccup.
    """

    return _context_rejected(error) or error.silent or error.after_silence


def _why_unsendable(error: LLMError) -> str:
    """Which of the three it was, in the words the journal carries."""

    if error.silent:
        return "the endpoint answered nothing"
    if error.after_silence:
        return "the endpoint answered nothing, then failed the same request"
    return "the endpoint rejected the context"


def _sdk_context(usage: Mapping[str, object] | None) -> Mapping[str, object] | None:
    """Verified relay metadata; SDK totals are not native request token counts."""
    context = usage.get('context_management') if isinstance(usage, Mapping) else None
    if (isinstance(context, Mapping) and context.get('owner') == 'codex_sdk'
            and isinstance(context.get('thread_id'), str) and context['thread_id']
            and type(context.get('generation')) is int and context['generation'] >= 0):
        return context
    return None


def _usage_tokens(usage: Mapping[str, object] | None) -> int | None:
    if not isinstance(usage, Mapping):
        return None

    def count(name: str) -> int | None:
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    total = count("total_tokens")
    if total is not None:
        return total
    prompt = count("prompt_tokens")
    completion = count("completion_tokens")
    if prompt is None or completion is None:
        return None
    return prompt + completion


def _estimated_tokens(messages: Sequence[Mapping[str, object]], tools=()) -> int:
    """Conservative wire-size estimate when native token counts are absent.

    Count arguments, reasoning text, schemas and UTF-8 as well as content.
    Two bytes per token is an estimate, never a billing measurement; managed
    Codex session totals include its outer shell and cannot replace it.
    """
    value = {'messages': list(messages), **({'tools': list(tools)} if tools else {})}
    size = len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    return (size + 1) // 2


# The label every round-opening trigger is delivered under (the controller's
# MessageDesk writes it as the message's first line).
TRIGGER_LABEL = "round trigger"
TRIGGER_LABEL_PREFIX = "[" + TRIGGER_LABEL


def _stored_reference(content: object, store) -> str | None:
    """An earlier delivered result as a pointer to its stored whole and its summary."""

    found = header_of(content)
    if found is None or found[1] is None or store is None:
        return None
    name, identifier = found
    record = store.metadata(identifier)
    if record is None:
        return None
    sections = record.get("sections") or []
    summary = ''
    # Old observations can predate bounded delivery and contain a giant
    # first section. Do not put it straight back into a cold model request.
    if sections and sections[0]['characters'] > get_limit('feedback.page_chars') // 2:
        summary = ('Summary exceeds one page; read_observation(id="' + identifier
                   + '") lists the preserved sections and continuation cursors.')
    elif sections:
        summary = store.page(identifier, sections[0]['key'], budget=get_limit('feedback.page_chars') // 2)['text']
    return (
        f"[{name} · observation {identifier} · earlier in this session]\n"
        f"This result is not repeated here; it is stored whole and read_observation(id=\"{identifier}\") "
        "returns its summary and every section. Its summary:\n" + summary
    )


def _is_trigger(message: Mapping[str, object]) -> bool:
    """A round-opening trigger that trusted code built, not something the model wrote.

    Recognised by shape rather than by position: `you_are` and `issues` are the
    two fields `LLMTrigger.snapshot()` always carries and nothing else in a
    session does.  A prose nudge or a restore notice is an ordinary user message
    and is left alone.
    """

    if message.get("role") != "user":
        return False
    content = message.get("content")
    if not isinstance(content, str):
        return False
    if content.startswith(TRIGGER_LABEL_PREFIX):
        return True
    if not content.startswith("{"):
        return False
    try:
        value = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return False
    return isinstance(value, dict) and "you_are" in value and "issues" in value


def _slim_restored_messages(
    messages: Sequence[Mapping[str, object]],
    *,
    keep_recent: int = 24,
    min_result_chars: int = 2_000,
    store=None,
) -> list[dict[str, object]] | None:
    """Old tool results replaced with re-fetch stubs, for a cold first send.

    A restored session is re-sent whole to a provider that has none of it
    cached, so its first request is the most expensive prefill the endpoint
    will see from this pool -- and a loaded endpoint sheds exactly that
    request.  Measured on oxbeta 2026-08-24: two workers whose restored
    sessions weighed 245k and 302k tokens died on their first request every
    round for half an hour ("Provider returned error", zero turns), while six
    peers riding warm caches worked through the same load.

    Tool RESULTS are the bulk of the weight and the one part of a session
    that is re-fetchable by construction: the base, the facts and the C are
    all behind tools whose whole design is that reading is cheap.  So results
    outside the most recent window are replaced with a stub naming what to
    re-read, mechanically, with no model call.  Assistant turns -- the
    worker's own reasoning and plans -- are never touched, and neither is
    anything inside the recent window, which is the working state.

    Returns the slimmed list, or None when the session is under the
    threshold (RLCRAFTER_LLM_RESTORE_SLIM estimated tokens; 0 disables) or nothing
    qualified -- callers keep the original in either case.
    """

    threshold = get_limit("llm.restore_slim_tokens")
    if threshold <= 0:
        return None
    estimated = _estimated_tokens(messages)
    if estimated <= threshold:
        return None
    cutoff = max(0, len(messages) - keep_recent)
    slimmed: list[dict[str, object]] = []
    replaced = 0
    # Recency does not sanctify size.  The session that proved it held 93
    # older messages totalling 105k chars and ONE two-megabyte tool result in
    # the recent window -- a check whose raw oracle block carried 9,101 clang
    # diagnostics -- so a slim that respected the window kept 96% of the
    # weight.  A single result that large is never working state a model can
    # use; it is stubbed wherever it sits.
    oversized_chars = get_limit("llm.restore_result_chars")
    # A superseded trigger is stale by construction.  Trusted code rebuilds the
    # trigger every round out of current state, so an older one describes a base
    # that has moved and issues that may no longer exist -- and the current one
    # is right there at the end of the conversation, which makes it the one part
    # of a session that needs no tool to re-fetch.  Measured on oxbeta
    # 2026-08-24: worker_04's session carried five near-identical triggers of
    # ~400k chars each, 2.1 MB of a 2.36 MB session, because the pre-fix
    # compile_diagnostic issue put one fact id per member -- 9,101 of them --
    # into a payload that is appended once per round.  The slim above exempted
    # them for being `user` messages, so every round re-sent 2.36 MB, drew a
    # persistent 400, spent the full 900s drain budget re-dialling and died: 23
    # retries, six hours, turn counter frozen at 390.  Capping the generator
    # fixes new triggers and does nothing for the ones already checkpointed.
    newest_trigger = -1
    for index, message in enumerate(messages):
        if _is_trigger(message):
            newest_trigger = index
    # The per-turn cap bounds the next runaway; a session that already holds one
    # has to be made sendable again, because nothing else will.  worker_05's
    # 3,973-call turn left 3,998 tool results that a previous restore had
    # already stubbed -- and 3,998 copies of a 340-character stub are still
    # 340k tokens, so stubbing could not save it.  The messages themselves have
    # to go, and they can only go in pairs: an assistant tool_call with no
    # result, or a result with no call, is itself a 400 from the provider.
    dropped_ids: set[object] = set()
    trimmed: dict[int, list] = {}
    for index, message in enumerate(messages):
        calls = message.get("tool_calls")
        if not isinstance(calls, (list, tuple)):
            continue
        if len(calls) <= _MAX_TOOL_CALLS_PER_TURN:
            continue
        trimmed[index] = list(calls[:_MAX_TOOL_CALLS_PER_TURN])
        for call in calls[_MAX_TOOL_CALLS_PER_TURN:]:
            if isinstance(call, Mapping):
                dropped_ids.add(call.get("id"))
    for index, message in enumerate(messages):
        if message.get("role") == "tool" and (
            message.get("tool_call_id") in dropped_ids
        ):
            replaced += 1
            continue
        if index in trimmed:
            slimmed.append({**message, "tool_calls": trimmed[index]})
            replaced += 1
            continue
        content = str(message.get("content") or "")
        if message.get("role") == "tool" and (
            (index < cutoff and len(content) >= min_result_chars)
            or len(content) >= oversized_chars
        ):
            reference = _stored_reference(content, store)
            if reference is not None and len(reference) < len(content):
                slimmed.append({**message, "content": reference})
            else:
                stub = {
                    "observation_dropped_on_restore": True,
                    "instruction": (
                        "This tool result predated a session restore and was "
                        "replaced to keep the restored request small. It was not "
                        "stored, so it cannot be read back whole: the tool that "
                        "produced it answers the same question again (read_rules, "
                        "query_facts, read_rust and trace_fact read the current state; "
                        "an evaluation result is always stored and is read with "
                        "read_observation)."
                    ),
                }
                slimmed.append(
                    {**message, "content": json.dumps(stub, sort_keys=True)}
                )
            replaced += 1
        elif (
            index != newest_trigger
            and len(content) >= min_result_chars
            and _is_trigger(message)
        ):
            stub = {
                "superseded_trigger_dropped_on_restore": True,
                "instruction": (
                    "This was an earlier round's trigger. It has been replaced "
                    "because the newest trigger, at the end of this "
                    "conversation, reports the current issues against the "
                    "current base -- an older one describes a base that has "
                    "since moved. Your own turns are untouched."
                ),
            }
            slimmed.append(
                {**message, "content": json.dumps(stub, sort_keys=True)}
            )
            replaced += 1
        else:
            slimmed.append(dict(message))
    return slimmed if replaced else None


def _compact_at_floor(context_window: int) -> int:
    """An absolute token count at which to compact, whatever the window says.

    Compaction fires at 80% of the *declared* window and is guarded on the
    window being non-zero, so an endpoint that publishes no context length --
    which is how the DeepSeek server behaves -- disables compaction entirely
    and the session grows without bound.  Declaring `--llm-context` is still
    the right answer; this is the answer when nobody did.

    A floor at or above the window is ignored rather than obeyed: it would
    never trip before the percentage rule does, so honouring it would only make
    a misconfiguration look like a setting.
    """

    floor = get_limit("llm.compact_at_tokens")
    if floor <= 0:
        return 0
    if context_window > 0 and floor >= context_window:
        return 0
    return floor


def _near_context_limit(
    response: LLMResponse,
    context_window: int,
    messages: Sequence[Mapping[str, object]] = (),
    *,
    extra_tokens: int = 0,
    tools: Sequence[Mapping[str, object]] = (),
) -> bool:
    """Whether this session is large enough to compact, by tokens or by weight.

    An endpoint that omits `usage` is not a small session, and both rules below
    read a token count -- so a missing field disabled compaction exactly the way
    a zero declared window used to, silently and with no setting to blame.  A
    local llama.cpp server and OpenRouter both omit it (see the stream request
    the provider builds), so this is a habit, not an edge case. The fallback
    estimates the complete native payload, including arguments and schemas.
    It is deliberately separate from cumulative managed Codex token usage.

    ``extra_tokens`` is what the response's usage cannot have seen: the tool
    results this turn appended after it, which the next request carries.
    Read off the usage alone, a turn whose results outweighed the session
    was judged small, and the request that followed was never sendable
    (ExeBench worker_00, 2026-09-24: one 2.78 MB result, 429 for the whole
    900 s drain window, round lost). The wire-size fallback already reads
    ``messages`` with those results in it, so the extra is added only to
    the usage figure.
    """

    if _sdk_context(response.usage) is not None:
        return False
    used = _usage_tokens(response.usage)
    if used is None:
        used = _estimated_tokens(messages, tools)
    else:
        used += max(0, int(extra_tokens))
    if not used:
        return False
    floor = _compact_at_floor(context_window)
    if floor and used >= floor:
        return True
    return (
        context_window > 0
        and used >= context_window * _COMPACT_AT_FRACTION
    )


# Below this fraction of the declared window a session is small enough that
# summarising one observation buys nothing and costs a full-context completion.
_READ_RULES_FORK_FRACTION = get_limit("llm.rules_summary_fraction")



# Slack under a turn's cap: estimates are imperfect and the compaction prompt
# itself is appended before that request.
_TURN_CAP_MARGIN = get_limit("llm.response_reserve_tokens")
# The least a turn may be allowed.  Below this the prompt is already inside
# the window's last few thousand tokens, and the answer is the rejection path
# (compact, send less), not a reply squeezed to nothing.
_TURN_CAP_FLOOR = get_limit("llm.response_floor_tokens")


def _completion_tokens(usage: Mapping[str, object] | None) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    value = usage.get("completion_tokens")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _turn_cap(
    context_window: int,
    last_usage: Mapping[str, object] | None,
    messages: Sequence[Mapping[str, object]],
    compact_max_tokens: int,
    *,
    tools: Sequence[Mapping[str, object]] = (),
) -> int | None:
    """How far this turn's reply may run, in tokens, or None when unknowable.

    The room the compaction point leaves below the window, less what the
    compaction request itself will need.  Compaction reads a RESPONSE, so one
    reply that runs past the window defeats it: measured 2026-09-08 on
    humaneval/worker_00, a 149,390-token reply of filler took a 350,610-token
    session to exactly the 500,000-token window in 27 minutes, and the
    compaction request that followed was refused as over-long (HTTP 400) until
    the oldest half of the session was dropped.

    Derived from the knobs that already exist -- the declared window, the
    compaction point (`RLCRAFTER_LLM_COMPACT_AT` or 80%), the compaction budget --
    rather than a fourth knob, and not a limit on the model's work: on a 500k
    window with the 400k floor it is 89,760 tokens, and of 2,556 tool-bearing
    turns journaled across the live pools all but one fit under it (p99.9 was
    62,265).  A reply that runs longer is repeating itself, not deciding, and
    the note the controller sends says so.

    The prompt is estimated, never known before the request: the last
    response's total plus a wire-size estimate of appended messages, or the
    complete transcript and schemas when there is no per-request usage (a
    restored, just-compacted or managed Codex session).
    """

    if _sdk_context(last_usage) is not None:
        return None
    if isinstance(context_window, bool) or not isinstance(context_window, int):
        return None
    if context_window <= 0:
        return None
    floor = _compact_at_floor(context_window)
    if not floor:
        floor = int(context_window * _COMPACT_AT_FRACTION)
    prompt = _usage_tokens(last_usage)
    if prompt is None:
        prompt = _estimated_tokens(messages, tools)
    else:
        for message in reversed(messages):
            if message.get("role") == "assistant":
                break
            prompt += _estimated_tokens([message])
    room = context_window - max(prompt, floor) - compact_max_tokens - _TURN_CAP_MARGIN
    return max(room, _TURN_CAP_FLOOR)


def _turn_cut_note(cap: int | None, produced: int | None) -> str:
    """Tell a reply the turn cap cut what happened, and what to do instead."""

    at = f"the {cap:,}-token turn cap" if cap else "the turn cap"
    after = f" after {produced:,} tokens" if produced else ""
    return (
        f"Your last reply was cut off at {at}{after}. It reached no tool call, "
        "so nothing ran and nothing was staged. The cap is the room the "
        "compaction point leaves below the context window, not a budget you "
        "can raise, and a reply that long is repeating itself rather than "
        "deciding. Decide, then act in one short reply: a tool call with what "
        "you already know, or one sentence naming the one thing you still "
        "need to read."
    )


def _past_read_rules_floor(response: LLMResponse, context_window: int) -> bool:
    """Whether this session is large enough for a read_rules fork to be worth it.

    Every un-compacted `read_rules` result costs one hidden full-context
    completion -- about 646 of them across the two archived pools -- and on a
    small session that is the whole cost with none of the benefit. Unknown
    usage is not evidence that the floor was crossed. Whole-context compaction
    has its own size estimate and remains available when needed.
    """

    if _sdk_context(response.usage) is not None:
        return False
    used = _usage_tokens(response.usage)
    if context_window <= 0 or used is None:
        return False
    return (
        used >= context_window * _READ_RULES_FORK_FRACTION
    )


def _raw_read_rules_results(
    messages: Sequence[Mapping[str, object]],
) -> list[tuple[int, str, dict[str, object]]]:
    """Find durable ``read_rules`` observations that still contain the raw dump.

    The tool message itself carries only its call id, so recover the name from
    the assistant message that requested it.  A compacted result keeps the same
    call id and is marked inside its JSON content; scanning the messages rather
    than keeping another pending list makes process restart follow the same path
    as an uninterrupted turn.
    """

    tool_names: dict[object, object] = {}
    for message in messages:
        calls = message.get("tool_calls")
        if not isinstance(calls, (list, tuple)):
            continue
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if isinstance(function, Mapping):
                tool_names[call.get("id")] = function.get("name")

    found: list[tuple[int, str, dict[str, object]]] = []
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        identifier = message.get("tool_call_id")
        name = tool_names.get(identifier, message.get("name"))
        if name != "read_rules" or not isinstance(identifier, str):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        delivered = header_of(content)
        if delivered is not None:
            # A rendered result: the raw dump unless it is already a record or
            # a refusal (a refusal is a small diagnostic, kept as it is).
            label = delivered[0]
            if label == "read_rules result" and "· refused" not in content.split("\n", 1)[0]:
                found.append((index, identifier, {"observation": delivered[1]}))
            continue
        try:
            value = json.loads(content)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        if value.get("read_rules_compacted") is True:
            continue
        # A rejected call is already a small diagnostic.  Successful results
        # have these three fields regardless of the since/substep shape.
        if not {"track", "revision", "staged_rules"}.issubset(value):
            continue
        found.append((index, identifier, value))
    return found


def _journal_tool_result(name: str, outcome: Mapping[str, object]) -> Mapping[str, object]:
    """Keep a read_rules audit entry without append-journalling its rule dump."""

    if name == "check":
        recorded = dict(outcome)
        draw = outcome.get("draw")
        if isinstance(draw, Mapping) and isinstance(draw.get("per_function"), list):
            # The rich list is abbreviated after 40 rows. Rotating batches
            # need the complete membership and emission bits for reporting;
            # keep this compact mapping in the journal, not the model prompt.
            outcomes = {str(row["function"]): bool(row.get("emitted"))
                        for row in draw["per_function"]
                        if isinstance(row, Mapping) and row.get("function")}
            recorded["draw"] = {**draw, "emission_by_function": outcomes}
        inner = outcome.get("result")
        oracle = inner.get("oracle") if isinstance(inner, Mapping) else None
        if isinstance(oracle, Mapping):
            checks = {str(row["candidate"]): {key: row.get(key) for key in ("verdict", "unrun")}
                      for row in oracle.get("checks") or []
                      if isinstance(row, Mapping) and row.get("candidate")}
            instruments: dict[str, dict[str, object]] = {}
            for row in oracle.get("instruments") or []:
                if isinstance(row, Mapping) and row.get("function") and row.get("instrument"):
                    instruments.setdefault(str(row["function"]), {})[str(row["instrument"])] = row.get("verdict")
            recorded["result"] = {**inner, "oracle": {**oracle,
                "checks_by_function": checks, "instruments_by_function": instruments}}
        return recorded

    if name != "read_rules" or not {
        "track",
        "revision",
        "staged_rules",
    }.issubset(outcome):
        return outcome

    encoded = json.dumps(outcome, sort_keys=True, default=str).encode("utf-8")
    result: dict[str, object] = {
        "raw_result_omitted": True,
        "raw_bytes": len(encoded),
        "track": outcome["track"],
        "revision": outcome["revision"],
        "staged_rules": outcome["staged_rules"],
    }
    stages = outcome.get("stages")
    if isinstance(stages, list):
        stage_counts: list[dict[str, object]] = []
        for stage in stages:
            if not isinstance(stage, Mapping):
                continue
            rules = stage.get("rules")
            stage_counts.append(
                {
                    "name": stage.get("name"),
                    "rules": len(rules) if isinstance(rules, list) else None,
                }
            )
        result["stages"] = stage_counts
    elif isinstance(stages, str):
        result["stages"] = stages
    rules = outcome.get("rules")
    if isinstance(rules, list):
        # The by-id form carries no stage dump, so what is worth journalling is
        # which clauses were asked for.
        result["rules"] = [
            row.get("rule_id") for row in rules if isinstance(row, Mapping)
        ]
    if outcome.get("unknown_rule_ids"):
        result["unknown_rule_ids"] = outcome["unknown_rule_ids"]

    changed = outcome.get("changed")
    if isinstance(changed, Mapping):
        result["changed"] = {
            key: changed[key]
            for key in ("since", "now", "operations", "by_peers")
            if key in changed
        }
        still = changed.get("still")
        if isinstance(still, Mapping):
            # Journalled so the polling this reports stays measurable from the
            # outside; it is two integers, not a dump.
            result["changed"]["still"] = {
                key: still[key]
                for key in ("asked_at_this_cursor", "unchanged_for_s")
                if key in still
            }
    peers = outcome.get("peers")
    if isinstance(peers, Mapping):
        result["peers"] = {
            key: peers[key]
            for key in ("peer_rules_staged", "by")
            if key in peers
        }
    return result


# How deep a journalled value is kept.  The string and list bounds below are
# what actually stop a turn record exploding; the depth cap is only a guard
# against a pathological structure, and set at 6 it cut exactly where the
# evidence is: the controller journals the LIST of observed calls, so a
# check's per-pair oracle record sits at depth 7 and every verdict in every
# round's journal read `{"...": 40}` (measured 2026-09-02 across both live
# pools).  The record an operator audits from must contain what the oracle
# said; the model's own copy of it always did.
_JOURNAL_MAX_DEPTH = 10


def _journal_value(value, *, depth: int = 0):
    """Bound one journalled value so a turn record stays readable.

    Nothing is dropped silently: an abbreviated string carries its full length,
    and an abbreviated list carries its full count.  A read_rules result is the
    whole rule base and a check result carries the whole C program, so writing
    them verbatim every turn would bury the record it is meant to be.
    """

    if depth > _JOURNAL_MAX_DEPTH:
        return "..."
    if isinstance(value, str):
        if len(value) <= 4000:
            return value
        return {"_truncated": len(value), "head": value[:4000]}
    if isinstance(value, Mapping):
        if value.get("kind") == "random_train_batch":
            # This is a sampling receipt, not a verbose tool observation.
            # Truncating its membership at 40 loses both replay and the
            # training table's attribution for the usual 60-function draw.
            return dict(value)
        return {str(k): _journal_value(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) <= 40:
            return [_journal_value(v, depth=depth + 1) for v in value]
        return {
            "_of": len(value),
            "head": [_journal_value(v, depth=depth + 1) for v in value[:40]],
        }
    return value


# What a discarded observation is told to do instead, per tool, when the
# endpoint refuses a request's size and the observation was never stored
# (legacy sessions; everything delivered now is stored when large).
_NARROWER_OBSERVATION = {
    "check": "read_observation(id=...) for a stored check, or read_feedback(function=...)",
    "try_emit": "call try_emit again, with functions=[...] to spell part of the draw instead of all of it",
    "try_rule": "historical retired tool; read_observation(id=...) for its saved result, or try_emit for the current published revision",
    "read_rules": "read_rules(substep=...) for one stage, or since=N for the diff",
    "query_facts": "query_facts(relation, where=[...], limit=...) for the rows you need",
    "read_rust": "read_rust(start=..., count=...) for a window of the program",
    "trace_fact": "trace_fact(..., max_depth=..., max_derivations=...)",
}


def _closing_tool_messages(messages: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """The last completed tool batch, without the preceding conversation.

    Forced rotation can close immediately after tools finish, before any model
    sees their results. Keep matched request/result messages so the next input
    can deliver this final feedback without rerunning the old input. Keeping
    tool messages (rather than a large opaque user string) also preserves the
    normal observation bounds and compaction behavior.
    """
    last = next((i for i in range(len(messages) - 1, -1, -1)
                 if messages[i].get("role") == "assistant"), None)
    if last is None:
        return []
    calls = messages[last].get("tool_calls") or []
    requested = {call.get("id") for call in calls}
    results = [dict(message) for message in messages[last + 1:]
               if message.get("role") == "tool" and message.get("tool_call_id") in requested]
    completed = {message.get("tool_call_id") for message in results}
    if not completed:
        return []
    request = dict(messages[last])
    request["tool_calls"] = [dict(call) for call in calls if call.get("id") in completed]
    return [request, *results]


# Tools whose most recent result is protected from being the one discarded.
# This used to be `commit`, a tool that no longer exists, so nothing was
# protected at all -- and the largest observation in a session is almost always
# the emitted C, which is the one thing the turn after a compaction needs.
_PROTECTED_RESULTS = ("check", "try_emit")


# An observation at or below this is already a stub (the replacement below is
# a few hundred bytes), so replacing it frees nothing.  See the floor's use in
# _compact_rejected_tool_result.
_STUB_FLOOR_BYTES = 4_000


def _compact_rejected_tool_result(
    messages: list[dict[str, object]], error: LLMError, store=None
) -> dict[str, object] | None:
    """Discard one observation only after the endpoint rejects its request size.

    A model may deliberately request an untruncated relation, but a result
    larger than the serving window cannot be sent back.  Keep the most recent
    evaluation result and the surrounding dialogue; replace only the largest
    other tool observation with a recorded instruction naming what a narrower
    one would be *for that tool*.
    """

    if not _context_rejected(error):
        return None

    tool_names: dict[object, object] = {}
    for message in messages:
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if isinstance(function, Mapping):
                tool_names[call.get("id")] = function.get("name")

    protected = max(
        (
            index
            for index, message in enumerate(messages)
            if message.get("role") == "tool"
            and tool_names.get(message.get("tool_call_id")) in _PROTECTED_RESULTS
        ),
        default=None,
    )
    candidates: list[tuple[int, int, str]] = []
    reserve: list[tuple[int, int, str]] = []
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        name = tool_names.get(message.get("tool_call_id"))
        entry = (len(content.encode("utf-8")), index, str(name or "tool"))
        (reserve if index == protected else candidates).append(entry)
    # Protected, not untouchable: if the last evaluation's result is the only
    # observation there is, discarding it beats failing the whole round on a
    # request that cannot be sent.
    candidates = candidates or reserve
    # Only observations big enough for discarding one to MEAN anything.  This
    # function reports progress by returning non-None, and the caller loops on
    # that: without a floor it kept "trimming" messages that were already
    # stubs, returned a replacement every time, and never shrank the request.
    # Measured 2026-08-31 on ojoint worker_05: a session whose weight was
    # assistant reasoning rather than tool results looped here at ~1.5
    # rejected requests a second for 50 minutes, recording no turn and holding
    # serve capacity, and a restart reproduced it within 18 minutes. A trim
    # that cannot shrink the payload is not progress and must not be reported
    # as progress.
    candidates = [entry for entry in candidates if entry[0] > _STUB_FLOOR_BYTES]
    if not candidates:
        return None

    size, index, name = max(candidates)
    reference = _stored_reference(messages[index].get("content"), store)
    if reference is not None and len(reference.encode("utf-8")) < size:
        # Stored whole: what leaves the conversation is a copy, and the
        # pointer and summary that replace it lose nothing.
        messages[index]["content"] = reference
        return {"replaced_with_reference": header_of(reference)[1], "discarded_bytes": size, "tool": name}
    advice = _NARROWER_OBSERVATION.get(
        name, "repeat the observation with a much smaller explicit limit"
    )
    replacement = {
        "ok": False,
        "error": (
            "This observation exceeded the model context and was discarded. "
            f"Use an issue fact_id with trace_fact, or {advice}."
        ),
        "discarded_bytes": size,
        "tool": name,
    }
    messages[index]["content"] = json.dumps(replacement, sort_keys=True)
    return replacement


def _drop_oldest_half(messages: list[dict[str, object]]) -> int | None:
    """Halve a conversation that the endpoint refuses even after trimming.

    The last resort under a hard context wall, and only ever reached from
    compaction -- whose entire purpose is to replace old turns with a summary,
    so dropping the oldest of them costs the least of anything available.  The
    leading system message stays (it is trusted code's, rebuilt every round
    anyway) and so does the trailing compaction prompt, or the request stops
    being a compaction request.

    Returns how many messages were dropped, or None when there is nothing left
    to drop -- which the caller must treat as "this cannot be sent", never as
    success.  An assistant message whose tool_calls are answered by a tool
    message later in the list is dropped together with those answers: a
    tool result whose call is gone is a protocol error at the endpoint, which
    would trade a size refusal for a shape refusal.
    """

    if len(messages) <= 3:
        return None
    head = 1 if messages and messages[0].get("role") == "system" else 0
    tail = 1  # the compaction prompt
    body = len(messages) - head - tail
    if body <= 2:
        return None
    cut = head + body // 2
    # Never cut between a tool_calls message and its answers: walk forward
    # past any tool results that answer a call being dropped.
    while cut < len(messages) - tail and messages[cut].get("role") == "tool":
        cut += 1
    if cut >= len(messages) - tail:
        return None
    del messages[head:cut]
    return cut - head


def _assistant_message(response: LLMResponse) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": response.content}
    if response.reasoning:
        message["reasoning_content"] = response.reasoning
    if response.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.identifier,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments),
                },
            }
            for call in response.tool_calls
        ]
    return message
