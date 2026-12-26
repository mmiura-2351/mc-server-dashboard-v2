"""Integration tests for the auth use cases against PostgreSQL.

Exercises the refresh-token DB paths end to end with the real SqlAlchemy UnitOfWork and
JWT TokenService: login issues a persisted pair, refresh rotates it (old token rejected
afterwards), and reuse of a rotated token past the grace window revokes the family.
Logout, restore, the revocation of other sessions and the login lockout run against the
same database. Runs only when ``MCD_TEST_DATABASE_URL`` is set (CI Postgres service).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.identity.adapters.clock import SystemClock
from mc_server_dashboard_api.identity.adapters.login_attempt_store import (
    SqlAlchemyLoginAttemptStore,
)
from mc_server_dashboard_api.identity.adapters.login_failure_delay import (
    FixedLoginFailureDelay,
)
from mc_server_dashboard_api.identity.adapters.models import (
    AccountLockoutModel,
    LoginAttemptModel,
)
from mc_server_dashboard_api.identity.adapters.password_hasher import (
    Argon2PasswordHasher,
)
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.application.change_password import ChangePassword
from mc_server_dashboard_api.identity.application.list_sessions import ListSessions
from mc_server_dashboard_api.identity.application.login import DummyPasswordHash, Login
from mc_server_dashboard_api.identity.application.logout import Logout
from mc_server_dashboard_api.identity.application.refresh_session import RefreshSession
from mc_server_dashboard_api.identity.application.restore_session import RestoreSession
from mc_server_dashboard_api.identity.application.revoke_other_sessions import (
    RevokeOtherSessions,
)
from mc_server_dashboard_api.identity.domain.entities import RefreshToken, User
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    InvalidRefreshTokenError,
    RefreshTokenReuseError,
)
from mc_server_dashboard_api.identity.domain.password_policy import PasswordPolicy
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RefreshTokenId,
    RotationChainId,
    UserId,
    Username,
)
from tests.argon2_diagnostics import log_in_seeded
from tests.identity.fakes import (
    FakeClock,
    RecordingSleeper,
    StubHasher,
    make_brute_force_config,
    make_user,
)
from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PASSWORD = "Wm7!qz#Lp2vT"
_REFRESH_TTL = dt.timedelta(days=14)
_REUSE_GRACE = dt.timedelta(seconds=60)
# The unknown-user verify path's dummy hash (login timing equalization): built
# by the module's first login, then shared by its later ones.
_DUMMY_HASH = DummyPasswordHash(Argon2PasswordHasher(), "dummy")


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


def _tokens() -> JwtTokenService:
    return JwtTokenService(
        signing_key="integration-key",
        algorithm="HS256",
        access_ttl=dt.timedelta(minutes=15),
        download_grant_ttl=dt.timedelta(seconds=30),
        download_cookie_ttl=dt.timedelta(seconds=900),
        clock=SystemClock(),
    )


async def _seed_user(engine: AsyncEngine) -> User:
    hasher = Argon2PasswordHasher()
    now = dt.datetime.now(tz=dt.timezone.utc)
    user = User(
        id=UserId.new(),
        username=Username("alice"),
        email=EmailAddress("alice@example.com"),
        password_hash=await hasher.hash(_PASSWORD),
        created_at=now,
        updated_at=now,
    )
    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.users.add(user)
        await uow.commit()
    return user


async def test_login_then_rotate_then_reuse(engine: AsyncEngine) -> None:
    user = await _seed_user(engine)
    factory = create_session_factory(engine)

    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    pair = (await log_in_seeded(login, engine, user, _PASSWORD)).pair

    # A controllable clock lets the test step the reuse past the grace window so it
    # exercises the theft path (family revoke) deterministically.
    clock = FakeClock(dt.datetime.now(tz=dt.timezone.utc))
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=clock,
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    rotated = await refresh(refresh_token=pair.refresh_token)
    assert rotated.refresh_token != pair.refresh_token

    # Step past the grace window so re-presenting the rotated token is treated as
    # theft, not a concurrent refresh.
    clock.set(clock.now() + _REUSE_GRACE + dt.timedelta(seconds=1))

    # The old (now-rotated) token must be rejected.
    with pytest.raises(InvalidRefreshTokenError):
        await refresh(refresh_token=pair.refresh_token)

    # That reuse revoked the whole family, including the rotated successor, *at the
    # current clock time*. The successor was revoked by a *family* revoke, not a
    # rotation, so re-presenting it must fail immediately -- no clock step -- even
    # though its revocation is only an instant old: a family-revoked token is never
    # graced, or an attacker auto-refreshing within the window would escape the family
    # revoke.
    with pytest.raises(InvalidRefreshTokenError):
        await refresh(refresh_token=rotated.refresh_token)


async def test_logout_with_a_rotated_cookie_kills_the_undelivered_successor(
    engine: AsyncEngine,
) -> None:
    # A refresh rotated the session but its response is still in flight when the browser
    # logs out with the old cookie. The successor that response carries must be dead on
    # arrival -- its late Set-Cookie would otherwise sign the browser's next user in as
    # this one -- while the user's other sign-in stays alive.
    user = await _seed_user(engine)
    factory = create_session_factory(engine)
    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    browser = (await log_in_seeded(login, engine, user, _PASSWORD)).pair
    other_device = (await log_in_seeded(login, engine, user, _PASSWORD)).pair
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=SystemClock(),
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    restore = RestoreSession(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=SystemClock()
    )
    logout = Logout(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=SystemClock()
    )
    in_flight = await refresh(refresh_token=browser.refresh_token)

    await logout(refresh_token=browser.refresh_token)

    with pytest.raises(InvalidRefreshTokenError):
        await restore(refresh_token=in_flight.refresh_token)
    await restore(refresh_token=other_device.refresh_token)
    with pytest.raises(InvalidRefreshTokenError):
        await refresh(refresh_token=in_flight.refresh_token)


async def test_both_transports_refresh_revokes_superseded_cookie_token(
    engine: AsyncEngine,
) -> None:
    # A both-transports refresh uses the body token and revokes the superseded cookie
    # token. Two logins stand in for the body token and the cookie token; afterwards the
    # cookie token can no longer refresh, while the body token's just-issued successor
    # still rotates (no family-wide revoke).
    user = await _seed_user(engine)
    factory = create_session_factory(engine)

    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    body = (await log_in_seeded(login, engine, user, _PASSWORD)).pair
    cookie = (await log_in_seeded(login, engine, user, _PASSWORD)).pair

    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=SystemClock(),
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    rotated = await refresh(
        refresh_token=body.refresh_token, superseded_token=cookie.refresh_token
    )

    # The superseded cookie token can no longer refresh.
    with pytest.raises(InvalidRefreshTokenError):
        await refresh(refresh_token=cookie.refresh_token)

    # The body token's successor still rotates: it was not caught by a family-wide
    # revoke (the superseded revoke is a single-token operation).
    again = await refresh(refresh_token=rotated.refresh_token)
    assert again.refresh_token != rotated.refresh_token


async def test_restore_yields_access_token_and_leaves_family_intact(
    engine: AsyncEngine,
) -> None:
    # The non-rotating bootstrap. Restore validates the persisted refresh token and
    # mints an access token WITHOUT rotating it, so repeated restores never touch the
    # family and the cookie stays valid. The subsequent in-session /refresh still
    # rotates and reuse-detection still applies there.
    user = await _seed_user(engine)
    factory = create_session_factory(engine)

    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    pair = (await log_in_seeded(login, engine, user, _PASSWORD)).pair

    restore = RestoreSession(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=SystemClock()
    )
    # Restore twice against the same live token: both succeed (idempotent, no
    # torn-rotation race) and the access token resolves back to the same user.
    first = await restore(refresh_token=pair.refresh_token)
    second = await restore(refresh_token=pair.refresh_token)
    assert _tokens().verify_access_token(first.access_token).user_id == user.id
    assert _tokens().verify_access_token(second.access_token).user_id == user.id

    # The refresh token was never rotated by restore, so the original still
    # rotates normally on the in-session refresh path — the family is intact.
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=SystemClock(),
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    rotated = await refresh(refresh_token=pair.refresh_token)
    assert rotated.refresh_token != pair.refresh_token


async def test_restore_with_revoked_token_does_not_revoke_family(
    engine: AsyncEngine,
) -> None:
    # A rotated predecessor re-presented to restore is rejected with the plain
    # invalid-token error and triggers NO family revoke — restore has no rotation to
    # disambiguate, so it never walks the theft path. The rotated successor stays
    # usable.
    user = await _seed_user(engine)
    factory = create_session_factory(engine)

    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    pair = (await log_in_seeded(login, engine, user, _PASSWORD)).pair

    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=SystemClock(),
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    rotated = await refresh(refresh_token=pair.refresh_token)

    restore = RestoreSession(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=SystemClock()
    )
    # The original token is now rotation-revoked; restore rejects it...
    with pytest.raises(InvalidRefreshTokenError):
        await restore(refresh_token=pair.refresh_token)

    # ...but did NOT revoke the family: the rotated successor still restores fine.
    assert (
        _tokens()
        .verify_access_token(
            (await restore(refresh_token=rotated.refresh_token)).access_token
        )
        .user_id
        == user.id
    )


async def test_revoke_others_keeps_a_listed_session_its_refresh_replaced(
    engine: AsyncEngine,
) -> None:
    # A refresh replaces the row the session had when it was listed. The listed id names
    # the session itself, so keeping it keeps the session, and the caller's next refresh
    # still works.
    user = await _seed_user(engine)
    factory = create_session_factory(engine)
    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    this_device = (await log_in_seeded(login, engine, user, _PASSWORD)).pair
    other_device = (await log_in_seeded(login, engine, user, _PASSWORD)).pair
    listed = await ListSessions(uow=SqlAlchemyUnitOfWork(factory), clock=SystemClock())(
        user_id=user.id
    )
    (this_id,) = [
        session.chain_id
        for session in listed
        if session.token_hash == _tokens().hash_refresh_token(this_device.refresh_token)
    ]
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=SystemClock(),
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    rotated = await refresh(refresh_token=this_device.refresh_token)

    await RevokeOtherSessions(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=SystemClock()
    )(user_id=user.id, current_refresh_token=None, keep_session_id=this_id)

    again = await refresh(refresh_token=rotated.refresh_token)
    assert again.refresh_token != rotated.refresh_token
    with pytest.raises(InvalidRefreshTokenError):
        await refresh(refresh_token=other_device.refresh_token)


async def _two_devices(
    engine: AsyncEngine, user: User, clock: FakeClock
) -> tuple[str, str, RefreshSession]:
    """The refresh tokens of two sign-ins, and a refresh on ``clock``."""

    factory = create_session_factory(engine)
    secrets = [_tokens().issue_refresh_token() for _ in range(2)]
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for issued in secrets:
            await uow.refresh_tokens.add(
                RefreshToken(
                    id=RefreshTokenId.new(),
                    user_id=user.id,
                    chain_id=RotationChainId.new(),
                    token_hash=issued.token_hash,
                    issued_at=clock.now(),
                    expires_at=clock.now() + _REFRESH_TTL,
                )
            )
        await uow.commit()
    refresh = RefreshSession(
        uow=SqlAlchemyUnitOfWork(factory),
        tokens=_tokens(),
        clock=clock,
        refresh_ttl=_REFRESH_TTL,
        reuse_grace=_REUSE_GRACE,
    )
    return secrets[0].secret, secrets[1].secret, refresh


async def _assert_ended_without_a_theft_response(
    refresh: RefreshSession, secret: str
) -> None:
    with pytest.raises(InvalidRefreshTokenError) as exc_info:
        await refresh(refresh_token=secret)
    # The route audits ``auth:refresh_reuse`` for this subclass alone.
    assert not isinstance(exc_info.value, RefreshTokenReuseError)


async def test_a_password_changes_session_outlives_the_old_devices_refreshes(
    engine: AsyncEngine,
) -> None:
    user = await _seed_user(engine)
    clock = FakeClock(dt.datetime.now(tz=dt.timezone.utc))
    laptop, phone, refresh = await _two_devices(engine, user, clock)

    changed = await ChangePassword(
        uow=SqlAlchemyUnitOfWork(create_session_factory(engine)),
        hasher=Argon2PasswordHasher(),
        clock=clock,
        policy=PasswordPolicy(
            min_length=12,
            max_length=128,
            max_bytes=None,
            require_complexity=True,
            complexity_classes=3,
            check_common_list=True,
            forbid_user_info=True,
            forbid_simple_patterns=True,
            common_passwords=frozenset(),
        ),
        tokens=_tokens(),
        refresh_ttl=_REFRESH_TTL,
    )(user_id=user.id, current_password=_PASSWORD, new_password="Np4@xZ#Lq9wR")

    for ended in (phone, laptop):
        await _assert_ended_without_a_theft_response(refresh, ended)
    await refresh(refresh_token=changed.refresh_token)


@pytest.mark.parametrize("named_by", ["token", "session_id"])
async def test_the_session_kept_by_revoke_others_outlives_the_other_devices_refresh(
    engine: AsyncEngine, named_by: str
) -> None:
    user = await _seed_user(engine)
    clock = FakeClock(dt.datetime.now(tz=dt.timezone.utc))
    laptop, phone, refresh = await _two_devices(engine, user, clock)
    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        kept = await uow.refresh_tokens.get_by_token_hash(
            _tokens().hash_refresh_token(laptop)
        )
    assert kept is not None

    await RevokeOtherSessions(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=clock
    )(
        user_id=user.id,
        current_refresh_token=laptop if named_by == "token" else None,
        keep_session_id=kept.chain_id if named_by == "session_id" else None,
    )

    await _assert_ended_without_a_theft_response(refresh, phone)
    rotated = await refresh(refresh_token=laptop)
    # Only a rotated token reused past the grace window is theft.
    clock.set(clock.now() + _REUSE_GRACE + dt.timedelta(seconds=1))
    with pytest.raises(RefreshTokenReuseError):
        await refresh(refresh_token=laptop)
    await _assert_ended_without_a_theft_response(refresh, rotated.refresh_token)


@pytest.mark.parametrize("named_by", ["token", "session_id"])
@pytest.mark.parametrize("past_grace", [True, False])
async def test_a_thief_cannot_hide_a_reuse_by_revoking_the_other_sessions(
    engine: AsyncEngine, named_by: str, past_grace: bool
) -> None:
    # The thief copies the victim's token, refreshes first and keeps that session.
    user = await _seed_user(engine)
    clock = FakeClock(dt.datetime.now(tz=dt.timezone.utc))
    victims, _, refresh = await _two_devices(engine, user, clock)
    thiefs = (await refresh(refresh_token=victims)).refresh_token
    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        stored = await uow.refresh_tokens.get_by_token_hash(
            _tokens().hash_refresh_token(thiefs)
        )
    assert stored is not None

    await RevokeOtherSessions(
        uow=SqlAlchemyUnitOfWork(factory), tokens=_tokens(), clock=clock
    )(
        user_id=user.id,
        current_refresh_token=thiefs if named_by == "token" else None,
        keep_session_id=stored.chain_id if named_by == "session_id" else None,
    )

    if past_grace:
        clock.set(clock.now() + _REUSE_GRACE + dt.timedelta(seconds=1))
    with pytest.raises(RefreshTokenReuseError):
        await refresh(refresh_token=victims)
    await _assert_ended_without_a_theft_response(refresh, thiefs)


async def test_a_locked_out_login_is_not_reported_as_the_argon2_flake(
    engine: AsyncEngine,
) -> None:
    # A lockout raises the same InvalidCredentialsError as an intermittent argon2
    # refusal. Its report must say it is a lockout, so a real lockout regression is not
    # filed as that flake.
    user = await _seed_user(engine)
    factory = create_session_factory(engine)
    login = Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=make_brute_force_config(username_threshold=1),
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=_DUMMY_HASH,
        tokens=_tokens(),
        clock=SystemClock(),
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(), sleeper=RecordingSleeper()
        ),
        refresh_ttl=_REFRESH_TTL,
    )
    with pytest.raises(InvalidCredentialsError):
        await login(username="alice", password="wrong")

    with pytest.raises(AssertionError) as failure:
        await log_in_seeded(login, engine, user, _PASSWORD)

    assert str(failure.value).startswith(
        "Login refused by a lockout or throttle (retry_after="
    )
    # argon2 never saw this login, so the report skips its probes.
    assert "skipped: a lockout or throttle refused this login" in str(failure.value)


async def test_brute_force_lockout_then_backoff_growth(engine: AsyncEngine) -> None:
    """End-to-end on Postgres: lockout after N failures, then exponential growth.

    Drives the real LoginAttemptStore + UnitOfWork with a controllable clock so
    the lockout window can be advanced deterministically (no real sleeping). It
    is the scripted evidence for the FR-AUTH-4 algorithm against the DB.
    """

    user = await _seed_user(engine)
    factory = create_session_factory(engine)
    clock = FakeClock(dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc))
    store = SqlAlchemyLoginAttemptStore(factory)
    # threshold 3, base lockout 60s so the test can step past it cheaply.
    config = make_brute_force_config(
        username_threshold=3,
        lockout_base=dt.timedelta(seconds=60),
    )

    def _login() -> Login:
        return Login(
            uow=SqlAlchemyUnitOfWork(factory),
            attempts=store,
            brute_force=config,
            hasher=Argon2PasswordHasher(),
            dummy_password_hash=_DUMMY_HASH,
            tokens=_tokens(),
            clock=clock,
            failure_delay=FixedLoginFailureDelay(
                delay=dt.timedelta(), sleeper=RecordingSleeper()
            ),
            refresh_ttl=_REFRESH_TTL,
        )

    # 3 wrong passwords trip the per-username threshold and lock the account.
    for _ in range(3):
        with pytest.raises(InvalidCredentialsError):
            await _login()(username="alice", password="wrong", ip="198.51.100.5")

    first = await store.get_lockout("alice")
    assert first is not None
    assert first.lockout_count == 1
    locked_at = clock.now()
    assert first.locked_until == locked_at + dt.timedelta(seconds=60)

    # Even the correct password is rejected while the lockout is active.
    with pytest.raises(InvalidCredentialsError):
        await _login()(username="alice", password=_PASSWORD, ip="198.51.100.5")

    # Step past the first lockout; the next batch of failures re-locks with a
    # doubled (back-off) duration.
    clock.set(first.locked_until + dt.timedelta(seconds=1))
    for _ in range(3):
        with pytest.raises(InvalidCredentialsError):
            await _login()(username="alice", password="wrong", ip="198.51.100.5")

    second = await store.get_lockout("alice")
    assert second is not None
    assert second.lockout_count == 2
    # base * 2**1 = 120s.
    assert second.locked_until == clock.now() + dt.timedelta(seconds=120)

    # A successful login after the lockout elapses clears the back-off state.
    clock.set(second.locked_until + dt.timedelta(seconds=1))
    await log_in_seeded(_login(), engine, user, _PASSWORD, ip="198.51.100.5")
    assert await store.get_lockout("alice") is None


class _SlowVerifyHasher(StubHasher):
    """A stand-in for the KDF: each verify takes a while, as argon2's does."""

    async def verify(self, plaintext: str, password_hash: str) -> bool:
        await asyncio.sleep(0.2)
        return await super().verify(plaintext, password_hash)


