"""The predicted source signature of a recovered function, read and measured (DESIGN 20.29, 20.32).

contracts/signature.yaml documents the rows. ``read_predictions`` reads them
once per program, before its knowledge base is released, for the entry of
every presented label; ``reading`` compares one prediction, position by
position, with the label's own source signature (its test record's header,
which its tests call). Every row is unconditional: a parameter with two type
nodes reads invalid, naming it. Trusted code spells and compares only: it
repairs no prediction, and the reading decides nothing.
"""
from __future__ import annotations

from collections import defaultdict
import re
from typing import Iterable, Mapping

RELATIONS = {"signature_param": 3, "signature_result": 2, "signature_type": 2,
             "signature_type_arg": 3, "signature_type_length": 2}
# Structural constructors and how many arguments each takes (None: any, the tuple).
_STRUCTURAL = {"&": 1, "&mut": 1, "*const": 1, "*mut": 1, "[]": 1, "[;]": 1, "dyn": 1, "()": None}
_PREFIX = {"&": "&", "&mut": "&mut ", "*const": "*const ", "*mut": "*mut ", "dyn": "dyn "}
_PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")
_DEPTH = 32  # a deeper type is a cycle or a runaway tree
CALLABLE = frozenset({"exact", "adaptable"})


class _Invalid(ValueError):
    """The rows do not form a signature; the message says which row and why."""


def _rows(knowledge, relation):
    try:
        rows = knowledge.rows(relation)
    except (AttributeError, KeyError):
        return ()
    width = RELATIONS[relation]
    for row in rows:
        if len(row) != width:
            raise _Invalid(f"{relation} rows have {width} columns; {row!r} has {len(row)}")
    return rows


def _table(rows, key_width: int):
    table: dict = defaultdict(lambda: defaultdict(set)) if key_width == 2 else defaultdict(set)
    for row in rows:
        if key_width == 2:
            table[row[0]][row[1]].add(row[2])
        else:
            table[row[0]].add(row[1])
    return table


def read_predictions(knowledge, entries: Mapping[str, int], targets: Iterable[object] = ()) -> dict[str, dict]:
    """Each label's prediction for the function at its entry, read once from one program's rows.

    A label's entry names its function whether or not the rules made it a
    target; ``target`` says whether they did.
    """

    recovered = {target for target in targets if type(target) is int}
    try:
        params = _table(_rows(knowledge, "signature_param"), 2)
        results_ = _table(_rows(knowledge, "signature_result"), 1)
        tables = (_table(_rows(knowledge, "signature_type"), 1),
                  _table(_rows(knowledge, "signature_type_arg"), 2),
                  _table(_rows(knowledge, "signature_type_length"), 1))
    except _Invalid as error:
        return {label: dict(state="invalid", reason=str(error), target=entry in recovered)
                for label, entry in entries.items()}
    return {label: dict(_one(entry, params.get(entry, {}), results_.get(entry, set()), tables),
                        target=entry in recovered)
            for label, entry in entries.items()}


def _one(entry, params, results, tables) -> dict:
    if not params and not results:
        return dict(state="missing")
    try:
        indices = sorted(params, key=repr)
        if any(type(index) is not int for index in indices) or sorted(indices) != list(range(len(indices))):
            raise _Invalid(f"the signature_param indices of {entry:#x} must be 0..n-1, each once; "
                           f"they are {sorted(map(repr, indices))}")
        spelled = []
        for index in range(len(indices)):
            types = set(params[index])
            if len(types) != 1:
                raise _Invalid(f"parameter {index} of {entry:#x} has {len(types)} types; a parameter has one")
            spelled.append(_spell(next(iter(types)), tables, (), entry))
        results = set(results)
        if len(results) > 1:
            raise _Invalid(f"{entry:#x} has {len(results)} signature_result rows; a function returns one type")
        result = _spell(next(iter(results)), tables, (), entry) if results else "()"
    except _Invalid as error:
        return dict(state="invalid", reason=str(error))
    return dict(state="predicted", parameters=spelled, result=result)


