"""The bound binary available to imperative relation passes during one execution.

Reader clauses load selected Datalog input facts before the pipeline starts.
This context supplies the separate synchronous interface for imperative v2 passes.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

_CONTEXT = ContextVar('function_binary_context', default=None)


class Context:
    def __init__(self, module):
        self.descriptor = dict(path=module.binary_path, entry=module.function_entry,
                               binary_id=getattr(module, 'elf_sha256', '') or module.source_digest,
                               ranges=module.code_ranges)


def current():
    return _CONTEXT.get()


@contextmanager
def scope(module):
    context = Context(module) if getattr(module, 'binary_path', '') else None
    token = _CONTEXT.set(context)
    try:
        yield context
    finally:
        _CONTEXT.reset(token)
