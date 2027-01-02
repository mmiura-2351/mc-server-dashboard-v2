"""A write to a server's row inside its start's launch keeps the launch's clear.

Just before it sends the start, the launch re-reads the row, then clears
``awaiting_hydrate`` and records the JAR its hydrate delivered, both guarded on the
``updated_at`` that re-read saw. A settings edit or a restart that committed in between
would move that stamp, so both writes would match no row: the start would answer with
the mark still set, and its own instance's ``running`` report would then be recorded as
an adoption. So the launch holds the row's lock from its re-read to its commit, and such
a writer waits for that commit.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (a real PostgreSQL); skipped
otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    StartServer,
)
from mc_server_dashboard_api.servers.application.manage_server import UpdateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_DELIVERED_CONFIG_FIELD,
    JAR_KEY_CONFIG_FIELD,
    ServerId,
    WorkerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.integration.races import SETTLE_TIMEOUT, await_settled, race_database
from tests.integration.test_lifecycle_scenarios import (
    _AdvancingClock,
    _create_server,
    _load,
)
from tests.servers.fakes import (
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    async with race_database(migrated_database) as eng:
        yield eng


class _Pause:
    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()


class _PausingServerRepository(SqlAlchemyServerRepository):
    """Holds the launch between its re-read of the row and its clear."""

    def __init__(self, session: AsyncSession, pause: _Pause) -> None:
        super().__init__(session)
        self._pause = pause

    async def clear_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId, *, updated_at: dt.datetime
    ) -> bool:
        self._pause.reached.set()
        await self._pause.resume.wait()
        return await super().clear_awaiting_hydrate(
            server_id, worker_id, updated_at=updated_at
        )


class _PausingUnitOfWork(ServersUnitOfWork):
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], pause: _Pause
    ) -> None:
        super().__init__(session_factory, InProcessRealTimeEvents())
        self._pause = pause

    async def __aenter__(self) -> _PausingUnitOfWork:
        await super().__aenter__()
        assert self._session is not None
        self.servers = _PausingServerRepository(self._session, self._pause)
        return self


class _PidUnitOfWork(ServersUnitOfWork):
    """Reports the backend pid of the transaction it opened last."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory, InProcessRealTimeEvents())
        self.pid: int | None = None

    async def __aenter__(self) -> _PidUnitOfWork:
        await super().__aenter__()
        assert self._session is not None
        self.pid = (
            await self._session.execute(text("SELECT pg_backend_pid()"))
        ).scalar_one()
        return self


async def _allow(_permission: str) -> bool:
    return True


async def _edit(uow: _PidUnitOfWork, clock: _AdvancingClock, server: Server) -> Server:
    """A PATCH of only a key allowed in any state."""

    return await UpdateServer(
        uow=uow,
        clock=clock,
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )(
        community_id=server.community_id,
        server_id=server.id,
        config={"snapshot_interval_seconds": 900},
        authorize=_allow,
    )


async def _restart(
    uow: _PidUnitOfWork, clock: _AdvancingClock, server: Server
) -> Server:
    return await RestartServer(
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=clock,
        store_generation=FakeStoreGenerationReader(),
    )(community_id=server.community_id, server_id=server.id)


_Writer = Callable[
    [_PidUnitOfWork, _AdvancingClock, Server], Coroutine[Any, Any, Server]
]


async def _until_paused(pause: _Pause, start: asyncio.Task[Server]) -> None:
    reached = asyncio.ensure_future(pause.reached.wait())
    await asyncio.wait(
        {reached, start}, timeout=SETTLE_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
    )
    reached.cancel()
    if start.done():
        start.result()
    assert pause.reached.is_set(), "the launch did not reach its clear"


@pytest.mark.parametrize("write", [_edit, _restart], ids=["edit", "restart"])
async def test_a_write_inside_the_launch_leaves_the_start_its_own_instance(
    engine: AsyncEngine, write: _Writer
) -> None:
    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    factory = create_session_factory(engine)
    pause = _Pause()
    start = asyncio.create_task(
        StartServer(
            uow=_PausingUnitOfWork(factory, pause),
            control_plane=FakeControlPlane(place_to=worker),
            clock=clock,
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=FakeFileStore(seed_eula=True),
        )(community_id=server.community_id, server_id=server.id)
    )
    await _until_paused(pause, start)
    placed = await _load(engine, server.id)
    assert placed is not None
    writer_uow = _PidUnitOfWork(factory)
    writer = asyncio.create_task(write(writer_uow, clock, server))
    await await_settled(engine, writer, lambda: writer_uow.pid)
    pause.resume.set()

    await start
    answered = await _load(engine, server.id)
    assert answered is not None
    await writer
    written = await _load(engine, server.id)
    assert written is not None
    recorder = RecordingAuditRecorder()
    reported = await ServersServerStateSink(
        factory,
        clock=clock,
        real_time_events=InProcessRealTimeEvents(),
        audit=recorder,
    ).record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state="running",
        observed_at=clock.now(),
    )

    # The writer wrote the row after the launch's re-read; the start answered
    # with the mark clear and its JAR recorded; its instance's report adopted
    # nothing.
    assert (
        written.updated_at > placed.updated_at,
        answered.awaiting_hydrate,
        answered.config.get(JAR_DELIVERED_CONFIG_FIELD),
        reported,
        [e for e in recorder.events if e.operation == ops.SERVER_ADOPT_INSTANCE],
    ) == (True, False, answered.config[JAR_KEY_CONFIG_FIELD], True, [])
