"""What a server's working set and rows still wait for, asked in one place.

A start and an export both need them whole: a start would launch what is there, and an
export would import as a whole server. A plugin change and a save of the overrides need
them so too: each writes from rows that a restore's steps replace.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Awaitable, Callable

from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    LifecycleLockLostError,
    PortRangeExhaustedError,
    ServerBusyError,
    ServerNotFoundError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId

_LOG = logging.getLogger(__name__)

#: Runs the steps a server owes (``RestoreBackup.finish``).
FinishOwedSteps = Callable[[CommunityId, ServerId], Awaitable[None]]


class Unfinished(enum.Enum):
    """What keeps a server's working set and rows from being whole."""

    #: Its creation did not end (``creation_incomplete``). Nothing can finish it.
    CREATION = "creation"
    #: A restore (``restore_incomplete``) or a plugin change
    #: (``server_plugin.previous``) left steps, which :func:`finish_owed_steps` runs.
    STEPS = "steps"


async def unfinished(uow: UnitOfWork, server: Server) -> Unfinished | None:
    """What ``server`` still waits for, ``None`` when it is whole.

    A creation, restore or plugin change that runs right now has its mark set too: only
    the lifecycle lock tells it from one that was cut off.
    """

    if server.creation_incomplete:
        return Unfinished.CREATION
    if (
        server.restore_incomplete
        or server.id in await uow.plugins.servers_with_owed_changes()
    ):
        return Unfinished.STEPS
    return None


async def finish_owed_steps(
    finish: FinishOwedSteps | None, *, community_id: CommunityId, server_id: ServerId
) -> None:
    """Run the steps an interrupted restore or plugin change left.

    A step that fails is :class:`WorkingSetSeedFailedError`, as is a missing ``finish``:
    what is owed stays so. The lifecycle lock's own refusals stay as they are, and so
    does :class:`PortRangeExhaustedError`, a restored Geyser that finds no free Bedrock
    port: no retry clears it while every port is held.
    """

    if finish is None:
        raise WorkingSetSeedFailedError(str(server_id.value), committed=False)
    try:
        await finish(community_id, server_id)
    except (
        ServerNotFoundError,
        ServerBusyError,
        LifecycleLockLostError,
        PortRangeExhaustedError,
    ):
        raise
    except Exception as exc:
        _LOG.warning(
            "finishing an interrupted backup restore or plugin change failed; the "
            "request that needed it is refused",
            extra={"server_id": str(server_id.value)},
            exc_info=True,
        )
        raise WorkingSetSeedFailedError(str(server_id.value), committed=False) from exc


async def finish_first(
    uow: UnitOfWork,
    finish: FinishOwedSteps | None,
    *,
    community_id: CommunityId,
    server_id: ServerId,
) -> None:
    """Run the steps ``server_id`` owes before a plugin change or a save of the
    overrides reads its rows.

    The rows can be others after it: a restore's steps make them say what the restored
    files say, so a plugin the caller names may be gone. Holds no lock and no unit
    of work once it returns; :func:`refuse_owed_steps` is the check under the lock. A
    server that the community does not have is left to the caller's own read.
    """

    async with uow:
        server = await uow.servers.get_by_id(server_id)
        if server is None or server.community_id != community_id:
            return
        owed = await unfinished(uow, server)
    if owed is Unfinished.STEPS:
        await finish_owed_steps(finish, community_id=community_id, server_id=server_id)


async def refuse_owed_steps(uow: UnitOfWork, server: Server) -> None:
    """Under the lifecycle lock: refuse steps left since :func:`finish_first` ran.

    :class:`ServerBusyError`, so that the caller repeats the request, which runs them.
    """

    if await unfinished(uow, server) is Unfinished.STEPS:
        raise ServerBusyError(str(server.id.value))
