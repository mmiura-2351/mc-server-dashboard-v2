"""Concurrency test for the per-server lifecycle lock (issue #827).

Proves the PostgreSQL session-level advisory lock in :class:`PgLifecycleLock`
serializes a start against an at-rest-gated operation: while a restore holds the
lock and mutates Storage, a concurrent start blocks on the SAME lock until the
restore releases — it cannot flip ``desired=running`` into the middle of the
republish. Without the lock the start's compare-and-set would win the window and
the server would come up on data being mutated underneath it.

The restore's Storage step is replaced by a controllable fake whose ``restore``
parks on an event, so the test can hold the lock open across a deterministic
window and observe the start blocked, then released. The lock itself is the REAL
adapter over a real PostgreSQL connection (a session advisory lock genuinely
blocks across connections, which an in-memory fake cannot model).

DB-gated (TESTING.md Section 5): runs only when ``MCD_TEST_DATABASE_URL`` is set
(the CI Postgres service), skipped otherwise.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import os
import threading
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TypeVar

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import QueuePool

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
from mc_server_dashboard_api.servers.adapters import (
    lifecycle_lock as lifecycle_lock_mod,
)
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application import files as files_module
from mc_server_dashboard_api.servers.application import plugins as plugins_module
from mc_server_dashboard_api.servers.application.archive_validation import (
    ARCHIVE_VALIDATION_WORKERS,
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.files import UploadFile
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.plugin_manifest import ParsedManifest
from mc_server_dashboard_api.servers.application.plugins import InstallPlugin
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerBusyError
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ServerId,
    WorkerId,
)
from tests.integration.races import race_database
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakePluginCacheStore,
    FakeStoreGenerationReader,
    FakeVersionValidator,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 11, 12, 0, tzinfo=dt.timezone.utc)


class _FixedClock(Clock):
    def now(self) -> dt.datetime:
        return _NOW

    def monotonic(self) -> float:
        return 0.0


class _BlockingBackupStore(FakeBackupArchiveStore):
    """A backup store whose ``restore`` parks until the test releases it.

    Lets the test hold the lifecycle lock open across a deterministic window (the
    restore body) so a concurrent start is observably blocked, then released.
    """

    def __init__(self) -> None:
        super().__init__()
        self.archives.add("ref")
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def restore(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str,
        force: bool = False,
        fence: Callable[[], Awaitable[None]] | None = None,
        check_properties: Callable[[bytes | None], Awaitable[None]] | None = None,
    ) -> int:
        self.entered.set()
        await self.release.wait()
        return await super().restore(
            community_id=community_id,
            server_id=server_id,
            storage_ref=storage_ref,
            force=force,
            fence=fence,
            check_properties=check_properties,
        )


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    # A failing run can leave a transaction open: a plugin install that leaks
    # its connection fails the no-connection assertion with the connection
    # still checked out. pytest-timeout disarms once a test has failed, so a
    # teardown downgrade waiting on that transaction's locks hung the process
    # (issue #4246). race_database ends such transactions before it downgrades.
    assert _DB_URL is not None
    async with race_database(_DB_URL) as eng:
        yield eng


async def _seed_community(engine: AsyncEngine) -> uuid.UUID:
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName("guild"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with CommunityUnitOfWork(create_session_factory(engine)) as uow:
        await uow.communities.add(community)
        await uow.commit()
    return community.id.value


async def _create_at_rest_server(
    engine: AsyncEngine, *, server_type: str = "vanilla"
) -> Server:
    community_id = await _seed_community(engine)
    return await CreateServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        clock=_FixedClock(),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )(
        community_id=CommunityId(community_id),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type=server_type,
        config={},
    )


async def _seed_backup(engine: AsyncEngine, server_id: ServerId) -> BackupId:
    backup_id = BackupId.new()
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        await uow.backups.add(
            Backup(
                id=backup_id,
                server_id=server_id,
                storage_ref="ref",
                size_bytes=None,
                source=BackupSource.MANUAL,
                health=BackupHealth.HEALTHY,
                created_by=None,
                created_at=_NOW,
            )
        )
        await uow.commit()
    return backup_id


async def _load(engine: AsyncEngine, server_id: ServerId) -> Server | None:
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        return await uow.servers.get_by_id(server_id)


async def test_start_blocks_until_restore_releases_the_lock(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No wall-clock ceiling on the handoff (issue #2796): under host load a real
    # advisory-lock round trip can take seconds, so the awaits below are unbounded
    # and the suite-wide pytest-timeout is the hang guard. The start's bounded
    # acquire is the other hidden ceiling -- a waiter whose budget runs out before
    # the restore's tail commits raises ServerBusyError -- so lift it well past that
    # guard. This test pins the ordering; the budget has its own test below.
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 600.0)
    server = await _create_at_rest_server(engine)
    backup_id = await _seed_backup(engine, server.id)
    lock = PgLifecycleLock(engine=engine)

    blocking_store = _BlockingBackupStore()
    restore = RestoreBackup(
        uow=ServersUnitOfWork(create_session_factory(engine)),
        backup_store=blocking_store,
        lifecycle_lock=lock,
    )
    start = StartServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        control_plane=FakeControlPlane(place_to=WorkerId(uuid.uuid4())),
        clock=_FixedClock(),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        lifecycle_lock=lock,
    )

    restore_task = asyncio.create_task(
        restore(
            community_id=server.community_id,
            server_id=server.id,
            backup_id=backup_id,
        )
    )
    # Wait until the restore is inside its body holding the lock.
    await blocking_store.entered.wait()

    start_task = asyncio.create_task(
        start(community_id=server.community_id, server_id=server.id)
    )
    # Give the start a chance to run: it must block on the advisory lock, so it does
    # NOT complete and the row stays at rest (desired=stopped) while restore holds.
    # Load only lengthens how long a blocked start stays blocked, so this window
    # cannot turn red on a slow host.
    await asyncio.sleep(0.5)
    assert not start_task.done()
    blocked = await _load(engine, server.id)
    assert blocked is not None
    assert blocked.desired_state is DesiredState.STOPPED

    # Release the restore: it commits and drops the lock, then the start proceeds.
    blocking_store.release.set()
    await restore_task
    started = await start_task
    assert started.desired_state is DesiredState.RUNNING

    persisted = await _load(engine, server.id)
    assert persisted is not None
    assert persisted.desired_state is DesiredState.RUNNING


async def test_held_lock_connection_is_not_idle_in_transaction(
    engine: AsyncEngine,
) -> None:
    # Regression for issue #876: without AUTOCOMMIT the dedicated lock connection
    # autobegins a transaction on the acquire SELECT and never commits, so it sits
    # idle-in-transaction for the whole gated op -- a deployment with
    # idle_in_transaction_session_timeout then kills it mid-op and the lock silently
    # drops. Assert that while the lock is held, no backend is idle-in-transaction.
    server = await _create_at_rest_server(engine)
    lock = PgLifecycleLock(engine=engine)

    async with lock.hold(server.id):
        async with engine.connect() as probe:
            idle_in_txn = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE state = 'idle in transaction'"
                    " AND datname = current_database()"
                )
            )
    # The probe connection itself runs in a transaction, but a plain SELECT leaves it
    # 'active' while the query runs, not 'idle in transaction'; the lock connection
    # must not be idle-in-transaction either.
    assert idle_in_txn == 0


async def test_second_acquire_raises_server_busy_when_lock_is_held(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bounded acquire (issue #876): a waiter does not block indefinitely (pinning a
    # pool slot) -- it gives up after the budget and raises ServerBusyError, a 409
    # the caller retries. Shrink the budget so the test is fast.
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 0.3)
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_POLL_SECONDS", 0.05)
    server = await _create_at_rest_server(engine)
    lock = PgLifecycleLock(engine=engine)

    async with lock.hold(server.id):
        with pytest.raises(ServerBusyError):
            async with lock.hold(server.id):
                pass  # pragma: no cover - the acquire raises before the body

    # After the holder releases, the lock is acquirable again (the failed waiter did
    # not leave it stuck).
    async with lock.hold(server.id):
        pass


async def test_a_plugin_install_holds_no_lock_and_no_connection_while_it_parses(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The manifest parse waits for an archive-validation pool thread, which can
    # take as long as the slowest validation ahead of it (issue #3912). It holds
    # nothing meanwhile: another operation on the server takes the lock at once,
    # and no pooled connection is checked out. A short acquire budget turns a
    # held lock into a prompt ServerBusyError.
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 0.3)
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_POLL_SECONDS", 0.05)
    server = await _create_at_rest_server(engine, server_type="paper")
    lock = PgLifecycleLock(engine=engine)
    loop = asyncio.get_running_loop()
    parsing = asyncio.Event()
    release = threading.Event()

    def parse(content: bytes, *, loader: str) -> ParsedManifest:
        loop.call_soon_threadsafe(parsing.set)
        if not release.wait(60):
            raise AssertionError("the parse was never released")
        return ParsedManifest.empty()

    monkeypatch.setattr(plugins_module, "parse_manifest_at_ingest", parse)
    file_store = FakeFileStore()
    install = asyncio.ensure_future(
        InstallPlugin(
            uow=ServersUnitOfWork(create_session_factory(engine)),
            file_store=file_store,
            cache=FakePluginCacheStore(),
            clock=_FixedClock(),
            lifecycle_lock=lock,
        )(
            community_id=server.community_id,
            server_id=server.id,
            filename="mod.jar",
            display_name="Mod",
            content=io.BytesIO(b"jar"),
        )
    )
    try:
        await asyncio.wait_for(parsing.wait(), 10)
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0
        async with lock.hold(server.id):
            pass
    finally:
        release.set()
        await asyncio.wait({install})
    install.result()

    assert file_store.files["plugins/mod.jar"] == b"jar"


_T = TypeVar("_T")


@pytest.mark.parametrize(
    "queued_call",
    [
        pytest.param(1, id="the-dry-run"),
        pytest.param(2, id="the-read-that-spills-the-members"),
    ],
)
async def test_a_files_extract_holds_no_lock_and_no_connection_while_it_queues(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    queued_call: int,
) -> None:
    # An extract reads the archive twice on the archive-validation pool before
    # it writes, and either read can queue behind validations of other servers
    # for minutes (issue #3917). It holds nothing meanwhile: another operation on
    # the server takes the lock at once, and no pooled connection is checked
    # out. A short acquire budget turns a held lock into a prompt
    # ServerBusyError.
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_BUDGET_SECONDS", 0.3)
    monkeypatch.setattr(lifecycle_lock_mod, "_ACQUIRE_POLL_SECONDS", 0.05)
    server = await _create_at_rest_server(engine)
    lock = PgLifecycleLock(engine=engine)
    loop = asyncio.get_running_loop()
    pool_taken = asyncio.Event()
    queued = asyncio.Event()
    release = threading.Event()
    taken: list[None] = []
    holders: list[asyncio.Future[None]] = []
    calls = 0

    def take_a_thread() -> None:
        taken.append(None)
        if len(taken) == ARCHIVE_VALIDATION_WORKERS:
            loop.call_soon_threadsafe(pool_taken.set)
        if not release.wait(60):
            raise AssertionError("the pool thread was never released")

    async def queue_behind_others(
        func: Callable[..., _T], /, *args: object, **kwargs: object
    ) -> _T:
        # The chosen read finds every pool thread taken by another validation.
        nonlocal calls
        calls += 1
        if calls == queued_call:
            holders.extend(
                asyncio.ensure_future(run_archive_validation(take_a_thread))
                for _ in range(ARCHIVE_VALIDATION_WORKERS)
            )
            await asyncio.wait_for(pool_taken.wait(), 10)
            queued.set()
        return await run_archive_validation(func, *args, **kwargs)

    monkeypatch.setattr(files_module, "run_archive_validation", queue_behind_others)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"extracted")
    file_store = FakeFileStore()
    extract = asyncio.ensure_future(
        UploadFile(
            uow=ServersUnitOfWork(create_session_factory(engine)),
            file_store=file_store,
            lifecycle_lock=lock,
        )(
            community_id=server.community_id,
            server_id=server.id,
            dir_path=".",
            filename="pack.zip",
            content=archive,
            extract=True,
        )
    )
    try:
        await asyncio.wait_for(queued.wait(), 10)
        async with lock.hold(server.id):
            pass
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.checkedout() == 0
    finally:
        release.set()
        await asyncio.gather(*holders)
        await asyncio.wait({extract})
    extract.result()

    assert file_store.files["a.txt"] == b"extracted"
