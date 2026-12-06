"""The row-less backup archive reclaim against PostgreSQL + FsStorage (#4106).

The unit tests (``tests/servers/test_rowless_archive_gc.py``) pin the pass
against fakes. These run it over the real adapters: the archives from the fs
listing, the backup rows and the time each archive was first seen with no row
from PostgreSQL, and the real advisory lock a lifecycle operation in flight
holds. DB-gated: skipped unless
``MCD_TEST_DATABASE_URL`` is set.
"""

from __future__ import annotations

import datetime as dt
import os
import time
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.servers.adapters import (
    lifecycle_lock as lifecycle_lock_mod,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.rowless_archive_gc import (
    ReclaimRowlessBackupArchives,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.integration.test_integrity_sweep import (  # noqa: F401
    _put_backup,
    _seed_server,
    engine,
)
from tests.servers.fakes import FakeClock
from tests.storage.helpers import healthy_region_bytes
from tests.store_ownership import FakeStoreOwnership

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_WORLD = {"world/region/r.0.0.mca": healthy_region_bytes()}
_GRACE = dt.timedelta(hours=1)


def _backdate(root: Path, community: CommunityId, server: ServerId, ref: str) -> None:
    archive = (
        root
        / "communities"
        / str(community.value)
        / "servers"
        / str(server.value)
        / "backups"
        / f"{ref}.tar.gz"
    )
    old = time.time() - 2 * _GRACE.total_seconds()
    os.utime(archive, (old, old))


async def _refs(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> set[str]:
    keys = await storage.list_backups(
        StorageCommunityId(community.value), StorageServerId(server.value)
    )
    return {key.value for key in keys}


async def _add_row(engine: AsyncEngine, server: ServerId, ref: str) -> BackupId:  # noqa: F811
    backup_id = BackupId.new()
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.backups.add(
            Backup(
                id=backup_id,
                server_id=server,
                storage_ref=ref,
                size_bytes=None,
                source=BackupSource.MANUAL,
                health=BackupHealth.HEALTHY,
                created_by=None,
                created_at=dt.datetime.now(dt.UTC),
            )
        )
        await uow.commit()
    return backup_id


def _reclaim(
    engine: AsyncEngine,  # noqa: F811
    storage: FsStorage,
    at: dt.datetime,
) -> ReclaimRowlessBackupArchives:
    """A pass at ``at``, built afresh as after a restart: it carries nothing from
    an earlier pass but what the database holds."""

    return ReclaimRowlessBackupArchives(
        uow=ServersUnitOfWork(create_session_factory(engine)),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        clock=FakeClock(at),
        ownership=FakeStoreOwnership(),
        lifecycle_lock=PgLifecycleLock(engine=engine),
        grace=_GRACE,
    )


# Two archive writes fsync on the fs backend, at 10 s each plus 30 s (#3651).
@pytest.mark.timeout(2 * 6 * 10 + 30)
async def test_keeps_an_old_archive_that_lost_its_row_for_the_grace_after_it_was_seen(
    engine: AsyncEngine,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Issue #4171: an archive as old as its backup loses its row, as to a false
    # NotFound of the dangling-row repair or a database restore. The grace counts
    # from the first pass that sees it with no row, across a restart.
    storage = FsStorage(tmp_path)
    community, server = await _seed_server(engine)
    named = await _put_backup(storage, community, server, _WORLD)
    lost = await _put_backup(storage, community, server, _WORLD)
    _backdate(tmp_path, community, server, named)
    _backdate(tmp_path, community, server, lost)
    await _add_row(engine, server, named)
    first = dt.datetime.now(dt.UTC)

    await _reclaim(engine, storage, first)()
    assert await _refs(storage, community, server) == {named, lost}

    await _reclaim(engine, storage, first + _GRACE - dt.timedelta(seconds=1))()
    assert await _refs(storage, community, server) == {named, lost}

    await _reclaim(engine, storage, first + _GRACE)()
    assert await _refs(storage, community, server) == {named}


@pytest.mark.timeout(6 * 10 + 30)
async def test_an_archive_named_again_gets_a_new_grace_when_it_loses_its_row(
    engine: AsyncEngine,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Issue #4171: the pass that sees a row name the archive again forgets when
    # it was first seen with none, so the grace counts afresh from the next pass
    # that sees it lose the row again.
    storage = FsStorage(tmp_path)
    community, server = await _seed_server(engine)
    lost = await _put_backup(storage, community, server, _WORLD)
    first = dt.datetime.now(dt.UTC)
    await _reclaim(engine, storage, first)()
    row = await _add_row(engine, server, lost)
    await _reclaim(engine, storage, first + _GRACE / 2)()
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.backups.delete(row)
        await uow.commit()

    await _reclaim(engine, storage, first + _GRACE)()
    assert await _refs(storage, community, server) == {lost}

    await _reclaim(engine, storage, first + 2 * _GRACE)()
    assert await _refs(storage, community, server) == set()


@pytest.mark.timeout(6 * 10 + 30)
async def test_a_server_another_operation_holds_keeps_its_leftover(
    engine: AsyncEngine,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 0.5)
    storage = FsStorage(tmp_path)
    community, server = await _seed_server(engine)
    leftover = await _put_backup(storage, community, server, _WORLD)
    first = dt.datetime.now(dt.UTC)
    await _reclaim(engine, storage, first)()
    due = first + _GRACE

    async with PgLifecycleLock(engine=engine).hold(server):
        await _reclaim(engine, storage, due)()

    assert await _refs(storage, community, server) == {leftover}
    await _reclaim(engine, storage, due)()
    assert await _refs(storage, community, server) == set()
