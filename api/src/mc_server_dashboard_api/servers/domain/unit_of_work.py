"""The servers-context ``UnitOfWork`` Port: transactional grouping.

A use case opens a unit of work as an async context manager, performs its writes
through the repositories it exposes, and calls :meth:`commit` to make them
durable; leaving the block without committing rolls back (DATABASE.md Section 1).
"""

from __future__ import annotations

import abc
import contextlib
from types import TracebackType

from mc_server_dashboard_api.servers.domain.backup_repository import (
    BackupRepository,
)
from mc_server_dashboard_api.servers.domain.game_session_repository import (
    GameSessionRepository,
)
from mc_server_dashboard_api.servers.domain.group_repository import GroupRepository
from mc_server_dashboard_api.servers.domain.plugin_repository import PluginRepository
from mc_server_dashboard_api.servers.domain.repositories import ServerRepository
from mc_server_dashboard_api.servers.domain.resource_pack_repository import (
    ResourcePackRepository,
)
from mc_server_dashboard_api.servers.domain.rowless_archive_repository import (
    RowlessArchiveRepository,
)
from mc_server_dashboard_api.servers.domain.schedule_repository import (
    ScheduleRepository,
    ScheduleRunRepository,
)


class UnitOfWork(abc.ABC):
    """Port: an atomic transaction exposing the servers repositories."""

    servers: ServerRepository
    backups: BackupRepository
    groups: GroupRepository
    game_sessions: GameSessionRepository
    plugins: PluginRepository
    resource_packs: ResourcePackRepository
    schedules: ScheduleRepository
    schedule_runs: ScheduleRunRepository
    rowless_archives: RowlessArchiveRepository

    @abc.abstractmethod
    async def __aenter__(self) -> UnitOfWork:
        """Begin the transaction and bind the repositories."""

    @abc.abstractmethod
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Roll back if the block is left without an explicit commit."""

    @abc.abstractmethod
    async def commit(self) -> None:
        """Make the staged changes durable."""

    @abc.abstractmethod
    async def rollback(self) -> None:
        """Discard the staged changes."""

    @abc.abstractmethod
    def savepoint(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Scope one write so that only *it* is discarded when it fails.

        A refused write deactivates the whole transaction, so a loop that
        catches the refusal and moves to the next item poisons every statement
        after it: the failure resurfaces later, attributed to innocent work
        (issue #2612). Running the write inside this context keeps the refusal
        local -- the surrounding work stands and the caller may go on.

        Leaving the block sends what the body staged, so a write the database
        refuses when it is sent raises there, not at ``commit()``.
        """

    @abc.abstractmethod
    def is_transient(self, exc: BaseException) -> bool:
        """Whether ``exc`` means what this unit of work writes to is unavailable.

        ``exc`` is one this unit of work raised. The outage is for now, so the
        same work in a new unit of work may succeed (issue #4088). Any other
        failure is not one.
        """
