"""A drain of a Worker locks its rows in the order a disconnect of it does.

The drain flips every server the Worker holds that is meant to run to
``desired=stopped``, one UPDATE each, in one transaction. The disconnect marks the same
rows ``unknown`` with one locking read in id order. Were the drain to flip them in its
listing's order, which has no ORDER BY, it could hold a higher id while the disconnect
held a lower one, and PostgreSQL would abort one of them as a deadlock.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (a real PostgreSQL); skipped
otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    StopServersAssignedToWorker,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    WorkerId,
)
from tests.integration.races import await_settled, race_database
from tests.servers.fakes import FakeClock, FakeControlPlane

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_REPORTED_AT = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
_DRAINED_AT = _REPORTED_AT + dt.timedelta(minutes=1)
_DISCONNECTED_AT = _REPORTED_AT + dt.timedelta(minutes=2)


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    async with race_database(migrated_database) as eng:
        yield eng


class _Pause:
    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()


class _PausingServerRepository(SqlAlchemyServerRepository):
    """Lists in descending id order, and holds after the first flip."""

    def __init__(self, session: AsyncSession, pause: _Pause) -> None:
        super().__init__(session)
        self._pause = pause

    async def list_desired_running_assigned(self) -> list[Server]:
        listed = await super().list_desired_running_assigned()
        return sorted(listed, key=lambda server: server.id.value, reverse=True)

    async def update_lifecycle(
        self,
        server: Server,
        *,
        expected_from: DesiredState,
        expected_assigned_worker_id: WorkerId | None,
        write_config: bool = False,
    ) -> bool:
        applied = await super().update_lifecycle(
            server,
            expected_from=expected_from,
            expected_assigned_worker_id=expected_assigned_worker_id,
            write_config=write_config,
        )
        if not self._pause.reached.is_set():
            self._pause.reached.set()
            await self._pause.resume.wait()
        return applied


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
    """Servers unit of work reporting its first transaction's backend pid."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pid: asyncio.Future[int],
    ) -> None:
        super().__init__(session_factory, InProcessRealTimeEvents())
        self._pid = pid

    async def __aenter__(self) -> _PidUnitOfWork:
        await super().__aenter__()
        assert self._session is not None
        if not self._pid.done():
            self._pid.set_result(
                (
                    await self._session.execute(text("SELECT pg_backend_pid()"))
                ).scalar_one()
            )
        return self


async def _seed(engine: AsyncEngine, worker: uuid.UUID) -> None:
    """Two servers the Worker runs, both desired and observed running."""

    community = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO community (id, name, created_at, updated_at) "
                "VALUES (:id, 'guild', now(), now())"
            ),
            {"id": community},
        )
        for name in ("survival", "creative"):
            server = uuid.uuid4()
            await conn.execute(
                text(
                    "INSERT INTO server "
                    "(id, community_id, name, mc_edition, mc_version, server_type, "
                    "config, slug, desired_state, observed_state, observed_at, "
                    "assigned_worker_id, created_at, updated_at) VALUES "
                    "(:id, :cid, :name, 'java', '1.21', 'vanilla', '{}'::jsonb, "
                    ":slug, 'running', 'running', :at, :worker, now(), now())"
                ),
                {
                    "id": server,
                    "cid": community,
                    "name": name,
                    "slug": f"srv-{str(server)[:8]}-00",
                    "at": _REPORTED_AT,
                    "worker": worker,
                },
            )


async def _disconnect(
    factory: async_sessionmaker[AsyncSession],
    worker: WorkerId,
    pid: asyncio.Future[int],
) -> None:
    """The disconnect's write, as the reconciler's repeat of it makes it."""

    async with _PidUnitOfWork(factory, pid) as uow:
        await uow.servers.mark_worker_servers_unknown(worker, _DISCONNECTED_AT)
        await uow.commit()


async def test_a_drain_overlapping_a_disconnect_of_its_worker_does_not_deadlock(
    engine: AsyncEngine,
) -> None:
    worker = WorkerId(uuid.uuid4())
    await _seed(engine, worker.value)
    factory = create_session_factory(engine)
    pause = _Pause()
    drain = asyncio.create_task(
        StopServersAssignedToWorker(
            uow=_PausingUnitOfWork(factory, pause),
            clock=FakeClock(_DRAINED_AT),
            control_plane=FakeControlPlane(),
        )(worker_id=worker)
    )
    await pause.reached.wait()
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    disconnect = asyncio.create_task(_disconnect(factory, worker, pid))
    await await_settled(
        engine, disconnect, lambda: pid.result() if pid.done() else None
    )
    # The disconnect waits on a row the paused drain has flipped.
    assert not disconnect.done()
    pause.resume.set()

    # Both finish: the drain commits, then the disconnect it held off marks the
    # rows it stopped.
    assert len(await drain) == 2
    await disconnect
    async with engine.connect() as conn:
        rows = (
            await conn.execute(text("SELECT desired_state, observed_state FROM server"))
        ).all()
    assert sorted(tuple(row) for row in rows) == [("stopped", "unknown")] * 2
