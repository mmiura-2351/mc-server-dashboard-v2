"""A DeleteServer whose row delete fails, and its retry (issues #3434, #4813).

``DeleteServer`` prunes the working set (``prune_to_final_snapshot``) BEFORE it
commits the row delete. When that commit fails the row survives the prune, so the
generation the prune leaves behind is what every later start compares a Worker's
held scratch against: had it gone down, the next publish would mint a generation at
or below one a Worker already holds, and that Worker's start would skip the hydrate
and boot its stale scratch over the newly published world.

The surviving row must also refuse writes and starts (issue #4813): the retried
delete packs whatever working set it finds over ``final.tar.gz``, which holds the
only copy of the world the first attempt packed.

Runs on real PostgreSQL (the row delete's commit is the fault seam) against each
storage backend the delete can be wired to: the fs adapter and the object adapter
over the in-memory S3 fake (issue #3434), and the fs adapter alone (issue #4813).
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.files import WriteFile
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import (
    CreateServer,
    DeleteServer,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    ServerDeleteIncompleteError,
    ServerDeletionIncompleteError,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeVersionValidator,
)
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import read_tar, tar_stream

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


class _CommitFailed(Exception):
    """The injected failure of the row delete's commit."""


class _FailingCommitUnitOfWork(ServersUnitOfWork):
    """A servers unit of work whose row delete's commit fails before reaching the DB.

    The deletion mark's commit, before the prune removes anything (issue #4813),
    goes through.
    """

    async def __aenter__(self) -> _FailingCommitUnitOfWork:
        await super().__aenter__()
        self._deleting = False
        delete = self.servers.delete

        async def _delete(server_id: ServerId) -> None:
            self._deleting = True
            await delete(server_id)

        self.servers.delete = _delete  # type: ignore[method-assign]
        return self

    async def commit(self) -> None:
        if self._deleting:
            raise _CommitFailed
        await super().commit()


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


def _fs_storage(tmp_path: Path) -> Storage:
    return FsStorage(tmp_path)


def _object_storage(tmp_path: Path) -> Storage:
    del tmp_path
    return ObjectStorage(fake_s3_factory(FakeS3Store()))


async def _publish(
    storage: Storage,
    community: StorageCommunityId,
    server: StorageServerId,
    files: dict[str, bytes] | None = None,
) -> int:
    # The data-plane publish's shape: the commit re-checks the generation the guard
    # read before the upload (issue #899).
    base = await storage.current_generation(community, server)
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(
        handle, tar_stream({"f": uuid.uuid4().bytes} if files is None else files)
    )
    return await storage.commit_snapshot(handle, expected_base=base)


async def _create_server(engine: AsyncEngine) -> Server:
    factory = create_session_factory(engine)
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName("guild"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with CommunityUnitOfWork(factory) as community_uow:
        await community_uow.communities.add(community)
        await community_uow.commit()
    return await CreateServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )(
        community_id=CommunityId(community.id.value),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )


# 28 real fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit
# the suite-wide 120 s cap: at least 10 s per fsync on average (issue #3651).
# Budget: 10 s per fsync plus 30 s of other work.
@pytest.mark.timeout(28 * 10 + 30)
@pytest.mark.parametrize(
    "make_storage", [_fs_storage, _object_storage], ids=["fs", "object"]
)
async def test_failed_delete_commit_never_lowers_the_store_generation(
    engine: AsyncEngine,
    tmp_path: Path,
    make_storage: Callable[[Path], Storage],
) -> None:
    factory = create_session_factory(engine)
    server = await _create_server(engine)
    storage = make_storage(tmp_path)
    scope = (
        StorageCommunityId(server.community_id.value),
        StorageServerId(server.id.value),
    )
    # Several publishes, so a reset-and-republish lands visibly BELOW the held value.
    for _ in range(3):
        held = await _publish(storage, *scope)

    with pytest.raises(ServerDeleteIncompleteError) as exc_info:
        await DeleteServer(
            uow=_FailingCommitUnitOfWork(factory, InProcessRealTimeEvents()),
            backup_store=StorageBackupStoreAdapter(storage=storage),
        )(community_id=server.community_id, server_id=server.id)
    assert isinstance(exc_info.value.cause, _CommitFailed)

    # The commit failed, so the row survives the prune.
    async with ServersUnitOfWork(factory) as uow:
        assert await uow.servers.get_by_id(server.id) is not None
    # A Worker may still hold the pre-delete scratch at ``held``. The next publish
    # must mint a generation above it, or that Worker's start skips the hydrate.
    assert await _publish(storage, *scope) > held


# The fs backend alone: the fault and the refusals are above the store, and the
# retry's pack is the fs adapter's own ``os.replace`` of ``final.tar.gz``.
@pytest.mark.timeout(28 * 10 + 30)
async def test_a_row_left_by_a_failed_delete_refuses_writes_and_its_pack_is_kept(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    factory = create_session_factory(engine)
    server = await _create_server(engine)
    storage = FsStorage(tmp_path)
    world = {"world/level.dat": b"the world before the delete"}
    await _publish(
        storage,
        StorageCommunityId(server.community_id.value),
        StorageServerId(server.id.value),
        world,
    )
    final = (
        tmp_path
        / "communities"
        / str(server.community_id.value)
        / "servers"
        / str(server.id.value)
        / "final.tar.gz"
    )
    file_store = StorageFileStoreAdapter(storage=storage)

    def _uow() -> ServersUnitOfWork:
        return ServersUnitOfWork(factory, InProcessRealTimeEvents())

    # The prune packs the world and removes the working set; the row delete's
    # commit then fails, and the row stays.
    with pytest.raises(ServerDeleteIncompleteError):
        await DeleteServer(
            uow=_FailingCommitUnitOfWork(factory, InProcessRealTimeEvents()),
            backup_store=StorageBackupStoreAdapter(storage=storage),
        )(community_id=server.community_id, server_id=server.id)
    assert read_tar(final.read_bytes()) == world

    # A write would make a new working set for the retry to pack, and so would a
    # start's launch.
    with pytest.raises(ServerDeletionIncompleteError):
        await WriteFile(
            uow=_uow(), control_plane=FakeControlPlane(), file_store=file_store
        )(
            community_id=server.community_id,
            server_id=server.id,
            rel_path="notes.txt",
            content=b"written after the failed delete",
        )
    with pytest.raises(ServerDeletionIncompleteError):
        await StartServer(
            uow=_uow(),
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=file_store,
        )(community_id=server.community_id, server_id=server.id, accept_eula=True)

    await DeleteServer(
        uow=_uow(), backup_store=StorageBackupStoreAdapter(storage=storage)
    )(community_id=server.community_id, server_id=server.id)
    async with ServersUnitOfWork(factory) as uow:
        assert await uow.servers.get_by_id(server.id) is None
    assert read_tar(final.read_bytes()) == world
