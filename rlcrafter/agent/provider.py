"""The HTTP side of the loop: one SSE-streaming Chat Completions request
per model turn, with the retry policy around it."""

from __future__ import annotations

from ..limits import get as get_limit

import json
import random
import time
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence, TextIO
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
from .errors import LLMError, context_rejected
from ..pipeline import phase


@dataclass(frozen=True)
class ToolCall:
    identifier: str
    name: str
    arguments: Mapping[str, object]
    # The parse error when this call arrived malformed, or None.  A call whose
    # argument JSON is cut off used to raise out of response assembly and end
    # the ROUND -- measured on the oxbeta pool 2026-08-24, first hour: the
    # restructure worker twice generated a 45-50 clause `operations` batch,
    # the JSON truncated mid-string ("Unterminated string at char 990"), and
    # the worker with the pool's most important substep crash-looped while the
    # other seven staged normally.  Batch staging is what made oversized calls
    # ordinary, so the failure has to be an answer the model reads, not a
    # death: the call is carried through with its error and refused at
    # dispatch, where every other malformed-call case is already refused.
    invalid: str | None = None
    # How many further calls arrived in the same response and were dropped.  Set
    # only on the marker entry _tool_calls appends past the per-turn cap.
    dropped: int = 0


@dataclass(frozen=True)
class LLMResponse:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Mapping[str, object] | None = None
    elapsed_s: float = 0.0
    reasoning: str = ""
    # What ended the generation, in the endpoint's own words: "stop",
    # "tool_calls", or "length" when the reply ran into its token cap.  Empty
    # when the stream never said.  Read by the controller so a reply the cap
    # cut is told so, instead of being nudged as prose that "reached the run".
    finish_reason: str = ""


# One models list, read whole.  A local server publishes a handful of entries; a
# router publishes every model it can reach, which is megabytes.
_MODELS_BYTE_LIMIT = get_limit("llm.metadata_bytes")


class LLMProvider(Protocol):
    def complete(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[Mapping[str, object]],
        *,
        max_tokens: int | None = None,
    ) -> LLMResponse: ...


# One turn's tool calls, bounded.  Measured across 3,292 journalled turns of the
# oxbeta pool 2026-08-24: 99.5% made four calls or fewer and the largest
# legitimate turn made eleven.  Against that, worker_05 emitted a single
# assistant message carrying **3,973** tool calls -- 3,582 of them a bare
# `read_rules()` -- after spending its whole 65,536-token completion budget
# degenerating into repetition.  Trusted code ran every one, appended 3,998 tool
# results, and grew that session to 4,038 messages and 1.56M tokens against a
# declared 1M window: unsendable, so every subsequent round was dead on arrival.
# The cap sits well above any turn ever observed and three orders of magnitude
# below the degenerate one.
_MAX_TOOL_CALLS_PER_TURN = get_limit("llm.tool_calls_per_turn")


