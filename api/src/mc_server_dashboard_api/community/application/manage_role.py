"""Role use cases: list / read / create / update / delete custom roles.

These run *after* the route's two-layer authorization dependency has admitted the
caller (REQUIREMENTS.md Section 6.4). A role's creation and a permission edit
confer permissions, so they check ``role:manage`` again under the ceiling's locks;
the other use cases assume an authorized member and only do the data work.

A duplicate name has no pre-check: the unique constraint surfaces it as
:class:`RoleAlreadyExistsError`, translated by the adapters.

Cross-community safety: read/update/delete validate the role belongs to *this*
community, reporting a mismatch as not-found so no signal about another
community's roles leaks (FR-AUTHZ-4).
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.community.application.permission_ceiling import (
    check_gate,
    check_permission_ceiling,
    enforce_permission_ceiling,
    hold_community,
    lock_actor_ceiling,
)
from mc_server_dashboard_api.community.domain.clock import Clock
from mc_server_dashboard_api.community.domain.entities import Role
from mc_server_dashboard_api.community.domain.errors import (
    PresetRoleNotEditableError,
    RoleNotFoundError,
    RolePermissionsChangedError,
)
from mc_server_dashboard_api.community.domain.permissions import (
    require_community_permission,
)
from mc_server_dashboard_api.community.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    Permission,
    RoleId,
    RoleName,
    UserId,
)

# The routes' gate, checked again in a conferring write's transaction.
_ROLE_MANAGE = Permission("role:manage")


def _validate_permissions(permissions: set[Permission]) -> set[Permission]:
    """Return ``permissions`` if all are community-scoped, else raise.

    Each must be a community-scoped catalog code; a platform-admin or unknown code
    raises ``UnknownPermissionError`` (FR-AUTHZ-3/5).
    """

    return {require_community_permission(perm) for perm in permissions}


@dataclass(frozen=True)
class ListRoles:
    """List the community's roles (role:read)."""

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId) -> list[Role]:
        async with self.uow:
            return await self.uow.roles.list_for_community(community_id)


@dataclass(frozen=True)
class ReadRole:
    """Return a single role by id, scoped to this community (role:read)."""

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId, role_id: RoleId) -> Role:
        async with self.uow:
            role = await self.uow.roles.get_by_id(role_id)
        if role is None or role.community_id != community_id:
            raise RoleNotFoundError(str(role_id.value))
        return role


@dataclass(frozen=True)
class CreateRole:
    """Create a custom role with a validated permission set (role:manage)."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        actor_id: UserId,
        name: str,
        permissions: set[Permission],
    ) -> Role:
        role_name = RoleName(name)
        validated = _validate_permissions(permissions)
        now = self.clock.now()
        role = Role(
            id=RoleId.new(),
            community_id=community_id,
            name=role_name,
            permissions=validated,
            created_at=now,
            updated_at=now,
            is_preset=False,
        )
        async with self.uow:
            # The community before the ceiling's locks: the ceiling's lock order.
            await hold_community(self.uow, community_id)
            await enforce_permission_ceiling(
                self.uow,
                actor_id=actor_id,
                community_id=community_id,
                gate=_ROLE_MANAGE,
                conferred=validated,
            )
            await self.uow.roles.add(role)
            await self.uow.commit()
        return role


@dataclass(frozen=True)
class UpdateRole:
    """Rename and/or replace a role's permission set (role:manage).

    A preset role is immutable: the Owner role's permission set must stay the
    full community-scoped catalog, so any edit raises
    :class:`PresetRoleNotEditableError`. A role outside this community is reported
    as not-found (cross-community safety, FR-AUTHZ-4).

    ``expected_permissions``, required with ``permissions``, is the set the
    caller's edit started from. When the role holds another set by now, replacing
    it would undo, unseen, the edit that made it so:
    :class:`RolePermissionsChangedError`. A role that already holds
    ``permissions`` passes whatever was expected, so a request sent again after
    its answer was lost succeeds.
    """

    uow: UnitOfWork
    clock: Clock

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        role_id: RoleId,
        actor_id: UserId,
        name: str | None = None,
        permissions: set[Permission] | None = None,
        expected_permissions: set[Permission] | None = None,
    ) -> Role:
        async with self.uow:
            # The community first, the ceiling's lock order, by a rename
            # too: its UPDATE locks the role row, and the new name can then wait
            # for a community deletion that deleted a role of that name, whose
            # cascade would reach the renamed role only after.
            await hold_community(self.uow, community_id)
            # The ceiling below is evaluated against the set this write replaces,
            # so a permission edit reads the role under a row lock:
            # against an unlocked read, a permission removed concurrently would
            # not count as newly conferred and could come back unchecked. The
            # actor's own authority is locked too, in one pass with the
            # role so the locks follow the ceiling's global order; lock_by_id
            # then re-reads the role that pass already holds. A role of another
            # community neither of them locks, and lock_by_id finds none, so two
            # edits naming each other's community's role cannot deadlock.
            # A rename writes only the name, so its read needs no lock.
            ceiling: set[Permission] = set()
            if permissions is None:
                role = await self.uow.roles.get_by_id(role_id)
            else:
                ceiling = await lock_actor_ceiling(
                    self.uow,
                    actor_id=actor_id,
                    community_id=community_id,
                    role_to_update=role_id,
                )
                role = await self.uow.roles.lock_by_id(community_id, role_id)
            if role is None or role.community_id != community_id:
                raise RoleNotFoundError(str(role_id.value))
            if role.is_preset:
                raise PresetRoleNotEditableError(str(role_id.value))

            new_name = RoleName(name) if name is not None else None
            validated = None
            if permissions is not None:
                validated = _validate_permissions(permissions)
                if role.permissions not in (validated, expected_permissions):
                    raise RolePermissionsChangedError(str(role_id.value))
                check_gate(ceiling, _ROLE_MANAGE)
                check_permission_ceiling(ceiling, validated - role.permissions)
            # Write only the supplied columns, so an edit cannot restore
            # a column it read before a concurrent edit of it committed.
            updated = await self.uow.roles.update(
                role_id,
                name=new_name,
                permissions=validated,
                updated_at=self.clock.now(),
            )
            await self.uow.commit()
        return updated


@dataclass(frozen=True)
class DeleteRole:
    """Delete a custom role, cascading its assignments (role:manage).

    A preset role is undeletable: the Owner role keeps the community
    administrable. A role outside this community is reported as not-found,
    and so is a role that a concurrent deletion of it or of its community removed
    while the DELETE waited for it.
    """

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId, role_id: RoleId) -> None:
        async with self.uow:
            role = await self.uow.roles.get_by_id(role_id)
            if role is None or role.community_id != community_id:
                raise RoleNotFoundError(str(role_id.value))
            if role.is_preset:
                raise PresetRoleNotEditableError(str(role_id.value))
            if not await self.uow.roles.delete(role_id):
                raise RoleNotFoundError(str(role_id.value))
            await self.uow.commit()
