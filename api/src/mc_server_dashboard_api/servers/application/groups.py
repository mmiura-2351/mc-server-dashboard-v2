"""Player-group use cases: CRUD, player edits, attachment, and file sync.

These run after the route's authorization dependency admitted the caller. Groups
are community-scoped; a group of kind ``op`` feeds a server's ``ops.json`` and kind
``whitelist`` feeds ``whitelist.json``.

**Sync.** Any change that affects an attached server's player file (attach,
detach, a player added to or removed from an attached group) regenerates that
server's ``ops.json`` / ``whitelist.json`` through the :class:`FileStore` at-rest
write. Only a server at rest and released is written there. The file is the union
of every attached group of that kind, ordered by uuid, so it is byte-stable. With
no group of that kind attached the union is empty, which clears the file.

**Deferred sync.** A running or otherwise unsettled server cannot be written: the
Worker's live working set, and the final snapshot taken from it at stop, would
overwrite the authoritative copy. Every change therefore records, in its own
transaction, that each affected server's file is owed a regeneration
(:meth:`GroupRepository.mark_sync_pending`). A change to a group itself holds off
attaches of that group (:meth:`GroupRepository.lock_against_attach`), so the
servers it lists are all the servers it affects. It takes that lock BEFORE it
reads or writes anything of the group: a player edit that locked the group row
only after writing its player rows would deadlock with a delete, which holds the
group row and waits on those rows to cascade; and the save writes back the whole
group it read, so an edit that read it before another edit committed would undo
that edit. A delete that read the group before the lock would delete it a second
time.

The mark locks each affected server row, and a change that removes attachments
(a detach, a group delete) records it BEFORE it removes any: a server delete
locks the server row and then cascades to the server's attachments, so a change
that held an attachment and only then locked the server would deadlock with it.

What the launch paths do with the owed files:

- a start (operator or schedule), and the reconciler's placement of an unassigned
  server (``place_and_start``), regenerate the files of the marks in the store
  from the *current* union before the hydrate
  (:func:`regenerate_pending_group_files`). That write advances the working-set
  generation like any at-rest edit, so a Worker still holding the pre-edit scratch
  hydrates instead of booting it. A start that finds the store's file already
  current writes nothing, and may then run on the working set its Worker holds,
  which a stop whose final snapshot failed left. Either way it carries the owed
  files on the launch command, as the launches on the Worker below do, and the
  marks clear once the Worker answers that the launch succeeded;
- an in-place restart (``RestartServer``) and the reconciler's re-dispatch onto
  the Worker that still holds the server (``redispatch_start``) relaunch the
  Worker's own working set, which may be newer than the store. They write nothing
  to the store and force no hydrate: they carry the owed files on the launch
  command (:func:`render_pending_group_files`), and the Worker writes them into
  that working set before the process starts. Once the Worker answers that the
  launch succeeded, the marks clear and each marked file is recorded as
  unpublished, held by that Worker (:class:`UnpublishedGroupFile`);
- an instance of the server that its Worker already runs, which a start,
  placement or re-sent start finds when the Worker refuses its hydrate, or which
  the Worker reports running, is adopted by the write of ``running`` that clears
  the row's ``awaiting_hydrate``. The row does not record who set that mark, so
  the instance may be one that no launch of the store's working set started, whose
  snapshots publish its own files. So that write owes them again: the marks the
  start read, and every file a group manages
  (:func:`owe_group_files_of_adopted_instance`). A start kept on a Worker that may
  run such an instance owes nothing more: until the mark clears, nothing publishes
  from that Worker but an upload that passed the data plane's check before the
  mark was set, and a launch there that hydrates runs the store's files. A launch
  there that skips the hydrate clears the mark before its start, so a refusal of
  that start over a running instance adopts nothing and owes nothing.

**Unpublished files.** A file a launch wrote into a Worker's working set reaches
the store only with a snapshot of that set. Until one publishes, the store holds the
older copy, and a start hydrates it when a write at rest moved the store past the
Worker's set, when it starts on another Worker, or when the Worker lost the set. So
a launch carries an unpublished file as it carries a marked one, over any working
set that may not hold it, and no start writes it to the store, which would make a
start on that Worker hydrate over the newer set. The record names the Worker whose
set holds the file: a launch that reuses that set does not carry it, so the launch
keeps what the game changed in the file since (:meth:`OwedGroupFiles.carried`). A
snapshot that publishes clears the records that name its Worker: the stop's final
snapshot each of them, a snapshot of a running server the ones it read before it was
taken. A record that names no Worker stays, since the last launch that carried the
file may have been refused before it wrote it, until the ``running`` report of a
launch that hydrated, whose answer never came, names the Worker it went to. A start
drops the records of a snapshot whose answer the API never recorded, as the store's
stamp shows (:func:`drop_published_group_files`). So does an at-rest write of the
file while no group of its kind is attached.

The mark is what tells a file a group change made stale from one no group ever
managed. A server with no mark and no unpublished file keeps its ``ops.json`` /
``whitelist.json`` exactly as the game and the operator left them. A change that
removes a server's last group of a kind and writes the empty list at rest clears
that mark, and so does a Files write of the file at rest while no group of the
kind is attached (:func:`clear_marks_of_unmanaged_files`): a file saved after
either is the one the next start launches. So does such a change that finds the
store's file already empty and writes nothing, unless an unpublished file of the
kind is recorded. While a group of the kind is attached, only a launch clears the
mark.

A backup restore records the mark too, for each kind that has a group attached
when it runs, since it republishes the backup's files. It writes no file, so the
store holds the backup's copy until the next start regenerates it from the current
union. A kind with no group attached gets no mark from the restore, so unless an
earlier change's mark still stands it keeps the backup's file.

**Partial failure.** The file writes run after the DB commit and are best-effort
(:func:`_sync_servers_best_effort`): a failed server is logged and left stale
until its next start, which regenerates the file because the mark still stands.
An attach or detach writes its one server the same way: its change has committed
too, so failing the request would not take it back.

A group or server whose ``community_id`` differs from the path community is
reported not-found (:class:`GroupNotFoundError` / :class:`ServerNotFoundError`),
leaking no cross-community existence signal (FR-COMM-3).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.domain.control_plane import FileEdit
from mc_server_dashboard_api.servers.domain.errors import (
    FileIsADirectoryError,
    GroupAttachmentNotFoundError,
    GroupNameAlreadyExistsError,
    GroupNotFoundError,
    InvalidGroupKindError,
    LaunchFileIsADirectoryError,
    PlayerNotFoundError,
    ServerFileNotFoundError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.group_repository import GroupRepository
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    PendingGroupSync,
    Player,
    PlayerGroup,
    UnpublishedGroupFile,
    merge_players,
    render_ops_json,
    render_whitelist_json,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.player_directory import PlayerDirectory
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)

_logger = logging.getLogger(__name__)


def _parse_kind(kind: str) -> GroupKind:
    try:
        return GroupKind(kind)
    except ValueError as exc:
        raise InvalidGroupKindError(kind) from exc


async def _load_group(
    uow: UnitOfWork, community_id: CommunityId, group_id: GroupId
) -> PlayerGroup:
    group = await uow.groups.get_by_id(group_id)
    if group is None or group.community_id != community_id:
        raise GroupNotFoundError(str(group_id.value))
    return group


def _render(kind: GroupKind, players: list[Player]) -> bytes:
    entries = (
        render_ops_json(players)
        if kind is GroupKind.OP
        else render_whitelist_json(players)
    )
    # Stable JSON: indented + trailing newline, the conventional MC file shape.
    return (json.dumps(entries, indent=2) + "\n").encode("utf-8")


@dataclass(frozen=True)
class CreateGroup:
    """Create a community-scoped player group (group:manage)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, name: str, kind: str
    ) -> PlayerGroup:
        group_kind = _parse_kind(kind)
        group_name = GroupName(name)
        async with self.uow:
            existing = await self.uow.groups.get_by_community_kind_name(
                community_id, group_kind, group_name
            )
            if existing is not None:
                raise GroupNameAlreadyExistsError(group_name.value)
            group = PlayerGroup(
                id=GroupId.new(),
                community_id=community_id,
                name=group_name,
                kind=group_kind,
                players=[],
            )
            await self.uow.groups.add(group)
            await self.uow.commit()
        return group


