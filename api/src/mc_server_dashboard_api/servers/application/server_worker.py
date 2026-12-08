"""Read and set the Worker a server is pinned to (issue #4096).

A pinned server is placed only on its Worker (``ControlPlane.place``); ``None``
is automatic placement. Only a platform admin reads the fleet (owner decision
of 2026-12-04), so both use cases also require ``worker:manage``, which the
permission checker decides on the platform-admin flag. They run behind the
member route's membership check, so a platform admin who is not a member gets
404, as on every member route (SECURITY.md Section 7).

The pin changes only while the server is stopped and released
(:meth:`Server.is_quiescent`), so a server that runs always runs on its pin.

Any well-formed Worker id is accepted: the fleet registry is in memory and
forgets a Worker when the API restarts, so a check against it would refuse a
valid pin. A pin that never registers makes each start answer ``409
pinned_worker_unavailable`` with ``not_connected``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    PermissionDeniedError,
    ServerNotFoundError,
    ServerNotStoppedError,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)

_WORKER_MANAGE_PERMISSION = "worker:manage"


async def _authorized_server(
    uow: UnitOfWork,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    authorize: Callable[[str], Awaitable[bool]],
    permission: str,
) -> Server:
    """The community's server, once the caller holds ``permission`` and the flag.

    404 comes before 403: another community's server is not found before any
    permission is asked (issue #4220), so a refusal says nothing about it.
    """

    async with uow:
        server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    for code in (permission, _WORKER_MANAGE_PERMISSION):
        if not await authorize(code):
            raise PermissionDeniedError(code)
    return server


@dataclass(frozen=True)
class ReadServerWorker:
    """The server's pinned Worker, or ``None`` (server:read + worker:manage)."""

    uow: UnitOfWork

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        authorize: Callable[[str], Awaitable[bool]],
    ) -> WorkerId | None:
        server = await _authorized_server(
            self.uow,
            community_id=community_id,
            server_id=server_id,
            authorize=authorize,
            permission="server:read",
        )
        return server.pinned_worker_id


@dataclass(frozen=True)
class SetServerWorker:
    """Pin the server to a Worker, or back to automatic with ``None``.

    Needs ``server:update`` and ``worker:manage``, asked before the lifecycle
    lock so a held lock is no 409 to a caller without them (issue #4510). The
    lock then keeps a start from placing the server between the quiescence
    check and the write.
    """

    uow: UnitOfWork
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId | None,
        authorize: Callable[[str], Awaitable[bool]],
    ) -> WorkerId | None:
        await _authorized_server(
            self.uow,
            community_id=community_id,
            server_id=server_id,
            authorize=authorize,
            permission="server:update",
        )
        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await self.uow.servers.get_by_id(server_id)
            if server is None or server.community_id != community_id:
                raise ServerNotFoundError(str(server_id.value))
            if not server.is_quiescent():
                raise server.not_quiescent_error(ServerNotStoppedError)
            await lock.ensure_held()
            await self.uow.servers.update_pinned_worker(server_id, worker_id)
            await self.uow.commit()
        return worker_id
