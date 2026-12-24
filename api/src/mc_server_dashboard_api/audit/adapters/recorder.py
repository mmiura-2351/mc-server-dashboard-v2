"""The must-not-raise :class:`AuditRecorder` adapter (FR-AUD-2).

Wraps an :class:`AuditWriter` and logs and discards every failure. This is the
single place the *must-not-raise* half of FR-AUD-2 lives, so the writer adapter
can stay a plain persistence component that may raise.
"""

from __future__ import annotations

import logging

from mc_server_dashboard_api.audit.domain.events import AuditEvent
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.audit.domain.writer import AuditWriter
from mc_server_dashboard_api.core.adapters.metrics import audit_write_failures_total

_logger = logging.getLogger(__name__)


class LoggingAuditRecorder(AuditRecorder):
    """:class:`AuditRecorder` that delegates to a writer and never raises."""

    def __init__(self, writer: AuditWriter) -> None:
        self._writer = writer

    async def record(self, event: AuditEvent) -> None:
        try:
            await self._writer.write(event)
        except Exception:
            # The operation is already decided, so a failed write is logged and
            # counted (/metrics), never raised into it.
            audit_write_failures_total.inc()
            _logger.error(
                "audit write failed",
                extra={
                    "operation": event.operation,
                    "outcome": event.outcome.value,
                },
                exc_info=True,
            )
