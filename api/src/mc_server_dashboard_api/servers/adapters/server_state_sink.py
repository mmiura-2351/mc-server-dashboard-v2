"""Servers-backed adapter for the fleet :class:`ServerStateSink` Port.

The control-plane event path (the gRPC servicer, a fleet adapter) reconciles
authoritative *server* state from worker reports — observed-state caching on a
``StatusChange``, observed=unknown on disconnect (FR-WRK-4), and the
running-server tally that rebuilds a reconnected worker's placement load (epic #7
obligation). The servicer depends on the fleet-domain Port; this adapter fulfils
it against the servers repository, opening its own transaction per call from the
injected session factory (the servicer has no request-scoped UnitOfWork).

This is an adapter-layer composition across contexts: a fleet Port implemented
with the servers repository. The servers *domain*/*application* never reach into
fleet (import-linter); only this edge module bridges the two.

It is also where the Bedrock relay tunnel lifecycle is driven (issue #1544): a
``StatusChange`` report is the API's one authoritative signal that a server's
observed state changed, so it is the natural single hook for both directions —
``OpenBedrockTunnel`` when a Bedrock-enabled server's freshest known state is
``running``, ``CloseBedrockTunnel`` for every other freshest known state
(starting/stopping/stopped/restarting/crashed, and unknown once a Worker could
report it, issue #2474). Gating on "freshest known"
(the repository's existing monotonic write guard, issue #216) matters here: an
out-of-order/stale report must not flip the tunnel the wrong way.

Both writes here also relay the change to live subscribers (FR-MON-1, issue
#3212): the repository stages a status event per changed row and this adapter
publishes them right after its commit, the same seam the unit of work uses for
the API-side writes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.audit.domain.recorder import (
    AuditRecorder,
    NullAuditRecorder,
)
from mc_server_dashboard_api.fleet.adapters.control_plane import GrpcControlPlane
from mc_server_dashboard_api.fleet.adapters.relay_state import (
    BedrockTunnelTable,
    RelayRegistration,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import RealTimeEvents
from mc_server_dashboard_api.fleet.domain.server_state_sink import ServerStateSink
from mc_server_dashboard_api.servers.adapters.bedrock_tunnel_sync import (
    BedrockTunnelSyncer,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
    commit_and_publish,
)
from mc_server_dashboard_api.servers.application.lifecycle import adoption_event
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import ControlPlane
from mc_server_dashboard_api.servers.domain.value_objects import (
    CrashReason,
    DesiredState,
    ObservedState,
    ServerId,
    WorkerId,
)

_LOG = logging.getLogger(__name__)

# Reported states that say the reporting Worker runs an instance of the server.
_LIVE = (ObservedState.STARTING, ObservedState.RUNNING, ObservedState.STOPPING)


def _parse_id(value: str, *, kind: str) -> uuid.UUID | None:
    """Parse an id the seam guarantees is a UUID, logging loudly on failure.

    Worker ids are enforced to be UUIDs at registration (issue #99) and server
    ids are DB-issued UUIDs, so a value that fails to parse here is an invariant
    violation at the control-plane seam. It is logged at ERROR (not silently
    skipped) so the broken bridging surfaces instead of dropping reports.
    """

    try:
        return uuid.UUID(value)
    except ValueError:
        _LOG.error(
            "control-plane %s is not a UUID; dropping report (invariant violation)",
            kind,
            extra={kind: value},
        )
        return None


class ServersServerStateSink(ServerStateSink):
    """:class:`ServerStateSink` adapter writing through the servers repository."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock,
        real_time_events: RealTimeEvents | None = None,
        control_plane: GrpcControlPlane | None = None,
        relay_registration: RelayRegistration | None = None,
        bedrock_tunnel_table: BedrockTunnelTable | None = None,
        bedrock_tunnel_port: int = 0,
        stop_control_plane: ControlPlane | None = None,
        audit: AuditRecorder | None = None,
        max_memory_limit_mb: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        # The operator's ``memory_limit.max_mb``: a server with no limit of its
        # own (issue #4772), or with one above it (issue #5042), counts at it in
        # the committed-memory tally, as its placement counted it. ``None``: no
        # ceiling, so a server with no limit counts 0.
        self._max_memory_limit_mb = max_memory_limit_mb
        # Where a ``running`` report that adopts a live instance is recorded
        # (issue #4728). Production wires the real recorder; left unset, nothing
        # is recorded.
        self._audit = audit if audit is not None else NullAuditRecorder()
        # Stops a live instance on a Worker that does not own its stopped
        # server (issue #3740). Left unset, no such stop is sent.
        self._stop_control_plane = stop_control_plane
        # Those stops in flight, at most one per Worker and server; each entry
        # also holds its task until the task ends.
        self._stray_stops: dict[tuple[WorkerId, ServerId], asyncio.Task[None]] = {}
        # The bus the committed writes are published on. Optional only for a
        # caller that never lands a write (the parse-failure guards): a write
        # that would commit without it raises ``StatusEventsNotWiredError``.
        self._real_time_events = real_time_events
        # Bedrock tunnel dispatch dependencies (issue #1544). Optional so a
        # caller that does not care about the Bedrock relay path (e.g. a unit
        # test exercising only the parse-failure guards) need not supply them;
        # left unset, record_observed_state's bedrock sync is a no-op.
        # Internally builds a BedrockTunnelSyncer when all deps are present
        # (issue #1602: the syncer is now shared with the lifecycle Port).
        self._syncer: BedrockTunnelSyncer | None = None
        if control_plane is not None and bedrock_tunnel_table is not None:
            assert relay_registration is not None
            self._syncer = BedrockTunnelSyncer(
                session_factory,
                control_plane=control_plane,
                relay_registration=relay_registration,
                bedrock_tunnel_table=bedrock_tunnel_table,
                bedrock_tunnel_port=bedrock_tunnel_port,
            )

    async def record_observed_state(
        self,
        *,
        server_id: str,
        worker_id: str,
        state: str,
        observed_at: dt.datetime,
        detail: str = "",
        reason: str = "",
        emitted_at: dt.datetime | None = None,
        retry: bool = False,
    ) -> bool:
        parsed = _parse_id(server_id, kind="server_id")
        parsed_worker = _parse_id(worker_id, kind="worker_id")
        if parsed is None or parsed_worker is None:
            return False
        observed = ObservedState(state)
        async with self._session_factory() as session:
            repo = SqlAlchemyServerRepository(session)
            server = await repo.get_by_id(ServerId(parsed))
            if server is None:
                # A deleted server is stopped for good, so its live instance
                # gets the stop an unassigned stopped server's does (issue
                # #4802).
                if observed in _LIVE:
                    self._stop_stray(WorkerId(parsed_worker), ServerId(parsed))
                return False
            # Ownership guard: only the server's currently assigned worker may
            # write its observed state. A report from any other worker (stale or
            # misrouted) is dropped with a warning, not applied (defense-in-depth).
            # This snapshot check is diagnostic only — the authoritative check is
            # the expected_worker condition inside the guarded UPDATE below
            # (issue #1708), which cannot be raced by a reassignment committing
            # after this read.
            if server.assigned_worker_id != WorkerId(parsed_worker):
                _LOG.warning(
                    "dropping status report from non-owning worker",
                    extra={
                        "server_id": server_id,
                        "reporting_worker_id": worker_id,
                        "assigned_worker_id": (
                            None
                            if server.assigned_worker_id is None
                            else str(server.assigned_worker_id.value)
                        ),
                    },
                )
                if server.desired_state is DesiredState.STOPPED and observed in _LIVE:
                    self._stop_stray(WorkerId(parsed_worker), ServerId(parsed))
                return False
            # The sink NEVER unassigns from a status report (issue #847). The old
            # #217 sink-unassign (clear the assignment when the owning worker
            # reports stopped under desired=stopped) raced the final-snapshot
            # window: post-#847 the worker is STILL the owner while the final
            # snapshot uploads, so its terminal StatusChange(stopped) passed the
            # ownership guard above and released the assignment milliseconds into a
            # snapshot that can last minutes — reopening the stop->re-place
            # generation race the #847 hold exists to close. The stop flow now owns
            # the unassign end-to-end: StopServer clears the assignment only AFTER
            # the final snapshot settles, and the reconciler's stale-stop arm
            # recovers a row left wedged at (stopped, stopped, assigned) by a
            # crash/timeout mid-window (the deliberate replacement for #217's
            # recovery). So this sink only caches the observed state.
            #
            # A ``running`` write that lands clears the row's
            # ``awaiting_hydrate``, and when it was set, the report adopts the
            # instance (issue #4728, ``adoption_event``). Read under the row's
            # lock, so it is the mark the write clears.
            awaiting_hydrate = (
                observed is ObservedState.RUNNING
                and await repo.lock_awaiting_hydrate(ServerId(parsed))
            )
            applied = await repo.record_observed_state(
                ServerId(parsed),
                observed,
                # Stamped as the servicer read the report (issue #4118), not
                # now: a report of a session a newer one has replaced can be
                # here still, and stamped now it would land as the freshest.
                observed_at,
                unassign=False,
                # Assert the reporting worker inside the UPDATE's WHERE (issue
                # #1708): a stop-unassign + re-place to another worker committing
                # between the snapshot read above and this write must drop this
                # report instead of overwriting the new owner's state. Zero rows
                # matched -> applied=False, which also skips the Bedrock tunnel
                # sync below (a dropped write must not flip the tunnel).
                expected_worker=WorkerId(parsed_worker),
                detail=detail,
                # The servicer maps the wire enum onto these names, "" for an
                # unclassified crash (CONTROL_PLANE.md Section 6).
                reason=CrashReason(reason) if reason else None,
                emitted_at=emitted_at,
                retry=retry,
            )
            # Relay the observed transition to subscribed clients (FR-MON-1),
            # before the Bedrock dispatch below: that one crosses the network.
            await commit_and_publish(session.commit, repo, self._real_time_events)
            if applied and awaiting_hydrate:
                # No user is behind a Worker's report.
                await self._audit.record(adoption_event(server, None))
            if applied and server.bedrock_port is not None and self._syncer is not None:
                await self._syncer.sync_with_session(
                    session=session,
                    server_id=ServerId(parsed),
                    bedrock_port=server.bedrock_port,
                    worker_id=WorkerId(parsed_worker),
                    running=observed is ObservedState.RUNNING,
                )
            return applied

    def _stop_stray(self, worker_id: WorkerId, server_id: ServerId) -> None:
        """Stop the live instance ``worker_id`` reports of a stopped server it
        does not own (issue #3740), or of a deleted server (issue #4802).

        Nothing else would: the guard drops its reports, and the reconciler
        acts only through the assigned Worker. The row, if any, is left as it
        is, with no assignment taken and no final snapshot. The stop runs in a
        task of its own, since its answer arrives on the stream whose handling
        awaits this report, and while one is in flight for the Worker and
        server, a further report sends no other.
        """

        key = (worker_id, server_id)
        if self._stop_control_plane is None or key in self._stray_stops:
            return
        _LOG.warning(
            "stopping a live instance on a worker its stopped server is not "
            "assigned to",
            extra={
                "server_id": str(server_id.value),
                "reporting_worker_id": str(worker_id.value),
            },
        )
        self._stray_stops[key] = asyncio.create_task(
            self._send_stray_stop(self._stop_control_plane, key)
        )

    async def _send_stray_stop(
        self, control_plane: ControlPlane, key: tuple[WorkerId, ServerId]
    ) -> None:
        worker_id, server_id = key
        extra = {
            "server_id": str(server_id.value),
            "reporting_worker_id": str(worker_id.value),
        }
        try:
            outcome = await control_plane.stop(worker_id=worker_id, server_id=server_id)
        except Exception:
            _LOG.warning("the stray instance's stop failed", extra=extra, exc_info=True)
            return
        finally:
            del self._stray_stops[key]
        if not outcome.success:
            _LOG.warning(
                "the worker did not confirm the stray instance's stop",
                extra={**extra, "status": outcome.status.value},
            )

    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        # Stamped before any await (issue #4092): the caller has just found the
        # Worker's session current, or passes that session's end, so every
        # report of a newer session is stamped after this, and the write leaves
        # it however late it lands.
        if observed_at is None:
            observed_at = self._clock.now()
        parsed = _parse_id(worker_id, kind="worker_id")
        if parsed is None:
            return
        # A worker disconnect deliberately does NOT invalidate any Bedrock tunnel
        # credential (issue #1544). The tunnel is a worker-initiated QUIC
        # connection independent of the control-plane stream: a control-plane blip
        # (the trigger for this call) must not tear down a still-healthy tunnel,
        # and the worker redials with the SAME token on reconnect (#1546), which
        # the whole-lifetime token validity in BedrockTunnelTable is built for. A
        # credential rotates only on a genuine stop/crash (an observed-state leave
        # of running -> CloseBedrockTunnel), never on a mere disconnect.
        async with self._session_factory() as session:
            repo = SqlAlchemyServerRepository(session)
            await repo.mark_worker_servers_unknown(WorkerId(parsed), observed_at)
            await commit_and_publish(session.commit, repo, self._real_time_events)

    async def mark_torn_working_sets(
        self, *, worker_id: str, server_ids: list[str]
    ) -> None:
        parsed = _parse_id(worker_id, kind="worker_id")
        if parsed is None:
            return
        ids = [
            ServerId(server_uuid)
            for server_uuid in (_parse_id(sid, kind="server_id") for sid in server_ids)
            if server_uuid is not None
        ]
        if not ids:
            return
        async with self._session_factory() as session:
            repo = SqlAlchemyServerRepository(session)
            marked = [
                server_id
                for server_id in ids
                if await repo.mark_working_set_torn(server_id, WorkerId(parsed))
            ]
            await commit_and_publish(session.commit, repo, self._real_time_events)
        for server_id in marked:
            _LOG.warning(
                "the worker reported the server's working set torn; no start of "
                "the server is sent until a platform admin recovers the set and "
                "clears the mark (STORAGE.md Section 4.7, issue #3204)",
                extra={"worker_id": worker_id, "server_id": str(server_id.value)},
            )

    async def existing_server_ids(self, *, server_ids: list[str]) -> set[str]:
        # Unparseable (non-UUID) IDs are treated as existing so the caller never
        # classifies them as deleted. The Worker advertises only UUID-named
        # scratch dirs (issue #3395), so one arriving here is an invariant
        # violation; were it a safety copy like "<id>.bak", misclassifying it
        # would cause the worker to RemoveAll it (issue #924 review).
        unparseable: set[str] = set()
        valid: list[uuid.UUID] = []
        for sid in server_ids:
            parsed = _parse_id(sid, kind="server_id")
            if parsed is None:
                unparseable.add(sid)
            else:
                valid.append(parsed)
        if not valid:
            return unparseable
        async with self._session_factory() as session:
            repo = SqlAlchemyServerRepository(session)
            existing = await repo.existing_ids([ServerId(v) for v in valid])
            return {str(sid.value) for sid in existing} | unparseable

    async def running_assignment_ids(self, *, worker_id: str) -> dict[str, int]:
        parsed = _parse_id(worker_id, kind="worker_id")
        if parsed is None:
            return {}
        async with self._session_factory() as session:
            repo = SqlAlchemyServerRepository(session)
            return await repo.running_assignment_ids_for_worker(
                WorkerId(parsed), max_memory_limit_mb=self._max_memory_limit_mb
            )
