"""The Datalog machine: rules, knowledge, scheduled evaluation — and nothing else.

This package is the engine and its constitutive parts.  ``engine.py`` owns the
parser, the knowledge base, and pipeline assembly — each stage as its own
program, with the order its declarations imply; ``scheduler.py`` runs those
stages and lands their facts; ``incremental.py`` hands one stage to the selected
direct evaluator; and ``provenance.py`` owns stable fact and structure
identities. What a
decompiler run is — LLVM evidence, emission, the oracle —
lives outside, in rlcrafter/pipeline/decompiler.py.
"""

from .engine import (
    Atom,
    Clause,
    Engine,
    EngineError,
    FactClause,
    KnowledgeBase,
    Program,
    Rule,
    RuleSyntaxError,
    Stage,
    Value,
    Variable,
    assemble_pipeline,
    load_program,
    load_program_sources,
    stage_name,
)

__all__ = [
    "Atom",
    "Clause",
    "Engine",
    "EngineError",
    "FactClause",
    "KnowledgeBase",
    "Program",
    "Rule",
    "RuleSyntaxError",
    "Stage",
    "Value",
    "Variable",
    "assemble_pipeline",
    "load_program",
    "load_program_sources",
    "stage_name",
]