def _tool_calls(message: Mapping[str, object]) -> tuple[ToolCall, ...]:
    raw_calls = message.get("tool_calls") or ()
    if not isinstance(raw_calls, (list, tuple)):
        raise LLMError("LLM returned a non-list tool_calls value")
    overflow = max(0, len(raw_calls) - _MAX_TOOL_CALLS_PER_TURN) if _MAX_TOOL_CALLS_PER_TURN else 0
    if overflow:
        raw_calls = list(raw_calls)[:_MAX_TOOL_CALLS_PER_TURN]
    calls: list[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        try:
            if not isinstance(raw, Mapping):
                raise TypeError("tool call is not an object")
            function = raw["function"]
            if not isinstance(function, Mapping):
                raise TypeError("tool function is not an object")
            arguments = json.loads(str(function.get("arguments") or "{}"))
            if not isinstance(arguments, dict):
                raise TypeError("tool arguments are not an object")
            calls.append(
                ToolCall(
                    str(raw.get("id") or f"call-{index}"),
                    str(function["name"]),
                    arguments,
                )
            )
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            # A single call that arrived broken is refused at dispatch, not
            # raised here: raising ended the round, and a truncated argument
            # object is the model's largest calls failing -- exactly the calls
            # batch staging invites.  The name and id are salvaged when
            # present so the refusal can address the call the model believes
            # it made; a call so broken it has no name still gets a slot, so
            # the model is told rather than left inferring from silence.
            name = ""
            if isinstance(raw, Mapping):
                function = raw.get("function")
                if isinstance(function, Mapping):
                    name = str(function.get("name") or "")
                identifier = str(raw.get("id") or f"call-{index}")
            else:
                identifier = f"call-{index}"
            calls.append(
                ToolCall(identifier, name or "unknown", {}, invalid=str(error))
            )
    if overflow:
        # Reported, never silently truncated.  The marker takes a slot of its
        # own so the assistant message and the tool results stay one-to-one --
        # `_assistant_message` rebuilds the history entry from this same list,
        # so the capped response is what is stored as well as what is run.
        calls.append(
            ToolCall(
                "call-overflow", "unknown", {}, dropped=overflow
            )
        )
    return tuple(calls)


# OpenRouter is an ordinary OpenAI-compatible endpoint in every respect the loop
# cares about, so it needs no provider of its own.  Two of its habits do differ
# from a local llama.cpp/vLLM server and are handled where the request is built:
# it omits usage from a stream unless asked for it, and its model list is a few
# megabytes because it lists every model it routes to.
_OPENROUTER_HOSTS = frozenset({"openrouter.ai", "www.openrouter.ai"})


# Body fields the provider owns.  A caller that set one of these would change
# the request the loop believes it sent, so it is refused when the provider is
# constructed rather than silently overridden per turn.
_RESERVED_BODY_FIELDS = frozenset(
    {"model", "messages", "stream", "tools", "tool_choice", "max_tokens"}
)


# A refusal carrying one of these is the endpoint saying "not now", not "no".
# It is raised before the response body opens, so waiting it out replays nothing
# the caller has already seen.  400 is deliberately absent: a context rejection
# is the caller's to handle and would never clear on a retry.
_TRANSIENT_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})


def _upstream_provider_error(error: LLMError) -> bool:
    """A 400 that is the ROUTER reporting its upstream, not refusing us.

    OpenRouter forwards an upstream provider failure as HTTP 400 with the
    envelope `{"error": {"message": "Provider returned error", "metadata":
    {"provider_name": ...}}}` -- the same request, re-sent seconds later,
    succeeds.  Measured on the oxbeta pool 2026-08-24 16:47: worker_04's
    round died on one at its first request of the round, on an endpoint whose
    identical requests had served five hours of turns.  Treating every 400 as
    fatal is right for the case the comment above names -- a malformed or
    over-long request never clears on a retry -- so only this exact envelope,
    which describes the provider and not the request, is waited out.
    """

    # A router can wrap a permanent context rejection in the same upstream
    # envelope. Hand it to the controller's compaction path immediately;
    # replaying an oversized request cannot make it fit.
    if error.status != 400 or context_rejected(error):
        return False
    body = getattr(error, "body", "") or ""
    return "Provider returned error" in body


# How far above the router's own drain window a socket may sit with no byte
# arriving before it is called dead.  See `_read_timeout`.
_SILENCE_SLACK = get_limit("llm.silence_slack_seconds")


# How often a live stream journals that it is still producing.  Read by a
# monitor outside the process, which otherwise cannot tell a long generation
# from a parked request: both are one `endpoint` line and then silence.  Not
# per-token -- phase.log is an append on a shared NFS mount -- and well under
# the silence timeout above, so a stalled stream is still the absence of
# these lines rather than a slower cadence of them.
_STREAM_HEARTBEAT_S = get_limit("llm.heartbeat_seconds")


# How many dead sockets one turn will re-dial.  A silence timeout has already
# spent `read_timeout` seconds, so this is a small number by construction.
_SILENT_RETRIES = get_limit("llm.silent_retries")


def episode_error(error: LLMError, *, saw_silence: bool) -> LLMError:
    """The error to raise, told whether this payload had already drawn silence.

    An endpoint that answers nothing and an endpoint that answers 502 to the
    same bytes are reporting one condition, and only the first of them says so
    in a way the caller can act on.  Marking the episode rather than the reply
    keeps `silent` meaning what it says while letting the caller treat both as
    what they are: this request cannot be sent as it stands.

    The error object is annotated rather than rebuilt, so the status, body,
    headers and message a reader needs to diagnose it survive intact.
    """

    if saw_silence:
        error.after_silence = True
    return error


def _is_timeout(error: BaseException) -> bool:
    """A socket that timed out, however urllib chose to wrap it.

    A read timeout during response iteration propagates as `TimeoutError`; a
    connect timeout arrives inside `URLError.reason`.  Both are the same event.
    """

    if isinstance(error, TimeoutError):
        return True
    return isinstance(getattr(error, "reason", None), TimeoutError)


