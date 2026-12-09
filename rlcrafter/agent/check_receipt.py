"""The last complete whole-input check, kept so a restart can serve it.

Chang, 2026-10-10: "reuse the last complete measurement".  A worker restart ran
the whole opening check again -- on coreutils dd, 479 labels over four ELFs, an
hour and a half or more -- even when nothing it depends on had moved: of the
ten whole-program opening checks of the dd campaign, three re-measured a rule
revision already measured whole (4.2 h).  The learner's own ``check`` already
refuses a repeat on an unchanged revision (Chang, 2026-10-06); this is the same
rule for the controller's opening measurement, kept across processes.

After every complete check of the whole input in hand (``complete`` below),
the check's outcome is written beside the track's session with a receipt.
Since 2026-10-31 (Chang: "check the rule head, if the rule is the same, just
reuse result") the reuse ``key`` is the rule head and the input in hand only:
the receipt schema, the input's digest and label bindings, the presentation and
the published rule revision. DESIGN 20.167 also keys the behavioral test contract:
stricter tests need a new measurement; unrelated framework patches do not.
At startup the controller serves the stored
outcome instead of evaluating when those still match; a different revision or
input, a check that timed out, a harness fault or a verdict that would read
differently on a quieter node measures again.  Served outcomes say so
(``served_from``).  The receipt is a cache of a measurement, never a source of
truth: an unreadable or mismatched one costs one ordinary check.

What measured the outcome -- the measuring framework (``framework_digest``),
the training runtime, the oracle/toolchain/backend identity, the learning
limits, the readability threshold and the early-stop target -- is recorded in
the receipt as ``measured_with`` for readers and is never compared.  Before
2026-10-31 those were key components, and the oracle identity's digest of every
package ``.py`` file re-measured an unchanged rule head after any prompt,
controller or transport patch (the 2026-10-31 18:52Z opening: 727 s).

``framework_digest`` keeps its earlier definition (2026-10-14, 2026-10-18): the
package outside the conversation layer (``_CONVERSATION_LAYER``) and
``limits.yaml`` by its measured settings, without its ``concurrency`` sections
(``_UNMEASURED_LIMIT_SECTIONS``).
"""

from __future__ import annotations

from functools import lru_cache
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Mapping

SCHEMA = "rlcrafter.check-receipt.v1"
_RECEIPT = "CHECK_RECEIPT.json"
_OUTCOME = "CHECK_OUTCOME.json.gz"


# The conversation, transport, workspace and operator layers of the package:
# code that decides what the model is told and how, never what a check
# measures.  A patch here leaves the last complete measurement valid (Chang,
# 2026-10-14: 55 opening checks in the dd campaign, one served; every framework
# patch invalidated the receipt).  Anything NOT listed is part of the
# measurement identity by default, so a new module is covered until someone
# shows it cannot change a measurement and adds it here.
_CONVERSATION_LAYER = frozenset({
    "agent/controller.py", "agent/prompts.py", "agent/session.py", "agent/observation.py",
    "agent/paging.py", "agent/provider.py", "agent/schema.py", "agent/trigger.py", "agent/team.py",
    "agent/team_evidence.py", "agent/memo.py",
    "agent/tools/dispatch.py", "agent/tools/notes.py", "agent/tools/notice.py", "agent/tools/team.py",
    "agent/tools/workspace.py", "agent/tools/research.py", "agent/tools/claims.py", "agent/tools/rules.py",
    "agent/tools/source.py", "agent/tools/compiler.py", "agent/tools/toolchain.py", "agent/tools/probe.py",
    "agent/tools/facts.py",
    "workspace/service.py", "workspace/jobs.py", "workspace/shell.py", "workspace/files.py",
    "state_storage.py", "training_bundle.py",
})

# Bundle entries the measurement does not depend on: the package itself (the
# running code is digested above, by content) and the SDK transport.
# Data, the reference library index, the metrics tool, the readability driver
# and the reader boundary all stay in.
_BUNDLE_UNMEASURED = ("app/rlcrafter/", "app/codex-sdk/")


def _measured_framework_file(relative: str) -> bool:
    return relative not in _CONVERSATION_LAYER


