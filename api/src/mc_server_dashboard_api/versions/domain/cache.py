"""The ``CacheInvalidator`` seam over the manifest cache (issue #286).

The catalog's manifest cache answers the version listings while an entry is fresh
(issue #4097), and is the *source-down fallback* of every other read (FR-VER-2). So
the manual-refresh use case drops the last-good payloads: the next read asks the
source, and a source that is down fails it fast rather than serving a payload an
admin knows is stale. It depends on this narrow Port rather than the concrete
:class:`RetryCachingFetcher`, which the wiring binds at the edge. The predicate
selects which cached URLs to drop (a per-type prefix match), and the method returns
how many entries were cleared so the refresh can report what it invalidated.
"""

from __future__ import annotations

import abc
from collections.abc import Callable


class CacheInvalidator(abc.ABC):
    """Port: drop cached manifest entries selected by a URL predicate."""

    @abc.abstractmethod
    def invalidate(self, predicate: Callable[[str], bool]) -> int:
        """Drop every cached entry whose URL matches ``predicate``; return the count."""