@dataclass(frozen=True)
class ListGroups:
    """List every group in a community (group:read)."""

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId) -> list[PlayerGroup]:
        async with self.uow:
            return await self.uow.groups.list_for_community(community_id)


@dataclass(frozen=True)
class ReadGroup:
    """Read one group (group:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, group_id: GroupId
    ) -> PlayerGroup:
        async with self.uow:
            return await _load_group(self.uow, community_id, group_id)


@dataclass(frozen=True)
class RenameGroup:
    """Rename a group (group:manage)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, group_id: GroupId, name: str
    ) -> PlayerGroup:
        new_name = GroupName(name)
        async with self.uow:
            await self.uow.groups.lock_against_attach(community_id, group_id)
            group = await _load_group(self.uow, community_id, group_id)
            clash = await self.uow.groups.get_by_community_kind_name(
                community_id, group.kind, new_name
            )
            if clash is not None and clash.id != group.id:
                raise GroupNameAlreadyExistsError(new_name.value)
            group.name = new_name
            await self.uow.groups.save(group)
            await self.uow.commit()
        return group


@dataclass(frozen=True)
class DeleteGroup:
    """Delete a group and resync the servers it was attached to (group:manage).

    The attachments cascade away with the group row, so the use case lists the
    attached servers first and regenerates their files *without* this group's
    players: at once on the at-rest servers, and at its next start on a running
    one (the owed regeneration is recorded with the delete).
    """

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(self, *, community_id: CommunityId, group_id: GroupId) -> None:
        async with self.uow:
            await self.uow.groups.lock_against_attach(community_id, group_id)
            group = await _load_group(self.uow, community_id, group_id)
            server_ids = await self.uow.groups.list_server_ids_for_group(group_id)
            await self.uow.groups.mark_sync_pending(server_ids, group.kind)
            await self.uow.groups.delete(group_id)
            await self.uow.commit()
        # After the commit, so the merge excludes the deleted group.
        await _sync_servers_best_effort(
            self.uow,
            self.file_store,
            self.lifecycle_lock,
            community_id,
            server_ids,
            group_id,
            group.kind,
        )


