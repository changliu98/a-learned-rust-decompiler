"""The published tool surface.  TOOL_SCHEMAS is the source of truth;
every guard table here is derived from it so the two cannot drift."""

from __future__ import annotations

from ..limits import get as get_limit

import inspect
import json
from typing import Mapping, Sequence

from ..input_kind import BASE_STAGE
from ..steps import PHASES
from ..toolchain import rust_toolchain


# `read_rust`'s held-out sentence, in the two forms this run can be in.  The
# schema is a module constant and the prompt is rebuilt per run, so the tool
# description was the one place still asserting a judged sample unconditionally
# -- on a curriculum round (`--test-functions 0`) it pointed at a scope that
# returns "this run has no judged sample" while the trigger beside it reported
# none.  `_tool_schemas_for` swaps it, the same way `_system_prompt_for` swaps
# the paragraph, so the two cannot say different things.
_HELD_OUT_SCOPE = (
    "scope='held_out' returns the judged run's verdict only: its Rust, facts and "
    "function names stay withheld, because it is the gate that tells you "
    "whether a clause generalized."
)


_NO_HELD_OUT_SCOPE = (
    "This run has no judged sample, so scope='held_out' has nothing to report "
    "and generality is your own responsibility."
)


# check's description: the function episode (DESIGN 20.125, 20.126).
_FUNCTION_CHECK = (
    "Measure every label in hand on the published pipeline. In a batch episode that is the newest batch's functions "
    "together with every earlier batch's, each at every prepared optimization level, each label its own input. Per "
    "label: whether it emits, the instruction coverage of the final statements, whether the output spliced into the "
    "original crate compiles at that label's optimization level, which native tests pass, the readability metrics "
    "beside the goal column (another decompiler's output for the function's O3 build) and the source's, and our Rust "
    "reading. The summary has one line per label of the newest batch and per earlier label that does not reach the "
    "goal; each label's full measurement, errors, tests, plan and emitted text are its own sections, the original "
    "function and the goal output one section each per function. A check closes the batch only when every "
    "label compiles, stays within the source LoC cap, meets the configured pass rate on original-control target-sensitive tests, and the "
    "paired O3 batch means, source match rates and pooled type F1 reach the reported targets. "
    "The round then ends and the next round presents the next "
    "batch with all of these. Otherwise the batch stays in hand. Every label remains required. "
    "check runs only when the published pipeline differs from what "
    "the last check of this batch judged; on the same revision it is refused, nothing runs. A check whose oracle "
    "harness itself fails is not counted. rustc warnings never block. try_emit, get_readability_score and try_oracle "
    "ask the same questions of the text in hand without a check."
)


