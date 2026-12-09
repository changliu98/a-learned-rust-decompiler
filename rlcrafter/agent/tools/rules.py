from __future__ import annotations

import difflib
import time
from typing import Mapping, Sequence
from ..emission import Evaluation
from ..errors import LLMError
from ...engine import assemble_pipeline
from ...input_kind import BASE_STAGE
from ...engine.engine import FunctionClause, ReaderClause, is_operator
from ...library import library_state
from ...steps import CONTRACT_NAMES, PASSES, SubstepError, contract_guidance


def _rule_snapshot(clause, annotate=None) -> dict[str, object]:
    result: dict[str, object] = {
        "rule_id": clause.identifier,
        "file": clause.source,
        "line": clause.line,
        "source": clause.text.strip(),
    }
    if clause.doc:
        result["doc"] = clause.doc
    if annotate is not None:
        result.update(annotate(clause))
    return result


def _reader_snapshot(reader) -> dict[str, object]:
    """One reader clause as read_rules reports it: its relations with their columns, the Python as written."""

    result: dict[str, object] = {
        "reader_id": reader.identifier,
        "scope": "input",
        "relations": {name: list(columns) for name, columns in reader.relations},
        "file": reader.source,
        "line": reader.line,
        "source": reader.body,
    }
    if reader.doc:
        result["doc"] = reader.doc
    return result


def _function_snapshot(function, called_by: Mapping[str, int] | None = None) -> dict[str, object]:
    """One defined function as read_rules reports it: the Rust as written,
    under the id an edit or delete addresses it by."""

    result: dict[str, object] = {
        "function_id": function.identifier,
        "name": function.name,
        "signature": function.signature,
        "call": f"{function.name}({', '.join(function.parameters)})",
        "file": function.source,
        "line": function.line,
        "source": function.body,
    }
    if function.doc:
        result["doc"] = function.doc
    if called_by is not None:
        result["called_by"] = called_by.get(function.identifier, 0)
    return result


def _called_by(program) -> dict[str, int]:
    """Per defined function, how many clauses of the whole base call it."""

    from ...engine.engine import _calls, _clause_atoms

    counts: dict[str, int] = {function.identifier: 0 for function in program.functions}
    for clause in program.clauses:
        seen: set[str] = set()
        for atom in _clause_atoms(clause):
            for term in atom.terms:
                for call in _calls(term):
                    if call.definition is not None:
                        seen.add(call.definition.identifier)
        for identifier in seen:
            counts[identifier] = counts.get(identifier, 0) + 1
    return counts


def _head_relation(clause) -> str:
    """The relation a clause writes, whether it is a rule or a ground fact."""

    head = getattr(clause, "head", None)
    return head.relation if head is not None else clause.atom.relation


def _head_read_by(program) -> dict[str, int]:
    """Per head relation, how many OTHER clauses read it in a body.

    Static, computed off the effective program, and cheap.  It is the half of
    "is this clause dead" that does not need a run: 97 of the oxalpha base's 474
    head relations were dead and nothing reported it, and 12 of hev's 16 maxsmt
    clauses could never fire because a column transposition made their guard
    unsatisfiable.  A relation nothing reads and no stage publishes has no way
    to reach emitted C, however well the clause deriving it works.

    A clause reading its own head is recursion, not a consumer, so it does not
    count itself.  Comparisons are operators rather than relations and are
    skipped: ``is_operator`` is the parser's own test, so this cannot drift from
    what the body actually means.
    """

    readers: dict[str, set[str]] = {}
    for rule in program.rules:
        for goal in rule.body:
            if is_operator(goal.relation):
                continue
            readers.setdefault(goal.relation, set()).add(rule.identifier)
    counts: dict[str, int] = {}
    for clause in program.clauses:
        relation = _head_relation(clause)
        reading = readers.get(relation, set())
        counts[clause.identifier] = len(reading - {clause.identifier})
    return counts


def _base_interface() -> dict[str, object]:
    return {
        "guideline": (
            "Uncontracted rules for relations no declared substep owns; runs first."
        ),
        "inputs": [],
        "outputs": [],
        "vocabulary": [],
    }


