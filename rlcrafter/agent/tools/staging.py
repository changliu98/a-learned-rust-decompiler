from __future__ import annotations

import re
from typing import Mapping, Sequence
from ..errors import LLMError
from ..memo import _ordinal
from ...engine import EngineError, assemble_pipeline, load_program_sources
from ...engine.engine import CODE_OPEN, FunctionClause, ReaderClause
from ...input_kind import BASE_STAGE, READER_SOURCE
from ...rulebase.overlay import (
    RuleOverlayError,
    build_removal_edit,
    build_rule_edit,
    build_substep_edit,
    doc_lines,
    reader_block,
)
from ...steps import (
    PASSES,
    PHASES,
    STEP_PHASE,
    SubstepError,
    apply_interface_patch,
    declared_documents,
    interface_step,
    interface_changes,
    patch_document,
)


# What a Datalog clause never opens with and a Rust function may: an
# attribute, `pub fn`, `fn name(`, a `use path;`, a typed `const`/`static`.
# A clause opens with its head atom, so a relation named `const` or `use`
# (`const(X) :- ...`) matches none of these.  Used only to say "this is Rust,
# which the rule base does not take" instead of "unexpected 'pub'".
_RUST_OPENING = re.compile(
    r"^\s*(?:#\[|pub\s+fn\b|fn\s+[A-Za-z_]\w*\s*[(<]|use\s+[\w:]+\s*;"
    r"|(?:const|static)\s+[A-Za-z_]\w*\s*:)"
)

# The refusal's second sentence wherever Rust rule code arrives (DESIGN 20.215).
_NO_RUST = (
    "The rule base's implementation languages are Datalog and Python: write the "
    "computation as Datalog clauses or in a Python relation pass"
)
_ENTRY_FIELDS = (
    "operation, substep, file, rule_id, source, expect_sequence -- "
    "and, for operation='substep' (a creation) or 'interface' (a change), "
    "phase, guideline, inputs, outputs, vocabulary, control, with name as "
    "another spelling of substep"
)
_ENTRY_KEYS = frozenset(
    {
        "operation",
        "substep",
        "name",
        "file",
        "rule_id",
        "source",
        "expect_sequence",
        "phase",
        "guideline",
        "inputs",
        "outputs",
        "vocabulary",
        "control",
        "pass",
        "implementation",
    }
)
# What an interface entry may carry besides its substep: the declaration's
# own fields, the same ones add_step takes.
_DECLARATION_KEYS = ("phase", "pass", "guideline", "inputs", "outputs", "vocabulary", "control", "implementation")
# The operation kinds an entry may name, and what each one is.
_OPERATIONS = ("add", "edit", "delete", "interface", "substep", "remove_substep")


def _past(operation: object) -> str:
    """The operation as a past participle, for a refusal that reads as a sentence."""

    word = str(operation or "change")
    return {"delete": "deleted", "replace": "replaced", "edit": "edited", "add": "added"}.get(word, word + "ed")


def _kind(edit) -> str:
    """What an operation is, in the words the tools take: an interface
    operation that creates a substep is 'substep', one that removes it
    'remove_substep'."""

    operation = getattr(edit, "operation", "")
    if operation != "interface":
        return operation
    source = getattr(edit, "source", "")
    if source.strip() == "removed: true":
        return "remove_substep"
    if any(line.startswith(("phase:", "pass:")) for line in source.splitlines()):
        return "substep"
    return "interface"


