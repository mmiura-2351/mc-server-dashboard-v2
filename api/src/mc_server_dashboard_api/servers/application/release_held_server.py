"""Release a held server without its final snapshot.

A stop keeps its Worker assigned until the final snapshot settles. When that
Worker refuses the snapshot ``BUSY`` or ``UNAVAILABLE``, the row records the
refusal in ``final_snapshot_refusal`` and stays held, with no bound, so no start
elsewhere and no at-rest write can lose the progression the snapshot still owes.
This is the operator's explicit way out, a holder of ``server:stop`` only: it
releases the row as the stop would have, but without the snapshot.

A row whose final snapshot keeps meeting the end of the Worker's session is
held with no bound too, and records that instead of a refusal
(``final_snapshot_failure`` = ``session_ended``), so it is released the same way.
A refused row may hold that record as well, from session ends before or after the
refusal, and the release clears it with the hold.

A row awaiting its hydrate whose stop the Worker refused ``UNAVAILABLE`` is held
by that refusal too. When a database outage failed the refusal's write, the row
records none, and the stops' record of the failed write holds it instead
(``unannounced_refusals.py``). The release tests that hold as the stop does
(``UnannouncedRefusals.held_awaiting_hydrate``), so it releases such a row as well.

It releases nothing else. A row held for another reason (a snapshot not
answered yet, a session end not yet recorded, a disconnected Worker's grace)
may still get its snapshot, so it is refused. So is a row whose stop
convergence or final snapshot is in flight, or whose Worker's upload of it the
data plane still commits: a start elsewhere could hydrate before that upload
publishes. A refused row whose retry was then left unanswered keeps its refusal,
and stays releasable once nothing is in flight: that retry did not settle the
snapshot it is held for.

It closes the server's Bedrock tunnel, as every release does, so its tunnel token
stops validating. Beyond that it touches only the database and sends the Worker no
command. What it leaves behind:

- The Worker keeps its scratch, so the progression since the last snapshot is
  lost once the server starts on another Worker, or once a write to its files
  advances the store generation, after which even that Worker hydrates over it.
- A container of the server may still run on that Worker until the Worker next
  starts the server, reclaims it or boots, so a start elsewhere can run the
  world twice in the meantime.
- It cannot be undone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import BedrockTunnelSync
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    FINAL_SNAPSHOT_SESSION_ENDED,
    CommunityId,
    ServerId,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReleaseHeldServer:
    """Release a held server without its final snapshot (see the module docstring).

    ``stop_convergence`` is the process-wide exclusion every stop convergence
    holds (``stop_convergence.py``), so the release refuses while one of them,
    or a final snapshot of the server, is in flight. ``unannounced_refusals``
    is the stops' process-wide record of a refusal written unannounced, or
    not written (``unannounced_refusals.py``), which the release reads for a
    row awaiting its hydrate and forgets.
    ``store_generation`` reads the data plane's count of the uploads in flight,
    so the release refuses while one of the server from its Worker is still
    being received or committed. ``bedrock_tunnel_sync`` closes the server's
    Bedrock tunnel once the release's COMMIT returns or raises.
    """

    uow: UnitOfWork
    stop_convergence: StopConvergenceGuard
    unannounced_refusals: UnannouncedRefusals
    store_generation: StoreGenerationReader
    bedrock_tunnel_sync: BedrockTunnelSync

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        """Release the server and return it as the release left it.

        Raises ``InvalidLifecycleTransitionError`` unless the server is at rest
        under a stop intent, still assigned, with a refusal or ``session_ended``
        recorded, or awaiting its hydrate with a refusal whose write failed; and
        ``LifecycleTransitionConflictError``, writing nothing, while a stop
        convergence or a final snapshot of the server is in flight, or an
        upload of it from its Worker, or when a Worker report lands between the
        read and the release.
        """

        # A server of another community is not found before the claim: the claim's
        # 409 would say that it exists and is converging.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        with self.stop_convergence.claim(server_id):
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                worker_id = server.assigned_worker_id
                refusal = server.final_snapshot_refusal
                held = server.final_snapshot_failure
                session_ended = (
                    held is not None and held.reason == FINAL_SNAPSHOT_SESSION_ENDED
                )
                # At rest under the stop intent, and held by a refusal or by
                # session ends: the release reads the row that record was
                # written on. A row awaiting its hydrate is held by a refused
                # stop whose write failed too, as the stop holds it.
                refused = (
                    refusal is not None
                    or self.unannounced_refusals.held_awaiting_hydrate(server)
                )
                if (
                    worker_id is None
                    or not (refused or session_ended)
                    or not server.is_at_rest()
                ):
                    raise InvalidLifecycleTransitionError(str(server_id.value))
                # A final snapshot that failed may still be committing its
                # upload. Released under it, the server is open to a write the
                # commit then loses to.
                if not await self.store_generation.uploads_settled(
                    community_id=community_id,
                    server_id=server_id,
                    worker_id=worker_id,
                    timeout=0,
                ):
                    raise LifecycleTransitionConflictError(str(server_id.value))
                # Guarded on the Worker and on the observed_at read above: a
                # report since then leaves the row as it is.
                released = await self.uow.servers.clear_stale_assignment(
                    server_id, worker_id, observed_at=server.observed_at
                )
                if not released:
                    raise LifecycleTransitionConflictError(str(server_id.value))
                # The record of the hold ends with it.
                if held is not None and session_ended:
                    await self.uow.servers.clear_final_snapshot_failure(server_id, held)
                    server.final_snapshot_failure = None
                try:
                    await self.uow.commit()
                finally:
                    # Close the Bedrock tunnel with the release, as every release
                    # does. A server held while it reads unknown had no report of
                    # its process gone, which would have closed it. Closed even
                    # when the COMMIT raises: one whose answer was lost has landed,
                    # and a retry then finds the server released and refuses it. A
                    # COMMIT that did not land leaves the server held under its stop
                    # intent, and its Worker's next accepted running report opens
                    # the tunnel again.
                    await self.bedrock_tunnel_sync.sync_observed(
                        server_id=server_id,
                        worker_id=worker_id,
                        bedrock_port=server.bedrock_port,
                        running=False,
                    )
        # Its frame clears the refusal, so no later refusal is owed one for a
        # write whose COMMIT failed.
        self.unannounced_refusals.forget(server_id)
        # The release wrote these, and nothing else but the record of the hold
        # above.
        server.assigned_worker_id = None
        server.awaiting_hydrate = False
        server.final_snapshot_refusal = None
        _LOG.warning(
            "released server %s from worker %s without its final snapshot, "
            "which %s: the progression since the last snapshot is lost once "
            "the server starts on another worker or its files change, and a "
            "container may still run on that worker",
            server_id.value,
            worker_id.value,
            f"the worker refused ({refusal.value})"
            if refusal is not None
            else "kept meeting the end of the worker's session (session_ended)"
            if session_ended
            else "the worker refused, though the refusal's write failed",
        )
        return server
