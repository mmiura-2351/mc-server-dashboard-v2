"""The plugin-cache GC against a restore or a side change that reuses a cached blob.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service); skipped
otherwise (TESTING.md Section 5). The GC reads the rows through its own session, so
only a real database shows which rows it can see before the producer commits.

Both producers store a jar in the cache before they commit the row that names it, and
the cache already holds that blob as an old orphan. The GC pass makes every read it
makes before a delete, then reaches the delete; the producer stores the jar; the GC
deletes it; the producer commits. The store hooks fix that order with events, each
wait bounded, and no sleep.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import io
import os
import zipfile
from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.gc_pass import ResumePoint
from mc_server_dashboard_api.servers.adapters.clock import SystemClock
from mc_server_dashboard_api.servers.adapters.plugin_cache_references import (
    PluginCacheReferences,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_store import (
    ObjectPluginCacheStore,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.backups import _reconcile_plugins
from mc_server_dashboard_api.servers.application.plugin_cache_gc import (
    GC_SAFETY_WINDOW,
    RunPluginCacheGc,
)
from mc_server_dashboard_api.servers.application.plugins import SetPluginSide
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    NullHeldLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import ServerPlugin
from mc_server_dashboard_api.servers.domain.value_objects import ServerId
from mc_server_dashboard_api.storage.adapters.object_store import S3ClientFactory
from tests.integration.races import SETTLE_TIMEOUT
from tests.integration.test_backup_plugin_reconcile import _plugin, _seed_server
from tests.servers.fakes import FakeFileStore
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store
from tests.store_ownership import FakeStoreOwnership

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


def _factory(bucket: FakeS3Store) -> S3ClientFactory:
    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeS3Client]:
        yield FakeS3Client(bucket)

    return factory


def _jar(marker: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        zf.writestr("fabric.mod.json", '{"schemaVersion":1,"id":"m","version":"1"}')
        zf.writestr("marker", marker)
    return buf.getvalue()


def _key(jar: bytes) -> str:
    return "plugin-cache/" + hashlib.sha256(jar).hexdigest()


def _cache_as_old_orphan(bucket: FakeS3Store, jar: bytes) -> None:
    bucket.objects[_key(jar)] = jar
    bucket.mtimes[_key(jar)] = (
        dt.datetime.now(dt.UTC) - GC_SAFETY_WINDOW - dt.timedelta(hours=4)
    )


class _Interleaving:
    """The events that put the producer's store between the GC's reads and delete."""

    def __init__(self) -> None:
        self.gc_deleting = asyncio.Event()
        self.stored = asyncio.Event()
        self.gc_done = asyncio.Event()


async def _bounded(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=SETTLE_TIMEOUT)


class _GcCache(ObjectPluginCacheStore):
    """The GC's store: its first delete waits until the producer has stored its jar."""

    def __init__(self, factory: S3ClientFactory, steps: _Interleaving) -> None:
        super().__init__(factory)
        self._steps = steps

    async def delete(self, sha256: str) -> None:
        if not self._steps.gc_deleting.is_set():
            self._steps.gc_deleting.set()
            await _bounded(self._steps.stored)
        await super().delete(sha256)


class _ProducerCache(ObjectPluginCacheStore):
    """The producer's store: its first put waits for the GC's delete, and then for the
    end of the pass before the producer goes on to commit."""

    def __init__(self, factory: S3ClientFactory, steps: _Interleaving) -> None:
        super().__init__(factory)
        self._steps = steps

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        if self._steps.stored.is_set():
            await super().put(sha256, stream, rewrite=rewrite)
            return
        await _bounded(self._steps.gc_deleting)
        await super().put(sha256, stream, rewrite=rewrite)
        self._steps.stored.set()
        await _bounded(self._steps.gc_done)


async def _gc_pass(
    engine: AsyncEngine, bucket: FakeS3Store, steps: _Interleaving
) -> None:
    gc = RunPluginCacheGc(
        cache=_GcCache(_factory(bucket), steps),
        references=PluginCacheReferences(
            uow=ServersUnitOfWork(create_session_factory(engine))
        ),
        clock=SystemClock(),
        ownership=FakeStoreOwnership(),
        resume_point=ResumePoint(),
    )
    try:
        result = await gc()
    finally:
        steps.gc_done.set()
    assert result.deleted == 1


async def _rows(engine: AsyncEngine, server_id: ServerId) -> list[ServerPlugin]:
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        return await uow.plugins.list_for_server(server_id)


async def test_a_gc_pass_during_a_restore_leaves_every_row_a_blob(
    engine: AsyncEngine,
) -> None:
    # The backup holds an earlier version of the mod, whose blob the cache still holds
    # from before the update, old and named by no row.
    server = await _seed_server(engine, "fabric")
    newer, earlier = _jar("newer"), _jar("earlier")
    bucket = FakeS3Store()
    bucket.objects[_key(newer)] = newer
    _cache_as_old_orphan(bucket, earlier)
    row = _plugin(server.id, "mods/m.jar", "m.jar")
    row.sha256 = hashlib.sha256(newer).hexdigest()
    row.checksum_sha512 = hashlib.sha512(newer).hexdigest()
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.plugins.add(row)
        await uow.commit()
    file_store = FakeFileStore()
    file_store.files["mods/m.jar"] = earlier
    steps = _Interleaving()

    await asyncio.gather(
        _reconcile_plugins(
            NullHeldLifecycleLock(),
            uow=ServersUnitOfWork(create_session_factory(engine)),
            file_store=file_store,
            cache=_ProducerCache(_factory(bucket), steps),
            clock=SystemClock(),
            bedrock_port_range=None,
            community_id=server.community_id,
            server_id=server.id,
            server=server,
        ),
        _gc_pass(engine, bucket, steps),
    )

    [restored] = await _rows(engine, server.id)
    assert restored.sha256 == hashlib.sha256(earlier).hexdigest()
    assert "plugin-cache/" + restored.sha256 in bucket.objects


async def test_a_gc_pass_during_a_side_change_to_client_keeps_the_jar(
    engine: AsyncEngine,
) -> None:
    # A row that names no blob, whose jar the cache holds as an old orphan.
    server = await _seed_server(engine, "fabric")
    jar = _jar("only")
    bucket = FakeS3Store()
    _cache_as_old_orphan(bucket, jar)
    row = _plugin(server.id, "mods/a.jar", "a.jar")
    row.side = "both"
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.plugins.add(row)
        await uow.commit()
    file_store = FakeFileStore()
    file_store.files["mods/a.jar"] = jar
    steps = _Interleaving()

    await asyncio.gather(
        SetPluginSide(
            uow=ServersUnitOfWork(create_session_factory(engine)),
            file_store=file_store,
            cache=_ProducerCache(_factory(bucket), steps),
            clock=SystemClock(),
        )(
            community_id=server.community_id,
            server_id=server.id,
            plugin_id=row.id,
            side="client",
        ),
        _gc_pass(engine, bucket, steps),
    )

    assert _key(jar) in bucket.objects or "mods/a.jar" in file_store.files
