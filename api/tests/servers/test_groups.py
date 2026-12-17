"""Use-case tests for player groups against in-memory fakes (issue #276).

Covers CRUD, the per-community/kind name-uniqueness rule, cross-community
not-found, player upsert/remove, attach/detach, and the file-sync posture: an
at-rest attached server gets its ops.json / whitelist.json regenerated (exact MC
schema, union-merge by uuid), while a running server is left pending.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path
from typing import BinaryIO

import pytest

from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application.groups import (
    AddPlayer,
    AttachGroup,
    CreateGroup,
    DeleteGroup,
    DetachGroup,
    ListGroups,
    ListGroupServers,
    ListServerGroups,
    ReadGroup,
    RemovePlayer,
    RenameGroup,
    regenerate_pending_group_files,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    GroupAttachmentNotFoundError,
    GroupNameAlreadyExistsError,
    GroupNotFoundError,
    InvalidGroupKindError,
    ServerNotFoundError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileVersion, VersionOrigin
from mc_server_dashboard_api.servers.domain.groups import (
    DEFAULT_OP_LEVEL,
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import FakeFileStore, FakeUnitOfWork

_NOW = dt.datetime(2026, 6, 5, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())
_OTHER_COMMUNITY = CommunityId(uuid.uuid4())


def _server(
    *,
    community: CommunityId = _COMMUNITY,
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=community,
        name=ServerName("srv"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=desired,
        observed_state=observed,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _seed_group(
    uow: FakeUnitOfWork,
    *,
    community: CommunityId = _COMMUNITY,
    kind: GroupKind = GroupKind.OP,
    players: list[Player] | None = None,
) -> PlayerGroup:
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=community,
        name=GroupName("admins"),
        kind=kind,
        players=players or [],
    )
    uow.groups.seed(group)
    return group


async def test_create_group_persists_and_commits() -> None:
    uow = FakeUnitOfWork()
    group = await CreateGroup(uow=uow)(community_id=_COMMUNITY, name="ops", kind="op")
    assert group.kind is GroupKind.OP
    assert uow.commits == 1
    assert await uow.groups.get_by_id(group.id) is not None


async def test_create_group_rejects_unknown_kind() -> None:
    with pytest.raises(InvalidGroupKindError):
        await CreateGroup(uow=FakeUnitOfWork())(
            community_id=_COMMUNITY, name="ops", kind="banned"
        )


async def test_create_group_rejects_duplicate_name_within_kind() -> None:
    uow = FakeUnitOfWork()
    _seed_group(uow, kind=GroupKind.OP)
    with pytest.raises(GroupNameAlreadyExistsError):
        await CreateGroup(uow=uow)(community_id=_COMMUNITY, name="admins", kind="op")


async def test_same_name_different_kind_is_allowed() -> None:
    uow = FakeUnitOfWork()
    _seed_group(uow, kind=GroupKind.OP)
    group = await CreateGroup(uow=uow)(
        community_id=_COMMUNITY, name="admins", kind="whitelist"
    )
    assert group.kind is GroupKind.WHITELIST


async def test_read_group_cross_community_is_not_found() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow, community=_OTHER_COMMUNITY)
    with pytest.raises(GroupNotFoundError):
        await ReadGroup(uow=uow)(community_id=_COMMUNITY, group_id=group.id)


async def test_list_groups_scopes_to_community() -> None:
    uow = FakeUnitOfWork()
    _seed_group(uow, community=_COMMUNITY)
    _seed_group(uow, community=_OTHER_COMMUNITY)
    groups = await ListGroups(uow=uow)(community_id=_COMMUNITY)
    assert len(groups) == 1


async def test_rename_group_rejects_clashing_name() -> None:
    uow = FakeUnitOfWork()
    a = _seed_group(uow, kind=GroupKind.OP)
    # Second group of the same kind named "mods".
    b = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("mods"),
        kind=GroupKind.OP,
        players=[],
    )
    uow.groups.seed(b)
    with pytest.raises(GroupNameAlreadyExistsError):
        await RenameGroup(uow=uow)(
            community_id=_COMMUNITY, group_id=b.id, name="admins"
        )
    assert a.name.value == "admins"


async def test_add_player_upserts_username() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow)
    pid = uuid.uuid4()
    await AddPlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid, username="alice"
    )
    updated = await AddPlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid, username="alice2"
    )
    assert [(p.uuid, p.username) for p in updated.players] == [(pid, "alice2")]


async def test_remove_player() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group = _seed_group(uow, players=[Player(pid, "alice")])
    updated = await RemovePlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid
    )
    assert updated.players == []


async def test_attach_requires_existing_server_in_community() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow)
    foreign = _server(community=_OTHER_COMMUNITY)
    uow.servers.seed(foreign)
    with pytest.raises(ServerNotFoundError):
        await AttachGroup(uow=uow, file_store=FakeFileStore())(
            community_id=_COMMUNITY, group_id=group.id, server_id=foreign.id
        )


async def test_detach_unattached_is_not_found() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow)
    server = _server()
    uow.servers.seed(server)
    with pytest.raises(GroupAttachmentNotFoundError):
        await DetachGroup(uow=uow, file_store=FakeFileStore())(
            community_id=_COMMUNITY, group_id=group.id, server_id=server.id
        )


async def test_attach_op_group_writes_ops_json_for_at_rest_server() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group = _seed_group(uow, kind=GroupKind.OP, players=[Player(pid, "alice")])
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    assert "ops.json" in fs.files
    written = json.loads(fs.files["ops.json"])
    assert written == [
        {
            "uuid": str(pid),
            "name": "alice",
            "level": DEFAULT_OP_LEVEL,
            "bypassesPlayerLimit": False,
        }
    ]


async def test_attach_whitelist_group_writes_whitelist_json() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group = _seed_group(uow, kind=GroupKind.WHITELIST, players=[Player(pid, "bob")])
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    assert json.loads(fs.files["whitelist.json"]) == [{"uuid": str(pid), "name": "bob"}]


async def test_running_server_is_left_pending() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow, kind=GroupKind.OP, players=[Player(uuid.uuid4(), "a")])
    server = _server(desired=DesiredState.RUNNING, observed=ObservedState.RUNNING)
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    # No at-rest write: the Worker's live copy, and the final snapshot taken from
    # it, would overwrite one. The regeneration is recorded as owed instead and
    # the server's next start makes it (issue #3223).
    assert fs.files == {}
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def _running_server_with_op(
    uow: FakeUnitOfWork, pid: uuid.UUID
) -> tuple[PlayerGroup, Server]:
    """An OP group holding ``pid``, attached to a running server, nothing owed."""

    group = _seed_group(uow, kind=GroupKind.OP, players=[Player(pid, "alice")])
    server = _server(desired=DesiredState.RUNNING, observed=ObservedState.RUNNING)
    uow.servers.seed(server)
    await uow.groups.attach(group.id, server.id)
    return group, server


async def test_remove_player_on_a_running_server_is_recorded_as_owed() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group, server = await _running_server_with_op(uow, pid)
    await RemovePlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid
    )
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_add_player_on_a_running_server_is_recorded_as_owed() -> None:
    uow = FakeUnitOfWork()
    group, server = await _running_server_with_op(uow, uuid.uuid4())
    await AddPlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY,
        group_id=group.id,
        player_uuid=uuid.uuid4(),
        username="bob",
    )
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_detach_from_a_running_server_is_recorded_as_owed() -> None:
    uow = FakeUnitOfWork()
    group, server = await _running_server_with_op(uow, uuid.uuid4())
    await DetachGroup(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_delete_group_on_a_running_server_is_recorded_as_owed() -> None:
    uow = FakeUnitOfWork()
    group, server = await _running_server_with_op(uow, uuid.uuid4())
    await DeleteGroup(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id
    )
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_failed_at_rest_write_stays_owed() -> None:
    # The at-rest write is best-effort across servers; the mark is what makes the
    # one that failed converge at that server's next start anyway.
    uow = FakeUnitOfWork()
    group = _seed_group(uow, kind=GroupKind.OP)
    server = _server()
    uow.servers.seed(server)
    await uow.groups.attach(group.id, server.id)
    await AddPlayer(uow=uow, file_store=FakeFileStore(fail_write=True))(
        community_id=_COMMUNITY,
        group_id=group.id,
        player_uuid=uuid.uuid4(),
        username="alice",
    )
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


# --- regenerating the owed files (the start-time half, issue #3223) ----------


async def test_regenerate_writes_the_current_union_of_each_owed_kind() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group, server = await _running_server_with_op(uow, pid)
    fs = FakeFileStore()
    fs.files["ops.json"] = b'[{"uuid": "stale"}]'
    fs.files["whitelist.json"] = b'[{"uuid": "hand-managed"}]'
    await RemovePlayer(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid
    )

    applied = await regenerate_pending_group_files(
        uow, fs, community_id=_COMMUNITY, server_id=server.id
    )

    assert json.loads(fs.files["ops.json"]) == []
    # Nothing is owed for the whitelist, so the file nobody manages through a
    # group is left exactly as it is.
    assert fs.files["whitelist.json"] == b'[{"uuid": "hand-managed"}]'
    assert applied == await uow.groups.list_sync_pending(server.id)


async def test_regenerate_covers_a_group_deleted_while_running() -> None:
    uow = FakeUnitOfWork()
    group, server = await _running_server_with_op(uow, uuid.uuid4())
    fs = FakeFileStore()
    fs.files["ops.json"] = b'[{"uuid": "stale"}]'
    await DeleteGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id
    )

    await regenerate_pending_group_files(
        uow, fs, community_id=_COMMUNITY, server_id=server.id
    )

    assert json.loads(fs.files["ops.json"]) == []


async def test_regenerate_skips_the_write_when_the_file_is_already_current() -> None:
    # An edit made at rest was written then; rewriting the same bytes at start
    # would advance the generation and retain a duplicate version for nothing.
    uow = FakeUnitOfWork()
    group = _seed_group(uow, players=[Player(uuid.uuid4(), "alice")])
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    fs.writes.clear()

    await regenerate_pending_group_files(
        uow, fs, community_id=_COMMUNITY, server_id=server.id
    )

    assert fs.writes == []


async def test_regenerate_with_nothing_owed_touches_no_file() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    applied = await regenerate_pending_group_files(
        uow, fs, community_id=_COMMUNITY, server_id=server.id
    )

    assert applied == []
    assert fs.files == {}


async def test_regenerate_reports_a_storage_failure_as_a_seed_failure() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group, server = await _running_server_with_op(uow, pid)
    await RemovePlayer(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid
    )

    with pytest.raises(WorkingSetSeedFailedError):
        await regenerate_pending_group_files(
            uow,
            FakeFileStore(fail_write=True),
            community_id=_COMMUNITY,
            server_id=server.id,
        )


async def test_two_attached_op_groups_union_merge_by_uuid() -> None:
    uow = FakeUnitOfWork()
    u1 = uuid.UUID("00000000-0000-0000-0000-000000000002")
    u2 = uuid.UUID("00000000-0000-0000-0000-000000000001")
    g1 = _seed_group(uow, kind=GroupKind.OP, players=[Player(u1, "two")])
    g2 = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("mods"),
        kind=GroupKind.OP,
        players=[Player(u2, "one"), Player(u1, "dup")],
    )
    uow.groups.seed(g2)
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=g1.id, server_id=server.id
    )
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=g2.id, server_id=server.id
    )
    entries = json.loads(fs.files["ops.json"])
    # Deduplicated by uuid (u1 appears once despite being in both groups), sorted
    # by uuid string (u2 < u1). The username on the deduped uuid is whichever
    # group sorts first — deterministic given the by-id group order, not asserted
    # here (either "two" or "dup" is acceptable; first-wins is documented).
    assert [e["uuid"] for e in entries] == [str(u2), str(u1)]


async def test_remove_player_resyncs_attached_server() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group = _seed_group(uow, kind=GroupKind.OP, players=[Player(pid, "alice")])
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    await RemovePlayer(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=pid
    )
    assert json.loads(fs.files["ops.json"]) == []


async def test_delete_group_resyncs_previously_attached_server() -> None:
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    group = _seed_group(uow, kind=GroupKind.OP, players=[Player(pid, "alice")])
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    await AttachGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    await DeleteGroup(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=group.id
    )
    assert json.loads(fs.files["ops.json"]) == []
    assert await uow.groups.get_by_id(group.id) is None


async def test_at_rest_change_that_leaves_the_file_unchanged_writes_nothing(
    tmp_path: Path,
) -> None:
    # Adding a player another attached group already holds leaves the union as
    # it was. Rewriting the same bytes would retain a duplicate version and
    # advance the generation, which makes the next start hydrate (issue #4756).
    uow = FakeUnitOfWork()
    pid = uuid.uuid4()
    admins = _seed_group(uow, players=[Player(pid, "alice")])
    mods = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("mods"),
        kind=GroupKind.OP,
        players=[],
    )
    uow.groups.seed(mods)
    server = _server()
    uow.servers.seed(server)
    storage = FsStorage(tmp_path)
    fs = StorageFileStoreAdapter(storage=storage)
    for group in (admins, mods):
        await AttachGroup(uow=uow, file_store=fs)(
            community_id=_COMMUNITY, group_id=group.id, server_id=server.id
        )

    async def state() -> tuple[bytes, list[FileVersion], int]:
        return (
            await fs.read_file(
                community_id=_COMMUNITY, server_id=server.id, rel_path="ops.json"
            ),
            await fs.list_versions(
                community_id=_COMMUNITY, server_id=server.id, rel_path="ops.json"
            ),
            await storage.current_generation(
                StorageCommunityId(_COMMUNITY.value),
                StorageServerId(server.id.value),
            ),
        )

    before = await state()

    await AddPlayer(uow=uow, file_store=fs)(
        community_id=_COMMUNITY, group_id=mods.id, player_uuid=pid, username="alice"
    )

    assert await state() == before


class _MiddleFailFileStore(FakeFileStore):
    """File store that raises only for one server id, recording per-server writes.

    Drives the multi-server partial-failure posture: the middle server's write
    fails while the other two succeed.
    """

    def __init__(self, fail_for: ServerId) -> None:
        super().__init__()
        self._fail_for = fail_for
        self.written_servers: list[ServerId] = []

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
    ) -> None:
        if server_id == self._fail_for:
            raise RuntimeError("forced storage write failure")
        self.written_servers.append(server_id)


async def test_add_player_continues_past_one_failing_server(
    caplog: pytest.LogCaptureFixture,
) -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow, kind=GroupKind.OP)
    # Three at-rest servers; the sync visits them sorted by uuid string, so the
    # middle id by that order is the one whose write fails.
    servers = [_server() for _ in range(3)]
    for server in servers:
        uow.servers.seed(server)
        await uow.groups.attach(group.id, server.id)
    middle = sorted(servers, key=lambda s: str(s.id.value))[1]
    fs = _MiddleFailFileStore(fail_for=middle.id)

    with caplog.at_level("WARNING"):
        await AddPlayer(uow=uow, file_store=fs)(
            community_id=_COMMUNITY,
            group_id=group.id,
            player_uuid=uuid.uuid4(),
            username="alice",
        )

    # The other two servers were synced; no raise despite the middle failure.
    synced = {s.value for s in fs.written_servers}
    assert synced == {s.id.value for s in servers if s.id != middle.id}
    # Exactly one WARN names the failed server and the group.
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert getattr(warnings[0], "server_id") == str(middle.id.value)
    assert getattr(warnings[0], "group_id") == str(group.id.value)


async def test_list_server_groups_and_group_servers() -> None:
    uow = FakeUnitOfWork()
    group = _seed_group(uow)
    server = _server()
    uow.servers.seed(server)
    await AttachGroup(uow=uow, file_store=FakeFileStore())(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    server_groups = await ListServerGroups(uow=uow)(
        community_id=_COMMUNITY, server_id=server.id
    )
    group_servers = await ListGroupServers(uow=uow)(
        community_id=_COMMUNITY, group_id=group.id
    )
    assert [g.id for g in server_groups] == [group.id]
    assert group_servers == [server.id]
