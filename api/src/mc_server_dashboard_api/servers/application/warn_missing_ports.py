"""Startup WARN for servers with no tracked game port.

A server row created before port tracking existed can have a NULL ``game_port``.
Such a row is not in the deployment-wide taken-port set, so auto-assignment can
hand a new server the host port that server already binds through its
``server.properties``, and the two collide at launch.

:class:`WarnLegacyMissingPorts` runs on API startup and logs the count and ids of
those servers, so an operator can backfill them (DEPLOYMENT.md Section 7). It
changes no row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork

_LOG = logging.getLogger(__name__)


@dataclass
class WarnLegacyMissingPorts:
    """WARN-log servers with no tracked game port so operators can backfill them."""

    uow: UnitOfWork

    async def __call__(self) -> int:
        async with self.uow as uow:
            ids = await uow.servers.list_ids_missing_game_port()
        if ids:
            _LOG.warning(
                "servers with no tracked game_port (legacy/imported rows that "
                "predate port tracking) are invisible to port auto-assignment and "
                "can collide on the host port; backfill them per DEPLOYMENT.md "
                'Section 7, "Backfilling rows without a tracked game_port"',
                extra={
                    "count": len(ids),
                    "server_ids": [str(server_id.value) for server_id in ids],
                },
            )
        return len(ids)
