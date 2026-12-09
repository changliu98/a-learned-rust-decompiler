"""The model's tool surface, one class per concern over one shared state.

``LLMTools`` is still one object -- a worker's round -- because the tools
genuinely share state: an evaluation must be visible to ``read_rust``, a write must preserve
its revision, and dispatch must reach every handler.  What the
split buys is that each concern lives in one file, and the state they all
touch is declared once, in ``state.WorkerState``, instead of being scattered
through a ten-thousand-line module.
"""

from __future__ import annotations

from .claims import ClaimTools
from .binary import BinaryTools
from .dispatch import ToolDispatch
from .evaluation import EvaluationTools
from .examples import ExampleTools
from .facts import FactTools
from .feedback import FeedbackTools
from .notice import PeerNoticeTools
from .rules import RuleReadingTools
from .staging import StagingTools
from .state import WorkerState
# ---- M9: the compiler probe (DESIGN.md 10.5) ----
from .probe import ProbeTools
# ---- end M9 ----
# ---- M8: read_source (DESIGN.md 10.4) ----
from .source import SourceTools
from .clean import CleanStartTools
from .handoff import HandoffTools
from .notes import NoteTools  # M15
from .compiler import CompilerTools  # M15
from .toolchain import ToolchainTools  # M16
from .research import ResearchTools
from .team import TeamTools
from .workspace import WorkspaceTools
# ---- end M8 ----


class LLMTools(
    WorkerState,
    BinaryTools,
    CleanStartTools,
    PeerNoticeTools,
    FactTools,
    FeedbackTools,
    RuleReadingTools,
    StagingTools,
    ClaimTools,
    EvaluationTools,
    ExampleTools,
    ProbeTools,  # M9
    SourceTools,  # M8
    NoteTools,  # M15
    HandoffTools,
    CompilerTools,  # M15
    ToolchainTools,  # M16
    ResearchTools,
    TeamTools,
    WorkspaceTools,
    ToolDispatch,
):
    """The model's operations over one input and the one shared rule base.

    Deliberately uncounted: the docstring said "Five" while ``call`` dispatched
    eleven, and a number here is one more copy of the tool list to go stale.
    ``TOOL_NAMES`` is derived from ``TOOL_SCHEMAS`` and is the only count.
    """


__all__ = [
    "ClaimTools",
    "CompilerTools",
    "NoteTools",
    "EvaluationTools",
    "ExampleTools",
    "FactTools",
    "FeedbackTools",
    "HandoffTools",
    "LLMTools",
    "PeerNoticeTools",
    "ProbeTools",
    "RuleReadingTools",
    "SourceTools",
    "StagingTools",
    "ToolchainTools",
    "TeamTools",
    "ToolDispatch",
    "WorkerState",
]
