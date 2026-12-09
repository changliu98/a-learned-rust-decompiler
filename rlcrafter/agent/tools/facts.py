from __future__ import annotations

from ...limits import get as get_limit

import difflib
from typing import Mapping, Sequence
from .rules import _head_read_by, _head_relation, _rule_snapshot
from ..errors import LLMError
from ..inputs import _model_trace
from ...emit.assemble import PUBLISHED as _EMITTED
from ...engine import EngineError
from ...engine.evaluator import WHY_UNBOUND
from ...engine.provenance import display
from ...reader.facts import fact_schema

# Everything trusted code publishes after the fixed point -- the printer's
# measurements -- with its columns: readable here, never by a clause.  An empty
# one is still a known name, or a worker told "unknown relation" concludes it
# does not exist.
PUBLICATIONS: dict[str, tuple[str, ...]] = {**_EMITTED}


def _publisher(name: str) -> str:
    return "emission"


# The most rows one read returns, whatever `limit` asks for.  A cap rather than
# a refusal: the ask is honoured up to here and the reply says it was capped and
# where to continue from.  34% of the archived pools' fact reads were truncated
# with no way to page, so the rest of a relation was unreachable from the tool
# that exists to read it.
_QUERY_ROW_CAP = get_limit("feedback.query_rows")


#: A `where` column the caller left open.  A distinct object rather than None,
#: because `null` is an ordinary value in this rule language -- `ast_node` spells
#: it in every node with no payload -- so None cannot also mean "any".
_ANY = object()


def _fit(pattern: tuple, arity: int) -> tuple:
    """Pad or trim a positional pattern to one rule head's arity."""

    if len(pattern) >= arity:
        return pattern[:arity]
    return pattern + (_ANY,) * (arity - len(pattern))


def _row_matches(row: tuple, pattern: tuple) -> bool:
    """Positional match; a column left open matches anything.

    Compared on the displayed form as well as the value, because the model
    types a u64 node id out of an error message as text and should not have to
    know which side of the JSON boundary turned it into an int.
    """

    if len(pattern) > len(row):
        return False
    for value, want in zip(row, _fit(pattern, len(row))):
        if want is _ANY:
            continue
        if value == want:
            continue
        if display(value) != display(want) and str(value) != str(want):
            return False
    return True


