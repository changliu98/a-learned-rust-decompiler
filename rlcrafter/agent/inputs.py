"""The input module, as trusted code describes it to the model:
identity, liftedness, masked provenance."""

from __future__ import annotations

import hashlib
import json
import random
import secrets
from pathlib import Path
from ..reader import module_functions
from ..reader.facts import AssemblyModule
from .errors import LLMError


_MODEL_PROVENANCE_SOURCES = {
    "binary": "<binary-input>",
    "emission": "<emitted-c>",
    "llvm": "<llvm-input>",
    "oracle": "<oracle-run>",
    "frontend": "<assembly-input>",
}


def _model_trace(value: object) -> object:
    """Hide target filenames without removing provenance from model traces."""

    if isinstance(value, list):
        return [_model_trace(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {name: _model_trace(item) for name, item in value.items()}
    kind = result.get("kind")
    label = _MODEL_PROVENANCE_SOURCES.get(kind) if isinstance(kind, str) else None
    if label is not None and result.get("source"):
        result["source"] = label
    return result


def _module_is_lifted(llvm: AssemblyModule) -> bool:
    """Whether this input carries a lifter's annotation layer at all.

    The same relation gates the emitter's lifted counts and the oracle's
    runtime cuts: a chunk exists exactly where the frontend published its
    guest register file.  Read off the module's own facts rather than its
    symbol names, because the masked corpus erases names and the facts are
    the frontend's to state.
    """

    return any(
        fact.relation == "lift_guest_state_pointer" for fact in llvm.facts
    )


def _module_functions(llvm: AssemblyModule) -> tuple[str, ...]:
    """The functions one loaded module defines."""

    return module_functions(llvm)


def _source_digest(llvm: AssemblyModule) -> str:
    """Identify the input without persisting or re-exposing its filename."""

    return llvm.source_digest


def _input_read(llvm: AssemblyModule) -> str:
    """How the input's ELF(s) were read, off the input itself (DESIGN 20.38).

    A training input says so (``ElfInput.input_read``, ``Batch.input_read``);
    a standalone module read from an entry carries ``capstone_entry`` rows,
    one read whole carries none.
    """

    read = getattr(llvm, "input_read", None)
    if isinstance(read, str) and read:
        return read
    facts = getattr(llvm, "facts", ()) or ()
    if getattr(llvm, "function_entry", None) is not None:
        return "function"
    return "label_entries" if any(fact.relation == "capstone_entry" for fact in facts) else "whole_elf"


def _frozen_training_set(corpus: Path) -> bool:
    from ..reader.training import is_training_set

    return is_training_set(corpus)


def sample_check_input(
    llvm: AssemblyModule, count: int, corpus: Path | None,
) -> tuple[AssemblyModule, dict[str, object]]:
    """One random TRAIN batch, retaining its module's whole oracle reference.

    Corpus rotation positions can repeat the same module/function pair. Union
    the published learn lists before sampling; helpers and held-out lists never
    enter the population. Single-partition layouts draw all TRAIN functions
    from one uniformly selected module; partitioned layouts retain the visible
    draw's function count. No corpus means the explicitly loaded input is the
    entire allowed population, so --function is never silently widened.
    """

    from ..reader import rescope_module

    if count < 1:
        raise LLMError("check needs a nonempty visible function batch")
    seed = secrets.randbits(64)
    rng = random.Random(seed)
    receipt: dict[str, object] = {
        "kind": "random_train_batch", "seed": seed, "size": count,
        "replacement": False,
    }
    if corpus is None:
        names = list(_module_functions(llvm))
        if len(names) < count:
            raise LLMError("the loaded input is smaller than check's batch size")
        chosen = sorted(rng.sample(names, count))
        sampled = rescope_module(llvm, tuple(chosen))
        receipt.update(
            population="loaded_input", population_functions=len(names),
            module_functions=len(names),
            note="No TRAIN corpus was supplied; only the explicitly loaded functions are eligible.",
        )
    elif _frozen_training_set(corpus):
        # The frozen training set (rlcrafter/reader/training.py): a check draws as
        # many source functions as the round's own draw holds, every level of
        # each, and loads each binary alone.  Nothing is batched on disk.
        from ..reader.training import TrainingSet

        training = TrainingSet.load(corpus)
        binaries = getattr(llvm, "binaries", None)
        functions = len({binary.function for binary in binaries}) if binaries else max(1, count)
        try:
            sampled = training.draw(functions=functions, seed=seed)
        except ValueError as error:
            raise LLMError(f"cannot draw check's TRAIN batch from {corpus}: {error}") from error
        receipt.update(
            population="frozen_training_set", corpus=str(training.path),
            population_functions=len(training.functions), population_binaries=len(training.rows),
            method=sampled.draw["rule"], unit="binary", batch_functions=functions,
            size=len(sampled.binaries), functions=list(sampled.function_identities),
            source_functions=sampled.draw["functions"], module=sampled.source_name,
            source_digest=_source_digest(sampled),
        )
        return sampled, receipt
    else:
        try:
            payload = corpus.read_bytes()
            document = json.loads(payload)
        except (OSError, ValueError) as error:
            raise LLMError(f"cannot read check's TRAIN corpus {corpus}: {error}") from error
        objects = document.get("objects") if isinstance(document, dict) else None
        if not isinstance(objects, list) or not objects:
            raise LLMError("check's TRAIN corpus must contain a nonempty objects list")
        layout = document.get("layout")
        whole_module = isinstance(layout, dict) and layout.get("partitions_per_batch") == 1
        populations: dict[str, set[str]] = {}
        levels: dict[str, dict[str, str]] = {}
        hashes: dict[str, str] = {}
        for obj in objects:
            if not isinstance(obj, dict):
                raise LLMError("check's TRAIN corpus contains a non-object entry")
            module, learn = obj.get("module"), obj.get("learn")
            if (not isinstance(module, str) or not module or
                    not isinstance(learn, list) or not learn or
                    any(not isinstance(name, str) or not name for name in learn)):
                raise LLMError("every check corpus object must declare a module and nonempty TRAIN learn list")
            populations.setdefault(module, set()).update(learn)
            declared_levels = obj.get("function_levels") or {}
            if not isinstance(declared_levels, dict):
                raise LLMError(f"invalid function_levels in check corpus for {module}")
            for name in learn:
                level = declared_levels.get(name)
                if level is not None:
                    if not isinstance(level, str):
                        raise LLMError(f"invalid optimization level for {module}/{name}")
                    known = levels.setdefault(module, {})
                    if known.setdefault(name, level.lower()) != level.lower():
                        raise LLMError(f"conflicting optimization levels for {module}/{name}")
        total = sum(map(len, populations.values()))
        if whole_module:
            if any(set(obj["learn"]) != populations[obj["module"]] for obj in objects):
                raise LLMError("check's single-partition layout contains partial TRAIN module scopes")
            # One module is the visible draw in this layout. Uniform module
            # selection gives every eligible (module, function) the same
            # inclusion probability, regardless of its module's size.
            module = rng.choice(sorted(populations))
            names = sorted(populations[module])
            chosen = names
            method = "uniform module, then all its published TRAIN functions"
            receipt.update(
                unit="train_module", round_start_size=count,
                target_batch_size=layout.get("target_batch_size"),
            )
        else:
            # A module with fewer eligible functions than the batch size is a
            # short draw (a grouped corpus's last batch is one), never excluded
            # and never refused; the receipt says the draw was short.
            position = rng.randrange(total)
            for module in sorted(populations):
                names = sorted(populations[module])
                if position < len(names):
                    break
                position -= len(names)
            groups: dict[str, list[str]] = {}
            for name in names:
                level = levels.get(module, {}).get(name)
                if level in {"o0", "o1", "o2", "o3"}:
                    groups.setdefault(level, []).append(name)
            take = min(count, len(names))
            if take < count:
                receipt["short_batch"] = (
                    f"the drawn module publishes {len(names)} eligible functions, fewer than the "
                    f"batch size {count}; all of them are the draw"
                )
            if len(groups) == 4 and take >= 4:
                # A random check is still a mixed-optimization learner input.
                # Reserve one random member of each level, then fill randomly.
                chosen = [rng.choice(groups[level]) for level in sorted(groups)]
                remaining = sorted(set(names) - set(chosen))
                chosen = sorted(chosen + rng.sample(remaining, take - len(chosen)))
                receipt["mixing"] = "one random function per O0-O3 level, then uniform remaining functions"
            else:
                chosen = sorted(rng.sample(names, take))
            method = "module weighted by eligible count, then functions without replacement"
        path = Path(module).resolve()
        try:
            source = path.read_bytes()
        except OSError as error:
            raise LLMError(f"cannot load check's sampled TRAIN module {module}: {error}") from error
        # A grouped module is a gzipped fact cache (grouped-b8/*.json.gz)
        # and a standalone build may be an ELF: the reader decodes either,
        # so the bytes are never read as UTF-8 text here.
        from ..reader.loader import load_asm

        sampled = load_asm(path, functions=tuple(chosen))
        receipt.update(
            population="published_train", corpus=str(corpus),
            population_functions=total, population_modules=len(populations),
            module_functions=len(names),
            method=method,
            function_levels={name: levels.get(module, {}).get(name) for name in chosen},
        )
    actual = set(_module_functions(sampled))
    if actual != set(chosen):
        raise LLMError("the sampled TRAIN module did not load exactly the selected function names")
    receipt.update(size=len(chosen), functions=chosen, module=sampled.source_name,
                   source_digest=_source_digest(sampled))
    return sampled, receipt
