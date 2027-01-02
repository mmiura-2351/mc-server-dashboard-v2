"""Every launch applies the player-group file changes a server is owed.

A group change made while a server runs cannot be written to its authoritative
``ops.json`` / ``whitelist.json``, so it is recorded as owed and the next start
makes it. These tests pin that the start regenerates the owed file before it
decides whether to hydrate, that a same-worker start therefore cannot boot the
stale scratch, and that a start which cannot make the write does not launch. A
relaunch on the working set the Worker holds (a restart, the reconciler's
re-dispatch) carries the files to the Worker instead, and writes nothing to the
store. So does a start that finds the store's file already current and skips the
hydrate.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import BinaryIO

import pytest

from mc_server_dashboard_api.servers.application.groups import (
    AddPlayer,
    AttachGroup,
    DeleteGroup,
    DetachGroup,
    RemovePlayer,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    FileAccessReason,
    FileEdit,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    SnapshotUploadInFlightError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import VersionOrigin
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
    render_ops_json,
    render_whitelist_json,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import (
    JarProvisioner,
    ProvisionedJar,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.storage.domain.port import API_EDIT_PUBLISHER
from tests.servers.contract_table import worker_message, worker_status
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 10, 5, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())
_WORKER = WorkerId(uuid.uuid4())
_REMOVED = uuid.uuid4()
# The generation the store and the Worker's retained scratch both sit at once the
# previous run's final snapshot has published: the same-worker skip-hydrate case.
_GENERATION = 7
_STALE_OPS = json.dumps([{"uuid": str(_REMOVED), "name": "removed", "level": 4}])


class _VersionedFileStore(FakeFileStore, StoreGenerationReader):
    """A file store whose writes advance the generation, as Storage's do.

    The stamp names the publisher of the generation, as Storage's does: the API's
    edit sentinel for a write, and the Worker for a snapshot's publish. A commit
    whose flip failed stamps its Worker and leaves the files as they were.
    """

    def __init__(self, *, fail_write: bool = False) -> None:
        super().__init__(fail_write=fail_write, seed_eula=True)
        self.generation = _GENERATION
        self.publisher: str | None = None
        self.flipped = False
        self.files["ops.json"] = _STALE_OPS.encode()

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        await super().write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            content=content,
            origin=origin,
            keep_version=keep_version,
        )
        self.generation += 1
        self.publisher = API_EDIT_PUBLISHER
        self.flipped = False

    def publish(self, worker_id: WorkerId, files: dict[str, bytes]) -> None:
        """A snapshot of ``worker_id``'s working set publishes one generation."""

        self.files.update(files)
        self.generation += 1
        self.publisher = str(worker_id.value)
        self.flipped = True

    def stamp_without_flip(self, worker_id: WorkerId) -> None:
        """A commit of ``worker_id``'s snapshot stamps the store; its flip fails."""

        self.generation += 1
        self.publisher = str(worker_id.value)
        self.flipped = False

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        return StoreStamp(self.generation, self.publisher, flipped=self.flipped)

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return True


def _server(*, worker: WorkerId | None = None) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=_COMMUNITY,
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=worker,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _operator_removed_while_running(
    uow: FakeUnitOfWork, server: Server, *, by: str = "remove_player"
) -> None:
    """Remove the only operator while ``server`` runs, then stop it again.

    ``by`` says how: the player leaves the op group, or the group itself, the
    server's only op group, is detached or deleted.
    """

    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[Player(_REMOVED, "removed")],
    )
    uow.groups.seed(group)
    await uow.groups.attach(group.id, server.id)
    stopped = (server.desired_state, server.observed_state)
    server.desired_state = DesiredState.RUNNING
    server.observed_state = ObservedState.RUNNING
    uow.servers.seed(server)
    if by == "remove_player":
        await RemovePlayer(uow=uow, file_store=FakeFileStore())(
            community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED
        )
    elif by == "detach_group":
        await DetachGroup(uow=uow, file_store=FakeFileStore())(
            community_id=_COMMUNITY, group_id=group.id, server_id=server.id
        )
    else:
        await DeleteGroup(uow=uow, file_store=FakeFileStore())(
            community_id=_COMMUNITY, group_id=group.id
        )
    server.desired_state, server.observed_state = stopped
    uow.servers.seed(server)


def _start(
    uow: FakeUnitOfWork,
    store: _VersionedFileStore,
    cp: FakeControlPlane,
    jar_provisioner: JarProvisioner | None = None,
    clock: FakeClock | None = None,
) -> StartServer:
    return StartServer(
        uow=uow,
        control_plane=cp,
        clock=clock or FakeClock(_NOW),
        jar_provisioner=jar_provisioner or FakeJarProvisioner(),
        store_generation=store,
        file_store=store,
    )


class _ReleasingJarProvisioner(FakeJarProvisioner):
    """Lets the final snapshot settle while the JAR is being provisioned.

    The stop's deferred clear takes no lifecycle lock, so it can land between a
    start's first read of the row and its compare-and-set.
    """

    def __init__(self, uow: FakeUnitOfWork, server_id: ServerId) -> None:
        super().__init__()
        self._uow = uow
        self._server_id = server_id

    async def ensure(
        self,
        *,
        server_type: str,
        version: str,
        known_key: str | None,
        known_source: str | None = None,
    ) -> ProvisionedJar:
        assert await self._uow.servers.clear_assignment_after_final_snapshot(
            self._server_id, _WORKER
        )
        return await super().ensure(
            server_type=server_type,
            version=version,
            known_key=known_key,
            known_source=known_source,
        )


async def test_start_removes_an_operator_removed_while_the_server_ran() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server)
    store = _VersionedFileStore()
    # The Worker still holds the scratch of the previous run at the store's
    # generation, so without the regeneration this start would skip the hydrate
    # and boot that scratch's ops.json.
    cp = FakeControlPlane(place_to=_WORKER, held={(_WORKER, server.id): _GENERATION})

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    assert json.loads(store.files["ops.json"]) == []
    assert cp.dispatched == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    # The store write applied it, and the hydrate delivers it. The start carries
    # it too, as it carries every owed file.
    [edits] = cp.start_edits
    assert _owed_ops(edits) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def test_start_leaves_player_files_alone_when_nothing_is_owed() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    store = _VersionedFileStore()
    cp = FakeControlPlane(place_to=_WORKER, held={(_WORKER, server.id): _GENERATION})

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    # No group ever managed this file: it stays as the game and the operator left
    # it, and the same-worker start still skips its hydrate.
    assert store.files["ops.json"] == _STALE_OPS.encode()
    assert cp.dispatched == [("start", _WORKER, server.id)]