def _substep_interface(step) -> dict[str, object]:
    """One declared substep's effective interface, as the reading tools show it.

    ``controls`` and ``publishes`` appear only when a stage control sets
    them (control: rewrite), since a plain substep has neither.
    """

    interface: dict[str, object] = {
        "phase": step.step,
        "role": step.role,
        "group": step.group,
        "representation": step.representation,
        "guideline": step.guideline,
        "inputs": list(step.inputs),
        "outputs": list(step.outputs),
        "vocabulary": list(step.vocabulary),
        "control": step.control,
    }
    if step.controls:
        interface["controls"] = list(step.controls)
    if step.publishes:
        interface["publishes"] = list(step.publishes)
    if step.control == "optimization":
        interface.pop("control")
        interface.update({"pass": PASSES[0], "placement": step.placement,
                          "implementation": step.spec})
    elif step.control == "imperative":
        interface["implementation"] = step.spec
    return interface


def _steps_holding(stages) -> list[dict[str, object]]:
    """The declared stages, each under its phase (a reconstruction step under reconstruct)."""

    return [{"stage": stage.name, "phase": stage.substep.step}
            for stage in stages if stage.substep is not None]


def _stage_snapshot(stage, annotate=None, called_by=None) -> dict[str, object]:
    step = stage.substep
    if step is None:
        interface = _base_interface()
    else:
        interface = _substep_interface(step)
    return {
        "name": stage.name or "base",
        **({"phase": step.step} if step is not None else {}),
        **({"pass": PASSES[0], "placement": step.placement}
           if step is not None and step.control == "optimization" else {}),
        "after": [name or "base" for name in stage.after],
        "interface": interface,
        "rules": [
            _rule_snapshot(clause, annotate) for clause in stage.program.clauses
        ],
        # Always present, empty or not: that a stage CAN hold functions is
        # the capability the key announces (recurring lesson 1).
        "functions": [
            _function_snapshot(function, called_by)
            for function in stage.program.functions
        ],
    }


def _guidance_outline(stage) -> dict[str, object]:
    """One declared substep as a map entry: what it reads, owns and does.

    The unscoped read is an orientation, not a manual: it answers "which step
    and which substep is my problem in".  The steps' full prose is the answer
    to "what is this level and how is it judged", which is worth paying for
    once a step has been chosen (``read_guidance(step=...)``).
    """

    step = stage.substep
    if step is None:
        base = _base_interface()
        return {
            "name": "base",
            "guideline": base["guideline"],
            "inputs": [],
            "outputs": [],
        }
    outline: dict[str, object] = {
        "name": stage.name,
        "role": step.role,
        "group": step.group,
        "representation": step.representation,
        "guideline": step.guideline,
        "inputs": list(step.inputs),
        "outputs": list(step.outputs),
    }
    if step.vocabulary:
        outline["vocabulary"] = list(step.vocabulary)
    if step.control != "fixpoint":
        outline["control"] = step.control
    if step.control == "optimization":
        outline.pop("control", None)
        outline.update({"pass": PASSES[0], "placement": step.placement})
    if stage.after:
        outline["after"] = [name or "base" for name in stage.after]
    return outline


def _guidance_snapshot(stage) -> dict[str, object]:
    """One declared substep's effective interface, whole."""

    step = stage.substep
    if step is None:
        base = _base_interface()
        return {"name": "base", **base}
    return {
        "name": stage.name,
        **_substep_interface(step),
        "after": [name or "base" for name in stage.after],
        "files_under": (f"interfaces/{stage.name}.yaml" if step.control == "optimization"
                        else f"{stage.name}.90_llm.dl"),
    }


