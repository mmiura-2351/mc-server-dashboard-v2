"""Read the caller's own effective permission set in a community.

The UI scopes its controls with it; server-side enforcement stays authoritative
(FR-AUTHZ-6).

:class:`ReadMyEffectivePermissions` runs *after* the route's Layer-1 visibility
check has admitted the caller, so it assumes a member. It reads the same stores
the ``PermissionChecker`` reads: the member's role permission sets and the
caller's own resource grants (FR-AUTHZ-2). An admin member is computed exactly
like any other member: ``RoleGrantPermissionChecker.can`` reads the platform-admin
flag only for a platform-admin code. The community-deletion route admits any
platform admin before that check, which this set does not show.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.community.domain.entities import ResourceGrant
from mc_server_dashboard_api.community.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
)


@dataclass(frozen=True)
class EffectivePermissions:
    """The caller's community-wide permission codes and per-resource grants."""

    permissions: set[Permission]
    grants: list[ResourceGrant]


@dataclass(frozen=True)
class ReadMyEffectivePermissions:
    """Return the caller's own effective permission set in a community."""

    uow: UnitOfWork

    async def __call__(
        self, *, user: AuthUser, community_id: CommunityId
    ) -> EffectivePermissions:
        async with self.uow:
            grants = await self.uow.resource_grants.list_for_community(
                community_id, user.user_id
            )
            membership = await self.uow.memberships.get_by_user_and_community(
                user.user_id, community_id
            )
            permissions: set[Permission] = set()
            if membership is not None:
                role_ids = await self.uow.memberships.list_role_ids(membership.id)
                for role in await self.uow.roles.get_by_ids(role_ids):
                    permissions |= role.permissions

        return EffectivePermissions(permissions=permissions, grants=grants)
