"""The :class:`AuditQuery` Port and its filter value object (FR-AUD-3).

The filter carries the optional narrowing predicates and ``limit``/``offset``
pagination. The Community-scoped endpoint always sets ``community_id``, bounding
the result to one Community; on the platform-admin view it is an optional filter.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Protocol

from mc_server_dashboard_api.audit.domain.events import AuditRecord


@dataclass(frozen=True)
class AuditFilter:
    """Narrowing predicates + pagination for an audit query (FR-AUD-3)."""

    community_id: uuid.UUID | None = None
    operation: str | None = None
    actor_id: uuid.UUID | None = None
    since: dt.datetime | None = None
    until: dt.datetime | None = None
    limit: int = 50
    offset: int = 0


class AuditQuery(Protocol):
    """Lists audit records matching a :class:`AuditFilter`, newest first."""

    async def list_records(self, filter: AuditFilter) -> list[AuditRecord]:
        """Return the matching records ordered by ``created_at`` descending."""
        ...