def _annotation_provenance(
    measured: "Evaluation | None",
    held_out: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Which evaluation each annotation came from, so it can be read as stale."""

    result: dict[str, object] = {}
    if measured is not None:
        result.update(measured.snapshot())
    else:
        result["evaluation"] = "unmeasured"
    note = (
        "`derived` is rows this RULE landed in the most recent evaluation, "
        "at that sequence -- zero after a run that reached this clause's "
        "stage means the clause never fired, which is what a dead rule looks "
        "like. A ground fact has no `derived`: it lands its row by being "
        "there. `head_read_by` is static: how many OTHER clauses read what "
        "this one writes, so a recursive clause does not count itself. Zero "
        "there means no clause consumes it, which is not by itself dead: a "
        "declared output is published by trusted run control "
        "(head_is_stage_output), a declared control is trusted code's seed "
        "(head_is_stage_control), and a stage whose run drives a fixpoint "
        "reads its own successor rows."
    )
    if measured is None:
        note += " No evaluation has run on this input yet; derived counts are unmeasured."
    elif measured.derived is None:
        note += (
            " No clause carries `derived` here: the evaluation this describes "
            "kept no per-clause counts (`derived_counted` is false), which is "
            "not the same as every clause landing 0. Evaluate again to count."
        )
    if held_out is not None:
        result["derived_held_out_measured_at_staged_rules"] = held_out.get(
            "sequence"
        )
        result["derived_held_out_functions"] = held_out.get("functions")
        note += (
            " `derived_held_out` is rows the same rule landed over the pool's "
            "judged sample at its most recent check, at its own sequence. A "
            "rule with no `derived_held_out` at all was added after that check "
            "and is not yet measured."
        )
    result["note"] = note
    return result


# The structural constraint DESIGN 10.1 keeps (open issue 14), in one sentence
# that says what exists and whether it is on, with no advice.
_GUARD_ON = (
    "Staging refuses a clause that names one program's own data -- an address, "
    "an instruction or other id, or a byte string read out of a column that "
    "carries program text, whether written into a goal, bound by a comparison "
    "or carried through a relation that copies the column -- naming the "
    "constant, the relation and the column, with language tokens (mnemonics, "
    "register names, operand kinds, Capstone's field names), library_* cells "
    "and the values the base itself states as facts exempt (the "
    "anti-enumeration guard, RLCRAFTER_STAGING_GUARD, on in this run)."
)
_GUARD_OFF = (
    "The anti-enumeration guard is off in this run (RLCRAFTER_STAGING_GUARD=0): "
    "staging does not refuse a clause for naming one program's own constants."
)
def structural_constraints() -> dict[str, dict[str, object]]:
    """The structural constraint and its switch, as this run has it.

    The anti-enumeration guard (DESIGN 10.1).  A switch set to a value its
    reader does not admit is refused by name.
    """

    from ...rulebase.overlay import RuleOverlayError, staging_guard

    try:
        guard = staging_guard()
    except RuleOverlayError as error:
        raise LLMError(str(error)) from error
    return {
        "staging_guard": {
            "switch": "RLCRAFTER_STAGING_GUARD",
            "on": guard,
            "says": _GUARD_ON if guard else _GUARD_OFF,
        },
    }


class RuleReadingTools:
    """read_rules and read_guidance: the shared base and its contracts."""

    def rulebase_overview(self, *, snapshot=None):
        from ..overview import overview
        return overview(self.repository, track=self.track,
                        layout=getattr(self, 'team_layout', None),
                        started=getattr(self, 'run_started', None), snapshot=snapshot)

    def read_rules(
        self,
        substep: str = "",
        since: object = None,
        rule_id: object = None,
        head: object = None,
    ) -> dict[str, object]:
        if not isinstance(substep, str):
            raise LLMError("substep must be a string")
        # Pull, never push: a read is where this worker picks up whatever its
        # peers have staged, so what it reads is the live shared base.
        self.refresh()
        # One assembly for the whole call: the annotation, the stage list and
        # the id-to-substep map all read the same pipeline.
        pipeline = assemble_pipeline(self.overlay.program)
        annotate, measured, held_out = self._yield_annotation(pipeline)
        if rule_id is not None:
            return self._read_clauses(rule_id, annotate, measured, held_out, pipeline)
        stages = pipeline
        wanted = "" if substep == "base" else substep
        if substep:
            everything = stages
            stages = tuple(stage for stage in stages if stage.name == wanted)
            if not stages and (substep != "base" or not BASE_STAGE):
                # Name the alternatives here as edit_rule already does: a read
                # that only says "no" costs a turn to recover from.
                available = [
                    *(["base"] if BASE_STAGE else []),
                    *sorted(s.name for s in everything if s.name),
                ]
                raise LLMError(
                    f"unknown stage {substep!r}; the declared stages are "
                    f"{available!r}. add_step declares one"
                )
        # `since` asks what moved, and the answer to that is not the whole base
        # again.  Returning both made the diff a strict addition -- 91,238 bytes
        # against 91,156 -- while the tool description sold it as "cheaper than
        # re-reading the base to find what moved".  Ask for a substep alongside
        # it and you get that substep's clauses too; ask for neither and you get
        # the operations alone.
        diff_only = since is not None and not substep and head is None
        called_by = _called_by(self.overlay.program)
        snapshots = (
            []
            if diff_only
            else [_stage_snapshot(stage, annotate, called_by) for stage in stages]
        )
        heads_asked = self._head_filter(head, pipeline)
        if heads_asked is not None:
            # By clause id against the pipeline's own clauses, so the head is
            # the parser's and `_rule_snapshot` stays the same size for every
            # other caller: a `head` field on all 687 rows of an `ast` dump
            # would grow the very read this exists to shrink.
            wanted_ids = {
                clause.identifier
                for stage in pipeline
                for clause in stage.program.clauses
                if _head_relation(clause) in heads_asked
            }
            matched = 0
            kept = []
            for snapshot in snapshots:
                rows = [
                    row for row in snapshot["rules"] if row["rule_id"] in wanted_ids
                ]
                matched += len(rows)
                if rows:
                    kept.append({**snapshot, "rules": rows})
            snapshots = kept
            result_head = {
                "head": sorted(heads_asked),
                "clauses": matched,
                "note": (
                    "Only the clauses whose head is one of these. The stages "
                    "they are not in are omitted rather than returned empty."
                ),
            }
        if substep == "base" and not snapshots:
            snapshots.append(
                {
                    "name": "base",
                    "after": [],
                    "interface": _base_interface(),
                    "rules": [],
                }
            )
        result: dict[str, object] = {
            "track": self.track,
            "revision": self.overlay.program.revision,
            # The stage snapshots already are the complete effective rule set.
            # Repeating every operation that produced them grows with the life of
            # the pool and can dwarf the rules the model asked to read.
            "staged_rules": self.repository.sequence(),
            # The declared stages under their phases: with an empty log, none.
            "steps": _steps_holding(pipeline),
        }
        if diff_only:
            result["stages"] = (
                "omitted: you asked what changed. Call read_rules() with no "
                "since= for the clauses, or read_rules(substep=..., since=...) "
                "for one stage's clauses beside the diff."
            )
        else:
            result["stages"] = snapshots
            if head is None:
                inputs = {relation for stage in stages if stage.substep is not None
                          for relation in stage.substep.inputs}
                result["readers"] = [_reader_snapshot(reader) for reader in self.overlay.program.readers
                                     if not substep or inputs.intersection(reader.relation_names)]
        if since is not None:
            result["changed"] = self._changed_since(since)
        if heads_asked is not None:
            result["filtered"] = result_head
        if measured is not None or held_out is not None:
            result["annotations"] = _annotation_provenance(measured, held_out)
        notice = self.peer_notice()
        if notice is not None:
            result["peers"] = notice
        return result

    def _head_filter(self, head: object, pipeline) -> set[str] | None:
        """Which head relations the caller asked for, checked against the base.

        The other half of the ask eight of eight workers made on 2026-08-23.
        ``rule_id=`` was built from it and the words were "rule_id or a
        filter"; this is the filter. Measured on the oxbeta pool 2026-08-24:
        135 whole-stage dumps, 54 of them ``ast`` at 687 clauses apiece, and
        7.6 MB of clause text re-read across the pool. worker_05 wrote
        "dumping all of read_rules(substep='ast') would be enormous" and spent
        its turn reconstructing which clause derives one relation by tracing
        the emitted C backwards instead.

        An unknown name answers with near-misses rather than an empty result,
        because a head that matches nothing is nearly always a spelling and an
        empty stage list does not say so.
        """

        if head is None:
            return None
        names = head if isinstance(head, (list, tuple)) else [head]
        asked = []
        for name in names:
            if not isinstance(name, str) or not name:
                raise LLMError(
                    "head must be a relation name, or a list of them, as "
                    "read_rules already spells them under `head`"
                )
            asked.append(name)
        known = {
            _head_relation(clause)
            for stage in pipeline
            for clause in stage.program.clauses
        }
        missing = [name for name in asked if name not in known]
        if missing:
            near = difflib.get_close_matches(missing[0], sorted(known), n=6, cutoff=0.6)
            hint = (
                f"; the nearest head relations in the base are {near!r}"
                if near
                else "; no clause in the base derives anything close to it"
            )
            raise LLMError(
                f"no clause derives {missing[0]!r}{hint}. A relation the "
                f"frontend publishes has no clause head at all -- "
                f"query_facts({missing[0]!r}) reads those"
            )
        return set(asked)

    def _read_clauses(
        self, rule_id: object, annotate, measured, held_out, pipeline
    ) -> dict[str, object]:
        """Just the clauses asked for, by id, with their substeps.

        Eight of the eight workers interviewed on 2026-08-23 asked for this and
        it was the only thing all eight named.  They were reading 900-1200
        clause dumps to recover one clause's current text, because ids shift
        under a peer's edit and line numbers move with every deletion -- 267
        stale-id refusals across the pools, each one a full re-read to recover
        from.  An unknown id is named individually rather than failing the call:
        a batch of five ids where one has moved is four clauses in hand and one
        to look up, not five to ask for again.
        """

        if isinstance(rule_id, str):
            wanted = [rule_id] if rule_id else []
        elif isinstance(rule_id, Sequence) and not isinstance(rule_id, bytes):
            wanted = [str(item) for item in rule_id if str(item)]
        else:
            raise LLMError(
                "rule_id must be a clause id or a list of them, as read_rules "
                f"and edit_rule report them, not {rule_id!r}"
            )
        if not wanted:
            raise LLMError("rule_id is empty; name at least one clause id")
        owner = {
            clause.identifier: (stage.name or "base")
            for stage in pipeline
            for clause in stage.program.items
        }
        called_by = _called_by(self.overlay.program)
        clauses: list[dict[str, object]] = []
        unknown: list[str] = []
        for identifier in dict.fromkeys(wanted):
            clause = self.overlay.program.clause(identifier)
            if clause is None:
                unknown.append(identifier)
                continue
            snapshot = (
                _function_snapshot(clause, called_by)
                if isinstance(clause, FunctionClause)
                else _reader_snapshot(clause)
                if isinstance(clause, ReaderClause)
                else _rule_snapshot(clause, annotate)
            )
            clauses.append(snapshot if isinstance(clause, ReaderClause)
                           else {**snapshot, "substep": owner.get(identifier, "base")})
        result: dict[str, object] = {
            "track": self.track,
            "revision": self.overlay.program.revision,
            "staged_rules": self.repository.sequence(),
            "rules": clauses,
        }
        if unknown:
            result["unknown_rule_ids"] = unknown
            result["note"] = (
                f"{len(unknown)} of {len(wanted)} id(s) are not in the base: a "
                "clause id changes when its text changes, and a peer's edit or "
                "delete retires the old one. read_rules(substep=...) lists the "
                "stage's current ids; read_rules(since=<sequence>) names what "
                "moved and who moved it."
            )
        if measured is not None or held_out is not None:
            result["annotations"] = _annotation_provenance(measured, held_out)
        return result

    def _changed_since(self, since: object) -> dict[str, object]:
        """Edit history after operation sequence ``since``, attributed to its tracks.

        Reading two thousand clauses to find the one a peer moved is not a
        diff, and it was the only way to do it: every result carries
        ``staged_rules``, the operation count, but nothing answered "what changed
        under me since then?".  The cursor is that sequence and not a revision,
        because a revision is known only to the append that produced it and a
        replay does not reconstruct one.

        Named packs appear once with the original operations as children.
        Cursors still address operation numbers, including inside a pack.
        """

        try:
            start = int(since)
        except (TypeError, ValueError):
            raise LLMError(
                f"since must be a staged_rules sequence number, not {since!r}"
            ) from None
        result = self.repository.edit_history(since=start, track=self.track, include_source=True)
        if result["changed"]:
            self._still_at = None
            return result
        # An empty answer is the same shape and the same cost as a useful one,
        # so a worker re-asking has nothing telling it that it is re-asking.
        # Measured on the oxbeta pool 2026-08-24: worker_02 asked at cursor 713
        # seventy-five times and was told "nothing" seventy-five times; 83-86%
        # of the since= calls of the pool's three least productive workers were
        # empty, against 14% and 19% for the two that staged the most, and the
        # ordering of those two groups by operations landed is 688, 394 | 206,
        # 28, 24.  So the count is reported.  It is evidence and not a refusal:
        # waiting for a peer's fix is sometimes exactly right, and which it is
        # this time is the worker's to judge.
        previous = getattr(self, "_still_at", None)
        if previous is not None and previous[0] == start:
            self._still_at = (start, previous[1] + 1, previous[2])
        else:
            self._still_at = (start, 1, time.monotonic())
        _cursor, asked, began = self._still_at
        if asked > 1:
            result["still"] = {
                "asked_at_this_cursor": asked,
                "unchanged_for_s": round(time.monotonic() - began, 1),
                "note": (
                    "The base has not moved since you last asked at this "
                    "cursor. A peer's operation is announced in the peer "
                    "notice at the top of every turn, so a repeat here can "
                    "only ever tell you what that has already told you."
                ),
            }
        return result

    def read_guidance(
        self, substep: str = "", step: str = "", reference: str = ""
    ) -> dict[str, object]:
        """The map: the declared stages under their phases, the contracts, the constraint.

        The contracts are shipped files (``rlcrafter/contracts``) and identical
        for every worker; the stages are the program's own, read from the
        current published program.  No argument is the whole map; ``step=`` a
        phase's stages or one stage; ``substep=`` one declared stage;
        ``reference=`` one contract or manual in full.
        """

        if any(not isinstance(value, str) for value in (substep, step, reference)):
            raise LLMError("substep, step and reference are names, given as strings")
        if sum(bool(value) for value in (substep, step, reference)) > 1:
            raise LLMError(
                "read_guidance takes one of step=, substep= or reference="
            )
        if reference:
            from ..prompts import _RULE_LANGUAGE, _ARITHMETIC, _metric_table, _RUST_READING
            from ...rulebase.policy import guidance
            from pathlib import Path
            if reference in CONTRACT_NAMES:
                return {'reference': reference, **contract_guidance(reference, whole=True)}
            if reference == 'language':
                return {'reference': reference, 'text': '\n\n'.join((_RULE_LANGUAGE, _ARITHMETIC))}
            if reference == 'metrics':
                return {'reference': reference, 'text': _metric_table() + '\n\n' + _RUST_READING}
            if reference == 'design':
                return {'reference': reference, 'text': guidance(), 'constraints': structural_constraints()}
            if reference in {'imperative', 'reconstruction'}:
                path = Path(__file__).resolve().parents[2] / 'contracts' / (reference + '.md')
                return {'reference': reference, 'text': path.read_text()}
            raise LLMError(f'unknown reference {reference!r}; available: '
                           f'{list(CONTRACT_NAMES) + ["language", "metrics", "design", "imperative", "reconstruction"]}')
        self.refresh()
        program = self.overlay.program
        stages = assemble_pipeline(program)
        declared = [stage for stage in stages if stage.substep is not None]
        names = sorted(stage.name for stage in declared)
        constraints = structural_constraints()
        from ...steps import PHASES, PHASE_READS
        wanted = substep or step
        phase = wanted if wanted in PHASES else ""
        if wanted and not phase and wanted not in names:
            raise LLMError(f'unknown stage {wanted!r}; declared stages: {names!r}; the phases are '
                           f'{list(PHASES)}; add_step creates a stage and add_reconstruction_step a reconstruction step')
        chosen = [stage for stage in declared
                  if not wanted or stage.name == wanted or (phase and stage.substep.step == phase)]
        return {
            'track': self.track, 'revision': program.revision, 'publication_mode': 'direct',
            'design': "Learner-designed stages; read_guidance(reference='design') gives the full policy.",
            'constraints': constraints, 'library': library_state(),
            'steps': {stage.name: _guidance_snapshot(stage) for stage in chosen},
            'phases': {name: {'reads': list(PHASE_READS[name]),
                              'stages': [s.name for s in declared if s.substep.step == name]}
                       for name in PHASES},
            'reconstruction_steps': {
                'reads': 'the complete Rust (emitted, or returned by the step before), the FunctionPlan tables '
                         'and any declared relation',
                'stages': [s.name for s in declared if s.substep.control == 'optimization']},
            'readers': [{key: value for key, value in _reader_snapshot(reader).items()
                         if key in {'reader_id', 'scope', 'relations', 'file'}} for reader in program.readers],
            'contracts': {name: contract_guidance(name, whole=False) for name in CONTRACT_NAMES},
            'references': "read_guidance(reference=...) reads one full contract, language, metrics, design, "
                          "imperative or reconstruction reference.",
        }
