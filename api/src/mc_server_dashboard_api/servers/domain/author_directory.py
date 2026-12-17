"""The ``AuthorDirectory`` Port: resolving an author's user id to a username.

A backup's ``created_by`` and a retained file version's recorded actor are soft
references to a user id (no FK, so the record survives the actor's deletion;
DATABASE.md Section 8). The Backups list and the file history show *who* made a
backup or a change, which needs a human-readable username rather than the raw
id. This Port is that seam: it resolves author ids to display usernames for
those two read paths (issues #688, #4989). It is implemented at the edge
(adapters) against the identity user store, so the servers context stays
unaware of how users are stored.
"""

from __future__ import annotations

import abc
import uuid


class AuthorDirectory(abc.ABC):
    """Port: resolve author ids to display usernames."""

    @abc.abstractmethod
    async def usernames_for(self, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Resolve ``user_ids`` to their display usernames in one batch lookup.

        Returns a mapping for the ids that resolve; ids absent from the identity
        store (a deleted author) are simply omitted from the result, so callers
        fall back to showing the raw id. Implementations must answer in a single
        indexed query, never one lookup per id.
        """