async def test_start_fails_without_launching_when_the_owed_write_fails() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server)
    cp = FakeControlPlane(place_to=_WORKER)

    with pytest.raises(WorkingSetSeedFailedError):
        await _start(uow, _VersionedFileStore(fail_write=True), cp)(
            community_id=_COMMUNITY, server_id=server.id
        )

    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id is None
    assert cp.dispatched == []
    assert cp.reserved == []
    # Still owed: the next start tries again.
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_start_does_not_write_while_the_final_snapshot_holds_the_server() -> None:
    # A stop keeps the assignment until its final snapshot settles, and a write
    # now would advance the generation under that upload. The start is refused by
    # its own compare-and-set; the owed write waits for the start that goes ahead.
    uow = FakeUnitOfWork()
    server = _server(worker=_WORKER)
    await _operator_removed_while_running(uow, server)
    store = _VersionedFileStore()

    with pytest.raises(LifecycleTransitionConflictError):
        await _start(uow, store, FakeControlPlane(place_to=_WORKER))(
            community_id=_COMMUNITY, server_id=server.id
        )

    assert store.files["ops.json"] == _STALE_OPS.encode()
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_start_is_refused_when_the_snapshot_hold_is_released_mid_start() -> None:
    # The start read the row while the final snapshot still held it, so it did
    # not regenerate. Were it then allowed to win its compare-and-set against the
    # row the snapshot has since released, it would launch the stale file.
    uow = FakeUnitOfWork()
    server = _server(worker=_WORKER)
    await _operator_removed_while_running(uow, server)
    store = _VersionedFileStore()
    cp = FakeControlPlane(place_to=_WORKER, held={(_WORKER, server.id): _GENERATION})

    with pytest.raises(LifecycleTransitionConflictError):
        await _start(uow, store, cp, _ReleasingJarProvisioner(uow, server.id))(
            community_id=_COMMUNITY, server_id=server.id
        )

    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    assert stored.desired_state is DesiredState.STOPPED
    assert cp.dispatched == []
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def test_a_group_edit_during_the_final_snapshot_is_left_to_the_start() -> None:
    # The group fan-out skips a server at rest that a Worker still holds, as it
    # skips a running one: the final snapshot publishes over the
    # store and would overwrite the write. The change stays owed, and the start
    # that follows the release makes it.
    uow = FakeUnitOfWork()
    server = _server(worker=_WORKER)
    uow.servers.seed(server)
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[Player(_REMOVED, "removed")],
    )
    uow.groups.seed(group)
    await uow.groups.attach(group.id, server.id)
    store = _VersionedFileStore()

    await RemovePlayer(uow=uow, file_store=store)(
        community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED
    )

    assert store.files["ops.json"] == _STALE_OPS.encode()
    assert store.generation == _GENERATION
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]

    # The final snapshot settles and the stop releases the server.
    assert await uow.servers.clear_assignment_after_final_snapshot(server.id, _WORKER)
    cp = FakeControlPlane(place_to=_WORKER, held={(_WORKER, server.id): _GENERATION})
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    assert json.loads(store.files["ops.json"]) == []
    assert cp.dispatched == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]


_KEPT = Player(uuid.uuid4(), "kept")


async def _operator_added_then_removed(
    uow: FakeUnitOfWork, store: _VersionedFileStore, *, while_running: bool
) -> Server:
    """An operator the store never held, removed again before a start.

    The group is attached at rest, so the store's ops.json names the kept operator
    alone. A second one joins while the server runs, and a restart writes that
    operator into the Worker's working set only. The operator is removed while the
    server runs, or after the stop, whose final snapshot failed: the Worker's
    working set, newer than the store's and still naming the operator, is what a
    start there runs.
    """

    server = _server()
    uow.servers.seed(server)
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[_KEPT],
    )
    uow.groups.seed(group)
    await AttachGroup(uow=uow, file_store=store)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    server.desired_state = DesiredState.RUNNING
    server.observed_state = ObservedState.RUNNING
    server.assigned_worker_id = _WORKER
    uow.servers.seed(server)
    await AddPlayer(uow=uow, file_store=store)(
        community_id=_COMMUNITY,
        group_id=group.id,
        player_uuid=_REMOVED,
        username="removed",
    )
    await RestartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=_WORKER),
        clock=FakeClock(_NOW),
        store_generation=store,
    )(community_id=_COMMUNITY, server_id=server.id)
    remove = RemovePlayer(uow=uow, file_store=store)
    if while_running:
        await remove(community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED)
    # The stop released the server without its final snapshot.
    server.desired_state = DesiredState.STOPPED
    server.observed_state = ObservedState.STOPPED
    server.assigned_worker_id = None
    uow.servers.seed(server)
    if not while_running:
        await remove(community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED)
    return server


@pytest.mark.parametrize(
    "while_running", [True, False], ids=["removed-while-running", "removed-after-stop"]
)
async def test_a_start_that_skips_the_hydrate_launches_the_current_files(
    while_running: bool,
) -> None:
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    server = await _operator_added_then_removed(uow, store, while_running=while_running)
    generation = store.generation
    # The Worker holds the working set the failed final snapshot left, at the
    # store's generation.
    cp = FakeControlPlane(place_to=_WORKER, held={(_WORKER, server.id): generation})

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    # The store already held the current file, so nothing was written and the
    # start ran on the Worker's working set: the file has to ride the start.
    assert cp.dispatched == [("start", _WORKER, server.id)]
    assert store.generation == generation
    [edits] = cp.start_edits
    assert [edit.rel_path for edit in edits] == ["ops.json"]
    assert _owed_ops(edits) == render_ops_json([_KEPT])
    assert await uow.groups.list_sync_pending(server.id) == []


async def _orphaned_running_server(uow: FakeUnitOfWork) -> Server:
    """Desired-running with no Worker, and an operator removal still owed."""

    server = _server()
    await _operator_removed_while_running(uow, server)
    server.desired_state = DesiredState.RUNNING
    uow.servers.seed(server)
    return server