@lru_cache(maxsize=4)
def framework_digest(root: str | None = None) -> str:
    """The measuring framework by content: every Python, YAML and contract file of the package
    outside the conversation layer (``_CONVERSATION_LAYER``), so a prompt or transport patch keeps
    the last complete measurement servable and an engine, step, contract or limit change does not."""

    base = Path(root) if root is not None else Path(__file__).resolve().parent.parent
    digest = hashlib.sha256()
    for path in sorted(base.rglob("*")):
        if path.suffix not in {".py", ".yaml", ".yml"} or "__pycache__" in path.parts or not path.is_file():
            continue
        relative = path.relative_to(base).as_posix()
        if not _measured_framework_file(relative):
            continue
        content = path.read_bytes()
        if relative == "limits.yaml":
            content = measured_limits(content)
        digest.update(relative.encode() + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


# The sections of limits.yaml that set only how much runs at once (see the
# module docstring); every other section is part of the measurement identity.
_UNMEASURED_LIMIT_SECTIONS = frozenset({"concurrency"})


def measured_limits(raw: bytes) -> bytes:
    """limits.yaml as the measurement depends on it: its settings, canonically
    spelled, without the ``_UNMEASURED_LIMIT_SECTIONS`` of the defaults and of
    every profile.  A file that does not parse as the expected shape keeps its
    bytes, so it still moves the key and the limits loader refuses it by name."""

    import yaml

    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    if not isinstance(document, dict) or not isinstance(document.get("defaults"), dict) \
            or not isinstance(document.get("profiles"), dict):
        return raw

    def measured(section):
        if not isinstance(section, dict):
            return section
        return {name: value for name, value in section.items() if name not in _UNMEASURED_LIMIT_SECTIONS}

    canonical = dict(document, defaults=measured(document["defaults"]),
                     profiles={name: measured(fields) for name, fields in document["profiles"].items()})
    return json.dumps(canonical, sort_keys=True, default=str, separators=(",", ":")).encode()


def measured_bundle_digest(files: Mapping[str, str], *, root: Path | None = None) -> str:
    """The frozen bundle inventory without its unmeasured entries (``_BUNDLE_UNMEASURED``)."""

    digest = hashlib.sha256()
    for name in sorted(files):
        if any(name.startswith(prefix) for prefix in _BUNDLE_UNMEASURED):
            continue
        content = (root / name).read_bytes() if root is not None else str(files[name]).encode()
        digest.update(name.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def runtime_marker() -> dict[str, object] | None:
    """The training runtime's own receipt (schema, image), when this is one."""

    try:
        from ..training_isolation import MARKER, read_json
        marker = read_json(MARKER)
    except Exception:  # noqa: BLE001 - outside the training runtime there is none
        return None
    if not isinstance(marker, Mapping):
        return None
    return {key: marker.get(key) for key in ("schema", "image")}


def training_runtime() -> dict[str, object] | None:
    """What of the training runtime a measurement depends on: the image, and the bundle's
    measured entries (``measured_bundle_digest``), computed from actual content."""

    marker = runtime_marker()
    if marker is None:
        return None
    try:
        from ..training_isolation import TRAINING, read_json
        inventory = read_json(TRAINING / "BUNDLE.json")
        files = inventory.get("files") if isinstance(inventory, Mapping) else None
    except Exception:  # noqa: BLE001 - outside a bundle there is no inventory
        files = None
    # The inventory as the bundle records it (names and recorded values); its
    # content is never read back for a receipt (no integrity hashing unless necessary).
    measured = measured_bundle_digest(files) if isinstance(files, Mapping) else None
    return {"schema": marker.get("schema"), "image": marker.get("image"), "measured_bundle": measured}


def key_of(components: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(components, sort_keys=True, default=str,
                                     separators=(",", ":")).encode()).hexdigest()


def complete(*, draw, judged, verdict, harness_ok: bool = True) -> tuple[bool, list[str]]:
    """Whether a whole-input check is a measurement a restart may serve, and why not.

    Refused labels are measurements like any other; what disqualifies is what
    would read differently if run again: a program that timed out, a harness
    or judge fault, or a verdict ``_memoisable`` would not serve a peer
    (an environment or advisory refusal, an unfinished test, an unscored
    readability).
    """

    from .tools.evaluation import _memoisable, _timed_out
    from .tools.feedback import _unmeasured
    from ..pipeline.decompiler import EmissionRefused

    reasons: list[str] = []
    if not harness_ok:
        reasons.append("the check failed inside the harness")
    timed_out = sorted({run.function for run in getattr(draw, "runs", ()) or ()
                        if run.error is not None and _timed_out(run.error)})
    if timed_out:
        reasons.append(f"{len(timed_out)} label(s) timed out ({', '.join(timed_out[:3])})")
    failed = sorted({run.function for run in getattr(draw, "runs", ()) or ()
                     if run.error is not None and run.function not in timed_out
                     and (not isinstance(run.error, EmissionRefused) or _unmeasured(run.error))})
    if failed:
        # Only an assembler's named refusal is a completed negative emission
        # measurement. Slot/storage failures, interrupted engines and unknown
        # exceptions must be retried, even when nothing reached the oracle.
        reasons.append(f"{len(failed)} label(s) have no completed emission measurement "
                       f"({', '.join(failed[:3])})")
    if getattr(judged, "error", None) is not None:
        reasons.append("the oracle reported an infrastructure fault")
    if verdict is not None and not _memoisable(verdict):
        reasons.append("a verdict would not repeat on a quieter node (environment, advisory or unfinished)")
    return not reasons, reasons


def plain(value: object) -> object:
    """A check outcome as plain JSON: mappings, sequences, scalars; a snapshot where one exists."""

    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((plain(item) for item in value), key=repr)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    snapshot = getattr(value, "snapshot", None)
    if callable(snapshot):
        return plain(snapshot())
    return str(value)


def _directory(repository) -> Path:
    return Path(repository.session_path).parent


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def store(repository, components: Mapping[str, object], outcome: Mapping[str, object], *,
          tool: str, sequence: int, verdict: Mapping[str, object] | None,
          complete_: bool, reasons: list[str],
          measured_with: Mapping[str, object] | None = None) -> dict[str, object]:
    """Keep one whole-input check: its outcome, then the receipt that names it (in that order)."""

    directory = _directory(repository)
    receipt = {
        "schema": SCHEMA, "key": key_of(components), "components": dict(components),
        "tool": tool, "staged_rules": sequence, "complete": complete_, "not_complete": reasons,
        "rotation_verdict": plain(verdict),
        # Information beside the key, never compared: what measured this
        # outcome, and which exact runtime image it ran in.
        "measured_with": plain(measured_with or {}),
        "runtime_marker": runtime_marker(),
    }
    if complete_:
        payload = gzip.compress(json.dumps(plain(outcome), sort_keys=True).encode("utf-8"), 6)
        _write_atomic(directory / _OUTCOME, payload)
    _write_atomic(directory / _RECEIPT, (json.dumps(receipt, indent=2, sort_keys=True, default=str) + "\n").encode())
    return {key: receipt[key] for key in ("key", "tool", "staged_rules", "complete", "not_complete")}


def load(repository, components: Mapping[str, object]) -> tuple[dict | None, dict | None, str]:
    """The stored outcome and receipt when every key component still matches: (outcome, receipt, why not).

    Each key component is compared with the receipt's own record of it, so a
    receipt stored with components that are no longer part of the key (before
    2026-10-31) still serves when its rule head and input match.
    """

    directory = _directory(repository)
    try:
        receipt = json.loads((directory / _RECEIPT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None, "no stored check for this track"
    except (OSError, ValueError) as error:
        return None, None, f"the stored check receipt is unreadable: {error}"
    if not isinstance(receipt, dict) or receipt.get("schema") != SCHEMA:
        return None, None, "the stored check receipt has another schema"
    if not receipt.get("complete"):
        return None, receipt, "the last check was not complete: " + "; ".join(receipt.get("not_complete") or ())
    stored = receipt.get("components")
    stored = stored if isinstance(stored, dict) else {}
    # JSON has no tuples: compare in the form the receipt stored.
    current = json.loads(json.dumps(dict(components), sort_keys=True, default=str))
    moved = sorted(name for name in current if stored.get(name) != current[name])
    if moved:
        return None, receipt, "changed since the last complete check: " + ", ".join(moved)
    try:
        payload = (directory / _OUTCOME).read_bytes()
    except OSError as error:
        return None, receipt, f"the stored outcome is unreadable: {error}"
    try:
        outcome = json.loads(gzip.decompress(payload).decode("utf-8"))
    except (OSError, ValueError, EOFError) as error:
        return None, receipt, f"the stored outcome is unreadable: {error}"
    return outcome, receipt, ""


__all__ = ["SCHEMA", "complete", "framework_digest", "key_of", "load", "measured_bundle_digest", "plain",
           "runtime_marker", "store", "training_runtime"]
