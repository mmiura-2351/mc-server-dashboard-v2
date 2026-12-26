"""End-to-end integrity sweep against PostgreSQL + a real ``FsStorage``.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service); skipped
otherwise (TESTING.md Section 5). ``tests/servers/test_integrity_sweep.py`` covers the
sweep logic against fakes; this proves the whole pass end to end: the real
``update_health`` writing the ``health`` column, the real extract-and-fsck of
backup archives, and the real ``current`` snapshot fsck.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import socket
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api import integrity_sweep_cli
from mc_server_dashboard_api.audit.adapters.clock import SystemClock as AuditSystemClock
from mc_server_dashboard_api.audit.adapters.recorder import LoggingAuditRecorder
from mc_server_dashboard_api.audit.adapters.writer import SqlAlchemyAuditWriter
from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.config import load_settings
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.core.adapters.installation import read_installation_id
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters import (
    lifecycle_lock as lifecycle_lock_mod,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    UnmeasuredStoreCapacity,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.backups import (
    CreateBackup,
    DeleteBackup,
)
from mc_server_dashboard_api.servers.application.integrity_sweep import IntegritySweep
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import HeldLifecycleLock
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.ownership import FsStoreOwnership
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeVersionValidator,
)
from tests.storage.helpers import (
    healthy_region_bytes,
    mode_invariant_corrupt_region_bytes,
    region_targz,
    tar_stream,
)
from tests.store_ownership import FakeStoreOwnership

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 9, 12, 0, tzinfo=dt.timezone.utc)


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


async def _seed_server(
    engine: AsyncEngine, community_name: str = "guild"
) -> tuple[CommunityId, ServerId]:
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName(community_name),
        created_at=_NOW,
        updated_at=_NOW,
    )
    factory = create_session_factory(engine)
    async with CommunityUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    server = await CreateServer(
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
    return CommunityId(community.id.value), server.id


async def _publish(
    storage: FsStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
) -> None:
    handle = await storage.begin_snapshot(
        StorageCommunityId(community.value), StorageServerId(server.value)
    )
    await storage.write_snapshot(handle, tar_stream(files))
    await storage.commit_snapshot(handle)


async def _put_backup(
    storage: FsStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
) -> str:
    async def _stream() -> AsyncIterator[bytes]:
        yield region_targz(files)

    key = await storage.put_backup(
        StorageCommunityId(community.value), StorageServerId(server.value), _stream()
    )
    return key.value


def _backup(server_id: ServerId, ref: str) -> Backup:
    return Backup(
        id=BackupId.new(),
        server_id=server_id,
        storage_ref=ref,
        size_bytes=None,
        # The sweep does not read ``source``. MANUAL is in the older
        # ``ck_backup_source`` check the test teardown re-applies.
        source=BackupSource.MANUAL,
        health=BackupHealth.UNKNOWN,
        created_by=None,
        created_at=_NOW,
    )


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_sweep_classifies_backups_and_flags_a_corrupt_snapshot(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    storage = FsStorage(tmp_path)

    # Publish a healthy snapshot, then tamper it in place (a published-then-torn
    # world that predates the create gate).
    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    live = server_root / os.readlink(server_root / "current")
    (live / "world" / "region" / "r.0.0.mca").write_bytes(
        mode_invariant_corrupt_region_bytes()
    )

    good_ref = await _put_backup(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    bad_ref = await _put_backup(
        storage,
        community,
        server,
        {"world/region/r.0.0.mca": mode_invariant_corrupt_region_bytes()},
    )
    healthy_row = _backup(server, good_ref)
    corrupt_row = _backup(server, bad_ref)
    async with ServersUnitOfWork(factory) as uow:
        await uow.backups.add(healthy_row)
        await uow.backups.add(corrupt_row)
        await uow.commit()

    sweep = IntegritySweep(
        uow=ServersUnitOfWork(factory),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        audit=LoggingAuditRecorder(
            SqlAlchemyAuditWriter(factory, clock=AuditSystemClock())
        ),
    )
    summary = await sweep()

    async with ServersUnitOfWork(factory) as uow:
        fetched_good = await uow.backups.get_by_id(healthy_row.id)
        fetched_bad = await uow.backups.get_by_id(corrupt_row.id)
    assert fetched_good is not None and fetched_good.health is BackupHealth.HEALTHY
    assert fetched_bad is not None and fetched_bad.health is BackupHealth.QUARANTINED
    assert summary.backups_healthy == 1
    assert summary.backups_quarantined == 1
    assert summary.snapshots_scanned == 1
    assert summary.snapshots_flagged == 1


async def test_sweep_is_idempotent_on_the_health_column(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    storage = FsStorage(tmp_path)
    bad_ref = await _put_backup(
        storage,
        community,
        server,
        {"world/region/r.0.0.mca": mode_invariant_corrupt_region_bytes()},
    )
    corrupt_row = _backup(server, bad_ref)
    async with ServersUnitOfWork(factory) as uow:
        await uow.backups.add(corrupt_row)
        await uow.commit()

    sweep = IntegritySweep(
        uow=ServersUnitOfWork(factory),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        audit=LoggingAuditRecorder(
            SqlAlchemyAuditWriter(factory, clock=AuditSystemClock())
        ),
    )
    first = await sweep()
    second = await sweep()

    async with ServersUnitOfWork(factory) as uow:
        fetched = await uow.backups.get_by_id(corrupt_row.id)
    assert fetched is not None and fetched.health is BackupHealth.QUARANTINED
    assert (first.backups_quarantined, first.backups_healthy) == (
        second.backups_quarantined,
        second.backups_healthy,
    )


async def test_sweep_persists_unreadable_for_a_row_with_no_archive(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    """A row whose archive is gone is written ``unreadable`` through the real
    ``ck_backup_health`` CHECK, not folded into ``quarantined``."""

    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    dangling_row = _backup(server, "no-such-archive")
    async with ServersUnitOfWork(factory) as uow:
        await uow.backups.add(dangling_row)
        await uow.commit()

    sweep = IntegritySweep(
        uow=ServersUnitOfWork(factory),
        backup_store=StorageBackupStoreAdapter(storage=FsStorage(tmp_path)),
        ownership=FakeStoreOwnership(),
        audit=LoggingAuditRecorder(
            SqlAlchemyAuditWriter(factory, clock=AuditSystemClock())
        ),
    )
    summary = await sweep()

    async with ServersUnitOfWork(factory) as uow:
        fetched = await uow.backups.get_by_id(dangling_row.id)
    assert fetched is not None and fetched.health is BackupHealth.UNREADABLE
    assert summary.backups_dangling == 1


class _GatedArchiveStore(StorageBackupStoreAdapter):
    """Parks ``CreateBackup`` in its archive write, which comes before its row."""

    def __init__(self, *, storage: FsStorage) -> None:
        super().__init__(storage=storage)
        self.writing = asyncio.Event()
        self.release = asyncio.Event()

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        self.writing.set()
        await self.release.wait()
        await super().create_from_current(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
async def test_a_sweep_during_a_backup_publication_finds_no_row_to_condemn(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    """A creation writes its archive before its row, so a sweep that runs while the
    archive is being written finds no row: it neither condemns the pending archive as
    missing nor waits on the creation's lock. The row the creation then records is
    ``healthy``."""

    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    storage = FsStorage(tmp_path)
    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    lock = PgLifecycleLock(engine=engine)
    gated = _GatedArchiveStore(storage=storage)
    create = CreateBackup(
        uow=ServersUnitOfWork(factory),
        backup_store=gated,
        snapshot_server=SnapshotServer(
            uow=ServersUnitOfWork(factory), control_plane=FakeControlPlane()
        ),
        clock=FakeClock(_NOW),
        store_capacity=UnmeasuredStoreCapacity(),
        lifecycle_lock=lock,
    )
    audit = RecordingAuditRecorder()
    sweep = IntegritySweep(
        uow=ServersUnitOfWork(factory),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        audit=audit,
        lifecycle_lock=lock,
    )

    create_task = asyncio.create_task(
        create(community_id=community, server_id=server, source=BackupSource.MANUAL)
    )
    await gated.writing.wait()
    try:
        summary = await sweep(server_id=server)
    finally:
        gated.release.set()
    created = await create_task

    # A row seen mid-publication would have met the creation's lock: busy.
    assert summary.backups_skipped_busy == 0
    assert summary.backups_dangling == 0
    assert audit.events == []
    async with ServersUnitOfWork(factory) as uow:
        persisted = await uow.backups.get_by_id(created.id)
    assert persisted is not None and persisted.health is BackupHealth.HEALTHY


class _ParkedDeleteStore(StorageBackupStoreAdapter):
    """Parks ``DeleteBackup`` between its archive removal and its row removal."""

    def __init__(self, *, storage: FsStorage) -> None:
        super().__init__(storage=storage)
        self.archive_removed = asyncio.Event()
        self.release = asyncio.Event()

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        await super().delete(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )
        self.archive_removed.set()
        await self.release.wait()


async def test_sweep_skips_a_backup_whose_delete_is_between_its_removals(
    engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete removes the archive before the row and holds the server's real advisory
    lock across both. A sweep that lists the row in between must not condemn its archive
    as missing: it waits on the lock, and past the lock's budget skips the backup as
    busy."""

    # The delete is parked until the sweep is done, so the sweep's wait can only
    # end in a busy skip; a short budget just ends it sooner.
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 0.5)
    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    storage = FsStorage(tmp_path)
    ref = await _put_backup(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    row = _backup(server, ref)
    async with ServersUnitOfWork(factory) as uow:
        await uow.backups.add(row)
        await uow.commit()
    lock = PgLifecycleLock(engine=engine)
    parked = _ParkedDeleteStore(storage=storage)
    delete = DeleteBackup(
        uow=ServersUnitOfWork(factory), backup_store=parked, lifecycle_lock=lock
    )
    audit = RecordingAuditRecorder()
    sweep = IntegritySweep(
        uow=ServersUnitOfWork(factory),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        audit=audit,
        lifecycle_lock=lock,
    )

    delete_task = asyncio.create_task(
        delete(community_id=community, server_id=server, backup_id=row.id)
    )
    await parked.archive_removed.wait()
    try:
        summary = await sweep(server_id=server)
    finally:
        parked.release.set()
    await delete_task

    assert summary.backups_skipped_busy == 1
    assert summary.backups_dangling == 0
    assert audit.events == []
    async with ServersUnitOfWork(factory) as uow:
        assert await uow.backups.get_by_id(row.id) is None


async def test_cli_sweep_completes_on_the_smallest_accepted_pool(
    engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI sweep works at the smallest accepted pool (``pool_size=2``,
    ``max_overflow=0``). The lifecycle lock pins its connection for the whole hold while
    the sweep reads and writes the row; the CLI gives the lock its own engine, so the
    sweep's work keeps the whole configured pool."""

    assert _DB_URL is not None
    community, server = await _seed_server(engine)
    storage = FsStorage(tmp_path)
    ref = await _put_backup(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    row = _backup(server, ref)
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.backups.add(row)
        await uow.commit()
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_DATABASE__POOL_SIZE", "2")
    monkeypatch.setenv("MCD_API_DATABASE__MAX_OVERFLOW", "0")
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))

    summary = await integrity_sweep_cli.run(load_settings(None), server_id=server)

    assert summary.backups_healthy == 1
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        fetched = await uow.backups.get_by_id(row.id)
    assert fetched is not None and fetched.health is BackupHealth.HEALTHY


async def test_cli_refuses_a_store_that_is_not_this_databases(
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    # Last, so the app's handler comes off before ``capsys`` closes its stream.
    app_log_handler_restored: None,
) -> None:
    """Against an empty fs root, what a dropped mount leaves, the sweep exits 2 and
    leaves a backup's health as it was. Against the store that the marker names this
    database's, the same sweep runs."""

    assert _DB_URL is not None
    community, server = await _seed_server(engine)
    factory = create_session_factory(engine)
    root, empty = tmp_path / "store", tmp_path / "empty"
    empty.mkdir()
    ref = await _put_backup(
        FsStorage(root),
        community,
        server,
        {"world/region/r.0.0.mca": healthy_region_bytes()},
    )
    await FsStoreOwnership(root).claim_explicitly(await read_installation_id(factory))
    row = _backup(server, ref)
    async with ServersUnitOfWork(factory) as uow:
        await uow.backups.add(row)
        await uow.commit()
    # The real marker, in place of the suite's stand-in (tests/conftest.py).
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.FsStoreOwnership", FsStoreOwnership
    )
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")

    async def _sweep(store: Path) -> tuple[int, BackupHealth]:
        monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(store))
        status = await asyncio.to_thread(integrity_sweep_cli.main, [])
        async with ServersUnitOfWork(factory) as uow:
            fetched = await uow.backups.get_by_id(row.id)
        assert fetched is not None
        return status, fetched.health

    assert await _sweep(empty) == (2, BackupHealth.UNKNOWN)
    assert "integrity sweep: refusing to judge" in capsys.readouterr().err
    assert await _sweep(root) == (0, BackupHealth.HEALTHY)