async def test_place_and_start_applies_owed_files_before_it_hydrates() -> None:
    uow = FakeUnitOfWork()
    server = await _orphaned_running_server(uow)
    store = _VersionedFileStore()
    cp = FakeControlPlane(place_to=_WORKER)

    await _start(uow, store, cp).place_and_start(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert json.loads(store.files["ops.json"]) == []
    assert cp.dispatched == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    [edits] = cp.start_edits
    assert _owed_ops(edits) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def test_place_and_start_does_not_place_when_the_owed_write_fails() -> None:
    uow = FakeUnitOfWork()
    server = await _orphaned_running_server(uow)
    cp = FakeControlPlane(place_to=_WORKER)

    with pytest.raises(WorkingSetSeedFailedError):
        await _start(uow, _VersionedFileStore(fail_write=True), cp).place_and_start(
            community_id=_COMMUNITY, server_id=server.id
        )

    assert cp.reserved == []
    assert cp.dispatched == []
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


def _owed_ops(edits: tuple[FileEdit, ...]) -> list[object]:
    """The operators of the one edit a launch carried: the regenerated ops.json."""

    [edit] = edits
    assert edit.rel_path == "ops.json"
    loaded: list[object] = json.loads(edit.content)
    return loaded


async def _crashed_on_the_worker(uow: FakeUnitOfWork) -> Server:
    """Desired-running on its Worker after a crash, an operator removal owed."""

    server = _server(worker=_WORKER)
    await _operator_removed_while_running(uow, server)
    server.desired_state = DesiredState.RUNNING
    server.observed_state = ObservedState.CRASHED
    uow.servers.seed(server)
    return server


async def test_redispatch_on_the_held_scratch_has_the_worker_write_the_files() -> None:
    uow = FakeUnitOfWork()
    server = await _crashed_on_the_worker(uow)
    store = _VersionedFileStore()
    # The Worker holds the crash-window scratch, at least as new as the store.
    cp = FakeControlPlane(held={(_WORKER, server.id): _GENERATION})

    await _start(uow, store, cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )

    # No hydrate over the newer scratch, and nothing written to the store.
    assert cp.dispatched == [("start", _WORKER, server.id)]
    assert store.files["ops.json"] == _STALE_OPS.encode()
    assert store.generation == _GENERATION
    [edits] = cp.start_edits
    assert _owed_ops(edits) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def test_redispatch_that_hydrates_has_the_worker_write_the_files() -> None:
    # The Worker does not hold the store's working set, so the re-dispatch hydrates it
    # first. The row is assigned, so the files are not written to the store: the Worker
    # writes them into the hydrated set.
    uow = FakeUnitOfWork()
    server = await _crashed_on_the_worker(uow)
    store = _VersionedFileStore()
    cp = FakeControlPlane()

    await _start(uow, store, cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert cp.dispatched == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    assert store.files["ops.json"] == _STALE_OPS.encode()
    assert store.generation == _GENERATION
    [edits] = cp.start_edits
    assert _owed_ops(edits) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def test_redispatch_leaves_the_files_owed_when_the_start_fails() -> None:
    uow = FakeUnitOfWork()
    server = await _crashed_on_the_worker(uow)
    refused = CommandOutcome(
        status=CommandStatus.FILE_ACCESS_DENIED,
        file_access_reason=FileAccessReason.IS_A_DIRECTORY,
    )
    cp = FakeControlPlane(
        held={(_WORKER, server.id): _GENERATION}, outcomes={"start": refused}
    )

    with pytest.raises(CommandDispatchError):
        await _start(uow, _VersionedFileStore(), cp).redispatch_start(
            community_id=_COMMUNITY, server_id=server.id
        )

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


class _GroupChangeDuringTheStart(FakeControlPlane):
    """A group change commits while the start that carries the files is in flight."""

    def __init__(self, uow: FakeUnitOfWork, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._uow = uow

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        outcome = await super().start(
            worker_id=worker_id,
            server_id=server_id,
            server_type=server_type,
            jar_relpath=jar_relpath,
            minecraft_version=minecraft_version,
            memory_limit_bytes=memory_limit_bytes,
            cpu_millis=cpu_millis,
            edits=edits,
            server_properties_seed=server_properties_seed,
        )
        await self._uow.groups.mark_sync_pending([server_id], GroupKind.OP)
        return outcome


async def test_redispatch_keeps_a_change_made_while_its_start_ran_owed() -> None:
    # The start carried the union as it was before the change, so clearing the
    # change's mark would leave it unapplied: the clear is token-guarded.
    uow = FakeUnitOfWork()
    server = await _crashed_on_the_worker(uow)
    cp = _GroupChangeDuringTheStart(uow, held={(_WORKER, server.id): _GENERATION})

    await _start(uow, _VersionedFileStore(), cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


async def _running_on_the_worker(uow: FakeUnitOfWork) -> Server:
    server = _server(worker=_WORKER)
    await _operator_removed_while_running(uow, server)
    server.desired_state = DesiredState.RUNNING
    server.observed_state = ObservedState.RUNNING
    uow.servers.seed(server)
    return server


async def test_restart_has_the_worker_write_the_files_before_the_relaunch() -> None:
    # The restart stays one in-place command: the files ride it, and the Worker
    # writes them between its stop and its relaunch. RestartServer has no file
    # store to write, and hydrates nothing.
    uow = FakeUnitOfWork()
    server = await _running_on_the_worker(uow)
    cp = FakeControlPlane(place_to=_WORKER)

    await RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )(community_id=_COMMUNITY, server_id=server.id)

    assert cp.dispatched == [("restart", _WORKER, server.id)]
    [edits] = cp.restart_edits
    assert _owed_ops(edits) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def test_a_restart_whose_write_fails_leaves_the_files_owed() -> None:
    uow = FakeUnitOfWork()
    server = await _running_on_the_worker(uow)
    refused = CommandOutcome(
        status=CommandStatus.FILE_ACCESS_DENIED,
        file_access_reason=FileAccessReason.IS_A_DIRECTORY,
    )
    cp = FakeControlPlane(place_to=_WORKER, outcomes={"restart": refused})

    with pytest.raises(CommandDispatchError):
        await RestartServer(
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
            store_generation=FakeStoreGenerationReader(),
        )(community_id=_COMMUNITY, server_id=server.id)

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


class _WorkerAlreadyRunningIt(FakeControlPlane):
    """Worker A already runs an instance of the server, on its own working set.

    It refuses a hydrate while that instance lives, as the Worker does. Every
    snapshot it takes publishes the instance's own ``ops.json``, the stale one: the
    assigned Worker's snapshot is the one a stale-base publish is accepted from.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(place_to=_WORKER)
        self._store = store
        self._live = True

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        outcome = await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        if not self._live:
            return outcome
        return CommandOutcome(
            status=worker_status("HydrateTrigger", "instance_running"),
            message="instancemanager: server already running",
        )

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        outcome = await super().stop(
            worker_id=worker_id, server_id=server_id, force=force
        )
        self._live = False
        return outcome

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        outcome = await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )
        await self._store.write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path="ops.json",
            content=_STALE_OPS.encode(),
        )
        return outcome


async def _adopt(entry: str, use_case: StartServer, server_id: ServerId) -> None:
    """Run the start ``entry`` names; the Worker turns out to run the server."""

    if entry == "start":
        with pytest.raises(InvalidLifecycleTransitionError):
            await use_case(community_id=_COMMUNITY, server_id=server_id)
    else:
        await use_case.place_and_start(community_id=_COMMUNITY, server_id=server_id)


@pytest.mark.parametrize("by", ["remove_player", "detach_group", "delete_group"])
@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_an_adopted_instance_leaves_the_owed_player_files_owed(
    entry: str, by: str
) -> None:
    # The start regenerated the owed ops.json into the store. Then the Worker
    # refused the hydrate: it already runs the server, on a working set holding
    # the stale file, and keeps it. Its snapshots put that file back in the store,
    # so the regeneration must stay owed: the next start, after a stop, makes it
    # again. Once the last op group is detached or deleted, no group is attached,
    # and the mark the start read is the only thing that says the file is owed.
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server, by=by)
    if entry == "place_and_start":
        server.desired_state = DesiredState.RUNNING
        uow.servers.seed(server)
    store = _VersionedFileStore()
    cp = _WorkerAlreadyRunningIt(store)
    later = FakeClock(_NOW + dt.timedelta(minutes=1))

    await _adopt(entry, _start(uow, store, cp, clock=later), server.id)
    owed_once_adopted = [p.kind for p in await uow.groups.list_sync_pending(server.id)]
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=later,
    )(community_id=_COMMUNITY, server_id=server.id)
    assert json.loads(store.files["ops.json"]) != []
    await _start(uow, store, cp, clock=later)(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert owed_once_adopted == [GroupKind.OP]
    assert json.loads(store.files["ops.json"]) == []
    assert await uow.groups.list_sync_pending(server.id) == []


async def _with_op_group_attached(uow: FakeUnitOfWork, server: Server) -> None:
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[Player(uuid.uuid4(), "admin")],
    )
    uow.groups.seed(group)
    await uow.groups.attach(group.id, server.id)


@pytest.mark.parametrize("entry", ["start", "place_and_start"])
@pytest.mark.parametrize(
    ("attached", "owed"), [(True, [GroupKind.OP]), (False, [])], ids=["op", "none"]
)
async def test_an_adopted_instance_owes_every_group_managed_file(
    entry: str, attached: bool, owed: list[GroupKind]
) -> None:
    # Nothing is owed when this start runs: the launch of another instance cleared
    # the mark of a change the store holds and this instance does not. So a file a
    # group manages is owed again on adoption whether or not this start read its
    # mark. A file no group manages stays as the game left it.
    uow = FakeUnitOfWork()
    server = _server()
    if entry == "place_and_start":
        server.desired_state = DesiredState.RUNNING
    uow.servers.seed(server)
    if attached:
        await _with_op_group_attached(uow, server)
    store = _VersionedFileStore()
    # Later than the row was last observed, so the write of running lands.
    later = FakeClock(_NOW + dt.timedelta(minutes=1))
    use_case = _start(uow, store, _WorkerAlreadyRunningIt(store), clock=later)

    await _adopt(entry, use_case, server.id)

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == owed


class _LaunchInFlightThenLive(_WorkerAlreadyRunningIt):
    """Worker A is still launching the server for an earlier command.

    It refuses the first hydrate ``BUSY``, on that launch's reservation, and then
    runs the instance the launch started, on its own working set, as
    :class:`_WorkerAlreadyRunningIt` does.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(store)
        self._launching = True

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        if not self._launching:
            return await super().hydrate(
                worker_id=worker_id, community_id=community_id, server_id=server_id
            )
        self._launching = False
        await FakeControlPlane.hydrate(
            self, worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        return CommandOutcome(
            status=worker_status("HydrateTrigger", "command_in_flight"),
            message="instancemanager: a lifecycle command is already in flight",
        )


@pytest.mark.parametrize("by", ["remove_player", "detach_group", "delete_group"])
@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_a_start_kept_on_a_busy_worker_leaves_the_owed_player_files_owed(
    entry: str, by: str
) -> None:
    # The start regenerated the owed ops.json into the store. Then Worker A refused the
    # hydrate BUSY: an earlier launch of the server holds the id there. The start keeps
    # A and launches nothing, so the regeneration is owed again. That launch then runs
    # on A's own working set, with the stale file. The reconciler's re-sent start finds
    # it live and keeps it, and its snapshots put the stale file back in the store. So
    # the next start, after a stop, must make the change again.
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server, by=by)
    if entry == "place_and_start":
        server.desired_state = DesiredState.RUNNING
        uow.servers.seed(server)
    store = _VersionedFileStore()
    cp = _LaunchInFlightThenLive(store)
    clock = FakeClock(_NOW + dt.timedelta(minutes=1))
    use_case = _start(uow, store, cp, clock=clock)

    with pytest.raises(CommandDispatchError):
        if entry == "start":
            await use_case(community_id=_COMMUNITY, server_id=server.id)
        else:
            await use_case.place_and_start(community_id=_COMMUNITY, server_id=server.id)
    owed_once_kept = [p.kind for p in await uow.groups.list_sync_pending(server.id)]
    clock.set(_NOW + dt.timedelta(minutes=20))
    await use_case.redispatch_start(community_id=_COMMUNITY, server_id=server.id)
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=clock,
    )(community_id=_COMMUNITY, server_id=server.id)
    await _start(uow, store, cp, clock=clock)(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert owed_once_kept == [GroupKind.OP]
    assert json.loads(store.files["ops.json"]) == []
    assert await uow.groups.list_sync_pending(server.id) == []


@pytest.mark.parametrize("entry", ["start", "place_and_start"])
@pytest.mark.parametrize(
    ("attached", "owed"), [(True, [GroupKind.OP]), (False, [])], ids=["op", "none"]
)
async def test_a_kept_start_whose_retry_adopts_an_instance_owes_every_group_file(
    entry: str, attached: bool, owed: list[GroupKind]
) -> None:
    # Nothing is owed when this start runs, and Worker A refuses its hydrate BUSY: an
    # earlier launch holds the id there. The start keeps A. The reconciler's re-sent
    # start then finds that launch's instance live and adopts it. Its working set may
    # lack a change whose mark the launch of another instance cleared, so the adoption
    # owes every group-managed file. A file no group manages stays as the game left it.
    uow = FakeUnitOfWork()
    server = _server()
    if entry == "place_and_start":
        server.desired_state = DesiredState.RUNNING
    uow.servers.seed(server)
    if attached:
        await _with_op_group_attached(uow, server)
    store = _VersionedFileStore()
    clock = FakeClock(_NOW + dt.timedelta(minutes=1))
    use_case = _start(uow, store, _LaunchInFlightThenLive(store), clock=clock)
    with pytest.raises(CommandDispatchError):
        if entry == "start":
            await use_case(community_id=_COMMUNITY, server_id=server.id)
        else:
            await use_case.place_and_start(community_id=_COMMUNITY, server_id=server.id)
    clock.set(_NOW + dt.timedelta(minutes=20))

    await use_case.redispatch_start(community_id=_COMMUNITY, server_id=server.id)

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == owed


class _FailsThenInFlightThenLive(_LaunchInFlightThenLive):
    """Worker A fails the first hydrate's transfer, then acts as its parent.

    The first start that reached it regenerated the owed file, and was undone.
    The next one finds an earlier launch in flight.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(store)
        self._transfer_fails = True

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        if not self._transfer_fails:
            return await super().hydrate(
                worker_id=worker_id, community_id=community_id, server_id=server_id
            )
        self._transfer_fails = False
        await FakeControlPlane.hydrate(
            self, worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        return CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED, message="hydrate download failed"
        )


async def test_a_kept_start_after_an_undone_one_leaves_no_stale_operator() -> None:
    # The operator is removed while the server runs, and the op group stays attached.
    # 1. A start regenerates ops.json; its hydrate transfer fails and the start
    #    is undone. The mark stays owed.
    # 2. The next start finds the file current, and Worker A refuses its hydrate
    #    BUSY: an earlier launch holds the id. The start keeps A.
    # 3. That launch turns out live with the stale file. The re-sent start adopts
    #    it, a stop publishes its ops.json, and the server is started again.
    # The keep owes the attached group's file, so the last start removes the
    # operator again.
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server)
    store = _VersionedFileStore()
    cp = _FailsThenInFlightThenLive(store)
    clock = FakeClock(_NOW + dt.timedelta(minutes=1))
    use_case = _start(uow, store, cp, clock=clock)

    with pytest.raises(CommandDispatchError):
        await use_case(community_id=_COMMUNITY, server_id=server.id)
    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]
    clock.set(_NOW + dt.timedelta(minutes=2))
    with pytest.raises(CommandDispatchError):
        await use_case(community_id=_COMMUNITY, server_id=server.id)
    clock.set(_NOW + dt.timedelta(minutes=20))
    await use_case.redispatch_start(community_id=_COMMUNITY, server_id=server.id)
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=clock,
    )(community_id=_COMMUNITY, server_id=server.id)
    assert json.loads(store.files["ops.json"]) != []
    await _start(uow, store, cp, clock=clock)(
        community_id=_COMMUNITY, server_id=server.id
    )

    assert json.loads(store.files["ops.json"]) == []
    assert await uow.groups.list_sync_pending(server.id) == []


class _HydrateCancelledThenLive(_WorkerAlreadyRunningIt):
    """Worker A launches the server while the start waits on its hydrate.

    The first hydrate never answers, and the request waiting on it is cancelled,
    so nothing undoes the start. The instance then runs on A, on its own working
    set, as :class:`_WorkerAlreadyRunningIt` does.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(store)
        self.hydrating = asyncio.Event()

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        if not self.hydrating.is_set():
            self.hydrating.set()
            await asyncio.Event().wait()
        return await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )


async def test_a_start_cancelled_in_its_hydrate_then_adopted_leaves_the_files_owed() -> (  # noqa: E501 - the name the issue fixes
    None
):
    # The start regenerates the owed ops.json and commits its intent, then the
    # request is cancelled while it waits on the hydrate. The reconciler's re-sent
    # start finds the instance live on A and keeps it. That instance runs on its
    # own working set, with the stale file, and its snapshots will put that file
    # back in the store, so the change stays owed.
    uow = FakeUnitOfWork()
    server = _server()
    await _operator_removed_while_running(uow, server)
    store = _VersionedFileStore()
    cp = _HydrateCancelledThenLive(store)
    use_case = _start(uow, store, cp)
    start = asyncio.create_task(use_case(community_id=_COMMUNITY, server_id=server.id))
    await cp.hydrating.wait()
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    await use_case.redispatch_start(community_id=_COMMUNITY, server_id=server.id)

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


class _CommitRollsBack(FakeUnitOfWork):
    """A unit of work whose next commit, once ``fails`` is set, raises it.

    The commit does not land, and the real adapter rolls the block back as it
    exits. This fake applies a write at once, so it puts the sync marks back as
    the block found them: the rows these tests read.
    """

    fails: BaseException | None = None

    async def __aenter__(self) -> _CommitRollsBack:
        self._marks_at_entry = dict(self.groups.sync_pending)
        return self

    async def commit(self) -> None:
        if self.fails is None:
            await super().commit()
            return
        fails, self.fails = self.fails, None
        self.groups.sync_pending = self._marks_at_entry
        raise fails


class _HydrateRefusedThenTheCommitFails(FakeControlPlane):
    """Worker A already runs the server, and the adoption's commit fails."""

    def __init__(self, uow: _CommitRollsBack, fails: BaseException) -> None:
        super().__init__(
            place_to=_WORKER,
            outcomes={
                "hydrate": CommandOutcome(
                    status=worker_status("HydrateTrigger", "instance_running"),
                    message="instancemanager: server already running",
                )
            },
        )
        self._uow = uow
        self._fails = fails

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        outcome = await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        self._uow.fails = self._fails
        return outcome


@pytest.mark.parametrize(
    "fails",
    [RuntimeError("commit failed"), asyncio.CancelledError()],
    ids=["raises", "cancelled"],
)
@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_an_adopt_arm_interrupted_before_its_commit_leaves_the_files_owed(
    entry: str, fails: BaseException
) -> None:
    # The Worker refuses the hydrate because it already runs the server, and the
    # commit that adopts that instance raises, or the request is cancelled at it.
    # Nothing records the adoption, and the change must still be owed.
    uow = _CommitRollsBack()
    server = _server()
    await _operator_removed_while_running(uow, server)
    if entry == "place_and_start":
        server.desired_state = DesiredState.RUNNING
        uow.servers.seed(server)
    store = _VersionedFileStore()
    use_case = _start(uow, store, _HydrateRefusedThenTheCommitFails(uow, fails))

    with pytest.raises(type(fails)):
        if entry == "start":
            await use_case(community_id=_COMMUNITY, server_id=server.id)
        else:
            await use_case.place_and_start(community_id=_COMMUNITY, server_id=server.id)

    assert [p.kind for p in await uow.groups.list_sync_pending(server.id)] == [
        GroupKind.OP
    ]


_OTHER_WORKER = WorkerId(uuid.uuid4())
_GUEST = Player(uuid.uuid4(), "guest")


class _WorkerSets(FakeControlPlane):
    """The server's working set on each Worker, as far as its files go.

    A hydrate copies the store's files onto the Worker, a start or restart writes
    the files it carries over that Worker's set, and ``launched`` keeps the files
    each start launched. A start answered ``start_refusal`` is refused before the
    Worker writes anything, and one with ``start_answer_lost`` launches and its
    answer never comes. A hydrate answered ``hydrate_refusal`` leaves the set as it
    was. A snapshot publishes the player files of the Worker's set to the store,
    which advances the store's generation as a publish does, unless ``save_fails``,
    or ``flip_fails``: the commit stamps the store, and its flip fails.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(place_to=_WORKER)
        self._store = store
        self.sets: dict[WorkerId, dict[str, bytes]] = {}
        self.launched: list[dict[str, bytes]] = []
        self.save_fails = False
        self.flip_fails = False
        self.start_refusal: CommandStatus | None = None
        self.start_answer_lost = False
        self.hydrate_refusal: CommandOutcome | None = None

    def place_on(self, worker_id: WorkerId | None) -> None:
        self._place_to = worker_id

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        if self.hydrate_refusal is not None:
            self.dispatched.append(("hydrate", worker_id, server_id))
            return self.hydrate_refusal
        outcome = await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        self.sets[worker_id] = dict(self._store.files)
        return outcome

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        if self.start_refusal is not None:
            self.dispatched.append(("start", worker_id, server_id))
            return CommandOutcome(status=self.start_refusal)
        outcome = await super().start(
            worker_id=worker_id,
            server_id=server_id,
            server_type=server_type,
            jar_relpath=jar_relpath,
            minecraft_version=minecraft_version,
            memory_limit_bytes=memory_limit_bytes,
            cpu_millis=cpu_millis,
            edits=edits,
            server_properties_seed=server_properties_seed,
        )
        self.sets[worker_id].update({edit.rel_path: edit.content for edit in edits})
        self.launched.append(dict(self.sets[worker_id]))
        if self.start_answer_lost:
            self.start_answer_lost = False
            raise WorkerUnavailableError(
                str(worker_id.value), worker_state=UnavailableWorkerState.NO_ANSWER
            )
        return outcome

    async def restart(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        outcome = await super().restart(
            worker_id=worker_id,
            server_id=server_id,
            edits=edits,
            server_properties_seed=server_properties_seed,
        )
        self.sets[worker_id].update({edit.rel_path: edit.content for edit in edits})
        return outcome

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        outcome = await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )
        if self.save_fails:
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="upload refused"
            )
        if self.flip_fails:
            self._store.stamp_without_flip(worker_id)
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="storage unavailable"
            )
        self._store.publish(
            worker_id,
            {
                path: content
                for path, content in self.sets[worker_id].items()
                if path in ("ops.json", "whitelist.json")
            },
        )
        return outcome


def _stop(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: FakeControlPlane
) -> StopServer:
    return StopServer(
        store_generation=store, uow=uow, control_plane=cp, clock=FakeClock(_NOW)
    )


async def _attach_at_rest(
    uow: FakeUnitOfWork,
    store: _VersionedFileStore,
    server: Server,
    kind: GroupKind,
    players: list[Player],
) -> PlayerGroup:
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName(f"{kind.value}-group"),
        kind=kind,
        players=players,
    )
    uow.groups.seed(group)
    await AttachGroup(uow=uow, file_store=store)(
        community_id=_COMMUNITY, group_id=group.id, server_id=server.id
    )
    return group


async def _removed_then_restarted(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _WorkerSets, *, by: str
) -> Server:
    """An operator is removed while the server runs, and a restart applies it.

    The op group, attached at rest, lists the kept operator and the removed one,
    and the server started on Worker A with both. While it runs the removed one
    leaves the group, or the group itself, the server's last op group, is detached
    or deleted. The restart then writes the new ops.json into A's working set only.
    """

    server = _server()
    uow.servers.seed(server)
    group = await _attach_at_rest(
        uow, store, server, GroupKind.OP, [_KEPT, Player(_REMOVED, "removed")]
    )
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    if by == "remove_player":
        await RemovePlayer(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED
        )
    elif by == "detach_group":
        await DetachGroup(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id, server_id=server.id
        )
    else:
        await DeleteGroup(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id
        )
    await RestartServer(
        uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
    )(community_id=_COMMUNITY, server_id=server.id)
    return server


async def _change_at_rest(
    uow: FakeUnitOfWork, store: _VersionedFileStore, server: Server, change: str
) -> None:
    """A write at rest that moves the store past Worker A's working set."""

    if change == "file_edit":
        await store.write_file(
            community_id=_COMMUNITY,
            server_id=server.id,
            rel_path="server.properties",
            content=b"motd=edited\n",
        )
    else:
        await _attach_at_rest(uow, store, server, GroupKind.WHITELIST, [_GUEST])


async def _failed_save_then_change_at_rest_then_start(
    *, by: str, change: str
) -> _WorkerSets:
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by=by)
    cp.save_fails = True
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await _change_at_rest(uow, store, server, change)

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    # The store moved past A's working set, so the start hydrated the store's.
    assert cp.dispatched[-2:] == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    return cp


@pytest.mark.parametrize("change", ["file_edit", "whitelist_attach"])
async def test_a_removed_operator_stays_out_after_a_failed_save_and_a_change_at_rest(
    change: str,
) -> None:
    cp = await _failed_save_then_change_at_rest_then_start(
        by="remove_player", change=change
    )

    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([_KEPT])


@pytest.mark.parametrize("change", ["file_edit", "whitelist_attach"])
@pytest.mark.parametrize("by", ["detach_group", "delete_group"])
async def test_the_last_op_group_stays_gone_after_a_failed_save_and_a_change_at_rest(
    by: str, change: str
) -> None:
    cp = await _failed_save_then_change_at_rest_then_start(by=by, change=change)

    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([])


@pytest.mark.parametrize("by", ["detach_group", "delete_group"])
async def test_a_skipped_hydrate_after_the_last_op_group_went_at_rest_launches_none(
    by: str,
) -> None:
    # An empty op group is attached at rest, so the store's ops.json is []. An
    # operator joins while the server runs, and a restart writes them into Worker
    # A's set only. The final save fails. The group is then detached or deleted at
    # rest: the file it owes is the [] the store holds, so nothing is written, and
    # the start skips the hydrate and runs A's set.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = _server()
    uow.servers.seed(server)
    group = await _attach_at_rest(uow, store, server, GroupKind.OP, [])
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await AddPlayer(uow=uow, file_store=store)(
        community_id=_COMMUNITY,
        group_id=group.id,
        player_uuid=_REMOVED,
        username="removed",
    )
    await RestartServer(
        uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
    )(community_id=_COMMUNITY, server_id=server.id)
    cp.save_fails = True
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    generation = store.generation
    if by == "detach_group":
        await DetachGroup(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id, server_id=server.id
        )
    else:
        await DeleteGroup(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id
        )
    assert store.generation == generation

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    assert cp.dispatched[-1] == ("start", _WORKER, server.id)
    assert cp.dispatched.count(("hydrate", _WORKER, server.id)) == 1
    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([])


async def test_a_clean_stop_keeps_an_operator_added_in_game() -> None:
    # A restart applies a group change on Worker A. An operator is then added in
    # game, and the stop's final save publishes A's set. The start after it owes
    # nothing, so it launches the published file as the game left it.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    in_game = Player(uuid.uuid4(), "opped-in-game")
    cp.sets[_WORKER]["ops.json"] = json.dumps(
        render_ops_json([_KEPT, in_game])
    ).encode()
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    assert cp.dispatched[-2:] == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    assert cp.start_edits[-1] == ()
    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([_KEPT, in_game])


async def test_a_second_restart_keeps_an_operator_added_in_game() -> None:
    # A restart applies a group change on Worker A, and an operator is then added
    # in game. No change is owed since, so a second restart relaunches A's set as
    # the game left it.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    in_game = Player(uuid.uuid4(), "opped-in-game")
    cp.sets[_WORKER]["ops.json"] = json.dumps(
        render_ops_json([_KEPT, in_game])
    ).encode()

    await RestartServer(
        uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
    )(community_id=_COMMUNITY, server_id=server.id)

    assert json.loads(cp.sets[_WORKER]["ops.json"]) == render_ops_json([_KEPT, in_game])


async def test_a_start_on_another_worker_after_the_worker_is_lost() -> None:
    # A player leaves the op and whitelist groups while the server runs, and a
    # restart writes both files into Worker A's set only. A's save before the change
    # published, so the store's stamp names A, but at the generation the restart
    # found. A is then lost before its next save: the server is released with no
    # final snapshot, and starts on Worker B. B still holds the set an earlier run
    # whose final save failed left, at the store's generation, so the start runs it
    # without a hydrate.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = _server()
    uow.servers.seed(server)
    removed = Player(_REMOVED, "removed")
    groups = [
        await _attach_at_rest(uow, store, server, kind, [_KEPT, removed])
        for kind in (GroupKind.OP, GroupKind.WHITELIST)
    ]
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await SnapshotServer(uow=uow, control_plane=cp)(
        community_id=_COMMUNITY, server_id=server.id
    )
    cp.sets[_OTHER_WORKER] = dict(store.files)
    cp.record_held_generation(
        worker_id=_OTHER_WORKER, server_id=server.id, generation=store.generation
    )
    for group in groups:
        await RemovePlayer(uow=uow, file_store=store)(
            community_id=_COMMUNITY, group_id=group.id, player_uuid=_REMOVED
        )
    await RestartServer(
        uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
    )(community_id=_COMMUNITY, server_id=server.id)
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.desired_state = DesiredState.STOPPED
    stored.observed_state = ObservedState.STOPPED
    stored.assigned_worker_id = None
    uow.servers.seed(stored)
    cp.place_on(_OTHER_WORKER)

    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)

    assert cp.dispatched[-2:] == [
        ("restart", _WORKER, server.id),
        ("start", _OTHER_WORKER, server.id),
    ]
    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([_KEPT])
    assert json.loads(cp.launched[-1]["whitelist.json"]) == render_whitelist_json(
        [_KEPT]
    )


