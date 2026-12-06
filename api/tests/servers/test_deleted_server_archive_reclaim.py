"""Reclaiming the backup archives left under a deleted server (issue #4165).

``DeleteServer`` keeps the newest backup archive and ``final.tar.gz`` under a
deleted server (STORAGE.md Section 2.1), and records which archive it kept. An
archive that lands there after the delete, from a backup that lost its lifecycle
lock, has no row and is not the kept one, so the row-less archive reclaim
deletes it once it is past the grace. A server deleted before the record existed
holds none, and the reclaim leaves it alone.

Each test runs ``DeleteServer`` and the reclaim over the real storage adapters,
fs and object, through the real servers seam, with the database faked.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.application.manage_server import DeleteServer
from mc_server_dashboard_api.servers.application.rowless_archive_gc import (
    ReclaimRowlessBackupArchives,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerDeleteIncompleteError
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import FakeClock, FakeLifecycleLock, FakeUnitOfWork
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import (
    healthy_region_bytes,
    publish,
    region_targz,
    stream_of,
)
from tests.store_ownership import FakeStoreOwnership

_GRACE = dt.timedelta(hours=1)
_WORLD = {"world/region/r.0.0.mca": healthy_region_bytes()}
_LOGGER = "mc_server_dashboard_api.servers.application.rowless_archive_gc"


@dataclass
class _Store:
    """One storage backend, and a look at the server root it cannot list."""

    storage: Storage
    has_final: Callable[[CommunityId, ServerId], bool]


def _fs(tmp_path: Path) -> _Store:
    def has_final(community: CommunityId, server: ServerId) -> bool:
        root = tmp_path / "communities" / str(community.value) / "servers"
        return (root / str(server.value) / "final.tar.gz").is_file()

    return _Store(storage=FsStorage(tmp_path), has_final=has_final)


def _object(_tmp_path: Path) -> _Store:
    s3 = FakeS3Store()

    def has_final(community: CommunityId, server: ServerId) -> bool:
        key = f"communities/{community.value}/servers/{server.value}/final.tar.gz"
        return key in s3.objects

    return _Store(storage=ObjectStorage(fake_s3_factory(s3)), has_final=has_final)


@pytest.fixture(params=[_fs, _object], ids=["fs", "object"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> _Store:
    make: Callable[[Path], _Store] = request.param
    return make(tmp_path)


class _Env:
    """A server's rows, its store, and the two use cases over them."""

    def __init__(self, store: _Store) -> None:
        self.store = store
        self.uow = FakeUnitOfWork()
        self.backup_store = StorageBackupStoreAdapter(storage=store.storage)
        self.clock = FakeClock(dt.datetime.now(dt.UTC))
        self.community = CommunityId(uuid.uuid4())
        self.server = ServerId(uuid.uuid4())
        self._scope = (
            StorageCommunityId(self.community.value),
            StorageServerId(self.server.value),
        )
        self._created = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)

    def seed_server(self) -> None:
        self.uow.servers.seed(
            Server(
                id=self.server,
                community_id=self.community,
                name=ServerName("survival"),
                mc_edition="java",
                mc_version="1.21.1",
                server_type=ServerType.VANILLA,
                config={},
                desired_state=DesiredState.STOPPED,
                observed_state=ObservedState.STOPPED,
                observed_at=None,
                assigned_worker_id=None,
                created_at=self._created,
                updated_at=self._created,
            )
        )

    async def publish(self) -> None:
        await publish(self.store.storage, *self._scope, _WORLD)  # type: ignore[arg-type]

    async def archive(self) -> str:
        """Store an archive under the server with no row, as a backup that
        lost its lock writes one; return its ref."""

        key = await self.store.storage.put_backup(
            *self._scope, stream_of(region_targz(_WORLD), chunk=4096)
        )
        return key.value

    async def backup(self) -> str:
        """Store an archive with a row newer than every earlier one."""

        ref = await self.archive()
        self._created += dt.timedelta(hours=1)
        self.uow.backups.seed(
            Backup(
                id=BackupId(uuid.uuid4()),
                server_id=self.server,
                storage_ref=ref,
                size_bytes=None,
                source=BackupSource.MANUAL,
                health=BackupHealth.HEALTHY,
                created_by=None,
                created_at=self._created,
            )
        )
        return ref

    async def delete(self) -> None:
        await DeleteServer(uow=self.uow, backup_store=self.backup_store)(
            community_id=self.community, server_id=self.server
        )

    async def reclaim(self, *, after: dt.timedelta) -> None:
        """Run the reclaim pass ``after`` from now."""

        self.clock.set(dt.datetime.now(dt.UTC) + after)
        await ReclaimRowlessBackupArchives(
            uow=self.uow,
            backup_store=self.backup_store,
            clock=self.clock,
            ownership=FakeStoreOwnership(),
            lifecycle_lock=FakeLifecycleLock(),
            grace=_GRACE,
        )()

    async def refs(self) -> set[str]:
        keys = await self.store.storage.list_backups(*self._scope)
        return {key.value for key in keys}

    def has_final(self) -> bool:
        return self.store.has_final(self.community, self.server)


