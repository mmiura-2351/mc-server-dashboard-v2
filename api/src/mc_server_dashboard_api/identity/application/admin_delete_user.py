"""AdminDeleteUser use case: a platform admin deletes another user's account.

Refuses, like the self-service :class:`DeleteAccount`, a community owner and the
last active platform admin, and also an admin who targets *themselves* (they must
use ``DELETE /users/me``). Memberships, role assignments, and resource grants are
removed by the ``ON DELETE CASCADE`` foreign keys on ``user.id``.

The ownership check goes through the :class:`CommunityOwnership` seam so the
identity context never imports the community context. The seam is bound on the
unit of work's session, so the check runs inside the delete transaction, under
the account write lock, which a conferral of community ownership on the target,
a member addition and a grant creation for it wait for.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import REVOKED_FAMILY
from mc_server_dashboard_api.identity.domain.errors import (
    CommunityOwnedError,
    LastPlatformAdminError,
    SelfTargetError,
    UserNotFoundError,
)
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import UserId


@dataclass(frozen=True)
class AdminDeleteUser:
    """Delete a target user's account on behalf of a platform admin."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(self, *, actor_id: UserId, target_id: UserId) -> None:
        if target_id == actor_id:
            raise SelfTargetError(str(target_id.value))

        async with self.uow:
            # Decide from the target as locked with the active admins, so a
            # concurrent grant, deactivation or removal either commits first and
            # is seen, or waits for this delete.
            user, active_admins = await self.uow.users.lock_with_active_admins(
                target_id
            )
            if user is None:
                raise UserNotFoundError(str(target_id.value))
            # Under the target's account write lock, held until this delete
            # commits: a conferral of ownership on the target, a member addition
            # or a grant creation either committed first and is seen here, or
            # waits and then finds no such user.
            if await self.uow.ownership.owns_any_community(user.id):
                raise CommunityOwnedError(str(target_id.value))
            if user.is_platform_admin and user.active and active_admins <= 1:
                raise LastPlatformAdminError(str(target_id.value))

            await self.uow.refresh_tokens.revoke_all_for_user(
                user.id,
                revoked_at=self.clock.now(),
                reason=REVOKED_FAMILY,
            )
            await self.uow.users.delete(user.id)
            await self.uow.commit()