@dataclass(frozen=True)
class AddPlayer:
    """Add/update a player in a group, then resync attached servers (group:manage)."""

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        group_id: GroupId,
        player_uuid: uuid.UUID,
        username: str,
    ) -> PlayerGroup:
        player = Player(player_uuid, username)
        async with self.uow:
            await self.uow.groups.lock_against_attach(community_id, group_id)
            group = await _load_group(self.uow, community_id, group_id)
            group.upsert_player(player)
            await self.uow.groups.save(group)
            server_ids = await self.uow.groups.list_server_ids_for_group(group_id)
            await self.uow.groups.mark_sync_pending(server_ids, group.kind)
            await self.uow.commit()
        await _sync_servers_best_effort(
            self.uow,
            self.file_store,
            self.lifecycle_lock,
            community_id,
            server_ids,
            group_id,
            group.kind,
        )
        return group


@dataclass(frozen=True)
class RemovePlayer:
    """Remove a player from a group, then resync attached servers (group:manage)."""

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        group_id: GroupId,
        player_uuid: uuid.UUID,
    ) -> PlayerGroup:
        async with self.uow:
            await self.uow.groups.lock_against_attach(community_id, group_id)
            group = await _load_group(self.uow, community_id, group_id)
            group.remove_player(player_uuid)
            await self.uow.groups.save(group)
            server_ids = await self.uow.groups.list_server_ids_for_group(group_id)
            await self.uow.groups.mark_sync_pending(server_ids, group.kind)
            await self.uow.commit()
        await _sync_servers_best_effort(
            self.uow,
            self.file_store,
            self.lifecycle_lock,
            community_id,
            server_ids,
            group_id,
            group.kind,
        )
        return group


@dataclass(frozen=True)
class AttachGroup:
    """Attach a group to a server and sync that server's file (group:manage)."""

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self, *, community_id: CommunityId, group_id: GroupId, server_id: ServerId
    ) -> None:
        async with self.uow:
            group = await _load_group(self.uow, community_id, group_id)
            await load_server(self.uow, community_id, server_id)
            await self.uow.groups.attach(group_id, server_id)
            await self.uow.groups.mark_sync_pending([server_id], group.kind)
            await self.uow.commit()
        await _sync_servers_best_effort(
            self.uow,
            self.file_store,
            self.lifecycle_lock,
            community_id,
            [server_id],
            group_id,
            group.kind,
        )


