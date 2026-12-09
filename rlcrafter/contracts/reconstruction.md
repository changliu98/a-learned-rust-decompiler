# Reconstruction

Reconstruct is the phase after emit (DESIGN 20.224; [resolve.yaml](resolve.yaml)).
Emit writes machine-level Rust: it states what the target instructions do, every
one of them bound to a statement or to an explicit hole. Reconstruction turns
that Rust into source-level Rust. It recovers what compilation erased: the
source signature, named types and field places, references, ownership and
initialization, structured control flow and library idiom. Unlike a rewrite that
only simplifies, it may add what the text alone does not hold, taken from the
declared interface and the analyses. These are the learner's transformations;
the framework supplies none, and the phase starts empty.

The phase holds two kinds of stage.

- **Analyses** are ordinary relation stages, `add_step(phase="reconstruct", ...)`,
  in Datalog or Python. They read the evidence, every compute, resolve and emit
  output (the text rows, statement spans, item placements and plan included) and
  other reconstruct analyses, and derive relations. They see the emitted Rust,
  never a step's output, and own no text relation.
- **Reconstruction steps** in Datalog or Python rewrite the emitted Rust completely. The placement is
  **emitted Rust → steps → oracle** (DESIGN 20.47, 20.132). A step sees the
  complete Rust in hand, including its callable wrapper and every helper it
  contains, with the FunctionPlan evidence, the item placements and every
  relation it declares beside it. It can reconstruct types and expressions
  together, eliminate physical helpers, recover structured control flow and
  express Rust idioms.

Until DESIGN 20.224 the one step was called the optimization pass. Its protocol
ids, the `optimize` entry point, the `optimization_note` schema, the
`optimization_receipt` fact, the `optimization.*` limits and the
`*_optimization_input*` tools keep that word; published steps name them.

## Protocols `rlcrafter.optimization.rust.v1` and v2

`add_reconstruction_step(name, guideline, implementation)` records the
declaration in `interfaces/<name>.yaml` through the append-only rule log, with
`pass: reconstruction` as its discriminator in place of a phase; the step is in
the reconstruct phase. A document published as `pass: optimization` reads as the
same thing and is never rewritten. `edit_step(name, implementation=...)`
replaces the implementation; `delete_step(name)` removes the step. These use the
same atomic edit transaction and publication feedback as every other interface
change. The implementation declares `protocol`, `language` (`datalog` or
`python`), `source`, and `inputs` and `outputs` maps from table names to
schema names. Those maps also supply the interface's input and output lists.

Datalog source consists of ordinary clauses over the declared input tables.
Derive the named output tables and use local intermediate relations as needed.
Each invocation starts with the step's snapshot. Input relations are immutable.
An output with no derived rows is empty. The engine validates the resulting
Rust, spans, item placements and lineage for either language.

Python v1 calls `optimize(snapshot)`. Python v2 calls
`optimize(snapshot, rust_syntax)`. The callable second argument is the
shared [Rust syntax service](rust_syntax.md): whole-file and expression ASTs,
native lexical tokens, exact spans and optional metadata rows from the caller's
explicit links/placements/lineage. Both protocol versions accept Datalog with
the same table bindings.

| Schema | Columns | Use |
| --- | --- | --- |
| `rust_source` | `function, symbol, text` | Required input and output; the one complete unit of the target |
| `rust_emit_span` | `function, node, start, end` | Required input (the validated statement map of the text in hand) and output (every statement of the returned text with its exact UTF-8 byte span) |
| `rust_emit_origin` | `function, node, source_node` | Required output: each returned statement's lineage to this step's input statement IDs; many-to-many. Optional input: the table an earlier step returned |
| `rust_emit_item` | `function, item, scope, start, end` | Required input and output: the complete item placements, an unchanged rewrite included |
| `optimization_note` | `function, phase, message` | Optional output; explanations or remaining blockers, not proofs |
| `function_plan*` tables | The columns in [function_plan.yaml](function_plan.yaml) | Optional read-only input; the complete declared plan evidence |
| `relation` | The relation's own columns | Optional read-only input, any number: a relation of the program under its own name |