def _read_timeout(timeout: int, drain_wait: int) -> int:
    """The longest silence a live request is allowed, in seconds.

    `urlopen`'s timeout is applied per blocking socket operation, so it bounds
    the gap between bytes and not the length of the turn.  `RLCRAFTER_LLM_TIMEOUT=0`
    therefore never bought unlimited generation -- turn length was already
    unbounded -- it bought unlimited *silence*, which is the one thing no
    endpoint should get.  Measured on the oxbeta pool 2026-08-24: worker_04 sat
    in `urlopen(timeout=None)` for 4.8 hours of a 10-hour run, 48% of its life,
    asleep on one socket with nothing to detect it.  `run_worker.sh` was waiting
    on the child, and `supervise.sh`'s watchdog counts pool-wide staging, which
    seven live peers kept healthy.

    Silence is a reliable death signal here because a prefill that is merely
    slow is not silent: SSE keepalive comments arrive as bytes and reset the
    socket clock.  The floor sits above the router's own drain window all the
    same, because a local run's deliberate wait for a restarting backend must
    never be read as a dead socket, and not every endpoint sends keepalives.
    """

    return timeout or max(drain_wait, get_limit("llm.silence_floor_seconds")) + _SILENCE_SLACK


def _retry_after(error: LLMError) -> float | None:
    """The endpoint's own requested wait, in seconds, when it named one."""
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except ValueError:
        # The header also permits an HTTP date.  Backing off on our own schedule
        # is a fine answer to one we cannot read.
        return None
    return seconds if 0 <= seconds <= get_limit("llm.retry_after_max_seconds") else None


def _spread(wait: float, *, at_least: float = 0.0) -> float:
    """The same wait, moved off the instant every other worker chose.

    A pool shares one endpoint, so its workers meet a rate limit together and
    then back off together: the schedule was `2, 4, 8, 16, 32, 60` for all of
    them, computed from a constant, so eight workers refused at the same moment
    retried at the same moment and collided again at every step.  Measured on
    the oxalpha pool 2026-08-23: eight 429s in half an hour with three workers
    logging `waiting 2s` in the same second.  The backoff was doing its job on
    each worker in isolation and none of them was the problem alone.

    Two cases, because they mean different things:

    - Our own backoff carries no information about when the endpoint will be
      ready, so half of it is spent and half is drawn.  The floor keeps the
      schedule growing -- full jitter can draw near zero repeatedly, which is
      how a backoff quietly stops being one.
    - A `Retry-After` is the endpoint telling us when to come back, so it is a
      floor and never a target to undercut.  The spread is added on top and
      capped, because a server that says 60 does not want eight requests at 60.
    """
    if at_least:
        return at_least + random.uniform(0.0, min(2.0, at_least * 0.25))
    return wait / 2.0 + random.uniform(0.0, wait / 2.0)


def _is_openrouter(endpoint: str) -> bool:
    return (urlparse.urlparse(endpoint).hostname or "").lower() in _OPENROUTER_HOSTS


def _provider_order(value: Sequence[str] | str | None, what: str) -> tuple[str, ...]:
    """The upstream providers a request may be served by, in preference order."""

    if not value:
        return ()
    if isinstance(value, str):
        items = [part for part in value.replace(",", " ").split() if part]
    elif isinstance(value, Sequence):
        items = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"{what} must name providers as strings")
            items.extend(part for part in item.replace(",", " ").split() if part)
    else:
        raise ValueError(f"{what} must be a provider name or a sequence of them")
    order: list[str] = []
    for item in items:
        if item not in order:
            order.append(item)
    return tuple(order)


def _provider_key(name: object) -> str:
    """Compare a routing slug to a display name: 'google-vertex' is 'Google Vertex'."""

    if not isinstance(name, str):
        return ""
    return "".join(character for character in name.lower() if character.isalnum())


