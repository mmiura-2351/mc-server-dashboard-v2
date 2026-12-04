"""Resource-grant use cases: list / create / revoke per-resource grants (6.4).

These run *after* the route's two-layer authorization dependency has admitted the
caller (non-member -> 404, member-without-permission -> 403; Section 6.4). A grant's
creation confers permissions, so it checks ``grant:manage`` again under the
ceiling's locks (#3245); the other use cases assume an authorized member and only
do the data work.

- :class:`ListGrants` returns the community's grants, optionally filtered to one
  member (grant:read).
- :class:`CreateGrant` grants a permission set to a member on a specific resource
  (FR-AUTHZ-2). It validates that the target user is a *member* of the community,
  that ``resource_type`` is a known M1 type (``server``; the CHECK-constrained enum,
  DATABASE.md Section 6), that every permission is valid for that resource type
  (server / file / backup families), and that the resource *exists* in the
  community — a fabricated ``resource_id`` is rejected with
  :class:`GrantResourceNotFoundError` rather than persisted as a ghost grant
  (issue #361). Both checks hold their row until commit, in the permission
  ceiling's lock order (#3241): a member removal or server deletion either
  commits before them, failing the check, or waits and cascades to the grant.
  The recipient's account is held the same way against its deletion, before
  both (issue #3856).
  The grant's foreign keys to the membership instance (by id) and the server
  back this (issue #3216).
  A duplicate ``(user, resource_type, resource_id)`` surfaces as
  :class:`ResourceGrantAlreadyExistsError` (the unique constraint, translated by
  the UnitOfWork).
- :class:`RevokeGrant` deletes a grant by id, scoped to this community so a caller
  cannot probe another community's grant ids (FR-AUTHZ-4): a mismatch is reported
  as not-found.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from mc_server_dashboard_api.community.application.permission_ceiling import (
    enforce_permission_ceiling,
    hold_community,
)
from mc_server_dashboard_api.community.domain.clock import Clock
from mc_server_dashboard_api.community.domain.entities import ResourceGrant
from mc_server_dashboard_api.community.domain.errors import (
    GrantResourceNotFoundError,
    GrantTargetNotMemberError,
    InvalidGrantResourceTypeError,
    ResourceGrantNotFoundError,
)
from mc_server_dashboard_api.community.domain.permissions import (
    GRANT_PERMISSIONS_BY_RESOURCE_TYPE,
    require_grant_permission,
)
from mc_server_dashboard_api.community.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    Permission,
    ResourceGrantId,
    UserId,
)

# The route's gate, checked again in a grant creation's transaction (#3245).
_GRANT_MANAGE = Permission("grant:manage")


@dataclass(frozen=True)
class ListGrants:
    """List the community's resource grants, optionally per member (grant:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, user_id: UserId | None = None
    ) -> list[ResourceGrant]:
        async with self.uow:
            return await self.uow.resource_grants.list_for_community(
                community_id, user_id
            )


@dataclass(frozen=True)
class CreateGrant:
    """Grant a permission set to a member on a specific resource (grant:manage)."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        actor_id: UserId,
        user_id: UserId,
        resource_type: str,
        resource_id: uuid.UUID,
        permissions: set[Permission],
    ) -> ResourceGrant:
        if resource_type not in GRANT_PERMISSIONS_BY_RESOURCE_TYPE:
            raise InvalidGrantResourceTypeError(resource_type)
        validated = {
            require_grant_permission(perm, resource_type=resource_type)
            for perm in permissions
        }

        now = self.clock.now()
        async with self.uow:
            # First, the recipient's account is held against deletion (the
            # ceiling's lock order, step 0; issue #3856): a deletion either
            # committed first, and the recipient is not found, or waits for this
            # commit and cascades the grant. Held after the membership instead,
            # the deletion's cascade would wait for that membership while the
            # grant's foreign-key check waits for the deleted user row.
            if not await self.uow.users.lock_and_check_exists(user_id):
                raise GrantTargetNotMemberError(str(user_id.value))
            # Then the community, then the recipient's membership (the grant's
            # parent) and the actor's (the ceiling's) before any other lock:
            # the ceiling's lock order (#3241), so neither a member removal
            # nor a community deletion can deadlock with this (#4021).
            await hold_community(self.uow, community_id)
            held = await self.uow.memberships.hold_for_users(
                community_id, [user_id, actor_id]
            )
            membership = next((m for m in held if m.user_id == user_id), None)
            if membership is None:
                raise GrantTargetNotMemberError(str(user_id.value))
            # Bound to the membership instance just validated, not the reusable
            # (user, community) pair. hold_for_users keeps that membership
            # FOR KEY SHARE until commit, so it cannot be removed (or replaced
            # by a re-add) before the INSERT; the instance-bound FK backs this
            # by rejecting a grant whose membership is gone.
            grant = ResourceGrant(
                id=ResourceGrantId.new(),
                membership_id=membership.id,
                user_id=user_id,
                community_id=community_id,
                resource_type=resource_type,
                resource_id=resource_id,
                permissions=validated,
                created_at=now,
                updated_at=now,
            )
            if not await self.uow.resources.exists(
                community_id, resource_type, resource_id
            ):
                raise GrantResourceNotFoundError(str(resource_id))
            await enforce_permission_ceiling(
                self.uow,
                actor_id=actor_id,
                community_id=community_id,
                gate=_GRANT_MANAGE,
                conferred=validated,
                resource_type=resource_type,
                resource_id=resource_id,
            )
            await self.uow.resource_grants.add(grant)
            await self.uow.commit()
        return grant


@dataclass(frozen=True)
class RevokeGrant:
    """Revoke a resource grant by id, scoped to this community (grant:manage).

    A grant a concurrent revocation or cascade removed while the DELETE waited
    for it is reported as not-found (issue #4033).
    """

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, grant_id: ResourceGrantId
    ) -> None:
        async with self.uow:
            grant = await self.uow.resource_grants.get_by_id(grant_id)
            if grant is None or grant.community_id != community_id:
                raise ResourceGrantNotFoundError(str(grant_id.value))
            if not await self.uow.resource_grants.delete(grant_id):
                raise ResourceGrantNotFoundError(str(grant_id.value))
            await self.uow.commit()
