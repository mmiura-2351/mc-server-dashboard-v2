"""In-memory fakes for the identity Ports used by the auth use-case tests.

Keeps the use cases under test against fakes (no database, no JWT lib), per
TESTING.md Section 4. The fake UnitOfWork shares its repositories across nested
``async with`` blocks and tracks commits so tests can assert atomicity.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace

from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from mc_server_dashboard_api.identity.domain.brute_force import BruteForceConfig
from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.community_ownership import (
    CommunityOwnership,
)
from mc_server_dashboard_api.identity.domain.entities import (
    REVOKED_FAMILY,
    REVOKED_ROTATED,
    RefreshToken,
    User,
)
from mc_server_dashboard_api.identity.domain.errors import (
    EmailAlreadyExistsError,
    UsernameAlreadyExistsError,
)
from mc_server_dashboard_api.identity.domain.login_attempt_store import (
    Lockout,
    LoginAttemptStore,
)
from mc_server_dashboard_api.identity.domain.login_failure_delay import (
    LoginFailureDelay,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.repositories import (
    RefreshTokenRepository,
    UserRepository,
)
from mc_server_dashboard_api.identity.domain.sleeper import Sleeper
from mc_server_dashboard_api.identity.domain.token_service import (
    IssuedDownloadGrant,
    IssuedRefreshToken,
    TokenService,
    VerifiedAccessToken,
)
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    RotationChainId,
    UserId,
    Username,
)


class FakeClock(Clock):
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def set(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now


class FakeUserRepository(UserRepository):
    def __init__(self) -> None:
        self.by_id: dict[UserId, User] = {}
        # Counts lock_with_active_admins calls so guard tests can assert the lock
        # is taken on every path that may reduce the active-admin set (#260).
        self.lock_calls = 0

    @staticmethod
    def _copy(user: User) -> User:
        # Detach the row from the caller's entity in both directions (issue
        # #2516, applying the rule #2505 set for the servers fakes): a writer's
        # INSERT/UPDATE has already serialized the values, and a reader's SELECT
        # materializes a fresh entity, so no in-memory edit may cross this
        # boundary either way. Aliasing is more forgiving than production, and
        # that is the direction that can absorb a mutant a persisted-state
        # assertion should have caught.
        #
        # Copy depth: a ``User`` carries no mutable field -- every one is a
        # scalar, a datetime, or a frozen value object -- so a new entity is the
        # full depth.
        return replace(user)

    def seed(self, user: User) -> None:
        self.by_id[user.id] = self._copy(user)

    async def add(self, user: User) -> None:
        if any(row.username == user.username for row in self.by_id.values()):
            raise UsernameAlreadyExistsError(user.username.value)
        if any(row.email == user.email for row in self.by_id.values()):
            raise EmailAlreadyExistsError(user.email.value)
        self.by_id[user.id] = self._copy(user)

    async def get_by_id(self, user_id: UserId) -> User | None:
        user = self.by_id.get(user_id)
        return None if user is None else self._copy(user)

    async def get_by_username(self, username: Username) -> User | None:
        for user in self.by_id.values():
            if user.username == username:
                return self._copy(user)
        return None

    async def get_by_email(self, email: EmailAddress) -> User | None:
        for user in self.by_id.values():
            if user.email == email:
                return self._copy(user)
        return None

    async def usernames_by_id(self, user_ids: list[UserId]) -> dict[UserId, Username]:
        wanted = set(user_ids)
        return {uid: user.username for uid, user in self.by_id.items() if uid in wanted}

    # The writers mirror the adapter's ``UPDATE user ... WHERE id = :id``: a
    # missing id matches no row, so nothing is written and no row appears (#2557),
    # and each writes only the columns its operation owns (#3214).

    async def update_profile(
        self,
        user_id: UserId,
        *,
        username: Username | None,
        email: EmailAddress | None,
        updated_at: dt.datetime,
    ) -> User | None:
        stored = self.by_id.get(user_id)
        if stored is None:
            return None
        if username is not None and any(
            row.id != user_id and row.username == username
            for row in self.by_id.values()
        ):
            raise UsernameAlreadyExistsError(username.value)
        if email is not None and any(
            row.id != user_id and row.email == email for row in self.by_id.values()
        ):
            raise EmailAlreadyExistsError(email.value)
        self.by_id[user_id] = replace(
            stored,
            username=stored.username if username is None else username,
            email=stored.email if email is None else email,
            updated_at=updated_at,
        )
        return self._copy(self.by_id[user_id])

    async def change_password_hash(
        self,
        user_id: UserId,
        *,
        expected_hash: str,
        new_hash: str,
        updated_at: dt.datetime,
    ) -> bool:
        stored = self.by_id.get(user_id)
        if stored is None or stored.password_hash != expected_hash:
            return False
        self.by_id[user_id] = replace(
            stored, password_hash=new_hash, updated_at=updated_at
        )
        return True

    async def set_active(
        self, user_id: UserId, *, active: bool, updated_at: dt.datetime
    ) -> bool:
        stored = self.by_id.get(user_id)
        if stored is None:
            return False
        self.by_id[user_id] = replace(stored, active=active, updated_at=updated_at)
        return True

    async def set_platform_admin(
        self, user_id: UserId, *, is_platform_admin: bool, updated_at: dt.datetime
    ) -> bool:
        stored = self.by_id.get(user_id)
        if stored is None:
            return False
        self.by_id[user_id] = replace(
            stored, is_platform_admin=is_platform_admin, updated_at=updated_at
        )
        return True

    async def delete(self, user_id: UserId) -> None:
        self.by_id.pop(user_id, None)

    async def list_page(self, *, limit: int, offset: int) -> list[User]:
        ordered = sorted(self.by_id.values(), key=lambda u: (u.created_at, u.id.value))
        return [self._copy(u) for u in ordered[offset : offset + limit]]

    async def count_all(self) -> int:
        return len(self.by_id)

    async def lock_for_bootstrap(self) -> int:
        # No real lock in-memory; return the live count so the first-user
        # bootstrap decision is exercised exactly as against the DB adapter (#909).
        return len(self.by_id)

    async def count_active_platform_admins(self) -> int:
        return sum(
            1 for user in self.by_id.values() if user.is_platform_admin and user.active
        )

    async def lock_with_active_admins(self, user_id: UserId) -> tuple[User | None, int]:
        # No real lock in-memory; record the call and return the live state so
        # guard logic is exercised exactly as against the DB adapter (#260).
        self.lock_calls += 1
        return await self.get_by_id(user_id), await self.count_active_platform_admins()


class FakeRefreshTokenRepository(RefreshTokenRepository):
    def __init__(self) -> None:
        self.by_hash: dict[str, RefreshToken] = {}

    @staticmethod
    def _copy(token: RefreshToken) -> RefreshToken:
        # Same rule as :meth:`FakeUserRepository._copy` (issue #2516); a
        # ``RefreshToken`` likewise carries no mutable field. The ``revoke*``
        # writers already rebuild the row through :func:`_with_revoked`.
        return replace(token)

    def seed(self, token: RefreshToken) -> None:
        self.by_hash[token.token_hash] = self._copy(token)

    async def add(self, token: RefreshToken) -> None:
        self.by_hash[token.token_hash] = self._copy(token)

    async def get_by_token_hash(self, token_hash: str) -> RefreshToken | None:
        token = self.by_hash.get(token_hash)
        return None if token is None else self._copy(token)

    async def lock_sessions_by_token_hashes(
        self, token_hashes: Sequence[str]
    ) -> dict[str, RefreshToken]:
        # Single-threaded in-memory state: there is no competitor to serialize
        # with, so the lock is the read.
        return {
            token_hash: self._copy(self.by_hash[token_hash])
            for token_hash in token_hashes
            if token_hash in self.by_hash
        }

    async def lock_sessions(self, user_id: UserId) -> None:
        # No competitor to serialize with in-memory (see above).
        return None

    async def revoke_chain(
        self, chain_id: RotationChainId, *, revoked_at: dt.datetime, reason: str
    ) -> None:
        self._revoke_chain(chain_id, revoked_at=revoked_at, reason=reason)

    def _revoke_chain(
        self,
        chain_id: RotationChainId,
        *,
        revoked_at: dt.datetime,
        reason: str,
        user_id: UserId | None = None,
    ) -> None:
        for token_hash, token in list(self.by_hash.items()):
            if token.chain_id != chain_id:
                continue
            if user_id is not None and token.user_id != user_id:
                continue
            if token.revoked_at is None:
                self.by_hash[token_hash] = _with_revoked(token, revoked_at, reason)
            elif token.revoked_reason == REVOKED_ROTATED:
                # COALESCE semantics: keep the rotation time, drop the grace.
                self.by_hash[token_hash] = _with_revoked(
                    token, token.revoked_at, reason
                )

    async def revoke(
        self, token_hash: str, *, revoked_at: dt.datetime, reason: str
    ) -> None:
        existing = self.by_hash.get(token_hash)
        if existing is not None:
            self.by_hash[token_hash] = _with_revoked(existing, revoked_at, reason)

    async def revoke_all_for_user(
        self, user_id: UserId, *, revoked_at: dt.datetime
    ) -> None:
        for token_hash, token in list(self.by_hash.items()):
            if token.user_id != user_id:
                continue
            if token.revoked_at is None:
                self.by_hash[token_hash] = _with_revoked(
                    token, revoked_at, REVOKED_FAMILY
                )
            elif token.revoked_reason == REVOKED_ROTATED:
                # Re-stamp rotated predecessors to 'family' so the grace
                # window no longer admits them (issue #1960). Preserve the
                # original revoked_at (COALESCE semantics).
                self.by_hash[token_hash] = _with_revoked(
                    token, token.revoked_at, REVOKED_FAMILY
                )

    async def list_active_for_user(
        self, user_id: UserId, *, now: dt.datetime
    ) -> list[RefreshToken]:
        active = [
            self._copy(token)
            for token in self.by_hash.values()
            if token.user_id == user_id and token.is_active(now=now)
        ]
        return sorted(active, key=lambda t: (t.issued_at, t.id.value), reverse=True)

    async def revoke_by_id(
        self,
        session_id: RotationChainId,
        user_id: UserId,
        *,
        revoked_at: dt.datetime,
        reason: str,
    ) -> bool:
        active = any(
            token.chain_id == session_id
            and token.user_id == user_id
            and token.is_active(now=revoked_at)
            for token in self.by_hash.values()
        )
        # As the SQL adapter: the caller's rows of the chain are revoked on a
        # miss too.
        self._revoke_chain(
            session_id, revoked_at=revoked_at, reason=reason, user_id=user_id
        )
        return active

    async def revoke_all_for_user_except(
        self,
        user_id: UserId,
        *,
        keep_token_hash: str | None,
        keep_session_id: RotationChainId | None = None,
        revoked_at: dt.datetime,
        reason: str,
    ) -> None:
        for token_hash, token in list(self.by_hash.items()):
            if token.user_id != user_id:
                continue
            if keep_token_hash is not None and token_hash == keep_token_hash:
                continue
            if token.chain_id == keep_session_id:
                continue
            if token.revoked_at is None:
                self.by_hash[token_hash] = _with_revoked(token, revoked_at, reason)
            elif token.revoked_reason == REVOKED_ROTATED:
                # Re-stamp rotated predecessors so the grace window no longer
                # admits them (issue #2172). Preserve the original revoked_at
                # (COALESCE semantics).
                self.by_hash[token_hash] = _with_revoked(
                    token, token.revoked_at, reason
                )

    async def delete_expired(self, *, now: dt.datetime, limit: int) -> int:
        # No competitor holds a row in-memory, so none is skipped.
        expired = [h for h, t in self.by_hash.items() if t.expires_at <= now][:limit]
        for token_hash in expired:
            del self.by_hash[token_hash]
        return len(expired)


def _with_revoked(
    token: RefreshToken, revoked_at: dt.datetime, reason: str
) -> RefreshToken:
    return RefreshToken(
        id=token.id,
        user_id=token.user_id,
        chain_id=token.chain_id,
        token_hash=token.token_hash,
        issued_at=token.issued_at,
        expires_at=token.expires_at,
        revoked_at=revoked_at,
        revoked_reason=reason,
    )


class FakeUnitOfWork(UnitOfWork):
    # Narrow the Port-declared attribute types to the concrete fakes so tests can
    # reach their inspection helpers (``seed`` / ``by_hash``) without casts.
    users: FakeUserRepository
    refresh_tokens: FakeRefreshTokenRepository
    ownership: FakeCommunityOwnership

    def __init__(
        self,
        users: FakeUserRepository | None = None,
        refresh_tokens: FakeRefreshTokenRepository | None = None,
        ownership: FakeCommunityOwnership | None = None,
    ) -> None:
        self.users = users or FakeUserRepository()
        self.refresh_tokens = refresh_tokens or FakeRefreshTokenRepository()
        self.ownership = ownership or FakeCommunityOwnership()
        self.commits = 0
        # How many ``async with`` blocks are open now, so a test can tell whether
        # slow work ran inside a transaction (#3861).
        self.open_blocks = 0

    async def __aenter__(self) -> "FakeUnitOfWork":
        self.open_blocks += 1
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.open_blocks -= 1
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


class StubHasher(PasswordHasher):
    """Treats a hash of the form ``hashed::<plaintext>`` as the stored hash.

    Records each ``verify`` call's ``(plaintext, password_hash)`` so tests can
    assert the unknown-user and wrong-password paths both run a verify, and
    against which hash (timing-enumeration defence).
    """

    def __init__(self) -> None:
        self.verified: list[tuple[str, str]] = []

    async def hash(self, plaintext: str) -> str:
        return f"hashed::{plaintext}"

    async def verify(self, plaintext: str, password_hash: str) -> bool:
        self.verified.append((plaintext, password_hash))
        return password_hash == f"hashed::{plaintext}"


# Fixed expiry for the fake's download grants — the deadline is the JWT adapter's
# concern, so the fake only has to report something stable.
_GRANT_EXPIRY = dt.datetime(2026, 6, 4, 12, 0, 30, tzinfo=dt.timezone.utc)


# Fixed expiry for the fake's access tokens: like the grant deadline, the real
# instant is the JWT adapter's concern (#1862).
FAKE_ACCESS_EXPIRY = dt.datetime(2026, 6, 4, 12, 15, tzinfo=dt.timezone.utc)


class FakeTokenService(TokenService):
    """Deterministic token service: access token == ``access::<uuid>``.

    Download grants are ``grant::<resource>::<uuid>`` and download cookies
    ``cookie::<resource>::<uuid>``, so neither verifies against another resource
    nor against the other kind.
    """

    def __init__(self) -> None:
        self._counter = 0

    def issue_access_token(self, user_id: UserId) -> str:
        return f"access::{user_id.value}"

    def verify_access_token(self, token: str) -> VerifiedAccessToken:
        import uuid

        from mc_server_dashboard_api.identity.domain.errors import (
            InvalidAccessTokenError,
        )

        prefix = "access::"
        if not token.startswith(prefix):
            raise InvalidAccessTokenError
        try:
            return VerifiedAccessToken(
                user_id=UserId(uuid.UUID(token[len(prefix) :])),
                expires_at=FAKE_ACCESS_EXPIRY,
            )
        except ValueError as exc:
            raise InvalidAccessTokenError from exc

    def issue_refresh_token(self) -> IssuedRefreshToken:
        self._counter += 1
        secret = f"refresh-secret-{self._counter}"
        return IssuedRefreshToken(
            secret=secret, token_hash=self.hash_refresh_token(secret)
        )

    def hash_refresh_token(self, secret: str) -> str:
        return f"hash::{secret}"

    def issue_download_grant(
        self, user_id: UserId, resource: str
    ) -> IssuedDownloadGrant:
        return IssuedDownloadGrant(
            token=f"grant::{resource}::{user_id.value}",
            expires_at=_GRANT_EXPIRY,
        )

    def verify_download_grant(self, token: str, resource: str) -> UserId:
        from mc_server_dashboard_api.identity.domain.errors import (
            InvalidDownloadGrantError,
        )

        return _verify_prefixed(
            token, f"grant::{resource}::", error=InvalidDownloadGrantError
        )

    def issue_download_cookie(self, user_id: UserId, resource: str) -> str:
        return f"cookie::{resource}::{user_id.value}"

    def verify_download_cookie(self, token: str, resource: str) -> UserId:
        from mc_server_dashboard_api.identity.domain.errors import (
            InvalidDownloadCookieError,
        )

        return _verify_prefixed(
            token, f"cookie::{resource}::", error=InvalidDownloadCookieError
        )


def _verify_prefixed(token: str, prefix: str, *, error: type[Exception]) -> UserId:
    import uuid

    if not token.startswith(prefix):
        raise error
    try:
        return UserId(uuid.UUID(token[len(prefix) :]))
    except ValueError as exc:
        raise error from exc


class RecordingFailureDelay(LoginFailureDelay):
    def __init__(self) -> None:
        self.calls = 0

    async def apply(self) -> None:
        self.calls += 1


class RecordingSleeper(Sleeper):
    """Records requested sleep durations instead of really sleeping (TESTING 4)."""

    def __init__(self) -> None:
        self.sleeps: list[dt.timedelta] = []

    async def sleep(self, duration: dt.timedelta) -> None:
        self.sleeps.append(duration)


# Marker the fake uses to isolate registration rows from login failure counts,
# mirroring the SqlAlchemy adapter's private discriminator (issue #362).
_REGISTRATION_REASON = "registration"


class FakeLoginAttemptStore(LoginAttemptStore):
    """In-memory :class:`LoginAttemptStore`: attempts by id + lockout map.

    A single event loop runs one call at a time, so :meth:`serialized` yields
    the store itself.
    """

    def __init__(self) -> None:
        # id -> (username, ip, success, failure_reason, created_at)
        self.rows: dict[int, tuple[str, str | None, bool, str | None, dt.datetime]] = {}
        self.lockouts: dict[str, Lockout] = {}
        self._next_id = 1

    @property
    def attempts(self) -> list[tuple[str, str | None, bool, str | None, dt.datetime]]:
        return list(self.rows.values())

    async def username_key(self, username: Username) -> str:
        # The fold the fake user repository's lookup compares by.
        return username.value.casefold()

    @asynccontextmanager
    async def serialized(
        self, *, username: str | None, ip: str | None
    ) -> AsyncIterator[LoginAttemptStore]:
        yield self

    async def record_attempt(
        self,
        *,
        username: str,
        ip: str | None,
        success: bool,
        failure_reason: str | None,
        at: dt.datetime,
    ) -> int:
        attempt_id = self._next_id
        self._next_id += 1
        self.rows[attempt_id] = (username, ip, success, failure_reason, at)
        return attempt_id

    async def settle_attempt(
        self, attempt_id: int, *, success: bool, failure_reason: str | None
    ) -> None:
        username, ip, _success, _reason, at = self.rows[attempt_id]
        self.rows[attempt_id] = (username, ip, success, failure_reason, at)

    async def withdraw_attempt(self, attempt_id: int) -> None:
        del self.rows[attempt_id]

    async def count_username_failures(
        self, username: str, *, since: dt.datetime
    ) -> int:
        return sum(
            1
            for (name, _ip, success, _reason, at) in self.attempts
            if name == username and not success and at >= since
        )

    async def count_ip_failures(self, ip: str, *, since: dt.datetime) -> int:
        return sum(
            1
            for (_name, attempt_ip, success, _reason, at) in self.attempts
            if attempt_ip == ip and not success and at >= since
        )

    async def record_registration(self, *, ip: str, at: dt.datetime) -> None:
        # Registration rows reuse the table with the "registration" marker so they
        # are isolated from the login failure counts (issue #362).
        await self.record_attempt(
            username="", ip=ip, success=True, failure_reason=_REGISTRATION_REASON, at=at
        )

    async def count_ip_registrations(self, ip: str, *, since: dt.datetime) -> int:
        return sum(
            1
            for (_name, attempt_ip, _success, reason, at) in self.attempts
            if attempt_ip == ip and reason == _REGISTRATION_REASON and at >= since
        )

    async def get_lockout(self, username: str) -> Lockout | None:
        return self.lockouts.get(username)

    async def lock(
        self, username: str, *, locked_until: dt.datetime, lockout_count: int
    ) -> None:
        self.lockouts[username] = Lockout(
            locked_until=locked_until, lockout_count=lockout_count
        )

    async def clear_lockout(self, username: str) -> None:
        self.lockouts.pop(username, None)

    async def prune_attempts(self, *, older_than: dt.datetime) -> None:
        self.rows = {
            attempt_id: row
            for attempt_id, row in self.rows.items()
            if row[4] >= older_than
        }


class FakeCommunityOwnership(CommunityOwnership):
    """In-memory :class:`CommunityOwnership`: a set of owner user ids."""

    def __init__(self, owners: set[UserId] | None = None) -> None:
        self.owners = owners or set()

    async def owns_any_community(self, user_id: UserId) -> bool:
        return user_id in self.owners


def make_brute_force_config(
    *,
    enabled: bool = True,
    username_threshold: int = 5,
    username_window: dt.timedelta = dt.timedelta(minutes=15),
    ip_threshold: int = 20,
    ip_window: dt.timedelta = dt.timedelta(minutes=5),
    lockout_base: dt.timedelta = dt.timedelta(minutes=15),
    lockout_max: dt.timedelta = dt.timedelta(days=1),
    delay: dt.timedelta = dt.timedelta(milliseconds=200),
) -> BruteForceConfig:
    return BruteForceConfig(
        enabled=enabled,
        username_threshold=username_threshold,
        username_window=username_window,
        ip_threshold=ip_threshold,
        ip_window=ip_window,
        lockout_base=lockout_base,
        lockout_max=lockout_max,
        delay=delay,
    )


def make_user(
    *,
    username: str = "alice",
    email: str = "alice@example.com",
    password: str = "Wm7!qz#Lp2vT",
    now: dt.datetime | None = None,
    is_platform_admin: bool = False,
    active: bool = True,
) -> User:
    moment = now or dt.datetime(2026, 6, 4, tzinfo=dt.timezone.utc)
    return User(
        id=UserId.new(),
        username=Username(username),
        email=EmailAddress(email),
        password_hash=f"hashed::{password}",
        created_at=moment,
        updated_at=moment,
        is_platform_admin=is_platform_admin,
        active=active,
    )


def make_authentication(
    user: User | None = None, *, expires_in: dt.timedelta = dt.timedelta(hours=1)
) -> Authentication:
    """A handshake's authentication whose token lapses ``expires_in`` from now.

    Relative to the wall clock because the events WebSocket ends its session at
    that instant (#1862); the default hour outlives any test.
    """

    return Authentication(
        user=user or make_user(),
        expires_at=dt.datetime.now(dt.timezone.utc) + expires_in,
    )