async def test_concurrent_wrong_passwords_verify_at_most_the_threshold(
    engine: AsyncEngine,
) -> None:
    # A burst of wrong passwords from one IP, all sent before the first is verified. The
    # per-username threshold bounds how many reach the verify; the rest are refused as
    # locked out, with the lockout's Retry-After.
    factory = create_session_factory(engine)
    user = make_user()
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.users.add(user)
        await uow.commit()
    hasher = _SlowVerifyHasher()
    dummy_hash = DummyPasswordHash(hasher, "dummy")
    config = make_brute_force_config()
    clock = FakeClock(dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc))

    async def attempt(guess: str) -> int | None:
        login = Login(
            uow=SqlAlchemyUnitOfWork(factory),
            attempts=SqlAlchemyLoginAttemptStore(factory),
            brute_force=config,
            hasher=hasher,
            dummy_password_hash=dummy_hash,
            tokens=_tokens(),
            clock=clock,
            failure_delay=FixedLoginFailureDelay(
                delay=dt.timedelta(), sleeper=RecordingSleeper()
            ),
            refresh_ttl=_REFRESH_TTL,
        )
        with pytest.raises(InvalidCredentialsError) as refusal:
            await login(username="alice", password=guess, ip="203.0.113.7")
        return refusal.value.retry_after

    burst = config.username_threshold + 7
    assert burst < config.ip_threshold
    answers = await asyncio.gather(*(attempt(f"wrong-{i}") for i in range(burst)))

    verified = [h for _, h in hasher.verified if h == user.password_hash]
    assert len(verified) == config.username_threshold
    lockout = int(config.lockout_base.total_seconds())
    assert sorted(answers, key=lambda a: a or 0) == [None] * len(verified) + [
        lockout
    ] * (burst - len(verified))