async def _released(uow: FakeUnitOfWork, server: Server) -> None:
    """The server is released with no final snapshot, as after its Worker is lost."""

    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.desired_state = DesiredState.STOPPED
    stored.observed_state = ObservedState.STOPPED
    stored.assigned_worker_id = None
    uow.servers.seed(stored)


@pytest.mark.parametrize("refusal", [CommandStatus.UNAVAILABLE, CommandStatus.EXPIRED])
@pytest.mark.parametrize("snapshot", ["final", "on_demand"])
async def test_a_removed_operator_stays_out_after_a_start_refused_elsewhere(
    snapshot: str, refusal: CommandStatus
) -> None:
    # A restart writes the new ops.json into Worker A's set only, and A is lost.
    # The server starts on Worker B, which hydrates the store's copy, still naming
    # the removed operator, and refuses the start before it writes the files the
    # start carries. The server stays on B, and a snapshot of B's set publishes that
    # copy. The next launch carries the new file again.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    await _released(uow, server)
    cp.place_on(_OTHER_WORKER)
    cp.start_refusal = refusal
    with pytest.raises(CommandDispatchError):
        await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    cp.start_refusal = None
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    assert stored.assigned_worker_id == _OTHER_WORKER

    if snapshot == "final":
        await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
        await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    else:
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=_COMMUNITY, server_id=server.id
        )
        await _start(uow, store, cp).redispatch_start(
            community_id=_COMMUNITY, server_id=server.id
        )

    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([_KEPT])


