"""Integration tests for RegisterUser uniqueness against real PostgreSQL.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service); skipped
otherwise so the unit suite stays fast and hermetic (TESTING.md Section 5). These tests
exercise the DB unique constraints and their translation to domain errors on the race
path, the bootstrap admin grant and the per-IP registration cap under concurrent
registrations, and a login against the stored hash.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import os
from collections.abc import AsyncIterator
from pathlib import Path

import argon2
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.core.adapters.database import (
    create_engine,
    create_session_factory,
)
from mc_server_dashboard_api.identity.adapters.clock import SystemClock
from mc_server_dashboard_api.identity.adapters.login_attempt_store import (
    SqlAlchemyLoginAttemptStore,
)
from mc_server_dashboard_api.identity.adapters.login_failure_delay import (
    FixedLoginFailureDelay,
)
from mc_server_dashboard_api.identity.adapters.password_hasher import (
    Argon2PasswordHasher,
)
from mc_server_dashboard_api.identity.adapters.sleeper import AsyncioSleeper
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.application.admin_create_user import (
    AdminCreateUser,
)
from mc_server_dashboard_api.identity.application.login import DummyPasswordHash, Login
from mc_server_dashboard_api.identity.application.register_user import RegisterUser
from mc_server_dashboard_api.identity.domain.brute_force import BruteForceConfig
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.errors import (
    EmailAlreadyExistsError,
    InvalidCredentialsError,
    RegistrationThrottledError,
    UsernameAlreadyExistsError,
)
from mc_server_dashboard_api.identity.domain.password_policy import PasswordPolicy
from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    UserId,
    Username,
)
from tests.argon2_diagnostics import log_in_seeded
from tests.identity.fakes import StubHasher

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")
_VALID_PASSWORD = "Wm7!qz#Lp2vT"

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


def _policy() -> PasswordPolicy:
    return PasswordPolicy(
        min_length=12,
        max_length=128,
        max_bytes=None,
        require_complexity=True,
        complexity_classes=3,
        check_common_list=False,
        forbid_user_info=True,
        forbid_simple_patterns=True,
        common_passwords=frozenset(),
    )


_ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def _alembic_config() -> Config:
    # migrations/env.py reads MCD_API_DATABASE__URL; the conftest fixture points
    # it at the test database, so the migrations build the real schema there.
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_ALEMBIC_INI.parent / "migrations"))
    return cfg


@pytest_asyncio.fixture
async def engine(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    # Build the production schema via the migrations (not metadata.create_all),
    # so constraint names and DDL match what the app runs against. The alembic
    # env runs its own asyncio.run, so drive it in a worker thread to avoid
    # nesting it inside the test's running event loop.
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    config = _alembic_config()
    await asyncio.to_thread(command.downgrade, config, "base")
    await asyncio.to_thread(command.upgrade, config, "head")
    eng = create_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await asyncio.to_thread(command.downgrade, config, "base")


def _register(engine: AsyncEngine) -> RegisterUser:
    return RegisterUser(
        uow=SqlAlchemyUnitOfWork(create_session_factory(engine)),
        hasher=Argon2PasswordHasher(),
        clock=SystemClock(),
        policy=_policy(),
    )


def _admin_create(engine: AsyncEngine) -> AdminCreateUser:
    return AdminCreateUser(
        uow=SqlAlchemyUnitOfWork(create_session_factory(engine)),
        hasher=Argon2PasswordHasher(),
        clock=SystemClock(),
        policy=_policy(),
    )


def _login(engine: AsyncEngine) -> Login:
    clock = SystemClock()
    factory = create_session_factory(engine)
    brute_force = BruteForceConfig(
        enabled=False,
        username_threshold=5,
        username_window=dt.timedelta(minutes=15),
        ip_threshold=20,
        ip_window=dt.timedelta(minutes=15),
        lockout_base=dt.timedelta(minutes=1),
        lockout_max=dt.timedelta(minutes=15),
        delay=dt.timedelta(0),
    )
    return Login(
        uow=SqlAlchemyUnitOfWork(factory),
        attempts=SqlAlchemyLoginAttemptStore(factory),
        brute_force=brute_force,
        hasher=Argon2PasswordHasher(),
        dummy_password_hash=DummyPasswordHash(Argon2PasswordHasher(), "dummy"),
        tokens=JwtTokenService(
            signing_key="test-signing-key",
            algorithm="HS256",
            access_ttl=dt.timedelta(minutes=15),
            download_grant_ttl=dt.timedelta(seconds=30),
            download_cookie_ttl=dt.timedelta(seconds=900),
            clock=clock,
        ),
        clock=clock,
        failure_delay=FixedLoginFailureDelay(
            delay=dt.timedelta(0), sleeper=AsyncioSleeper()
        ),
        refresh_ttl=dt.timedelta(days=30),
    )


async def test_registers_and_persists(engine: AsyncEngine) -> None:
    user = await _register(engine)(
        username="alice", email="alice@example.com", password=_VALID_PASSWORD
    )
    assert user.password_hash != _VALID_PASSWORD


async def test_first_user_becomes_platform_admin_then_subsequent_does_not(
    engine: AsyncEngine,
) -> None:
    # On a fresh database the first registered user is the bootstrap platform admin;
    # every later registration defaults to a non-admin account.
    register = _register(engine)
    first = await register(
        username="alice", email="alice@example.com", password=_VALID_PASSWORD
    )
    second = await register(
        username="bob", email="bob@example.com", password=_VALID_PASSWORD
    )
    assert first.is_platform_admin is True
    assert second.is_platform_admin is False


async def test_concurrent_first_registrations_produce_exactly_one_admin(
    engine: AsyncEngine,
) -> None:
    # Two simultaneous first registrations against the fresh DB must serialize on the
    # bootstrap advisory lock so EXACTLY ONE wins the auto-grant. Without the lock both
    # would read a user count of 0 and both self-grant platform admin.
    async def make(username: str) -> User:
        # A fresh RegisterUser == a fresh UnitOfWork/session/transaction per racer,
        # matching how two concurrent requests run (each gets its own session from
        # the pool). Sharing one session would serialize them at the asyncio level
        # and never exercise the DB lock.
        return await _register(engine)(
            username=username,
            email=f"{username}@example.com",
            password=_VALID_PASSWORD,
        )

    first, second = await asyncio.gather(make("alice"), make("bob"))

    admins = [u for u in (first, second) if u.is_platform_admin]
    assert len(admins) == 1

    factory = create_session_factory(engine)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        assert await uow.users.count_active_platform_admins() == 1
        assert await uow.users.count_all() == 2


async def test_concurrent_registrations_from_one_ip_stop_at_the_cap(
    engine: AsyncEngine,
) -> None:
    # Registrations from one IP that all arrive before any is recorded. The per-IP cap
    # bounds how many go through; the rest are throttled.
    factory = create_session_factory(engine)
    registration = RegistrationConfig(
        open=True,
        ip_limit_enabled=True,
        ip_threshold=3,
        ip_window=dt.timedelta(hours=1),
    )

    async def register(username: str) -> bool:
        try:
            await RegisterUser(
                uow=SqlAlchemyUnitOfWork(factory),
                hasher=StubHasher(),
                clock=SystemClock(),
                policy=_policy(),
                attempts=SqlAlchemyLoginAttemptStore(factory),
                registration=registration,
            )(
                username=username,
                email=f"{username}@example.com",
                password=_VALID_PASSWORD,
                ip="203.0.113.7",
            )
        except RegistrationThrottledError:
            return False
        return True

    outcomes = await asyncio.gather(*(register(f"friend{i}") for i in range(8)))

    assert outcomes.count(True) == registration.ip_threshold


async def test_admin_created_account_can_log_in(engine: AsyncEngine) -> None:
    # The whole point of the admin creation surface: an account it provisions is a real
    # account the holder can authenticate with.
    created = await _admin_create(engine)(
        username="bob", email="bob@example.com", password=_VALID_PASSWORD
    )
    result = await log_in_seeded(_login(engine), engine, created, _VALID_PASSWORD)
    assert result.user_id == created.id.value
    assert result.pair.access_token


async def test_a_refused_login_reports_the_hash_read_back_from_the_database(
    engine: AsyncEngine,
) -> None:
    # The report an intermittent correct-password refusal fails with probes the stored
    # hash read back from the database, and says whether it still equals the one the
    # test produced. The test's copy differs here, so only the read-back can put the
    # stored one in the report; a wrong password stands in for the refusal.
    created = await _admin_create(engine)(
        username="bob", email="bob@example.com", password=_VALID_PASSWORD
    )
    produced = dataclasses.replace(
        created, password_hash=argon2.PasswordHasher().hash(_VALID_PASSWORD)
    )

    with pytest.raises(AssertionError) as failure:
        await log_in_seeded(_login(engine), engine, produced, "Np4@xZ#Lq9wR")

    assert isinstance(failure.value.__cause__, InvalidCredentialsError)
    assert str(failure.value).startswith(
        "Login refused the correct password of a seeded user."
    )
    assert f"value: {created.password_hash!r}" in str(failure.value)
    assert "equals the hash the test produced: False" in str(failure.value)


async def test_a_refused_login_whose_hash_cannot_be_read_back_still_reports(
    engine: AsyncEngine,
) -> None:
    # A user missing from the database fails the read-back; the report says so
    # and probes the hash the test produced instead of masking the refusal.
    created = await _admin_create(engine)(
        username="bob", email="bob@example.com", password=_VALID_PASSWORD
    )
    stranger = dataclasses.replace(created, username=Username("carol"))

    with pytest.raises(AssertionError) as failure:
        await log_in_seeded(_login(engine), engine, stranger, _VALID_PASSWORD)

    assert isinstance(failure.value.__cause__, InvalidCredentialsError)
    assert "Reading the stored hash back failed (LookupError(" in str(failure.value)
    assert f"value: {created.password_hash!r}" in str(failure.value)
    assert "equals the hash the test produced: not available" in str(failure.value)


async def test_duplicate_username_case_insensitive_raises(engine: AsyncEngine) -> None:
    register = _register(engine)
    await register(
        username="alice", email="alice@example.com", password=_VALID_PASSWORD
    )
    with pytest.raises(UsernameAlreadyExistsError):
        await register(
            username="ALICE", email="other@example.com", password=_VALID_PASSWORD
        )


async def test_duplicate_email_raises(engine: AsyncEngine) -> None:
    register = _register(engine)
    await register(
        username="alice", email="alice@example.com", password=_VALID_PASSWORD
    )
    with pytest.raises(EmailAlreadyExistsError):
        await register(
            username="bob", email="alice@example.com", password=_VALID_PASSWORD
        )


async def test_unit_of_work_translates_username_constraint_violation(
    engine: AsyncEngine,
) -> None:
    # Insert directly through the unit of work, skipping the use case's pre-check,
    # so the DB unique constraint (not the pre-check) is what trips — the race
    # path. The constraint violation must surface as the domain error.
    factory = create_session_factory(engine)
    now = dt.datetime.now(tz=dt.timezone.utc)

    def _user(username: str, email: str) -> User:
        return User(
            id=UserId.new(),
            username=Username(username),
            email=EmailAddress(email),
            password_hash="x",
            created_at=now,
            updated_at=now,
        )

    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.users.add(_user("alice", "alice@example.com"))
        await uow.commit()

    with pytest.raises(UsernameAlreadyExistsError):
        async with SqlAlchemyUnitOfWork(factory) as uow:
            await uow.users.add(_user("ALICE", "different@example.com"))
            await uow.commit()
