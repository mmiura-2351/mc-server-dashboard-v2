"""Async-SQLAlchemy implementations of the community repository Ports.

Each repository works on an ``AsyncSession`` owned by the enclosing
``UnitOfWork``; it stages rows and runs reads but never commits — commit is the
unit of work's job (DATABASE.md Section 1). Rows are translated to/from the
framework-free domain entities here.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import CursorResult, delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from mc_server_dashboard_api.community.adapters.integrity import (
    translate_integrity_error,
)
from mc_server_dashboard_api.community.adapters.models import (
    CommunityModel,
    MembershipModel,
    MembershipRoleModel,
    ResourceGrantModel,
    RoleModel,
)
from mc_server_dashboard_api.community.domain.entities import (
    Community,
    CommunitySummary,
    Membership,
    ResourceGrant,
    Role,
)
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    RoleNotFoundError,
)
from mc_server_dashboard_api.community.domain.permissions import OWNER_ROLE_NAME
from mc_server_dashboard_api.community.domain.repositories import (
    CommunityRepository,
    MembershipRepository,
    ResourceGrantRepository,
    RoleRepository,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    CommunityName,
    MembershipId,
    Permission,
    ResourceGrantId,
    RoleId,
    RoleName,
    UserId,
)
from mc_server_dashboard_api.servers.adapters.models import ServerModel


def _to_community(row: CommunityModel) -> Community:
    return Community(
        id=CommunityId(row.id),
        name=CommunityName.stored(row.name),
        max_servers=row.max_servers,
        max_members=row.max_members,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_membership(row: MembershipModel) -> Membership:
    return Membership(
        id=MembershipId(row.id),
        user_id=UserId(row.user_id),
        community_id=CommunityId(row.community_id),
        created_at=row.created_at,
    )


def _to_role(row: RoleModel) -> Role:
    return Role(
        id=RoleId(row.id),
        community_id=CommunityId(row.community_id),
        name=RoleName.stored(row.name),
        permissions={Permission(code) for code in row.permissions},
        is_preset=row.is_preset,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_resource_grant(row: ResourceGrantModel) -> ResourceGrant:
    return ResourceGrant(
        id=ResourceGrantId(row.id),
        membership_id=MembershipId(row.membership_id),
        user_id=UserId(row.user_id),
        community_id=CommunityId(row.community_id),
        resource_type=row.resource_type,
        resource_id=row.resource_id,
        permissions={Permission(code) for code in row.permissions},
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlAlchemyCommunityRepository(CommunityRepository):
    """:class:`CommunityRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, community: Community) -> None:
        self._session.add(
            CommunityModel(
                id=community.id.value,
                name=community.name.value,
                max_servers=community.max_servers,
                max_members=community.max_members,
                created_at=community.created_at,
                updated_at=community.updated_at,
            )
        )

    async def get_by_id(self, community_id: CommunityId) -> Community | None:
        row = await self._session.get(CommunityModel, community_id.value)
        return _to_community(row) if row is not None else None

    async def get_by_name(self, name: CommunityName) -> Community | None:
        stmt = select(CommunityModel).where(CommunityModel.name == name.value)
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_community(row) if row is not None else None

    async def count_all(self) -> int:
        stmt = select(func.count()).select_from(CommunityModel)
        return (await self._session.execute(stmt)).scalar_one()

    async def list_summaries_page(
        self, *, limit: int, offset: int
    ) -> list[CommunitySummary]:
        # The page of communities (newest first), then the per-community counts.
        # Two grouped aggregates keyed by the page's community ids — no N+1: one
        # query for memberships, one for servers (the server table lives in the
        # servers context, the same cross-context reach the unit of work uses).
        rows = (
            (
                await self._session.execute(
                    select(CommunityModel)
                    .order_by(CommunityModel.created_at.desc(), CommunityModel.id)
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        ids = [row.id for row in rows]
        if not ids:
            return []
        member_counts = await self._counts_by_community(
            MembershipModel.community_id, ids
        )
        server_counts = await self._counts_by_community(ServerModel.community_id, ids)
        return [
            CommunitySummary(
                id=CommunityId(row.id),
                name=CommunityName.stored(row.name),
                created_at=row.created_at,
                member_count=member_counts.get(row.id, 0),
                server_count=server_counts.get(row.id, 0),
            )
            for row in rows
        ]

    async def _counts_by_community(
        self,
        column: InstrumentedAttribute[uuid.UUID],
        community_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, int]:
        """Count rows grouped by ``column`` (a ``community_id`` FK), scoped to ids."""

        stmt = (
            select(column, func.count())
            .where(column.in_(community_ids))
            .group_by(column)
        )
        result = await self._session.execute(stmt)
        return {cid: count for cid, count in result.all()}

    async def hold(self, community_id: CommunityId) -> bool:
        stmt = (
            select(CommunityModel.id)
            .where(CommunityModel.id == community_id.value)
            .with_for_update(read=True, key_share=True)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def lock(self, community_id: CommunityId) -> bool:
        stmt = (
            select(CommunityModel.id)
            .where(CommunityModel.id == community_id.value)
            .with_for_update()
        )
        return (await self._session.execute(stmt)).first() is not None

    async def has_servers(self, community_id: CommunityId) -> bool:
        stmt = (
            select(ServerModel.id)
            .where(ServerModel.community_id == community_id.value)
            .limit(1)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def update(self, community: Community) -> None:
        stmt = (
            update(CommunityModel)
            .where(CommunityModel.id == community.id.value)
            .values(name=community.name.value, updated_at=community.updated_at)
        )
        try:
            result = await self._session.execute(stmt)
        except IntegrityError as exc:
            # A rename UPDATE violates uq_community_name at execute time, inside
            # the transaction (unlike a staged INSERT, which flushes at commit),
            # so the translation must run here for the racer that slipped past
            # RenameCommunity's get_by_name pre-check to surface typed (409)
            # rather than as a raw 500. The enclosing UnitOfWork rolls back.
            translate_integrity_error(exc)
            raise
        # The row is gone if nothing matched: a DeleteCommunity racer committed
        # between RenameCommunity's pre-read and this write. The UPDATE raises
        # nothing on a zero-row match, so without this the caller was told the
        # rename succeeded (issue #2613). The rowcount is the only place this
        # write's target can be re-asserted, so the not-found the pre-read would
        # have raised is raised here instead (404).
        if cast("CursorResult[Any]", result).rowcount == 0:
            raise CommunityNotFoundError(str(community.id.value))

    async def delete(self, community_id: CommunityId) -> None:
        stmt = delete(CommunityModel).where(CommunityModel.id == community_id.value)
        try:
            await self._session.execute(stmt)
        except IntegrityError as exc:
            # fk_server_community_id_community is ON DELETE RESTRICT: PostgreSQL
            # refuses this statement while a server references the community
            # (issue #3218). DeleteCommunity refuses that before this statement,
            # under the community lock (#4033), so this is the backstop. The
            # enclosing UnitOfWork rolls back, so nothing the statement cascaded
            # to is lost.
            translate_integrity_error(exc)
            raise


class SqlAlchemyMembershipRepository(MembershipRepository):
    """:class:`MembershipRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, membership: Membership) -> None:
        self._session.add(
            MembershipModel(
                id=membership.id.value,
                user_id=membership.user_id.value,
                community_id=membership.community_id.value,
                created_at=membership.created_at,
            )
        )

    async def get_by_id(self, membership_id: MembershipId) -> Membership | None:
        row = await self._session.get(MembershipModel, membership_id.value)
        return _to_membership(row) if row is not None else None

    async def get_by_user_and_community(
        self, user_id: UserId, community_id: CommunityId
    ) -> Membership | None:
        stmt = select(MembershipModel).where(
            MembershipModel.user_id == user_id.value,
            MembershipModel.community_id == community_id.value,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_membership(row) if row is not None else None

    async def hold_for_users(
        self,
        community_id: CommunityId,
        user_ids: Sequence[UserId],
        *,
        for_update: UserId | None = None,
    ) -> list[Membership]:
        ids = {user_id.value for user_id in user_ids}
        if for_update is not None:
            ids.add(for_update.value)
        if not ids:
            return []
        in_scope = (
            MembershipModel.community_id == community_id.value,
            MembershipModel.user_id.in_(ids),
        )
        if for_update is None:
            # One statement suffices: every row takes the same strength, and the
            # row locking runs on the sorted rows, so they lock in id order.
            stmt = (
                select(MembershipModel)
                .where(*in_scope)
                .order_by(MembershipModel.id)
                .with_for_update(read=True, key_share=True)
                .execution_options(populate_existing=True)
            )
            rows = (await self._session.execute(stmt)).scalars().all()
            return [_to_membership(row) for row in rows]
        # One statement per row, in ascending id order, as RoleRepository's
        # lock_by_ids: a single statement takes one strength for all its rows.
        targets = (
            select(MembershipModel.id, MembershipModel.user_id)
            .where(*in_scope)
            .order_by(MembershipModel.id)
        )
        held = []
        for membership_id, user_id in (await self._session.execute(targets)).all():
            key_share = user_id != for_update.value
            locked = (
                select(MembershipModel)
                .where(MembershipModel.id == membership_id)
                .with_for_update(read=key_share, key_share=key_share)
                .execution_options(populate_existing=True)
            )
            row = (await self._session.execute(locked)).scalar_one_or_none()
            if row is not None:
                held.append(_to_membership(row))
        return held

    async def lock_by_user_and_community(
        self, user_id: UserId, community_id: CommunityId
    ) -> Membership | None:
        stmt = (
            select(MembershipModel)
            .where(
                MembershipModel.user_id == user_id.value,
                MembershipModel.community_id == community_id.value,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_membership(row) if row is not None else None

    async def list_for_user(self, user_id: UserId) -> list[Membership]:
        stmt = select(MembershipModel).where(MembershipModel.user_id == user_id.value)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_membership(row) for row in rows]

    async def list_for_community(self, community_id: CommunityId) -> list[Membership]:
        stmt = select(MembershipModel).where(
            MembershipModel.community_id == community_id.value
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_membership(row) for row in rows]

    async def delete(self, membership_id: MembershipId) -> None:
        stmt = delete(MembershipModel).where(MembershipModel.id == membership_id.value)
        await self._session.execute(stmt)

    async def assign_role(self, membership_id: MembershipId, role_id: RoleId) -> None:
        self._session.add(
            MembershipRoleModel(
                membership_id=membership_id.value, role_id=role_id.value
            )
        )

    async def unassign_role(self, membership_id: MembershipId, role_id: RoleId) -> None:
        stmt = delete(MembershipRoleModel).where(
            MembershipRoleModel.membership_id == membership_id.value,
            MembershipRoleModel.role_id == role_id.value,
        )
        await self._session.execute(stmt)

    async def list_role_ids(self, membership_id: MembershipId) -> list[RoleId]:
        stmt = select(MembershipRoleModel.role_id).where(
            MembershipRoleModel.membership_id == membership_id.value
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [RoleId(row) for row in rows]

    async def lock_owner_role_holders(
        self, community_id: CommunityId, role_id: RoleId
    ) -> list[MembershipId]:
        # Lock the matched membership_role rows FOR UPDATE so concurrent
        # last-owner guards serialize on them (#1959): the second transaction
        # blocks until the first commits, then re-reads the decremented set.
        stmt = (
            select(MembershipRoleModel.membership_id)
            .join(
                MembershipModel,
                MembershipRoleModel.membership_id == MembershipModel.id,
            )
            .where(
                MembershipRoleModel.role_id == role_id.value,
                MembershipModel.community_id == community_id.value,
            )
            .order_by(MembershipRoleModel.membership_id)
            .with_for_update(of=MembershipRoleModel)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [MembershipId(row) for row in rows]


async def user_owns_any_community(session: AsyncSession, user_id: UserId) -> bool:
    """Return whether ``user_id`` holds the preset Owner role in any community.

    The definition the last-Owner guard uses: a membership holding its own
    community's preset ``Owner`` role. One statement on the caller's session,
    taking no lock: identity's account deletion runs it under the account write
    lock, while it holds every active admin's ``user`` row (issue #3217).
    """

    stmt = select(
        exists().where(
            MembershipModel.user_id == user_id.value,
            MembershipRoleModel.membership_id == MembershipModel.id,
            RoleModel.id == MembershipRoleModel.role_id,
            RoleModel.community_id == MembershipModel.community_id,
            RoleModel.is_preset.is_(True),
            RoleModel.name == OWNER_ROLE_NAME,
        )
    )
    return bool((await session.execute(stmt)).scalar_one())


class SqlAlchemyRoleRepository(RoleRepository):
    """:class:`RoleRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, role: Role) -> None:
        self._session.add(
            RoleModel(
                id=role.id.value,
                community_id=role.community_id.value,
                name=role.name.value,
                permissions=sorted(perm.value for perm in role.permissions),
                is_preset=role.is_preset,
                created_at=role.created_at,
                updated_at=role.updated_at,
            )
        )

    async def get_by_id(self, role_id: RoleId) -> Role | None:
        row = await self._session.get(RoleModel, role_id.value)
        return _to_role(row) if row is not None else None

    async def get_by_ids(self, role_ids: Sequence[RoleId]) -> list[Role]:
        if not role_ids:
            return []
        stmt = select(RoleModel).where(
            RoleModel.id.in_([role_id.value for role_id in role_ids])
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_role(row) for row in rows]

    async def list_for_community(self, community_id: CommunityId) -> list[Role]:
        # Creation order, so an edit does not move a role (issue #4755).
        stmt = (
            select(RoleModel)
            .where(RoleModel.community_id == community_id.value)
            .order_by(RoleModel.created_at, RoleModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_role(row) for row in rows]

    async def lock_by_id(
        self, community_id: CommunityId, role_id: RoleId
    ) -> Role | None:
        # populate_existing so the locked read, not an identity-map copy an
        # earlier read in this transaction left alive, is what the caller sees.
        # The community is matched in the statement (it never changes), so
        # another community's role is not locked.
        stmt = (
            select(RoleModel)
            .where(
                RoleModel.id == role_id.value,
                RoleModel.community_id == community_id.value,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_role(row) if row is not None else None

    async def lock_by_ids(
        self,
        community_id: CommunityId,
        role_ids: Sequence[RoleId],
        *,
        for_update: RoleId | None = None,
    ) -> list[Role]:
        ids = {role_id.value for role_id in role_ids}
        if for_update is not None:
            ids.add(for_update.value)
        roles = []
        # One statement per row, in ascending id order: a single statement takes
        # one lock strength for all its rows, and a share lock upgraded later can
        # deadlock with another transaction holding the same share lock. The
        # community is matched in the statement (it never changes), so another
        # community's role is not locked.
        for role_id in sorted(ids):
            stmt = (
                select(RoleModel)
                .where(
                    RoleModel.id == role_id,
                    RoleModel.community_id == community_id.value,
                )
                .with_for_update(read=for_update is None or role_id != for_update.value)
                .execution_options(populate_existing=True)
            )
            row = (await self._session.execute(stmt)).scalar_one_or_none()
            if row is not None:
                roles.append(_to_role(row))
        return roles

    async def update(
        self,
        role_id: RoleId,
        *,
        name: RoleName | None = None,
        permissions: set[Permission] | None = None,
        updated_at: dt.datetime,
    ) -> Role:
        values: dict[str, Any] = {"updated_at": updated_at}
        if name is not None:
            values["name"] = name.value
        if permissions is not None:
            values["permissions"] = sorted(perm.value for perm in permissions)
        # RETURNING hands back the row as written, so the caller sees columns
        # committed concurrently instead of its stale read (#3215).
        # populate_existing makes it overwrite any identity-map copy an earlier
        # read in this transaction left alive.
        stmt = (
            update(RoleModel)
            .where(RoleModel.id == role_id.value)
            .values(**values)
            .returning(RoleModel)
            .execution_options(populate_existing=True)
        )
        try:
            row = (await self._session.execute(stmt)).scalar_one_or_none()
        except IntegrityError as exc:
            # A rename UPDATE violates uq_role_community_name at execute time,
            # inside the transaction (unlike a staged INSERT, which flushes at
            # commit), so the translation must run here. UpdateRole has no
            # name-clash pre-check, so this is not a race but the ordinary user
            # action: without this the rename was a deterministic 500 and the
            # route's RoleAlreadyExistsError handler could never fire (#2611).
            # The enclosing UnitOfWork rolls back.
            translate_integrity_error(exc)
            raise
        # The row is gone if nothing matched: a DeleteRole racer committed between
        # UpdateRole's pre-read and this write. The UPDATE raises nothing on a
        # zero-row match, so without this the caller was told the edit succeeded
        # (issue #2613). This is the only place this write's target can be
        # re-asserted, so the not-found the pre-read would have raised is raised
        # here instead (404).
        if row is None:
            raise RoleNotFoundError(str(role_id.value))
        return _to_role(row)

    async def delete(self, role_id: RoleId) -> bool:
        stmt = delete(RoleModel).where(RoleModel.id == role_id.value)
        result = await self._session.execute(stmt)
        return cast("CursorResult[Any]", result).rowcount == 1


class SqlAlchemyResourceGrantRepository(ResourceGrantRepository):
    """:class:`ResourceGrantRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, grant: ResourceGrant) -> None:
        self._session.add(
            ResourceGrantModel(
                id=grant.id.value,
                membership_id=grant.membership_id.value,
                user_id=grant.user_id.value,
                community_id=grant.community_id.value,
                resource_type=grant.resource_type,
                resource_id=grant.resource_id,
                permissions=sorted(perm.value for perm in grant.permissions),
                created_at=grant.created_at,
                updated_at=grant.updated_at,
            )
        )

    async def get_by_id(self, grant_id: ResourceGrantId) -> ResourceGrant | None:
        row = await self._session.get(ResourceGrantModel, grant_id.value)
        return _to_resource_grant(row) if row is not None else None

    async def get_for_user_resource(
        self,
        user_id: UserId,
        community_id: CommunityId,
        resource_type: str,
        resource_id: uuid.UUID,
    ) -> ResourceGrant | None:
        stmt = select(ResourceGrantModel).where(
            ResourceGrantModel.user_id == user_id.value,
            ResourceGrantModel.community_id == community_id.value,
            ResourceGrantModel.resource_type == resource_type,
            ResourceGrantModel.resource_id == resource_id,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_resource_grant(row) if row is not None else None

    async def lock_for_user_resource(
        self,
        user_id: UserId,
        community_id: CommunityId,
        resource_type: str,
        resource_id: uuid.UUID,
    ) -> ResourceGrant | None:
        stmt = (
            select(ResourceGrantModel)
            .where(
                ResourceGrantModel.user_id == user_id.value,
                ResourceGrantModel.community_id == community_id.value,
                ResourceGrantModel.resource_type == resource_type,
                ResourceGrantModel.resource_id == resource_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_resource_grant(row) if row is not None else None

    async def list_for_community(
        self, community_id: CommunityId, user_id: UserId | None = None
    ) -> list[ResourceGrant]:
        stmt = select(ResourceGrantModel).where(
            ResourceGrantModel.community_id == community_id.value
        )
        if user_id is not None:
            stmt = stmt.where(ResourceGrantModel.user_id == user_id.value)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_resource_grant(row) for row in rows]

    async def delete(self, grant_id: ResourceGrantId) -> bool:
        stmt = delete(ResourceGrantModel).where(ResourceGrantModel.id == grant_id.value)
        result = await self._session.execute(stmt)
        return cast("CursorResult[Any]", result).rowcount == 1