class _Forwarder:
    """A TCP forwarder to Postgres that the test can take down.

    ``kill`` stops listening and drops every forwarded connection, which is what a
    database going down does to its clients, without touching the scratch Postgres
    the other tests share.
    """

    def __init__(self, host: str, port: int) -> None:
        self._upstream = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return  # killed
            try:
                upstream = socket.create_connection(self._upstream)
            except OSError:
                # The client sees the database refuse it; the next one is served.
                client.close()
                continue
            with self._lock:
                self._sockets += [client, upstream]
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(
                    target=self._pipe, args=(src, dst), daemon=True
                ).start()

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := src.recv(65536):
                dst.sendall(data)
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)

    def kill(self) -> None:
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        with self._lock:
            for sock in self._sockets:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()


# 4 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(4 * 10 + 30)
@pytest.mark.parametrize("down_at", ["snapshot-check", "lock-acquire"])
async def test_cli_exits_3_when_the_database_goes_down_mid_sweep(
    down_at: str,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    # Last, so the app's handler comes off before ``capsys`` closes its stream and
    # ``engine``'s teardown logs the downgrade.
    app_log_handler_restored: None,
) -> None:
    """Postgres going down while the sweep holds no lifecycle lock stops the pass at its
    next query with exit 3 and one line, no traceback, at the default log settings. The
    pool's reconnect is refused, which asyncpg raises as a raw ``OSError``; the
    command's engines type it. It goes down during the first server's snapshot check, so
    the next connect is the unit of work's, or just before the second server's lock, so
    it is the lock engine's. The verdict the first server's backup got stays."""

    assert _DB_URL is not None
    storage = FsStorage(tmp_path)
    rows = []
    for name in ("guild", "realm"):
        community, server = await _seed_server(engine, community_name=name)
        ref = await _put_backup(
            storage,
            community,
            server,
            {"world/region/r.0.0.mca": healthy_region_bytes()},
        )
        row = _backup(server, ref)
        async with ServersUnitOfWork(create_session_factory(engine)) as uow:
            await uow.backups.add(row)
            await uow.commit()
        rows.append(row)

    url = make_url(_DB_URL)
    forwarder = _Forwarder(url.host or "127.0.0.1", url.port or 5432)
    try:
        monkeypatch.setenv(
            "MCD_API_DATABASE__URL",
            url.set(host="127.0.0.1", port=forwarder.port).render_as_string(
                hide_password=False
            ),
        )
        monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")
        monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))
        check = StorageBackupStoreAdapter.check_current_health
        hold = PgLifecycleLock.hold
        holds = 0

        async def _down_during_the_snapshot_check(
            self: StorageBackupStoreAdapter, **kwargs: Any
        ) -> Any:
            forwarder.kill()  # the sweep holds no lifecycle lock here
            return await check(self, **kwargs)

        @contextlib.asynccontextmanager
        async def _down_before_the_second_lock(
            self: PgLifecycleLock, server_id: ServerId
        ) -> AsyncIterator[HeldLifecycleLock]:
            nonlocal holds
            holds += 1
            if holds == 2:
                forwarder.kill()  # the first lock is released, the next not taken
            async with hold(self, server_id) as held:
                yield held

        if down_at == "snapshot-check":
            monkeypatch.setattr(
                StorageBackupStoreAdapter,
                "check_current_health",
                _down_during_the_snapshot_check,
            )
        else:
            monkeypatch.setattr(PgLifecycleLock, "hold", _down_before_the_second_lock)

        status = await asyncio.to_thread(integrity_sweep_cli.main, [])
    finally:
        forwarder.kill()

    err = capsys.readouterr().err
    assert status == 3, err
    assert "Traceback" not in err
    *records, line = err.splitlines()
    for record in records:  # the sweep's progress, in the default json format
        json.loads(record)
    assert line.startswith(
        "integrity sweep aborted: the database failed (ConnectionRefusedError: "
    )
    assert line.endswith("it is safe to re-run the sweep.")
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        healths = [(await uow.backups.get_by_id(row.id)) for row in rows]
    assert sorted(backup.health.value for backup in healths if backup is not None) == [
        "healthy",
        "unknown",
    ]
