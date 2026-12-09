"""Experiment policy: the state boundary names the one pipeline contract, never rules.

Since DESIGN 20.132 (2026-11-02) there is one pipeline, ``function_context``: demand function
inputs, each label its own input, with demand access to its complete stripped binary and learned stages in
compute, resolve, emit and reconstruct (contracts/resolve.yaml), one Rust text level, the FunctionPlan
boundary, scoped item placements and the reconstruction steps over complete Rust (DESIGN 20.224).
Since DESIGN 20.147 only cumulative batches of functions at O0-O3 are admitted;
serial function, binary, program and cohort learning are deprecated.
"""
from __future__ import annotations
import json
from pathlib import Path

SCHEMA = 'rlcrafter.rulebase-policy.v1'
PIPELINE = 'function_context'
RUST_PROTOCOL = 'rlcrafter.optimization.rust.v1'
PRIORITIES = ('emission', 'readability', 'compilation', 'behavior')
IDENTITY = 'function_context.v1:function-plan.v1:rust-items.v1:rust.v1'


def identity():
    return IDENTITY


def activate(state):
    """Only a bound training state supplies this policy; an archived state is refused."""
    if (Path(state) / 'ARCHIVED.json').exists():
        raise ValueError('archived rulebase cannot be activated for learning')
    path = Path(state) / 'RULEBASE.json'
    if not path.exists():
        return
    if path.is_symlink():
        raise ValueError('rulebase policy must belong to this training state')
    policy = json.loads(path.read_text())
    if (policy.get('schema') != SCHEMA or policy.get('pipeline') != PIPELINE
            or policy.get('optimization_protocol') != RUST_PROTOCOL
            or tuple(policy.get('priorities', ())) != PRIORITIES
            or policy.get('function_plan_protocol') != 'rlcrafter.function-plan.v1'
            or policy.get('input_protocol') != 'rlcrafter.function-input.v1'
            or policy.get('output_protocol') != 'rlcrafter.rust-items.v1'
            or policy.get('presentation') != 'batch'
            or policy.get('optimization_levels') != ['o0', 'o1', 'o2', 'o3']):
        raise ValueError('invalid rulebase policy: the one pipeline is function_context with demand function '
                         'inputs, scoped Rust items and cumulative O0-O3 batch presentation; '
                         'older learning styles are deprecated')


def guidance():
    return CONTEXT_GUIDANCE


def empty_implementation(program):
    from ..steps import declared_documents
    return not (program.rules or program.facts or program.functions or program.readers
                or any(document.get('implementation') for document in declared_documents(program.sources).values()))


CONTEXT_GUIDANCE = """Continue the published pipeline shown in your overview, including any inherited learned work.
An empty pipeline emits nothing.
A batch episode presents several labels, each one function at one optimization level and its
own input. load_input(function_addr, function_endaddr, function) identifies one label's complete
prepared body; addresses are ELF virtual addresses and the end is exclusive.
The complete stripped binary is available on demand: byte reads, instruction decoding,
sections, dynamic symbols, relocations and unwind bytes. Other function bodies are evidence,
not additional judged targets. Source and unstripped references are training supervision only;
published implementations receive only stripped evidence and their declared inputs.
read_binary inspects context. edit_reader publishes independent loaders without a stage:
they select context and emit declared input relations before stage execution. Datalog and
imperative compute/resolve stages declare the relations they consume; load_input shows their
rows and schemas. Only the reader owns its input relations; no stage may derive or publish them.
Design every recovery and rendering algorithm. Write any stage, including a reconstruction
step, in Datalog or Python. No necessity justification or prescribed IR ladder is required.
Declare typed inputs/outputs and dependencies. Every relation step declares compute, resolve, emit or reconstruct
(contracts/resolve.yaml). Compute reads target facts, selected reader facts and the library;
resolve reads those and compute's outputs and ends with one statement, type and name per
node; emit reads resolve and emit outputs and owns the text rows: machine-level Rust with
every target instruction accounted for. Reconstruct turns that Rust into source-level Rust:
its stages are analyses that read the input facts and every compute, resolve and emit
output, and add_reconstruction_step declares the steps that rewrite the complete Rust, in
one chain (contracts/reconstruction.md). Imperative v2 stages may
also query the binary at runtime in every phase. The relation pass and binary-context
contracts describe reads.
Keep the bare rlcrafter.function-plan.v1 graph and explicit instruction origins. Context
evidence never expands target coverage. Every final Rust statement needs its own ID, exact
UTF-8 span and explicit lineage, including helper bodies and after reconstruction.
Emit complete Rust through rust_emit_* and declare exact rust_emit_item placements for the
target and any enclosing-impl, module or crate support. The oracle splices these exact bytes
into the selected function's original source context, compiles at the label's optimization
level and runs its mapped tests.
The signature and body are your predictions; the judge does not repair them. Source spelling
of an attribute may remain unknown even when the binary supports its effect.
Each reconstruction step receives the complete selected output and must return its
statement lineage and item placement map. Unknown recovery remains visible after rewriting.
Each publication measures one function of the batch at every level. Explicit regression checks
measure every label sequentially at one revision. Pipeline code and notes persist across batches and runs.
Report emission, target coverage, unknowns, each readability metric, compilation, behavior and
cost separately. Priorities remain emission, readability, compilation, then behavior.
"""
