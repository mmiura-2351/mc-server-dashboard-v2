"""The :class:`AuditWriter` Port (ARCHITECTURE.md Section 5.1; FR-AUD-2).

Appends one event to the trail in the writer's own short transaction,
independent of any business ``UnitOfWork``. An adapter may raise on a
persistence failure: the *must-not-raise* guarantee is the ``AuditRecorder``
adapter's, which wraps this Port.
"""

from __future__ import annotations

from typing import Protocol

from mc_server_dashboard_api.audit.domain.events import AuditEvent


class AuditWriter(Protocol):
    """Appends a single :class:`AuditEvent` to the durable audit trail."""

    async def write(self, event: AuditEvent) -> None:
        """Persist ``event`` in the writer's own transaction (no shared UoW)."""
        ...