Outputs have distinct learner-chosen names. The source and note tables are
private to reconstruction. A step reads its declared inputs and produces its
own outputs. Relation stages cannot read a reconstruction step's tables.
Declaration validation requires `rust_source`, `rust_emit_item` and
`rust_emit_span` inputs and outputs, plus `rust_emit_origin` output. A missing
binding is refused when the interface is published, before execution.
Each step receives all the rows of its declared inputs and supplies all
declared output tables, including empty ones. There are no source, row or text
ceilings.

## Several steps: one chain

Any number of steps is admitted. Their order is their declared inputs', as for
every stage:

- The first step reads the emitted Rust under the canonical names:
  `rust_source: rust_source`, `rust_emit_span: rust_emit_span`,
  `rust_emit_item: rust_emit_item`.
- A later step names, under the same three schemas, the tables the step before
  it returns. If step `places` returns `placed_rust`, `placed_spans` and
  `placed_items`, the next declares `placed_rust: rust_source`,
  `placed_spans: rust_emit_span` and `placed_items: rust_emit_item`, and reads
  them from its snapshot under those names.
- The three come from one place. The steps form one chain from the emitted Rust:
  two steps reading the same Rust, or steps reading one another in a cycle, are
  refused by name.
- The last step's Rust, spans and items are the final artifact the oracle
  judges. Coverage follows the chain: each step's lineage is composed with the
  ones before it.

The FunctionPlan tables are the emission's and keep their canonical names in
every step. `function_plan_emit` and the plan's origins name statement IDs of
the emitted Rust. A later step that needs them declares the `rust_emit_origin`
tables the steps before it returned (for example `placed_origins:
rust_emit_origin`) and follows them back: each maps a returned statement ID to
the IDs of that step's own input. The rows are exactly what that step returned.

## Relation inputs

