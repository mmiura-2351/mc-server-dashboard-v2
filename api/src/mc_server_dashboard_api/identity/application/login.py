"""Login use case: verify credentials, enforce brute-force protection, issue a
token pair (FR-AUTH-2, FR-AUTH-4).

Looks up the user by username, verifies the password against the stored hash via
the :class:`PasswordHasher`, and on success issues an access + refresh pair,
persisting the refresh row atomically.

Around that it enforces the SECURITY.md Section 2 brute-force algorithm through
the :class:`LoginAttemptStore`: every attempt is recorded, except one whose
password the hasher could not check at all (its
:class:`PasswordVerificationUnavailableError` propagates for a 503, issue #3749;
it leaves no record and no lockout of its own, though it counted while it was
being checked, see below); an account already
locked, an IP over its sliding-window threshold, an unknown user, a wrong
password, and a deactivated account are *all* rejected as a single
:class:`InvalidCredentialsError` after
awaiting the artificial :class:`LoginFailureDelay`, so none can be told apart by
status or timing (enumeration defence). Crossing the per-username threshold locks
the account for an exponentially backed-off duration; a successful login clears
the lockout, resets the back-off, and prunes stale attempt rows.

**Recorded before the check (issue #4534).** The pre-verification checks, the
attempt's record and the lock decision run as one serialized step per IP and per
username, before the password is checked. The attempt counts as a failure from
then on, so concurrent attempts cannot all pass a threshold, and the attempt
that reaches the per-username threshold locks the account before its own
password is checked. Its outcome then settles the record: a success turns it
into a success and clears the lockout, as before. A password the hasher could
not check withdraws the record, and the lockout it set, if that still stands;
a lockout another attempt set on its count stays. Any other error or a cancel
after the record keeps the record as a failure, and any lockout it set.
SECURITY.md Section 2 lists what this costs concurrent logins.

Two enumeration-defence details: brute-force state keys on
:meth:`LoginAttemptStore.username_key`, the name folded as the account lookup
folds it, so failures spread across spellings that reach one account aggregate
and lock together (issue #4759), and the key is the same whether or not the
account exists; and the unknown-user path still runs
:meth:`PasswordHasher.verify` against a :class:`DummyPasswordHash` so it costs the
same as the wrong-password path and cannot be told apart by timing.

The per-failure reason is recorded on the ``login_attempt`` row for forensics
only; it is never surfaced to the caller.

**Session lock.** The credentials are checked outside any transaction, so the
slow hash verification holds no lock and no pooled connection (#3861); the
session is then stored in a second transaction under the user's session lock,
and only if the user re-read under that lock still has the verified hash and is
still active -- a compare-and-set (issue #3254).
A password change, deactivation or deletion takes the same lock before it
revokes the user's sessions, so it either committed first, and the re-check
refuses the login, or waits for the login and revokes or deletes its new session
too. The re-read is a plain ``SELECT`` taken after the session lock: it waits for
no row lock, so a password change or deactivation holding the user row (the lock
order's first step, see :class:`RefreshTokenRepository`) while it waits for the
session lock cannot deadlock with the login holding the session lock.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import uuid
from dataclasses import dataclass
from typing import NoReturn

from mc_server_dashboard_api.identity.application.issue_tokens import issue_token_pair
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.brute_force import (
    BruteForceConfig,
    backoff_cap_count,
    backoff_duration,
    is_locked,
    prune_horizon,
)
from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    PasswordVerificationUnavailableError,
)
from mc_server_dashboard_api.identity.domain.login_attempt_store import (
    Lockout,
    LoginAttemptStore,
)
from mc_server_dashboard_api.identity.domain.login_failure_delay import (
    LoginFailureDelay,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    RotationChainId,
    Username,
)

# Failure reasons recorded on the ``login_attempt`` row (forensics only; never
# surfaced — the caller always sees one uniform error).
REASON_LOCKED = "locked"
REASON_IP_THROTTLED = "ip_throttled"
REASON_UNKNOWN_USER = "unknown_user"
REASON_WRONG_PASSWORD = "wrong_password"
REASON_DEACTIVATED = "deactivated"
# An attempt recorded before its password is checked. Its outcome replaces it; a
# login that never finishes leaves it, counted as a failure.
REASON_PENDING = "pending"


@dataclass(frozen=True)
class LoginResult:
    """A successful login: the issued token pair plus the authenticated user id.

    The ``user_id`` lets the route attribute the ``auth:login`` SUCCESS audit row
    to the actor (FR-AUD-1) without re-querying. A login *failure* never surfaces
    a user id (enumeration defence, SECURITY.md Section 2), so it is carried only
    on the success result, not threaded through the error path.
    """

    pair: TokenPair
    user_id: uuid.UUID


class DummyPasswordHash:
    """The hash a login for an unknown username verifies against (timing defence).

    The first login builds it by hashing a throwaway plaintext through the
    configured :class:`PasswordHasher`: off the event loop, and with a hasher
    failure raised as :class:`PasswordVerificationUnavailableError` (a 503).
    Every later login reuses it. A failed build is not kept, so the next login
    tries again (#3832). One instance serves every login of a process that runs
    one event loop, as under uvicorn: its lock binds to the loop of its first
    contended use, and makes concurrent first logins share one build.
    """

    def __init__(self, hasher: PasswordHasher, plaintext: str) -> None:
        self._hasher = hasher
        self._plaintext = plaintext
        self._hash: str | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> str:
        if self._hash is None:
            async with self._lock:
                if self._hash is None:
                    self._hash = await self._hasher.hash(self._plaintext)
        return self._hash


@dataclass(frozen=True)
class _Attempt:
    """A login attempt recorded before its password is checked.

    ``lock`` is the lockout that recording it set, with the lockout that one
    replaced, or ``None`` when it set none.
    """

    id: int
    username: str
    lock: tuple[Lockout, Lockout | None] | None


@dataclass(frozen=True)
class Login:
    """Authenticate a username/password and mint a session token pair."""

    uow: UnitOfWork
    attempts: LoginAttemptStore
    brute_force: BruteForceConfig
    hasher: PasswordHasher
    dummy_password_hash: DummyPasswordHash
    tokens: TokenService
    clock: Clock
    failure_delay: LoginFailureDelay
    refresh_ttl: dt.timedelta
    # Registration per-IP rows (issue #362) share the ``login_attempt`` table; the
    # on-success prune folds the registration window into its horizon so it does
    # not evict still-counted registration rows. Optional/default-None so the
    # historic construction keeps working.
    registration: RegistrationConfig | None = None

    async def __call__(
        self, *, username: str, password: str, ip: str | None = None
    ) -> LoginResult:
        name = Username(username)
        now = self.clock.now()

        attempt = (
            await self._record(await self.attempts.username_key(name), ip, now=now)
            if self.brute_force.enabled
            else None
        )

        try:
            # Fetched before the user lookup, for a known user too: a failure to
            # build it must answer the same whether or not the username exists.
            dummy_hash = await self.dummy_password_hash.get()
            async with self.uow:
                user = await self.uow.users.get_by_username(name)
            # Verified once the read has ended: the KDF is slow and memory-hard,
            # and no pooled connection may wait on it (#3861).
            if user is None:
                # Verify against the dummy hash so the unknown-user path costs
                # the same as a wrong password (timing-enumeration defence).
                await self.hasher.verify(password, dummy_hash)
                verified = False
            else:
                verified = await self.hasher.verify(password, user.password_hash)
        except PasswordVerificationUnavailableError:
            if attempt is not None:
                await self._withdraw(attempt)
            raise
        if user is None:
            await self._fail(attempt, REASON_UNKNOWN_USER)
        if not verified:
            await self._fail(attempt, REASON_WRONG_PASSWORD)
        # A deactivated account fails *after* the password verify so it costs the
        # same as a wrong password and shares the uniform error: the response and
        # timing must not distinguish "deactivated" from "wrong password"
        # (enumeration posture, issue #278).
        if not user.active:
            await self._fail(attempt, REASON_DEACTIVATED)

        async with self.uow:
            await self.uow.refresh_tokens.lock_sessions(user.id)
            refusal = _refusal(user, await self.uow.users.get_by_id(user.id))
            if refusal is None:
                pair = await issue_token_pair(
                    uow=self.uow,
                    tokens=self.tokens,
                    user_id=user.id,
                    chain_id=RotationChainId.new(),
                    now=now,
                    refresh_ttl=self.refresh_ttl,
                )
                await self.uow.commit()
        if refusal is not None:
            # Failed outside the transaction, so the failure delay does not hold
            # the session lock.
            await self._fail(attempt, refusal)

        if attempt is not None:
            await self.attempts.settle_attempt(
                attempt.id, success=True, failure_reason=None
            )
            await self.attempts.clear_lockout(attempt.username)
            await self._prune(now=now)
        return LoginResult(pair=pair, user_id=user.id.value)

    async def _record(
        self, username: str, ip: str | None, *, now: dt.datetime
    ) -> _Attempt:
        """Record the attempt before its password is checked, or refuse it.

        One serialized step per IP and per username (issue #4534): the
        pre-verification checks, the record, and the lock decision that counts
        the record as a failure. A refused attempt is recorded with its reason
        and answered here, after the failure delay, with its Retry-After.
        """

        async with self.attempts.serialized(username=username, ip=ip) as attempts:
            blocked = await self._blocked_reason(attempts, username, ip, now=now)
            attempt_id = await attempts.record_attempt(
                username=username,
                ip=ip,
                success=False,
                failure_reason=REASON_PENDING if blocked is None else blocked[0],
                at=now,
            )
            lock = await self._maybe_lock(attempts, username, now=now)
        if blocked is not None:
            await self.failure_delay.apply()
            raise InvalidCredentialsError(retry_after=blocked[1])
        return _Attempt(id=attempt_id, username=username, lock=lock)

    async def _blocked_reason(
        self,
        attempts: LoginAttemptStore,
        username: str,
        ip: str | None,
        *,
        now: dt.datetime,
    ) -> tuple[str, int] | None:
        """Reason + Retry-After seconds to reject before verifying, or ``None``.

        Checks the IP threshold *first* so an attacker from a single IP is
        blocked before they can probe further usernames (issue #637).
        """

        if ip is not None:
            ip_failures = await attempts.count_ip_failures(
                ip, since=now - self.brute_force.ip_window
            )
            if ip_failures >= self.brute_force.ip_threshold:
                retry_after = int(self.brute_force.ip_window.total_seconds())
                return REASON_IP_THROTTLED, retry_after
        lockout = await attempts.get_lockout(username)
        if lockout is not None and is_locked(lockout.locked_until, now=now):
            assert lockout.locked_until is not None  # narrowed by is_locked
            remaining = (lockout.locked_until - now).total_seconds()
            retry_after = max(1, math.ceil(remaining))
            return REASON_LOCKED, retry_after
        return None

    async def _fail(self, attempt: _Attempt | None, reason: str) -> NoReturn:
        """Settle the attempt as a failure, delay, raise.

        The same exit for every failure after the password check (unknown user,
        wrong password, deactivated, refused under the session lock) so none is
        distinguishable by status or timing; the ``reason`` is persisted on the
        attempt row for forensics, never returned. The lock decision was made
        when the attempt was recorded, counting it as a failure already.
        """

        if attempt is not None:
            await self.attempts.settle_attempt(
                attempt.id, success=False, failure_reason=reason
            )
        await self.failure_delay.apply()
        raise InvalidCredentialsError

    async def _withdraw(self, attempt: _Attempt) -> None:
        """Undo an attempt whose password could not be checked (issue #3749).

        Deletes its record and, when the lockout that recording it set still
        stands, puts back the lockout that one replaced: an attempt that was
        never checked locks no account (issue #4534). A success may have cleared
        that lockout since, and then it stays cleared.
        """

        async with self.attempts.serialized(
            username=attempt.username, ip=None
        ) as attempts:
            await attempts.withdraw_attempt(attempt.id)
            if attempt.lock is None:
                return
            written, replaced = attempt.lock
            if await attempts.get_lockout(attempt.username) != written:
                return
            if replaced is None:
                await attempts.clear_lockout(attempt.username)
            else:
                assert replaced.locked_until is not None  # only lock() writes rows
                await attempts.lock(
                    attempt.username,
                    locked_until=replaced.locked_until,
                    lockout_count=replaced.lockout_count,
                )

    async def _maybe_lock(
        self, attempts: LoginAttemptStore, username: str, *, now: dt.datetime
    ) -> tuple[Lockout, Lockout | None] | None:
        """Lock the account once the per-username threshold is reached.

        Skips re-locking an account whose lockout is already active so the
        back-off escalates once per lockout *event*, not on every attempt that
        arrives while the account is locked (SECURITY.md Section 2 step 4).
        Returns the lockout it wrote with the one it replaced, or ``None``.
        """

        existing = await attempts.get_lockout(username)
        if existing is not None and is_locked(existing.locked_until, now=now):
            return None
        failures = await attempts.count_username_failures(
            username, since=now - self.brute_force.username_window
        )
        if failures < self.brute_force.username_threshold:
            return None
        prior = existing.lockout_count if existing is not None else 0
        duration = backoff_duration(
            prior,
            base=self.brute_force.lockout_base,
            maximum=self.brute_force.lockout_max,
        )
        # Saturate the persisted count at the back-off cap: past it the duration
        # is already pinned to ``lockout_max``, so a further increment only grows
        # attacker-drivable state that nothing reads (issue #2033). Clamping to
        # the same bound ``backoff_duration`` uses keeps the two from drifting.
        cap = backoff_cap_count(
            base=self.brute_force.lockout_base,
            maximum=self.brute_force.lockout_max,
        )
        locked_until = now + duration
        lockout_count = min(prior + 1, cap)
        await attempts.lock(
            username, locked_until=locked_until, lockout_count=lockout_count
        )
        return Lockout(locked_until=locked_until, lockout_count=lockout_count), existing

    async def _prune(self, *, now: dt.datetime) -> None:
        """Drop attempt rows older than the longest sliding window (Section 3)."""

        await self.attempts.prune_attempts(
            older_than=now - prune_horizon(self.brute_force, self.registration)
        )


def _refusal(checked: User, current: User | None) -> str | None:
    """Why the credentials checked as ``checked`` no longer hold, or ``None``.

    ``current`` is the user as re-read under the session lock: deleted, given
    another password hash, or deactivated since the check.
    """

    if current is None:
        return REASON_UNKNOWN_USER
    if current.password_hash != checked.password_hash:
        return REASON_WRONG_PASSWORD
    if not current.active:
        return REASON_DEACTIVATED
    return None
