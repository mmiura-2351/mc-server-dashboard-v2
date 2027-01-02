"""Servers-backed adapter for the fleet :class:`LateSnapshotResultSink` Port.

The control-plane result path (the gRPC servicer, a fleet adapter) recognises a
final-snapshot ``CommandResult`` that arrives after its dispatch timed out and abandoned
the pending future — a failure, canonically a ``TRANSFER_FAILED`` once the worker's
transfer bound aborts the upload but potentially any failure, or a late SUCCESS. Rather
than drop it and wait out the reconciler grace, it hands the (server, worker, outcome,
failure detail) to this Port so the held row is released without that wait and the
Worker's own account of the failure reaches the release log. The result's code crosses
too, so a late refusal that keeps the Worker (``BUSY`` or ``UNAVAILABLE``) holds the row
instead, and so does a late failure while the data plane still commits the snapshot's
upload. Its transfer failure reason crosses as well, so a late refusal over a torn set
marks the row it releases.

The servicer depends on the fleet-domain Port; this adapter fulfils it against the
``StopServer`` use case's guarded clear, building a fresh use case per call from
the injected session factory (the servicer has no request-scoped UnitOfWork) —
mirroring :class:`ServersServerStateSink`. The servers *domain*/*application*
never reach into fleet (import-linter); only this edge module bridges the two.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.fleet.domain.control_plane import (
    CommandResultCode,
    TransferFailureReason,
)
from mc_server_dashboard_api.fleet.domain.late_snapshot_sink import (
    LateSnapshotResultSink,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import RealTimeEvents
from mc_server_dashboard_api.servers.adapters.control_plane import (
    _STATUS_BY_CODE,
    _TRANSFER_REASON_BY_FLEET_REASON,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.servers.application.lifecycle import StopServer
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import BedrockTunnelSync
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    ControlPlane,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId, WorkerId

_LOG = logging.getLogger(__name__)


def _parse_id(value: str, *, kind: str) -> uuid.UUID | None:
    """Parse an id the seam guarantees is a UUID, logging loudly on failure.

    Worker ids are enforced to be UUIDs at registration and server ids are DB-issued
    UUIDs, so a value that fails to parse here is an invariant violation at the
    control-plane seam. It is logged at ERROR (not silently skipped) so the broken
    bridging surfaces instead of dropping the clear.
    """

    try:
        return uuid.UUID(value)
    except ValueError:
        _LOG.error(
            "control-plane %s is not a UUID; dropping late-snapshot clear "
            "(invariant violation)",
            kind,
            extra={kind: value},
        )
        return None


class ServersLateSnapshotResultSink(LateSnapshotResultSink):
    """:class:`LateSnapshotResultSink` adapter over the ``StopServer`` use case."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        control_plane: ControlPlane,
        clock: Clock,
        store_generation: StoreGenerationReader,
        stop_convergence: StopConvergenceGuard,
        unrecorded_stops: UnrecordedStops,
        unannounced_refusals: UnannouncedRefusals,
        bedrock_tunnel_sync: BedrockTunnelSync,
        real_time_events: RealTimeEvents | None = None,
    ) -> None:
        # A fresh UnitOfWork is built per call so the servicer (no request UoW) never
        # shares a session across concurrent results. The control plane and clock are
        # stateless seams reused across calls; the clear path dispatches no command
        # through the control plane (the server is already stopped), so it is only
        # the StopServer constructor's required dependency.
        self._session_factory = session_factory
        self._control_plane = control_plane
        self._clock = clock
        # Where a late failure finds whether the data plane still commits an upload of
        # the server from the reporting Worker: it then releases nothing.
        self._store_generation = store_generation
        # Handed to the StopServer's unit of work like every other one built for that
        # use case, so the release this sink runs is published.
        self._real_time_events = real_time_events
        # The process-wide stop-convergence exclusion: a late result must not release
        # while another flow's snapshot of the server is in flight.
        self._stop_convergence = stop_convergence
        # The process-wide record of finished stops whose write failed: a release this
        # sink fails to write is the reconciler's to finish, on the short grace.
        self._unrecorded_stops = unrecorded_stops
        # The stops' process-wide record of a refusal written unannounced: a late
        # refusal announces it, and a late release forgets it.
        self._unannounced_refusals = unannounced_refusals
        # Closes the server's Bedrock tunnel once a late release lands.
        self._bedrock_tunnel_sync = bedrock_tunnel_sync

    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        parsed = _parse_id(server_id, kind="server_id")
        parsed_worker = _parse_id(worker_id, kind="worker_id")
        if parsed is None or parsed_worker is None:
            return
        stop_server = StopServer(
            uow=SqlAlchemyUnitOfWork(self._session_factory, self._real_time_events),
            control_plane=self._control_plane,
            clock=self._clock,
            store_generation=self._store_generation,
            stop_convergence=self._stop_convergence,
            unrecorded_stops=self._unrecorded_stops,
            unannounced_refusals=self._unannounced_refusals,
            bedrock_tunnel_sync=self._bedrock_tunnel_sync,
        )
        await stop_server.clear_assignment_after_late_snapshot(
            server_id=ServerId(parsed),
            worker_id=WorkerId(parsed_worker),
            outcome=CommandOutcome(
                status=_STATUS_BY_CODE[code],
                message=message or "",
                transfer_failure_reason=_TRANSFER_REASON_BY_FLEET_REASON[
                    transfer_failure_reason
                ],
                answered_at=received_at,
            ),
            retry=retry,
            hold=hold,
        )
