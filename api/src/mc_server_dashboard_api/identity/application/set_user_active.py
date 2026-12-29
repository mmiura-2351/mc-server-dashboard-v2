"""SetUserActive use case: a platform admin deactivates / reactivates an account.

Deactivation (``active=False``) keeps the user row, and with it the username and
email, but makes the account unusable: every refresh token is revoked here, and
:class:`AuthenticateRequest` rejects outstanding access tokens on their next
request. It refuses:

- deactivating yourself -> :class:`SelfTargetError`;
- deactivating the last ACTIVE platform admin -> :class:`LastPlatformAdminError`.

Reactivation (``active=True``) has neither guard: it never reduces the set of
active admins.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import REVOKED_DEACTIVATED
from mc_server_dashboard_api.identity.domain.errors import (
    LastPlatformAdminError,
    SelfTargetError,
    UserNotFoundError,
)
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import UserId


@dataclass(frozen=True)
class SetUserActive:
    """Deactivate or reactivate a target user's account (platform-admin only)."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(
        self, *, actor_id: UserId, target_id: UserId, active: bool
    ) -> None:
        if not active and target_id == actor_id:
            raise SelfTargetError(str(target_id.value))

        async with self.uow:
            if active:
                # Reactivation never reduces the active-admin set, so it does not
                # lock it.
                user = await self.uow.users.get_by_id(target_id)
                if user is None:
                    raise UserNotFoundError(str(target_id.value))
            else:
                # Decide from the target as locked with the active admins, so a
                # concurrent grant or removal either commits first and is seen,
                # or waits for this deactivation.
                user, active_admins = await self.uow.users.lock_with_active_admins(
                    target_id
                )
                if user is None:
                    raise UserNotFoundError(str(target_id.value))
                if user.is_platform_admin and user.active and active_admins <= 1:
                    raise LastPlatformAdminError(str(target_id.value))

            # A reactivation's read holds no lock, so its row may be gone by now.
            if not await self.uow.users.set_active(
                user.id, active=active, updated_at=self.clock.now()
            ):
                raise UserNotFoundError(str(target_id.value))
            if not active:
                # The refresh path is cut off at once, not on access-token
                # expiry.
                await self.uow.refresh_tokens.revoke_all_for_user(
                    user.id,
                    revoked_at=self.clock.now(),
                    reason=REVOKED_DEACTIVATED,
                )
            await self.uow.commit()
