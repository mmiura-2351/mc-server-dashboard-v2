"""Servers-backed adapter for the fleet :class:`LateStopResultSink` Port.

The control-plane result path recognises an ``EXPIRED`` answer that arrives after
a server's latest stop dispatch timed out (issue #3736) and hands it here. This
adapter records it in the process-wide refusal journal the reconciler reads, so
the stop is replayed after the short refused-stop grace. The servers application
never reaches into fleet (import-linter); only this edge module bridges the two.
"""

from __future__ import annotations

import datetime as dt
import uuid

from mc_server_dashboard_api.fleet.domain.late_stop_sink import LateStopResultSink
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId


class ServersLateStopResultSink(LateStopResultSink):
    """:class:`LateStopResultSink` adapter over the stop-refusal journal."""

    def __init__(self, stop_refusals: StopDispatchRefusals) -> None:
        self._stop_refusals = stop_refusals

    def record_late_expired_stop(
        self, *, server_id: str, received_at: dt.datetime
    ) -> None:
        self._stop_refusals.record_late_expired(
            ServerId(uuid.UUID(server_id)), at=received_at
        )
