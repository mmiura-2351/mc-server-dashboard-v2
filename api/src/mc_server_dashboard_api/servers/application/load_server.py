"""The read of a server that a route of one community names."""

from __future__ import annotations

from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerNotFoundError
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId


async def load_server(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    """The server ``server_id`` of ``community_id``, read in ``uow``, which is entered.

    A server of another community is :class:`ServerNotFoundError`, as an unknown id is.
    The route gate checks the caller against the community in the path, not the server
    the path names, so this is the check that keeps another community's server out.
    """

    server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    return server
