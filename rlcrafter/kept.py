"""Results kept in memory for reuse, bounded by size (DESIGN 20.222).

A store holds the results of one pure computation. Its user names what a result
is a function of -- the texts or digests that form the key -- and a kept result
is returned for an equal key and for nothing else. The oldest results are
dropped once the store passes its bound. Nothing here is written to disk, and a
new process starts empty.

A reading that failed is never kept: the computation runs again and refuses
again, in its own words.
"""
from __future__ import annotations

from collections import OrderedDict
import threading
from typing import Callable, Hashable

MISSING = object()


class Kept:
    """The newest results of one computation, at most ``bound`` units of weight."""

    def __init__(self, bound: int | Callable[[], int]):
        # A number, or a call that reads the bound where it is set (a limit).
        self._bound = bound
        self._rows: OrderedDict[Hashable, tuple[object, int]] = OrderedDict()
        self._lock = threading.Lock()
        self._held = 0
        self.hits = 0
        self.misses = 0

    def bound(self) -> int:
        return int(self._bound() if callable(self._bound) else self._bound)

    def get(self, key: Hashable) -> object:
        """The result kept for ``key``, or ``MISSING``."""

        with self._lock:
            row = self._rows.get(key)
            if row is None:
                self.misses += 1
                return MISSING
            self._rows.move_to_end(key)
            self.hits += 1
            return row[0]

    def put(self, key: Hashable, value: object, weight: int) -> object:
        """Keep ``value`` for ``key`` and return it; one heavier than the whole bound is not kept."""

        bound = self.bound()
        with self._lock:
            old = self._rows.pop(key, None)
            if old is not None:
                self._held -= old[1]
            if 0 < weight <= bound:
                self._rows[key] = (value, weight)
                self._held += weight
            while self._held > bound and self._rows:
                _, (_, dropped) = self._rows.popitem(last=False)
                self._held -= dropped
        return value

    def state(self) -> dict[str, int]:
        with self._lock:
            return {"results": len(self._rows), "held": self._held, "bound": self.bound(),
                    "hits": self.hits, "misses": self.misses}


__all__ = ["Kept", "MISSING"]
