"""Reusable contracts for the identity persistence Ports."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace

import pytest

from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_FAMILY,
    REVOKED_LOGOUT,
    REVOKED_ROTATED,
    REVOKED_USER,
    RefreshToken,
    User,
)
from mc_server_dashboard_api.identity.domain.errors import (
    EmailAlreadyExistsError,
    UsernameAlreadyExistsError,
)
from mc_server_dashboard_api.identity.domain.repositories import (
    RefreshTokenRepository,
    UserRepository,
)
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RefreshTokenId,
    RotationChainId,
    UserId,
    Username,
)
from tests.contracts.repository import RepositoryHarness

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.UTC)


@dataclass(frozen=True)
class RefreshTokenRepositoryHarness(RepositoryHarness[RefreshTokenRepository]):
    user_id: UserId
    other_user_id: UserId


def _user(username: str = "alice", email: str = "alice@example.com") -> User:
    return User(
        id=UserId.new(),
        username=Username(username),
        email=EmailAddress(email),
        password_hash="hash",
        created_at=_NOW,
        updated_at=_NOW,
    )


def _token(
    harness: RefreshTokenRepositoryHarness,
    token_hash: str = "hash-1",
    *,
    user_id: UserId | None = None,
    chain_id: RotationChainId | None = None,
) -> RefreshToken:
    return RefreshToken(
        id=RefreshTokenId.new(),
        user_id=user_id or harness.user_id,
        chain_id=chain_id or RotationChainId.new(),
        token_hash=token_hash,
        issued_at=_NOW,
        expires_at=_NOW + dt.timedelta(days=30),
    )


class UserRepositoryContract:
    """Observable contract promised by :class:`UserRepository`."""

    async def test_add_detaches_the_persisted_values(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(user)
            user.username = Username("rewritten-before-commit")
            user.active = False
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            loaded = await transaction.repository.get_by_id(user.id)

        assert loaded is not None
        assert loaded.username == Username("alice")
        assert loaded.active is True

    async def test_readers_return_detached_entities_and_none_for_missing_rows(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user(username="Alice")
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(user)
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            by_id = await transaction.repository.get_by_id(user.id)
            by_username = await transaction.repository.get_by_username(
                Username("alice")
            )
            by_email = await transaction.repository.get_by_email(user.email)
            listed = await transaction.repository.list_page(limit=10, offset=0)
            assert by_id is not None
            assert by_username is not None
            assert by_email is not None
            assert [row.id for row in listed] == [user.id]
            for handed_out in (by_id, by_username, by_email, listed[0]):
                handed_out.email = EmailAddress("rewritten@example.com")
                handed_out.active = False
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            reloaded = await transaction.repository.get_by_id(user.id)
            missing_id = await transaction.repository.get_by_id(UserId.new())
            missing_username = await transaction.repository.get_by_username(
                Username("missing")
            )
            missing_email = await transaction.repository.get_by_email(
                EmailAddress("missing@example.com")
            )

        assert reloaded is not None
        assert reloaded.email == EmailAddress("alice@example.com")
        assert reloaded.active is True
        assert missing_id is None
        assert missing_username is None
        assert missing_email is None

    async def test_update_profile_writes_only_the_supplied_profile_fields(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(user)
            await transaction.repository.set_active(
                user.id, active=False, updated_at=_NOW
            )
            await transaction.commit()

        later = _NOW + dt.timedelta(hours=1)
        async with user_repository_harness.open() as transaction:
            renamed = await transaction.repository.update_profile(
                user.id,
                username=Username("alice-renamed"),
                email=None,
                updated_at=later,
            )
            assert renamed is not None
            renamed.active = True
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            loaded = await transaction.repository.get_by_id(user.id)
            emailed = await transaction.repository.update_profile(
                user.id,
                username=None,
                email=EmailAddress("renamed@example.com"),
                updated_at=later,
            )
            await transaction.commit()

        # The returned user is the row as written, detached like any reader's.
        assert renamed.username == Username("alice-renamed")
        assert loaded is not None
        assert loaded.username == Username("alice-renamed")
        assert loaded.email == EmailAddress("alice@example.com")
        assert loaded.password_hash == "hash"
        assert loaded.active is False
        assert loaded.is_platform_admin is False
        assert loaded.updated_at == later
        assert loaded.created_at == _NOW
        assert emailed is not None
        assert emailed.username == Username("alice-renamed")
        assert emailed.email == EmailAddress("renamed@example.com")
        assert emailed.active is False

    async def test_update_profile_of_missing_row_returns_none(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        async with user_repository_harness.open() as transaction:
            updated = await transaction.repository.update_profile(
                user.id, username=user.username, email=user.email, updated_at=_NOW
            )
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            assert await transaction.repository.get_by_id(user.id) is None
        assert updated is None

    async def test_change_password_hash_writes_only_over_the_expected_hash(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        later = _NOW + dt.timedelta(hours=1)
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(user)
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            stale = await transaction.repository.change_password_hash(
                user.id, expected_hash="other", new_hash="stale", updated_at=later
            )
            missing = await transaction.repository.change_password_hash(
                UserId.new(), expected_hash="hash", new_hash="stale", updated_at=later
            )
            await transaction.commit()
        async with user_repository_harness.open() as transaction:
            untouched = await transaction.repository.get_by_id(user.id)

        async with user_repository_harness.open() as transaction:
            changed = await transaction.repository.change_password_hash(
                user.id, expected_hash="hash", new_hash="rotated", updated_at=later
            )
            await transaction.commit()
        async with user_repository_harness.open() as transaction:
            loaded = await transaction.repository.get_by_id(user.id)

        assert stale is False
        assert missing is False
        assert untouched is not None
        assert untouched.password_hash == "hash"
        assert untouched.updated_at == _NOW
        assert changed is True
        assert loaded is not None
        assert loaded.password_hash == "rotated"
        assert loaded.updated_at == later
        assert loaded.username == Username("alice")

    async def test_flag_writers_set_only_their_own_flag(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        later = _NOW + dt.timedelta(hours=1)
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(user)
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            deactivate_matched = await transaction.repository.set_active(
                user.id, active=False, updated_at=later
            )
            await transaction.commit()
        async with user_repository_harness.open() as transaction:
            deactivated = await transaction.repository.get_by_id(user.id)

        async with user_repository_harness.open() as transaction:
            grant_matched = await transaction.repository.set_platform_admin(
                user.id, is_platform_admin=True, updated_at=later
            )
            await transaction.commit()
        async with user_repository_harness.open() as transaction:
            granted = await transaction.repository.get_by_id(user.id)

        assert (deactivate_matched, grant_matched) == (True, True)
        assert deactivated is not None
        assert deactivated.active is False
        assert deactivated.is_platform_admin is False
        assert deactivated.updated_at == later
        assert granted is not None
        assert granted.is_platform_admin is True
        assert granted.active is False
        assert granted.username == Username("alice")
        assert granted.password_hash == "hash"

    async def test_flag_writers_of_missing_row_are_a_no_op(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        user = _user()
        async with user_repository_harness.open() as transaction:
            deactivated = await transaction.repository.set_active(
                user.id, active=False, updated_at=_NOW
            )
            granted = await transaction.repository.set_platform_admin(
                user.id, is_platform_admin=True, updated_at=_NOW
            )
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            assert await transaction.repository.get_by_id(user.id) is None
        assert (deactivated, granted) == (False, False)

    async def test_lock_with_active_admins_returns_target_and_active_admin_count(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        async with user_repository_harness.open() as transaction:
            empty = await transaction.repository.lock_with_active_admins(UserId.new())

        admin = replace(_user("admin", "admin@example.com"), is_platform_admin=True)
        other_admin = replace(
            _user("other-admin", "other-admin@example.com"), is_platform_admin=True
        )
        inactive_admin = replace(
            _user("inactive-admin", "inactive-admin@example.com"),
            is_platform_admin=True,
            active=False,
        )
        member = _user("member", "member@example.com")
        inactive_member = replace(
            _user("inactive-member", "inactive-member@example.com"), active=False
        )
        users = (admin, other_admin, inactive_admin, member, inactive_member)
        async with user_repository_harness.open() as transaction:
            for user in users:
                await transaction.repository.add(user)
            await transaction.commit()

        async with user_repository_harness.open() as transaction:
            locked = [
                await transaction.repository.lock_with_active_admins(user.id)
                for user in users
            ]
            missing = await transaction.repository.lock_with_active_admins(UserId.new())

        # The count is the active admins only; an inactive admin target is
        # returned but never counted.
        assert empty == (None, 0)
        assert locked == [(user, 2) for user in users]
        assert missing == (None, 2)

    async def test_username_and_email_are_unique_for_add_and_update_profile(
        self, user_repository_harness: RepositoryHarness[UserRepository]
    ) -> None:
        alice = _user(username="Alice", email="alice@example.com")
        bob = _user(username="bob", email="bob@example.com")
        async with user_repository_harness.open() as transaction:
            await transaction.repository.add(alice)
            await transaction.repository.add(bob)
            await transaction.commit()

        with pytest.raises(UsernameAlreadyExistsError):
            async with user_repository_harness.open() as transaction:
                await transaction.repository.add(
                    _user(username="ALICE", email="other@example.com")
                )
                await transaction.commit()

        with pytest.raises(EmailAlreadyExistsError):
            async with user_repository_harness.open() as transaction:
                await transaction.repository.add(
                    _user(username="other", email="ALICE@EXAMPLE.COM")
                )
                await transaction.commit()

        with pytest.raises(UsernameAlreadyExistsError):
            async with user_repository_harness.open() as transaction:
                await transaction.repository.update_profile(
                    bob.id, username=Username("alice"), email=None, updated_at=_NOW
                )
                await transaction.commit()

        with pytest.raises(EmailAlreadyExistsError):
            async with user_repository_harness.open() as transaction:
                await transaction.repository.update_profile(
                    bob.id,
                    username=None,
                    email=EmailAddress("alice@example.com"),
                    updated_at=_NOW,
                )
                await transaction.commit()


class RefreshTokenRepositoryContract:
    """Observable contract promised by :class:`RefreshTokenRepository`."""

    async def test_add_detaches_the_persisted_values(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        token = _token(refresh_token_repository_harness)
        expected_expiry = token.expires_at
        async with refresh_token_repository_harness.open() as transaction:
            await transaction.repository.add(token)
            token.expires_at = _NOW
            token.revoked_at = _NOW
            await transaction.commit()

        async with refresh_token_repository_harness.open() as transaction:
            loaded = await transaction.repository.get_by_token_hash("hash-1")

        assert loaded is not None
        assert loaded.expires_at == expected_expiry
        assert loaded.revoked_at is None

    async def test_add_persists_a_revoked_tokens_revocation(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        token = replace(
            _token(refresh_token_repository_harness),
            revoked_at=_NOW,
            revoked_reason=REVOKED_LOGOUT,
        )
        async with refresh_token_repository_harness.open() as transaction:
            await transaction.repository.add(token)
            await transaction.commit()

        async with refresh_token_repository_harness.open() as transaction:
            loaded = await transaction.repository.get_by_token_hash("hash-1")

        assert loaded == token

    async def test_readers_return_detached_entities_and_scope_active_sessions(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        target = _token(refresh_token_repository_harness)
        other = _token(
            refresh_token_repository_harness,
            "hash-2",
            user_id=refresh_token_repository_harness.other_user_id,
        )
        async with refresh_token_repository_harness.open() as transaction:
            await transaction.repository.add(target)
            await transaction.repository.add(other)
            await transaction.commit()

        async with refresh_token_repository_harness.open() as transaction:
            by_hash = await transaction.repository.get_by_token_hash(target.token_hash)
            listed = await transaction.repository.list_active_for_user(
                target.user_id, now=_NOW
            )
            assert by_hash is not None
            assert [row.id for row in listed] == [target.id]
            by_hash.revoked_at = _NOW
            listed[0].expires_at = _NOW
            await transaction.commit()

        async with refresh_token_repository_harness.open() as transaction:
            reloaded = await transaction.repository.get_by_token_hash(target.token_hash)
            relisted = await transaction.repository.list_active_for_user(
                target.user_id, now=_NOW
            )
            missing = await transaction.repository.get_by_token_hash("missing")

        assert reloaded is not None
        assert reloaded.revoked_at is None
        assert [row.id for row in relisted] == [target.id]
        assert relisted[0].expires_at == _NOW + dt.timedelta(days=30)
        assert missing is None

    async def test_lock_sessions_by_token_hashes_reads_the_known_tokens(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        harness = refresh_token_repository_harness
        token = _token(harness)
        other = _token(harness, "hash-2", user_id=harness.other_user_id)
        async with harness.open() as transaction:
            await transaction.repository.add(token)
            await transaction.repository.add(other)
            await transaction.commit()

        async with harness.open() as transaction:
            locked = await transaction.repository.lock_sessions_by_token_hashes(
                ["hash-2", "missing", "hash-1"]
            )
            none = await transaction.repository.lock_sessions_by_token_hashes(
                ["missing"]
            )

        assert locked == {"hash-1": token, "hash-2": other}
        assert none == {}

    async def test_revoke_chain_ends_only_the_live_and_rotated_tokens_of_the_chain(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        harness = refresh_token_repository_harness
        chain = RotationChainId.new()
        earlier = _NOW - dt.timedelta(minutes=5)
        async with harness.open() as transaction:
            for token_hash in ("live", "rotated", "dead"):
                await transaction.repository.add(
                    _token(harness, token_hash, chain_id=chain)
                )
            await transaction.repository.add(_token(harness, "other-session"))
            await transaction.commit()
        async with harness.open() as transaction:
            await transaction.repository.revoke(
                "rotated", revoked_at=earlier, reason=REVOKED_ROTATED
            )
            await transaction.repository.revoke(
                "dead", revoked_at=earlier, reason=REVOKED_FAMILY
            )
            await transaction.commit()

        async with harness.open() as transaction:
            ended = await transaction.repository.revoke_chain(
                chain, revoked_at=_NOW, reason=REVOKED_LOGOUT
            )
            again = await transaction.repository.revoke_chain(
                chain, revoked_at=_NOW, reason=REVOKED_LOGOUT
            )
            await transaction.commit()
        assert (ended, again) == (True, False)

        async with harness.open() as transaction:
            states = {
                token_hash: await transaction.repository.get_by_token_hash(token_hash)
                for token_hash in ("live", "rotated", "dead", "other-session")
            }
        revocations = {
            token_hash: (token.revoked_at, token.revoked_reason)
            for token_hash, token in states.items()
            if token is not None
        }
        assert revocations == {
            "live": (_NOW, REVOKED_LOGOUT),
            "rotated": (earlier, REVOKED_LOGOUT),
            "dead": (earlier, REVOKED_FAMILY),
            "other-session": (None, None),
        }

    @pytest.mark.parametrize("successor", ["revoked", "expired"])
    async def test_revoke_chain_ends_no_session_of_a_rotated_token_alone(
        self,
        refresh_token_repository_harness: RefreshTokenRepositoryHarness,
        successor: str,
    ) -> None:
        # The session ended with its successor, and the rotated token kept its cause:
        # re-stamping it ends nothing.
        harness = refresh_token_repository_harness
        chain = RotationChainId.new()
        earlier = _NOW - dt.timedelta(minutes=5)
        latest = _token(harness, "successor", chain_id=chain)
        if successor == "expired":
            latest = replace(latest, expires_at=_NOW)
        async with harness.open() as transaction:
            await transaction.repository.add(_token(harness, "rotated", chain_id=chain))
            await transaction.repository.add(latest)
            await transaction.repository.revoke(
                "rotated", revoked_at=earlier, reason=REVOKED_ROTATED
            )
            if successor == "revoked":
                await transaction.repository.revoke(
                    "successor", revoked_at=earlier, reason=REVOKED_USER
                )
            await transaction.commit()

        async with harness.open() as transaction:
            ended = await transaction.repository.revoke_chain(
                chain, revoked_at=_NOW, reason=REVOKED_LOGOUT
            )
            await transaction.commit()

        assert ended is False
        async with harness.open() as transaction:
            rotated = await transaction.repository.get_by_token_hash("rotated")
        assert rotated is not None
        assert rotated.revoked_reason == REVOKED_LOGOUT

    async def test_revoke_by_id_ends_the_whole_session_of_a_replaced_token(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        # The session id is the chain's: a rotation since the listing replaced its
        # token, and the session lives on in the successor, which must end with it.
        # Another user's session is a miss and keeps its tokens. One whose tokens have
        # all expired is a miss too, and its tokens are revoked for a refresh with an
        # earlier clock to find.
        harness = refresh_token_repository_harness
        chain = RotationChainId.new()
        earlier = _NOW - dt.timedelta(minutes=5)
        replaced = _token(harness, "replaced", chain_id=chain)
        successor = _token(harness, "successor", chain_id=chain)
        strangers = _token(harness, "strangers", user_id=harness.other_user_id)
        lapsed = replace(_token(harness, "lapsed"), expires_at=_NOW)
        async with harness.open() as transaction:
            for token in (
                replaced,
                successor,
                strangers,
                lapsed,
                _token(harness, "other"),
            ):
                await transaction.repository.add(token)
            await transaction.commit()
        async with harness.open() as transaction:
            await transaction.repository.revoke(
                "replaced", revoked_at=earlier, reason=REVOKED_ROTATED
            )
            await transaction.commit()

        async with harness.open() as transaction:
            ended = await transaction.repository.revoke_by_id(
                chain, harness.user_id, revoked_at=_NOW, reason=REVOKED_USER
            )
            foreign = await transaction.repository.revoke_by_id(
                strangers.chain_id,
                harness.user_id,
                revoked_at=_NOW,
                reason=REVOKED_USER,
            )
            expired = await transaction.repository.revoke_by_id(
                lapsed.chain_id, harness.user_id, revoked_at=_NOW, reason=REVOKED_USER
            )
            await transaction.commit()
        async with harness.open() as transaction:
            again = await transaction.repository.revoke_by_id(
                chain, harness.user_id, revoked_at=_NOW, reason=REVOKED_USER
            )
            states = {
                token_hash: await transaction.repository.get_by_token_hash(token_hash)
                for token_hash in (
                    "replaced",
                    "successor",
                    "strangers",
                    "lapsed",
                    "other",
                )
            }

        assert (ended, foreign, expired, again) == (True, False, False, False)
        revocations = {
            token_hash: (token.revoked_at, token.revoked_reason)
            for token_hash, token in states.items()
            if token is not None
        }
        assert revocations == {
            "replaced": (earlier, REVOKED_USER),
            "successor": (_NOW, REVOKED_USER),
            "strangers": (None, None),
            "lapsed": (_NOW, REVOKED_USER),
            "other": (None, None),
        }

    async def test_delete_expired_deletes_up_to_limit_tokens_past_their_expiry(
        self, refresh_token_repository_harness: RefreshTokenRepositoryHarness
    ) -> None:
        # Revoked or not, any user's token at or past its expiry goes. A live
        # one stays, a rotated predecessor still in its grace window included.
        harness = refresh_token_repository_harness
        expired = [
            replace(_token(harness, "at-expiry"), expires_at=_NOW),
            replace(
                _token(harness, "rotated"),
                expires_at=_NOW - dt.timedelta(days=1),
                revoked_at=_NOW - dt.timedelta(days=2),
                revoked_reason=REVOKED_ROTATED,
            ),
            replace(
                _token(harness, "strangers", user_id=harness.other_user_id),
                expires_at=_NOW - dt.timedelta(seconds=1),
            ),
        ]
        live = [
            _token(harness, "live"),
            replace(
                _token(harness, "graced"),
                revoked_at=_NOW - dt.timedelta(seconds=5),
                revoked_reason=REVOKED_ROTATED,
            ),
        ]
        async with harness.open() as transaction:
            for token in (*expired, *live):
                await transaction.repository.add(token)
            await transaction.commit()

        async with harness.open() as transaction:
            first = await transaction.repository.delete_expired(now=_NOW, limit=2)
            second = await transaction.repository.delete_expired(now=_NOW, limit=2)
            await transaction.commit()
        async with harness.open() as transaction:
            left = [
                token.token_hash
                for token in (*expired, *live)
                if await transaction.repository.get_by_token_hash(token.token_hash)
            ]

        assert (first, second) == (2, 1)
        assert left == ["live", "graced"]
