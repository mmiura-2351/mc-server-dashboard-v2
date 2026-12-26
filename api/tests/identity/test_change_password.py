"""Unit tests for the ChangePassword use case."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest

from mc_server_dashboard_api.identity.application.change_password import ChangePassword
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_PASSWORD_CHANGE,
    RefreshToken,
)
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    PasswordPolicyError,
    PasswordVerificationUnavailableError,
)
from mc_server_dashboard_api.identity.domain.password_policy import PasswordPolicy
from mc_server_dashboard_api.identity.domain.value_objects import (
    RefreshTokenId,
    RotationChainId,
    UserId,
)
from tests.identity.fakes import (
    FakeClock,
    FakeTokenService,
    FakeUnitOfWork,
    FakeUserRepository,
    StubHasher,
    make_user,
)

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
_CURRENT = "Wm7!qz#Lp2vT"
_NEW = "Np4@xZ#Lq9wR"


def _policy() -> PasswordPolicy:
    return PasswordPolicy(
        min_length=12,
        max_length=128,
        max_bytes=None,
        require_complexity=True,
        complexity_classes=3,
        check_common_list=True,
        forbid_user_info=True,
        forbid_simple_patterns=True,
        common_passwords=frozenset({"password"}),
    )


def _use_case(uow: FakeUnitOfWork) -> ChangePassword:
    return ChangePassword(
        uow=uow,
        hasher=StubHasher(),
        clock=FakeClock(_NOW),
        policy=_policy(),
        tokens=FakeTokenService(),
        refresh_ttl=dt.timedelta(days=14),
    )


def _active_token(user_id: object, *, suffix: str) -> RefreshToken:
    return RefreshToken(
        id=RefreshTokenId.new(),
        user_id=user_id,  # type: ignore[arg-type]
        chain_id=RotationChainId.new(),
        token_hash=f"hash::{suffix}",
        issued_at=_NOW,
        expires_at=_NOW + dt.timedelta(days=14),
    )


async def test_change_password_rehashes_and_commits() -> None:
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)

    await _use_case(uow)(user_id=user.id, current_password=_CURRENT, new_password=_NEW)

    stored = uow.users.by_id[user.id]
    assert stored.password_hash == f"hashed::{_NEW}"
    assert uow.commits == 1


async def test_change_password_wrong_current_raises_invalid_credentials() -> None:
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)

    with pytest.raises(InvalidCredentialsError):
        await _use_case(uow)(
            user_id=user.id, current_password="not-the-password", new_password=_NEW
        )
    # The stored hash is untouched and nothing committed.
    assert uow.users.by_id[user.id].password_hash == f"hashed::{_CURRENT}"
    assert uow.commits == 0


async def test_change_password_weak_new_password_raises_policy_error() -> None:
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)

    with pytest.raises(PasswordPolicyError) as exc:
        await _use_case(uow)(
            user_id=user.id, current_password=_CURRENT, new_password="short"
        )
    assert exc.value.reason == "too_short"
    assert uow.commits == 0


async def test_change_password_ends_every_session_and_starts_a_new_one() -> None:
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    uow.refresh_tokens.seed(_active_token(user.id, suffix="a"))
    uow.refresh_tokens.seed(_active_token(user.id, suffix="b"))

    pair = await _use_case(uow)(
        user_id=user.id, current_password=_CURRENT, new_password=_NEW
    )

    by_hash = uow.refresh_tokens.by_hash
    new = by_hash.pop(f"hash::{pair.refresh_token}")
    assert new.is_active(now=_NOW)
    assert {token.revoked_reason for token in by_hash.values()} == {
        REVOKED_PASSWORD_CHANGE
    }


async def test_change_password_starts_no_session_for_a_user_just_deactivated() -> None:
    user = make_user(password=_CURRENT, now=_NOW)
    user.active = False
    uow = FakeUnitOfWork()
    uow.users.seed(user)

    with pytest.raises(InvalidCredentialsError):
        await _use_case(uow)(
            user_id=user.id, current_password=_CURRENT, new_password=_NEW
        )

    assert uow.refresh_tokens.by_hash == {}
    assert uow.commits == 0


class _PasswordChangedDuringHash(StubHasher):
    """Replaces the stored hash while the new password is hashed.

    Hashing runs after the current-password verify and before the write, so the
    replacement stands in for a password change that committed in between.
    """

    def __init__(self, users: FakeUserRepository, user_id: UserId) -> None:
        super().__init__()
        self._users = users
        self._user_id = user_id

    async def hash(self, plaintext: str) -> str:
        stored = self._users.by_id[self._user_id]
        self._users.by_id[self._user_id] = replace(stored, password_hash="concurrent")
        return await super().hash(plaintext)


async def test_change_password_refuses_when_the_hash_changed_after_the_verify() -> None:
    # The verify depends on the hash read before the write: if another
    # change replaced it meanwhile, the caller's current password is stale and
    # the newer password must survive.
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    use_case = ChangePassword(
        uow=uow,
        hasher=_PasswordChangedDuringHash(uow.users, user.id),
        clock=FakeClock(_NOW),
        policy=_policy(),
        tokens=FakeTokenService(),
        refresh_ttl=dt.timedelta(days=14),
    )

    with pytest.raises(InvalidCredentialsError):
        await use_case(user_id=user.id, current_password=_CURRENT, new_password=_NEW)

    assert uow.users.by_id[user.id].password_hash == "concurrent"
    assert uow.commits == 0


class _HashingFails(StubHasher):
    """Verifies as usual, then fails to hash the new password."""

    async def hash(self, plaintext: str) -> str:
        raise PasswordVerificationUnavailableError


async def test_change_password_hasher_failure_changes_nothing() -> None:
    # The new password could not be hashed (the hasher itself failed): the error
    # reaches the route for its 503, and neither the password nor the sessions
    # change.
    user = make_user(password=_CURRENT, now=_NOW)
    uow = FakeUnitOfWork()
    uow.users.seed(user)
    uow.refresh_tokens.seed(_active_token(user.id, suffix="a"))
    use_case = ChangePassword(
        uow=uow,
        hasher=_HashingFails(),
        clock=FakeClock(_NOW),
        policy=_policy(),
        tokens=FakeTokenService(),
        refresh_ttl=dt.timedelta(days=14),
    )

    with pytest.raises(PasswordVerificationUnavailableError):
        await use_case(user_id=user.id, current_password=_CURRENT, new_password=_NEW)

    assert uow.users.by_id[user.id].password_hash == f"hashed::{_CURRENT}"
    assert all(
        token.revoked_at is None for token in uow.refresh_tokens.by_hash.values()
    )
    assert uow.commits == 0
