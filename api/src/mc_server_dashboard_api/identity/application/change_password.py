"""ChangePassword use case: the authenticated user changes their own password.

Verifies the current password against the stored hash, enforces the registration
password policy on the new one (SECURITY.md Section 1), and revokes *all* of the
user's refresh tokens; an outstanding access token stays valid until it expires.
It then starts a new session, whose refresh token goes back to the client that made
the change, so that client stays signed in. The access token does not say which of the
old sessions that was.

The verify and the re-hash run between the read and the write transactions, never
inside one, and the write replaces the hash only if it is still the one verified.

A wrong current password raises :class:`InvalidCredentialsError`, which the edge
maps to the same uniform 401 as login. The check is *not* fed into the FR-AUTH-4
brute-force counters: those defend the unauthenticated login surface, whereas this
operation sits behind a valid access token.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.application.issue_tokens import issue_token_pair
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import REVOKED_PASSWORD_CHANGE
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    UserNotFoundError,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.password_policy import PasswordPolicy
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    RotationChainId,
    UserId,
)


@dataclass(frozen=True)
class ChangePassword:
    """Change the authenticated user's password; end their sessions, start a new one."""

    uow: UnitOfWork
    hasher: PasswordHasher
    clock: Clock
    policy: PasswordPolicy
    tokens: TokenService
    refresh_ttl: dt.timedelta

    async def __call__(
        self, *, user_id: UserId, current_password: str, new_password: str
    ) -> TokenPair:
        # The KDF runs outside any transaction: it is slow and memory-hard, and
        # no pooled connection or lock may wait on it.
        async with self.uow:
            user = await self.uow.users.get_by_id(user_id)
        if user is None:
            raise UserNotFoundError(str(user_id.value))
        if not await self.hasher.verify(current_password, user.password_hash):
            raise InvalidCredentialsError
        self.policy.validate(new_password, username=user.username, email=user.email)
        new_hash = await self.hasher.hash(new_password)

        now = self.clock.now()
        async with self.uow:
            # Compare against the hash just verified: a password changed
            # concurrently since the read makes ``current_password`` stale, so
            # the change is refused like a wrong current password.
            if not await self.uow.users.change_password_hash(
                user.id,
                expected_hash=user.password_hash,
                new_hash=new_hash,
                updated_at=now,
            ):
                raise InvalidCredentialsError
            # The update holds the user's row, so a deactivation either committed
            # first, and is seen here, or waits and then revokes the new session.
            current = await self.uow.users.get_by_id(user.id)
            if current is None or not current.active:
                raise InvalidCredentialsError
            await self.uow.refresh_tokens.revoke_all_for_user(
                user.id, revoked_at=now, reason=REVOKED_PASSWORD_CHANGE
            )
            pair = await issue_token_pair(
                uow=self.uow,
                tokens=self.tokens,
                user_id=user.id,
                chain_id=RotationChainId.new(),
                now=now,
                refresh_ttl=self.refresh_ttl,
            )
            await self.uow.commit()
        return pair