def _spell(node, tables, path: tuple, entry=None) -> str:
    types, args, lengths = tables
    if node in path or len(path) >= _DEPTH:
        raise _Invalid(f"type node {node!r} is part of a cycle or of a tree deeper than {_DEPTH}")
    heads = types.get(node, set())
    if len(heads) != 1:
        raise _Invalid(f"type node {node!r} has {len(heads)} signature_type rows; a node names one head"
                       if heads else f"type node {node!r} has no signature_type row")
    head = next(iter(heads))
    if not isinstance(head, str):
        raise _Invalid(f"the constructor of type node {node!r} is {head!r}, not text")
    arguments = args.get(node, {})
    if any(type(index) is not int for index in arguments) or sorted(arguments) != list(range(len(arguments))):
        raise _Invalid(f"the arguments of type node {node!r} ({head}) must be indices 0..n-1, each once")
    if any(len(arguments[index]) != 1 for index in arguments):
        raise _Invalid(f"type node {node!r} ({head}) has two arguments at one index")
    inner = [_spell(next(iter(arguments[index])), tables, path + (node,), entry)
             for index in range(len(arguments))]
    if head in _STRUCTURAL:
        arity = _STRUCTURAL[head]
        if arity is not None and len(inner) != arity:
            raise _Invalid(f"{head} takes {arity} argument; type node {node!r} has {len(inner)}")
        if head in _PREFIX:
            return _PREFIX[head] + inner[0]
        if head == "[]":
            return f"[{inner[0]}]"
        if head == "[;]":
            length = lengths.get(node, set())
            value = next(iter(length)) if len(length) == 1 else None
            if type(value) is not int or value < 0:
                raise _Invalid(f"array type node {node!r} needs one non-negative signature_type_length")
            return f"[{inner[0]}; {value}]"
        return "()" if not inner else f"({inner[0]},)" if len(inner) == 1 else "(" + ", ".join(inner) + ")"
    if not _PATH.fullmatch(head):
        raise _Invalid(f"constructor {head!r} of type node {node!r} is not one head: name a primitive or a path "
                       "such as Vec, or one of & &mut *const *mut [] [;] () dyn; a generic argument is a "
                       "signature_type_arg row")
    return head + (f"<{', '.join(inner)}>" if inner else "")


def _head(text: str) -> str:
    from .harness import type_key

    key = type_key(text)
    for prefix in ("&mut", "&", "*const", "*mut", "dyn"):
        if key.startswith(prefix):
            return prefix
    if key.startswith("["):
        return "[;]" if ";" in key else "[]"
    if key.startswith("("):
        return "()"
    return key.split("<", 1)[0]


def _match(predicted: str | None, expected: str | None) -> str:
    from .harness import _integer_width, type_key
    from .oxidizer_eval import category_of

    if predicted is None:
        return "absent"
    if expected is None:
        return "extra"
    if type_key(predicted) == type_key(expected):
        return "exact"
    width = _integer_width(predicted)
    if width is not None and width == _integer_width(expected):
        return "adaptable"
    if _head(predicted) == _head(expected):
        return "constructor"
    if category_of(predicted)[0] == category_of(expected)[0]:
        return "category"
    return "different"


def _spelled(parameters, result: str) -> str:
    return f"fn({', '.join(parameters)})" + ("" if result in ("", "()") else f" -> {result}")


def reading(prediction: Mapping[str, object] | None, header: str | None) -> dict[str, object]:
    """One label's signature reading: its prediction against its own source signature."""

    if prediction is None:
        return dict(status="unmeasured", summary="this evaluation read no signature prediction")
    target = bool(prediction.get("target"))
    if not header:
        return dict(status="unmeasured", target=target, summary="the label has no source signature to compare")
    from .harness import parse_signature

    try:
        original = parse_signature(header)
    except ValueError as error:
        return dict(status="unmeasured", target=target, summary=f"its source header does not parse: {error}")
    expected = _spelled(original.parameters, original.result or "()")
    state = prediction.get("state")
    if state == "missing":
        return dict(status="missing" if target else "no_target", target=target, expected=expected,
                    summary=("the recovered target states no signature_param or signature_result"
                             if target else "no function is recovered at this entry yet"))
    if state == "invalid":
        return dict(status="invalid", target=target, expected=expected, reason=str(prediction.get("reason")),
                    summary=f"the signature rows do not form a signature: {prediction.get('reason')}")
    parameters, result = list(prediction.get("parameters") or ()), str(prediction.get("result") or "()")
    want = list(original.parameters)
    positions = [dict(position=f"param {index}",
                      predicted=parameters[index] if index < len(parameters) else None,
                      expected=want[index] if index < len(want) else None)
                 for index in range(max(len(parameters), len(want)))]
    positions.append(dict(position="result", predicted=result, expected=original.result or "()"))
    for position in positions:
        position["match"] = _match(position["predicted"], position["expected"])
    matches = [position["match"] for position in positions]
    if any(match in ("absent", "extra") for match in matches):
        status = "mismatch"
    elif all(match == "exact" for match in matches):
        status = "exact"
    elif all(match in CALLABLE for match in matches):
        status = "adaptable"
    elif any(match in ("exact", "adaptable", "constructor", "category") for match in matches):
        status = "partial"
    else:
        status = "mismatch"
    predicted = _spelled(parameters, result)
    differing = [f"{p['position']} {p['match']}" for p in positions if p["match"] != "exact"]
    return dict(status=status, target=target, expected=expected, predicted=predicted, positions=positions,
                summary=(f"predicted {predicted}; the label's signature is {expected}"
                         + (f" ({', '.join(differing)})" if differing else "")))


def metric(value: Mapping[str, object] | None) -> str:
    """The reading as one correctness metric: pass, fail, missing or not_applicable."""

    status = (value or {}).get("status")
    if status in CALLABLE:
        return "pass"
    if status in ("partial", "mismatch", "invalid"):
        return "fail"
    if status == "missing":
        return "missing"
    return "not_applicable"
