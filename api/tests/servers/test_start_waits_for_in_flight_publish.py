"""A start's generation read waits for a publish already past its fence (#3552).

The race these tests pin runs through the real lifecycle. Worker A's final
snapshot stalls in the API's commit until the Worker's transfer deadline, so A
answers ``TRANSFER_FAILED`` while the commit is still running, and that failed
result releases A's hold on the server. A's commit then reaches the assignment
fence under the publish lock. Nobody is assigned, so the fence passes, and the
commit has yet to publish. A start now places the server on Worker B. B still
holds the scratch of its own earlier run at the store's previous generation.

If the start reads the generation without the publish lock, it reads that
previous generation and skips the hydrate. A's commit then publishes the next
generation, and B runs on the older world. The read has to wait for the publish.

Each start test holds A's commit just past the fence, waits until the start is
waiting for the publish lock A holds, and only then lets A publish. A start that
finishes without waiting for that lock fails the test.

Since issue #4004 the failed result releases A's hold only once the data plane
counts no upload of the server from A, so the start tests release A through a
reader that sees none, as for an upload that names no Worker. The last test pins
that wait: with A's upload counted, the stop holds the server until A's commit
has published.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import tarfile
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from mc_server_dashboard_api.dataplane.api.transfers import _assignment_fence
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.dependencies import WorkerAssignment
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
)
from mc_server_dashboard_api.servers.domain.entities import Server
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
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import SnapshotHandle, Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    RelPath,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import wait_until_contended, watch_lock_contention

_NOW = dt.datetime(2026, 11, 5, 12, 0, tzinfo=dt.timezone.utc)
_WORKER_A = WorkerId(uuid.uuid4())
_WORKER_B = WorkerId(uuid.uuid4())


def _fs_storage(tmp_path: Path) -> Storage:
    return FsStorage(tmp_path)


def _object_storage(tmp_path: Path) -> Storage:
    del tmp_path
    return ObjectStorage(fake_s3_factory(FakeS3Store()))


_BACKENDS = pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)


def _tar(content: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="world/level.dat")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


async def _stage(storage: Storage, server: Server, content: bytes) -> SnapshotHandle:
    handle = await storage.begin_snapshot(
        StorageCommunityId(server.community_id.value),
        StorageServerId(server.id.value),
    )

    async def _stream() -> AsyncIterator[bytes]:
        yield _tar(content)

    await storage.write_snapshot(handle, _stream())
    return handle


def _running_on_a() -> Server:
    return Server(
        id=ServerId.new(),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.RUNNING,
        observed_state=ObservedState.RUNNING,
        observed_at=_NOW,
        assigned_worker_id=_WORKER_A,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _HeldPublish:
    """A's late commit, held just past its fence until ``release``."""

    def __init__(self, storage: Storage, server: Server) -> None:
        self.contended = watch_lock_contention(
            storage,
            StorageCommunityId(server.community_id.value),
            StorageServerId(server.id.value),
        )
        self.release = asyncio.Event()
        self.commit: asyncio.Task[int] | None = None

    async def publish_once_waited_for(self, start: asyncio.Task[Server]) -> int:
        """Let A publish once ``start`` waits for the lock A holds."""

        assert self.commit is not None
        try:
            await wait_until_contended(start, self.contended)
        finally:
            self.release.set()
        # A bound, not a delay: the publish's fsyncs can stall on a loaded host.
        return await asyncio.wait_for(self.commit, 120)


async def _release_a_with_its_publish_past_the_fence(
    storage: Storage,
    uow: FakeUnitOfWork,
    cp: FakeControlPlane,
    server: Server,
) -> _HeldPublish:
    """Stop A, fail its final snapshot, and run A's commit up to the publish."""

    held = _HeldPublish(storage, server)
    # B's earlier run published generation 1; B still holds that scratch.
    first = await _stage(storage, server, b"b-run")
    await storage.commit_snapshot(first, publisher=str(_WORKER_B.value))
    # A's final snapshot has finished uploading; its commit is still to come.
    late = await _stage(storage, server, b"a-run")
    # The failed final snapshot releases A's hold (lifecycle.py, _final_snapshot):
    # the reader sees no upload of A's in flight.
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=server.community_id, server_id=server.id)
    assert uow.servers.by_id[server.id].assigned_worker_id is None

    async def _assigned(_c: uuid.UUID, s: uuid.UUID) -> WorkerAssignment | None:
        row = uow.servers.by_id[ServerId(s)]
        if row.assigned_worker_id is None:
            return None
        return WorkerAssignment(
            worker_id=str(row.assigned_worker_id.value),
            awaiting_hydrate=row.awaiting_hydrate,
        )

    fence = _assignment_fence(
        _assigned, server.community_id.value, server.id.value, str(_WORKER_A.value)
    )
    passed = asyncio.Event()

    async def _held_past_fence() -> bool:
        allowed = await fence()
        passed.set()
        await held.release.wait()
        return allowed

    held.commit = asyncio.create_task(
        storage.commit_snapshot(
            late,
            publisher=str(_WORKER_A.value),
            expected_base=1,
            publisher_fence=_held_past_fence,
        )
    )
    # A bound, not a delay: the commit fsyncs its staged tree before the fence,
    # and fsyncs can stall on a loaded host (issue #3624).
    await asyncio.wait_for(passed.wait(), 120)
    return held


def _start(uow: FakeUnitOfWork, cp: FakeControlPlane, storage: Storage) -> StartServer:
    return StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=StorageGenerationReader(
            storage=storage, uploads=SnapshotUploads()
        ),
        file_store=FakeFileStore(seed_eula=True),
    )