_PAST_THE_GRACE = _GRACE + dt.timedelta(minutes=1)


# Each fs archive write and publish fsyncs, at 10 s each plus 30 s (#3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_reclaims_an_extra_archive_under_a_deleted_server_past_the_grace(
    store: _Store,
) -> None:
    env = _Env(store)
    env.seed_server()
    await env.publish()
    await env.backup()
    kept = await env.backup()
    await env.delete()
    # A backup that lost its lock writes its archive after the delete.
    extra = await env.archive()

    await env.reclaim(after=dt.timedelta(0))
    assert await env.refs() == {kept, extra}

    await env.reclaim(after=_PAST_THE_GRACE)
    assert await env.refs() == {kept}
    assert env.has_final()


# Each fs archive write and publish fsyncs, at 10 s each plus 30 s (#3651).
@pytest.mark.timeout(20 * 10 + 30)
async def test_leaves_a_deleted_server_without_a_kept_record_untouched(
    store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    # What a delete before the record existed left: the newest archive and
    # final.tar.gz, with no row. Then an archive that landed after it.
    env = _Env(store)
    await env.publish()
    kept = await env.archive()
    await env.store.storage.prune_to_final_snapshot(
        StorageCommunityId(env.community.value), StorageServerId(env.server.value)
    )
    extra = await env.archive()

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await env.reclaim(after=_PAST_THE_GRACE)

    assert await env.refs() == {kept, extra}
    assert env.has_final()
    assert any(
        record.levelno == logging.INFO
        and "skipped" in record.getMessage()
        and str(env.server.value) in record.getMessage()
        for record in caplog.records
    )


# Each fs archive write and publish fsyncs, at 10 s each plus 30 s (#3651).
@pytest.mark.timeout(25 * 10 + 30)
async def test_a_delete_retried_after_a_crash_before_its_row_delete_keeps_its_head(
    store: _Store,
) -> None:
    env = _Env(store)
    env.seed_server()
    await env.publish()
    await env.backup()
    await env.backup()
    row_delete = env.uow.servers.delete

    async def crash(server_id: ServerId) -> None:
        env.uow.servers.delete = row_delete  # type: ignore[method-assign]
        raise ConnectionError("the API died before the row delete")

    env.uow.servers.delete = crash  # type: ignore[method-assign]
    with pytest.raises(ServerDeleteIncompleteError):
        await env.delete()
    # The row stands, so the server is live: a backup is uploaded before the
    # delete is retried, and the retry keeps it as the newest.
    newest = await env.backup()
    await env.delete()
    await env.archive()

    await env.reclaim(after=_PAST_THE_GRACE)

    assert await env.refs() == {newest}
    assert env.has_final()