_OPPED_IN_GAME = Player(uuid.uuid4(), "opped-in-game")


class _AtRestSets(_WorkerSets):
    """Worker sets whose snapshots, all taken at rest, drop the set they publish.

    As the Worker's at-rest branch does once its publish commits. A snapshot of a
    set the Worker no longer holds is refused "working dir absent".
    ``lose_answer`` loses the answer of the next snapshot that publishes, as when
    the Worker's session ends first. ``cut_off`` has the next snapshot's command end
    at its deadline while the API commits the whole body: the answer is a failed
    transfer, and the Worker keeps its set.
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(store)
        self.lose_answer = False
        self.cut_off = False

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        if worker_id not in self.sets:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(
                status=worker_status("SnapshotTrigger", "working_set_absent"),
                message=worker_message("working_set_absent.snapshot"),
            )
        outcome = await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )
        if self.cut_off:
            self.cut_off = False
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="deadline exceeded"
            )
        del self.sets[worker_id]
        self.forget_held_generation(worker_id=worker_id, server_id=server_id)
        if self.lose_answer:
            self.lose_answer = False
            raise WorkerUnavailableError(
                str(worker_id.value), worker_state=UnavailableWorkerState.NOT_CONNECTED
            )
        return outcome


async def _stop_whose_answer_is_lost(
    uow: FakeUnitOfWork,
    store: _VersionedFileStore,
    cp: _AtRestSets,
    server: Server,
    *,
    accept_eula: bool = False,
) -> None:
    # The stop holds the server. The Worker comes back, and the reconciler's
    # stale-stop arm takes the final snapshot again: the set is gone, so it
    # releases the server.
    cp.lose_answer = True
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await _stop(uow, store, cp).clear_stale_assignment(
        community_id=_COMMUNITY, server_id=server.id, worker_connected=True
    )
    await _start(uow, store, cp)(
        community_id=_COMMUNITY, server_id=server.id, accept_eula=accept_eula
    )


async def _stop_whose_answer_is_lost_then_eula_accepted(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _AtRestSets, server: Server
) -> None:
    # The start writes eula.txt to the store before anything else.
    await _stop_whose_answer_is_lost(uow, store, cp, server, accept_eula=True)


async def _stop_cut_off_then_start_elsewhere(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _AtRestSets, server: Server
) -> None:
    cp.cut_off = True
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    cp.place_on(_OTHER_WORKER)
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)


async def _crash_capture_whose_answer_is_lost(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _AtRestSets, server: Server
) -> None:
    # The reconciler then starts the crashed server again on its Worker.
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.observed_state = ObservedState.CRASHED
    uow.servers.seed(stored)
    cp.lose_answer = True
    with pytest.raises(WorkerUnavailableError):
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=_COMMUNITY, server_id=server.id
        )
    await _start(uow, store, cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )


@pytest.mark.parametrize(
    ("by", "published_then_started", "in_game"),
    [
        ("remove_player", _stop_whose_answer_is_lost, [_KEPT, _OPPED_IN_GAME]),
        ("detach_group", _stop_whose_answer_is_lost, [_OPPED_IN_GAME]),
        (
            "remove_player",
            _stop_whose_answer_is_lost_then_eula_accepted,
            [_KEPT, _OPPED_IN_GAME],
        ),
        ("remove_player", _stop_cut_off_then_start_elsewhere, [_KEPT, _OPPED_IN_GAME]),
        (
            "remove_player",
            _crash_capture_whose_answer_is_lost,
            [_KEPT, _OPPED_IN_GAME],
        ),
    ],
    ids=[
        "answer_lost",
        "answer_lost_group_detached",
        "answer_lost_eula_accepted",
        "cut_off",
        "crash_capture",
    ],
)
async def test_a_publish_nobody_heard_of_keeps_an_operator_added_in_game(
    by: str,
    published_then_started: Callable[
        [FakeUnitOfWork, _VersionedFileStore, _AtRestSets, Server], Awaitable[None]
    ],
    in_game: list[Player],
) -> None:
    # A restart applies a group change on Worker A, and an operator is then added
    # in game. A snapshot of A's set publishes it, but the API never records that
    # it did. The next launch runs the published file as the game left it.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _AtRestSets(store)
    server = await _removed_then_restarted(uow, store, cp, by=by)
    cp.sets[_WORKER]["ops.json"] = json.dumps(render_ops_json(in_game)).encode()

    await published_then_started(uow, store, cp, server)

    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json(in_game)


class _RollsBackRecords(FakeUnitOfWork):
    """A unit of work that rolls the unpublished-file records back on exit.

    The real adapter rolls back what a block wrote after its last commit. This fake
    applies a write at once, so it puts the records back as that commit left them.
    """

    async def __aenter__(self) -> _RollsBackRecords:
        self._committed = dict(self.groups.unpublished)
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.groups.unpublished = self._committed

    async def commit(self) -> None:
        await super().commit()
        self._committed = dict(self.groups.unpublished)


@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_a_start_that_finds_no_worker_after_a_lost_answer_keeps_an_in_game_op(
    entry: str,
) -> None:
    # A restart applies a group change on Worker A, an operator is added in game,
    # and a whitelist group attached while the server runs is owed. The stop's final
    # snapshot publishes A's set, but the API never records that it did. A start
    # writes the owed whitelist.json to the store, then finds no Worker. The next
    # start launches the published ops.json as the game left it.
    uow = _RollsBackRecords()
    store = _VersionedFileStore()
    cp = _AtRestSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    in_game = render_ops_json([_KEPT, _OPPED_IN_GAME])
    cp.sets[_WORKER]["ops.json"] = json.dumps(in_game).encode()
    await _attach_at_rest(uow, store, server, GroupKind.WHITELIST, [_GUEST])
    cp.lose_answer = True
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await _stop(uow, store, cp).clear_stale_assignment(
        community_id=_COMMUNITY, server_id=server.id, worker_connected=True
    )
    if entry == "place_and_start":
        # A start whose undo failed leaves the intent with no Worker.
        stored = await uow.servers.get_by_id(server.id)
        assert stored is not None
        stored.desired_state = DesiredState.RUNNING
        uow.servers.seed(stored)
    use_case = _start(uow, store, cp)

    async def run() -> None:
        if entry == "start":
            await use_case(community_id=_COMMUNITY, server_id=server.id)
        else:
            await use_case.place_and_start(community_id=_COMMUNITY, server_id=server.id)

    cp.place_on(None)
    generation = store.generation
    with pytest.raises(NoEligibleWorkerError):
        await run()
    # The refused start wrote the whitelist to the store.
    assert store.generation == generation + 1
    cp.place_on(_WORKER)
    await run()

    assert json.loads(cp.launched[-1]["ops.json"]) == in_game


async def _flip_failed_then_started_elsewhere(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _WorkerSets, server: Server
) -> None:
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await _released(uow, server)
    cp.place_on(_OTHER_WORKER)
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)


async def _flip_failed_then_the_set_lost(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _WorkerSets, server: Server
) -> None:
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    await _released(uow, server)
    del cp.sets[_WORKER]
    cp.forget_held_generation(worker_id=_WORKER, server_id=server.id)
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)


async def _flip_failed_then_the_host_rebooted(
    uow: FakeUnitOfWork, store: _VersionedFileStore, cp: _WorkerSets, server: Server
) -> None:
    # A running snapshot's flip fails, and the host reboots: the Worker comes back
    # with its set, but the API recorded no generation of it in this registration,
    # so the reconciler's start hydrates it.
    with pytest.raises(CommandDispatchError):
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=_COMMUNITY, server_id=server.id
        )
    cp.forget_held_generation(worker_id=_WORKER, server_id=server.id)
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.observed_state = ObservedState.STOPPED
    uow.servers.seed(stored)
    await _start(uow, store, cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )


@pytest.mark.parametrize(
    "then_started",
    [
        _flip_failed_then_started_elsewhere,
        _flip_failed_then_the_set_lost,
        _flip_failed_then_the_host_rebooted,
    ],
    ids=["other_worker", "same_worker_set_lost", "host_rebooted"],
)
async def test_a_removed_operator_stays_out_after_a_publish_whose_flip_failed(
    then_started: Callable[
        [FakeUnitOfWork, _VersionedFileStore, _WorkerSets, Server], Awaitable[None]
    ],
) -> None:
    # A restart writes the new ops.json into Worker A's set only. A snapshot of
    # A's set then stamps the store as A's publish, and its flip fails, so the
    # store keeps the copy naming the removed operator. The next launch hydrates
    # that copy, and carries the new file again.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    cp.flip_fails = True

    await then_started(uow, store, cp, server)

    assert json.loads(cp.launched[-1]["ops.json"]) == render_ops_json([_KEPT])


@pytest.mark.parametrize("then", ["restart", "stop_then_start"])
async def test_an_answered_snapshot_after_a_launch_nobody_heard_keeps_an_in_game_op(
    then: str,
) -> None:
    # A restart writes the new ops.json into Worker A's set only, and A is lost.
    # The server starts on Worker B, which hydrates the store's copy, and the
    # launch carrying the new file runs, but its answer never comes. B reports the
    # server running, an operator is added in game, and a snapshot of B's set is
    # answered. The next launch keeps the operator.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    await _released(uow, server)
    cp.place_on(_OTHER_WORKER)
    cp.start_answer_lost = True
    with pytest.raises(WorkerUnavailableError):
        await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.observed_state = ObservedState.RUNNING
    uow.servers.seed(stored)
    # What the state sink does with B's running report.
    await uow.groups.resolve_unanswered_launch(server.id, _OTHER_WORKER)
    in_game = render_ops_json([_KEPT, _OPPED_IN_GAME])
    cp.sets[_OTHER_WORKER]["ops.json"] = json.dumps(in_game).encode()
    await SnapshotServer(uow=uow, control_plane=cp)(
        community_id=_COMMUNITY, server_id=server.id
    )

    if then == "restart":
        await RestartServer(
            uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
        )(community_id=_COMMUNITY, server_id=server.id)
        relaunched = cp.sets[_OTHER_WORKER]
    else:
        await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
        await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
        relaunched = cp.launched[-1]

    assert json.loads(relaunched["ops.json"]) == in_game


async def test_a_hydrate_refused_by_a_running_instance_keeps_the_holder() -> None:
    # A restart writes the new ops.json into Worker A's set, and an operator is
    # added in game. The reconciler's start finds no held generation and hydrates
    # A, which refuses: the server's instance runs there. A's set is as it was,
    # so a restart keeps the operator.
    uow = FakeUnitOfWork()
    store = _VersionedFileStore()
    cp = _WorkerSets(store)
    server = await _removed_then_restarted(uow, store, cp, by="remove_player")
    in_game = render_ops_json([_KEPT, _OPPED_IN_GAME])
    cp.sets[_WORKER]["ops.json"] = json.dumps(in_game).encode()
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.observed_state = ObservedState.UNKNOWN
    uow.servers.seed(stored)
    cp.forget_held_generation(worker_id=_WORKER, server_id=server.id)
    cp.hydrate_refusal = CommandOutcome(
        status=worker_status("HydrateTrigger", "instance_running")
    )
    await _start(uow, store, cp).redispatch_start(
        community_id=_COMMUNITY, server_id=server.id
    )
    cp.hydrate_refusal = None
    stored = await uow.servers.get_by_id(server.id)
    assert stored is not None
    stored.observed_state = ObservedState.RUNNING
    uow.servers.seed(stored)

    await RestartServer(
        uow=uow, control_plane=cp, clock=FakeClock(_NOW), store_generation=store
    )(community_id=_COMMUNITY, server_id=server.id)

    assert json.loads(cp.sets[_WORKER]["ops.json"]) == in_game


class _UnsettledUploads(_VersionedFileStore):
    """A store whose wait for a Worker's uploads runs out while ``in_flight``."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = False

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return not self.in_flight


