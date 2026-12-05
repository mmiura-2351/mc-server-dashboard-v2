"""Two creates that leave the game port blank race for the same free port (#4544).

Each create picks the lowest free port from its own read of the taken set, so
two whose reads both come before either commit pick the same one, and
``UNIQUE(game_port)`` refuses the second commit. Neither request chose a port,
so the loser picks again instead of answering 409 ``port_taken``.

These run the real use case over PostgreSQL, where the constraint fires.
DB-gated (TESTING.md Section 5): runs only when ``MCD_TEST_DATABASE_URL`` is set.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from tests.integration.test_create_start_race import (  # noqa: F401
    _FixedClock,
    _seed_community,
    engine,
)
from tests.servers.fakes import FakeVersionValidator

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
    ),
    # Every publish on the fs backend fsyncs (issue #3651).
    pytest.mark.timeout(300),
]


class _BarrierUnitOfWork(ServersUnitOfWork):
    """Holds its first commit until the other creator has reached its own."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        barrier: asyncio.Barrier,
    ) -> None:
        super().__init__(session_factory, InProcessRealTimeEvents())
        self._barrier = barrier
        self._first = True

    async def commit(self) -> None:
        if self._first:
            self._first = False
            await self._barrier.wait()
        await super().commit()


async def test_two_creates_without_a_port_both_get_one(
    engine: AsyncEngine,  # noqa: F811
    tmp_path: Path,
) -> None:
    community_id = await _seed_community(engine)
    storage = FsStorage(tmp_path)
    barrier = asyncio.Barrier(2)

    async def create(name: str) -> Server:
        return await CreateServer(
            uow=_BarrierUnitOfWork(create_session_factory(engine), barrier),
            clock=_FixedClock(),
            version_validator=FakeVersionValidator(),
            file_store=StorageFileStoreAdapter(storage=storage),
            port_range=PortRange(start=25565, end=25664),
            lifecycle_lock=PgLifecycleLock(engine),
        )(
            community_id=community_id,
            name=name,
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
        )

    alpha, beta = await asyncio.gather(create("alpha"), create("beta"))

    assert {alpha.game_port, beta.game_port} == {25565, 25566}