async def test_a_lockout_holds_for_every_spelling_the_lookup_finds(
    engine: AsyncEngine,
) -> None:
    # The lookup folds "admİn" (U+0130) onto the account "admin", so the per-username
    # counter and lockout must fold it the same way.
    factory = create_session_factory(engine)
    user = make_user(username="admin", email="admin@example.com")
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.users.add(user)
        await uow.commit()
    hasher = StubHasher()
    config = make_brute_force_config()
    clock = FakeClock(dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc))

    def _login() -> Login:
        return Login(
            uow=SqlAlchemyUnitOfWork(factory),
            attempts=SqlAlchemyLoginAttemptStore(factory),
            brute_force=config,
            hasher=hasher,
            dummy_password_hash=DummyPasswordHash(hasher, "dummy"),
            tokens=_tokens(),
            clock=clock,
            failure_delay=FixedLoginFailureDelay(
                delay=dt.timedelta(), sleeper=RecordingSleeper()
            ),
            refresh_ttl=_REFRESH_TTL,
        )

    for _ in range(config.username_threshold):
        with pytest.raises(InvalidCredentialsError):
            await _login()(username="admin", password="wrong", ip="198.51.100.5")

    with pytest.raises(InvalidCredentialsError) as refusal:
        await _login()(username="admİn", password=_PASSWORD, ip="198.51.100.5")

    assert refusal.value.retry_after == int(config.lockout_base.total_seconds())
    async with factory() as session:
        attempts = (await session.scalars(select(LoginAttemptModel.username))).all()
        lockouts = (await session.scalars(select(AccountLockoutModel.username))).all()
    assert set(attempts) == {"admin"}
    assert lockouts == ["admin"]