class _UnansweredHydrateSets(_AtRestSets):
    """At-rest Worker sets whose next hydrate gets no answer once ``unanswered`` is set.

    The hydrate reaches the Worker, and it times out (``"timed_out"``) or the
    Worker's session ends while it waits (``"session_ended"``).
    """

    def __init__(self, store: _VersionedFileStore) -> None:
        super().__init__(store)
        self.unanswered: str | None = None

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        if self.unanswered is None:
            return await super().hydrate(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                timeout_seconds=timeout_seconds,
            )
        unanswered, self.unanswered = self.unanswered, None
        self.dispatched.append(("hydrate", worker_id, server_id))
        raise WorkerUnavailableError(
            str(worker_id.value),
            worker_state=UnavailableWorkerState.NO_ANSWER,
            upload_may_be_live=unanswered == "timed_out",
            session_ended_in_flight=unanswered == "session_ended",
        )


async def _start_kept_on_its_worker(
    kept: str,
    use_case: StartServer,
    store: _UnsettledUploads,
    cp: _UnansweredHydrateSets,
    server_id: ServerId,
) -> None:
    """Run a start that keeps its Worker without learning what its hydrate did.

    ``kept`` says why: the hydrate timed out, the Worker's session ended while it
    waited, the Worker refused it BUSY, or the wait for the Worker's uploads ran
    out before it was sent.
    """

    raised: type[Exception]
    if kept in ("timed_out", "session_ended"):
        cp.unanswered = kept
        raised = WorkerUnavailableError
    elif kept == "busy":
        cp.hydrate_refusal = CommandOutcome(
            status=worker_status("HydrateTrigger", "command_in_flight"),
            message="instancemanager: a lifecycle command is already in flight",
        )
        raised = CommandDispatchError
    else:
        store.in_flight = True
        raised = SnapshotUploadInFlightError
    with pytest.raises(raised):
        await use_case(community_id=_COMMUNITY, server_id=server_id)
    cp.hydrate_refusal = None
    store.in_flight = False