@dataclass(frozen=True)
class DetachGroup:
    """Detach a group from a server and sync that server's file (group:manage)."""

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self, *, community_id: CommunityId, group_id: GroupId, server_id: ServerId
    ) -> None:
        async with self.uow:
            group = await _load_group(self.uow, community_id, group_id)
            await load_server(self.uow, community_id, server_id)
            await self.uow.groups.mark_sync_pending([server_id], group.kind)
            removed = await self.uow.groups.detach(group_id, server_id)
            if not removed:
                raise GroupAttachmentNotFoundError(str(group_id.value))
            await self.uow.commit()
        await _sync_servers_best_effort(
            self.uow,
            self.file_store,
            self.lifecycle_lock,
            community_id,
            [server_id],
            group_id,
            group.kind,
        )


@dataclass(frozen=True)
class ListServerGroups:
    """List the groups attached to a server (group:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[PlayerGroup]:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            return await self.uow.groups.list_groups_for_server(server_id)


@dataclass(frozen=True)
class ListGroupServers:
    """List the ids of servers a group is attached to (group:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, group_id: GroupId
    ) -> list[ServerId]:
        async with self.uow:
            await _load_group(self.uow, community_id, group_id)
            return await self.uow.groups.list_server_ids_for_group(group_id)


@dataclass(frozen=True)
class LookUpPlayer:
    """Find the Java Edition account that has a username (group:manage).

    A read for the add-player form: it opens no unit of work and takes no lock,
    so the outbound lookup never runs inside a group transaction. ``AddPlayer``
    then stores whatever pair the operator adds.
    """

    directory: PlayerDirectory

    async def __call__(self, *, name: str) -> Player:
        player = await self.directory.find_java_player(name)
        if player is None:
            raise PlayerNotFoundError(name)
        return player


async def _sync_servers_best_effort(
    uow: UnitOfWork,
    file_store: FileStore,
    lifecycle_lock: LifecycleLock,
    community_id: CommunityId,
    server_ids: list[ServerId],
    group_id: GroupId,
    kind: GroupKind,
) -> None:
    """Resync the servers a change affects, continuing past any single failure.

    The DB change is already committed. A failed write is WARN-logged and the loop
    continues, so one bad server does not strand the others. The failed server is
    left stale until its next start, which regenerates the file because the
    regeneration is still recorded as owed. Re-attaching the group to that server,
    or editing the group again, repairs it sooner.
    """

    for server_id in server_ids:
        try:
            await _sync_server_file(
                uow, file_store, lifecycle_lock, community_id, server_id, kind
            )
        except Exception:
            _logger.warning(
                "group file sync failed for one server; any other servers "
                "still synced, this one is left stale until its next start or "
                "until the sync is re-triggered (re-attach or edit the group)",
                extra={
                    "server_id": str(server_id.value),
                    "group_id": str(group_id.value),
                },
                exc_info=True,
            )


