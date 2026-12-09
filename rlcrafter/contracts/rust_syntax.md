# Rust syntax and explicit metadata

`rust_syntax(request=...)` exposes the same pinned Rust parser that validates
emitted statements and items. It supplies locations and optional relation-row
construction. It does not render Rust, select instruction origins, infer
ancestry, expand macros or establish behavioral equivalence.

The request and reply are identical in these interfaces:

| Interface | Access |
| --- | --- |
| Native/Codex tool | `rust_syntax(request=...)` |
| Python relation protocol `rlcrafter.relations.v3` | `transform(snapshot, context)`; `context.rust_syntax(request)` and `context.binary.query(request)` |
| Python reconstruction step protocol `rlcrafter.optimization.rust.v2` | `optimize(snapshot, rust_syntax)`; call `rust_syntax(request)` |

Older protocols retain their signatures and behavior. Adopting a new protocol
is an ordinary learner-authored interface publication, not an automatic rule
migration. The service runs within existing optimization and evaluation limits.
Complete requests, replies and failures are retained in execution diagnostics.
For saved reconstruction step executions these are JSONL artifacts named by compact
receipt references; `export_optimization_input` includes the full transcripts
([step evidence](reconstruction.md#execution-and-evidence)).

## Parse

Send `{"operation": "parse", "source": complete_rust_text}`. `operation` defaults
to `parse`. The `rlcrafter.rust-syntax.v1` reply contains `source_id` (the exact
UTF-8 source identity), `source_bytes`, `parse_error`, `statements` and `items`.
Each statement has `handle`, `start`, `end`; each item also has `kind` and `name`.
Offsets are zero-based UTF-8 bytes, start inclusive and end exclusive. The
statement list includes nested statements and tail expressions. Items are
top-level items and inner crate attributes, as in the item-placement contract.
On a syntax error no metadata rows are returned; parser diagnostics are retained.
This is syntax inspection, not compilation or a behavioral verdict.

Handles such as `stmt:120:143` and `item:0:160` are local to the returned
`source_id`. Reparse changed source. Equal handles in different artifacts say
nothing about ancestry. Extract bytes with
`source.encode('utf-8')[start:end].decode('utf-8')`.

## Build rows from explicit bindings

Send `operation: "rows"`, `source` and the exact `function` identifier. The reply
adds `rows.rust_emit_span`, covering every parsed statement. By default statement
handles become the IDs; `statement_ids: [{"handle": ..., "id": ...}]` overrides
selected IDs. These IDs are mechanical names, not origin or lineage claims.

Optional bindings add these tables:

| Request field | Entry | Returned table |
| --- | --- | --- |
| `plan_links` | `{"plan_node": ..., "statement": statement_handle}` | `function_plan_emit` |
| `item_scopes` | `{"item": item_handle, "scope": ..., "id": optional_id}` | `rust_emit_item` |
| `lineage` | `{"statement": output_statement_handle, "source_node": input_statement_id}` | `rust_emit_origin` |

`item_scopes`, if supplied, must place every parsed item exactly once; omitted
item IDs default to their handles. Scopes are `target`, `impl`, `module`, `crate`
and `crate_attribute`. The caller chooses the target and every placement.
`lineage` requires `source_spans`, the current invocation's input
`rust_emit_span` rows for this function. Only IDs in those rows can be named.
No unchanged-ID or unchanged-text lineage is implicit. Many links may share
either endpoint; many instructions condensed into one statement retain their
union only through the caller's explicit origins and lineage.

The helper never creates `function_plan_origin`, guesses plan nodes or creates
the structural plan-root → text-root link. Supply that root link separately.
Unknown handles and malformed/duplicate IDs are errors. Existing native
validators still check the whole graph, exact spans, actual input ancestors and
the target symbol. Helper success alone is not a valid emission verdict.
Relation passes choose declared output names; reconstruction steps must rename returned
canonical tables to their declared, distinct output names. All Rust source
and transformation decisions remain learner-authored.

## Standard Rust AST edits

`operation: ast` accepts `source` and returns the pinned syn parser's File,
Item, Stmt, Expr, Block, Type, Pat and Attribute locations, parent handles,
category and kind. Expression nodes also expose native operator spelling and
span, method/member/path spelling or literal kind when applicable. Macro tokens
remain opaque. Handles belong only to the returned
`source_id`; they are not instruction IDs or persistent node identities.

`operation: expression` parses one expression prefix with syn, without a
synthetic function wrapper. It returns `rlcrafter.rust-expressions.v1`, the same
AST node shape, `consumed` (the expression's exclusive byte end), `source_id`,
`source_bytes` and `parse_error`. Remaining input must be a valid token stream;
the caller checks whether the consumed prefix covers its intended expression.
No primitive type, purity, ownership or evaluation claim follows from parsing.

`operation: tokens` returns `rlcrafter.rust-tokens.v1` and proc_macro2 lexical
tokens with `kind`, `text`, `start`, `end` and punctuation `joint` flags.
Delimiters are explicit `Open`/`Close` rows; strings and raw literals are single
tokens. Ordinary comments and whitespace are trivia and have no rows. Rust doc
comments become synthetic attribute tokens: their native spans may overlap or
not spell their token text. Callers must retain the original source and cannot
edit synthetic tokens as if their spelling occurred there. This operation
neither validates a complete Rust file nor expands macros.

`operation: rewrite` accepts `source`, its exact `source_id`, and an `edits`
array of `{node, replacement}` records. The caller supplies every replacement.
Overlapping edits and invalid resulting Rust syntax are refused. The response
contains the new source, parsed AST and before/after byte ranges. It does not
guess origins, type correctness or semantic equivalence. Rebind provenance
explicitly after each rewrite.

## Representation steps and analysis substeps

A stage interface may declare `role: step`, `group`, and `representation: NAME`.
NAME must be one of its outputs, with rows `(Function, RustSource, LedgerJSON)`.
Other stages use `role: analysis` (the compatible default) and an optional group.
Groups describe purpose; dependencies still determine execution order.

The ledger uses schema `rlcrafter.rust-representation.v1`, exact `source_id`,
and `bindings`: records with a unique nonempty `id`, parsed AST `node`,
`instructions` listing immutable target IDs, and `status: known|hole`.
A hole also has a nonempty `reason`. Known bindings must name parsed statements.
An unresolved region may bind to a surrounding item when its placement is not
recovered; that is an explicit unplaced hole, never a known implementation.
Bindings may overlap; unknown ownership continues to exclude coverage.

At every representation step the framework parses the source and refuses
foreign IDs, stale syntax handles, missing input functions or any target ID
without a binding. It does not create holes, attach missing origins, repair
source or supply a recovery algorithm. The learner authors the scaffold,
refinement and emitter through native edits. This is complete accounting of a
partial program, not a proof that its holes have been implemented. Source and
holes together are the representation; executable Rust alone can remain partial.

`edit_pipeline(files, expect_sequence, preview)` validates a complete native
source-file change and publishes it atomically. File values are complete source
text or null for removal; omitted files remain unchanged. Unchanged clauses
retain their identities and history. A file move explicitly transfers clause
ownership, including clauses whose content IDs do not change. Preview applies
the exact publication transaction and native engine checks without appending it.
The stopped operator path is
`python -m rlcrafter.native_edit --repository PATH --track NAME --request JSON`;
`--export NEW_DIRECTORY` exports a preview candidate. It never launches a learner
or changes STOP. Publication does not imply a successful evaluation.

## Coverage diagnostics

The displayed metric is **instruction provenance coverage**. The wire field
`instruction_coverage` and its formula are unchanged. `instruction_paths` lists
every immutable target instruction ID, its reachable and unreachable plan owners,
explicit unknown owners, declared statement links, credited `statement_path`
(initial emission, then each reconstruction step), and missing-link facts. These are raw
mapping diagnostics, not semantic diagnoses or suggested recovery work.
`optimization_coverage_changes` reports before/after counts and exact lost/gained
IDs for each rewrite. Missing fields in older records mean unrecorded diagnostics.

`try_emit`/`check`/`read_feedback` retain these in the report and in
`coverage_paths/<label>`; `coverage/<label>` shows missing paths and reconstruction
changes. `plan/<label>` gives exact final statement spans and their instruction
IDs; `emitted/<label>` supplies the corresponding source.
