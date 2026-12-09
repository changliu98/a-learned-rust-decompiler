"""record_handoff: the record the next run of this track opens with (DESIGN 20.63; Chang: "just use track").

A run starts clean (DESIGN 20.48): the notes, messages, jobs, drafts and claims
of a run are not shown to the next run of its lane, so a feature larger than a
run had its reasoning redone every run, and a lane could not say what it had
established, what it depended on and what it had already rejected.  One record
per lane carries forward, advisory and tied to evidence: the recovery
capability investigated, the hypothesis and its unresolved dependency, the
evidence it rests on (observations, evaluation jobs, sequences of the base) and
the approaches rejected, each with its reason.  The framework adds the revision
it was recorded at and the run's last evaluation, and the next run reads it
beside the state now: how far the base has moved since, and each evidence
item's standing (an evaluation that finished, or one a stop or memory ended, is
said as such, so a record never turns an unmeasured experiment into a result).
The earlier handoffs of this project (claim design notes served back across
rounds) made stale obligations: a design note demanded a comparison a stop had
interrupted, and worker_09 filed an SOS over it.  This record binds nothing;
the next run decides what to make of it.

The file is one append-only ``<rules>/HANDOFFS.jsonl`` beside the notebook,
every entry naming its track and run; nothing in the framework reads it but
this tool and the run opening, and no peer is shown it.
"""
from __future__ import annotations

import fcntl
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from ..errors import LLMError