async def _sync_server_file(
    uow: UnitOfWork,
    file_store: FileStore,
    lifecycle_lock: LifecycleLock,
    community_id: CommunityId,
    server_id: ServerId,
    kind: GroupKind,
) -> None:
    """Regenerate one server's ops.json / whitelist.json from its attached groups.

    Only quiescent servers are written: a running/unsettled server is skipped
    here, and so is one at rest that a stop still holds for its final snapshot,
    which would publish over the write. The regeneration its change recorded as
    owed is made by the server's next start
    (:func:`regenerate_pending_group_files`) or restart of any kind
    (:func:`render_pending_group_files`). The file is the union of every attached
    group of ``kind``, ordered by uuid. A file whose bytes already equal it is not
    rewritten.

    While a group of ``kind`` is still attached, a successful write leaves the mark
    standing: a launch clears it, and a start writes nothing when it finds the file
    already current. Once none is, the file holds the empty list it is owed and no
    group manages it any more, so the mark is cleared
    (:func:`clear_marks_of_unmanaged_files`), whether or not the file had to be
    written. When nothing was written and a launch wrote the file into a Worker's
    working set only (:class:`UnpublishedGroupFile`), the mark stays: a start that
    skips its hydrate on that Worker would otherwise run the Worker's copy.

    The per-server lifecycle lock is held across the at-rest check and the Storage
    write, so a concurrent ``StartServer`` cannot flip desired=running between
    them.
    """

    async with lifecycle_lock.hold(server_id) as lock:
        async with uow:
            server = await uow.servers.get_by_id(server_id)
            if server is None or server.community_id != community_id:
                return
            quiescent = server.is_quiescent()
            groups = await uow.groups.list_groups_for_server_kind(server_id, kind)
        if not quiescent:
            return
        content = _render(kind, merge_players(groups))
        try:
            current: bytes | None = await file_store.read_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=kind.target_file,
            )
        except ServerFileNotFoundError:
            current = None
        landed = current != content
        if landed:
            # The at-rest write relies on the lifecycle lock.
            await lock.ensure_held()
            # ops.json or whitelist.json: a fixed root name the member-name rule
            # admits, so this write does not ask it.
            await file_store.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=kind.target_file,
                content=content,
            )
        if not groups:
            await clear_marks_of_unmanaged_files(
                uow, server_id, [kind.target_file], landed=landed
            )


async def clear_marks_of_unmanaged_files(
    uow: UnitOfWork, server_id: ServerId, written: Iterable[str], *, landed: bool = True
) -> None:
    """Clear the marks of the player files just written at rest that no group manages.

    ``written`` holds the paths an at-rest write has just landed, with the caller
    still holding the server's lifecycle lock: the group sync's write of the empty
    list once a kind's last group is gone, and a Files save, upload, rollback or
    rename onto the file. A root ``ops.json`` / ``whitelist.json`` among them, whose
    kind has no group attached, now holds what the next start is to launch, so the
    regeneration it was owed is dropped, and so is the record of a copy a launch
    wrote into a Worker's working set only: the write moved the store past that
    set, so every start hydrates. One with a group attached keeps both: the next
    start regenerates it.

    ``landed`` is ``False`` for a group sync that found the file already holding
    the empty list and wrote nothing. The regeneration is dropped all the same,
    unless a launch wrote the file into a Worker's working set and no snapshot has
    published it: the store did not move, so a start on that Worker may skip its
    hydrate and run that copy, and only a marked file rides such a start
    (:meth:`OwedGroupFiles.carried`). The mark and the record then both stay.

    The marks are read BEFORE the groups and cleared only while they carry the token
    read, as :func:`render_pending_group_files` does, so an attach committed meanwhile
    keeps its own.
    """

    paths = {str(PurePosixPath(path)) for path in written}
    kinds = {kind for kind in GroupKind if kind.target_file in paths}
    if not kinds:
        return
    async with uow:
        marks = [
            mark
            for mark in await uow.groups.list_sync_pending(server_id)
            if mark.kind in kinds
        ]
        unpublished = [
            record
            for record in await uow.groups.list_unpublished(server_id)
            if record.kind in kinds
        ]
        if not landed:
            # Nothing moved the store past a Worker's copy: keep what owes it.
            kept = {record.kind for record in unpublished}
            marks = [mark for mark in marks if mark.kind not in kept]
            unpublished = []
        unmanaged = {
            kind
            for kind in {mark.kind for mark in marks}
            | {record.kind for record in unpublished}
            if not await uow.groups.list_groups_for_server_kind(server_id, kind)
        }
        if unmanaged:
            await uow.groups.clear_sync_pending(
                server_id, [mark for mark in marks if mark.kind in unmanaged]
            )
            await uow.groups.clear_unpublished(
                server_id,
                [record for record in unpublished if record.kind in unmanaged],
            )
            await uow.commit()