A step may declare any relation of the program as an input with the schema word
`relation`: an input fact relation (the reader's, the declared interface's, a
loader's), or the declared output of a compute, resolve, emit or reconstruct
stage. Its rows arrive as that relation's own tuples under its own name. A
relation a contract publishes after the fixed point is refused as it is for a
relation stage. The declared evidence needs no detour through the plan.

## What one invocation covers

One invocation of a step covers the complete Rust unit of the one input
function, wrapper and helpers included, before that function's oracle. A
refused or absent emission stays refused or absent. The returned unit must be
complete for the target's oracle context.

The output must retain exactly the input's function identities and callable
symbol strings. Each source is a nonempty string; missing or extra targets,
duplicate rows or functions, malformed tables and notes about unknown targets
are refused. **There is no requirement to preserve internal types, helpers,
the text's signature or the emitted shape.** The same callable identity binds
the result to its oracle context; the compiler and the tests judge the
rewritten program and its calling interface. The protocol does not prove
equivalence, establish borrow or drop semantics, or certify that a symbol
string appears in the returned code. It parses the returned Rust to validate
statement identities, exact spans and item placements; a syntax error that
prevents this check is a protocol refusal, and type errors remain compiler
feedback.

## Statement spans, lineage and items

Every nested statement, helper-body statement, local item and tail expression
of the returned text needs one unique ID and its exact source span. All spans
must match the returned text; a whole-function span cannot stand in for
statements. IDs are sidecar data: they add no comments and alter no
readability measurement. The renderer and the steps supply the IDs and
offsets, optionally using the shared syntax helper's source-local handles and
row construction. No provenance is inferred. The syntax parser treats macro invocations
as opaque statements.

Each `rust_emit_origin` row links one returned statement ID to one ID of this
invocation's input map. A folded statement can have several origins; several
output statements can share one input origin. Instruction origins are united
and counted once. Missing or dropped lineage loses coverage; even an unchanged
ID and text needs an explicit link to keep its credit. A statement introduced
as scaffolding may have no lineage and earns no instruction credit. Foreign,
duplicate, dangling and stale-span mappings are refused. Original unknowns
remain visible: a step inherits lineage and does not bind an instruction that
emission left as a hole. Coverage follows the surviving final statements; valid
provenance does not prove that their code implements the instructions.

`rust_emit_item` gives every target, helper and inner crate attribute of the
returned text an explicit scope and exact UTF-8 item span
([rust_items.yaml](rust_items.yaml)). The oracle splices the final mapped
output into the original source context before compiling at the input label's
optimization level (O0–O3 in the current learning inventory).

The last step's returned text becomes the final Rust for correctness and
readability. An incorrect or type-incorrect returned program with a valid
identity contract remains visible as that failure; it is never replaced by the
input. `optimization.fail_open` (on by default, `limits.py`) skips an execution
or protocol failure of a step with an explicit `skipped_after_failure` receipt
and warning, keeping the already validated text it was given and its maps, which
the next step then reads; it never invents mappings or applies a rejected text.
With it off, those failures refuse the program.

## What feedback shows

A check and a publication feedback give our Rust reading (the line count and
the counts of the six Rust properties) of the Rust that entered reconstruction
beside the final text's, and, with two or more steps, of the Rust each step
returned. The instruction coverage table has one row per applied step.

## Execution and evidence

The steps run on every evaluation that emits. A Datalog step runs its own
FlowLog fixed point after emission in the toolchain image. It reads the declared
snapshot and publishes the declared output tables through the step validator.
Python runs in an isolated process inside the Docker toolchain boundary.
Landlock and the communication
syscall filter restrict files and IPC, image-baked files included. Only the
runner and the trusted isolator source are mounted. There is no host or
unisolated fallback and no image build.

Python inputs arrive on stdin. The environment is clean, the hash seed is 0, and
Python runs with `-P -s`. A capability lint admits pure helper modules; the
lint is neither the security boundary nor a proof of determinism. Resources
are `optimization.seconds` and `optimization.memory_mib` in `limits.py`, set
by the `function_learning` profile in `limits.yaml`, with the enclosing
evaluation deadline; they bound each step's invocation, and profile limits are
never duplicated in environment overrides. Every declared row crosses the
boundary; time or memory exhaustion is an execution failure, never permission to
trim a snapshot. One execution runs per invocation (since 2026-10-31, Chang: no
integrity checks unless necessary); its validated tables are what lands.

On success `optimization_receipt(input_sha256, implementation_sha256,
output_sha256)` is the reserved control fact, one per step. Its provenance binds
every input row that is a fact of the program, the declared schemas, the source
hash, the revision, the image identity, the toolchain receipt, any Python flags,
the limits and the placement; every rewritten line cites it with the original
emission and evidence as parents. The Rust, spans, items and lineage a later
step reads are the answer of the step before it, not facts of the program:
`input_sha256` covers them, and the parents hold what the lines of that Rust
cite (the receipt of the step that wrote them).
The receipt records the identities, revision, image, limits and timings, and
per unit whether it changed, before/after source hashes, line counts, the Rust
reading's counts and its notes; the counts of the text it was given are
`input_emission_counts`. `read_rules` and `read_guidance` expose the
implementation; `query_facts` and `trace_fact` expose the receipt.

The workspace saves exact native inputs and receipts, failed steps included.
Complete Rust syntax requests, replies and errors are saved once as
`syntax-queries-*.jsonl`, one query per line. The receipt's
`timing.runs[].syntax_queries` (or a failed run's `response.syntax_queries`)
names the artifact, query count and byte count using
`rlcrafter.rust-syntax-transcript.v1`. Result caches, graph provenance, oracle
requests and automatic feedback carry that reference, not the full AST/token
transcript. No diagnostic rows are truncated. Older receipts may contain the
inline array. A CLI run can save the same artifacts with
`--optimization-evidence DIR`; without a destination its evidence stays inline.
`read_optimization_inputs` lists small identity/schema/status metadata, including
imperative relation-pass inputs. It does not decode diagnostic transcripts to
filter or paginate. Legacy sorted receipts supply their metadata prefix; the
complete receipt remains available through export. `export_optimization_input` copies one
and all its referenced transcripts into a workspace directory, and
`replay_optimization_input` runs a fresh
isolated execution with the saved source or an explicitly named workspace
source under the current policy, publishing nothing; `profile=true` reports
complete Python call timings. These artifacts are diagnostic evidence, never a
cache that skips a step. Before/after counts describe a transformation, not an
improvement in correctness or generalization: compare oracle results and the
unmodified readability metrics, on the inventory and then on validation
programs, before making that claim.

A replay's transcript files belong to that replay job's artifacts and are
available through `read_job_artifact`; the original input's transcript remains
unchanged. Exported transcripts can be read with ordinary workspace tools.
