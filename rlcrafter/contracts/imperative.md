# Relation pass protocols: rlcrafter.relations.v1, v2 and v3

Datalog and Python are equally available for stages.
Private relation schemas and computations are learned. Every stage retains the
function and instruction identities needed for the final coverage report.
Typed schemas, isolation and atomic publication still apply.
The archived rulebases retain their historical policies; none is a seed.

A compute, resolve, emit or reconstruct stage may declare `control: imperative` and `implementation`
in its logged interface. It retains its guideline, declared inputs/outputs,
routing and sole ownership of exported relations. Agents choose private
relation schemas and stage dependencies; there is no required parent IR
level. An imperative stage has no Datalog clauses or vocabulary. Datalog and
imperative stages may alternate. A fixed contract relation keeps its columns.
Input loaders are independent of these stages: edit_reader declares their
relations, and an imperative stage consumes them through its input schema.
Reader relations cannot also be stage outputs, in either execution backend.

A reconstruction step (`pass: reconstruction`) is distinct: it runs on the
complete Rust after emission and before the oracle
([reconstruction.md](reconstruction.md)); a relation pass runs inside the
pipeline, in its stage's phase ([resolve.yaml](resolve.yaml)).

The implementation has exactly `protocol`, `language`, `source`, `inputs`, and
`outputs`. Protocol is `rlcrafter.relations.v1`, `rlcrafter.relations.v2` or
`rlcrafter.relations.v3`. Language is `python`.
Each input/output maps a relation name to an ordered list of column records,
each with `name` and `type`. Types are `scalar`, `int`, `str`, `bool`, and `null`;
`scalar` admits those four lossless scalar kinds. Boolean is not integer.
For a contract relation (the function plan, the text rows), column names and order match the contract.
Auxiliary relations declare their own columns. Input and output names differ.

Python defines `transform(snapshot)`, receiving a read-only map of relation
names to immutable row tuples. It returns a dict of output names to rows: exactly
every declared output, including empty tables. Unknown tables, wrong arities
and wrong cell types are named refusals. No rows publish on failure.

Execution runs within Docker and the filesystem/IPC
isolator. Only source, declared snapshots and common runtime
dependencies are visible. Training sources, labels, evaluator state and other passes' files are unavailable.
The v2 protocol additionally admits the selected full stripped ELF through the
trusted binary service. Python defines `transform(snapshot, binary)` and calls
`binary.query(operation=..., address=..., size=..., name=...)`, `binary.read`,
or `binary.decode`. The returned raw
metadata has stable file-offset instruction IDs. See [binary_context.yaml](binary_context.yaml).
This runtime capability is available in every relation phase, including emit;
phase boundaries govern declared relation inputs.
Queries and replies are recorded in the pass receipt. Context evidence never
changes the selected target or its coverage denominator. Anonymous child-process socket pairs
are admitted; named sockets, network and cross-process
memory/signalling remain refused. Limits currently use optimization.seconds and
optimization.memory_mib; the enclosing evaluation deadline also applies.

The opt-in v3 protocol adds the shared [Rust syntax service](rust_syntax.md).
Python uses `transform(snapshot, context)`, with `context.binary` and
`context.rust_syntax(request)`. Existing v1/v2 signatures
are unchanged. The service parses exact source and optionally constructs
metadata rows from explicit caller-supplied bindings; it supplies no recovery
algorithm or instruction origins. Syntax requests/replies are in `syntax_queries`.

With an evidence destination, complete `binary_queries` and `syntax_queries`
are committed as `binary-queries-*.jsonl` and `syntax-queries-*.jsonl` before
diagnostics or provenance retain the receipt. References name the file, query
count and byte count, using `rlcrafter.binary-query-transcript.v1` and
`rlcrafter.rust-syntax-transcript.v1`. Failed decoded responses use the same
path. Each receipt has an `input_id`; `read_optimization_inputs` lists metadata,
`export_optimization_input` copies the exact job, complete receipt and query
artifacts, and `replay_optimization_input` executes its declared protocol once
without publishing. Relation replay checks typed rows and parent references;
`profile=true` remains specific to reconstruction step replay. Replay transcripts
are paged with `read_job_artifact`. Standalone CLI runs select an evidence
destination with `--optimization-evidence DIR`; otherwise evidence stays inline.
Historical inline receipts remain unchanged (DESIGN 20.194).

One execution returns canonical typed rows. Each derived row records its input
parents plus internal execution/input/output identities and an isolation receipt.
By default its parents are the complete input snapshot, explicitly marked
`whole_input_snapshot`. All protocols optionally provide
`explain_output(record)` (a dict). Each record
has `relation`, `row`, `parents`, and `message`; `parents` is an array of
`{relation, row}` references to exact typed rows of the declared input snapshot.
The output row must exist and may be explained once. Empty parent lists are
allowed for outputs the learner claims need no input rows. Invalid or duplicate
references refuse the stage before publication. Explained outputs cite precisely
those parents and are marked `learner_selected`; the message is a learner
assertion, not a trusted proof of causality or correctness. Unexplained rows
retain the whole-snapshot fallback.

`inspect_pipeline(stage=...)` runs that stage and its dependencies through the
real loaders, returning input/output facts, derivations and retained execution
diagnostics, including failed output validation. `directory` and `sequence`
select an exported candidate without publishing it. No Rust emission or oracle
runs in this inspection; a reconstruction step has its own recorded-input
tools. `trace_fact` reads the same output explanations after ordinary evaluation.
This checks declared types, not reproducibility or semantic equivalence. Structural IR inspection,
emission, compilation, tests and separate readability measurements still apply.
No transformation implementation is shipped as a learner seed.