async def drop_published_group_files(
    uow: UnitOfWork,
    store_generation: StoreGenerationReader,
    *,
    community_id: CommunityId,
    server_id: ServerId,
) -> None:
    """Drop the records of the player files a snapshot of their holder published.

    Run inside the caller's unit of work, by a start before it reads what it owes
    and before it writes anything to the store. A snapshot of the holder's working
    set that published while nobody recorded its answer leaves the record: the
    answer was lost, or it reached a release that found the row released already,
    or a retry that found the working set gone. The store's stamp still says it. A
    publish from the holder above the record's generation took a set packed after
    the launch that named it, which holds the file, so the store holds it once that
    publish's commit flipped the store to it, and carrying the file would write the
    group list over what the game changed since
    (:meth:`UnpublishedGroupFile.published_in`). A commit whose flip failed stamps
    the holder over the working set from before, and drops nothing.
    The stamp is read only for a record that names a holder and a generation. The
    clear is token-guarded, as every clear is.

    The drop commits at once, so the caller must have staged nothing before it.
    The caller's store write after it names the API as the store's publisher, so a
    start that fails after that write could not take the decision again, and the
    next start would carry the file.
    """

    named = [
        record
        for record in await uow.groups.list_unpublished(server_id)
        if record.worker_id is not None and record.generation is not None
    ]
    if not named:
        return
    store = await store_generation.current_stamp(
        community_id=community_id, server_id=server_id
    )
    published = [record for record in named if record.published_in(store)]
    if published:
        await uow.groups.clear_unpublished(server_id, published)
        await uow.commit()


async def owe_group_files_of_adopted_instance(
    groups: GroupRepository,
    server_id: ServerId,
    read: Iterable[PendingGroupSync] = (),
) -> None:
    """Owe again the player files of an instance of ``server_id`` it adopts.

    Run inside the caller's unit of work, for the write of ``running`` that clears
    the server's ``awaiting_hydrate``: in that write's transaction for a start,
    placement or re-sent start whose hydrate the Worker refused because it runs the
    server, and in the transaction after it for the Worker's ``running`` report. The
    server does not record who set the mark that write clears, so the instance may
    be one that no launch of the store's working set started. Such an instance keeps
    its own working set, and its snapshots publish that set's player files over the
    store. The server's own instance, when a re-sent start that hydrates has marked
    the server again, is owed them too, which costs what the game changed in them.
    So two sets of files are owed: those of the marks the caller read (``read``),
    and every file a group manages, since the launch of another instance may have
    cleared a mark this one never applied. A file no group manages is left as the
    game left it. That includes one whose last group was detached or deleted, once
    the mark that change left is cleared: by its own write at rest, by a Files write
    of the file, or by the launch of another instance.

    A start that keeps a Worker which may run an instance owes nothing more until
    then. While the mark stands, nothing publishes from that Worker but an upload
    that passed the data plane's check before the mark was set, and a start there
    that hydrates launches the store's files as the last snapshot published them,
    with what the game changed in them. One that skips the hydrate clears the mark
    before its start, so a refusal of that start over a running instance adopts
    nothing and does not come here.
    """

    attached = await groups.list_groups_for_server(server_id)
    owed = {mark.kind for mark in read}
    owed |= {group.kind for group in attached}
    for kind in GroupKind:
        if kind in owed:
            await groups.mark_sync_pending([server_id], kind)


@dataclass(frozen=True)
class OwedGroupFiles:
    """The player files a launch of one server owes, read in one unit of work.

    ``marks`` are the group changes the store does not hold yet
    (:class:`PendingGroupSync`). ``unpublished`` are the files a launch wrote into
    a Worker's working set that no snapshot has published
    (:class:`UnpublishedGroupFile`). ``kinds`` are the kinds of both, and
    ``edits[i]`` is the file of ``kinds[i]``: the current union of the server's
    attached groups of that kind.
    """

    marks: list[PendingGroupSync]
    unpublished: list[UnpublishedGroupFile]
    kinds: list[GroupKind]
    edits: list[FileEdit]

    def carried(self, worker_id: WorkerId, *, hydrates: bool) -> list[FileEdit]:
        """The files a launch on ``worker_id`` carries, for it to write first.

        Every owed file, but one that is only unpublished when the launch reuses
        the working set ``worker_id`` holds and its record names that Worker: that
        set holds the file as the last launch there wrote or kept it, with whatever
        the game changed since, such as an operator added with ``/op``. A group
        change made while a Worker holds the server leaves a mark, which only the
        success of a launch carrying it clears, and one made at rest that leaves no
        mark writes the store, which makes every start hydrate. A launch that
        hydrates carries every owed file: the store holds an older copy.
        """

        if hydrates:
            return list(self.edits)
        kept = {
            record.kind for record in self.unpublished if record.worker_id == worker_id
        } - {mark.kind for mark in self.marks}
        return [
            edit
            for kind, edit in zip(self.kinds, self.edits, strict=True)
            if kind not in kept
        ]


