"""The :class:`AuditRecorder` Port: the must-not-raise recording seam (FR-AUD-2).

Callers record an event through this Port, explicitly at each recording point,
**after** their operation has committed, been refused or failed.
:meth:`record` never raises: the adapter logs and swallows a failed write, so a
broken trail can neither roll back nor fail the operation it describes.
"""

from __future__ import annotations

from typing import Protocol

from mc_server_dashboard_api.audit.domain.events import AuditEvent


class AuditRecorder(Protocol):
    """Records an :class:`AuditEvent` once its outcome is decided; never raises."""

    async def record(self, event: AuditEvent) -> None:
        """Append ``event`` to the trail; never raise on a write failure."""
        ...


class NullAuditRecorder(AuditRecorder):
    """Records nothing: the default of a use case for call sites that audit nothing.

    Production wiring always passes a real recorder; the default serves the unit
    tests that construct the use case without one.
    """

    async def record(self, event: AuditEvent) -> None:
        return None
