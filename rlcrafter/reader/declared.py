"""The declared interface of one function input (contracts/declared.yaml; DESIGN 20.203).

Chang, 2026-11-16: rules receive each function's source signature and the
definitions of the types it names, never bodies. Preparation
(``rlcrafter.prepare.declared``) writes one document per label beside the frozen
training set, ``declared/<label>.json``; this module is the trusted reader of
that document. It validates and loads; it derives nothing. An input without a
document has no ``declared_*`` rows.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SCHEMA = "rlcrafter.declared-interface.v1"
DIRECTORY = "declared"
# Checked against contracts/declared.yaml by steps.verify_contracts.
COLUMNS: dict[str, tuple[str, ...]] = {
    "declared_signature": ("function", "text"),
    "declared_impl": ("function", "kind", "header"),
    "declared_param": ("function", "index", "name", "type", "text"),
    "declared_result": ("function", "type", "text"),
    "declared_type": ("type", "kind", "name", "size", "align"),
    "declared_type_arg": ("type", "index", "argument"),
    "declared_type_length": ("type", "length"),
    "declared_field": ("type", "index", "name", "field", "offset", "size", "access"),
    "declared_variant": ("type", "index", "name", "payload"),
    "declared_discriminant": ("type", "index", "value"),
    "declared_tag": ("type", "offset", "size"),
}
INTEGER_COLUMNS = frozenset({"function", "index", "type", "argument", "length", "field", "offset", "size", "align",
                             "payload", "value"})


class DeclaredError(ValueError):
    """A declared-interface document that is not what its label's input admits."""


def artifact(training: str | Path, label: str) -> Path:
    """Where the label's document lives beside the frozen training set at ``training``."""

    return Path(training).parent / DIRECTORY / f"{label}.json"


def check_rows(rows: object, *, entry: int, where: str) -> tuple[tuple[str, tuple], ...]:
    """Every row a documented relation with its columns' arity and cell types, bound to ``entry``."""

    if not isinstance(rows, list):
        raise DeclaredError(f"{where}: rows must be a list")
    checked = []
    for number, row in enumerate(rows):
        if not (isinstance(row, list) and len(row) == 2 and isinstance(row[0], str) and isinstance(row[1], list)):
            raise DeclaredError(f"{where}: row {number} is not [relation, values]")
        relation, values = row
        columns = COLUMNS.get(relation)
        if columns is None:
            raise DeclaredError(f"{where}: row {number} names {relation!r}, which contracts/declared.yaml does not document")
        if len(values) != len(columns):
            raise DeclaredError(f"{where}: {relation} row {number} has {len(values)} cells for {len(columns)} columns")
        for column, value in zip(columns, values):
            integer = type(value) is int
            if (column in INTEGER_COLUMNS) != integer or not (integer or isinstance(value, str)):
                raise DeclaredError(f"{where}: {relation}.{column} of row {number} holds {value!r}")
        if columns[0] == "function" and values[0] != entry:
            raise DeclaredError(f"{where}: {relation} row {number} names function {values[0]}, not the entry {entry}")
        checked.append((relation, tuple(values)))
    return tuple(checked)


def load(path: str | Path, *, label: str, entry: int) -> tuple[tuple[tuple[str, tuple], ...], str]:
    """The rows of ``label``'s document and the document's sha256; a document of another input is refused."""

    path = Path(path)
    try:
        data = path.read_bytes()
        document = json.loads(data)
    except (OSError, UnicodeError, ValueError) as error:
        raise DeclaredError(f"{path}: cannot read the declared interface: {error}") from error
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise DeclaredError(f"{path}: expected a {SCHEMA} document")
    if document.get("label") != label or document.get("entry") != entry:
        raise DeclaredError(f"{path}: the document is bound to {document.get('label')!r} at "
                            f"{document.get('entry')!r}, not to {label!r} at {entry}")
    return check_rows(document.get("rows"), entry=entry, where=str(path)), hashlib.sha256(data).hexdigest()


def facts(module) -> tuple:
    """The input's declared rows as knowledge-base facts: ``(relation, values, provenance)`` triples."""

    rows = getattr(module, "declared", ())
    if not rows:
        return ()
    from ..engine.provenance import Derivation

    provenance = Derivation(
        "declared", source=str(getattr(module, "declared_source", "")),
        detail="the prepared signature and type definitions of this function (contracts/declared.yaml); "
               "declarations and layout only, never a body",
    )
    return tuple((relation, values, provenance) for relation, values in rows)