def _setup(
    make_storage: Callable[[Path], Storage], tmp_path: Path
) -> tuple[Storage, FakeUnitOfWork, FakeControlPlane, Server]:
    storage = make_storage(tmp_path)
    uow = FakeUnitOfWork()
    server = _running_on_a()
    uow.servers.seed(server)
    failed = CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="deadline")
    cp = FakeControlPlane(
        place_to=_WORKER_B,
        held={(_WORKER_B, server.id): 1},
        outcomes={"snapshot": failed},
    )
    return storage, uow, cp, server


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
@_BACKENDS
async def test_start_hydrates_over_a_publish_past_its_fence(
    tmp_path: Path, make_storage: Callable[[Path], Storage]
) -> None:
    storage, uow, cp, server = _setup(make_storage, tmp_path)
    held = await _release_a_with_its_publish_past_the_fence(storage, uow, cp, server)

    start = asyncio.create_task(
        _start(uow, cp, storage)(community_id=server.community_id, server_id=server.id)
    )
    assert await held.publish_once_waited_for(start) == 2
    await asyncio.wait_for(start, 10)

    # B holds generation 1 and the store is at 2, so B must hydrate first.
    assert [kind for kind, worker, _ in cp.dispatched if worker == _WORKER_B] == [
        "hydrate",
        "start",
    ]


# 14 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(14 * 10 + 30)
@_BACKENDS
async def test_redispatch_start_hydrates_over_a_publish_past_its_fence(
    tmp_path: Path, make_storage: Callable[[Path], Storage]
) -> None:
    storage, uow, cp, server = _setup(make_storage, tmp_path)
    held = await _release_a_with_its_publish_past_the_fence(storage, uow, cp, server)
    # A start committed the placement on B, then was cancelled before its launch,
    # so the reconciler's redispatch_start is what dispatches it.
    row = uow.servers.by_id[server.id]
    row.desired_state = DesiredState.RUNNING
    row.assigned_worker_id = _WORKER_B

    start = asyncio.create_task(
        _start(uow, cp, storage).redispatch_start(
            community_id=server.community_id, server_id=server.id
        )
    )
    assert await held.publish_once_waited_for(start) == 2
    await asyncio.wait_for(start, 10)

    assert [kind for kind, worker, _ in cp.dispatched if worker == _WORKER_B] == [
        "hydrate",
        "start",
    ]


class _SpyReader(StoreGenerationReader):
    """The real reader, marking when a stop waits for the Worker's uploads."""

    def __init__(self, reader: StoreGenerationReader) -> None:
        self._reader = reader
        self.waiting = asyncio.Event()

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        return await self._reader.current_stamp(
            community_id=community_id, server_id=server_id
        )

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        self.waiting.set()
        return await self._reader.uploads_settled(
            community_id=community_id,
            server_id=server_id,
            worker_id=worker_id,
            timeout=timeout,
        )


# 18 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(18 * 10 + 30)
@_BACKENDS
async def test_a_failed_final_snapshot_holds_the_server_until_its_upload_commits(
    tmp_path: Path, make_storage: Callable[[Path], Storage]
) -> None:
    # Issue #4004: A answers its final snapshot TRANSFER_FAILED while the data
    # plane still commits the upload. Released then, the server is open to an
    # at-rest edit, which advances the store, and A's commit then loses to it
    # (StaleGenerationError) with the world since the last periodic snapshot.
    # Once it has published, the release records no failure (issue #4493).
    storage, uow, cp, server = _setup(make_storage, tmp_path)
    scope = (
        StorageCommunityId(server.community_id.value),
        StorageServerId(server.id.value),
    )
    first = await _stage(storage, server, b"earlier")
    await storage.commit_snapshot(first, publisher=str(_WORKER_A.value))
    # A holds generation 1, as its answer to that periodic snapshot recorded.
    cp.record_held_generation(worker_id=_WORKER_A, server_id=server.id, generation=1)
    late = await _stage(storage, server, b"a-run")
    uploads = SnapshotUploads()
    received = asyncio.Event()
    release = asyncio.Event()

    async def _upload() -> int:
        # Counted as the data plane counts it, from its request to its commit.
        async with uploads.track(server.id.value, str(_WORKER_A.value)):
            received.set()
            await release.wait()
            return await storage.commit_snapshot(
                late,
                publisher=str(_WORKER_A.value),
                expected_base=1,
                declared_base=1,
            )

    commit = asyncio.create_task(_upload())
    await received.wait()
    reader = _SpyReader(StorageGenerationReader(storage=storage, uploads=uploads))
    stop = asyncio.create_task(
        StopServer(
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW + dt.timedelta(minutes=1)),
            store_generation=reader,
        )(community_id=server.community_id, server_id=server.id)
    )
    waiting = asyncio.ensure_future(reader.waiting.wait())
    await asyncio.wait({stop, waiting}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()

    held = uow.servers.by_id[server.id]
    assert held.assigned_worker_id == _WORKER_A
    assert not held.is_quiescent()

    release.set()
    # A bound, not a delay: the publish's fsyncs can stall on a loaded host.
    assert await asyncio.wait_for(commit, 120) == 2
    stopped = await asyncio.wait_for(stop, 10)
    assert uow.servers.by_id[server.id].is_quiescent()
    # A's world is saved, so the release records no failed save.
    assert uow.servers.by_id[server.id].final_snapshot_failure is None
    assert stopped.final_snapshot_failure is None
    # The edit the release lets through lands on top of A's world.
    await storage.write_file(*scope, RelPath("server.properties"), b"edited")
    assert await storage.current_generation(*scope) == 3
    assert await storage.read_file(*scope, RelPath("world/level.dat")) == b"a-run"