class FactTools:
    """query_facts and trace_fact: the knowledge base, and why a row is absent."""

    def query_facts(
        self,
        relation: str = "",
        limit: int = get_limit("feedback.query_default_rows"),
        where: object = None,
        offset: int = 0,
        function: object = None,
    ) -> dict[str, object]:
        """Rows of one relation, optionally only those matching a pattern.

        Without ``where`` this is the whole relation, capped at ``limit``.  That
        was the only shape for a long time, and on a real program it is not a
        query: ``rewrite_edge`` holds 7,408 rows and ``no_alias`` 22,124, so
        asking about one node meant dumping the relation and reading it.  What
        the models did instead is the evidence: they wrote the filter as Datalog
        and staged it into the shared base -- nine clauses hard-coding three
        node ids, replayed by every peer forever, because a clause was the only
        WHERE clause available.

        ``where`` is positional and ``null`` means any.  A relation with no rows
        is no longer an error when ``where`` is given: an absent row is exactly
        what a debugging question is usually about, and the answer to it is
        ``absent_because`` rather than a refusal.

        **The vocabulary was unknowable from zero.**  The bare listing gave a
        name and an arity, never a column ORDER, and a relation this run had
        registered no arity for was absent from it entirely -- so a from-zero
        worker could not see a name until something had populated it, and could
        never see which column meant what.  Measured across both archived pools:
        81 calls failed on a guessed relation name; ``llvm_extractvalue``'s
        arity was guessed wrong 43-49 times by all eight workers; two workers
        landed two different column orders for ``llvm_parameter`` into one base.
        A worker wrote it plainly -- "unknown arity = silent nothing" -- because
        a body goal naming a relation that does not exist derives nothing and
        reports no error.  The frontend has known every arity and every column
        name statically since it was written and published none of it.
        """

        if not isinstance(relation, str):
            raise LLMError("relation must be a string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise LLMError("limit must be a positive integer")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise LLMError("offset must be zero or a positive integer")
        # A draw is one program per input -- since 2026-10-10 one ELF, read as
        # reader.training_read says since 2026-10-20 (DESIGN 20.38), whose
        # labels share it -- so a relation's rows are that program's
        # rows.  `function` chooses which label's program; the answer says
        # which it chose, always, so a worker reading `llvm_block` can never be
        # unsure whose program these are.
        focused = self.focus_on(function)
        unmeasured = self._focus_note(focused).get("evaluation") == "unmeasured"
        served = min(limit, _QUERY_ROW_CAP)
        schema = dict(fact_schema())
        for reader in self._evidence_program().readers:
            schema.update(dict(reader.relations))
        if not relation:
            live = {
                name: (arity, count) for name, arity, count in self.knowledge.relations()
            }
            declared = self._declared_relations()
            empty: list[dict[str, object]] = []
            for name in sorted(set(schema) | set(declared) | set(PUBLICATIONS)):
                if name in live:
                    continue
                entry: dict[str, object] = {"relation": name, "rows": 0}
                if name in schema:
                    entry["columns"] = list(schema[name])
                    entry["arity"] = len(schema[name])
                    entry["from"] = "frontend"
                elif name in PUBLICATIONS:
                    entry["columns"] = list(PUBLICATIONS[name])
                    entry["arity"] = len(PUBLICATIONS[name])
                    entry["from"] = _publisher(name)
                if name in declared:
                    entry["declared_by"] = declared[name]
                if unmeasured and name not in schema:
                    entry["rows"] = None
                    entry["evaluation"] = "unmeasured"
                empty.append(entry)
            return {
                "revision": self.current_decompiler.program.revision,
                **self._focus_note(focused),
                "fact_count": self.knowledge.fact_count,
                "relations": [
                    {
                        "relation": name,
                        "arity": arity,
                        "rows": count,
                        **(
                            {
                                "columns": list(
                                    schema[name]
                                    if name in schema
                                    else PUBLICATIONS[name]
                                )
                            }
                            if name in schema or name in PUBLICATIONS
                            else {}
                        ),
                    }
                    for name, arity, count in self.knowledge.relations()
                ],
                "no_rows_yet": empty,
                "note": (
                    "`relations` is every relation this run knows a shape for, "
                    "with the rows it holds right now -- which may be zero. "
                    "`no_rows_yet` is the rest of the vocabulary: frontend "
                    "relations this module never produced, relations a stage "
                    "declares that nothing has derived, and what emission "
                    "publishes before it has run. `columns` is the "
                    "publisher's own column order, so a where= pattern and a "
                    "clause body can be written positionally without guessing. "
                    "`from` says who fills it: `frontend` is readable by a "
                    "clause; `emission` is measured after the fixed point, "
                    "readable here but never from Datalog. A body goal naming a "
                    "relation in neither list derives nothing and reports no "
                    "error."
                ),
            }
        pattern = self._where_pattern(where)
        known = {name: (arity, count) for name, arity, count in self.knowledge.relations()}
        declared = self._declared_relations()
        if relation not in known and relation not in schema and relation not in PUBLICATIONS:
            # A relation the current base names is never "unknown", and a graph
            # derived before it was published says so with both sequences.
            # Measured 2026-10-22: worker_01 published 150 bcp_* clauses at
            # 16,865, its reading finished after peers had published, the tools
            # stayed on the run's opening graph, and every bcp_* read was
            # refused as an unknown relation.
            named = self._named_by_base(relation, declared)
            behind = self._graph_behind(focused)
            if named is not None and (behind is not None or (pattern is None and relation not in declared)):
                return self._not_in_graph(focused, relation, named, behind, pattern)
        if (
            relation not in known
            and pattern is None
            and relation not in PUBLICATIONS
            # The whole published vocabulary, not just the live rows: the bare
            # listing's own note promises `no_rows_yet` covers "frontend
            # relations this module never produced", and the near-miss list
            # already drew from all four sources -- so a declared-but-empty
            # name was refused as unknown by a message that then named it as
            # its own nearest match, with its columns.  Measured on the
            # glm5.3flash-migrated pool 2026-08-27, round 2: worker_00 asked
            # for `binary_section` twice (a .ll input has no ELF image, so
            # every binary_* relation is legitimately empty) and was told
            # "unknown relation 'binary_section'; the nearest names are
            # binary_section(index, name, ...)".  Third instance of the
            # emit_count lesson: the membership test must read the same
            # vocabulary the suggestions do.
            and relation not in schema
            and relation not in declared
        ):
            raise LLMError(self._unknown_relation(relation, schema))
        arity = known.get(relation, (None, 0))[0]
        if arity is None:
            arity = len(schema[relation]) if relation in schema else self._known_arity(relation)
        if pattern is not None and arity is not None and len(pattern) > arity:
            # A pattern longer than the relation matched nothing, silently, and
            # then paid for a full why-not derivation to explain an absence the
            # pattern itself caused.  Both numbers, because one of them is the
            # thing the caller got wrong and this tool cannot tell which.
            raise LLMError(
                f"where has {len(pattern)} entries and {relation!r} has "
                f"{arity} column(s)"
                + (
                    f" ({list(schema[relation])!r})"
                    if relation in schema
                    else ""
                )
                + "; a pattern is one entry per column, in order, and shorter is "
                "fine -- the rest are left open"
            )
        rows = self.knowledge.rows(relation) if relation in known else ()
        matched = rows if pattern is None else tuple(
            row for row in rows if _row_matches(row, pattern)
        )
        window = matched[offset : offset + served]
        result: dict[str, object] = {
            **self._focus_note(focused),
            "relation": relation,
            "arity": arity if arity is not None else (len(pattern) if pattern else 0),
            "total": len(matched),
            "truncated": len(matched) > offset + served,
            "rows": [
                {
                    "fact_id": self.knowledge.identifier(relation, row),
                    "values": [display(value) for value in row],
                }
                for row in window
            ],
        }
        if relation in schema:
            result["columns"] = list(schema[relation])
        elif relation in PUBLICATIONS:
            result["columns"] = list(PUBLICATIONS[relation])
        if (result.get("evaluation") == "unmeasured"
                and relation not in schema and relation not in known):
            result["total"] = None
            result["absent_because"] = (
                "This function has not been evaluated. There is no derived "
                "measurement to inspect; use try_emit(functions=[...])."
            )
            return result
        if relation in PUBLICATIONS and not matched and pattern is None:
            # An empty publication read as a missing one.  The bare read is the
            # call a worker makes first -- to learn the column order before
            # binding anything -- so it is the call that has to say why the
            # relation is empty, or the answer is indistinguishable from the
            # relation not existing.  Measured 2026-08-26: worker_06 asked for
            # `emit_count_at` to locate the uniform `lol` cost, was told the
            # name was unknown, concluded both count relations "were removed
            # from the vocabulary in the scaffolding reorganization" and parked
            # the investigation -- while holding a `check` result carrying the
            # whole vector in the same session.
            result["absent_because"] = self._absent_because(relation, pattern)
        elif (
            not matched
            and pattern is None
            and (relation in schema or relation in declared)
        ):
            # The same duty for the rest of the vocabulary, now that a bare
            # read of a declared-but-empty name answers instead of refusing.
            # A frontend relation is the input boundary's, so the true answer
            # is about this module's input, not about rules.
            result["absent_because"] = self._absent_because(relation, pattern)
        if offset:
            result["offset"] = offset
        if served < limit:
            # A cap the caller can see, because a silent one reads as the
            # relation being smaller than it is.
            result["limit_capped"] = {"asked": limit, "served": served}
        if result["truncated"]:
            # 34% of all fact reads in the archived pools were truncated and
            # nothing said how to continue, so the rest of the relation was
            # simply unreachable from this tool.
            result["next_offset"] = offset + len(window)
        if pattern is not None:
            result["where"] = [
                None if value is _ANY else display(value) for value in pattern
            ]
            result["matched_of"] = len(rows)
            if not matched:
                # A populated relation whose rows the pattern excluded is a
                # different fact from a row that was never derived, and both
                # answers in the measured incident described the second while
                # the first was what had happened.  `matched_of` carried the
                # number all along and nothing read it as evidence: 63 rows of
                # `function_parameter` and 54 of `lift_parameter_register` were
                # sitting in the knowledge base while the caller was told, in
                # one case that the producing stage had not evaluated, and in
                # the other that the relation does not exist.  Say what the
                # bound columns actually hold, because that is the one thing
                # that turns "0 matched" back into a next call.
                if rows:
                    result["pattern_missed"] = self._pattern_missed(
                        relation, rows, pattern, schema
                    )
                # The moment the question "why not?" arises is the moment a
                # specific row comes back empty, so it is answered here rather
                # than behind a tool the model has to know to reach for.  Four
                # tools shipped this session with the prompt rewritten to
                # describe them drew five calls in three hours; an answer that
                # arrives needs no adoption.
                result["absent_because"] = self._absent_because(relation, pattern)
        return result

    def _named_by_base(self, relation: str, declared: Mapping[str, list[str]]) -> dict[str, object] | None:
        """Where the current base names ``relation``: the files whose clauses or
        readers write it, else the stages that declare it; None when it does not.

        The published head, not this worker's view of it: the view moves at a
        turn boundary, and peers publish between the calls of one turn.
        """

        program = self.repository.effective_program()
        files = {clause.source for clause in program.clauses if _head_relation(clause) == relation}
        arity = program.arities.get(relation)
        for reader in program.readers:
            for name, columns in reader.relations:
                if name == relation:
                    files.add(reader.source)
                    arity = len(columns)
        if files:
            return {"written_by": sorted(files), "arity": arity}
        if relation not in declared:
            declared = self._declared_relations(program)
        if relation in declared:
            return {"declared_by": declared[relation], "arity": arity}
        return None

    def _not_in_graph(self, function: str, relation: str, named: dict, behind, pattern) -> dict[str, object]:
        """A relation the current base names and this function's graph does not hold."""

        note = self._focus_note(function)
        where = {key: value for key, value in named.items() if key != "arity"}
        result: dict[str, object] = {**note, "relation": relation, "arity": named.get("arity"),
                                     "total": None, "rows": []}
        if note.get("evaluation") == "unmeasured":
            result["absent_because"] = (
                "This function has not been evaluated. There is no derived "
                "measurement to inspect; use try_emit(functions=[...])."
            )
        elif behind is not None:
            graph, base = behind
            result["absent_because"] = {
                **where,
                "why": (
                    f"{relation!r} is in the current base, and this function's graph holds no "
                    f"relation of that name: the graph was derived from the base at sequence "
                    f"{graph}, and the base is now at sequence {base}."
                ),
                "populate_with": (
                    f'try_emit(functions=["{function}"]) derives this function from the current '
                    "base; query_facts then reads its rows"
                ),
            }
        else:
            result["total"] = 0
            result["absent_because"] = self._absent_because(relation, pattern)
        return result

    def _unknown_relation(self, relation: str, schema: Mapping[str, tuple]) -> str:
        """Name the nearest relations, with their shapes, not just the refusal.

        "unknown relation 'llvm_extract_value'" is one turn to recover from and
        says nothing about what the right name would have been; the archived
        pools spent 81 calls on guessed names.  A near miss is answered with the
        column order, so the next call is the query rather than another guess.
        """

        live = {name: arity for name, arity, _rows in self.knowledge.relations()}
        declared = self._declared_relations()
        universe = sorted(
            set(live) | set(schema) | set(declared) | set(PUBLICATIONS)
        )
        near = difflib.get_close_matches(relation, universe, n=6, cutoff=0.5)
        message = f"unknown relation {relation!r}"
        if not near:
            return (
                message
                + "; query_facts() with no relation lists everything that holds "
                "rows and everything declared or published that does not"
            )
        described: list[str] = []
        for name in near:
            if name in schema:
                described.append(f"{name}({', '.join(schema[name])})")
            elif name in PUBLICATIONS:
                described.append(
                    f"{name}({', '.join(PUBLICATIONS[name])}, published "
                    f"by {_publisher(name)})"
                )
            elif name in live:
                described.append(f"{name}/{live[name]}")
            else:
                described.append(f"{name} (declared by {declared[name]!r}, no rows)")
        return (
            message
            + "; the nearest names are "
            + "; ".join(described)
            + ". A relation with no rows is not an error to read -- pass where= "
            "and you get absent_because instead of this refusal."
        )

    def _where_pattern(self, where: object):
        """Validate a positional match pattern; ``None`` entries mean any."""

        if where is None:
            return None
        if isinstance(where, (str, bytes)) or not isinstance(where, Sequence):
            raise LLMError(
                "where must be a list of values, one per column, with null for "
                "any; it is positional, not a mapping"
            )
        pattern = tuple(_ANY if value is None else value for value in where)
        if not pattern:
            raise LLMError("where needs at least one column")
        if all(value is _ANY for value in pattern):
            raise LLMError(
                "where binds no column, so it selects the whole relation; drop "
                "it, or bind the column you are asking about"
            )
        return pattern

    _PATTERN_MISSED_SAMPLE = 8

    def _pattern_missed(self, relation: str, rows, pattern, schema) -> dict:
        """What the bound columns hold, when the relation holds rows and the
        pattern matched none of them.

        This is deliberately about the caller's pattern and not about
        derivation.  ``_absent_because`` still runs and still answers the
        "why was this never derived" question it was built for -- the dropped
        `type` edge that cost eight workers an hour is exactly that question
        and this block would not have helped it.  What this adds is the case
        where the rows are right there: the caller bound a column to a value
        the relation does not contain, and one look at the values it does
        contain ends the search.

        Bounded at a sample per column with the exact distinct count beside
        it, for the reason the 9,101 clang diagnostics were bounded: a value
        list long enough to be complete is a value list nobody reads, and
        8,901 copies of one sentence were never information.
        """

        columns = list(schema.get(relation) or PUBLICATIONS.get(relation) or [])
        observed: dict[str, object] = {}
        for index, want in enumerate(pattern):
            if want is _ANY:
                # Only the columns the caller BOUND can be the ones it got
                # wrong; dumping the open ones would bury them.
                continue
            seen: list = []
            distinct = set()
            for row in rows:
                if index >= len(row):
                    continue
                value = display(row[index])
                key = str(value)
                if key in distinct:
                    continue
                distinct.add(key)
                if len(seen) < self._PATTERN_MISSED_SAMPLE:
                    seen.append(value)
            name = columns[index] if index < len(columns) else f"column {index}"
            entry: dict[str, object] = {
                "you_asked": display(want),
                "values": seen,
                "distinct": len(distinct),
            }
            if len(distinct) > len(seen):
                entry["sampled"] = (
                    f"{len(seen)} of {len(distinct)} distinct values; bind "
                    "another column or read the relation with no where= to see "
                    "the rest"
                )
            observed[name] = entry
        return {
            "relation_rows": len(rows),
            "why": (
                f"{relation!r} holds {len(rows)} row(s) and your where= matched "
                "none of them, so this is a pattern that did not match rather "
                "than a row that was never derived. The values below are what "
                "the columns you bound actually contain."
            ),
            "observed": observed,
        }

    def _evidence_program(self):
        measured = self.evaluation
        if measured is not None:
            return self.repository.effective_snapshot(at=measured.sequence)[1]
        return self.overlay.program

    def _absent_because(self, relation: str, pattern) -> object:
        """Per producing rule, the premise that eliminated every solution.

        ``trace_fact`` walks facts that exist.  A row that was never derived has
        no id and no derivation, so the question "why is this edge missing" had
        no tool at all -- which is what left eight workers grinding for an hour
        on one dropped `type` edge.  The evaluator has answered it since it was
        written; nothing exposed it.
        """

        if relation in PUBLICATIONS:
            # "Nothing derives it" is a dead end when trusted code publishes it
            # -- the second instance of the lesson `c_ast_edge` already taught.
            # These two are measured by the printer after the fixed point and
            # the spelling have run, so no clause has the head and
            # `validate_publications` refuses one that tries.  The flat answer
            # was literally true and read as "this relation does not exist",
            # which is the opposite of the truth: it exists, it is published
            # every time an emission succeeds, and it is the only queryable
            # record of what the run's own output cost.
            columns = ", ".join(PUBLICATIONS[relation])
            return {
                "published_by": "emission",
                "columns": list(PUBLICATIONS[relation]),
                "why": (
                    f"no rule has {relation!r} as its head, and none can: "
                    f"the graph printer measures it after the Datalog fixed point and "
                    "the spelling have run, so staging "
                    "refuses a clause that derives or states one. There is no "
                    "premise to blame because the relation is not written by a "
                    "clause. It is empty here only when the most recent "
                    "evaluation spelled no C -- a failed emission publishes no "
                    "measurement of a program it never wrote."
                ),
                "populate_with": (
                    "try_emit (or check) -- the rows land from that run's "
                    "emission and query_facts then reads them like any other "
                    "relation, with trace_fact walking a located count into the "
                    "rows that spelled its line"
                ),
                "shape": f"{relation}({columns})",
                "also_returned_by": (
                    "check and try_emit carry the same totals in their "
                    "emit_count block, so a query is for locating a cost, not "
                    "for learning the score"
                ),
            }
        program = self._evidence_program()
        for reader in program.readers:
            columns = dict(reader.relations).get(relation)
            if columns is None:
                continue
            held = len(self.knowledge.rows(relation))
            focused = self.focused_run()
            diagnostics = (getattr(focused, 'reader_diagnostics', ())
                           if focused is not None else
                           getattr(self.current_decompiler, 'reader_diagnostics', ()))
            receipt = next((r for r in diagnostics if r.get('reader') == reader.identifier), None)
            returned = receipt.get('row_counts', {}).get(relation) if receipt else None
            return dict(published_by='input_loader', reader_id=reader.identifier, source=reader.source,
                        columns=list(columns), revision=program.revision, rows_held=held,
                        rows_returned_by_loader=returned,
                        loader_receipt=receipt,
                        why=('The filter matched none of the loaded rows.' if held else
                             'The loader completed and returned no rows of this relation.' if returned == 0 else
                             'The loader returned rows, but they were not installed in this reading\'s input graph.'
                             if returned is not None else
                             'This loader failed; its diagnostic receipt is attached.'
                             if receipt and receipt.get('status') == 'failed' else
                             'No rows are held. This reading has no completion receipt for the loader; '
                             'it does not establish whether the loader ran or failed.'),
                        inspection='load_input or inspect_pipeline returns loader diagnostics at the requested revision')
        from ...engine import assemble_pipeline
        for stage in assemble_pipeline(program):
            step = stage.substep
            if step is not None and step.control == 'imperative' and relation in step.outputs:
                return dict(published_by=stage.name, control='imperative', revision=program.revision,
                            rows_held=len(self.knowledge.rows(relation)),
                            why='This relation is produced by the declared imperative implementation, not a Datalog head. '
                                'Zero matching rows alone does not identify a failed branch or missing input.',
                            inspection=dict(tool='inspect_pipeline', stage=stage.name),
                            implementation=f'interfaces/{stage.name}.yaml')
        schema = fact_schema()
        if relation in schema:
            # Third instance of the lesson `c_ast_edge` and `emit_count` each
            # taught: "nothing derives it" is a dead end when something other
            # than a clause publishes it.  A `lift_*` or `llvm_*` relation is
            # the frontend's, so no rule has its head and none can -- and the
            # fallback at the bottom of this method said exactly that, in the
            # vocabulary of a misspelled name: "no rule anywhere produces
            # 'lift_parameter_register' ... Check the name against read_rules".
            # Measured live on the `test` pool 2026-08-27, turn 7: the relation
            # held 54 rows at that moment, the caller's `where` matched none of
            # them, and the answer it was handed described a relation that does
            # not exist.  It is the register-file layer -- the largest single
            # item between that base and the bar -- and this file already
            # records a session abandoning that exact layer over that exact
            # name.
            #
            # query_facts answered this correctly for a BARE read and fell
            # through to the rule vocabulary the moment a `where` was bound,
            # which is precisely when the caller is closest to using the
            # relation.  The answer lives here now and the bare path calls it,
            # so there is one copy rather than two.
            held = len(self.knowledge.rows(relation))
            why = (
                f"{relation!r} is input-boundary vocabulary: the frontend "
                "publishes it and no clause may derive it, so there is no "
                "premise to blame and no rule to edit. A body goal may READ it "
                "wherever the substep's merged interface declares it as an "
                "input."
            )
            if held:
                # The relation is NOT empty, and saying it were would be the
                # same wrong-vocabulary failure one layer down: the caller's
                # pattern excluded rows that are sitting right there.
                # `pattern_missed` carries the values; this says which
                # question the caller is actually asking.
                why += (
                    f" It is not empty -- it holds {held} row(s) -- so what "
                    "matched nothing is your where=, not the frontend."
                )
            else:
                why += (
                    " It is empty because this module's input never produced "
                    "a row of it -- binary_* relations, for example, come from "
                    "an ELF image, and a .ll input has none."
                )
            return {
                "published_by": "frontend",
                "columns": list(schema[relation]),
                "rows_held": held,
                "why": why,
                "shape": f"{relation}({', '.join(schema[relation])})",
                "check_interface": (
                    "read_rules gives each stage's contract; a lift_* grant is "
                    "declared in the frontend's own *-stages.yaml beside the "
                    "lifter that invents the relation"
                ),
            }
        runtimes = getattr(self.current_decompiler.engine, "_runtimes", None)
        if not runtimes:
            if self.evaluation is not None and self.evaluation.draw:
                # A draw is one engine per function, fanned out over threads and
                # discarded when the function is done, so no single engine holds
                # the state a why-not walk needs.  Saying "this run has not
                # evaluated yet" here would be false: it evaluated 130 times.
                return {
                    "why": (
                        f"{relation!r} has producing rules, but the why-not walk "
                        "needs the evaluator state of ONE program and this draw "
                        "ran separate input programs, each discarded when its "
                        "function finished."
                    ),
                    "what_is_available": (
                        "the rows themselves, per function: query_facts(..., "
                        "function=NAME) reads that function's own base, and "
                        "read_rules annotates each clause with `derived` -- the "
                        "rows it derived summed over the draw, which is 0 for a "
                        "clause that never fired anywhere."
                    ),
                }
            return "this run has not evaluated yet, so there is nothing to explain"
        reports: list[dict[str, object]] = []
        unevaluated: list[str] = []
        for runtime in runtimes:
            rules = [
                rule
                for rule in runtime.stage.program.rules
                if rule.head.relation == relation
            ]
            if not rules:
                continue
            evaluator = getattr(runtime, "_evaluator", None)
            backend = getattr(evaluator, "_backend", None)
            why = getattr(backend, "why_not", None)
            if not callable(why):
                unevaluated.append(runtime.stage.name or "base")
                continue
            for rule in rules:
                binding = tuple(
                    WHY_UNBOUND if value is _ANY else value
                    for value in _fit(pattern, len(rule.head.terms))
                )
                try:
                    report = dict(why(rule.identifier, binding))
                except EngineError as error:
                    report = {"rule_id": rule.identifier, "error": str(error)}
                report["substep"] = runtime.stage.name or "base"
                report["rule"] = _rule_snapshot(rule)
                reports.append(report)
        if not reports:
            if unevaluated:
                return (
                    f"{relation!r} is produced in {unevaluated!r}, which did not "
                    "evaluate in this run (it failed earlier or was served from "
                    "the stage cache), so there is no state to explain it from"
                )
            # No rule has this head -- but that is not the same as nothing
            # producing the relation.  `c_ast` and `c_ast_edge` are published by
            # trusted run control out of a stage's converged state, so the bare
            # answer "nothing derives it, there is no premise to blame" was
            # literally true and a dead end: it was returned to all 14 queries
            # about `c_ast_edge`, which is the relation the whole pool was
            # blocked on (2026-08-23).  Say who publishes it and name the heads
            # that stage's rules actually do derive, which is the thing the
            # caller can go and edit.
            for runtime in runtimes:
                step = getattr(runtime.stage, "substep", None)
                if step is None:
                    continue
                if relation not in set(step.publishes) | set(step.outputs):
                    continue
                derived = sorted({
                    rule.head.relation for rule in runtime.stage.program.rules
                })
                stage = runtime.stage.name or "base"
                return {
                    "published_by": stage,
                    "why": (
                        f"no rule has {relation!r} as its head, and none is "
                        f"expected to: the {stage!r} stage declares it as an "
                        "output and trusted run control publishes it from that "
                        "stage's converged state. There is no premise to blame "
                        "because the relation is not written by a clause."
                    ),
                    "edit_these_instead": derived,
                    "stage_derives": len(derived),
                    "read_guidance": stage,
                }
            return (
                f"no rule anywhere produces {relation!r}, and no stage declares "
                "it as an output; nothing derives it, so there is no premise to "
                "blame. Check the name against read_rules"
            )
        return reports

    def _unknown_fact_note(self, fact_id: str, focused: str) -> str:
        """Say whose program a fact id that did not resolve belongs to.

        Fact ids are minted per function program (``rlcrafter/pipeline/perfunction.py``) and
        ``trace_fact`` answers from the focused function's knowledge base
        alone, so an id the check's own issue cited resolves only with
        ``function=`` naming the function that issue was about.  The engine's
        bare "unknown fact id" reached workers seven times in one job
        (2026-09-08, five workers across three pools): the ids were real and
        quoted from the check's issues, the calls named no function or the
        wrong one, and each answer named neither the program it had searched
        nor the one to ask -- a turn lost per call.
        """

        runs = getattr(self, "function_runs", None) or {}
        holders = []
        for name, run in runs.items():
            if name == focused:
                continue
            base = getattr(run, "facts", None)
            if base is None:
                result = getattr(run, "result", None)
                base = getattr(result, "knowledge", None)
            reference = getattr(base, "reference", None)
            if reference is not None and reference(fact_id) is not None:
                holders.append(name)
        searched = f"function {focused!r}'s program" if focused else "the last whole run"
        if holders:
            return (
                f"{fact_id!r} is not a row of {searched}; it is a row of "
                f"{holders[0]!r}'s. Fact ids are scoped to an ELF program: pass "
                f"function={holders[0]!r} to trace it there."
            )
        return (
            f"{fact_id!r} is not a row of {searched}, nor of the programs behind "
            f"this draw's {len(runs)} labels. Fact ids are scoped to an ELF "
            "program and live only as long as the draw that retained them: a "
            "scoped try_emit replaces the draw, after which the ids "
            "an earlier check cited are gone. Re-run a draw that includes the "
            "function the issue named, then trace with function= set to it."
        )

    def trace_fact(
        self,
        fact_id: str = "",
        line: int = 0,
        max_depth: int = get_limit("feedback.trace_depth"),
        max_derivations: int = get_limit("feedback.trace_derivations"),
        function: object = None,
    ) -> dict[str, object]:
        if bool(fact_id) == bool(line):
            raise LLMError("give exactly one of fact_id or line")
        # `line` is a line of ONE function's C, because that is what read_rust
        # numbers now; `function` says whose, and the answer repeats it.
        focused = self.focus_on(function)
        if fact_id and not isinstance(fact_id, str):
            raise LLMError("fact_id must be a string")
        if line and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise LLMError("line must be a positive integer")
        if fact_id:
            try:
                trace = self.knowledge.trace(
                    fact_id,
                    max_depth=max_depth,
                    max_derivations=max_derivations,
                )
            except EngineError as error:
                if "unknown fact id" not in str(error):
                    raise
                raise LLMError(self._unknown_fact_note(fact_id, focused)) from error
        else:
            # The same emission read_rust numbers.  These two read different
            # results for a while -- read_rust preferred a pending dry run and
            # this took the last check -- so a line number copied straight out
            # of one traced a different line of the other, silently.  Under
            # the per-function split that emission is the FOCUSED function's
            # own (read_rust numbers one function's C), except while a dry run is
            # current -- the same precedence state.knowledge applies.
            # The same emission read_rust numbers.  These two read different
            # results for a while -- read_rust preferred a pending dry run and
            # this took the last check -- so a line number copied straight out
            # of one traced a different line of the other, silently.  Under the
            # per-function split that emission is the FOCUSED function's own
            # (read_rust(function=) numbers one function's C), and the current
            # emission is whichever tool spelled last, trial included.
            emitted = None
            if self.evaluation is not None and self.evaluation.draw:
                run = self.focused_run()
                emitted = run.result if run is not None else None
            if emitted is None:
                current = self.current_emission
                emitted = current.result if current is not None else None
            if emitted is None:
                raise LLMError("the current candidate has no emitted C to trace")
            lines = emitted.c_source.splitlines()
            if line > len(lines):
                raise LLMError(
                    f"C line {line} is outside the {len(lines)}-line output"
                )
            contributors = []
            seen: set[str] = set()
            for at, start, position, relation, row in emitted.c_lines:
                if at != line:
                    continue
                identifier = self.knowledge.identifier(relation, tuple(row))
                if identifier is None:
                    matches = [
                        candidate
                        for candidate in self.knowledge.rows(relation)
                        if len(candidate) > len(row)
                        and candidate[-len(row) :] == tuple(row)
                    ]
                    if len(matches) == 1:
                        identifier = self.knowledge.identifier(relation, matches[0])
                item: dict[str, object] = {
                    "position": position,
                    "element_line": start,
                    "relation": relation,
                    "values": [display(value) for value in row],
                    "fact_id": identifier,
                }
                if identifier is not None and identifier not in seen:
                    seen.add(identifier)
                    item["trace"] = self.knowledge.trace(
                        identifier,
                        max_depth=max_depth,
                        max_derivations=max_derivations,
                    )
                contributors.append(item)
            placements = [
                {
                    "element_line": start,
                    "values": [display(value) for value in row],
                }
                for at, start, row in emitted.c_placements
                if at == line
            ]
            trace = {
                "line": line,
                "text": lines[line - 1],
                "contributors": contributors,
                "placements": placements,
            }
        trace = _model_trace(trace)
        assert isinstance(trace, dict)
        rule_ids: set[str] = set()

        def collect(value: object) -> None:
            if isinstance(value, dict):
                rule_id = value.get("rule_id")
                if isinstance(rule_id, str) and rule_id:
                    rule_ids.add(rule_id)
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(trace)
        trace["rules"] = {
            identifier: _rule_snapshot(clause)
            for identifier in sorted(rule_ids)
            if (clause := self.overlay.program.clause(identifier)) is not None
        }
        return trace

    def _yield_annotation(self, pipeline):
        """Per clause, what it landed and who reads it -- or None before a run.

        Two numbers, because a dead clause fails in two different ways and the
        run was blind to both.  ``derived`` is rows this clause actually landed
        in the most recent evaluation: zero after a full run is the signal the
        pool never had -- the archived base solved back-edge detection three
        times, armed a ``while``-builder that could not fire, and nothing
        distinguished it from a working clause; zero ``query_facts`` calls in the
        whole run ever asked whether its trigger relation held rows.
        ``head_read_by`` is static and answers the other half: a clause that
        derives rows nothing consumes cannot reach emitted C either.

        ``derived_held_out`` is the third failure mode, from the pool's shared
        memo of its last judged run: rows the same rule landed over functions
        no worker has seen.  Rows here beside zero there is the enumeration
        shape -- a clause fitted to the visible sample -- which neither of the
        other two numbers can show, because a fitted clause fires perfectly on
        the sample it was fitted to.

        The annotation carries the sequence its evaluation ran at, because the
        base moves under a reader: a count measured three peer operations ago
        describes a program nobody now holds.
        """

        held_out = self._held_out_derived.read()
        held_counts: Mapping[str, int] = (
            held_out["counts"] if held_out is not None else {}  # type: ignore[assignment]
        )
        measured = self.evaluation
        # A fanned-out draw has no single evaluating engine, so the counts are
        # summed across the function programs and travel on the evaluation
        # itself.  Read off an engine after the draw they saw only whichever
        # function each thread ran last, which annotates every clause that
        # fired on the other 129 as `derived: 0` -- "this clause is dead".
        # None, not {}, when the evaluation kept no counts: a `derived: 0`
        # written for an uncounted clause says "this clause never fired",
        # which is an attribution nobody measured.  Absent says "uncounted".
        derived: Mapping[str, int] | None = (
            measured.derived if measured is not None else None
        )
        read_by = _head_read_by(self.overlay.program)
        published: set[str] = set()
        controlled: set[str] = set()
        for stage in pipeline:
            step = stage.substep
            if step is None:
                continue
            published.update(step.publishes)
            published.update(step.outputs)
            controlled.update(step.controls)

        def annotate(clause) -> dict[str, object]:
            extra: dict[str, object] = {}
            # Rules only.  A ground fact lands its one row by being present, so
            # a `derived: 0` beside it would name a failure mode it does not
            # have -- and the counters are per rule state, which a fact has
            # none of.
            if derived is not None and hasattr(clause, "head"):
                extra["derived"] = int(derived.get(clause.identifier, 0))
            # Absent rather than zero for a rule the memo has no entry for: it
            # was added after the last judged run, which is "not yet measured",
            # not "landed nothing".
            if hasattr(clause, "head") and clause.identifier in held_counts:
                extra["derived_held_out"] = int(held_counts[clause.identifier])
            count = read_by.get(clause.identifier)
            if count is not None:
                extra["head_read_by"] = count
                if not count:
                    # Two heads that no clause reads and that are not dead, both
                    # read off the stage's own declaration: a declared output is
                    # published by trusted run control out of the converged
                    # state, and a declared control is trusted code's seed.
                    # Anything else is left unannotated -- a stage whose run
                    # drives a fixpoint also reads rows nothing declares, and
                    # asserting deadness there would be a guess.
                    relation = _head_relation(clause)
                    if relation in published:
                        extra["head_is_stage_output"] = True
                    elif relation in controlled:
                        extra["head_is_stage_control"] = True
            return extra

        return annotate, measured, held_out
