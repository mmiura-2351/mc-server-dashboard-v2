"""Async-SQLAlchemy adapter for the :class:`LoginAttemptStore` Port.

Persists brute-force / lockout state in the ``login_attempt`` and
``account_lockout`` tables (SECURITY.md Section 3). Each operation runs in its own
short transaction from the session factory: attempt recording and lockout writes
must survive a *failed* login, which deliberately does not commit the identity
:class:`UnitOfWork`, so this store cannot share that transaction. The operations
called inside :meth:`~SqlAlchemyLoginAttemptStore.serialized` share that block's
transaction instead.

``record_attempt`` and ``lock`` upsert/insert and commit; the counts are bounded
``COUNT`` queries over the windowed indexes; ``prune_attempts`` is the bounded
periodic delete that keeps the table from growing without bound.

**Serialized blocks.** A block takes transaction-scoped advisory locks keyed on
the IP, then on the username, before its first statement (issue #4534). No row
can serve: an IP has none, and a username's lockout row may not exist yet.
Every block takes the IP's lock before the username's and no other lock, so two
blocks never wait for each other in a cycle; a key that collides with another
advisory lock's only makes the two wait for each other.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.identity.adapters.models import (
    AccountLockoutModel,
    LoginAttemptModel,
)
from mc_server_dashboard_api.identity.domain.login_attempt_store import (
    Lockout,
    LoginAttemptStore,
)
from mc_server_dashboard_api.identity.domain.value_objects import Username

# Marker stored in ``login_attempt.failure_reason`` on a registration row so its
# per-IP count is isolated from the login per-username/per-IP *failure* counts
# (issue #362). Registration rows carry ``success=True`` so they are invisible to
# ``count_*_failures`` (which filter ``success=False``); this marker is the extra
# discriminator ``count_ip_registrations`` selects on. An adapter-private storage
# detail of how the shared table is reused.
_REGISTRATION_REASON = "registration"
_LOCK_NAMESPACE = "mcsd:login-attempts"


def _lock_key(kind: str, value: str) -> int:
    """Fold an IP or a username into the signed 64-bit key of its lock."""

    digest = hashlib.blake2b(
        f"{_LOCK_NAMESPACE}:{kind}:{value}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big") - (1 << 63)


class SqlAlchemyLoginAttemptStore(LoginAttemptStore):
    """:class:`LoginAttemptStore` adapter over an async-SQLAlchemy session factory."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        async with self._session_factory() as session:
            yield session
            await session.commit()

    async def username_key(self, username: Username) -> str:
        # PostgreSQL's lower(), the fold of the account lookup and of the
        # uq_user_username_lower index: Python has no copy of its table (#4759).
        async with self._transaction() as session:
            key = await session.scalar(select(func.lower(username.value)))
        return str(key)

    @asynccontextmanager
    async def serialized(
        self, *, username: str | None, ip: str | None
    ) -> AsyncIterator[LoginAttemptStore]:
        async with self._session_factory() as session:
            for kind, value in (("ip", ip), ("username", username)):
                if value is not None:
                    await session.execute(
                        text("SELECT pg_advisory_xact_lock(:key)").bindparams(
                            key=_lock_key(kind, value)
                        )
                    )
            yield _SerializedStore(session)
            await session.commit()

    async def record_attempt(
        self,
        *,
        username: str,
        ip: str | None,
        success: bool,
        failure_reason: str | None,
        at: dt.datetime,
    ) -> int:
        async with self._transaction() as session:
            row = LoginAttemptModel(
                username=username,
                ip=ip,
                success=success,
                failure_reason=failure_reason,
                created_at=at,
            )
            session.add(row)
            await session.flush()
            return row.id

    async def settle_attempt(
        self, attempt_id: int, *, success: bool, failure_reason: str | None
    ) -> None:
        async with self._transaction() as session:
            await session.execute(
                update(LoginAttemptModel)
                .where(LoginAttemptModel.id == attempt_id)
                .values(success=success, failure_reason=failure_reason)
            )

    async def withdraw_attempt(self, attempt_id: int) -> None:
        async with self._transaction() as session:
            await session.execute(
                delete(LoginAttemptModel).where(LoginAttemptModel.id == attempt_id)
            )

    async def count_username_failures(
        self, username: str, *, since: dt.datetime
    ) -> int:
        async with self._transaction() as session:
            stmt = (
                select(func.count())
                .select_from(LoginAttemptModel)
                .where(
                    LoginAttemptModel.username == username,
                    LoginAttemptModel.success.is_(False),
                    LoginAttemptModel.created_at >= since,
                )
            )
            return (await session.execute(stmt)).scalar_one()

    async def count_ip_failures(self, ip: str, *, since: dt.datetime) -> int:
        async with self._transaction() as session:
            stmt = (
                select(func.count())
                .select_from(LoginAttemptModel)
                .where(
                    LoginAttemptModel.ip == ip,
                    LoginAttemptModel.success.is_(False),
                    LoginAttemptModel.created_at >= since,
                )
            )
            return (await session.execute(stmt)).scalar_one()

    async def record_registration(self, *, ip: str, at: dt.datetime) -> None:
        # Stored with ``success=True`` (not a login failure) and the registration
        # marker so it never feeds the login failure counts (issue #362). The
        # ``username`` column is non-nullable, so the empty string stands in -- a
        # registration row keys on ``ip`` alone.
        async with self._transaction() as session:
            session.add(
                LoginAttemptModel(
                    username="",
                    ip=ip,
                    success=True,
                    failure_reason=_REGISTRATION_REASON,
                    created_at=at,
                )
            )

    async def count_ip_registrations(self, ip: str, *, since: dt.datetime) -> int:
        async with self._transaction() as session:
            stmt = (
                select(func.count())
                .select_from(LoginAttemptModel)
                .where(
                    LoginAttemptModel.ip == ip,
                    LoginAttemptModel.failure_reason == _REGISTRATION_REASON,
                    LoginAttemptModel.created_at >= since,
                )
            )
            return (await session.execute(stmt)).scalar_one()

    async def get_lockout(self, username: str) -> Lockout | None:
        async with self._transaction() as session:
            row = await session.get(AccountLockoutModel, username)
            if row is None:
                return None
            return Lockout(
                locked_until=row.locked_until, lockout_count=row.lockout_count
            )

    async def lock(
        self, username: str, *, locked_until: dt.datetime, lockout_count: int
    ) -> None:
        async with self._transaction() as session:
            stmt = insert(AccountLockoutModel).values(
                username=username,
                locked_until=locked_until,
                lockout_count=lockout_count,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[AccountLockoutModel.username],
                set_={
                    "locked_until": locked_until,
                    "lockout_count": lockout_count,
                },
            )
            await session.execute(stmt)

    async def clear_lockout(self, username: str) -> None:
        async with self._transaction() as session:
            await session.execute(
                delete(AccountLockoutModel).where(
                    AccountLockoutModel.username == username
                )
            )

    async def prune_attempts(self, *, older_than: dt.datetime) -> None:
        async with self._transaction() as session:
            await session.execute(
                delete(LoginAttemptModel).where(
                    LoginAttemptModel.created_at < older_than
                )
            )


class _SerializedStore(SqlAlchemyLoginAttemptStore):
    """The store a serialized block yields: each call runs in the block's
    transaction, which the block ends."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        yield self._session
