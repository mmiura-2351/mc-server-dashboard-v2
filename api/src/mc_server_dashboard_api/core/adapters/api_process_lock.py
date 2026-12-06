"""The API process lock: one API process per database (issue #3903).

Every in-process guard the store relies on, the ``incoming/`` staging pin, the
hydrate reader leases, the per-server storage lock and the in-flight publish
registration, protects only against work in the same process. So the API runs as
one process per database and store (STORAGE.md Section 4.3). This lock enforces
that: the lifespan takes a session-level advisory lock on a fixed key before it
touches the store, holds it for the life of the process, and releases it last,
after the rest of the teardown. The operator commands do not take it, so they
run alongside the API. An advisory lock is scoped to the session's database, so
the lock is per database; the store owner marker ties the store to it.

**Startup.** :func:`take_api_process_lock` polls ``pg_try_advisory_lock`` for up
to 10 s, which covers a predecessor still shutting down. Then it logs one ERROR
naming the session that holds the lock and raises
:class:`ApiProcessLockHeldError`, which fails the startup: uvicorn runs the
lifespan before it binds, and exits 3.

**While serving.** PostgreSQL releases the lock when its session ends (a dropped
connection, a database restart, a terminated backend) and tells the holder
nothing, so :meth:`HeldApiProcessLock.watch` checks it every 10 s. A lock found
lost is taken again on a new connection, and the API serves on. If another
session holds it by then, this one stops at once, without its teardown
(``os._exit(1)``): a crash, which the store is built to survive. A graceful stop
would first wait for the requests in flight, an upload for minutes, while this
process's sweeps and GCs went on. That other session is another API process's,
or this process's own former session that has not ended yet, as when only the
lock's connection to a remote database stalls; a restart is then refused until
that session ends. From a loss until a check finds it, a second process can
start; closing that window would take fencing the store does not have.

The lock lives on its own engine with one connection, held in AUTOCOMMIT for the
life of the process, so it takes no slot of the app's pool and never sits idle
in a transaction. Like the lifecycle lock, it needs a direct or session-pooled
connection to PostgreSQL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from mc_server_dashboard_api.config import DatabaseSettings
from mc_server_dashboard_api.core.adapters.database import (
    create_engine,
    translate_connect_outages,
)

_LOG = logging.getLogger(__name__)

# Fixed, like the first-user bootstrap key (0x6D63_7364_0001), and distinct from
# it: a session lock on a key blocks a transaction lock on the same key.
API_PROCESS_LOCK_KEY = 0x6D63_7364_0002

# How long a starting API waits for the lock, and how often it tries. Well under
# the compose healthcheck's 50 s, and long enough for a predecessor's teardown.
_ACQUIRE_BUDGET_SECONDS = 10.0
_ACQUIRE_POLL_SECONDS = 0.5

# How often a serving API checks that it still holds the lock.
_VERIFY_INTERVAL_SECONDS = 10.0

# How long the check and the release's unlock may wait for their answer. Either
# is one statement on an open connection; one that does not answer in time
# counts as a dead connection.
_CHECK_TIMEOUT_SECONDS = 5.0
_RELEASE_TIMEOUT_SECONDS = 5.0

_TRY_SQL = text("SELECT pg_try_advisory_lock(:key)")
_UNLOCK_SQL = text("SELECT pg_advisory_unlock(:key)")

# Whether THIS session holds the lock. A bigint key is stored split across
# ``classid`` (high 32 bits) and ``objid`` (low 32 bits), with ``objsubid = 1``.
_HELD_SQL = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
    " AND pid = pg_backend_pid() AND granted AND objsubid = 1"
    " AND ((classid::bigint << 32) | objid::bigint) = :key)"
)

# The session that holds the lock in this database. ``pg_locks`` lists the
# advisory locks of every database in the cluster, so it is filtered on this one.
_HOLDER_SQL = text(
    "SELECT l.pid, a.client_addr, a.backend_start FROM pg_locks l"
    " LEFT JOIN pg_stat_activity a ON a.pid = l.pid"
    " WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1"
    " AND l.database = (SELECT oid FROM pg_database"
    " WHERE datname = current_database())"
    " AND ((l.classid::bigint << 32) | l.objid::bigint) = :key"
)

_RULE = "the API runs as one process per database and store (DEPLOYMENT.md Section 4)"


class ApiProcessLockHeldError(Exception):
    """Another API process holds this database's API process lock."""


def _stop_this_process() -> None:
    os._exit(1)


async def take_api_process_lock(
    database: DatabaseSettings,
    *,
    on_taken_by_another: Callable[[], None] | None = None,
) -> HeldApiProcessLock:
    """Take the lock, or raise :class:`ApiProcessLockHeldError` within 10 s.

    ``on_taken_by_another`` is what :meth:`HeldApiProcessLock.verify` calls when
    it finds another session holding the lock; by default the process stops.
    """

    engine = create_engine(
        database.url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=database.pool_timeout_seconds,
        connect_timeout=database.connect_timeout_seconds,
        statement_timeout=database.statement_timeout_seconds,
    )
    translate_connect_outages(engine)
    try:
        conn = await _connect(engine)
        try:
            await _acquire(conn)
        except BaseException:
            await conn.close()
            raise
    except BaseException:
        await engine.dispose()
        raise
    return HeldApiProcessLock(engine, conn, on_taken_by_another or _stop_this_process)


