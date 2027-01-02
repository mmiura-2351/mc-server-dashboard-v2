"""Fleet-backed adapter for the servers :class:`BedrockTunnelSync` Port.

The lifecycle's INVALID_STATE convergence writes observed=running through the
repository directly, bypassing the sink's Bedrock-tunnel hook.  This adapter
exposes the open/close logic as a domain Port so the application layer can
invoke it without importing fleet (import-linter).

Three entry points:

- :meth:`sync_observed` — the Port method. Opens its own session for the Geyser
  plugin read, then opens/closes the tunnel.  Called by the lifecycle use cases
  when they write observed=running/stopped directly (INVALID_STATE convergence,
  confirmed-stop convergence), and when a release of the server's assignment
  lands.

- :meth:`sync_with_session` — session-taking method.  Called by
  :class:`ServersServerStateSink`, which already holds a session from its
  ``record_observed_state`` read.  Avoids opening a second session per status
  report.

- :meth:`reopen_running` — the fleet :class:`BedrockTunnelReopener` Port.
  Called by the RelayService servicer on the relay's ``Register`` until a call
  completes for the stored registration, so a tunnel whose open a restarted API
  process could not send gets one.

One process-wide instance serves all three, so that they share its per-server
lock: each open or close runs under its server's lock, and the reopen re-reads
the server's row under it. A stop whose commit lands while the reopen works on
that server therefore either shows in the re-read, or has its close wait for
the reopen's open, so no token is minted after the close that revoked the last.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.fleet.adapters.control_plane import GrpcControlPlane
from mc_server_dashboard_api.fleet.adapters.relay_state import (
    BedrockTunnelTable,
    RelayRegistration,
)
from mc_server_dashboard_api.fleet.domain.bedrock_tunnel_reopener import (
    BedrockTunnelReopener,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    CloseBedrockTunnelCommand,
    OpenBedrockTunnelCommand,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.plugin_repository import (
    SqlAlchemyPluginRepository,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import BedrockTunnelSync
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.plugin import has_enabled_geyser
from mc_server_dashboard_api.servers.domain.value_objects import (
    ObservedState,
    ServerId,
    WorkerId,
)

_LOG = logging.getLogger(__name__)


class BedrockTunnelSyncer(BedrockTunnelSync, BedrockTunnelReopener):
    """Open/close a Bedrock tunnel to match a server's observed state."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        control_plane: GrpcControlPlane,
        relay_registration: RelayRegistration,
        bedrock_tunnel_table: BedrockTunnelTable,
        bedrock_tunnel_port: int,
        bedrock_enabled: bool,
    ) -> None:
        self._session_factory = session_factory
        self._control_plane = control_plane
        self._relay_registration = relay_registration
        self._bedrock_tunnel_table = bedrock_tunnel_table
        self._bedrock_tunnel_port = bedrock_tunnel_port
        # The deployment's Bedrock gate.
        self._bedrock_enabled = bedrock_enabled
        # One lock per server, made on first use (see the module docstring).
        self._locks: dict[ServerId, asyncio.Lock] = {}

    async def sync_observed(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        bedrock_port: int | None,
        running: bool,
    ) -> None:
        """Open/close the tunnel; safe to call from any writer of observed state.

        Returns early when ``bedrock_port`` is ``None`` (the server has no
        Bedrock allocation).  Opens its own session for the Geyser-plugin read.
        The body is wrapped in a broad ``except`` so a tunnel-sync failure never
        fails the caller's operation (the convergence commit already landed).
        """

        if bedrock_port is None:
            return
        try:
            async with self._session_factory() as session:
                await self._sync(
                    session=session,
                    server_id=server_id,
                    bedrock_port=bedrock_port,
                    worker_id=worker_id,
                    running=running,
                )
        except Exception:
            _LOG.error(
                "bedrock tunnel sync failed for server %s (issue #1602); "
                "the observed-state write already committed — tunnel state "
                "may be stale until the next StatusChange",
                server_id.value,
                exc_info=True,
            )

    async def sync_with_session(
        self,
        *,
        session: AsyncSession,
        server_id: ServerId,
        bedrock_port: int,
        worker_id: WorkerId,
        running: bool,
    ) -> None:
        """Same as :meth:`sync_observed` but reuses an existing session."""

        await self._sync(
            session=session,
            server_id=server_id,
            bedrock_port=bedrock_port,
            worker_id=worker_id,
            running=running,
        )

    async def reopen_running(self, handled: set[str]) -> None:
        """Re-send the open of every server observed running with a Bedrock port.

        Each server's row is read again under its lock, in a session of its
        own, and the open is sent only when the row still says running on the
        same Worker and port as listed: the write that changed it drives its
        own open or close. A failure on one server is logged, the others
        still get their open, and the call then raises, so that the caller
        runs the reopen again. A server whose id is in ``handled`` is
        skipped, and each server's id is added to it once the server is
        handled, so that the caller's next call goes on from there.
        """

        async with self._session_factory() as session:
            listed = await SqlAlchemyServerRepository(
                session
            ).list_observed_running_bedrock()
        pending = [server for server in listed if str(server.id.value) not in handled]
        _LOG.info(
            "reopening the Bedrock tunnels of running servers for the relay's "
            "registration",
            extra={"servers": len(pending)},
        )
        failed = 0
        for server in pending:
            try:
                await self._reopen_one(server)
            except Exception:
                failed += 1
                _LOG.error(
                    "reopening the Bedrock tunnel of server %s failed",
                    server.id.value,
                    exc_info=True,
                )
            else:
                handled.add(str(server.id.value))
        if failed:
            raise RuntimeError(
                f"the Bedrock tunnels of {failed} of {len(pending)} running "
                "servers were not reopened"
            )

    async def _reopen_one(self, server: Server) -> None:
        async with self._lock(server.id), self._session_factory() as session:
            current = await SqlAlchemyServerRepository(session).get_by_id(server.id)
            if current is None:
                return
            worker_id = current.assigned_worker_id
            bedrock_port = current.bedrock_port
            if (
                current.observed_state is not ObservedState.RUNNING
                or worker_id is None
                or worker_id != server.assigned_worker_id
                or bedrock_port is None
                or bedrock_port != server.bedrock_port
            ):
                return
            await self._sync_locked(
                session=session,
                server_id=server.id,
                bedrock_port=bedrock_port,
                worker_id=worker_id,
                running=True,
            )

    def _lock(self, server_id: ServerId) -> asyncio.Lock:
        return self._locks.setdefault(server_id, asyncio.Lock())

    async def _sync(
        self,
        *,
        session: AsyncSession,
        server_id: ServerId,
        bedrock_port: int,
        worker_id: WorkerId,
        running: bool,
    ) -> None:
        async with self._lock(server_id):
            await self._sync_locked(
                session=session,
                server_id=server_id,
                bedrock_port=bedrock_port,
                worker_id=worker_id,
                running=running,
            )

    async def _sync_locked(
        self,
        *,
        session: AsyncSession,
        server_id: ServerId,
        bedrock_port: int,
        worker_id: WorkerId,
        running: bool,
    ) -> None:
        """Open or close the tunnel; the caller holds ``server_id``'s lock.

        With the Bedrock gate off, a running server's tunnel is closed: no relay
        listens for it, and a Worker that had it open before the gate was turned off
        would dial for as long as the server runs.

        A close whose read of the server's plugins fails goes ahead as if the server
        loaded a Geyser. A close of a tunnel that was never opened finds no token to
        revoke, and the Worker answers it as done. A skipped one leaves the token
        valid, and after a release nothing else revokes it.
        """

        opening = running and self._bedrock_enabled
        try:
            plugins = await SqlAlchemyPluginRepository(session).list_for_server(
                server_id
            )
        except Exception:
            if opening:
                raise
            _LOG.warning(
                "could not read whether server %s loads a Geyser; closing its "
                "bedrock tunnel anyway",
                server_id.value,
                exc_info=True,
            )
        else:
            if not has_enabled_geyser(plugins):
                _LOG.debug(
                    "bedrock tunnel sync skipped: the server loads no Geyser",
                    extra={"server_id": str(server_id.value)},
                )
                return
        fleet_worker_id = FleetWorkerId(str(worker_id.value))
        fleet_server_id = str(server_id.value)
        if opening:
            await self._open(
                worker_id=fleet_worker_id,
                server_id=fleet_server_id,
                bedrock_port=bedrock_port,
            )
        else:
            await self._close(
                worker_id=fleet_worker_id,
                server_id=fleet_server_id,
            )

    async def _open(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        bedrock_port: int,
    ) -> None:
        registered = self._relay_registration.current()
        if registered is None:
            _LOG.warning(
                "bedrock tunnel open skipped: no relay registered",
                extra={"server_id": server_id},
            )
            return
        relay_host = registered.endpoint.rsplit(":", 1)[0]
        token = self._bedrock_tunnel_table.open(
            server_id=server_id, bedrock_port=bedrock_port
        )
        try:
            await self._control_plane.dispatch_fire_and_forget(
                worker_id=worker_id,
                server_id=server_id,
                command=OpenBedrockTunnelCommand(
                    relay_endpoint=f"{relay_host}:{self._bedrock_tunnel_port}",
                    bedrock_port=bedrock_port,
                    token=token,
                    tls_ca_pem=registered.ca_pem,
                ),
            )
        except WorkerNotConnectedError:
            _LOG.info(
                "bedrock tunnel open skipped: worker not connected",
                extra={"server_id": server_id},
            )

    async def _close(self, *, worker_id: FleetWorkerId, server_id: str) -> None:
        self._bedrock_tunnel_table.close(server_id=server_id)
        try:
            await self._control_plane.dispatch_fire_and_forget(
                worker_id=worker_id,
                server_id=server_id,
                command=CloseBedrockTunnelCommand(),
            )
        except WorkerNotConnectedError:
            _LOG.info(
                "bedrock tunnel close skipped: worker not connected",
                extra={"server_id": server_id},
            )
