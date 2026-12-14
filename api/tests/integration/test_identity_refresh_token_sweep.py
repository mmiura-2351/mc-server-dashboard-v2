"""The ``refresh_token`` expiry sweep against PostgreSQL (issue #4829).

A token past its ``expires_at`` names no session on any endpoint, so the sweep
deletes it and no answer changes. These pin its batches, a session whose listed
token it deleted, and a row another transaction holds while it runs.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (a real PostgreSQL); skipped
otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
from collections.abc import AsyncIterator, Sequence

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.identity.adapters.models import RefreshTokenModel
from mc_server_dashboard_api.identity.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from mc_server_dashboard_api.identity.application.issue_tokens import issue_token_pair
from mc_server_dashboard_api.identity.application.list_sessions import ListSessions
from mc_server_dashboard_api.identity.application.refresh_session import (
    RefreshSession,
)
from mc_server_dashboard_api.identity.application.revoke_other_sessions import (
    RevokeOtherSessions,
)
from mc_server_dashboard_api.identity.application.revoke_session import (
    RevokeSession,
)
from mc_server_dashboard_api.identity.application.sweep_refresh_tokens import (
    SweepRefreshTokens,
)
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_ROTATED,
    REVOKED_USER,
    RefreshToken,
)
from mc_server_dashboard_api.identity.domain.value_objects import (
    RefreshTokenId,
    RotationChainId,
    UserId,
)
from tests.identity.fakes import FakeClock, FakeTokenService, make_user
from tests.integration.races import SETTLE_TIMEOUT, race_database

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_REFRESH_TTL = dt.timedelta(days=14)


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    # The race engine: a failure while a transaction holds a row must not hang
    # the downgrade at teardown.
    assert _DB_URL is not None
    async with race_database(_DB_URL) as eng:
        yield eng


async def _seed_user(factory: async_sessionmaker[AsyncSession]) -> UserId:
    user = make_user()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.users.add(user)
        await uow.commit()
    return user.id


def _token(
    user_id: UserId,
    secret: str,
    *,
    expires_at: dt.datetime,
    rotated_at: dt.datetime | None = None,
) -> RefreshToken:
    return RefreshToken(
        id=RefreshTokenId.new(),
        user_id=user_id,
        chain_id=RotationChainId.new(),
        token_hash=f"hash::{secret}",
        issued_at=expires_at - _REFRESH_TTL,
        expires_at=expires_at,
        revoked_at=rotated_at,
        revoked_reason=None if rotated_at is None else REVOKED_ROTATED,
    )


async def _seed_tokens(
    factory: async_sessionmaker[AsyncSession], tokens: Sequence[RefreshToken]
) -> None:
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for token in tokens:
            await uow.refresh_tokens.add(token)
        await uow.commit()


async def _stored_hashes(factory: async_sessionmaker[AsyncSession]) -> set[str]:
    async with factory() as session:
        rows = await session.execute(select(RefreshTokenModel.token_hash))
        return set(rows.scalars())


async def test_one_tick_deletes_every_expired_token_in_batches(
    engine: AsyncEngine,
) -> None:
    factory = create_session_factory(engine)
    user_id = await _seed_user(factory)
    expired = [
        _token(user_id, f"expired-{hours}", expires_at=_NOW - dt.timedelta(hours=hours))
        for hours in range(5)
    ]
    live = [
        _token(user_id, "live", expires_at=_NOW + dt.timedelta(seconds=1)),
        # A rotated predecessor inside the reuse grace window.
        _token(
            user_id,
            "graced",
            expires_at=_NOW + _REFRESH_TTL,
            rotated_at=_NOW - dt.timedelta(seconds=5),
        ),
    ]
    await _seed_tokens(factory, [*expired, *live])
    sweep = SweepRefreshTokens(
        uow=SqlAlchemyUnitOfWork(factory), clock=FakeClock(_NOW), batch_size=2
    )

    deleted = await sweep.tick()

    assert deleted == 5
    assert await _stored_hashes(factory) == {"hash::live", "hash::graced"}


async def test_a_session_keeps_its_listed_id_after_its_listed_token_is_swept(
    engine: AsyncEngine,
) -> None:
    # Probes C1 and C2 of the plan: with a token row's id as the session id,
    # sweeping the listed token made keep_session_id keep nothing and
    # revoke-one miss. The id is the chain's, which the sweep leaves alone.
    factory = create_session_factory(engine)
    user_id = await _seed_user(factory)
    tokens = FakeTokenService()
    clock = FakeClock(_NOW)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        login = await issue_token_pair(
            uow=uow,
            tokens=tokens,
            user_id=user_id,
            chain_id=RotationChainId.new(),
            now=_NOW,
            refresh_ttl=_REFRESH_TTL,
        )
        await uow.commit()
    clock.set(_NOW + dt.timedelta(days=13))
    (listed,) = await ListSessions(uow=SqlAlchemyUnitOfWork(factory), clock=clock)(
        user_id=user_id
    )
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=tokens,
        clock=clock,
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=dt.timedelta(seconds=60),
    )
    rotated = await refresh(refresh_token=login.refresh_token)
    clock.set(listed.expires_at + dt.timedelta(days=1))
    swept = await SweepRefreshTokens(
        uow=SqlAlchemyUnitOfWork(factory), clock=clock
    ).tick()
    assert swept == 1
    assert listed.token_hash not in await _stored_hashes(factory)

    await RevokeOtherSessions(
        uow=SqlAlchemyUnitOfWork(factory), tokens=tokens, clock=clock
    )(user_id=user_id, current_refresh_token=None, keep_session_id=listed.chain_id)
    await refresh(refresh_token=rotated.refresh_token)
    revoked = await RevokeSession(uow=SqlAlchemyUnitOfWork(factory), clock=clock)(
        user_id=user_id, session_id=listed.chain_id
    )

    assert revoked is True


async def test_the_sweep_skips_a_row_another_transaction_holds(
    engine: AsyncEngine,
) -> None:
    # A revocation holds a user's expired rows under its session lock. The sweep
    # must not wait for them: it leaves the held row to a later tick.
    # wait_for only bounds a regression, which would block until the holder
    # ends.
    factory = create_session_factory(engine)
    user_id = await _seed_user(factory)
    await _seed_tokens(
        factory,
        [
            _token(user_id, "held", expires_at=_NOW),
            _token(user_id, "free", expires_at=_NOW),
        ],
    )
    sweep = SweepRefreshTokens(uow=SqlAlchemyUnitOfWork(factory), clock=FakeClock(_NOW))

    async with SqlAlchemyUnitOfWork(factory) as holder:
        await holder.refresh_tokens.revoke(
            "hash::held", revoked_at=_NOW, reason=REVOKED_USER
        )
        first = await asyncio.wait_for(sweep.tick(), SETTLE_TIMEOUT)
        await holder.commit()
    left_after_first = await _stored_hashes(factory)
    second = await sweep.tick()

    assert (first, left_after_first) == (1, {"hash::held"})
    assert (second, await _stored_hashes(factory)) == (1, set())