async def render_pending_group_files(
    uow: UnitOfWork, server_id: ServerId
) -> OwedGroupFiles:
    """Render the files ``server_id`` is owed, and the marks they answer.

    Run inside the caller's unit of work. A kind is owed while it has a mark, or
    while a launch wrote its file into a Worker's working set and no snapshot has
    published it: the store holds an older copy, which a hydrate would launch. Each
    file is the current union of the server's attached groups of its kind. The
    caller clears the marks once the file has reached the working set the server
    launches.

    The marks are read BEFORE the groups. A change that commits after that read
    re-records its mark with a new token, so the caller's clear leaves it standing
    whether or not this render happened to see the change; reading the groups
    first would let a change slip in between and be cleared unapplied.
    """

    marks = await uow.groups.list_sync_pending(server_id)
    unpublished: list[UnpublishedGroupFile] = await uow.groups.list_unpublished(
        server_id
    )
    kinds = sorted(
        {mark.kind for mark in marks} | {record.kind for record in unpublished},
        key=lambda kind: kind.value,
    )
    edits = []
    for kind in kinds:
        groups = await uow.groups.list_groups_for_server_kind(server_id, kind)
        edits.append(
            FileEdit(
                rel_path=kind.target_file,
                content=_render(kind, merge_players(groups)),
            )
        )
    return OwedGroupFiles(
        marks=marks, unpublished=unpublished, kinds=kinds, edits=edits
    )


async def regenerate_pending_group_files(
    uow: UnitOfWork,
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
) -> OwedGroupFiles:
    """Regenerate the files ``server_id``'s marks owe; return what a launch owes.

    The start-time half of the deferred sync. ``StartServer`` calls it inside its
    own transaction, under the lifecycle lock, for a stopped and unassigned
    server: the final snapshot of the previous run has settled by then, so the
    write lands on the working set the launch will hydrate and nothing publishes
    over it afterwards. The caller clears the returned marks once the Worker
    answers that the launch succeeded. The files are rendered as
    :func:`render_pending_group_files` says, and returned as it returns them.

    Only the files of a mark are written. A file owed because a launch wrote it
    into a Worker's working set only is not: that set may be newer than the store,
    as one a stop whose final snapshot failed leaves, and a write would move the
    store past it, so a start there would hydrate over it and roll the world back.

    A file whose bytes are already the current union is not rewritten: an edit
    made at rest was written then, and a second identical write would advance the
    generation and retain a duplicate version for nothing. The store's file says
    nothing of the working set a Worker holds, though, so the launch carries the
    returned files, for the Worker to write into the working set it runs, hydrated
    or held, as :meth:`OwedGroupFiles.carried` says.

    A storage failure raises :class:`WorkingSetSeedFailedError`, so the start
    fails rather than launching with a file known to be stale. A directory at the
    file's name raises :class:`LaunchFileIsADirectoryError` instead, since no
    retry clears it.
    """

    owed = await render_pending_group_files(uow, server_id)
    marked = {mark.kind for mark in owed.marks}
    for kind, edit in zip(owed.kinds, owed.edits, strict=True):
        if kind not in marked:
            continue
        try:
            try:
                current: bytes | None = await file_store.read_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=edit.rel_path,
                )
            except ServerFileNotFoundError:
                current = None
            if current != edit.content:
                # ops.json or whitelist.json: a fixed root name the member-name rule
                # admits, so this write does not ask it.
                await file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=edit.rel_path,
                    content=edit.content,
                )
        except FileIsADirectoryError as exc:
            raise LaunchFileIsADirectoryError(str(server_id.value)) from exc
        except Exception as exc:
            _logger.warning(
                "regenerating a group-derived player file before start failed; "
                "the start is refused rather than launched with a stale file",
                extra={
                    "server_id": str(server_id.value),
                    "file": edit.rel_path,
                },
                exc_info=True,
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
    return owed
