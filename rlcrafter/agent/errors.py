"""What the boundary reports: the provider error and the issue payload."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
from ..engine import EngineError


class LLMError(EngineError):
    """A provider response or model-driven repair could not be completed."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str = "",
        headers: Mapping[str, str] | None = None,
        silent: bool = False,
        after_silence: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.body = body
        # The socket went quiet before a single byte of the answer arrived.
        # There is no status to carry, and it is retryable for exactly the
        # reason a transient status is: nothing was forwarded.
        self.silent = silent
        # THIS ERROR ENDS AN EPISODE THAT BEGAN WITH SILENCE: the same payload
        # already drew nothing at least once, and what finally came back was a
        # status instead.  It is a separate fact from `silent` because it is a
        # separate claim -- the endpoint DID answer this time -- and collapsing
        # the two would leave "answered nothing" naming a reply that exists.
        # What the two share is the only thing the caller acts on: this request
        # cannot be sent as it stands.  Measured 2026-09-04 on mbpp/worker_02
        # and worker_03, whose ~3.5 MB sessions drew silence, spent the two
        # silence re-dials, then took HTTP 502 until the drain window closed;
        # the 502 carried no silence, so the round ended and the next one
        # restored the session and sent the same payload again -- 15,316s and
        # 15,854s of round for zero staged operations.
        self.after_silence = after_silence
        # Kept so a refusal can name its own wait; an endpoint that sends
        # Retry-After knows better than our backoff schedule does.
        self.headers = headers


def context_rejected(error: LLMError) -> bool:
    """A request-size refusal, including one nested in a router error."""
    body = error.body.lower()
    return error.status == 400 and (
        "exceed_context_size" in body
        or "exceeds the available context size" in body
        or "maximum context length" in body
    )


@dataclass(frozen=True)
class LLMIssue:
    producer: str
    kind: str
    message: str
    fact_ids: tuple[str, ...] = ()
    # Which function's program this issue came out of, once a draw is one
    # program per function (rlcrafter/pipeline/perfunction.py).  On the issue itself rather
    # than the surrounding report because issues travel alone -- the trigger
    # carries them at the top of a round with no check result attached -- and
    # an unattributed issue there has 130 possible subjects.  None on every
    # pre-split path and on issues that are about the whole draw.
    function: str | None = None
    function_id: int | None = None

    def snapshot(self) -> dict[str, object]:
        result: dict[str, object] = {
            "producer": self.producer,
            "kind": self.kind,
            "message": self.message,
        }
        if self.function is not None:
            result["function"] = self.function
        if self.function_id is not None:
            result["function_id"] = self.function_id
        if self.fact_ids:
            result["fact_ids"] = list(self.fact_ids)
        return result

    @classmethod
    def load(cls, snapshot: Mapping[str, object]) -> "LLMIssue":
        """The issue a ``snapshot`` was taken of (a stored measurement served again)."""

        function_id = snapshot.get("function_id")
        return cls(
            str(snapshot["producer"]), str(snapshot["kind"]), str(snapshot["message"]),
            tuple(str(item) for item in snapshot.get("fact_ids") or ()),
            None if snapshot.get("function") is None else str(snapshot["function"]),
            function_id if type(function_id) is int else None,
        )
