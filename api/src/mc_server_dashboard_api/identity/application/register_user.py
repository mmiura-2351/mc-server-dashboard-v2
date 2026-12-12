"""RegisterUser use case: create a new global user account (FR-AUTH-1).

Validates the password against the policy (SECURITY.md Section 1), pre-checks
username/email uniqueness for a friendly error, hashes the password, and
persists the user atomically through the :class:`UnitOfWork`. The pre-check is
not authoritative: the database's unique constraints are, and a concurrent
duplicate is translated to the same domain error by the unit of work on commit
(race-safe). The plaintext never leaves this call.

Open registration is unauthenticated by design, so it carries two operator abuse
controls (FR-AUTH-1, issue #362): a master switch (``RegistrationConfig.open``)
that turns self-registration off for an admin-provisioned deployment, and a
per-IP sliding-window cap that reuses FR-AUTH-4's ``login_attempt``-backed
counting (the :class:`LoginAttemptStore` Port) and the same trusted-proxy
client-IP resolution, rather than a parallel mechanism. Both are checked before a
user row is created; the per-IP path is skipped when no trustworthy client IP is
available, exactly as the login per-IP counter is (SECURITY.md Section 4).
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

# When the wiring does not configure registration controls, default to the
# historic behaviour: open registration, no per-IP cap.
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
    # Optional so the historic 4-argument construction (and tests that do not
    # exercise the abuse controls) keep working; both default to the open,
    # unlimited posture.
    attempts: LoginAttemptStore | None = None
    registration: RegistrationConfig = field(default=_OPEN_UNLIMITED)

    async def __call__(
        self, *, username: str, email: str, password: str, ip: str | None = None
    ) -> User:
        now = self.clock.now()
        # Closed-registration fast path (#909 review): refuse immediately if any
        # user already exists, before validation, the argon2 hash, and the locked
        # bootstrap transaction. This restores the pre-PR behaviour for the
        # second-and-later request on a closed deployment -- a uniform 403 at
        # near-zero cost, leaking no validation detail and recording no per-IP
        # attempt -- and keeps an unauthenticated POST from burning an argon2 hash
        # on every call (a DoS regression the in-transaction-only gate introduced).
        # This is race-safe: the user count is monotonic (the last-active-admin
        # guards never let the table return to zero), so "count > 0" cannot flip
        # back to 0. The count == 0 case still falls through to the authoritative
        # locked check in persist_new_user, where concurrent first registrations
        # serialize and exactly one wins the bootstrap grant.
        if not self.registration.open and await self._users_exist():
            raise RegistrationDisabledError
        # The first-ever registration is allowed regardless of the open flag and
        # becomes the platform admin (#909): a fresh closed-registration deployment
        # must still be able to create its bootstrap admin without a config flip.
        # The "no users yet?" decision is race-safe inside persist_new_user's
        # transaction (no TOCTOU with the open-flag gate), so it is deferred there;
        # the per-IP cap is an open-registration abuse control, so it is skipped
        # entirely when registration is closed (a closed endpoint never throttled).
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

        Skipped when the per-IP cap is disabled or no trustworthy client IP is
        available (the same posture as the login per-IP counter, SECURITY.md
        Section 4). The window is counted *before* the attempt is recorded
        (record-after-check), so only attempts that pass the gate count toward
        it: a throttled (429) attempt is never recorded and therefore cannot
        re-arm the window, which expires once the accepted attempts age out
        (issue #370). The gate mirrors the login per-IP check (``>=`` the
        threshold), so the Nth attempt within a window is the first rejected.
        Recording covers every accepted attempt, including ones that then fail
        validation or uniqueness, so the cap still bounds real work per IP. The
        count and the record are one serialized step per IP, so concurrent
        registrations cannot all pass the count (issue #4534).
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

        Reads ``count_all`` outside the bootstrap advisory lock: the count is
        monotonic (the last-active-admin guards never let it drop to zero), so a
        "> 0" answer cannot become stale. The authoritative, race-safe gate stays
        the locked check in :func:`persist_new_user`; this only short-circuits the
        common second-and-later closed-registration request.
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

    The shared core of account creation: structural username/email validation,
    the password policy (SECURITY.md Section 1), a friendly-error uniqueness
    pre-check, hashing, and the atomic insert. Both open registration
    (:class:`RegisterUser`) and the admin creation surface (:class:`AdminCreateUser`)
    reach the database through this; the gating that differs between them
    (per-IP cap) lives in the callers, not here.

    First-user bootstrap (#909): the very first user created on a fresh database
    becomes the platform admin, replacing the manual ``psql`` step (DEPLOYMENT.md
    Section 6, "First-run bootstrap (create the platform admin)").
    The "no users yet?" check and the open-flag gate both run inside
    the transaction under :meth:`lock_for_bootstrap`'s advisory lock, so concurrent
    first registrations serialize and exactly one wins the grant, and there is no
    TOCTOU between the gate and the insert. The grant is on "zero users exist", not
    "no admin exists", so once any user exists a later registration is never
    auto-promoted. ``registration_open`` is the open-registration flag; when it is
    false and a user already exists the open-registration caller's request is
    refused with :class:`RegistrationDisabledError`. The admin creation path passes
    ``registration_open=True`` (it is never open-gated) but still bootstraps the
    first user.
    """

    name = Username(username)
    name.ensure_writable()
    address = EmailAddress(email)
    address.ensure_writable()
    policy.validate(password, username=name, email=address)

    # Hash before the bootstrap-locked transaction, exactly as before: the argon2
    # work is offloaded to a worker thread (issue #938) but stays outside
    # ``async with uow`` so it never runs while the advisory lock is held.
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