def _header_mapping(value: Mapping[str, str] | None, what: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping of header names to strings")
    headers: dict[str, str] = {}
    for name, item in value.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{what} contains an empty header name")
        if not isinstance(item, str):
            raise ValueError(f"{what}[{name!r}] must be a string")
        headers[name] = item
    return headers


def _body_mapping(value: Mapping[str, object] | None, what: str) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping of request fields")
    body: dict[str, object] = {}
    for name, item in value.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{what} contains an empty field name")
        if name in _RESERVED_BODY_FIELDS:
            raise ValueError(f"{what} may not set the request field {name!r}")
        body[name] = item
    return body


class OpenAICompatibleProvider:
    """One SSE-streaming Chat Completions request per model turn."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        *,
        api_key: str = "",
        timeout: int = get_limit("llm.socket_seconds"),
        stream_output: TextIO | None = None,
        context_window: int = get_limit("llm.context_tokens"),
        headers: Mapping[str, str] | None = None,
        extra_body: Mapping[str, object] | None = None,
        providers: Sequence[str] | str = (),
        drain_wait: int = get_limit("llm.drain_seconds"),
    ):
        parsed = urlparse.urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("the LLM endpoint must be an HTTP(S) URL")
        if not model:
            raise ValueError("an LLM model name is required")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
            raise ValueError("the LLM timeout must be a non-negative integer")
        if (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or context_window < 0
        ):
            raise ValueError("the LLM context window must be a non-negative integer")
        if (
            isinstance(drain_wait, bool)
            or not isinstance(drain_wait, int)
            or drain_wait < 0
        ):
            raise ValueError("the LLM drain wait must be a non-negative integer")
        base = endpoint.rstrip("/")
        self.endpoint = (
            base if base.endswith("/chat/completions") else base + "/chat/completions"
        )
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.drain_wait = drain_wait
        self.read_timeout = _read_timeout(timeout, drain_wait)
        self.stream_output = stream_output
        self.context_window = context_window
        self.headers = _header_mapping(headers, "the LLM request headers")
        self.extra_body = _body_mapping(extra_body, "the LLM request body fields")
        self.is_openrouter = _is_openrouter(self.endpoint)
        self.providers = _provider_order(providers, "the LLM provider routing")
        if self.providers:
            if not self.is_openrouter:
                raise ValueError(
                    "provider routing is an OpenRouter request field; the "
                    f"endpoint {self.endpoint} serves the model itself"
                )
            if "provider" in self.extra_body:
                raise ValueError(
                    "the LLM provider routing is set twice: once as a provider "
                    "list and once as a 'provider' request body field"
                )
            # Pinned means pinned.  A silent fall-through to another upstream
            # would serve the run a different quantisation, context length and
            # tool-call dialect than the one it asked for, which is exactly the
            # variation a comparable learning run must not have.
            self.extra_body["provider"] = {
                "order": list(self.providers),
                "allow_fallbacks": False,
            }
        if self.is_openrouter and "usage" not in self.extra_body:
            # Compaction fires on the usage a turn reports.  OpenRouter leaves
            # usage out of a stream unless it is asked for it, and a stream that
            # reports none disables compaction exactly as a zero-length context
            # window does.
            self.extra_body["usage"] = {"include": True}

    def _sibling_url(self, path: str) -> str:
        """A sibling of the chat endpoint: '/models', '/models/x/endpoints'."""

        parsed = urlparse.urlparse(self.endpoint)
        suffix = "/chat/completions"
        if not parsed.path.endswith(suffix):
            return ""
        return urlparse.urlunparse(
            parsed._replace(
                path=parsed.path[: -len(suffix)] + path,
                params="",
                query="",
                fragment="",
            )
        )

    def _read_json(self, url: str) -> object:
        """One bounded GET, or nothing.  Discovery never fails a run."""

        headers = {"Accept": "application/json", **self.headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urlrequest.Request(url, headers=headers)
        try:
            with urlrequest.urlopen(
                request,
                timeout=min(self.timeout or get_limit("llm.metadata_seconds"), get_limit("llm.metadata_seconds")),
            ) as response:
                raw = response.read(_MODELS_BYTE_LIMIT + 1)
            if len(raw) > _MODELS_BYTE_LIMIT:
                return None
            return json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _pinned_provider_window(self) -> int:
        """The window of the upstream this run pinned, not of the default one.

        A model's advertised context length is the longest any provider serves.
        Pin a different one and compaction would be measured against a limit
        that provider does not offer, so the served length is read per endpoint.
        """

        base = self.model.rpartition(":")[0] or self.model
        url = self._sibling_url(f"/models/{base}/endpoints")
        if not url:
            return 0
        payload = self._read_json(url)
        if not isinstance(payload, Mapping):
            return 0
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return 0
        endpoints = data.get("endpoints")
        if not isinstance(endpoints, list):
            return 0
        for wanted in self.providers:
            key = _provider_key(wanted)
            for item in endpoints:
                if not isinstance(item, Mapping):
                    continue
                names = (
                    item.get("provider_slug"),
                    item.get("tag"),
                    item.get("provider_name"),
                    item.get("name"),
                )
                if not any(_provider_key(name) == key for name in names):
                    continue
                value = item.get("context_length")
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    self.context_window = value
                    return value
        return 0

    def discover_context_window(self) -> int:
        """Read the served model limit once from the sibling models endpoint."""

        if self.context_window:
            return self.context_window
        if self.providers and self._pinned_provider_window():
            return self.context_window
        models_url = self._sibling_url("/models")
        if not models_url:
            return 0
        payload = self._read_json(models_url)
        if not isinstance(payload, Mapping):
            return 0
        models = payload.get("data")
        if not isinstance(models, list):
            return 0
        names = [self.model]
        base, separator, _variant = self.model.rpartition(":")
        if separator and base:
            # An OpenRouter model may be addressed through a routing variant --
            # ':free', ':nitro', ':online' -- that the model list does not carry
            # as an id of its own.  The window belongs to the base model.
            names.append(base)
        for name in names:
            matching = [
                item
                for item in models
                if isinstance(item, Mapping) and item.get("id") == name
            ]
            for item in matching:
                meta = item.get("meta")
                served = item.get("top_provider")
                candidates = (
                    item.get("max_model_len"),
                    # What the serving provider actually offers, which can be
                    # shorter than what the model supports.
                    served.get("context_length") if isinstance(served, Mapping) else None,
                    item.get("context_length"),
                    meta.get("n_ctx") if isinstance(meta, Mapping) else None,
                )
                for value in candidates:
                    if (
                        isinstance(value, int)
                        and not isinstance(value, bool)
                        and value > 0
                    ):
                        self.context_window = value
                        return value
        return 0

    def complete(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[Mapping[str, object]],
        *,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """One completion, waiting out a refusal that arrived before any output.

        A local run has a router in front of the fleet and the router absorbs a
        transient refusal for it: a generation with no backend to run it waits
        instead of being refused, and an attempt that died before any output
        reached the client is replayed.  A worker there needs no retry of its
        own.  Addressing a hosted endpoint removes that absorber and nothing
        replaced it -- on 2026-08-22 six upstream 429s each ended a session
        outright, five of them inside three minutes, so eight workers lost the
        accumulated context that is the expensive part of a run to a condition
        that cleared in seconds.

        This is the router's rule applied where the router is not, and it keeps
        the router's boundary: only a refusal carrying a transient status is
        waited out, and such a refusal is raised before the response body opens,
        so nothing has been forwarded yet.  A break that arrives mid-stream has
        no retryable status and is committed, because replaying it would
        duplicate output the caller already saw.
        """
        deadline = (
            time.monotonic() + self.drain_wait if self.drain_wait else time.monotonic()
        )
        pause = get_limit("llm.retry_initial_seconds")
        silence_left = _SILENT_RETRIES
        # Whether THIS payload has already drawn silence in this call.  Every
        # give-up below is annotated with it, because the caller's decision --
        # shrink the request or end the round -- depends on the episode and not
        # on which reply happened to be last.
        saw_silence = False
        # The one phase a monitor cannot see any other way: a worker asleep on
        # the endpoint burns no CPU anywhere, which is also what dead looks
        # like.  Journalled here rather than at the call sites so compaction's
        # summary requests are covered too.
        phase.note("endpoint", messages=len(messages))
        while True:
            try:
                return self._complete_once(messages, tools, max_tokens=max_tokens)
            except LLMError as error:
                transient = error.status in _TRANSIENT_STATUS or (
                    _upstream_provider_error(error)
                )
                if error.silent:
                    saw_silence = True
                if not (transient or error.silent):
                    raise episode_error(error, saw_silence=saw_silence)
                if error.silent:
                    # A dead socket has already spent `read_timeout` seconds,
                    # which on its own exhausts the refusal budget -- charging
                    # it there would make the first silence the last one and
                    # end the round, which is precisely the outcome that sends
                    # a restarted worker back through a cold prefill the loaded
                    # endpoint sheds again.  Re-dialling in process keeps the
                    # warm session, so silence gets its own small count and a
                    # fresh window.
                    if silence_left <= 0:
                        raise episode_error(error, saw_silence=True)
                    silence_left -= 1
                    deadline = time.monotonic() + self.drain_wait
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # THE PATH THE 502 TOOK on 2026-09-04: silence, two
                    # re-dials, then a transient status retried until the drain
                    # window closed.  Unannotated, this raise ended the round.
                    raise episode_error(error, saw_silence=saw_silence)
                asked = _retry_after(error)
                wait = min(
                    _spread(pause, at_least=asked) if asked else _spread(pause),
                    remaining,
                )
                if self.stream_output is not None:
                    what = (
                        f"refused with HTTP {error.status}"
                        if error.status
                        else f"sent nothing for {self.read_timeout}s"
                    )
                    self.stream_output.write(
                        f"\nrlcrafter: endpoint {what}; "
                        f"waiting {wait:.1f}s and retrying "
                        f"({remaining:.0f}s of drain wait left)\n"
                    )
                    self.stream_output.flush()
                phase.note(
                    "endpoint",
                    status=error.status or "silent",
                    retry_in_s=round(wait, 1),
                    drain_left_s=round(remaining),
                )
                time.sleep(wait)
                pause = min(pause * 2, get_limit("llm.retry_max_seconds"))

    def _complete_once(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[Mapping[str, object]],
        *,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        if (
            max_tokens is not None
            and (
                isinstance(max_tokens, bool)
                or not isinstance(max_tokens, int)
                or max_tokens < 1
            )
        ):
            raise ValueError("max_tokens must be a positive integer")
        body: dict[str, object] = {
            "model": self.model,
            "messages": list(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if tools:
            body["tools"] = list(tools)
            body["tool_choice"] = "auto"
        body.update(self.extra_body)
        headers = {**self.headers, "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urlrequest.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
        )
        started = time.monotonic()
        content: list[str] = []
        reasoning: list[str] = []
        streamed_calls: dict[int, dict[str, str]] = {}
        usage: Mapping[str, object] | None = None
        finish_reason = ""
        received = False
        wrote = False
        ended_with_newline = False
        # Streaming liveness, for a reader OUTSIDE the process.  The socket
        # clock already tells this process the difference between a slow
        # generation and a dead one (`_read_timeout`), but nothing told a
        # monitor: `phase.note("endpoint")` is written once when the request
        # opens, so a worker 46 minutes into a real generation and a worker
        # asleep on a lost response were the same two lines on disk
        # (2026-09-01, ojoint worker_04 -- alerted on, investigated, healthy).
        # One note every `_STREAM_HEARTBEAT_S` while bytes are arriving makes
        # them different, and the interval keeps this off the per-token path:
        # phase.log is an append on a shared NFS mount, not a counter.
        events = 0
        next_beat = time.monotonic() + _STREAM_HEARTBEAT_S

        def append_text(parts: list[str], fragment: object) -> None:
            nonlocal wrote, ended_with_newline
            if fragment is None:
                return
            if not isinstance(fragment, str):
                raise LLMError("LLM streamed a non-string text delta")
            parts.append(fragment)
            if fragment and self.stream_output is not None:
                self.stream_output.write(fragment)
                self.stream_output.flush()
                wrote = True
                ended_with_newline = fragment.endswith("\n")

        try:
            with urlrequest.urlopen(request, timeout=self.read_timeout) as response:
                try:
                    for raw_line in response:
                        if not isinstance(raw_line, bytes):
                            raise LLMError("LLM stream yielded a non-byte line")
                        line = raw_line.decode("utf-8").strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            # SSE permits event, id, and retry fields.  Chat
                            # completion payloads live only in data fields.
                            continue
                        payload = line[5:].lstrip()
                        if payload == "[DONE]":
                            break
                        value = json.loads(payload)
                        if not isinstance(value, Mapping):
                            raise LLMError("LLM streamed a non-object event")
                        if value.get("error") is not None:
                            # The router forwards an upstream abort inside the
                            # stream as an error event carrying the HTTP code
                            # it would otherwise have answered with.  Raised
                            # with no status it was never transient, so the
                            # retry loop above never saw it and the round
                            # ended: 2026-09-25 00:37, learn_run humaneval
                            # worker_07, `{"code": 502, "message": "Upstream
                            # error from Relace: The model stopped before
                            # completing the response."}` 25 minutes into one
                            # generation, the ast owner's round, chat and list
                            # gone.  Nothing of a cut stream is kept, so the
                            # re-send is the same request the status path
                            # re-sends.
                            code = value["error"].get("code") if isinstance(value["error"], Mapping) else None
                            raise LLMError(
                                "LLM stream returned an error: "
                                + json.dumps(value["error"], sort_keys=True),
                                status=code if isinstance(code, int) and not isinstance(code, bool) else None,
                            )
                        received = True
                        events += 1
                        now = time.monotonic()
                        if now >= next_beat:
                            phase.note(
                                "generating",
                                events=events,
                                chars=sum(len(part) for part in content)
                                + sum(len(part) for part in reasoning),
                            )
                            next_beat = now + _STREAM_HEARTBEAT_S
                        raw_usage = value.get("usage")
                        if isinstance(raw_usage, Mapping):
                            usage = raw_usage
                        choices = value.get("choices")
                        if not choices:
                            continue
                        if not isinstance(choices, (list, tuple)):
                            raise LLMError("LLM streamed a non-list choices value")
                        choice = choices[0]
                        if not isinstance(choice, Mapping):
                            raise LLMError("LLM streamed a non-object choice")
                        reason = choice.get("finish_reason")
                        if isinstance(reason, str) and reason:
                            finish_reason = reason
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, Mapping):
                            raise LLMError("LLM streamed a non-object delta")
                        append_text(content, delta.get("content"))
                        append_text(
                            reasoning,
                            delta.get("reasoning_content", delta.get("reasoning")),
                        )
                        raw_calls = delta.get("tool_calls") or ()
                        if not isinstance(raw_calls, (list, tuple)):
                            raise LLMError(
                                "LLM streamed a non-list tool_calls value"
                            )
                        for fallback_index, raw_call in enumerate(raw_calls):
                            if not isinstance(raw_call, Mapping):
                                raise LLMError(
                                    "LLM streamed a non-object tool call"
                                )
                            index = raw_call.get("index", fallback_index)
                            if (
                                isinstance(index, bool)
                                or not isinstance(index, int)
                                or index < 0
                            ):
                                raise LLMError(
                                    "LLM streamed an invalid tool call index"
                                )
                            held = streamed_calls.setdefault(
                                index,
                                {"id": "", "name": "", "arguments": ""},
                            )
                            identifier = raw_call.get("id")
                            if identifier is not None and not held["id"]:
                                held["id"] = str(identifier)
                            function = raw_call.get("function") or {}
                            if not isinstance(function, Mapping):
                                raise LLMError(
                                    "LLM streamed a non-object tool function"
                                )
                            name = function.get("name")
                            arguments = function.get("arguments")
                            if name is not None:
                                if not isinstance(name, str):
                                    raise LLMError(
                                        "LLM streamed a non-string tool name"
                                    )
                                held["name"] += name
                            if arguments is not None:
                                if not isinstance(arguments, str):
                                    raise LLMError(
                                        "LLM streamed non-string tool arguments"
                                    )
                                held["arguments"] += arguments
                finally:
                    if wrote and not ended_with_newline and self.stream_output is not None:
                        self.stream_output.write("\n")
                        self.stream_output.flush()
        except urlerror.HTTPError as error:
            payload = error.read(4_000).decode("utf-8", errors="replace")
            raise LLMError(
                f"LLM request failed with HTTP {error.code}: {payload}",
                status=error.code,
                body=payload,
                headers=error.headers,
            ) from error
        except LLMError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            # A socket that went quiet before any output is retryable for the
            # same reason a transient status is: nothing has been forwarded, so
            # re-dialling duplicates nothing.  Once a real token has reached the
            # caller the stream is committed and a break stays fatal.
            raise LLMError(
                f"LLM request failed: {type(error).__name__}: {error}",
                silent=_is_timeout(error) and not (received or wrote),
            ) from error
        if not received:
            raise LLMError("LLM stream ended without a completion event")
        message: dict[str, object] = {
            "content": "".join(content),
            "reasoning_content": "".join(reasoning),
            "tool_calls": [
                {
                    "id": held["id"] or f"call-{index}",
                    "function": {
                        "name": held["name"],
                        "arguments": held["arguments"] or "{}",
                    },
                }
                for index, held in sorted(streamed_calls.items())
            ],
        }
        return LLMResponse(
            content=str(message["content"]),
            tool_calls=_tool_calls(message),
            usage=usage,
            elapsed_s=time.monotonic() - started,
            reasoning=str(message["reasoning_content"]),
            finish_reason=finish_reason,
        )
