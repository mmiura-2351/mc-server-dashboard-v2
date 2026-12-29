"""DeleteAccount use case: the authenticated user deletes their own account.

The current password is verified before this destructive action: a mismatch raises
:class:`InvalidCredentialsError`, which the edge maps to the same uniform 401 as
login. The verify runs outside any transaction, so the delete transaction checks
that the account, as it locks it, still has the hash that was verified; a password
changed in between is refused the same way.

Refuses when the user still owns a community or is the last active platform
administrator; the edge maps both to 409. Memberships, role assignments, and
resource grants are removed by the ``ON DELETE CASCADE`` foreign keys on
``user.id``.

The ownership check goes through the :class:`CommunityOwnership` seam so the
identity context never imports the community context. The seam is bound on the
unit of work's session, so the check runs inside the delete transaction, under
the account write lock, which a conferral of community ownership on the account,
a member addition and a grant creation for it wait for.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import REVOKED_FAMILY
from mc_server_dashboard_api.identity.domain.errors import (
    CommunityOwnedError,
    InvalidCredentialsError,
    LastPlatformAdminError,
    UserNotFoundError,
)
from mc_server_dashboard_api.identity.domain.password_hasher import PasswordHasher
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import UserId


@dataclass(frozen=True)
class DeleteAccount:
    """Delete the authenticated user's account, guarding orphaned resources."""

    uow: UnitOfWork
    hasher: PasswordHasher
    clock: Clock

    async def __call__(self, *, user_id: UserId, password: str) -> None:
        # Verified before any refusal reason leaks. The read is a short
        # transaction of its own, and the verify runs after it ends: the KDF is
        # slow and memory-hard, and no pooled connection or lock may wait on it.
        async with self.uow:
            actor = await self.uow.users.get_by_id(user_id)
        if actor is None:
            raise UserNotFoundError(str(user_id.value))
        if not await self.hasher.verify(password, actor.password_hash):
            raise InvalidCredentialsError

        async with self.uow:
            # The count is of ACTIVE admins only: a deactivated admin cannot act,
            # so it does not keep the platform administrable. Decide from the
            # account as locked with the active admins, so a concurrent grant,
            # deactivation or removal either commits first and is seen, or waits
            # for this delete; an account deactivated since it authenticated no
            # longer counts.
            user, active_admins = await self.uow.users.lock_with_active_admins(user_id)
            if user is None:
                raise UserNotFoundError(str(user_id.value))
            # The password was verified against the hash read before this lock: a
            # change committed since makes that verify stale, so it is refused
            # like a wrong password, before any refusal reason.
            if user.password_hash != actor.password_hash:
                raise InvalidCredentialsError
            # Under the account write lock, held until this delete commits: a
            # conferral of ownership on the account, a member addition or a
            # grant creation either committed first and is seen here, or waits
            # and then finds no such user.
            if await self.uow.ownership.owns_any_community(user.id):
                raise CommunityOwnedError(str(user_id.value))
            if user.is_platform_admin and user.active and active_admins <= 1:
                raise LastPlatformAdminError(str(user_id.value))

            await self.uow.refresh_tokens.revoke_all_for_user(
                user.id,
                revoked_at=self.clock.now(),
                reason=REVOKED_FAMILY,
            )
            await self.uow.users.delete(user.id)
            await self.uow.commit()
