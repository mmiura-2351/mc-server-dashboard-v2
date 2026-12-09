"""Clear the mark that holds a server whose working set is torn (issue #3204).

A Worker that finds a server's working set torn keeps it, and refuses to launch
it or to hydrate over it. The API marks the server with that Worker
(``Server.working_set_torn_worker_id``) and sends no start of it. Once the set
is recovered (STORAGE.md Section 4.7), a platform admin clears the mark, and
the server can start again.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.errors import ServerNotFoundError
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)


@dataclass(frozen=True)
class ClearTornWorkingSet:
    """Clear the server's torn working-set mark, a platform admin's (#3204).

    Idempotent: a server with no mark is left as it is. The mark alone is
    written, so the working-set condition the page shows (#900) stays.
    """

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId, server_id: ServerId) -> None:
        async with self.uow:
            server = await self.uow.servers.get_by_id(server_id)
            if server is None or server.community_id != community_id:
                raise ServerNotFoundError(str(server_id.value))
            await self.uow.servers.clear_working_set_torn(community_id, server_id)
            await self.uow.commit()