HANDOFFS_FILE = "HANDOFFS.jsonl"
HANDOFF_CHARS = 8000       # the record's text, all fields together
LIST_MAX = 40              # evidence items, rejected approaches
_OBSERVATION = re.compile(r"obs-\d+")
_SEQUENCE = re.compile(r"\d+")


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HandoffTools:
    """record_handoff, and what a run opens with."""

    def _handoffs_path(self) -> Path:
        directory = Path(self.repository.directory)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / HANDOFFS_FILE

    def _handoff_entries(self) -> list[dict]:
        path = self._handoffs_path()
        if not path.is_file():
            return []
        entries: list[dict] = []
        with path.open("r", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            try:
                for line in stream:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        continue  # a torn line of a crashed writer is skipped, never fatal
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
        return [entry for entry in entries if isinstance(entry, dict) and "id" in entry]

    def _append_handoff(self, entry: dict) -> None:
        path = self._handoffs_path()
        with path.open("a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
                stream.flush()
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _handoff_run(self) -> str:
        """This run's stamp: the one its clean start took, or the workspace's record of it."""
        started = getattr(self, "run_started", None) or {}
        if started.get("stamp"):
            return str(started["stamp"])
        service = getattr(self, "workspace", None)
        record = service.run_record(self.repository.track) if service is not None else None
        return str((record or {}).get("stamp") or "")

    def _handoff_measured(self) -> dict | None:
        """The run's latest evaluation, as the workspace keeps it: the measurement a record rests on."""
        service = getattr(self, "workspace", None)
        if service is None:
            return None
        try:
            latest = service._latest_of_run(self.repository.track)
        except Exception:  # noqa: BLE001 - a record never fails for the measurement beside it
            return None
        return dict(latest) if latest else None

    def record_handoff(self, capability: str = "", hypothesis: str = "", dependency: str = "",
                       evidence: object = None, rejected: object = None) -> dict[str, object]:
        """Record what the next run of this lane should open with; the newest record of a run is the one shown."""

        for name, value in (("capability", capability), ("hypothesis", hypothesis)):
            if not isinstance(value, str) or not value.strip():
                raise LLMError(f"record_handoff needs {name}=<text>: the capability investigated and the hypothesis, "
                               "in your own words")
        if dependency is not None and not isinstance(dependency, str):
            raise LLMError("dependency= is text: the unresolved dependency with its evidence, or empty")
        evidence = [] if evidence is None else evidence
        rejected = [] if rejected is None else rejected
        if not isinstance(evidence, list) or any(not isinstance(item, str) or not item.strip() for item in evidence):
            raise LLMError("evidence= is a list of ids: observation ids (obs-N), evaluation job ids or sequences")
        if (not isinstance(rejected, list) or any(
                not isinstance(item, dict) or set(item) != {"approach", "reason"}
                or any(not isinstance(item[key], str) or not item[key].strip() for key in ("approach", "reason"))
                for item in rejected)):
            raise LLMError("rejected= is a list of {approach, reason} objects, each a non-empty string")
        if len(evidence) > LIST_MAX or len(rejected) > LIST_MAX:
            raise LLMError(f"at most {LIST_MAX} evidence items and {LIST_MAX} rejected approaches; keep the ones that matter")
        text = "".join([capability, hypothesis, dependency or "", *evidence,
                        *(item["approach"] + item["reason"] for item in rejected)])
        if len(text) > HANDOFF_CHARS:
            raise LLMError(f"a handoff holds at most {HANDOFF_CHARS} characters in all; this one is {len(text)}. "
                           "Keep the conclusions and the ids, leave the working out")
        repository = self.repository
        sequence = repository.sequence() if hasattr(repository, "sequence") else None
        overlay = getattr(self, "overlay", None)
        revision = getattr(getattr(overlay, "program", None), "revision", None)
        entries = self._handoff_entries()
        number = 1 + max((int(str(entry["id"]).split(":")[1]) for entry in entries), default=0)
        entry = {"id": f"handoff:{number}", "track": str(getattr(self, "track", "") or repository.track or ""),
                 "run": self._handoff_run(), "at": _utc(), "epoch": time.time(),
                 "sequence": sequence, "revision": revision,
                 "capability": capability.strip(), "hypothesis": hypothesis.strip(),
                 "dependency": (dependency or "").strip(), "evidence": [item.strip() for item in evidence],
                 "rejected": [dict(approach=item["approach"].strip(), reason=item["reason"].strip()) for item in rejected],
                 "measured": self._handoff_measured()}
        self._append_handoff(entry)
        return {"ok": True, "handoff": entry,
                "note_text": ("Recorded. The next run of your track opens with it, beside the state then: how far the "
                              "base moved since, and each evidence item's standing. Recording again in this run "
                              "replaces it for the next run; the file keeps every record. No peer is shown it.")}

    def handoff_for_run(self) -> dict | None:
        """What this lane's last run recorded, read at a run's start, with its standing now (DESIGN 20.63)."""

        track = str(getattr(self, "track", "") or self.repository.track or "")
        started = getattr(self, "run_started", None) or {}
        entries = [entry for entry in self._handoff_entries() if entry.get("track") == track]
        if started.get("epoch"):
            entries = [entry for entry in entries if float(entry.get("epoch") or 0) < float(started["epoch"])]
        if not entries:
            return None
        last = entries[-1]
        now = self.repository.sequence() if hasattr(self.repository, "sequence") else None
        then = last.get("sequence")
        if now is not None and then is not None and now > int(then):
            base = f"{now - int(then)} operations landed since (read_rules(since={then}) lists them and who published each)"
        else:
            base = "the published base is unchanged since"
        return dict(
            recorded_at=last.get("at"), by_run=last.get("run"), at_sequence=then, revision=last.get("revision"),
            capability=last.get("capability"), hypothesis=last.get("hypothesis"),
            dependency=last.get("dependency") or "none recorded",
            rejected=list(last.get("rejected") or []),
            measured=self._measured_standing(last.get("measured")),
            evidence=[self._evidence_standing(str(item)) for item in last.get("evidence") or ()],
            base_since=base,
            note=("What the last run of your track recorded for the run after it (record_handoff): advisory, "
                  "binding nothing; the measurement and each evidence item carry their standing now, and an "
                  "evaluation a stop or memory ended is unmeasured, not a result. Decide what to make of it."))

    def _measured_standing(self, measured: object) -> dict | str:
        if not isinstance(measured, dict) or not measured.get("job"):
            return "no evaluation of that run recorded"
        return dict(measured, standing=self._job_standing(str(measured["job"])))

    def _evidence_standing(self, item: str) -> dict:
        if _OBSERVATION.fullmatch(item):
            store = getattr(self, "observations", None)
            stored = store is not None and (Path(store.directory) / f"{item}.json.gz").is_file()
            return dict(id=item, standing="stored result; read_observation(id=) reads it" if stored
                        else "no stored result by that id")
        if _SEQUENCE.fullmatch(item):
            now = self.repository.sequence() if hasattr(self.repository, "sequence") else None
            moved = (now - int(item)) if now is not None else None
            return dict(id=item, standing=(f"sequence of the base; {moved} operations landed since" if moved
                                            else "sequence of the base; unchanged since"))
        standing = self._job_standing(item)
        return dict(id=item, standing=standing)

    def _job_standing(self, identifier: str) -> str:
        """An evaluation job's standing in the words of its status: measured, or unmeasured and why."""
        service = getattr(self, "workspace", None)
        if service is None:
            return "not resolved: no workspace in this run"
        try:
            job = service.jobs.get(self.repository.track, identifier)
        except Exception:  # noqa: BLE001 - an unknown id is said, never raised into the run opening
            return "not resolved: not an observation id, a sequence or an evaluation job of this track"
        status = str(job.get("status") or "")
        error = str(job.get("error") or "")
        if status == "finished":
            return "measured: finished (read_job_artifact reads its result)"
        if status == "failed":
            from ..program_errors import out_of_memory
            if out_of_memory(None, error):
                return "unmeasured: ended for memory (" + error.splitlines()[0][:200] + ")"
            return "failed: " + (error.splitlines()[0][:200] if error else "no error recorded")
        if status == "interrupted":
            return "unmeasured: interrupted at a stop; it has no result and was not rerun"
        if status == "superseded":
            return "unmeasured: superseded by a later evaluation"
        return f"unmeasured: {status or 'unknown'}"
