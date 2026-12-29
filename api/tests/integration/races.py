"""Shared harness for the DB race tests.

A race test pauses one transaction at a chosen point, starts a competitor on
another connection, waits until the competitor has either finished or blocked
on a lock (:func:`await_settled`), and only then resumes the paused one. The
interleaving is explicit, not timed; the waits are bounded only so that a
harness bug fails the test instead of hanging it.

Those bounds must not depend on the disk. A COMMIT normally waits for its WAL flush, and
on a host under writeback pressure that fsync waits behind every other process's dirty
pages: single commits were seen waiting 20 s and more, so a phase of two or three
commits can outgrow the bound. Which transaction waits for which does not depend on
durability, so the race engine runs with ``synchronous_commit`` off: a commit still
releases its locks and is visible at once, it only does not wait for the flush.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import ServerId
from tests.integration.migrate import downgrade_base, upgrade_head

# Upper bound on how long a transaction may take to reach its pause point, or a
# competitor to settle (commit, or block on a lock), before the test fails
# instead of hanging.
SETTLE_TIMEOUT = 10.0


@asynccontextmanager
async def race_database(url: str) -> AsyncIterator[AsyncEngine]:
    """Yield the race engine on a freshly migrated database; downgrade on exit."""

    await downgrade_base(url)
    await upgrade_head(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"synchronous_commit": "off"}}
    )
    try:
        yield engine
    finally:
        await _end_leftover_transactions(engine)
        await engine.dispose()
        await downgrade_base(url)


async def _end_leftover_transactions(engine: AsyncEngine) -> None:
    """Terminate every other transaction open on the engine's database.

    A test that fails before resuming its paused transaction leaves it open with
    its locks held, and the downgrade would wait for them forever instead of
    letting the failure be reported. Each termination is waited for, so no lock
    of a leftover is still held when the downgrade starts.
    """

    async with engine.connect() as conn:
        await conn.execute(
            text(
                "SELECT pg_terminate_backend(pid, :wait_ms) FROM pg_stat_activity"
                " WHERE datname = current_database()"
                " AND pid <> pg_backend_pid() AND xact_start IS NOT NULL"
            ),
            {"wait_ms": int(SETTLE_TIMEOUT * 1000)},
        )


async def await_settled(
    engine: AsyncEngine,
    competitor: asyncio.Task[Any],
    pid: Callable[[], int | None],
) -> None:
    """Return once ``competitor`` has finished or is blocked on a lock.

    ``pid`` reports the backend pid of the competitor's current transaction, or
    ``None`` while it has none yet.
    """

    query = text(
        "SELECT 1 FROM pg_stat_activity WHERE pid = :pid AND wait_event_type = 'Lock'"
    )
    deadline = asyncio.get_running_loop().time() + SETTLE_TIMEOUT
    while not competitor.done():
        backend = pid()
        if backend is not None:
            async with engine.connect() as conn:
                if (await conn.execute(query, {"pid": backend})).first():
                    return
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail("competitor neither committed nor blocked on a lock")
        await asyncio.sleep(0.02)


class ServerDeletePidUnitOfWork(SqlAlchemyUnitOfWork):
    """Servers unit of work reporting the backend pid ``DeleteServer`` deletes on.

    ``DeleteServer`` enters its unit of work several times, and each entry may get
    another pooled connection. So the pid is read right before the server's DELETE,
    on the session that runs it.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pid: asyncio.Future[int],
    ) -> None:
        super().__init__(session_factory, InProcessRealTimeEvents())
        self._pid = pid

    async def __aenter__(self) -> ServerDeletePidUnitOfWork:
        await super().__aenter__()
        session = self._session
        assert session is not None
        delete = self.servers.delete

        async def reporting(server_id: ServerId) -> None:
            result = await session.execute(text("SELECT pg_backend_pid()"))
            self._pid.set_result(result.scalar_one())
            await delete(server_id)

        setattr(self.servers, "delete", reporting)
        return self
