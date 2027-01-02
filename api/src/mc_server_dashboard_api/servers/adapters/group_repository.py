"""Async-SQLAlchemy implementation of the ``GroupRepository`` Port.

Works on an ``AsyncSession`` owned by the enclosing ``UnitOfWork``; it stages
rows and runs reads but never commits — commit is the unit of work's job
(DATABASE.md Section 1). Rows across ``player_group`` / ``group_player`` /
``server_group`` are translated to/from the framework-free domain aggregate here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import BigInteger, delete, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mc_server_dashboard_api.servers.adapters.group_models import (
    GroupPlayerModel,
    PlayerGroupModel,
    ServerGroupModel,
    ServerGroupSyncPendingModel,
    ServerGroupSyncUnpublishedModel,
)
from mc_server_dashboard_api.servers.adapters.integrity import (
    translate_integrity_error,
)
from mc_server_dashboard_api.servers.adapters.models import ServerModel
from mc_server_dashboard_api.servers.domain.errors import GroupNotFoundError
from mc_server_dashboard_api.servers.domain.group_repository import GroupRepository
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    PendingGroupSync,
    Player,
    PlayerGroup,
    UnpublishedGroupFile,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)


class SqlAlchemyGroupRepository(GroupRepository):
    """:class:`GroupRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, group: PlayerGroup) -> None:
        self._session.add(
            PlayerGroupModel(
                id=group.id.value,
                community_id=group.community_id.value,
                name=group.name.value,
                kind=group.kind.value,
            )
        )
        # Flush the parent before the children: without an ORM relationship SQLAlchemy
        # does not order the INSERTs, so the group_player rows would otherwise hit the
        # FK to player_group before that row exists. The flush is also the site where
        # the group row's own constraints surface, so translate them:
        # uq_player_group_community_kind_name for a concurrent create racer, and
        # fk_player_group_community_id_community for a community deleted since the
        # request's authorization gate read the membership.
        try:
            await self._session.flush()
        except IntegrityError as exc:
            translate_integrity_error(exc)
            raise
        for player in group.players:
            self._session.add(_player_model(group.id, player))

    async def get_by_id(self, group_id: GroupId) -> PlayerGroup | None:
        row = await self._session.get(PlayerGroupModel, group_id.value)
        if row is None:
            return None
        return await self._hydrate(row)

    async def get_by_community_kind_name(
        self, community_id: CommunityId, kind: GroupKind, name: GroupName
    ) -> PlayerGroup | None:
        stmt = select(PlayerGroupModel).where(
            PlayerGroupModel.community_id == community_id.value,
            PlayerGroupModel.kind == kind.value,
            PlayerGroupModel.name == name.value,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else await self._hydrate(row)

    async def list_for_community(self, community_id: CommunityId) -> list[PlayerGroup]:
        stmt = (
            select(PlayerGroupModel)
            .where(PlayerGroupModel.community_id == community_id.value)
            .order_by(PlayerGroupModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [await self._hydrate(row) for row in rows]

    async def save(self, group: PlayerGroup) -> None:
        # Re-assert the group before writing anything to it. ``populate_existing``
        # forces the read to the database rather than to the identity map, so this is an
        # existence check and not an accident of what the session happens to be holding.
        # Without it, a group a racer deleted since the use case's pre-read would be
        # reported to the caller as a successful edit whenever there is nothing left to
        # insert -- a rename of a player-less group, or a removal that empties the set
        # -- because no write that violates the FK is staged. The read is the one thing
        # every save does, so it carries the assertion for all of them.
        #
        # It also locks the row, before any group_player row is touched. A group delete
        # locks the row first and then cascades to the player rows; an edit that held
        # those rows and reached the group row only through its replacement rows' FK
        # check would close a cycle with it, and PostgreSQL would abort one of the two
        # as a deadlock (a 500). With one order the later of the two waits instead: a
        # delete behind an edit deletes once the edit commits, and an edit behind a
        # delete finds no row here. ``key_share`` without ``read`` is FOR NO KEY UPDATE,
        # which conflicts with the delete's FOR UPDATE and with another edit's lock but
        # not with the FK check an attach makes on the row.
        row = await self._session.get(
            PlayerGroupModel,
            group.id.value,
            populate_existing=True,
            with_for_update={"key_share": True},
        )
        if row is None:
            raise GroupNotFoundError(str(group.id.value))
        row.name = group.name.value
        try:
            # Replace the player set wholesale (delete-then-insert): the in-memory
            # aggregate is the source of truth for the upsert/remove the caller made.
            # This execute autoflushes the name update above, so
            # uq_player_group_community_kind_name can surface here for a concurrent
            # rename racer.
            await self._session.execute(
                delete(GroupPlayerModel).where(
                    GroupPlayerModel.group_id == group.id.value
                )
            )
            for player in group.players:
                self._session.add(_player_model(group.id, player))
            # Flush the staged rows here rather than leaving them for whichever
            # autoflush the caller happens to trigger next, so a violation surfaces
            # where this method translates it.
            await self._session.flush()
        except IntegrityError as exc:
            translate_integrity_error(exc)
            raise

    async def delete(self, group_id: GroupId) -> None:
        # group_player and server_group rows cascade from the FK ON DELETE CASCADE.
        await self._session.execute(
            delete(PlayerGroupModel).where(PlayerGroupModel.id == group_id.value)
        )

    async def attach(self, group_id: GroupId, server_id: ServerId) -> None:
        # Ask PostgreSQL for the already-attached no-op rather than reading it first: a
        # read-then-stage would let two concurrent attaches of the same pair both pass
        # the check, and the loser would violate pk_server_group at the commit, which
        # has no typed error for it. ON CONFLICT DO NOTHING gives the loser a silent
        # success instead.
        #
        # Executing the INSERT here rather than staging it also puts the two FKs
        # on a statement this method owns, so a group or server deleted since the
        # use case's pre-read is reported as the not-found that pre-read raises
        # instead of surfacing at whatever the caller does next.
        stmt = (
            pg_insert(ServerGroupModel)
            .values(group_id=group_id.value, server_id=server_id.value)
            .on_conflict_do_nothing(constraint="pk_server_group")
        )
        try:
            await self._session.execute(stmt)
        except IntegrityError as exc:
            translate_integrity_error(exc)
            raise

    async def detach(self, group_id: GroupId, server_id: ServerId) -> bool:
        if not await self.is_attached(group_id, server_id):
            return False
        await self._session.execute(
            delete(ServerGroupModel).where(
                ServerGroupModel.group_id == group_id.value,
                ServerGroupModel.server_id == server_id.value,
            )
        )
        return True

    async def is_attached(self, group_id: GroupId, server_id: ServerId) -> bool:
        row = await self._session.get(
            ServerGroupModel, (group_id.value, server_id.value)
        )
        return row is not None

    async def lock_against_attach(
        self, community_id: CommunityId, group_id: GroupId
    ) -> None:
        # FOR UPDATE, the one row lock that conflicts with the FOR KEY SHARE an
        # attach's fk_server_group_group_id_player_group check takes on this row.
        # A weaker lock would let the attach's INSERT through. The community is
        # matched too (it never changes), so another community's group is left
        # unlocked.
        await self._session.execute(
            select(PlayerGroupModel.id)
            .where(
                PlayerGroupModel.id == group_id.value,
                PlayerGroupModel.community_id == community_id.value,
            )
            .with_for_update()
        )

    async def list_server_ids_for_group(self, group_id: GroupId) -> list[ServerId]:
        stmt = (
            select(ServerGroupModel.server_id)
            .where(ServerGroupModel.group_id == group_id.value)
            .order_by(ServerGroupModel.server_id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [ServerId(value) for value in rows]

    async def list_groups_for_server(self, server_id: ServerId) -> list[PlayerGroup]:
        rows = await self._attached_group_rows(server_id)
        return [await self._hydrate(row) for row in rows]

    async def list_groups_for_server_kind(
        self, server_id: ServerId, kind: GroupKind
    ) -> list[PlayerGroup]:
        rows = await self._attached_group_rows(server_id, kind=kind)
        return [await self._hydrate(row) for row in rows]

    async def mark_sync_pending(
        self, server_ids: list[ServerId], kind: GroupKind
    ) -> None:
        if not server_ids:
            return
        # Insert from the server rows themselves, key-share locked, rather than
        # from the ids: a server deleted since the caller listed its attachments
        # is then skipped instead of violating the FK, and one that exists cannot
        # be deleted under the INSERT. FOR KEY SHARE is enough for that. It still
        # waits for, and holds off, the observed-state writes (they lock the row
        # FOR UPDATE, see below) and an update of a unique column; a plain UPDATE
        # of the other columns (desired state, the assignment) goes through.
        #
        # DO UPDATE, not DO NOTHING: recording the mark again must change its
        # token, which is what lets the start that read the old one tell that a
        # newer change may be missing from the file it regenerated.
        servers = (
            select(
                ServerModel.id,
                literal(kind.value).label("kind"),
                literal(uuid.uuid4()).label("token"),
            )
            .where(ServerModel.id.in_([s.value for s in server_ids]))
            # Id order, the order the server repository's bulk state writes
            # lock rows in (FOR UPDATE, which this waits for), so a mark cannot
            # deadlock with one. Two changes marking the same servers share these
            # locks and upsert the marks in the same order.
            .order_by(ServerModel.id)
            .with_for_update(key_share=True, read=True)
        )
        stmt = pg_insert(ServerGroupSyncPendingModel).from_select(
            ["server_id", "kind", "token"], servers
        )
        await self._session.execute(
            stmt.on_conflict_do_update(
                constraint="pk_server_group_sync_pending",
                set_={"token": stmt.excluded.token, "sent_to_worker_id": None},
            )
        )

    async def list_sync_pending(self, server_id: ServerId) -> list[PendingGroupSync]:
        stmt = (
            select(ServerGroupSyncPendingModel.kind, ServerGroupSyncPendingModel.token)
            .where(ServerGroupSyncPendingModel.server_id == server_id.value)
            .order_by(ServerGroupSyncPendingModel.kind)
        )
        rows = (await self._session.execute(stmt)).all()
        return [PendingGroupSync(kind=GroupKind(k), token=t) for k, t in rows]

    async def clear_sync_pending(
        self, server_id: ServerId, applied: list[PendingGroupSync]
    ) -> None:
        for pending in applied:
            await self._session.execute(
                delete(ServerGroupSyncPendingModel).where(
                    ServerGroupSyncPendingModel.server_id == server_id.value,
                    ServerGroupSyncPendingModel.kind == pending.kind.value,
                    ServerGroupSyncPendingModel.token == pending.token,
                )
            )

    async def mark_unpublished(
        self,
        server_id: ServerId,
        kinds: Iterable[GroupKind],
        worker_id: WorkerId,
        generation: int | None,
    ) -> None:
        # From the server row, key-share locked, for the reasons
        # ``mark_sync_pending`` gives: a deleted server is skipped.
        for kind in sorted(set(kinds), key=lambda k: k.value):
            server = (
                select(
                    ServerModel.id,
                    literal(kind.value).label("kind"),
                    literal(uuid.uuid4()).label("token"),
                    literal(worker_id.value).label("worker_id"),
                    literal(generation, BigInteger).label("generation"),
                )
                .where(ServerModel.id == server_id.value)
                .with_for_update(key_share=True, read=True)
            )
            stmt = pg_insert(ServerGroupSyncUnpublishedModel).from_select(
                ["server_id", "kind", "token", "worker_id", "generation"], server
            )
            await self._session.execute(
                stmt.on_conflict_do_update(
                    constraint="pk_server_group_sync_unpublished",
                    set_={
                        "token": stmt.excluded.token,
                        "worker_id": stmt.excluded.worker_id,
                        "generation": stmt.excluded.generation,
                        "sent_to_worker_id": None,
                    },
                )
            )

    async def list_unpublished(self, server_id: ServerId) -> list[UnpublishedGroupFile]:
        stmt = (
            select(
                ServerGroupSyncUnpublishedModel.kind,
                ServerGroupSyncUnpublishedModel.token,
                ServerGroupSyncUnpublishedModel.worker_id,
                ServerGroupSyncUnpublishedModel.generation,
            )
            .where(ServerGroupSyncUnpublishedModel.server_id == server_id.value)
            .order_by(ServerGroupSyncUnpublishedModel.kind)
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            UnpublishedGroupFile(
                kind=GroupKind(k),
                token=t,
                worker_id=None if w is None else WorkerId(w),
                generation=g,
            )
            for k, t, w, g in rows
        ]

    async def hold_unpublished(
        self,
        server_id: ServerId,
        held: list[UnpublishedGroupFile],
        worker_id: WorkerId,
        generation: int | None,
    ) -> None:
        for record in held:
            await self._session.execute(
                update(ServerGroupSyncUnpublishedModel)
                .where(
                    ServerGroupSyncUnpublishedModel.server_id == server_id.value,
                    ServerGroupSyncUnpublishedModel.kind == record.kind.value,
                    ServerGroupSyncUnpublishedModel.token == record.token,
                )
                .values(
                    worker_id=worker_id.value,
                    generation=generation,
                    sent_to_worker_id=None,
                )
            )

    async def release_unpublished(self, server_id: ServerId) -> None:
        await self._session.execute(
            update(ServerGroupSyncUnpublishedModel)
            .where(ServerGroupSyncUnpublishedModel.server_id == server_id.value)
            .values(worker_id=None, generation=None)
        )

    async def clear_unpublished(
        self, server_id: ServerId, published: list[UnpublishedGroupFile]
    ) -> None:
        for record in published:
            await self._session.execute(
                delete(ServerGroupSyncUnpublishedModel).where(
                    ServerGroupSyncUnpublishedModel.server_id == server_id.value,
                    ServerGroupSyncUnpublishedModel.kind == record.kind.value,
                    ServerGroupSyncUnpublishedModel.token == record.token,
                )
            )

    async def record_unanswered_launch(
        self,
        server_id: ServerId,
        marks: list[PendingGroupSync],
        unpublished: list[UnpublishedGroupFile],
        worker_id: WorkerId,
    ) -> None:
        for pending in marks:
            await self._session.execute(
                update(ServerGroupSyncPendingModel)
                .where(
                    ServerGroupSyncPendingModel.server_id == server_id.value,
                    ServerGroupSyncPendingModel.kind == pending.kind.value,
                    ServerGroupSyncPendingModel.token == pending.token,
                )
                .values(sent_to_worker_id=worker_id.value)
            )
        for record in unpublished:
            await self._session.execute(
                update(ServerGroupSyncUnpublishedModel)
                .where(
                    ServerGroupSyncUnpublishedModel.server_id == server_id.value,
                    ServerGroupSyncUnpublishedModel.kind == record.kind.value,
                    ServerGroupSyncUnpublishedModel.token == record.token,
                )
                .values(sent_to_worker_id=worker_id.value)
            )

    async def resolve_unanswered_launch(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> None:
        sent = await self._session.execute(
            delete(ServerGroupSyncPendingModel)
            .where(
                ServerGroupSyncPendingModel.server_id == server_id.value,
                ServerGroupSyncPendingModel.sent_to_worker_id == worker_id.value,
            )
            .returning(ServerGroupSyncPendingModel.kind)
        )
        kinds = [GroupKind(kind) for kind in sent.scalars()]
        await self._session.execute(
            update(ServerGroupSyncUnpublishedModel)
            .where(
                ServerGroupSyncUnpublishedModel.server_id == server_id.value,
                ServerGroupSyncUnpublishedModel.sent_to_worker_id == worker_id.value,
            )
            .values(worker_id=worker_id.value, generation=None, sent_to_worker_id=None)
        )
        if kinds:
            await self.mark_unpublished(server_id, kinds, worker_id, None)

    async def _attached_group_rows(
        self, server_id: ServerId, *, kind: GroupKind | None = None
    ) -> list[PlayerGroupModel]:
        stmt = (
            select(PlayerGroupModel)
            .join(ServerGroupModel, ServerGroupModel.group_id == PlayerGroupModel.id)
            .where(ServerGroupModel.server_id == server_id.value)
            .order_by(PlayerGroupModel.id)
        )
        if kind is not None:
            stmt = stmt.where(PlayerGroupModel.kind == kind.value)
        return list((await self._session.execute(stmt)).scalars().all())

    async def _hydrate(self, row: PlayerGroupModel) -> PlayerGroup:
        # No ORDER BY: the aggregate puts its players in their listing order.
        stmt = select(GroupPlayerModel).where(GroupPlayerModel.group_id == row.id)
        player_rows = (await self._session.execute(stmt)).scalars().all()
        return PlayerGroup(
            id=GroupId(row.id),
            community_id=CommunityId(row.community_id),
            name=GroupName.stored(row.name),
            kind=GroupKind(row.kind),
            players=[Player(p.player_uuid, p.username) for p in player_rows],
        )


def _player_model(group_id: GroupId, player: Player) -> GroupPlayerModel:
    return GroupPlayerModel(
        id=uuid.uuid4(),
        group_id=group_id.value,
        player_uuid=player.uuid,
        username=player.username,
    )
