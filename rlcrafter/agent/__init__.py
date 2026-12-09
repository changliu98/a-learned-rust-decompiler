"""The small LLM boundary around editable rules and one decompiler run.

The model can inspect facts, trace their provenance, read and edit Datalog, and
commit a candidate.  A commit runs the complete decompiler and oracle once and
returns their result verbatim.  Rule syntax and pipeline validation happen while
an edit is staged; runnable candidates are stored as parent-linked commits even
when the oracle reports a difference, so the next repair is an ordinary child
commit rather than a separate acceptance protocol.

One package, layered so that a fault surfaces where it happened:

- ``provider`` talks HTTP and nothing else; ``schema`` publishes the tool
  surface and the argument guards derived from it; ``tools`` implements the
  tools over one declared worker state; ``session`` maintains the
  conversation; ``controller`` runs the round.  ``TOOL_NAMES`` in
  ``schema`` is the only tool count.
"""

from __future__ import annotations

from .controller import LLMController
from .errors import LLMError, LLMIssue
from .provider import (
    LLMProvider,
    LLMResponse,
    OpenAICompatibleProvider,
    ToolCall,
)
from .schema import TOOL_NAMES, TOOL_SCHEMAS
from .tools import LLMTools
from .trigger import LLMTrigger

__all__ = [
    "LLMController",
    "LLMError",
    "LLMIssue",
    "LLMProvider",
    "LLMResponse",
    "LLMTools",
    "LLMTrigger",
    "OpenAICompatibleProvider",
    "TOOL_NAMES",
    "TOOL_SCHEMAS",
    "ToolCall",
]
