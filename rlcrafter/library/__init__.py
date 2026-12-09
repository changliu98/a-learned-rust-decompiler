"""Library knowledge: the pinned toolchain's std as named facts (README.md).

``std_index`` indexes the dynamic std's exported functions by name.
Nothing here reads an input binary.
"""

# ---------------------------------------------------------------------------
# The library rows of a run (DESIGN.md 8.3, decision 10): every function
# program gets the pinned toolchain's std as ``library_function`` facts, from
# the index ``rlcrafter.library.std_index`` writes.  The index is found at
# ``RLCRAFTER_LIBRARY_INDEX`` or at the module's default path; a run without
# one carries no library rows and says so in read_guidance.

import functools
import os
from pathlib import Path

INDEX_VARIABLE = "RLCRAFTER_LIBRARY_INDEX"
RELATION = "library_function"


def index_path() -> Path:
    """Where this run reads the std index: the switch, else the module's default."""

    from .std_index import default_output

    named = os.environ.get(INDEX_VARIABLE, "").strip()
    return Path(named) if named else default_output()


@functools.lru_cache(maxsize=4)
def _rows(location: str, _mtime_ns: int, _size: int) -> tuple[tuple[object, ...], ...]:
    from .std_index import load_library

    return tuple(tuple(row) for row in load_library(location))


def library_rows() -> tuple[tuple[object, ...], ...]:
    """The ``library_function(library, function, name, symbol)`` rows, or () with no index."""

    path = index_path()
    try:
        state = path.stat()
    except OSError:
        return ()
    return _rows(str(path), state.st_mtime_ns, state.st_size)


def library_facts():
    """The rows as facts for the knowledge base: ``(relation, values, provenance)`` triples."""

    from ..engine.provenance import Derivation

    path = index_path()
    provenance = Derivation(
        "library", source=str(path),
        detail="the pinned toolchain's std, indexed by rlcrafter.library.std_index; language knowledge, not the input's",
    )
    return tuple((RELATION, values, provenance) for values in library_rows())


def library_state() -> dict[str, object]:
    """What read_guidance says about the library module in this run."""

    path = index_path()
    rows = library_rows()
    state: dict[str, object] = {
        "index": str(path),
        "switch": INDEX_VARIABLE,
        "present": bool(rows),
        "relations": {RELATION: "library function name symbol"},
        "rows": len(rows),
    }
    if rows:
        state["says"] = (
            f"{len(rows)} library_function rows of the pinned toolchain's std are in every function "
            "program: language knowledge the steps granted library_function may read."
        )
    else:
        state["says"] = (
            f"no std index at {path}: library_function has no rows in this run "
            "(write one with python -m rlcrafter.library.std_index)."
        )
    return state
