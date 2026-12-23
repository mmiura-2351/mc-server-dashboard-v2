"""RegisterUser use case: create a new global user account (FR-AUTH-1).

The uniqueness pre-check only gives a friendly error: the database's unique
constraints are authoritative, and the unit of work translates a concurrent
duplicate to the same domain error on commit.

Open registration is unauthenticated, so it carries two operator abuse controls: a
master switch (``RegistrationConfig.open``) and a per-IP sliding-window cap counted
through the :class:`LoginAttemptStore` Port. Both are checked before a user row is
created; the per-IP path is skipped when no client IP is available, as the login
per-IP counter is (SECURITY.md Section 4).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.errors import (
    EmailAlreadyExistsError,
    RegistrationDisabledError,
    RegistrationThrottledError,
    UsernameAlreadyExistsError,
)
from mc_server_dashboard_api.identity.domain.login_attempt_store import (
    LoginAttemptStore,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.password_policy import PasswordPolicy
from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    UserId,
    Username,
)

# The default without registration controls: open, no per-IP cap.
_OPEN_UNLIMITED = RegistrationConfig(
    open=True,
    ip_limit_enabled=False,
    ip_threshold=0,
    ip_window=dt.timedelta(0),
)


@dataclass(frozen=True)
class RegisterUser:
    """Register a user, enforcing policy, uniqueness, and abuse controls."""

    uow: UnitOfWork
    hasher: PasswordHasher
    clock: Clock
    policy: PasswordPolicy
    attempts: LoginAttemptStore | None = None
    registration: RegistrationConfig = field(default=_OPEN_UNLIMITED)

    async def __call__(
        self, *, username: str, email: str, password: str, ip: str | None = None
    ) -> User:
        now = self.clock.now()
        # Closed registration refuses at once if any user already exists, before
        # validation and the password hash: a uniform 403 that leaks no validation
        # detail, records no per-IP attempt, and keeps an unauthenticated POST
        # from burning a hash on every call. It is race-safe: the last-active-admin
        # guards never let the user count return to zero. A count of zero falls
        # through to the authoritative locked check in persist_new_user.
        if not self.registration.open and await self._users_exist():
            raise RegistrationDisabledError
        # The first registration is allowed regardless of the open flag and becomes
        # the platform admin, so a fresh closed deployment can create its bootstrap
        # admin. persist_new_user decides that under its lock. The per-IP cap is an
        # open-registration control, so it is skipped when registration is closed.
        if self.registration.open:
            await self._enforce_ip_limit(ip, now=now)

        return await persist_new_user(
            uow=self.uow,
            hasher=self.hasher,
            policy=self.policy,
            username=username,
            email=email,
            password=password,
            now=now,
            registration_open=self.registration.open,
        )

    async def _enforce_ip_limit(self, ip: str | None, *, now: dt.datetime) -> None:
        """Reject once the per-IP window cap is reached, then record the attempt.

        Skipped when the per-IP cap is disabled or no client IP is available. The
        window is counted *before* the attempt is recorded, so a throttled (429)
        attempt is never recorded and cannot re-arm the window. Every attempt that
        passes is recorded, including ones that then fail validation or
        uniqueness, so the cap bounds real work per IP. The count and the record
        are one serialized step per IP, so concurrent registrations cannot all
        pass the count.
        """

        if not self.registration.ip_limit_enabled or ip is None:
            return
        assert self.attempts is not None
        async with self.attempts.serialized(username=None, ip=ip) as attempts:
            count = await attempts.count_ip_registrations(
                ip, since=now - self.registration.ip_window
            )
            if count >= self.registration.ip_threshold:
                raise RegistrationThrottledError
            await attempts.record_registration(ip=ip, at=now)

    async def _users_exist(self) -> bool:
        """Cheap, non-locking "does any user exist?" check for the closed gate.

        Reads ``count_all`` outside the bootstrap advisory lock: the
        last-active-admin guards never let the count return to zero, so a "> 0"
        answer cannot become stale. The authoritative gate stays the locked check
        in :func:`persist_new_user`.
        """

        async with self.uow:
            return await self.uow.users.count_all() > 0


async def persist_new_user(
    *,
    uow: UnitOfWork,
    hasher: PasswordHasher,
    policy: PasswordPolicy,
    username: str,
    email: str,
    password: str,
    now: dt.datetime,
    registration_open: bool = True,
) -> User:
    """Validate, build, and atomically persist a new user (no abuse controls).

    The shared core of open registration (:class:`RegisterUser`) and admin creation
    (:class:`AdminCreateUser`); the per-IP cap lives in the caller.

    First-user bootstrap (FR-AUTH-7): the first user created on a fresh database
    becomes the platform admin. The "no users yet?" check and the open-flag gate
    both run inside the transaction under :meth:`lock_for_bootstrap`'s advisory
    lock, so concurrent first registrations serialize and exactly one wins the
    grant. The grant is on "zero users exist", not "no admin exists", so once any
    user exists a later registration is never auto-promoted.

    ``registration_open`` is the open-registration flag: when it is false and a
    user already exists, the request is refused with
    :class:`RegistrationDisabledError`. Admin creation is never open-gated, so it
    leaves the flag true.
    """

    name = Username(username)
    name.ensure_writable()
    address = EmailAddress(email)
    address.ensure_writable()
    policy.validate(password, username=name, email=address)

    # Hashed before the transaction, so the slow KDF never runs while the advisory
    # lock is held.
    password_hash = await hasher.hash(password)
    user = User(
        id=UserId.new(),
        username=name,
        email=address,
        password_hash=password_hash,
        created_at=now,
        updated_at=now,
    )

    async with uow:
        first_user = await uow.users.lock_for_bootstrap() == 0
        if not first_user and not registration_open:
            raise RegistrationDisabledError
        if await uow.users.get_by_username(name) is not None:
            raise UsernameAlreadyExistsError(name.value)
        if await uow.users.get_by_email(address) is not None:
            raise EmailAlreadyExistsError(address.value)
        user.is_platform_admin = first_user
        await uow.users.add(user)
        await uow.commit()
    return user
