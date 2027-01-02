"""A restore and a server delete while the store is gone away.

A store whose fs root lost its mount, or whose bucket is gone, answers NotFound for
every object, as a store that is not this database's does. Neither a restore nor a
server delete may then take a missing object for a fact: the restore would mark a
sound backup ``UNREADABLE``, and the delete would drop the rows of a server whose
world and archives are still in the store. Both ask the store owner marker first
(STORAGE.md Section 4.3), and answer 503 while it does not name this database.

An API that starts while the store is away does not claim the stand-in, empty or
holding an upload accepted meanwhile, once its database has had a marked store: so a
server delete still answers 503 after the restart. Nor does its pass over the restores
a killed API left finish one against the stand-in, or against a store that another
installation's marker names: the plugin rows would follow a ``mods/`` that is not there.

Each test runs the real use case, through its route where the answer is pinned,
over the real servers seam, a real :class:`FsStorage` or :class:`ObjectStorage` and
the real owner marker, claimed by an installation at the start. The store goes away
as the fs root is swapped for an empty directory, or the bucket's contents for none,
and comes back whole.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import gzip
import hashlib
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI

from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.store_ownership import (
    StorageStoreOwnership,
)
from mc_server_dashboard_api.servers.application.backups import (
    FinishInterruptedRestores,
    RestoreBackup,
)
from mc_server_dashboard_api.servers.application.manage_server import DeleteServer
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.backup_store import KeptArchive
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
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
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.adapters.ownership import (
    OWNER_MARKER,
    FsStoreOwnership,
    ObjectStoreOwnership,
)
from mc_server_dashboard_api.storage.domain.errors import NotFoundError
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    RelPath,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.servers import test_backup_endpoints as backup_endpoints
from tests.servers import test_server_endpoints as server_endpoints
from tests.servers.fakes import FakeUnitOfWork
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import drain, publish, read_tar, stream_of, tar_bytes
from tests.store_ownership import FakeStoreDatabase

_NOW = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
_WORLD = {"world/level.dat": b"day 1"}


@dataclass
class _Store:
    """One backend's store, its claimed owner marker, and a way to take it away.

    ``restart`` is the owner marker as a new API process sees it, before its claim;
    ``marked`` says whether the store holds a marker.
    """

    storage: Storage
    ownership: FsStoreOwnership | ObjectStoreOwnership
    away: Callable[[], None]
    back: Callable[[], None]
    has_final: Callable[[CommunityId, ServerId], bool]
    restart: Callable[[], FsStoreOwnership | ObjectStoreOwnership]
    marked: Callable[[], bool]
    installation: uuid.UUID


def _fs(tmp_path: Path) -> _Store:
    root = tmp_path / "store"
    real = tmp_path / "store.real"
    root.mkdir()

    def away() -> None:
        # The mount drops and leaves its empty mount point.
        root.rename(real)
        root.mkdir()

    def back() -> None:
        root.rename(tmp_path / "store.under")
        real.rename(root)

    def has_final(community: CommunityId, server: ServerId) -> bool:
        servers = root / "communities" / str(community.value) / "servers"
        return (servers / str(server.value) / "final.tar.gz").is_file()

    return _Store(
        FsStorage(root),
        FsStoreOwnership(root),
        away,
        back,
        has_final,
        lambda: FsStoreOwnership(root),
        (root / OWNER_MARKER).exists,
        uuid.uuid4(),
    )


def _object(_tmp_path: Path) -> _Store:
    s3 = FakeS3Store()
    factory = fake_s3_factory(s3)
    hidden: dict[str, bytes] = {}

    def away() -> None:
        hidden.update(s3.objects)
        s3.objects = {}

    def back() -> None:
        s3.objects = dict(hidden)

    def has_final(community: CommunityId, server: ServerId) -> bool:
        key = f"communities/{community.value}/servers/{server.value}/final.tar.gz"
        return key in s3.objects

    return _Store(
        ObjectStorage(factory),
        ObjectStoreOwnership(factory, bucket="mcsd"),
        away,
        back,
        has_final,
        lambda: ObjectStoreOwnership(factory, bucket="mcsd"),
        lambda: OWNER_MARKER in s3.objects,
        uuid.uuid4(),
    )


@pytest.fixture(params=[_fs, _object], ids=["fs", "object"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> _Store:
    make: Callable[[Path], _Store] = request.param
    made = make(tmp_path)
    # The store is empty, so the API's startup claim writes the marker.
    asyncio.run(made.ownership.claim(made.installation, database=FakeStoreDatabase()))
    return made


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    backup_endpoints._shared_app = shared_app
    server_endpoints._shared_app = shared_app


def _server() -> Server:
    return Server(
        id=ServerId.new(),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _scope(server: Server) -> tuple[StorageCommunityId, StorageServerId]:
    return StorageCommunityId(server.community_id.value), StorageServerId(
        server.id.value
    )


async def _backup(
    store: _Store, uow: FakeUnitOfWork, server: Server, minutes: int
) -> Backup:
    """Store an archive of the world and its row, ``minutes`` after ``_NOW``."""

    key = await store.storage.put_backup(
        *_scope(server), stream_of(gzip.compress(tar_bytes(_WORLD)))
    )
    backup = Backup(
        id=BackupId.new(),
        server_id=server.id,
        storage_ref=key.value,
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW + dt.timedelta(minutes=minutes),
    )
    uow.backups.seed(backup)
    return backup


# Each fs archive write and publish fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(6 * 10 + 30)
def test_a_restore_while_the_store_is_away_is_503_and_writes_no_verdict(
    store: _Store,
) -> None:
    server = _server()
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    backup = asyncio.run(_backup(store, uow, server, 0))
    recorder = RecordingAuditRecorder()
    app = backup_endpoints._app(
        member=True,
        allow=True,
        restore=cast(
            backup_endpoints._FakeUseCase,
            RestoreBackup(
                uow=uow,
                backup_store=StorageBackupStoreAdapter(storage=store.storage),
                ownership=StorageStoreOwnership(store.ownership),
            ),
        ),
        recorder=recorder,
    )
    client = backup_endpoints._client(app)
    url = backup_endpoints._url(
        server.community_id.value, server.id.value, f"/{backup.id.value}/restore"
    )

    store.away()
    resp = client.post(url)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert uow.backups.by_id[backup.id].health is BackupHealth.HEALTHY
    assert [e.outcome for e in recorder.events] == [Outcome.ERROR]

    store.back()
    assert client.post(url).status_code == 204
    restored = asyncio.run(drain(store.storage.open_hydrate_source(*_scope(server))))
    assert read_tar(restored) == _WORLD


# Each fs archive write and publish fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
def test_a_server_delete_while_the_store_is_away_is_503_and_a_retry_keeps_the_world(
    store: _Store,
) -> None:
    server = _server()
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    backup_store = StorageBackupStoreAdapter(storage=store.storage)

    async def _arrange() -> tuple[Backup, Backup]:
        await publish(store.storage, *_scope(server), _WORLD)  # type: ignore[arg-type]
        return (
            await _backup(store, uow, server, 0),
            await _backup(store, uow, server, 1),
        )

    older, newest = asyncio.run(_arrange())
    app = server_endpoints._app(
        member=True,
        allow=True,
        delete=DeleteServer(
            uow=uow,
            backup_store=backup_store,
            ownership=StorageStoreOwnership(store.ownership),
        ),
    )
    client = server_endpoints._client(app)
    url = f"/api/communities/{server.community_id.value}/servers/{server.id.value}"

    store.away()
    resp = client.delete(url)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert server.id in uow.servers.by_id
    assert set(uow.backups.by_id) == {older.id, newest.id}

    store.back()
    assert client.delete(url).status_code == 204
    assert server.id not in uow.servers.by_id
    assert store.has_final(server.community_id, server.id)
    refs = asyncio.run(store.storage.list_backups(*_scope(server)))
    assert [ref.value for ref in refs] == [newest.storage_ref]
    [stored] = asyncio.run(backup_store.list_stored_servers())
    assert stored.kept == KeptArchive(newest.storage_ref)


# Each fs publish and record write fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(6 * 10 + 30)
async def test_a_server_that_never_published_deletes_in_its_own_store(
    store: _Store,
) -> None:
    # One worker thread, all that overlapping deletes leave: the fs prune holds it
    # while it awaits its fence, so the delete must not need another by then.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    server = _server()
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    backup_store = StorageBackupStoreAdapter(storage=store.storage)

    await DeleteServer(
        uow=uow,
        backup_store=backup_store,
        ownership=StorageStoreOwnership(store.ownership),
    )(community_id=server.community_id, server_id=server.id)

    assert server.id not in uow.servers.by_id
    assert not store.has_final(server.community_id, server.id)
    [stored] = await backup_store.list_stored_servers()
    assert stored.kept == KeptArchive(None)


# Each fs publish fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(6 * 10 + 30)
@pytest.mark.parametrize("written", [False, True], ids=["empty", "written"])
def test_a_start_while_the_store_is_away_claims_nothing_and_a_delete_is_503(
    store: _Store, written: bool
) -> None:
    server = _server()
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    asyncio.run(publish(store.storage, *_scope(server), _WORLD))  # type: ignore[arg-type]
    store.away()
    if written:
        # An upload accepted while the store was away lands in the stand-in, under
        # a community that is a row of this database.
        asyncio.run(
            publish(store.storage, *_scope(server), {"world/new.txt": b"2"})  # type: ignore[arg-type]
        )
    # The API restarts. Its database has had a marked store.
    restarted = store.restart()
    asyncio.run(
        restarted.claim(
            store.installation,
            database=FakeStoreDatabase(
                rows=True, communities=[server.community_id.value], marked=True
            ),
        )
    )

    assert not store.marked()
    app = server_endpoints._app(
        member=True,
        allow=True,
        delete=DeleteServer(
            uow=uow,
            backup_store=StorageBackupStoreAdapter(storage=store.storage),
            ownership=StorageStoreOwnership(restarted),
        ),
    )
    resp = server_endpoints._client(app).delete(
        f"/api/communities/{server.community_id.value}/servers/{server.id.value}"
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert server.id in uow.servers.by_id


_JAR = b"the mod's jar"
_PROPERTIES = RelPath("server.properties")


def _plugin(server: Server) -> ServerPlugin:
    """A catalog mod's row, whose checksum names :data:`_JAR`."""

    return ServerPlugin(
        id=PluginId.new(),
        server_id=server.id,
        rel_path="mods/mod.jar",
        filename="mod.jar",
        display_name="mod",
        description=None,
        loader_type=LoaderType.MOD,
        source=PluginSource.MODRINTH,
        source_project_id="project",
        source_version_id="version",
        version_number="1.0.0",
        checksum_sha512=hashlib.sha512(_JAR).hexdigest(),
        sha256=None,
        size_bytes=len(_JAR),
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _left_by_a_killed_restore(
    store: _Store, uow: FakeUnitOfWork
) -> tuple[Server, ServerPlugin]:
    """A Fabric server whose restore published a working set holding its mod, by an
    API killed before the steps."""

    server = dataclasses.replace(
        _server(), server_type=ServerType.FABRIC, restore_incomplete=True
    )
    uow.servers.seed(dataclasses.replace(server))
    plugin = _plugin(server)
    uow.plugins.seed(dataclasses.replace(plugin))
    await publish(store.storage, *_scope(server), {"mods/mod.jar": _JAR})  # type: ignore[arg-type]
    return server, plugin


async def _start_api(store: _Store, uow: FakeUnitOfWork, server: Server) -> None:
    """Restart the API on the store as it is, whose database has had a marked store,
    and run its pass over the restores a killed API left, wired as the app wires it."""

    restarted = store.restart()
    await restarted.claim(
        store.installation,
        database=FakeStoreDatabase(
            rows=True, communities=[server.community_id.value], marked=True
        ),
    )
    restore = RestoreBackup(
        uow=uow,
        backup_store=StorageBackupStoreAdapter(storage=store.storage),
        ownership=StorageStoreOwnership(restarted),
        file_store=StorageFileStoreAdapter(storage=store.storage),
    )
    await FinishInterruptedRestores(uow=uow, finish=restore.finish)()


async def _not_this_databases(store: _Store, marker: str) -> None:
    """Take the store away, for a stand-in with no marker or another
    installation's."""

    store.away()
    if marker == "foreign":
        assert await store.restart().claim_explicitly(uuid.uuid4()) is None


# Each fs publish fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(6 * 10 + 30)
@pytest.mark.parametrize("marker", ["missing", "foreign"])
async def test_a_start_on_a_store_not_this_databases_leaves_a_killed_restore(
    store: _Store, marker: str
) -> None:
    uow = FakeUnitOfWork()
    server, plugin = await _left_by_a_killed_restore(store, uow)
    await _not_this_databases(store, marker)

    await _start_api(store, uow, server)

    assert await uow.plugins.list_for_server(server.id) == [plugin]
    assert uow.servers.by_id[server.id].restore_incomplete is True
    assert uow.servers.by_id[server.id] == server
    with pytest.raises(NotFoundError):
        await store.storage.read_file(*_scope(server), _PROPERTIES)


# Each fs publish and file write fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(8 * 10 + 30)
@pytest.mark.parametrize("marker", ["missing", "foreign"])
async def test_the_start_once_the_store_is_back_finishes_a_killed_restore(
    store: _Store, marker: str
) -> None:
    uow = FakeUnitOfWork()
    server, plugin = await _left_by_a_killed_restore(store, uow)
    await _not_this_databases(store, marker)
    await _start_api(store, uow, server)

    store.back()
    await _start_api(store, uow, server)

    assert await uow.plugins.list_for_server(server.id) == [plugin]
    assert uow.servers.by_id[server.id].restore_incomplete is False
    properties = await store.storage.read_file(*_scope(server), _PROPERTIES)
    assert b"enable-rcon=true" in properties
