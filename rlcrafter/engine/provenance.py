"""Stable identities and bounded derivations for schema-free facts."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from json.encoder import encode_basestring


Scalar = str | int | bool | None
_DISPLAY_LIMIT = 8_000


def display(value: Scalar) -> Scalar:
    if isinstance(value, str) and len(value) > _DISPLAY_LIMIT:
        omitted = len(value) - _DISPLAY_LIMIT
        return value[:_DISPLAY_LIMIT] + f"... <{omitted} characters omitted>"
    return value


def _typed_json(value: Scalar) -> str:
    """Spell the exact compact JSON fragment used by stable identities.

    This is deliberately equivalent to ``json.dumps(_typed(value), ...)`` but
    avoids constructing a dictionary and a fresh JSON encoder for every scalar
    of every frontend row.  A coreutils module mints more than a million fact
    ids, so that generic object-building path was a material loader cost.
    """

    if value is None:
        return '{"type":"null"}'
    if isinstance(value, bool):
        return '{"type":"bool","value":' + ("true" if value else "false") + "}"
    if isinstance(value, int):
        return f'{{"type":"int","value":{value}}}'
    return '{"type":"string","value":' + encode_basestring(value) + "}"


def _identity_payload(kind: str, values: tuple[Scalar, ...]) -> bytes:
    return (
        "["
        + encode_basestring(kind)
        + ",["
        + ",".join(_typed_json(value) for value in values)
        + "]]"
    ).encode("utf-8")


def fact_id(relation: str, values: tuple[Scalar, ...]) -> str:
    """Return a deterministic, type-sensitive identity for one relation row."""
    payload = _identity_payload(relation, values)
    return "fact:" + hashlib.sha256(payload).hexdigest()[:24]


# The scalar-cell encoding: how one Ink scalar is carried as a signed 64-bit
# integer by an engine whose value domain is i64 (the FlowLog interpreter
# backend).  This is the NORMATIVE spec — ``structure_id`` below is defined
# over these cells, and the Rust twin generated into every FlowLog program by
# ``rlcrafter.engine.flowlog_interp_backend`` implements exactly the same bytes.
# Changing anything here changes every minted identity; start a new FlowLog
# cache directory alongside (its units are keyed on rule text and input rows,
# not on this encoding).
#
#   cell(v) = v itself            for ints with |v| < 2**61 ("self" range;
#                                 minted ids land in [2**32, 2**61) so a
#                                 minted id is its own cell, which is what
#                                 makes uuid-of-uuid agree across engines)
#   cell(v) = handle(v)           for everything else: strings, booleans,
#                                 null, and out-of-range integers
#   handle(v) = 2**62 | (H(tag+payload) mod 2**62)      in [2**62, 2**63)
#     tag+payload: b"n" | b"b0"/b"b1" | b"i"+decimal | b"s"+utf8
#   H(x) = first 8 bytes of SHA-256(x), big-endian, as u64
#
# The two ranges are disjoint: a handle can never equal a self-represented
# integer, so decoding a cell is a dictionary lookup for the handle range and
# the identity everywhere else.  A cross-content hash collision inside the
# handle range is the same astronomically-unlikely event the uuid collision
# map below already guards, and is accepted at the same odds.
_SELF_INT_BOUND = 1 << 61
_HANDLE_BASE = 1 << 62
_MINT_BASE = 1 << 32
_MINT_SPAN = (1 << 61) - (1 << 32)


def _handle(value: Scalar) -> int:
    if value is None:
        payload = b"n"
    elif isinstance(value, bool):
        payload = b"b1" if value else b"b0"
    elif isinstance(value, int):
        payload = b"i" + str(value).encode("ascii")
    else:
        payload = b"s" + value.encode("utf-8")
    hashed = int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")
    return _HANDLE_BASE | (hashed % _HANDLE_BASE)


def scalar_cell(value: Scalar) -> int:
    """The i64 cell an external i64-domain engine holds for one scalar."""

    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and -_SELF_INT_BOUND < value < _SELF_INT_BOUND
    ):
        return value
    return _handle(value)


def structure_id(kind: str, values: tuple[Scalar, ...]) -> int:
    """Return a stable 61-bit identity in [2**32, 2**61) for one element.

    This is what the rule language's ``uuid`` function computes.
    Identity is content: the same kind and origin values always give the same id,
    so structure ids never depend on evaluation order and stay comparable across
    runs and rule revisions, like :func:`fact_id` for rows.  The kind string is a
    namespace ("node/block", "stmt/phicopy", ...), so elements minted from the
    same origin for different purposes cannot collide by construction.

    The hash is taken over the *scalar cells* of the origin values rather than
    their raw content, so an i64-domain engine computing over cells and this
    process computing over scalars mint the identical id — including when an
    origin is itself a minted id, which is its own cell by construction.  The
    result deliberately sits inside the self-represented integer range and
    above ``2**32``, keeping every diagnostic that treats small integers as
    positions/arities and large ones as candidate mints valid.
    """
    payload = (
        b"u"
        + kind.encode("utf-8")
        + b"\x00"
        + b"".join(
            scalar_cell(value).to_bytes(8, "big", signed=True) for value in values
        )
    )
    hashed = int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")
    return _MINT_BASE + (hashed % _MINT_SPAN)


@dataclass(frozen=True)
class FactRef:
    identifier: str
    relation: str
    values: tuple[Scalar, ...]

    def snapshot(self) -> dict[str, object]:
        return {
            "fact_id": self.identifier,
            "relation": self.relation,
            "values": [display(value) for value in self.values],
        }


@dataclass(frozen=True)
class Derivation:
    """One bounded witness for why a fact exists."""

    kind: str
    source: str = ""
    line: int = 0
    column: int = 0
    rule_id: str = ""
    parents: tuple[str, ...] = ()
    detail: str = ""
    revision: str = ""

    def snapshot(self) -> dict[str, object]:
        result: dict[str, object] = {"kind": self.kind}
        for name in ("source", "rule_id", "detail", "revision"):
            value = getattr(self, name)
            if value:
                result[name] = display(value)
        if self.line:
            result["line"] = self.line
        if self.column:
            result["column"] = self.column
        if self.parents:
            result["parents"] = list(self.parents)
        return result


# A Datalog landing whose witness is found when a reader asks for it (DESIGN
# 2.11).  The knowledge base records nothing per row for it; ``derivations``
# and ``trace`` resolve the first witness on request, in the rule and row order
# the eager re-join used.  Compared by identity, never by value.
ON_REQUEST = Derivation("datalog", detail="witness on request")


__all__ = [
    "Derivation",
    "FactRef",
    "ON_REQUEST",
    "Scalar",
    "display",
    "fact_id",
    "scalar_cell",
    "structure_id",
]