@pytest.mark.parametrize(
    "kept", ["timed_out", "session_ended", "busy", "upload_wait_ran_out"]
)
async def test_a_kept_start_retried_on_no_instance_keeps_an_operator_added_in_game(
    kept: str,
) -> None:
    # A clean stop publishes an operator added in game, and nothing is owed. The
    # next start does not learn what its hydrate did, so it keeps Worker A, where an
    # older instance might run. None does: the reconciler's re-sent start hydrates
    # the store's working set and launches it, operator included.
    uow = _RollsBackRecords()
    store = _UnsettledUploads()
    cp = _UnansweredHydrateSets(store)
    server = _server()
    uow.servers.seed(server)
    await _attach_at_rest(uow, store, server, GroupKind.OP, [_KEPT])
    await _start(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    in_game = render_ops_json([_KEPT, _OPPED_IN_GAME])
    cp.sets[_WORKER]["ops.json"] = json.dumps(in_game).encode()
    await _stop(uow, store, cp)(community_id=_COMMUNITY, server_id=server.id)
    assert await uow.groups.list_sync_pending(server.id) == []
    use_case = _start(uow, store, cp, clock=FakeClock(_NOW + dt.timedelta(minutes=1)))

    await _start_kept_on_its_worker(kept, use_case, store, cp, server.id)
    await use_case.redispatch_start(community_id=_COMMUNITY, server_id=server.id)

    assert cp.dispatched[-2:] == [
        ("hydrate", _WORKER, server.id),
        ("start", _WORKER, server.id),
    ]
    assert json.loads(cp.launched[-1]["ops.json"]) == in_game