class StagingTools:
    """Atomic native edits of learned stages, source files and clauses."""

    def edit_pipeline(self, files, expect_sequence, preview=False, functions=None):
        from ...native_edit import edit_pipeline
        names = self._scoped_names(functions)
        before_sequence, before = self.repository.effective_snapshot()
        result = edit_pipeline(self.repository, files=files, expect_sequence=expect_sequence, preview=preview)
        if result['published']:
            _, after = self.repository.effective_snapshot(at=result['sequence'])
            self.overlay.rebase(after)
            result['interface_changes'] = interface_changes(before, after)
            try:
                self._feedback_publication(before_sequence, before, result['sequence'], after, names)
            except Exception as error:
                result['feedback_error'] = f'{type(error).__name__}: {error}'
        return result

    def _declared_substeps(self) -> dict[str, str]:
        """Declared stage -> its phase in the current published rule base."""

        sources = {
            file: text
            for file, text in self.overlay.program.sources.items()
            if interface_step(file) is not None
        }
        try:
            documents = declared_documents(sources)
        except SubstepError:
            return {}
        return {name: str(document.get("step") or (STEP_PHASE if document.get("pass") else ""))
                for name, document in documents.items()}

    def _rule_file(self, substep: str, known: Mapping[str, str] | None = None) -> str:
        if not isinstance(substep, str) or not substep:
            raise LLMError(
                "substep must name a declared substep (read_rules lists them; "
                "add_step declares one)"
            )
        names = set(known) if known is not None else {
            stage.name for stage in assemble_pipeline(self.overlay.program) if stage.name
        }
        if substep == "base" and not BASE_STAGE:
            raise LLMError(
                "there is no base stage: every clause files under a declared "
                "substep, and a helper lives in the substep of the clause that "
                "reads it, private to that substep. Name that substep"
                + (f", one of {sorted(names)!r}" if names else "; none is declared yet, and add_step declares one")
            )
        if substep != "base" and substep not in names:
            available = [*(["base"] if BASE_STAGE else []), *sorted(names)]
            raise LLMError(
                f"unknown substep {substep!r}; the declared substeps are "
                f"{available!r}. add_step declares a new one, or an "
                "operation='substep' entry earlier in the same batch"
            )
        return "90_llm.dl" if substep == "base" else f"{substep}.90_llm.dl"

    def _file_for_add(self, source: str) -> str:
        """Route an independent loader or infer a clause's stage from its head."""

        try:
            parsed = load_program_sources({"edit.dl": source})
        except EngineError as error:
            raise LLMError(str(error)) from error
        if len(parsed.items) != 1:
            raise LLMError("an edit must contain exactly one Datalog clause")
        clause = parsed.items[0]
        if isinstance(clause, ReaderClause):
            return READER_SOURCE
        if isinstance(clause, FunctionClause):
            # A function belongs to no relation's owner; without a named
            # substep it lands in the uncontracted base, callable everywhere.
            return "90_llm.dl"
        relation = (
            clause.head.relation if hasattr(clause, "head") else clause.relation
        )
        stages = assemble_pipeline(self.overlay.program)
        for stage in stages:
            if stage.substep is not None and relation in stage.substep.outputs:
                return f"{stage.name}.90_llm.dl"
        for stage in stages:
            if any(
                (
                    item.head.relation
                    if hasattr(item, "head")
                    else item.atom.relation
                )
                == relation
                for item in stage.program.clauses
            ):
                return f"{stage.name}.90_llm.dl" if stage.name else "90_llm.dl"
        return "90_llm.dl"

    def _stale_rule_fate(self, rule_id: str) -> str:
        """What the shared log did to an id the base no longer holds.

        The refusal used to answer with the first twelve *alphabetically
        sorted* clause ids of a ~1000-clause base.  Rule ids are content
        hashes, so that slice is unrelated to the id asked about by
        construction -- it is a dozen tokens of noise where the one useful
        sentence was already on disk.  Measured on the oxbeta pool 2026-08-24:
        worker_04 and worker_05 hit the identical stale id seven seconds apart
        and were each handed the same unrelated list; the log said
        ``worker_01 delete`` at sequence 1708, which is the whole answer and
        names the peer to talk to.
        """

        try:
            entries = self.repository.entries()
        except Exception:  # the log is evidence, never a second failure path
            return ""
        for entry in reversed(entries):
            if entry.edit.rule_id != rule_id and entry.rule_id != rule_id:
                continue
            who = entry.track
            mine = " (your own)" if who == self.repository.track else ""
            if entry.edit.operation == "delete":
                return (
                    f"; {who}{mine} deleted it at sequence {entry.sequence}, so "
                    f"there is nothing to edit -- stage an add if you want it back"
                )
            return (
                f"; {who}{mine} last {_past(entry.edit.operation)} it at sequence "
                f"{entry.sequence}, and an edit republishes a clause under a new "
                f"id -- read_rules(substep=...) has the current one"
            )
        return (
            "; the shared log has no operation naming it, so it was never a "
            "clause of this base -- read_rules(substep=...) to get an id that is"
        )

    def _explain_overlay_error(self, error: Exception) -> str:
        """Replace the overlay's id-list suffix with what the log knows.

        ``rule_overlay`` is trusted code below the repository and has only the
        program in hand, so the best it can say is "current ids include" -- the
        alphabetical slice this class's ``_stale_rule_fate`` docstring records
        as noise.  The log is one level up, here, so the substitution happens
        where the evidence is rather than by passing a repository down into the
        validator.
        """

        text = str(error)
        match = re.search(r"unknown or stale rule id '([^']+)'", text)
        if match is None:
            return text
        text = re.sub(r"; current ids include \[[^\]]*\]", "", text)
        return text + self._stale_rule_fate(match.group(1))

    def _rule_substep(self, rule_id: str) -> str:
        if not isinstance(rule_id, str) or not rule_id:
            raise LLMError("an edited or deleted rule needs a rule id")
        clause = self.overlay.program.clause(rule_id)
        if clause is None:
            raise LLMError(
                f"unknown or stale rule id {rule_id!r}{self._stale_rule_fate(rule_id)}"
            )
        for stage in assemble_pipeline(self.overlay.program):
            if any(item.identifier == rule_id for item in stage.program.items):
                return stage.name or "base"
        raise LLMError(f"rule {rule_id!r} is not assigned to a substep")

    def _check_rule_substep(self, rule_id: str, substep: str) -> None:
        actual = self._rule_substep(rule_id)
        if actual != substep:
            raise LLMError(
                f"rule {rule_id!r} belongs to substep {actual!r}, not {substep!r}"
            )

    def _refuse_if_moved(self, expect_sequence: object, rule_id: str) -> None:
        """Refuse when a peer touched this clause since ``expect_sequence``.

        Without this an edit written against a clause a peer had already
        rewritten simply overwrote theirs -- validly, because the text still
        applied -- and neither worker learned that they disagreed.  The refusal
        hands back the competing operation so the next attempt reconciles with
        it instead of racing it again.

        **This read is not the authority.**  It happens before the append and
        outside the pool lock, so a peer landing in the window between the two
        was not seen here at all; `RuleRepository.extend` re-checks the same
        pairs against the entries it re-reads under the lock and raises the same
        sentence.  What this buys is an earlier refusal off an already-cached
        read, and the validation of `expect_sequence` itself, before the batch
        is built.
        """

        try:
            start = int(expect_sequence)
        except (TypeError, ValueError):
            raise LLMError(
                "expect_sequence must be a staged_rules sequence number, "
                f"not {expect_sequence!r}"
            ) from None
        if not rule_id:
            return
        competing = [
            entry
            for entry in self.repository.entries()
            if entry.sequence > start
            and entry.edit.rule_id == rule_id
            and entry.track != self.track
        ]
        if not competing:
            return
        latest = competing[-1]
        raise LLMError(
            f"clause {rule_id} was {_past(latest.edit.operation)} by {latest.track} at "
            f"sequence {latest.sequence}, after the sequence {start} you wrote "
            f"against. Theirs is now the base: "
            f"{latest.edit.source or '(deleted)'}\n"
            "Read it, then restage against the current text rather than over it."
        )

    def _build_edit(self, operation, substep, rule_id, source, entry=None, known=None):
        """Resolve an operation to a validated edit and the substep it lands in.

        ``entry`` is the whole batch entry, for the declaration fields a
        ``substep`` or ``interface`` entry carries; ``known`` maps every
        substep declared so far -- the published base and
        the earlier entries of this batch -- to its step.
        """

        entry = entry if entry is not None else {}
        if known is None:
            known = self._declared_substeps()
        given = {
            key: entry[key]
            for key in _DECLARATION_KEYS
            if key in entry and entry[key] is not None
        }
        if operation not in _OPERATIONS:
            raise LLMError(
                f"operation {operation!r} is not one an entry takes; the "
                f"operations are {', '.join(_OPERATIONS)}"
            )
        if operation == "substep":
            if rule_id or source:
                raise LLMError(
                    "a substep entry declares a stage: it takes substep (its "
                    "name), phase, guideline, inputs, outputs, vocabulary and "
                    "control, and no rule_id or source"
                )
            if not substep:
                raise LLMError("a substep entry needs substep=<the new substep's name>")
            if substep in known:
                raise LLMError(
                    f"stage {substep!r} already exists in phase {known[substep]!r}; "
                    "edit_step changes it and delete_step removes it"
                )
            if given.get("pass") in PASSES:
                from ...rulebase.optimization import document
                try:
                    if set(given) != {"pass", "guideline", "implementation"}:
                        raise SubstepError("a reconstruction step's creation takes pass, guideline and implementation; "
                                           "its bindings declare its inputs/outputs")
                    return build_rule_edit(operation="interface", file=f"interfaces/{substep}.yaml",
                                           source=document(guideline=given['guideline'], implementation=given['implementation'])), substep
                except (SubstepError, RuleOverlayError) as error:
                    raise LLMError(str(error)) from None
            if "phase" in given:
                given["step"] = given.pop("phase")
            missing = [shown for key, shown in (("step", "phase"), ("guideline", "guideline")) if not given.get(key)]
            if missing:
                raise LLMError(
                    f"stage {substep!r} needs {' and '.join(missing)}: phase is "
                    f"one of {', '.join(PHASES)} (contracts/resolve.yaml), and the guideline says what "
                    "the stage computes"
                )
            try:
                return build_substep_edit(
                    name=substep,
                    step=str(given["step"]),
                    guideline=str(given["guideline"]),
                    inputs=given.get("inputs"),
                    outputs=given.get("outputs"),
                    vocabulary=given.get("vocabulary"),
                    control=str(given.get("control") or ""),
                    implementation=given.get('implementation'),
                ), substep
            except RuleOverlayError as error:
                raise LLMError(str(error)) from error
        if operation == "remove_substep":
            if rule_id or source or given:
                raise LLMError(
                    "a remove_substep entry names the substep and nothing else"
                )
            if not substep:
                raise LLMError("a remove_substep entry needs substep=<its name>")
            if substep not in known:
                raise LLMError(
                    f"there is no substep {substep!r} to remove; the declared "
                    f"substeps are {sorted(known)!r}"
                )
            return build_removal_edit(substep), substep
        if operation == "interface":
            self._rule_file(substep, known)  # an existing declared substep
            if substep == "base":
                raise LLMError("the uncontracted base has no editable interface")
            if "phase" in given or "pass" in given:
                raise LLMError(
                    f"stage {substep!r} stays in phase {known.get(substep)!r}: a "
                    "phase is fixed at creation, and moving a stage is "
                    "delete_step plus add_step"
                )
            if given and source:
                raise LLMError(
                    "an interface change takes source=<YAML> or the fields "
                    "themselves (inputs, outputs, vocabulary, guideline, "
                    "control), not both"
                )
            if given:
                try:
                    source = patch_document(given)
                except SubstepError as error:
                    raise LLMError(f"substep {substep!r}: {error}") from error
            return build_rule_edit(
                operation="interface", file=f"interfaces/{substep}.yaml",
                source=source, rule_id=rule_id,
            ), substep
        if given:
            raise LLMError(
                f"{', '.join(sorted(given))} "
                f"{'belongs' if len(given) == 1 else 'belong'} to a substep or "
                f"interface entry; an operation={operation!r} entry is one "
                "clause, and takes substep, rule_id and source (or function)"
            )
        previous = self.overlay.program.clause(rule_id) if rule_id else None
        parsed = load_program_sources({'edit.dl': source}) if operation != 'delete' else None
        is_reader = isinstance(previous, ReaderClause) or bool(parsed and parsed.readers)
        if is_reader:
            if substep:
                raise LLMError('reader loaders are independent inputs; omit substep and declare their relations '
                               'in each consuming stage\'s inputs')
            if previous is not None and not isinstance(previous, ReaderClause):
                raise LLMError('a reader edit must name a reader: identity; it cannot replace a stage clause')
            if operation != 'delete' and (len(parsed.items) != 1 or not parsed.readers):
                raise LLMError('one reader edit contains exactly one Python reader block')
            return build_rule_edit(operation=operation, rule_id=rule_id,
                                   file=READER_SOURCE if operation == 'add' else '', source=source), ''
        if substep:
            file = self._rule_file(substep, known)
        elif operation == "add":
            file = self._file_for_add(source)
            substep = "base" if file == "90_llm.dl" else file.split(".", 1)[0]
        else:
            substep = self._rule_substep(rule_id)
            file = self._rule_file(substep, known)
        if operation in {"edit", "delete"}:
            self._check_rule_substep(rule_id, substep)
        edit = build_rule_edit(
            operation=operation,
            rule_id=rule_id,
            file=file if operation == "add" else "",
            source=source,
        )
        return edit, substep

    def edit_step(
        self,
        name: str = "",
        source: str = "",
        operations=None,
        functions=None,
        inputs=None,
        outputs=None,
        vocabulary=None,
        guideline=None,
        control=None,
        implementation=None,
    ):
        """Publish a change to one declared stage's interface.

        The change is ``source=<YAML>`` or the fields themselves; supplied
        fields replace those fields whole and omitted ones stay.  The phase is
        fixed at creation.  ``operations=[...]`` publishes a batch of interface,
        substep and clause entries together instead.
        """

        given = {
            key: value
            for key, value in (
                ("inputs", inputs),
                ("outputs", outputs),
                ("vocabulary", vocabulary),
                ("guideline", guideline),
                ("control", control),
                ("implementation", implementation),
            )
            if value is not None
        }
        if operations is not None:
            if source or given:
                raise LLMError(
                    "edit_step takes one change (source=<YAML> or its "
                    "fields) or operations=[...] for an atomic batch, not both"
                )
            return self.edit_rule(substep=name, operations=operations, functions=functions)
        if not name:
            raise LLMError("edit_step needs name=<a declared stage>")
        entry: dict[str, object] = {"operation": "interface", "substep": name, **given}
        if source:
            entry["source"] = source
        return self.edit_rule(operations=[entry], functions=functions)

    def add_step(self, name="", phase="", guideline="", inputs=None, outputs=None, vocabulary=None,
                 control="", implementation=None, functions=None):
        """Publish a compute, resolve or emit stage (contracts/resolve.yaml)."""

        if not phase:
            raise LLMError(f"add_step needs phase: one of {', '.join(PHASES)} (contracts/resolve.yaml)")
        entry: dict[str, object] = {
            "operation": "substep",
            "substep": name,
            "phase": phase,
            "guideline": guideline,
        }
        for key, value in (
            ("inputs", inputs),
            ("outputs", outputs),
            ("vocabulary", vocabulary),
            ("control", control or None),
            ("implementation", implementation),
        ):
            if value is not None:
                entry[key] = value
        return self.edit_rule(operations=[entry], functions=functions)

    def add_reconstruction_step(self, name: str, guideline: str, implementation, functions=None):
        """Publish a reconstruction step and its explicit snapshot contract in RULES.log."""
        return self.edit_rule(operations=[{'operation': 'substep', 'substep': name,
                                          'pass': PASSES[0], 'guideline': guideline,
                                          'implementation': implementation}], functions=functions)

    def delete_step(self, name: str = "", functions=None):
        """Publish the removal of a declared stage."""

        return self.edit_rule(
            operations=[{"operation": "remove_substep", "substep": name}],
            functions=functions,
        )

    def _table_rows(self, source: object) -> list[str] | None:
        """One `add` holding N ground facts of one relation, or None.

        A stage's declared vocabulary is a table -- a spelling per type, an
        opcode per operator -- and the surface made each row its own call and
        its own evaluation.  Measured on the archived pools: one 22-clause types
        table cost 22 evaluations to land, and 41% of all edit refusals were a
        consumer staged before its producer, which one call could not express.

        A table is exactly what can be checked to be one thing: every line a
        ground fact, every head the same relation.  Anything else is a stack of
        rules and stays N operations, because N rules interact and the batch
        form already says so.
        """

        if not isinstance(source, str) or not source.strip():
            return None
        try:
            parsed = load_program_sources({"edit.dl": source})
        except EngineError:
            # Not this function's refusal to make: build_rule_edit reports a
            # syntax error with the parser's own message.
            return None
        clauses = parsed.clauses
        if len(clauses) < 2:
            return None
        if parsed.rules:
            raise LLMError(
                f"this source holds {len(clauses)} clauses, of which "
                f"{len(parsed.rules)} have a body. Only ground facts of one "
                "relation may share a source (the table form); stage rules as "
                "separate entries of operations=[...], which lands them as one "
                "atomic batch anyway"
            )
        relations = {fact.atom.relation for fact in parsed.facts}
        if len(relations) > 1:
            raise LLMError(
                f"this source holds ground facts of {sorted(relations)!r}. The "
                "table form is one relation per source; use operations=[...] "
                "with one entry per relation, which lands as one atomic batch"
            )
        return [doc_lines(fact.doc) + fact.text.strip() for fact in parsed.facts]

    def _batch_items(self, operations: object, *, what: str) -> list[dict[str, object]]:
        """Validate the shape of a batch before any of it is applied."""

        if isinstance(operations, (str, bytes)) or not isinstance(operations, Sequence):
            raise LLMError(
                f"{what} must be a list of operation objects, each with the "
                "same fields as a single call"
            )
        if not operations:
            raise LLMError(f"{what} is empty; give at least one operation")
        items: list[dict[str, object]] = []
        for index, item in enumerate(operations):
            if not isinstance(item, Mapping):
                raise LLMError(
                    f"{what}[{index}] is not an object; each entry takes "
                    f"{_ENTRY_FIELDS}"
                )
            if "function" in item:
                raise LLMError(
                    f"{what}[{index}] carries function=, a Rust computed function. "
                    f"{_NO_RUST}. Nothing was staged"
                )
            unknown = sorted(set(item) - _ENTRY_KEYS)
            # A key that cannot be a key is a broken object, not a misnamed
            # field.  Measured on the oxbeta pool 2026-08-24: worker_00 staged a
            # five-entry batch whose entry 4 arrived as a single key holding 400
            # characters of its own clause text -- `rule_id": "rule:e72af...",
            # "source": "# Dead values keep their full trees..."}, {` -- because
            # the entry's JSON broke mid-string.  The refusal named that blob as
            # an unknown key and listed the six valid ones, which reads as "you
            # misspelled a field" to a caller that misspelled nothing and cannot
            # act on it.  Same lesson as the endpoint-merge and truncated-call
            # guards: a failure the model caused with its largest, most earnest
            # call has to come back as something it can re-issue.
            broken = [
                key
                for key in unknown
                if len(key) > 40 or any(ch in key for ch in '"\n:{}')
            ]
            if broken:
                raise LLMError(
                    f"{what}[{index}] did not arrive as a usable object: its "
                    f"field name is {len(broken[0])} characters of text rather "
                    f"than a name, which means this entry's JSON was cut off or "
                    f"mis-escaped in transit. Nothing was staged, from this "
                    f"entry or any other. Re-issue this entry on its own; an "
                    f"unescaped quote inside source= is the usual cause, and "
                    f"batches of at most 8 short operations have been reliable. "
                    f"The text that arrived as a name: "
                    f"{broken[0]!r}"
                )
            if unknown:
                raise LLMError(
                    f"{what}[{index}] does not take {unknown!r}; an entry takes "
                    f"{_ENTRY_FIELDS}"
                )
            items.append(dict(item))
        return items

    @staticmethod
    def _entry_source(item: Mapping[str, object], what: str) -> str:
        """The clause text one entry carries: its source."""

        return str(item.get("source") or "")

    def _resolve_operations(
        self,
        items: Sequence[Mapping[str, object]],
        *,
        what: str,
        allow_expect: bool,
    ) -> list[tuple[object, str]]:
        """Every operation of a batch, validated, before one of them is applied.

        Nothing is staged until the whole list resolves, and a refusal names the
        index it failed at: half a batch is exactly the base that does not run,
        which is the failure the atomic append exists to prevent.
        """

        resolved: list[tuple[object, str]] = []
        refused: list[tuple[int, str]] = []
        # The substeps declared so far, kept in step with the batch: a clause
        # may file under a substep an earlier entry of the same batch creates -- that is what lets a new substep, its
        # clauses and its consumers land as one batch.
        known = self._declared_substeps()
        for index, item in enumerate(items):
            operation = str(item.get("operation") or "")
            substep = str(item.get("substep") or "")
            named = str(item.get("name") or "")
            rule_id = str(item.get("rule_id") or "")
            source = self._entry_source(item, what=f"{what}[{index}]")
            file = str(item.get("file") or "")
            if not substep and file and file != READER_SOURCE and not rule_id.startswith('reader:'):
                # A read result names the file a clause lives in, so accept it
                # as a way of naming the stage rather than making the caller
                # translate it back.
                substep = "base" if file == "90_llm.dl" else file.split(".", 1)[0]
            expect = item.get("expect_sequence")
            try:
                if named:
                    if operation not in {"substep", "remove_substep", "interface"}:
                        raise LLMError(
                            "name= names the substep of a substep, "
                            "remove_substep or interface entry; a clause entry "
                            "names its stage with substep="
                        )
                    if substep and substep != named:
                        raise LLMError(
                            f"this entry names substep {substep!r} and name "
                            f"{named!r}; they are one field, so give one"
                        )
                    substep = named
                if expect is not None:
                    if not allow_expect:
                        raise LLMError(
                            "expect_sequence belongs to edit_rule; a dry run "
                            "publishes nothing, so there is nothing to refuse"
                        )
                    self._refuse_if_moved(expect, rule_id)
                rows = self._table_rows(source) if operation == "add" else None
                if rows is not None:
                    for row in rows:
                        resolved.append(
                            self._build_edit(operation, substep, "", row, item, known)
                        )
                else:
                    resolved.append(
                        self._build_edit(operation, substep, rule_id, source, item, known)
                    )
                    if operation == "substep":
                        known[substep] = str(item.get("phase") or (STEP_PHASE if item.get("pass") else ""))
                    elif operation == "remove_substep":
                        known.pop(substep, None)
            except (LLMError, RuleOverlayError, EngineError) as error:
                # Every failing entry, not the first alone: each entry's own
                # validation is independent of the others, and a batch with
                # three independent faults cost three turns and half an hour
                # of model time on the preflight (worker_04, 2026-09-23), one
                # fault per re-issue, when one answer could have named all
                # three.
                refused.append((index, str(error)))
        if refused:
            # Include both the zero-based array index and the ordinal entry.
            if len(refused) == 1:
                index, error = refused[0]
                raise LLMError(
                    f"{what}[{index}] (the {_ordinal(index + 1)} entry, and "
                    f"nothing was staged): {error}"
                )
            raise LLMError(
                f"{len(refused)} of {len(items)} entries refused, and nothing "
                "was staged; each names its own fault:\n"
                + "\n".join(
                    f"{what}[{index}] (the {_ordinal(index + 1)} entry): {error}"
                    for index, error in refused
                )
            )
        return resolved

    def _operations_argument(
        self,
        operation: str,
        substep: str,
        rule_id: str,
        source: str,
        operations: object,
        *,
        what: str,
        expect_sequence: object = None,
    ) -> list[dict[str, object]] | None:
        """One call's operations, whether it named one or a list of them."""

        if operations is None:
            if not operation:
                raise LLMError(
                    f"{what} needs an operation: operation='add'|'edit'|'delete' "
                    "with the clause, or operations=[{...}, ...] to do several "
                    "as one atomic batch"
                )
            item: dict[str, object] = {
                "operation": operation,
                "substep": substep,
                "rule_id": rule_id,
                "source": source,
            }
            if expect_sequence is not None:
                item["expect_sequence"] = expect_sequence
            return [item]
        if operation or rule_id or source or expect_sequence is not None:
            raise LLMError(
                f"{what} takes either one operation or operations=[...], not "
                "both; the single fields alongside a batch cannot be placed in "
                "its order. substep= is the exception and is read as the "
                "batch's default stage."
            )
        items = self._batch_items(operations, what=f"{what}'s operations")
        if substep:
            # A stage name needs no place in the order, which is the whole
            # reason the other single fields are refused: `operation`, `rule_id`
            # and `source` each belong to one specific clause and nothing says
            # which.  A substep belongs to all of them, and a worker owns one.
            # Measured on the oxbeta pool 2026-08-24: every one of the 21
            # "not both" refusals carried `substep`, and only one of the 21
            # carried anything else -- so the check was refusing the batch-level
            # reading of a batch-level field, and batch staging is the thing
            # that exists because 41% of authoring refusals were a consumer
            # staged before its producer.
            for item in items:
                if not item.get("substep") and not item.get("name"):
                    item["substep"] = substep
        return items

    def edit_rule(
        self,
        operation: str = "",
        substep: str = "",
        rule_id: str = "",
        source: str = "",
        expect_sequence: object = None,
        operations: object = None,
        functions: object = None,
    ) -> dict[str, object]:
        if (
            operations is None
            and isinstance(source, str)
            and _RUST_OPENING.match(source)
            and not source.lstrip().startswith(CODE_OPEN)
        ):
            raise LLMError(
                "this source opens like a Rust function, not a Datalog "
                f"clause. {_NO_RUST}. Nothing was staged"
            )
        names = self._scoped_names(functions)
        before_sequence, before_program = self.repository.effective_snapshot()
        self.overlay.rebase(before_program)
        items = self._operations_argument(
            operation,
            substep,
            rule_id,
            source,
            operations,
            what="edit_rule",
            expect_sequence=expect_sequence,
        )
        assert items is not None
        prepared = self._resolve_operations(
            items, what="edit_rule", allow_expect=True
        )
        # Carried into the append itself.  `_resolve_operations` has already
        # refused a malformed expect_sequence and any collision it could see, so
        # these are known-good pairs; what they add is that the same question is
        # asked again under the pool lock, where the answer cannot go stale
        # between being given and being acted on.
        guards = tuple(
            (str(item.get("rule_id") or ""), int(item["expect_sequence"]))
            for item in items
            if item.get("expect_sequence") is not None and item.get("rule_id")
        )
        # The append is the whole transaction: it revalidates against the shared
        # base as it stands now, so a peer's concurrent operation is neither lost
        # nor silently overwritten, and the rules are live for every worker the
        # moment this returns.  A batch is one append and never a loop of them:
        # a peer that reads between two appends reads half a fix.
        staged = self.repository.extend(
            [edit for edit, _resolved in prepared],
            track=self.repository.track,
            guards=guards,
            expect_sequence=before_sequence,
        )
        after_sequence = staged[-1].sequence
        _, after_program = self.repository.effective_snapshot(at=after_sequence)
        self.overlay.rebase(after_program)
        feedback_error = None
        try:
            self._feedback_publication(before_sequence, before_program, after_sequence, after_program, names)
        except Exception as error:
            # The transaction already committed. Report a measurement failure
            # without telling the caller to repeat a successful write.
            feedback_error = f"Post-publication feedback could not be queued: {type(error).__name__}: {error}"
        landed = [
            {
                "operation": _kind(edit),
                **({"substep": resolved} if resolved else {"scope": "input"}),
                "file": edit.file or None,
                "sequence": entry.sequence,
                "revision": entry.revision or self.overlay.program.revision,
                **({"rule_id": entry.rule_id} if entry.rule_id else {}),
            }
            for (edit, resolved), entry in zip(prepared, staged)
        ]
        result: dict[str, object] = {
            "staged": True,
            "shared": True,
            "published": True,
            "staged_rules": after_sequence,
            "publication_mode": "direct",
            "evaluation": "not implied by publication",
            "interface_changes": interface_changes(before_program, after_program),
        }
        if len(landed) == 1 and operations is None:
            # Stage edits name their substep; independent loaders name their scope.
            result.update(landed[0])
        else:
            result["operations"] = len(landed)
            result["staged_operations"] = landed
            result["revision"] = self.overlay.program.revision
            result["note"] = (
                f"{len(landed)} operations landed as one atomic batch, in this "
                "order. No peer ever saw a prefix of it."
            )
        notice = self.peer_notice()
        try:
            from ...rulebase.overlay import evidence_columns, _stated_cells, _restated_program_text
            from ...rulebase.overlay import FunctionClause, ReaderClause
            columns, stated = evidence_columns(after_program.rules), _stated_cells(after_program)
            findings = []
            for entry in staged:
                clause = after_program.clause(entry.rule_id) if entry.rule_id else None
                if clause is None or isinstance(clause,(FunctionClause,ReaderClause)):
                    continue
                if suspect := _restated_program_text(clause,columns,stated):
                    findings.append(dict(rule_id=entry.rule_id, constant=suspect[0], relation=suspect[1], column=suspect[2]))
            if findings:
                result['identity_audit'] = dict(findings=findings, blocks_publication=False,
                    note='Heuristic identity dependencies only; neither proof of memorization nor evidence of transfer. Test frozen rules on held-out binaries later.')
        except Exception as error:
            result['identity_audit'] = dict(status='unavailable', reason=str(error),
                                             note='The rule transaction already committed; do not repeat it.')
        if notice is not None:
            result["peers"] = notice
        if self.auto_correctness:
            receipt = getattr(self, "_feedback_receipt", None) if feedback_error is None else None
            if receipt is not None:
                # Under the workspace the service says what became of the
                # comparison: queued, folded behind a running one, or off.
                result["feedback"] = self._feedback_publication_note(receipt)
            else:
                result["feedback"] = {"pending": feedback_error is None,
                                      "base_sequence": before_sequence,
                                      "candidate_sequence": after_sequence,
                                      "note": "The edits are already published. Paired TRAIN feedback follows at the response boundary; failures do not undo them."}
            if feedback_error is not None:
                result["feedback"].update(kind="infrastructure_failure", error=feedback_error)
        return result

    def edit_reader(
        self,
        operation: str = "",
        reader_id: str = "",
        source: str = "",
        expect_sequence: object = None,
    ) -> dict[str, object]:
        """Define, replace or remove one reader clause of the rule base (DESIGN 14).

        The same append as ``edit_rule``: the clause is validated against the
        shared base as it stands (the reader policy lint and input-relation
        ownership) and published to every peer at once. ``source``
        is the Python alone; the ``.code python`` fence the rule file carries
        is added here, and a fenced block copied out of read_rules is accepted
        as it came.
        """

        if operation not in {"add", "edit", "delete"}:
            raise LLMError(
                "edit_reader needs operation='add' (a new reader clause), 'edit' "
                "(replace the clause reader_id names) or 'delete'"
            )
        if operation != "delete":
            if not isinstance(source, str) or not source.strip():
                raise LLMError(
                    "edit_reader needs source=<the Python>: RELATIONS = {relation: (column, ...)} "
                    "and def read(image, cs) that emits image.row(relation, *values)"
                )
            source = reader_block(source)
        elif source:
            raise LLMError("a deleted reader clause is named by reader_id alone")
        if operation != "add" and not reader_id:
            raise LLMError(
                f"operation={operation!r} needs reader_id=<the reader: id read_rules reports under readers>"
            )
        if operation == "add" and reader_id:
            raise LLMError(
                "an added reader clause cannot name an existing reader_id; use operation='edit' to replace that one"
            )
        if operation != "add" and not reader_id.startswith("reader:"):
            raise LLMError("edit_reader edits or deletes a reader: identity from read_rules")
        result = self.edit_rule(
            operation=operation,
            rule_id=reader_id,
            source=source if operation != "delete" else "",
            expect_sequence=expect_sequence,
        )
        landed = str(result.pop("rule_id", "") or "")
        if landed:
            clause = self.overlay.program.clause(landed)
            if isinstance(clause, ReaderClause):
                result["reader_id"] = clause.identifier
                result["reader"] = {
                    "relations": {name: list(columns) for name, columns in clause.relations},
                    "scope": "input",
                    "file": clause.source,
                }
        if operation == "delete":
            result["reader_id"] = reader_id
            result["note"] = "The loader was removed; its rows will not be loaded on subsequent evaluations."
        elif "reader" in result:
            from ...reader.extension import sandbox_level
            relations = ", ".join(result["reader"]["relations"])  # type: ignore[index]
            result["note"] = (
                f"Published: {relations} are now initial facts of every function program, read from each "
                f"stripped binary in the {sandbox_level()} sandbox before any stage runs. Compute/resolve "
                "stages in Datalog or Python declare the relations in their inputs. "
                "load_input shows the selected rows and schemas."
            )
        return result
