"""What a loaded input carries: the reader's context, its result and its errors."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, TYPE_CHECKING

if TYPE_CHECKING:
    from ..engine import Program
    from ..engine.incremental import BackendFactory
    from .facts import AssemblyModule


def _default_backend():
    from ..engine.evaluator import Evaluator

    return Evaluator


class FrontendError(Exception):
    """A runtime frontend could not produce validated source facts."""


@dataclass(frozen=True)
class FrontendContext:
    """Shared runtime inputs; individual frontends consume only what they need."""

    program: "Program"
    work_directory: Path | None = None
    options: Mapping[str, object] = field(default_factory=dict)
    backend: "BackendFactory" = field(default_factory=_default_backend)


@dataclass(frozen=True)
class FrontendArtifact:
    name: str
    path: Path


@dataclass(frozen=True)
class FrontendResult:
    # Historical field name: the loaded module.
    llvm: "AssemblyModule"
    artifacts: tuple[FrontendArtifact, ...] = ()
    messages: tuple[str, ...] = ()


__all__ = [
    "FrontendArtifact",
    "FrontendContext",
    "FrontendError",
    "FrontendResult",
]
