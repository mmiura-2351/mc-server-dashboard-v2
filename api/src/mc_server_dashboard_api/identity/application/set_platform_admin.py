"""SetPlatformAdmin use case: a platform admin grants / revokes the admin flag.

Revoking refuses the last ACTIVE platform admin (:class:`LastPlatformAdminError`),
whether that is the actor or another; self-revoke is otherwise allowed.

No session is revoked: the access token carries the user id, not the admin flag,
so a revoked admin simply fails the platform-admin gate on the next admin request.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.errors import (
    LastPlatformAdminError,
    UserNotFoundError,
)
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import UserId


@dataclass(frozen=True)
class SetPlatformAdmin:
    """Grant or revoke a target user's platform-admin flag (platform-admin only)."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(self, *, target_id: UserId, grant: bool) -> None:
        async with self.uow:
            if grant:
                # A grant never reduces the active-admin set, so it does not lock
                # it.
                user = await self.uow.users.get_by_id(target_id)
                if user is None:
                    raise UserNotFoundError(str(target_id.value))
            else:
                # Decide from the target as locked with the active admins, so a
                # concurrent grant, deactivation or removal either commits first
                # and is seen, or waits for this revoke. Revoking
                # from an account deactivated meanwhile no longer reduces the set.
                user, active_admins = await self.uow.users.lock_with_active_admins(
                    target_id
                )
                if user is None:
                    raise UserNotFoundError(str(target_id.value))
                if user.is_platform_admin and user.active and active_admins <= 1:
                    raise LastPlatformAdminError(str(target_id.value))

            # A grant's read holds no lock, so its row may be gone by now.
            if not await self.uow.users.set_platform_admin(
                user.id, is_platform_admin=grant, updated_at=self.clock.now()
            ):
                raise UserNotFoundError(str(target_id.value))
            await self.uow.commit()