class HeldApiProcessLock:
    """The API process lock this process holds, on its own engine."""

    def __init__(
        self,
        engine: AsyncEngine,
        conn: AsyncConnection,
        on_taken_by_another: Callable[[], None],
    ) -> None:
        self._engine = engine
        self._conn: AsyncConnection | None = conn
        self._on_taken_by_another = on_taken_by_another
        self._unreachable = False

    async def watch(self) -> None:
        """Check the lock every 10 s until cancelled."""

        while True:
            await asyncio.sleep(_VERIFY_INTERVAL_SECONDS)
            await self.verify()

    async def verify(self) -> None:
        """One check: confirm the lock, or take it again on a new connection.

        A lock taken again is a WARNING. A database that cannot be reached is a
        WARNING once per outage, and the next check tries again. A lock another
        session holds is an ERROR naming that session, then
        ``on_taken_by_another``.
        """

        if self._conn is not None:
            # A failed or hung check counts as a dead session. A cancellation
            # goes on as itself and leaves the connection, which the release
            # then uses.
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_CHECK_TIMEOUT_SECONDS):
                    if await self._conn.scalar(
                        _HELD_SQL, {"key": API_PROCESS_LOCK_KEY}
                    ):
                        return
            await self._drop_connection()
        try:
            self._conn = await _connect(self._engine)
            taken = await self._conn.scalar(_TRY_SQL, {"key": API_PROCESS_LOCK_KEY})
            holder = None if taken else await _holder(self._conn)
        except Exception as exc:
            await self._drop_connection()
            if not self._unreachable:
                self._unreachable = True
                _LOG.warning(
                    "the API process lock was lost with its database session, "
                    "and the database could not be reached to take it again "
                    "(%s); this process serves on and tries again every %g s",
                    type(exc).__name__,
                    _VERIFY_INTERVAL_SECONDS,
                )
            return
        self._unreachable = False
        if taken:
            _LOG.warning(
                "the API process lock was lost with its database session and "
                "has been taken again on a new session"
            )
            return
        if holder is None:
            # The session that held it ended between the two reads, as this
            # process's own former session can while it closes: the next check
            # takes the lock.
            return
        _LOG.error(
            "this process's check of its API process lock failed and another "
            "database session holds the lock (%s), so this process stops now: "
            "%s. That session is another API process's, or this process's own "
            "former lock session that has not ended yet, as on a stalled "
            "connection to a remote database. A restart is refused while it "
            "remains; if no other API process runs, end it with "
            "SELECT pg_terminate_backend(%d).",
            _session(holder),
            _RULE,
            holder.pid,
        )
        self._on_taken_by_another()

    async def release(self) -> None:
        """Unlock within 5 s, then close the connection and dispose the engine.

        An unlock that fails or gets no answer is not an error: closing the
        connection ends the session, and the lock with it.
        """

        if self._conn is not None:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_RELEASE_TIMEOUT_SECONDS):
                    await self._conn.scalar(_UNLOCK_SQL, {"key": API_PROCESS_LOCK_KEY})
            await self._drop_connection()
        await self._engine.dispose()

    async def _drop_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        # Invalidated, not returned for reuse: it failed, hung or no longer
        # holds the lock. This also frees the engine's one slot for the next
        # connection.
        with contextlib.suppress(Exception):
            await conn.invalidate()
        with contextlib.suppress(Exception):
            await conn.close()


async def _connect(engine: AsyncEngine) -> AsyncConnection:
    conn = await engine.connect()
    # A session lock is not released by a commit, so AUTOCOMMIT keeps the
    # connection out of an idle transaction without dropping the lock.
    return await conn.execution_options(isolation_level="AUTOCOMMIT")


async def _acquire(conn: AsyncConnection) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ACQUIRE_BUDGET_SECONDS
    while not await conn.scalar(_TRY_SQL, {"key": API_PROCESS_LOCK_KEY}):
        if loop.time() >= deadline:
            holder = await _holder(conn)
            if holder is None:
                # Released between the try and the read: try again.
                continue
            message = _refusal(holder)
            _LOG.error(message)
            raise ApiProcessLockHeldError(message)
        await asyncio.sleep(_ACQUIRE_POLL_SECONDS)


async def _holder(conn: AsyncConnection) -> Row[Any] | None:
    result = await conn.execute(_HOLDER_SQL, {"key": API_PROCESS_LOCK_KEY})
    return result.first()


def _session(holder: Row[Any]) -> str:
    session = f"database session pid {holder.pid}"
    if holder.client_addr is not None:
        session += f" from {holder.client_addr}"
    if holder.backend_start is not None:
        session += f", connected {holder.backend_start.isoformat()}"
    return session


def _refusal(holder: Row[Any]) -> str:
    return (
        "another API process holds this database's API process lock "
        f"({_session(holder)}), so this one will not start: {_RULE}. Stop the "
        "other API process. If none is running, the session is stale: end it "
        f"with SELECT pg_terminate_backend({holder.pid})."
    )
