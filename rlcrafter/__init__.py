"""The learning decompiler from stripped x86-64 ELF to Rust, with lazy public exports.

Operator-only storage and bundle commands must not import the learner, inspect a
compiler, or require a Rust toolchain merely to read checkpoint metadata, so the
names below are resolved on first use.
"""
from importlib import import_module

__version__ = "0.6.0"

_EXPORT_GROUPS = {
    '.pipeline.decompiler': ['Decompiler', 'RunResult', 'UnsupportedIR'],
    '.engine': ['Engine', 'EngineError', 'FactClause', 'KnowledgeBase', 'Program', 'Rule'],
    '.engine.provenance': ['Derivation', 'FactRef'],
    '.agent': ['LLMController', 'LLMError', 'LLMIssue', 'LLMProvider', 'LLMResponse', 'LLMTools',
               'LLMTrigger', 'OpenAICompatibleProvider', 'ToolCall'],
    '.reader.facts': ['AssemblyError', 'AssemblyFact', 'AssemblyModule'],
    '.reader.loader': ['AssemblyFrontend', 'load_asm'],
    '.reader.elf': ['ELFImage', 'NativeError'],
    '.rulebase.repository': ['RepositoryError', 'StagedRule', 'RuleRepository'],
    '.rulebase.overlay': ['RuleEdit', 'RuleOverlay', 'RuleOverlayError'],
}
_EXPORTS = {name: module for module, names in _EXPORT_GROUPS.items() for name in names}
__all__ = sorted(_EXPORTS)


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