TOOL_SCHEMAS: tuple[dict[str, object], ...] = (
    {
        "type": "function",
        "function": {
            "name": "query_facts",
            "description": (
                "List the vocabulary, or return rows and stable fact ids for one "
                "relation. With no relation you get every relation holding rows "
                "AND, under no_rows_yet, the ones that exist and are empty: the "
                "reader's own relations with their column NAMES in order, and "
                "the relations each substep declares. That is where a column order "
                "comes from -- guessing one derives nothing and reports no "
                "error. Pass where=[...] to return only the rows matching a "
                "pattern instead of dumping the relation -- rewrite_edge holds "
                "thousands of rows, so asking about one node without it is a "
                "scan. When a where= pattern matches nothing, the reply also "
                "carries absent_because: for every rule that could have "
                "produced that row, the premise that eliminated it. That is the "
                "only way to ask why a fact is MISSING -- trace_fact walks facts "
                "that exist, and a row never derived has no id to trace. A "
                "truncated read carries next_offset; pass it back as offset= to "
                "continue."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "relation": {"type": "string"},
                    "function": {
                        "type": "string",
                        "description": (
                            "Which label's ELF program to read. Labels in one "
                            "ELF share its whole Datalog fact base; different "
                            "ELFs have separate rows and traces. Every "
                            "reply names the label it answered for. Omit it "
                            "to stay on the function you last named."
                        ),
                    },
                    "limit": {"type": "integer", "minimum": 1},
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Skip this many matching rows. A truncated result "
                            "hands you the next_offset to pass back."
                        ),
                    },
                    "where": {
                        "type": "array",
                        "description": (
                            "One entry per column, in order; null leaves a "
                            "column open. Shorter than the arity is fine -- the "
                            "rest are open; longer is refused by name, because "
                            "it can only match nothing. To match a literal null "
                            "value, bind another column and read the rows that "
                            "come back. A 64-bit id may be written as a decimal "
                            "string: a cell matches its text as well as its value, "
                            "so an id copied out of a result need not survive a "
                            "JSON number."
                        ),
                        "items": {},
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trace_fact",
            "description": (
                "Trace one stable fact id back through rule-and-parent provenance, or "
                "trace one emitted line of Rust to the selected facts that spelled it. "
                "Producing rule text and docs are included."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "line": {"type": "integer", "minimum": 1},
                    "function": {
                        "type": "string",
                        "description": (
                            "Which label's ELF program to read. Labels in one "
                            "ELF share its whole Datalog fact base; different "
                            "ELFs have separate rows and traces. Every "
                            "reply names the label it answered for. Omit it "
                            "to stay on the function you last named."
                        ),
                    },
                    "max_depth": {"type": "integer", "minimum": 0},
                    "max_derivations": {"type": "integer", "minimum": 1},
                },
                "oneOf": [
                    {"required": ["fact_id"]},
                    {"required": ["line"]},
                ],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_rules",
            "description": (
                "Read the published pipeline: every declared stage with its interface -- its phase, "
                "guideline, inputs, outputs, vocabulary, control -- and its clauses. "
                "Independent input loaders are listed separately under readers; with substep=, readers "
                "contains the loaders supplying that stage's declared inputs. `steps` lists the declared stages "
                "under their phases; an empty rulebase has none. This is the complete effective set, "
                "including every clause your peers have published, not a sample: a clause absent here "
                "does not exist. The contracts' prose is static, so read_guidance carries it and this "
                "call stays cheap enough to repeat. All edits publish directly. Pass since=<a "
                "staged_rules number you saw earlier> to also get exactly which operations landed after "
                "it and which track staged each, instead of re-reading every clause to find what moved. "
                "Named packed edits appear once with the original operations under children; "
                "edits counts the returned tree roots, operations counts their leaves, and "
                "staged_rules remains the operation cursor. Given alone since returns this history "
                "instead of the clauses; "
                "pass a substep too if you want that one stage's clauses beside the diff. Pass "
                "rule_id=<id> or rule_id=[ids] to get just those clauses -- a clause id changes when "
                "its text does, so this is how to recover the current text of one clause without "
                "re-reading its stage. Pass head=<relation> or head=[relations] for every clause that "
                "derives it, wherever it lives -- how to find the rule behind a row you can see without "
                "dumping a whole stage to look for it; it combines with substep=. A name no clause "
                "derives is refused with the nearest ones spelled. Once an evaluation has run, every "
                "clause returned carries `derived` (rows it derived in that run, counted by the engine) "
                "and `head_read_by` (how many other clauses read what it writes): both zero is a clause "
                "nothing reaches and nothing consumes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "substep": {"type": "string", "description": "A declared stage; omit it for every stage."},
                    "since": {
                        "type": "integer",
                        "description": (
                            "a staged_rules sequence number from an earlier result"
                        ),
                    },
                    "rule_id": {
                        "description": (
                            "One clause id, or a list of them. Unknown ids are "
                            "named individually rather than failing the call."
                        ),
                        "anyOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "head": {
                        "description": (
                            "One relation name, or a list of them. Returns only "
                            "the clauses that derive it, from whichever stages "
                            "hold them."
                        ),
                        "anyOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_guidance",
            "description": (
                "Read the map and the contracts. With no argument: the declared stages under "
                "compute, resolve, emit and reconstruct (contracts/resolve.yaml), the reconstruction steps "
                "over complete Rust among them, each with its "
                "interface and what it may read; independent reader loaders and their schemas; "
                "the trusted contracts (reader, binary_context, library, "
                "emit, function_plan, rust_items, signature, oracle, controls, resolve) with the relations "
                "each reserves; and the structural constraint's state in this run. step=<phase> returns "
                "the stages of one phase (step=reconstruct: its analyses and its reconstruction steps); "
                "substep=<name> one declared stage's effective interface; "
                "reference=<name> one contract in full, or the language, metrics, design, imperative or "
                "reconstruction manual. The contracts are shipped and do not change; the stages move as you "
                "declare them. How a stage's rules are written, which helper relations "
                "they use and in what number, is yours to decide. Clauses are in read_rules."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "substep": {
                        "type": "string",
                        "description": "A declared stage: its effective interface.",
                    },
                    "reference": {
                        "type": "string",
                        "description": "One full contract by name, or language, metrics, design, imperative, reconstruction. Exclusive with step/substep.",
                    },
                    "step": {
                        "type": "string",
                        "enum": list(PHASES),
                        "description": "A phase; reconstruct holds the analyses and the reconstruction steps after emission.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_rule",
            "description": (
                "Publish Datalog-clause add, edit, or delete operations in the named "
                "substep returned by read_rules. Independent reader blocks omit substep. Each edit "
                "is validated against the shared base as it stands at that instant and "
                "published to every worker at once, so a peer's change can make it "
                "inapplicable and the refusal names the reason. All writes are direct. Pass operations=[{...}, ...] to publish several as ONE "
                "atomic batch, in order -- a helper and the clause that reads it "
                "land together, so you never have to write the consumer before "
                "the producer and be refused for it. A validation failure names "
                "the failing index and stages nothing. An add whose source holds "
                "several ground facts of one relation, one per line, is the table "
                "form and counts as one operation. "
                "A source containing one .code python reader block needs no "
                "substep and can be batched with its consumers' interface edits."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"enum": ["add", "edit", "delete"]},
                    "substep": {
                        "type": "string",
                        "description": (
                            "The declared stage for a stage clause; omit for an independent input loader."
                        ),
                    },
                    "rule_id": {"type": "string"},
                    "source": {"type": "string"},
                    "expect_sequence": {
                        "type": "integer",
                        "description": (
                            "Optional. The staged_rules number the clause you are "
                            "editing was read at. If a peer changed that same "
                            "clause since, the edit is refused and their version "
                            "is returned instead of being overwritten."
                        ),
                    },
                    "operations": {
                        "type": "array",
                        "description": (
                            "Several operations staged as one atomic batch, in "
                            "this order. Each entry takes the same fields as a "
                            "single call: operation, substep, rule_id, source, "
                            "expect_sequence. A "
                            "top-level substep= alongside this is the batch's "
                            "default stage, used for every entry that does not "
                            "name its own. When batching input loaders with stage edits, omit the "
                            "top-level substep and name each consuming stage on its own entry."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "operation": {"enum": ["add", "edit", "delete"]},
                                "substep": {"type": "string"},
                                "file": {"type": "string"},
                                "rule_id": {"type": "string"},
                                "source": {"type": "string"},
                                "expect_sequence": {"type": "integer"},
                            },
                            "required": ["operation"],
                            "additionalProperties": False,
                        },
                    },
                },
                "oneOf": [
                    {
                        "properties": {"operation": {"const": "add"}},
                        "required": ["operation", "source"],
                    },
                    {
                        "properties": {"operation": {"const": "edit"}},
                        "required": ["operation", "rule_id", "source"],
                    },
                    {
                        "properties": {"operation": {"const": "delete"}},
                        "required": ["operation", "rule_id"],
                    },
                    {"required": ["operations"]},
                ],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_reader",
            "description": (
                "Define, replace or delete one reader clause of the rule base: your own reader of the "
                "stripped binary, written in Python against the Capstone interface. source= declares "
                "RELATIONS = {relation: (column, ...), ...} and defines def read(image, cs): image is the "
                "stripped ELF -- image.sections (name, address, size, flags, kind, executable, writable, "
                "allocated, initialized, data), image.section(name), image.section_at(address), "
                "image.read(address, size), image.symbols() (raw dynamic symbol records), "
                "image.relocations() (raw REL/RELA records with symbol names when present), "
                "image.decode(address, size) (Capstone instructions with detail, "
                "the reader's own configuration), image.entry, image.end (exclusive), "
                "image.ranges ((address, size) tuples for the frozen target), image.machine, image.elf_type, "
                "image.entry_point -- and cs is the capstone module; image.row(relation, *values) emits one "
                "row (cells are int, str, bool or null) and image.note(text) a line reported with the rows. "
                "Trusted code runs the clause in a sandbox for the bound target before any pipeline stage. "
                "Only the rows you select become initial facts beside capstone_*; load_input shows them and "
                "their schemas. Loaders are independent of stages and take no substep. Each consuming "
                "compute/resolve stage declares the relations in its inputs, whether Datalog or imperative. "
                "Anything the stripped binary holds is yours to "
                "read this way -- the dynamic symbols and relocations, the unwind tables, exception tables, "
                "vtables -- and nothing else is: a block that imports beyond capstone, struct, re and the "
                "pure stdlib helpers, names open/exec/eval/getattr and their kin, reaches for a dunder "
                "attribute is refused; the optional legacy staging guard also refuses address-like literals when enabled "
                "by name, as is a run past reader.extension_seconds or "
                "reader.extension_memory_mib. A relation name a step or contract owns is refused; one block "
                "declares a relation. Validated and published directly like edit_rule. read_rules lists reader "
                "loaders separately under readers with their reader: ids. A loader can be published before "
                "any stage exists. For atomic loader and consumer edits, edit_rule operations use a source "
                "containing a .code python block with no substep, and normal interface entries for consumers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["add", "edit", "delete"]},
                    "reader_id": {
                        "type": "string",
                        "description": "The reader: id read_rules reports, for edit and delete.",
                    },
                    "source": {
                        "type": "string",
                        "description": "The Python: RELATIONS and def read(image, cs). The fence is added here.",
                    },
                    "expect_sequence": {"type": "integer", "minimum": 0},
                },
                "oneOf": [
                    {
                        "properties": {"operation": {"const": "add"}},
                        "required": ["operation", "source"],
                    },
                    {
                        "properties": {"operation": {"const": "edit"}},
                        "required": ["operation", "reader_id", "source"],
                    },
                    {
                        "properties": {"operation": {"const": "delete"}},
                        "required": ["operation", "reader_id"],
                    },
                ],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_feedback",
            "description": (
                "Read the latest evaluation's preserved evidence for one function: per level, "
                "whether it emitted (or its complete refusal error) and rustc's diagnostics, "
                "warnings included, in its own line numbers; every unit test case -- the test "
                "code, the values your Rust produced beside the values the test expects, which "
                "case panicked, exited or hung; its readability beside the source's and the training targets, and our Rust reading "
                "beside it; and its Rust. It reads the stored result of the "
                "latest check, try_emit, try_oracle or get_readability_score that covered the "
                "function; nothing is re-run. For a function no evaluation has covered yet it "
                "lists what its shipped tests check. For derivations, use query_facts and "
                "trace_fact on the same function. Returns the first section's bounded page and all "
                "matching section keys; read each with read_observation. Continuation cursors belong "
                "to the named section, including an offset within a long line."
            ),
            "parameters": {
                "type": "object",
                "properties": {"function": {"type": "string"}},
                "required": ["function"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_observation",
            "description": (
                "Read a stored result back, whole or section by section; nothing is re-run. "
                "Every evaluation result (check, try_emit, try_oracle, get_readability_score) and "
                "every result too large to place in the conversation is stored under the "
                "observation id its first line names, exactly as it was rendered, with nothing "
                "cut. With only id= it returns a bounded summary and section index; a large "
                "index is pageable as section='@index'. section= reads a bounded page of one "
                "section (function/<name> holds one function's evidence). start= is a one-based "
                "line; count= is a maximum number of lines, always subject to the character limit. "
                "A single long line is split losslessly: follow BOTH next_start and next_start_char "
                "using start= and start_char=. start_char is a zero-based Unicode character offset "
                "within the line, not a byte offset. Concatenate page text verbatim; no content is lost."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "The observation id, for example obs-17."},
                    "section": {"type": "string"},
                    "start": {"type": "integer", "minimum": 1},
                    "count": {"type": "integer", "minimum": 1},
                    "start_char": {"type": "integer", "minimum": 0},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_rust",
            "description": (
                "The Rust your last evaluation emitted, with the line numbers "
                "trace_fact(line=) expects -- without paying for another check. "
                "When the most recent evaluation FAILED there is no current text, "
                "so this returns the last one that spelled, marked stale with the "
                "sequence it came from, rather than nothing at all. Use start/count "
                "to window a long program. "
                + _HELD_OUT_SCOPE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"enum": ["own", "held_out"]},
                    "function": {
                        "type": "string",
                        "description": (
                            "Which function's Rust to read. Each function is its "
                            "own program, so this is one function's text and "
                            "its own line numbering; the reply names it. Omit "
                            "to stay on the function you last named."
                        ),
                    },
                    "start": {"type": "integer"},
                    "count": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "try_emit",
            "description": (
                "Evaluate the published pipeline on the function in hand and assemble its Rust "
                "from the rust_emit_* rows (contracts/emit.yaml), with the function plan and the item "
                "placements attached -- with no compiler, no tests and no readability score. "
                "A function that does not emit has nothing to judge. With no functions= this covers the current "
                "draw: one independent Datalog program and solve per function and optimization variant. "
                "Functions from the same ELF have separate fact bases. The result carries a `draw` block with each label's verdict -- "
                "every issue and error names the function (and function_id) it "
                "is about. Returns whether everything emitted, the text, the "
                "spelled counts, and how many seconds it "
                "took. If a function did not emit you get every independent "
                "contract violation its rows have, each naming the row, grouped "
                "when several functions share one failure. Pass functions=[...] "
                "to evaluate each named function independently and return its output. The result carries scope so a scoped "
                "reading cannot be read as the whole draw. With no scope "
                "this is a pure function of the published base and "
                "your input, so a result the pool already measured at this exact "
                "sequence is served from the shared memo with served_from naming "
                "who paid for it and when; force=true measures it again."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "functions": {
                        "type": "array",
                        "description": (
                            "Evaluate and spell only these functions of your "
                            "own binary. check is never scoped."
                        ),
                        "items": {"type": "string"},
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "Re-run even when the shared memo already holds "
                            "this base's outcome at this sequence."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_readability_score",
            "description": (
                "Score the readability of the most recent emission from "
                "the published revision that try_emit or check last measured. The instrument is "
                "Oxidizer-eval's own grading, run unmodified: conciseness (MCC, "
                "LoC, # Variables, # Operators; lower is better), fidelity "
                "(# Gotos, # Extraneous Function Calls; lower is better; "
                "# Matched String Literals, # Matched Function Calls, # Matched "
                "Macro Calls; higher is better) and type recovery (precision, "
                "recall, F1 per category), each beside the Source row, the ground "
                "truth's own value, and beside its training target (DESIGN 20.40). Beside it, our Rust "
                "reading (DESIGN 18.5): unsafe blocks, raw "
                "pointer uses, casts, transmutes, wrapping arithmetic, labeled jumps, loops, matches, ? uses "
                "and iterator adaptors, each beside the source function's own count. It does not re-run "
                "decompilation or the behavioral oracle. In a cumulative batch it also shows the paired "
                "O3 scorecard with each target. A full check measures batch completion. The result "
                "names which emission it scored, and at which staged_rules "
                "sequence, so a score is never silently about a base that has "
                "moved. It was named try_r2i until 2026-10-21."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "try_oracle",
            "description": (
                "Ask the oracle for a correctness verdict on the most recent "
                "emission from the published revision that try_emit or check "
                "last spelled. Does not re-run the pipeline; it splices the emitted items "
                "into the function's original crate, compiles with rustc at O3 and runs the "
                "function's mapped tests. Seconds to a minute "
                "for a scoped evaluation. Publication alone establishes no correctness. "
                "A failing test names the case and the values "
                "on both sides. "
                "rustc warnings never block: they come back as issues. "
                "Emission alone does not establish compilation or test success. "
                "A refusal is advisory "
                "only when the oracle proved it outside your candidate (such as "
                "a reference-side fault or unavailable toolchain); timeouts, "
                "partial paths, unattempted pairs and unknown-side faults stay "
                "blocking. The result names which emission it judged, and at "
                "which staged_rules sequence. An identical module, candidate "
                "text, function ownership map, harness policy and toolchain "
                "query is served from the shared memo with served_from "
                "provenance instead of re-running -- on a shared base, "
                "byte-identical candidates are the ordinary case. force=true "
                "re-runs it; check never serves from this memo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "diagnose_all": {
                        "type": "boolean",
                        "description": "Diagnose all failing optimization variants, within the same aggregate diagnostic budget; default diagnoses the first failing variant of each sample."
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "Re-run the compiler and the tests even when "
                            "this exact module, candidate text and budget were "
                            "already judged."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check",
            "description": _FUNCTION_CHECK,
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
)


_INTERFACE_EDIT_DESCRIPTION = (
    " Besides clauses, an entry of operations=[...] may change the pipeline itself: "
    "operation='substep' declares a new stage (substep or name, phase, guideline, inputs, "
    "outputs, vocabulary, control -- what add_step takes; or pass: reconstruction with guideline "
    "and implementation for a reconstruction step); operation='remove_substep' removes one "
    "(substep); operation='interface' changes a declared stage (substep, and the fields it "
    "changes, or source=<YAML> holding them; supplied fields replace those fields whole, "
    "omitted ones stay, and the phase is fixed at creation). So a new stage, its clauses and "
    "the consumers that read it land as one atomic batch, and a stage leaves together with its "
    "clauses. Every entry is judged on the tree the whole batch produces. The phases, the "
    "contracts and the stage controls are fixed; read_guidance shows the currently published "
    "interfaces."
)

_RELATION_NAMES = {
    "anyOf": [
        {"type": "array", "items": {"type": "string"}},
        {"type": "string"},
    ],
}
# The fields a stage declaration carries, described once: add_step takes them,
# edit_step changes them, and a substep or interface entry of a batch carries them.
_DECLARATION_PROPERTIES: dict[str, dict[str, object]] = {
    "phase": {
        "type": "string",
        "enum": list(PHASES),
        "description": (
            "The stage's phase, fixed at creation (contracts/resolve.yaml): compute reads the input "
            "facts (including selectively loaded reader facts) and the library; resolve reads those and "
            "compute's outputs and ends with one statement, type and name per node; emit reads resolve and "
            "emit outputs and owns the text rows, statement spans and item placements: machine-level Rust "
            "with every target instruction accounted for. reconstruct turns that Rust into source-level "
            "Rust: a stage declared here is an analysis reading the input facts and every compute, resolve "
            "and emit output; add_reconstruction_step declares the steps that rewrite the complete Rust."
        ),
    },
    "guideline": {
        "type": "string",
        "description": (
            "Prose: what this stage computes. Peers read it in read_guidance; it is not part of the routing."
        ),
    },
    "inputs": {
        **_RELATION_NAMES,
        "description": (
            "The relations its clauses read from outside it: evidence (the reader's facts, the binary "
            "context, the library) and other stages' declared outputs, within its phase's reads. A list, "
            "or one whitespace-separated string."
        ),
    },
    "outputs": {
        **_RELATION_NAMES,
        "description": (
            "The relations it derives for other stages, one owner per relation. A relation it derives "
            "for its own clauses is private to it and is not declared."
        ),
    },
    "vocabulary": {
        **_RELATION_NAMES,
        "description": (
            "Relations whose rows are language data its clauses may state as bare facts; never a "
            "relation whose rows are claims about one program."
        ),
    },
    "control": {
        "enum": ["fixpoint", "imperative"],
        "description": (
            "fixpoint (default): its rules to one stratified fixpoint. imperative: a learner-authored "
            "Python relation pass with explicit schemas and protocol rlcrafter.relations.v1/v2/v3 "
            "(contracts/imperative.md). Datalog and Python are equally available; every stage "
            "preserves the identities the final coverage uses."
        ),
    },
}
_OPTIMIZATION_IMPLEMENTATION = {
    'type': 'object',
    'description': 'A reconstruction step over complete Rust, in Datalog or Python (contracts/reconstruction.md). '
        'Datalog clauses derive the named output relations. Python implements optimize. Inputs include '
        'rust_source(function, symbol, text), rust_emit_span and rust_emit_item, the declared FunctionPlan '
        'tables and every other declared input. Outputs include distinctly named rust_source, rust_emit_span, '
        'rust_emit_origin and rust_emit_item tables and an optional optimization_note(function, phase, message) '
        'table. inputs and outputs map each table name to its schema. The first step reads the emitted Rust '
        'under the canonical names; a later step names, with the same three schemas, the tables the step '
        'before it returns, and may name an earlier step\'s rust_emit_origin table. Any relation of the '
        'program (an input fact relation or a stage output) is an input under the schema word relation. Unit '
        'identities and callable symbols stay; the complete Rust body, helpers, types and signature may change. '
        'Python v1 calls optimize(snapshot). Python v2 calls optimize(snapshot, rust_syntax) with the shared syntax/metadata service.',
    'properties': {'protocol': {'enum': ['rlcrafter.optimization.rust.v1', 'rlcrafter.optimization.rust.v2']},
                   'language': {'enum': ['datalog', 'python']},
                   'source': {'type': 'string'},
                   'inputs': {'type': 'object', 'additionalProperties': {'type': 'string'}},
                   'outputs': {'type': 'object', 'additionalProperties': {'type': 'string'}}},
    'required': ['protocol', 'language', 'source', 'inputs', 'outputs'], 'additionalProperties': False}
_RELATION_COLUMNS = {'type': 'object', 'additionalProperties': {'type': 'array', 'items': {
    'type': 'object', 'properties': {'name': {'type': 'string'},
                                  'type': {'enum': ['scalar', 'int', 'str', 'bool', 'null']}},
    'required': ['name', 'type'], 'additionalProperties': False}}}
_DECLARATION_PROPERTIES['implementation'] = {'oneOf': [_OPTIMIZATION_IMPLEMENTATION, {
    'type': 'object', 'description': 'A relation pass (control: imperative) returns every declared output table. '
        'Python v1: transform(snapshot); v2: transform(snapshot, binary); v3: transform(snapshot, context), '
        'where context.binary and context.rust_syntax provide binary and Rust syntax services.',
    'properties': {'protocol': {'enum': ['rlcrafter.relations.v1', 'rlcrafter.relations.v2', 'rlcrafter.relations.v3']}, 'language': {'const': 'python'},
                   'source': {'type': 'string'}, 'inputs': _RELATION_COLUMNS, 'outputs': _RELATION_COLUMNS},
    'required': ['protocol', 'language', 'source', 'inputs', 'outputs'], 'additionalProperties': False}]}


def _interface_tool_schema(schema):
    schema = json.loads(json.dumps(schema))
    function = schema["function"]
    parameters = function["parameters"]
    properties = parameters["properties"]
    if function["name"] == "edit_rule":
        properties["functions"] = {"type": "array", "items": {"type": "string"},
            "description": "Optional focus for post-publication feedback on visible TRAIN input. Each selected function includes its available optimization variants; it does not limit which inputs the rules apply to."}
        properties["operation"]["enum"].append("interface")
        items = properties["operations"]["items"]
        items["properties"]["operation"]["enum"].extend(
            ["interface", "substep", "remove_substep"]
        )
        items["properties"]["name"] = {
            "type": "string",
            "description": "Another spelling of substep, for a substep or remove_substep entry.",
        }
        items["properties"].update(json.loads(json.dumps(_DECLARATION_PROPERTIES)))
        items["properties"]["pass"] = {"const": "reconstruction", "description": "For operation=substep, declare a reconstruction step instead of a stage with a phase."}
        parameters["oneOf"].append({
            "properties": {"operation": {"const": "interface"}},
            "required": ["operation", "substep", "source"],
        })
        function["description"] += _INTERFACE_EDIT_DESCRIPTION
    return schema


TOOL_SCHEMAS = tuple(_interface_tool_schema(schema) for schema in TOOL_SCHEMAS)
_edit_properties = next(schema["function"]["parameters"]["properties"] for schema in TOOL_SCHEMAS if schema["function"]["name"] == "edit_rule")
_ADD_STEP_DESCRIPTION = (
    "Publish a new relation stage in phase compute, resolve, emit or reconstruct (contracts/resolve.yaml). "
    "A reconstruct stage is an analysis; add_reconstruction_step declares a step that rewrites the complete Rust. "
    "Nothing ships: a stage is how the pipeline comes to hold "
    "anything, and its clauses file under <name>.90_llm.dl. It reads the evidence and other stages' "
    "declared outputs within its phase's reads; it owns the outputs it declares, one owner per "
    "relation; its vocabulary names the relations whose rows its clauses may state as language data; "
    "control attaches a stage control. The declaration publishes atomically through edit_rule. "
    "Refused, by name, when: the name exists or is reserved (a phase, base, interfaces, a contract, or "
    "the stem capstone, data or library); phase is unknown; an output is reserved "
    "(capstone_*, data_*, library_*, what the assembler or the oracle publishes, a reconstruction "
    "step's receipt) or already owned by another stage; an input reads across phases or something a contract "
    "publishes after the fixed point; a text row, statement span or item placement is owned outside the "
    "emit phase. Every fault is named in one answer. The result names the published revision and "
    "interface_changes. To declare a stage together with its first clauses, use an operation='substep' "
    "entry in edit_rule operations=[...] instead."
)
_EDIT_STEP_DESCRIPTION = (
    "Publish a change to one declared stage's interface: its inputs, outputs, vocabulary, guideline, "
    "control or implementation, given as those fields or as source=<YAML> holding them. Supplied fields "
    "replace those fields whole and omitted ones stay; the phase is fixed at creation, so moving a stage "
    "is delete_step plus add_step (one edit_rule batch may carry both with the stage's clauses). Refused "
    "as add_step refuses, and when the change leaves a clause reading or deriving a relation the stage no "
    "longer declares. This uses edit_rule's atomic transaction. operations=[...] publishes a batch of "
    "interface, substep and clause entries together instead." + _INTERFACE_EDIT_DESCRIPTION
)
_DELETE_STEP_DESCRIPTION = (
    "Remove a declared stage directly and atomically. Refused, by name, while clauses "
    "still file under it, or while another stage declares one of its outputs as input and no "
    "other stage owns that output after the change: the refusal names each clause and each consumer. To "
    "remove them together, put the deletes, the consumers' interface changes and an "
    "operation='remove_substep' entry in one edit_rule operations=[...] batch. Renaming is a removal "
    "plus a creation in one batch. The result names the published revision, with interface_changes "
    "naming the stage as removed."
)
TOOL_SCHEMAS += (
    {
        "type": "function",
        "function": {
            "name": "add_reconstruction_step",
            "description": (
                "Publish a learner-authored reconstruction step in Datalog or Python "
                "(protocol rlcrafter.optimization.rust.v1/v2): after emission and before the oracle it "
                "receives the complete Rust with the tables it declares and returns the complete Rust "
                "with its statement spans, lineage and item placements. Reconstruction turns the emitted "
                "machine-level Rust into source-level Rust; a step may change the signature, types, "
                "helpers and body together. Several steps form one chain ordered by their declared inputs: "
                "the first reads the emitted Rust, each later one the tables of the step before it, and the "
                "last one's Rust is judged. A step may read any relation of the program beside the "
                "FunctionPlan tables. The implementation and its explicit bindings are logged atomically. "
                "edit_step changes a step and delete_step removes it. Refused, by name, when the steps do "
                "not form one chain or a relation stage reads a step's table. Protocol validation does not "
                "establish equivalence; compile, tests and readability judge the returned text. Read "
                "contracts/reconstruction.md."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "guideline": {"type": "string"},
                    "implementation": _OPTIMIZATION_IMPLEMENTATION,
                    "functions": _edit_properties["functions"],
                },
                "required": ["name", "guideline", "implementation"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_step",
            "description": _ADD_STEP_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "An identifier of your own, not a phase, contract or "
                            "reserved stem; its clauses file under <name>.90_llm.dl."
                        ),
                    },
                    **json.loads(json.dumps(_DECLARATION_PROPERTIES)),
                    "functions": _edit_properties["functions"],
                },
                "required": ["name", "phase", "guideline"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_step",
            "description": _DELETE_STEP_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The declared stage to remove."},
                    "functions": _edit_properties["functions"],
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_step",
            "description": _EDIT_STEP_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The declared stage to change."},
                    "source": _edit_properties["source"],
                    **{
                        key: value
                        for key, value in json.loads(json.dumps(_DECLARATION_PROPERTIES)).items()
                        if key != "phase"
                    },
                    **{key: _edit_properties[key] for key in ("operations", "functions")},
                },
                "anyOf": [{"required": ["name"]}, {"required": ["operations"]}],
                "additionalProperties": False,
            },
        },
    },
)

# --- M8 (DESIGN 10.4): read_source ------------------------------------------
_FUNCTION_PROGRAM = (
    "Which function's program to read; each function is its own program. "
    "Omit it to stay on the function you last named."
)
TOOL_SCHEMAS += (
    {
        "type": "function",
        "function": {
            "name": "read_source",
            "description": (
                "Read authorized training source for a function of this draw. Default view=record retains "
                "the full source/signature/program/tests/build record. view=summary gives definition location, "
                "owner, per-optimization source binding and document sizes/hashes without dumping source. "
                "view=source reads only the exact target definition; program, tests and prelude are separate "
                "paged views. Cargo program is its containing source file; tests is its prepared test mapping, "
                "whose implementations can be found with search_source. path= selects any UTF-8 file relative "
                "to this record's admitted Cargo source context (implicitly view=file). Pages retain exact "
                "text and return next_offset. The prepared target's file hash and source span are verified. "
                "No code runs, no held-out program is admitted, and source never becomes rule input facts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "function": {
                        "type": "string",
                        "description": (
                            "A function of the input in hand (a variant, <id>_o<N>); omit it "
                            "for the function you last named."
                        ),
                    },
                    "view": {"type": "string", "enum": ["record", "summary", "source", "program", "tests", "prelude", "file"]},
                    "path": {"type": "string", "description": "File relative to this target's admitted Cargo context; search_source lists paths. No absolute paths or parent traversal."},
                    "offset": {"type": "integer", "minimum": 0, "description": "Zero-based line offset within the selected text view (default 0)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Lines per page (default 200). Only for text views."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_source",
            "description": (
                "Find definitions, uses, attributes or test bodies in authorized training source. "
                "Case-sensitive literal query, one match per line with relative file path, one-based line/column "
                "and an explicitly marked preview. Empty query lists source files. Cargo directory searches "
                "cover *.rs under only this target's selected Cargo context and admitted dependencies; path "
                "narrows to a directory or any specific UTF-8 file. Standalone records search source, program, "
                "tests and prelude views. Results have total_matches and next_offset, with no silent tail loss. "
                "Use read_source(function=, path=, offset=line-1) to read a Cargo match in context; for a "
                "standalone record use view=path. Nothing executes and held-out source remains inaccessible."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "function": {"type": "string", "description": "A presented target variant, <id>_o<N>; defaults to the focused or only target."},
                    "query": {"type": "string", "description": "Single-line literal; empty lists files (default empty)."},
                    "path": {"type": "string", "description": "Relative Cargo file/directory, or standalone record view; defaults to the admitted source context."},
                    "offset": {"type": "integer", "minimum": 0, "description": "Zero-based matching-line or file offset."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Results per page (default 50)."},
                },
                "additionalProperties": False,
            },
        },
    },
)
# --- end M8 -------------------------------------------------------------------
# ---- M9: compile_rust, the compiler probe (DESIGN.md 10.5; rlcrafter/agent/tools/probe.py) ----
# The published surface states the views and page bounds itself: importing rlcrafter.compiler_probe
# here would load it with the package and make `python -m rlcrafter.compiler_probe` warn.
# These must equal compiler_probe.VIEWS, DEFAULT_LIMIT and MAX_PAGE_LINES.
_PROBE_VIEWS = ("expanded", "ast", "hir", "hir-tree", "thir", "thir-flat", "mir", "mir-cfg", "mir-passes",  # noqa: E501
                "llvm-ir", "llvm-ir-raw", "llvm-passes", "asm", "machine", "type-sizes", "check")
_PROBE_DEFAULT_LIMIT = 200
_PROBE_PAGE_LINES = 2000

_COMPILE_RUST_DESCRIPTION = (
    "Compile one Rust source with the corpus's pinned compiler and return one view of what it made, "
    f"as a page of text. The source is built as the corpus builds its inputs: rustc {rust_toolchain()} "
    "(with its own LLVM), edition 2021, a binary crate named main (so it needs a fn main), -C opt-level=<opt_level> "
    "-C codegen-units=1 -C prefer-dynamic -C relocation-model=static -C link-arg=-no-pie, with overflow "
    "checks and debug assertions at rustc's default for the level (on at 0, off at 1-3). source= is the "
    "Rust text. function= names a function of the input in hand and compiles its corpus "
    "record's source the way the corpus built that input: the function kept out of line with "
    "#[inline(never)] and a main that takes its address; opt_level then defaults to that variant's level, "
    "the record's check settings for the level apply, and the view is filtered to the record's function "
    "unless item names another. Views: expanded (the source after macro expansion), ast (the expanded "
    "AST as a tree), hir (the HIR printed as Rust), hir-tree (the HIR as a tree), thir (the THIR as a "
    "tree), thir-flat (the THIR's flat arrays), mir (the final MIR of the level), mir-cfg (the MIR "
    "control-flow graphs, Graphviz), mir-passes (every MIR pass dump by phase, number and name, with "
    "whether a before and an after dump exist; with pass=, that pass's MIR before and after), llvm-ir "
    "(the LLVM IR after LLVM's pipeline at the level), llvm-ir-raw (the LLVM IR rustc hands to LLVM, "
    "before its passes), llvm-passes (every LLVM pass that printed, IR and machine-code passes, numbered "
    "#1 onward; with pass=, the dump after that one), asm (the assembly rustc emits), and machine (the "
    "linked binary stripped with strip --strip-all and decoded by this run's Capstone reader: the item's "
    "instructions as 'address: mnemonic operands' lines, then the binary's data_span rows). item= "
    "filters a view to one function's bodies, its closures and promoted constants included, and machine "
    "requires it. pass= takes a mir-passes key (005-019.CopyProp), number (005-019) or name (CopyProp), "
    "or an llvm-passes number (#148) or name; a name that printed more than once is refused with the "
    "numbers it printed under. offset= and limit= page the view by lines: the first line of text names "
    "the view, item, pass, level and the lines shown of the total, and next_offset is where the next "
    "page starts. When rustc reports errors they come back decoded (code, line, column and rustc's own "
    "rendering) with no view; warnings come back beside a view. Each call compiles from scratch in an "
    "empty directory without network access, within a time limit; a view longer than the output cap is "
    "cut and says so. Nothing it returns is added to any knowledge base."
)

TOOL_SCHEMAS += ({
    "type": "function",
    "function": {
        "name": "compile_rust",
        "description": _COMPILE_RUST_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Rust source text; bin needs main, lib does not.",
                },
                "crate_type": {"type": "string", "enum": ["bin", "lib"],
                               "description": "Compile a binary (default) or a library without inventing a main. machine needs bin."},
                "function": {
                    "type": "string",
                    "description": (
                        "A function of the input in hand (its variant name, <masked id>_o<N>): compile its "
                        "corpus record's source as the corpus built that input."
                    ),
                },
                "opt_level": {
                    "type": "integer",
                    "enum": [0, 1, 2, 3],
                    "description": "-C opt-level. Default: the variant's own level with function=, 0 with source=.",
                },
                "view": {
                    "type": "string",
                    "enum": list(_PROBE_VIEWS),
                    "description": "Which view of the compiled source to return.",
                },
                "item": {
                    "type": "string",
                    "description": (
                        "A function's name: filter the view to it (its closures and promoted constants "
                        "included). Required by machine; with function= it defaults to the record's function."
                    ),
                },
                "pass": {
                    "type": "string",
                    "description": (
                        "mir-passes: a pass key (005-019.CopyProp), its number (005-019) or name (CopyProp); "
                        "llvm-passes: a dump number (#148) or a pass name. Without it, the list of passes."
                    ),
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "The page's first line, 0-based: 0, or next_offset from the previous page.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _PROBE_PAGE_LINES,
                    "description": f"Lines per page (default {_PROBE_DEFAULT_LIMIT}, at most {_PROBE_PAGE_LINES}).",
                },
            },
            "required": ["view"],
            "oneOf": [{"required": ["source"]}, {"required": ["function"]}],
            "additionalProperties": False,
        },
    },
},)
# ---- end M9 ----

# The notebook and the compiler support (DESIGN 15, Chang 2026-10-07: "add tool calls to let
# agent take notes and compiler related support").
TOOL_SCHEMAS += (
    {
        "type": "function",
        "function": {
            "name": "team_message",
            "description": (
                "Send a durable message to a native team track, the main track, or all team members. "
                "Use this to coordinate assignments, dependencies and findings. Include the measured "
                "rule revision, input scope and evidence reference in findings. Every member edits "
                "the same published rules directly; a message is never a publication approval. "
                "The shared history records the sender and published-rule position. Unknown recipients "
                "and messages over 16000 characters are refused without truncation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "A native track from read_team_messages().members, 'main', or 'all'."},
                    "message": {"type": "string", "minLength": 1, "maxLength": 16000},
                },
                "required": ["to", "message"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_team_messages",
            "description": (
                "Read the team roster and a complete page of messages addressed to you or sent by you, "
                "in global ID order, after the requested cursor; after=0 includes earlier runs. "
                "Pass next_after for the next page. has_more explicitly reports unread matching "
                "messages. Message IDs are stable. Messages do not edit rules."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "after": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_note",
            "description": (
                "Write one note to your notebook: a plan, a finding, a dead end, in your own words. The "
                "shared notebook persists across function episodes and fresh runs until notes are explicitly "
                "forgotten; every worker can read it. A note is "
                "stamped with your track, the time and the shared base's position. At most 4000 characters a note; topic= is a short label to filter "
                "by later. Nothing in the framework reads the notebook but read_notes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The note."},
                    "topic": {"type": "string", "description": "A short label, e.g. 'resolve', 'plan', 'imports'."},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_notes",
            "description": (
                "Read the notebook, oldest first: every live note, or those matching topic=, track= (a "
                "worker's), find= (a substring of the text or topic) or since= (notes after note:N); "
                "limit= the most recent N (default 20, at most 200). The reply lists the topics with their "
                "counts. All live notes are available, including notes from earlier runs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "track": {"type": "string"},
                    "find": {"type": "string"},
                    "since": {"type": "string", "description": "A note id (note:N); notes after it."},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_note",
            "description": "Retire one note by id (note:N). The file keeps its history; read_notes stops showing it.",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_handoff",
            "description": (
                "Record what the next run of your track should open with: the recovery capability you are "
                "investigating, your hypothesis and what remains uncertain, its unresolved dependency, the "
                "evidence it rests on and the approaches you rejected, each with why. A run starts clean, so "
                "this record is the one thing of a run its track's next run is shown, beside the state then: "
                "the framework adds the revision and your run's last evaluation, and shows the next run how far "
                "the base has moved since and each evidence item's standing (an evaluation that finished, or one "
                "a stop or memory ended, is said as such). It is advisory and binds nothing. Recording again in "
                "the same run replaces the record for the next run; the file keeps every record, and no peer is "
                "shown it. At most 8000 characters in all."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "capability": {"type": "string",
                                   "description": "The recovery capability being investigated, in a line."},
                    "hypothesis": {"type": "string",
                                   "description": "The current hypothesis, and what remains uncertain about it."},
                    "dependency": {"type": "string",
                                   "description": ("The unresolved dependency, on a stratum or another track, with the concrete "
                                                   "evidence for it; empty when there is none.")},
                    "evidence": {"type": "array", "items": {"type": "string"},
                                 "description": ("Ids of what it rests on: observation ids (obs-N), evaluation job ids, "
                                                 "or sequences of the rule base.")},
                    "rejected": {"type": "array",
                                 "items": {"type": "object",
                                           "properties": {"approach": {"type": "string"}, "reason": {"type": "string"}},
                                           "required": ["approach", "reason"], "additionalProperties": False},
                                 "description": "Approaches tried and rejected, each with its reason."},
                },
                "required": ["capability", "hypothesis"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "demangle",
            "description": (
                "Demangle Rust symbols: legacy (_ZN...E) and v0 (_R...) alike, as a reader clause reads them "
                "out of .dynsym or a vtable. symbols= is a list (or one string); the reply maps each to its "
                "demangled path, or null when it is no Rust symbol (a C name such as _Unwind_Resume comes back "
                "as itself), and names the scheme. The legacy hash suffix is dropped. Pure text: nothing runs "
                "but the demangler."
            ),
            "parameters": {
                "type": "object",
                "properties": {"symbols": {"type": "array", "items": {"type": "string"}, "maxItems": 500}},
                "required": ["symbols"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_error",
            "description": (
                "rustc --explain for one error code (E0308, E0502, ...): the compiler's own long explanation "
                "of the diagnostic, with examples, from the pinned toolchain. offset= and limit= page it by lines."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "The error code, E followed by four digits."},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["code"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_std",
            "description": (
                "Read a file of the pinned toolchain's standard library source (the rust-src component: "
                "core, alloc, std and the rest under library/). path= is relative to library/, e.g. "
                "core/src/num/mod.rs or alloc/src/string.rs; offset= and limit= page it by lines (default 200, "
                "at most 2000). This is how a monomorphized body you see in the binary was written; what the "
                "compiler made of it is compile_rust's business. Refused by name when the component is not "
                "installed for the toolchain."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_std",
            "description": (
                "Search the pinned toolchain's standard library source for a regular expression: pattern= "
                "(Python syntax, case-sensitive), crate= one of core, alloc, std, or all (default all three); "
                "limit= the most matches (default 50, at most 500). Each match is a file path relative to "
                "library/, a line number and the line, for read_std."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "crate": {"type": "string", "enum": ["core", "alloc", "std", "all"]},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
    },
)

TOOL_SCHEMAS += ({
    "type": "function", "function": {
        "name": "read_attributes",
        "description": "Parse attributes in supplied Rust source with syn: original tokens, inner/outer style, "
                       "source spans and attachment scopes. cfg_attr and unsafe wrappers are preserved without "
                       "interpretation. This reports syntax, never whether an attribute is recoverable from a binary. "
                       "The source parser is built offline with the image's toolchain when needed.",
        "parameters": {
            "type": "object", "properties": {
                "source": {"type": "string", "description": "Rust source text."},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            }, "required": ["source"], "additionalProperties": False,
        },
    },
},)

# The toolchain sandbox (DESIGN 16, Chang 2026-10-07: "allow it to execute rust compiler related
# cmd it want in a docker container, but with no internet access").
TOOL_SCHEMAS += (
    {
        "type": "function",
        "function": {
            "name": "run_toolchain",
            "description": (
                "Run one shell command line in a container of the toolchain image with no network: rustc, "
                "cargo (offline, with the registry the image carries), rustfmt, clippy, rustup's "
                "llvm-tools, the LLVM 23 tools (clang, opt, llc, llvm-objdump, llvm-mc, llvm-dwarfdump, "
                "llvm-cxxfilt), binutils (objdump, readelf, nm, strip), python3, and whatever the command "
                "builds. Your workspace is /work and the working directory; it persists across the calls of "
                "a run and starts empty in the next, so write a source with files= in one call, compile it in the next, read its "
                "outputs with cat, head or sed -n in the one after. files= maps relative paths to text (at "
                "most 256 KiB each); the input's input.elf (stripped) and, in learning, input.unstripped.elf "
                "(a batch: inputs/<label>/input.elf and inputs/<label>/input.unstripped.elf per binary) "
                "(the same build before strip, symbol table and all: nm, objdump --disassemble, readelf, "
                "python3 with capstone, whatever you want to ask it) are placed in the workspace at your "
                "first call and follow the input when it rotates. In training, these are read-only references "
                "to the frozen bundle: labels sharing an ELF share its bytes, without using your writable "
                "workspace quota. Copy an input to a new workspace path before modifying it. Existing modified "
                "copies are preserved; binary=True explicitly refreshes input paths; "
                "reset=True empties the workspace first (the input's two files are placed again). "
                "For lossless cleanup, call archive_paths=['explicit/path', ...] alone: selected files/directories "
                "become a verified tar.gz plus SHA-256 manifest in .workspace-archives before originals are removed. "
                "Unselected files remain. This maintenance works even over quota, runs no command, follows no symlinks, "
                "and refuses managed input/archive paths. Archives still count toward quota. Read with tar -tzf or "
                "tar -xOzf; extract selected entries when space permits. timeout= shortens the "
                "deadline (default and ceiling: toolchain.command_seconds). The result carries the exit "
                "code, stdout and stderr (each cut at 64 KiB), the seconds, whether it timed out, the "
                "workspace's files and the container's toolchain versions. A failing command is an "
                "outcome, not a refusal. RUSTC_BOOTSTRAP=1 is set, so -Z unpretty=mir, -Z print-type-sizes "
                "and -Z dump-mir work on this stable rustc. The container holds the toolchain and your "
                "workspace in a tool-job container, or the verified training container with its selected inputs "
                "and read-only framework. Validation and the host filesystem are unavailable; no external network. Its "
                "rustc is the one that built the corpus and judges your Rust; the result names it. The "
                "unstripped binary is for reference only and exists in learning only: the primary target is "
                "the stripped binary, the rules and the reader clauses read it alone, and the rule base is "
                "tested against stripped binaries, in learning and in every test beyond it, the held-out "
                "set included -- so what the twin shows you has to be derived by your rules from the "
                "stripped bytes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command line, run by sh -c in /work."},
                    "files": {
                        "type": "object",
                        "description": "Relative path -> text, written into the workspace before the command runs.",
                        "additionalProperties": {"type": "string"},
                    },
                    "binary": {"type": "boolean", "description": "Refresh the input paths now, replacing local modifications to those paths: input.elf and, in learning, input.unstripped.elf. Training uses read-only bundle references; sibling sandboxes use copies."},
                    "reset": {"type": "boolean", "description": "Empty the workspace first."},
                    "archive_paths": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                      "description": "Standalone lossless compression of explicit workspace-relative files/directories, including above quota. Do not combine with other arguments. Originals are removed only after archive verification. No globs, managed input paths, overlapping paths or archive paths."},
                    "timeout": {"type": "number", "minimum": 1},
                },
                "additionalProperties": False,
            },
        },
    },
)

TOOL_NAMES: tuple[str, ...] = tuple(
    str(schema["function"]["name"]) for schema in TOOL_SCHEMAS
)


# The phrases that offer a 'base' substep, and what stands where the set has
# none.  The assembly set routes every relation through a declared substep
# (``input_kind.BASE_STAGE`` is False there, and staging refuses 'base' saying
# so), yet these descriptions kept offering it: seven read_rules(substep="base")
# refusals in the first hour after the 2026-09-24 learn_run relaunch, each a
# turn spent learning what the schema could have said.  Recurring lesson 1
# read the other way: a capability the schema offers is one the model reaches
# for.
_BASE_STAGE_PHRASES: tuple[tuple[str, str], ...] = (
    (" (use 'base' for uncontracted rules)", ""),
    ("; use 'base' for uncontracted rules", ""),
    (
        "The stage name returned by read_rules, or 'base'.",
        "The stage name returned by read_rules.",
    ),
    (
        " 'base' is the uncontracted rules and is rarely the right answer; "
        "prefer a substep nobody has claimed.",
        "",
    ),
)


def _without_base_stage(schema: Mapping[str, object]) -> dict[str, object]:
    """One tool schema with every offer of a 'base' substep removed."""

    def rewrite(text: object) -> object:
        if not isinstance(text, str):
            return text
        for said, meant in _BASE_STAGE_PHRASES:
            text = text.replace(said, meant)
        return text

    function = dict(schema["function"])  # type: ignore[arg-type]
    function["description"] = rewrite(function.get("description"))
    parameters = function.get("parameters")
    if isinstance(parameters, Mapping):
        properties = {
            name: (
                {**prop, "description": rewrite(prop.get("description"))}
                if isinstance(prop, Mapping) and "description" in prop
                else prop
            )
            for name, prop in (parameters.get("properties") or {}).items()
        }
        function["parameters"] = {**parameters, "properties": properties}
    return {**schema, "function": function}


def _tool_schemas_for(
    judged: bool, examples: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], ...]:
    """The tool list this run actually offers.

    Two things vary.  `read_rust`'s description: a run with no judged draw
    must not promise a held-out scope that answers "this run has no judged
    sample".  And the workspace tools are offered only under the workspace
    (``learning.workspace``).  Every offer of a 'base' substep is removed where
    the set has no base stage.  Nothing here is derived from a checkpoint: the
    descriptions are trusted code's and are rebuilt every round for the same
    reason the system prompt is.  ``examples`` is accepted for the controller's
    call and unused: the episode is one function and check's description says
    so (DESIGN 20.125).
    """

    del examples
    schemas = TOOL_SCHEMAS
    if not get_limit('learning.workspace'):
        schemas = tuple(schema for schema in schemas if schema['function']['name'] not in _WORKSPACE_NAMES)
    if get_limit("learning.auto_correctness"):
        edits = {"edit_pipeline", "edit_rule", "edit_reader", "add_step", "edit_step", "delete_step", "add_reconstruction_step"}
        feedback = (
            " Automatic correctness measures already-published edits at the response boundary. "
            "It compares the exact revisions before and after the response's writes on visible TRAIN "
            "functions, including all available optimization variants of each chosen function and a "
            "previously passing sample when available. Scope is explicit; it is not a full-batch pass. "
            "Regressions are feedback and never undo publication. No check budget is consumed. "
            "Read the feedback before check. Timed-out functions may include diagnostic "
            "stage and rule costs; partial measurements do not establish correctness."
        )
        if get_limit('learning.workspace'):
            feedback = (' Published edits are compared exactly before and after on visible TRAIN input at '
                        'the response boundary: your next turn starts once the comparison has run and '
                        'carries its reading. Several publications in one response are one comparison '
                        'against the newest revision. feedback_policy switches the comparison off or '
                        'restricts its optimization levels. Publication never implies acceptance and '
                        'regressions never roll back edits.')
        schemas = tuple({**schema, "function": {**schema["function"], "description":
                         schema["function"]["description"] + feedback}}
                        if schema["function"]["name"] in edits else schema for schema in schemas)
    if not BASE_STAGE:
        schemas = tuple(_without_base_stage(schema) for schema in schemas)
    if judged:
        return schemas
    swapped: list[dict[str, object]] = []
    for schema in schemas:
        function = schema["function"]
        if function.get("name") != "read_rust":  # type: ignore[union-attr]
            swapped.append(schema)
            continue
        described = dict(function)  # type: ignore[arg-type]
        described["description"] = str(described["description"]).replace(
            _HELD_OUT_SCOPE, _NO_HELD_OUT_SCOPE
        )
        swapped.append({**schema, "function": described})
    return tuple(swapped)


def _research_schema(name, description, properties, required=()):
    return {'type':'function','function':dict(name=name,description=description,
        parameters=dict(type='object',properties=properties,required=list(required),additionalProperties=False))}


_FUNCTION_ARG = {'type':'string','description':'Exact visible function/optimization variant name from the current draw.'}
_SYNTAX_ID = {'type': ['string', 'integer']}


def _syntax_bindings(properties, required):
    return {'type': 'array', 'items': {'type': 'object', 'properties': properties,
            'required': required, 'additionalProperties': False}}


_RUST_SYNTAX_REQUEST = {
    'type': 'object', 'required': ['source'], 'additionalProperties': False,
    'properties': {
        'operation': {'enum': ['parse', 'rows', 'ast', 'rewrite', 'expression', 'tokens'], 'default': 'parse'},
        'source_id': {'type': 'string', 'description': 'Exact source identity returned by ast; required for rewrite.'},
        'edits': _syntax_bindings({'node': {'type': 'string'}, 'replacement': {'type': 'string'}}, ['node', 'replacement']),
        'source': {'type': 'string', 'description': 'Exact Rust artifact, or expression/token fragment for those operations; byte offsets use UTF-8.'},
        'function': _SYNTAX_ID,
        'statement_ids': _syntax_bindings({'handle': {'type': 'string'}, 'id': _SYNTAX_ID}, ['handle', 'id']),
        'plan_links': _syntax_bindings({'plan_node': _SYNTAX_ID, 'statement': {'type': 'string'}},
                                       ['plan_node', 'statement']),
        'item_scopes': _syntax_bindings({'item': {'type': 'string'}, 'id': _SYNTAX_ID,
            'scope': {'enum': ['target', 'impl', 'module', 'crate', 'crate_attribute']}}, ['item', 'scope']),
        'lineage': _syntax_bindings({'statement': {'type': 'string'}, 'source_node': _SYNTAX_ID},
                                    ['statement', 'source_node']),
        'source_spans': {'type': 'array', 'items': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                                                   'items': _SYNTAX_ID}},
    }}
TOOL_SCHEMAS = (*TOOL_SCHEMAS,
    _research_schema('rust_syntax', 'Parse exact Rust with the emission validator\'s pinned parser. Returns '
                     'syntax errors or source-local statement/item handles and UTF-8 spans. operation=ast '
                     'returns syn AST node handles, parents and syntax fields. operation=expression parses one '
                     'expression prefix and returns its AST and consumed byte end. operation=tokens returns '
                     'native lexical tokens, delimiter spans and punctuation joint flags; doc comments have '
                     'synthetic attribute tokens. operation=rewrite takes source_id and explicit '
                     'node/replacement edits, refuses overlaps and reparses the result; it infers no lineage. operation=rows '
                     'also requires function; creates rust_emit_span rows, using handles as IDs unless '
                     'statement_ids overrides them. Optional plan_links creates function_plan_emit, '
                     'item_scopes places every item in rust_emit_item, and lineage plus the input source_spans '
                     'creates rust_emit_origin. Links, scopes and ancestors are explicit caller assertions; '
                     'no instruction origins, root links, ancestry or Rust are inferred. Handles are valid '
                     'only for this source. Same request API: relation v3 context.rust_syntax(request); '
                     'reconstruction step v2 optimize(snapshot, rust_syntax). '
                     'See contracts/rust_syntax.md.', {'request': _RUST_SYNTAX_REQUEST}, ('request',)),
    _research_schema('check_regression', 'Check the frozen inventory -- every label, each function at each prepared '
                     'optimization level, in presentation order -- or an explicit subset of labels sequentially '
                     'at one pinned published revision, saving each result before continuing. max_functions bounds '
                     'this call; run_id resumes unfinished labels at the original revision and scope. '
                     'status_only reads saved results; without run_id it lists runs, including interrupted ones. '
                     'Never changes the active episode. Normal check and publication feedback cover only that episode.',
                     {'functions': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'uniqueItems': True},
                      'run_id': {'type': 'string'}, 'max_functions': {'type': 'integer', 'minimum': 1},
                      'status_only': {'type': 'boolean'}}),
    _research_schema('load_input', 'Load one label\'s complete function input into the pipeline input boundary. '
                     'With several labels in hand (a batch episode) function names the label; the addresses are its '
                     'prepared ELF virtual start and exclusive end from workspace_context.active_input. The '
                     'receipt includes every target instruction ID and fact plus the current published reader loaders\' '
                     'selected facts, relation schemas, revision and complete diagnostic receipts. Loaders run before any pipeline stage. '
                     'Context loading cannot change this target.',
                     {'function_addr': {'type': 'integer', 'minimum': 0},
                      'function_endaddr': {'type': 'integer', 'minimum': 1},
                      'function': {'type': 'string', 'description': 'The label (<function>_<level>); required when several labels are in hand.'}},
                     ('function_addr', 'function_endaddr')),
    _research_schema('read_binary', 'Query one label\'s complete stripped ELF on demand (function names the label when several are in hand). '
                     'Returns raw evidence, including other bodies; it never changes the judged function. '
                     'Inspection replies do not enter the pipeline. edit_reader publishes selective loaders that emit '
                     'declared input relations; load_input shows their rows. Imperative v2 stages may query at runtime.',
                     {'operation': {'type': 'string', 'enum': ['read', 'decode', 'sections', 'section', 'symbols', 'relocations', 'metadata']},
                      'address': {'type': 'integer', 'minimum': 0}, 'size': {'type': 'integer', 'minimum': 0},
                      'name': {'type': 'string'},
                      'function': {'type': 'string', 'description': 'The label (<function>_<level>) whose ELF to query; required when several labels are in hand.'}},
                     ('operation',)),
    _research_schema('read_tool_schema', 'Read one complete native tool schema, or the compact tool index.',
                     {'name':{'type':'string'}}),
    _research_schema('read_contract', 'Read the prepared source calling contract, crate placement, privacy, attributes and target tests. Training supervision only.',
                     {'function':_FUNCTION_ARG}),
    _research_schema('inspect_pipeline', 'Evaluate one label of the input in hand through real input loaders and relation stages '
                     '(function names the label when several are in hand). '
                     'By default uses the published pipeline; directory and sequence inspect an exported candidate without publishing. '
                     'stage selects one stage and its transitive dependencies and returns its input/output facts and derivations. '
                     'Retains complete loader diagnostics. Does not emit, reconstruct or judge Rust, and does not change the active episode.',
                     {'directory': {'type': 'string'}, 'sequence': {'type': 'integer', 'minimum': 0},
                      'stage': {'type': 'string'},
                      'function': {'type': 'string', 'description': 'The label (<function>_<level>); required when several labels are in hand.'}}),
    _research_schema('compile_in_context', 'Compile an unchanged Rust candidate in the exact prepared Cargo context, without running tests. Compiler success is not behavioral acceptance.',
                     {'function':_FUNCTION_ARG,'source':{'type':'string'},'symbol':{'type':'string'},
                      'items': {'type': 'array', 'description': 'Explicit emitted-artifact placements. UTF-8 byte spans; '
                                'validated by the same rust_emit_item validator as emission. Omit for a bare contextual candidate.',
                                'items': {'type': 'object', 'properties': {
                                    'item': {'type': ['integer', 'string']},
                                    'scope': {'type': 'string', 'enum': ['target', 'impl', 'module', 'crate', 'crate_attribute']},
                                    'start': {'type': 'integer', 'minimum': 0}, 'end': {'type': 'integer', 'minimum': 1}},
                                    'required': ['item', 'scope', 'start', 'end'], 'additionalProperties': False}}},
                     ('source','symbol')),
    _research_schema('check_fragment', 'Compare unchanged Rust fn fragment(state: &mut FragmentState) -> u64 with bounded concrete execution from the stripped target entry to a chosen cut and exit. FragmentState has registers: [u64;16] in rax,rbx,rcx,rdx,rsi,rdi,rbp,rsp,r8..r15 order, rflags: u64 and memory: Vec<(u64,Vec<u8>)>. Return the original ELF exit address. Each witness supplies entry registers, flags and owned memory regions {base,bytes}; unspecified registers default zero and flags 2. Candidate receives the captured state at start. Select observed registers, rflags or memory explicitly. Calls, syscalls, external and symbolic execution are unsupported; results are finite observations, never equivalence or a full-function pass.',
                     {'function':_FUNCTION_ARG,'source':{'type':'string'},'start':{'type':'integer'},
                      'exits':{'type':'array','items':{'type':'integer'}},
                      'witnesses':{'type':'array','items':{'type':'object'}},
                      'outputs':{'type':'array','items':{'type':'string'}},'max_steps':{'type':'integer'}},
                     ('source','start','exits','witnesses','outputs')),
)


_JOB_ID = {'type': 'string', 'description': 'Optional unique request id. Reusing the same id and arguments is idempotent.'}
_WORKSPACE_SCHEMAS = (
    _research_schema('workspace_context', 'Read assignment, workspace, admitted input and published revision.', {}),
    _research_schema('run_command', 'Run any shell script in your writable workspace inside offline training Docker '
        'and wait for it: the call returns when the command ends, with its exit status and complete stdout/stderr '
        '(larger than the reading bound, page them with read_job_artifact). Read-only framework and admitted '
        'training data are available; evaluator state, other workspaces and held-out data are inaccessible. '
        'seconds bounds the command; 0 means no deadline, so the call waits until it ends or the user stops.',
        {'command': {'type': 'string'}, 'seconds': {'type': 'number', 'minimum': 0}, 'id': _JOB_ID}, ('command',)),
    _research_schema('export_workspace', 'Export published rules, interfaces and imperative source files to a new workspace directory '
        'and return its base sequence. Existing drafts are never overwritten.',
        {'directory': {'type': 'string'}, 'id': _JOB_ID}, ('directory',)),
    _research_schema('read_optimization_inputs', 'List small metadata for exact native reconstruction-step and imperative relation-pass inputs '
        'from this team\'s published evaluations, newest first, including failed passes. '
        'Metadata binds the ELF, revision, protocol, source and input hash. Export an input to read its complete '
        'receipt and query transcripts. These are diagnostic evidence; no evaluation is skipped.',
        {'offset': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1}}),
    _research_schema('export_optimization_input', 'Copy one exact native reconstruction-step or imperative input and its receipt to a new empty '
        'workspace directory as input.json and receipt.json, together with every complete syntax/binary-query JSONL '
        'artifact named by the receipt. Existing drafts are preserved.',
        {'input_id': {'type': 'string'}, 'directory': {'type': 'string'}, 'id': _JOB_ID}, ('input_id', 'directory')),
    _research_schema('replay_optimization_input', 'Run one fresh isolated execution on a recorded native input, '
        'with its protocol\'s native checks (unit identities for selected Rust; typed rows and parent references for relation passes). '
        'source optionally names an implementation file in your workspace; otherwise the recorded source runs. '
        'profile=true collects per-function call timings for Python reconstruction steps (with profiling overhead). '
        'Reports hashes and phase times, including failures. '
        'Uses current optimization.* resource limits and toolchain. Publishes no rows or rules; compiler/tests remain separate.',
        {'input_id': {'type': 'string'}, 'source': {'type': 'string'}, 'profile': {'type': 'boolean'}, 'id': _JOB_ID}, ('input_id',)),
    _research_schema('publish_workspace', 'Atomically publish a coherent file diff to the shared append-only rule log and return '
        'the published sequence. sequence is the exported base. What others published since stays, and the diff lands on '
        'top of it; a diff that deletes or edits a clause, or patches an interface, that changed since is refused with '
        'drafts kept. '
        'Before anything lands, the native evaluating engine checks the resulting rule base (parse, validate, '
        'stratify, plan); a refusal names the clause and stages nothing. labels names the labels this change '
        'targets (humaneval_8/o1, humaneval_8_o1, or humaneval_8 for all its levels): they are what the '
        'correctness comparison measures, with one family the team saw passing as a canary; without labels it '
        'measures the first failing label of the newest team check. dry_run=true runs every check and publishes nothing. '
        'The correctness comparison of the publication runs before your next turn; publication never implies '
        'correctness or automatic rollback.',
        {'directory': {'type': 'string'}, 'sequence': {'type': 'integer'},
         'labels': {'type': 'array', 'items': {'type': 'string'}}, 'dry_run': {'type': 'boolean'},
         'id': _JOB_ID}, ('directory', 'sequence')),
    _research_schema('read_job_artifact', 'Read a base64 byte page of a call\'s complete result, stdout or stderr when it exceeded '
        'the reading bound, or an evaluation job\'s raw memory samples (memory.json, memory/<key>.json; read_memory '
        'reads them decoded), or a replay\'s complete syntax-query JSONL artifact. '
        'Page length does not limit stored results.',
        {'id': {'type': 'string'}, 'name': {'type': 'string', 'description': (
            'result.json (the default), stdout, stderr, timing.json, output.json, memory.json, or memory/<key>.json '
            'as memory.json names it; syntax-queries-*.jsonl as the step receipt names it')},
         'offset': {'type': 'integer', 'minimum': 0}, 'length': {'type': 'integer', 'minimum': 1}}, ('id',)),
    _research_schema('read_memory', 'Read what an evaluation held in memory, measured: every relation of its '
        'knowledge with its rows, bytes, bytes per row by part (row key, fact reference, identifier, values, '
        'provenance: derivations and their parents, index entries), growth and the substep that produces it, an '
        'object several rows or relations share divided among them; the evaluating stage\'s working relations, the '
        'stage and its hottest rules; what the process held beside it (the other evaluations, the retained '
        'knowledge graphs, child processes, the rest unaccounted) and the container. Every evaluation keeps one, '
        'finished or ended for memory, written as it runs, so it survives a kill. Without job: this run\'s '
        'evaluation jobs and calls and the current team cohort check, each ELF with its total. job: a job or call id, as a '
        'result\'s memory.read_memory names it: its evaluations. elf: one evaluation (its key, or its ELF such as '
        'o1/split for the newest run): its relations by bytes, paged. relation: one relation in full.',
        {'job': {'type': 'string', 'description': 'a job id or an evaluation call id'},
         'elf': {'type': 'string', 'description': 'an evaluation key from the listing, or an ELF such as o1/split'},
         'relation': {'type': 'string'},
         'offset': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}),
    _research_schema('feedback_policy', 'Read or set how automatic correctness treats your publications. '
        'Without arguments it reports the policy. required=true means campaign policy forbids disabling '
        'comparisons or excluding presented optimization levels. Otherwise automatic=false disables the comparison after your publications '
        '(check measures on request); levels=["o2","o3"] restricts it to those optimization levels and [] restores '
        'every presented level. Several publications in one response are one comparison against the newest revision. '
        'interrupted lists the comparisons of yours this run that a stop ended: each has no result and is not rerun; '
        'the opening measurement at the restart revision stands for every publication before it.',
        {'automatic': {'type': 'boolean'}, 'levels': {'type': 'array', 'items': {'type': 'string'}}}),
)
_WORKSPACE_NAMES = frozenset(schema['function']['name'] for schema in _WORKSPACE_SCHEMAS)
TOOL_SCHEMAS = (*TOOL_SCHEMAS, *_WORKSPACE_SCHEMAS)
TOOL_SCHEMAS = (*TOOL_SCHEMAS, _research_schema('edit_pipeline',
    'Atomically replace or remove learned source files. files maps native source paths to complete text '
    'or null for removal. Unchanged clause IDs retain history. expect_sequence must match the current '
    'publication. preview validates without publishing. Interface YAML supports role step or analysis, '
    'group, and representation (a full Rust AST artifact output). Publication does not imply correctness.',
    {'files': {'type': 'object', 'additionalProperties': {'type': ['string', 'null']}},
     'expect_sequence': {'type': 'integer', 'minimum': 0}, 'preview': {'type': 'boolean'},
     'functions': {'type': 'array', 'items': {'type': 'string'}}}, ('files', 'expect_sequence')))
TOOL_NAMES = tuple(schema['function']['name'] for schema in TOOL_SCHEMAS)


# What each tool accepts, read off the schemas rather than the signatures, so
# the two cannot drift apart and a refusal can name the alternatives.
TOOL_PARAMETERS: dict[str, frozenset[str]] = {
    str(schema["function"]["name"]): frozenset(  # type: ignore[index]
        (schema["function"].get("parameters") or {}).get("properties") or {}  # type: ignore[union-attr]
    )
    for schema in TOOL_SCHEMAS
}


def _array_parameters(schema: Mapping[str, object]) -> frozenset[str]:
    """Which of one tool's parameters accept an array, read off its own schema."""

    parameters = (schema.get("parameters") or {}) if isinstance(schema, Mapping) else {}
    properties = (
        parameters.get("properties") or {} if isinstance(parameters, Mapping) else {}
    )
    names = set()
    for key, spec in (properties or {}).items():
        if not isinstance(spec, Mapping):
            continue
        branches = [spec, *(spec.get("anyOf") or []), *(spec.get("oneOf") or [])]
        if any(
            isinstance(branch, Mapping) and branch.get("type") == "array"
            for branch in branches
        ):
            names.add(str(key))
    return frozenset(names)


TOOL_ARRAY_PARAMETERS: dict[str, frozenset[str]] = {
    str(schema["function"]["name"]): _array_parameters(schema["function"])  # type: ignore[index,arg-type]
    for schema in TOOL_SCHEMAS
}


def _decoded_arguments(name: str, arguments: Mapping[str, object]) -> Mapping[str, object]:
    """A list serialised as a JSON string is a list, not a relation name.

    Some endpoints hand an array argument over already encoded, so
    ``rule_id=["rule:a", "rule:b"]`` arrives as the 56-character *string*
    ``'["rule:a", "rule:b"]'``.  Nothing coerced it, so it was taken as one
    literal id and refused -- "unknown or stale rule id '[\"rule:a\", ...'" --
    which reads as the model having invented a nonsense id rather than as a
    transport detail.

    Measured across the oxbeta pool 2026-08-24: **55 calls over five tools**,
    36 of them ``read_rules(rule_id=[...])``.  That is essentially every
    multi-id read the pool ever attempted, on the one argument eight of eight
    interviewed workers asked for, silently failing all run; the same day's
    ``read_rules(head=)`` hit it within sixteen minutes of shipping and
    answered "no clause derives '[\"has_consumer\"]'; the nearest head
    relations in the base are ['has_consumer']" -- naming, as the nearest
    match, exactly what had been asked for.

    Driven off ``TOOL_ARRAY_PARAMETERS`` rather than a list of tool/parameter
    pairs, so a parameter added later is covered without anyone remembering
    to. A string is decoded only where the schema admits an array and only
    when it parses to a list: a relation genuinely named ``"[x]"`` is not a
    thing, but a *scalar* JSON string like ``'"types"'`` must not be unwrapped
    into something the tool would then treat differently.
    """

    array_keys = TOOL_ARRAY_PARAMETERS.get(name, frozenset())
    if not array_keys:
        return arguments
    decoded: dict[str, object] | None = None
    for key in array_keys:
        value = arguments.get(key)
        if not isinstance(value, str) or not value.lstrip().startswith("["):
            continue
        try:
            parsed = json.loads(value)
        except ValueError:
            continue
        if not isinstance(parsed, list):
            continue
        if decoded is None:
            decoded = dict(arguments)
        decoded[key] = parsed
    return decoded if decoded is not None else arguments


def _required_sets(schema: Mapping[str, object]) -> tuple[tuple[frozenset[str], str], ...]:
    """Every alternative set of keys one tool needs, with the branch's name.

    Same table as ``TOOL_PARAMETERS`` read the other way.  The foreign-key guard
    below catches an argument the tool does not take and nothing caught an
    argument it does take and was not given, so a merged call missing one key
    reached Python and came back as "LLMTools.edit_rule() missing 1 required
    positional argument: 'operation'" -- 15 of those across the two pools, each
    of them a message describing the callee's signature to a model that reads it
    as a description of itself.

    A ``oneOf`` branch is one alternative and a top-level ``required`` is the
    only one, so the refusal can say which shape the call was closest to
    ("operation='edit' needs rule_id") instead of listing everything.
    """

    parameters = (schema.get("parameters") or {}) if isinstance(schema, Mapping) else {}
    if not isinstance(parameters, Mapping):
        return ()
    # `oneOf` and `anyOf` differ in whether more than one branch may match, and
    # not at all in what this guard asks: did the caller supply enough for some
    # branch?  Reading only `oneOf` left a schema written with `anyOf` carrying
    # no required set at all, which is the hole this function exists to close.
    branches = parameters.get("oneOf")
    if not isinstance(branches, Sequence) or isinstance(branches, (str, bytes)):
        branches = parameters.get("anyOf")
    if not isinstance(branches, Sequence) or isinstance(branches, (str, bytes)):
        required = parameters.get("required")
        if isinstance(required, Sequence) and not isinstance(required, (str, bytes)):
            return ((frozenset(str(name) for name in required), ""),)
        return ()
    sets: list[tuple[frozenset[str], str]] = []
    for branch in branches:
        if not isinstance(branch, Mapping):
            continue
        required = branch.get("required")
        if not isinstance(required, Sequence) or isinstance(required, (str, bytes)):
            continue
        label = ""
        properties = branch.get("properties")
        if isinstance(properties, Mapping):
            for key, constraint in properties.items():
                if isinstance(constraint, Mapping) and "const" in constraint:
                    label = f"{key}={constraint['const']!r}"
                    break
        sets.append((frozenset(str(name) for name in required), label))
    return tuple(sets)


TOOL_REQUIRED: dict[str, tuple[tuple[frozenset[str], str], ...]] = {
    str(schema["function"]["name"]): _required_sets(schema["function"])  # type: ignore[index,arg-type]
    for schema in TOOL_SCHEMAS
}


def _undefaulted(handler: object) -> frozenset[str]:
    """Handler parameters Python itself will refuse a call for."""

    try:
        parameters = inspect.signature(handler).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins have none
        return frozenset()
    return frozenset(
        name
        for name, parameter in parameters.items()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind
        in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)
    )


def _missing_required(name: str, arguments: Mapping[str, object], handler) -> str:
    """A key this call must carry and did not, named as a contract, or ''.

    The foreign-key guard below catches an argument the tool does not take and
    nothing caught one it does take and was not given, so such a call reached
    Python and came back describing the callee's signature -- "missing 1
    required positional argument: 'reason'".  A model reads a signature error as
    a description of itself: worker_06 spent three turns apologising for the
    foreign-key form of this and lost a delete it never re-issued.

    Two sources, each for the half it owns.  Whether the call would raise is the
    handler's, read off the signature, because that is the fact -- and it keeps
    this from refusing a call trusted code can serve: ``edit_rule(operation=
    'add')`` may omit ``substep`` and have it inferred from the clause's head,
    and refusing that would be trusted code refusing on the worker's behalf for
    something it can resolve.  WHAT to say is the schema's, so the model is told
    the published contract for the shape it named -- ``operation='edit'`` needs
    a ``rule_id`` -- rather than a Python parameter list.

    Nothing fires for an unlabelled ``oneOf``: ``trace_fact`` takes a fact_id or
    a line, and picking one would be guessing which the caller meant when its
    own refusal already says "give exactly one of fact_id or line".
    """

    fatal = _undefaulted(handler) - set(arguments)
    if not fatal:
        return ""
    branches = TOOL_REQUIRED.get(name, ())
    given = {key for key, value in arguments.items() if value not in (None, "")}
    chosen: tuple[frozenset[str], str] | None = None
    if len(branches) == 1:
        chosen = branches[0]
    else:
        for required, label in branches:
            key, _, wanted = label.partition("=")
            if key and repr(arguments.get(key)) == wanted:
                chosen = (required, label)
                break
    if chosen is None:
        required, label = frozenset(fatal), ""
    else:
        required, label = chosen
    missing = sorted((required - given) | fatal)
    shape = f" for {label}" if label else ""
    return (
        f"{name} needs {sorted(required)!r}{shape} and this call did not carry "
        f"{missing!r}. Nothing was run. Add it and re-issue -- and if you did "
        f"pass it, in another call in the same block, the endpoint merged the "
        f"two calls' arguments."
    )
