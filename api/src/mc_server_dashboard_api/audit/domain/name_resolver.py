"""The :class:`NameResolver` Port for audit read-time name enrichment.

The trail stores only soft-referenced ids (DATABASE.md Section 9), so the query
endpoints resolve display names at read time against the live
``user``/``server``/``community`` tables. The edge asks for a page's distinct ids
all at once, avoiding a lookup per row. A deleted subject is absent from the
returned mapping, and the caller falls back to the raw id.
"""

from __future__ import annotations

import uuid
from typing import Protocol


class NameResolver(Protocol):
    """Batch-resolves audit-subject ids to display names; absent when deleted."""

    async def resolve_usernames(
        self, user_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Return ``{user_id: username}`` for the ids that still exist."""
        ...

    async def resolve_server_names(
        self, server_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Return ``{server_id: name}`` for the ids that still exist."""
        ...

    async def resolve_community_names(
        self, community_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Return ``{community_id: name}`` for the ids that still exist."""
        ...
