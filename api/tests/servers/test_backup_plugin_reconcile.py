"""Tests for plugin reconciliation after backup restore.

After ``RestoreBackup`` replaces the filesystem, ``server_plugin`` rows must be
reconciled against the restored working set:

- Orphan rows (DB row but no file on disk) are deleted.
- Ghost files (file on disk but no DB row) are ingested with manifest parsing.
- Shifted records (file exists but checksum changed) are updated.
- A server with no plugins (or an unsupported server type) is a no-op.
- A content directory that could not be LISTED proves nothing about its jars:
  the rows are left alone and the restore reports the reconciliation incomplete.
  Only the typed miss means "no such directory".
- A forced restore of a corrupt backup reconciles like any other.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import hashlib
import io
import json
import threading
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_store import (
    ObjectPluginCacheStore,
)
from mc_server_dashboard_api.servers.application import backups as backups_module
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.catalog import (
    CheckUpdates,
    InstallFromCatalog,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import ParsedManifest
from mc_server_dashboard_api.servers.application.plugins import SetPluginSide
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.display_name import checked_display_name
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupRestoreIncompleteError,
    PluginCacheBlobNotFoundError,
    PluginCacheStorageUnavailableError,
    PluginReconcileIncompleteError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntry, FileStore
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters import fs as fs_adapter
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import ObjectStoreUnavailableError
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import BackupKey
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers import test_catalog as catalog_tests
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeBackupRepository,
    FakeCatalogProvider,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakePluginRepository,
    FakeServerRepository,
    FakeUnitOfWork,
)
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store, fake_s3_factory
from tests.storage.helpers import tar_stream
from tests.store_ownership import FakeStoreOwnership

_NOW = dt.datetime(2026, 6, 20, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())


def _server(
    *,
    server_type: ServerType = ServerType.FABRIC,
    server_id: ServerId | None = None,
) -> Server:
    return Server(
        id=server_id or ServerId.new(),
        community_id=_COMMUNITY,
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=server_type,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _backup(server_id: ServerId) -> Backup:
    return Backup(
        id=BackupId.new(),
        server_id=server_id,
        storage_ref="ref",
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )


def _plugin(
    *,
    server_id: ServerId,
    rel_path: str = "mods/test.jar",
    filename: str = "test.jar",
    display_name: str = "Test",
    checksum_sha512: str = "abc",
    sha256: str | None = None,
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=rel_path,
        filename=filename,
        display_name=display_name,
        description=None,
        loader_type=LoaderType.MOD,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        version_number=None,
        checksum_sha512=checksum_sha512,
        sha256=sha256,
        size_bytes=100,
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _make_restore(
    uow: FakeUnitOfWork,
    archive: FakeBackupArchiveStore,
    file_store: FileStore | None = None,
    cache: PluginCacheStore | None = None,
    clock: FakeClock | None = None,
) -> RestoreBackup:
    return RestoreBackup(
        uow=uow,
        backup_store=archive,
        ownership=FakeStoreOwnership(),
        file_store=file_store or FakeFileStore(),
        cache=cache or FakePluginCacheStore(),
        clock=clock or FakeClock(_NOW),
    )


def _seed_restore_fixture(
    server: Server,
) -> tuple[FakeServerRepository, FakeBackupRepository, Backup, FakeBackupArchiveStore]:
    repo = FakeServerRepository()
    repo.seed(server)
    backups = FakeBackupRepository()
    backup = _backup(server.id)
    backups.seed(backup)
    archive = FakeBackupArchiveStore()
    archive.archives.add("ref")
    return repo, backups, backup, archive


async def test_restore_removes_orphan_plugin_records() -> None:
    """DB row whose file no longer exists after restore is deleted."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    orphan = _plugin(server_id=server.id, rel_path="mods/gone.jar", filename="gone.jar")
    plugins.seed(orphan)
    # The file "mods/gone.jar" is NOT in the file store after restore.
    file_store = FakeFileStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    assert await plugins.get_by_id(server.id, orphan.id) is None


async def test_restore_preserves_disabled_plugin_records() -> None:
    """A disabled plugin (.jar.disabled on disk, matching DB row) survives."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _minimal_jar()
    disabled = _plugin(
        server_id=server.id,
        rel_path="mods/mod.jar.disabled",
        filename="mod.jar",
        display_name="mod",
        checksum_sha512=hashlib.sha512(jar_bytes).hexdigest(),
    )
    disabled.enabled = False
    plugins.seed(disabled)
    # The disabled file IS on disk with the .disabled suffix.
    file_store = FakeFileStore()
    file_store.files["mods/mod.jar.disabled"] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].id == disabled.id


async def test_restore_preserves_client_only_plugin_records() -> None:
    """A client-only plugin survives reconciliation even with no file on disk.

    Client-only plugins (side == "client") are metadata-only on the server: the jar is
    tracked and cached but not kept in the working set. Backups capture filesystem
    state, so their DB rows must not be deleted as orphans.
    """
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    client_mod = _plugin(
        server_id=server.id,
        rel_path="mods/client-mod.jar",
        filename="client-mod.jar",
        display_name="Client Mod",
    )
    client_mod.side = "client"
    plugins.seed(client_mod)
    # No file on disk -- client-only jars are never in the working set.
    file_store = FakeFileStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].id == client_mod.id
    assert rows[0].side == "client"


async def test_restore_ingests_ghost_plugin_files() -> None:
    """A .jar on disk with no DB row is ingested as a new plugin record."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    # Place a ghost jar in the content directory (no matching DB row).
    jar_bytes = _minimal_jar()
    file_store = FakeFileStore()
    file_store.files["mods/ghost.jar"] = jar_bytes
    cache = FakePluginCacheStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].rel_path == "mods/ghost.jar"
    assert rows[0].filename == "ghost.jar"
    assert rows[0].enabled is True
    assert rows[0].checksum_sha512 == hashlib.sha512(jar_bytes).hexdigest()


async def test_restore_ingests_ghost_disabled_plugin_file() -> None:
    """A .jar.disabled on disk with no DB row is ingested as disabled."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _minimal_jar()
    file_store = FakeFileStore()
    file_store.files["mods/mod.jar.disabled"] = jar_bytes
    cache = FakePluginCacheStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].rel_path == "mods/mod.jar.disabled"
    assert rows[0].filename == "mod.jar"
    assert rows[0].display_name == "mod"
    assert rows[0].enabled is False


def _fabric_jar(mod_id: str, environment: str | None = None) -> bytes:
    manifest: dict[str, object] = {"schemaVersion": 1, "id": mod_id, "version": "1.0.0"}
    if environment is not None:
        manifest["environment"] = environment
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(manifest))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("rel_path", "row_path", "server_path"),
    [
        ("mods/client.jar", "mods/client.jar", "mods/client.jar"),
        # The disabled name, in the mixed case a hand-made backup may carry.
        ("mods/Client.Jar.Disabled", "mods/Client.Jar", "mods/Client.Jar.disabled"),
    ],
)
async def test_restore_takes_a_client_only_rows_jar_out_of_the_working_set(
    rel_path: str, row_path: str, server_path: str
) -> None:
    # A client-only row holds no working-set file, as SetPluginSide leaves it, while
    # a backup taken before the side change holds its jar: the server must not load
    # the jar. Its bytes stay in the cache, so a later side change to server puts the
    # file back. A jar whose blob the cache does not hold is the only copy, so it
    # stays. A later restore of the same backup takes the jar out once the cache
    # holds it.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _fabric_jar("clientmod", environment="client")
    seeded = _plugin(
        server_id=server.id,
        rel_path=row_path,
        filename=row_path.removeprefix("mods/"),
        checksum_sha512=hashlib.sha512(jar_bytes).hexdigest(),
        sha256=hashlib.sha256(jar_bytes).hexdigest(),
    )
    seeded.side = "client"
    seeded.enabled = row_path == rel_path
    plugins.seed(seeded)
    file_store = FakeFileStore()
    cache = FakePluginCacheStore()
    cache.blobs[hashlib.sha256(jar_bytes).hexdigest()] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    def mods() -> dict[str, bytes]:
        return {p: b for p, b in file_store.files.items() if p.startswith("mods/")}

    async def restore() -> ServerPlugin:
        # The fake archive store publishes nothing, so the jar is put here.
        file_store.files[rel_path] = jar_bytes
        await _make_restore(uow, archive, file_store=file_store, cache=cache)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
        [row] = await plugins.list_for_server(server.id)
        assert (row.id, row.side) == (seeded.id, "client")
        return row

    await restore()
    assert mods() == {}

    blobs = dict(cache.blobs)
    cache.blobs.clear()
    await restore()
    assert mods() == {rel_path: jar_bytes}

    cache.blobs.update(blobs)
    row = await restore()
    assert mods() == {}

    await SetPluginSide(
        uow=uow, file_store=file_store, cache=cache, clock=FakeClock(_NOW)
    )(community_id=_COMMUNITY, server_id=server.id, plugin_id=row.id, side="server")

    assert mods() == {server_path: jar_bytes}


@pytest.mark.parametrize("damaged", [True, False], ids=["breaks-off", "intact"])
async def test_restore_takes_a_client_only_jar_out_only_over_a_whole_cached_copy(
    damaged: bool,
) -> None:
    # A cached blob whose reads break off after the first chunk is no copy of the
    # jar, so the jar the restore put in the working set stays there.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _fabric_jar("clientmod", environment="client")
    sha256 = hashlib.sha256(jar_bytes).hexdigest()
    seeded = _plugin(
        server_id=server.id,
        rel_path="mods/client.jar",
        filename="client.jar",
        checksum_sha512=hashlib.sha512(jar_bytes).hexdigest(),
        sha256=sha256,
    )
    seeded.side = "client"
    plugins.seed(seeded)
    store = FakeS3Store()
    store.objects[f"plugin-cache/{sha256}"] = jar_bytes
    if damaged:
        store.read_aborts[f"plugin-cache/{sha256}"] = [16] * 100
    cache = ObjectPluginCacheStore(fake_s3_factory(store))
    file_store = FakeFileStore()
    # The fake archive store publishes nothing, so the jar is put here.
    file_store.files["mods/client.jar"] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    async def cached() -> bytes | None:
        with contextlib.suppress(PluginCacheStorageUnavailableError):
            return b"".join([chunk async for chunk in cache.open(sha256)])
        return None

    if damaged:
        assert jar_bytes in (file_store.files.get("mods/client.jar"), await cached())
    else:
        assert "mods/client.jar" not in file_store.files


@pytest.mark.parametrize(
    ("restored", "rel_path", "kept"),
    [
        pytest.param(
            _fabric_jar("xmod", environment="client"),
            "mods/x.jar",
            False,
            id="same-jar",
        ),
        # Other bytes, which the server loads: the row names the restored jar.
        pytest.param(
            _fabric_jar("xmod", environment="*"),
            "mods/x.jar.disabled",
            True,
            id="jar-for-both-sides",
        ),
    ],
)
async def test_restore_matches_a_client_only_row_to_its_disabled_jar(
    restored: bytes, rel_path: str, kept: bool
) -> None:
    # A disabled mod set to client keeps its clean path, while a backup taken
    # before the side change holds the jar under its disabled name. The restore
    # matches the row to that jar rather than adding a second row for it, and
    # takes a client-only jar out of the working set.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _fabric_jar("xmod", environment="client")
    row = _plugin(
        server_id=server.id,
        rel_path="mods/x.jar",
        filename="x.jar",
        checksum_sha512=hashlib.sha512(jar_bytes).hexdigest(),
        sha256=hashlib.sha256(jar_bytes).hexdigest(),
    )
    row.side = "client"
    row.enabled = False
    plugins.seed(row)
    file_store = FakeFileStore()
    cache = FakePluginCacheStore()
    cache.blobs[hashlib.sha256(jar_bytes).hexdigest()] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    for _ in range(2):
        # The fake archive store publishes nothing, so the jar is put here.
        file_store.files["mods/x.jar.disabled"] = restored
        await _make_restore(uow, archive, file_store=file_store, cache=cache)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )

    [after] = await plugins.list_for_server(server.id)
    assert (after.id, after.rel_path, after.enabled) == (row.id, rel_path, False)
    mods = {p: b for p, b in file_store.files.items() if p.startswith("mods/")}
    assert mods == ({"mods/x.jar.disabled": restored} if kept else {})


async def test_restore_enables_a_client_only_row_whose_jar_the_server_loads() -> None:
    # A disabled mod set to client keeps its clean path, where a backup may hold a jar
    # for both sides. The server loads that jar, so the row takes its enabled state from
    # the jar's name, as a row matched to its disabled jar does.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _fabric_jar("xmod", environment="client")
    row = _plugin(
        server_id=server.id,
        rel_path="mods/x.jar",
        filename="x.jar",
        checksum_sha512=hashlib.sha512(jar_bytes).hexdigest(),
        sha256=hashlib.sha256(jar_bytes).hexdigest(),
    )
    row.side = "client"
    row.enabled = False
    plugins.seed(row)
    file_store = FakeFileStore()
    cache = FakePluginCacheStore()
    cache.blobs[hashlib.sha256(jar_bytes).hexdigest()] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)
    restored = _fabric_jar("xmod", environment="*")

    for _ in range(2):
        # The fake archive store publishes nothing, so the jar is put here.
        file_store.files["mods/x.jar"] = restored
        await _make_restore(uow, archive, file_store=file_store, cache=cache)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )

        [after] = await plugins.list_for_server(server.id)
        assert (after.id, after.side, after.rel_path, after.enabled) == (
            row.id,
            "both",
            "mods/x.jar",
            True,
        )
        mods = {p: b for p, b in file_store.files.items() if p.startswith("mods/")}
        assert mods == {"mods/x.jar": restored}


# A ghost's display name is its jar's mod id, or its file's name less ``.jar``.
# The user typed neither, so a name the display-name rule refuses is made to fit
# it rather than refused: each character the rule refuses is
# replaced with ``_``, the result is cut to 200 characters, and a blank one gives
# way to the file's name.
@pytest.mark.parametrize(
    ("rel_path", "mod_id", "stored"),
    [
        pytest.param("mods/ghost.jar", "a\nb", "a_b", id="mod-id-c0"),
        pytest.param("mods/ghost.jar", "a\u2028b", "a_b", id="mod-id-u+2028"),
        # A mod id past its cap is not kept, so the file's name stands.
        pytest.param("mods/ghost.jar", "x" * 250, "ghost", id="mod-id-past-its-cap"),
        # A mod id that renders as empty gives way to the file's name.
        pytest.param("mods/ghost.jar", "\u200b", "ghost", id="mod-id-renders-empty"),
        # No mod id: the file's name, less ``.jar``.
        pytest.param("mods/a\x85b.jar", None, "a_b", id="stem-c1"),
        pytest.param("mods/a\u2029b.jar", None, "a_b", id="stem-u+2029"),
        pytest.param("mods/" + "y" * 240 + ".jar", None, "y" * 200, id="stem-cut"),
        pytest.param("mods/  .jar", None, ".jar", id="blank-stem"),
        pytest.param("mods/Foo.JAR", None, "Foo", id="stem-of-an-upper-case-jar"),
    ],
)
async def test_restore_fits_a_ghost_display_name_to_the_rule(
    rel_path: str, mod_id: str | None, stored: str
) -> None:
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    file_store.files[rel_path] = (
        _minimal_jar() if mod_id is None else _fabric_jar(mod_id)
    )
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(
        uow, archive, file_store=file_store, cache=FakePluginCacheStore()
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    [row] = await plugins.list_for_server(server.id)
    assert row.display_name == stored
    assert checked_display_name(row.display_name) == row.display_name


# A ghost's file name is not one the user typed either, so it gets the catalog's
# treatment: each character the upload rule refuses is replaced
# with ``_``. Its ``rel_path`` names the file on disk, so it is kept as it is.
@pytest.mark.parametrize(
    ("rel_path", "filename"),
    [
        pytest.param("mods/a\x85b.jar", "a_b.jar", id="c1"),
        pytest.param("mods/a\u2028b.jar", "a_b.jar", id="u+2028"),
        pytest.param("mods/a\ufffeb.jar", "a_b.jar", id="noncharacter"),
        pytest.param("mods/a\x85b.jar.disabled", "a_b.jar", id="disabled"),
    ],
)
async def test_restore_sanitises_a_ghost_filename(rel_path: str, filename: str) -> None:
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    file_store.files[rel_path] = _minimal_jar()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(
        uow, archive, file_store=file_store, cache=FakePluginCacheStore()
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    [row] = await plugins.list_for_server(server.id)
    assert row.filename == filename
    assert row.rel_path == rel_path


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("a" * 243 + ".jar", id="over-246-bytes"),
        # 249 bytes on disk, 149 once each U+2028 is replaced with ``_``: the
        # row keeps the name on disk, which its disable renames.
        pytest.param(" " * 50 + "a" * 95 + ".jar", id="over-246-bytes-on-disk"),
    ],
)
async def test_restore_skips_a_ghost_whose_name_no_plugin_may_carry(name: str) -> None:
    # The catalog's check too: a jar's name is at most 246 bytes,
    # so the ``.disabled`` its file takes when disabled still fits ``NAME_MAX``.
    # A ghost over it is not ingested, as a bad jar is not.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    file_store.files["mods/" + name] = _minimal_jar()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(
        uow, archive, file_store=file_store, cache=FakePluginCacheStore()
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    assert await plugins.list_for_server(server.id) == []


async def test_restore_recovers_catalog_provenance_from_checksum() -> None:
    """A ghost jar whose checksum matches a catalog install elsewhere recovers
    its source and source_project_id rather than being asserted local."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _minimal_jar()
    checksum = hashlib.sha512(jar_bytes).hexdigest()
    # The same jar was installed from a catalog on ANOTHER server of the community, so
    # its provenance is recorded under this checksum there.
    other = _server()
    repo.seed(other)
    catalog_copy = _plugin(
        server_id=other.id,
        rel_path="mods/catalog.jar",
        filename="catalog.jar",
        checksum_sha512=checksum,
    )
    catalog_copy.source = PluginSource.MODRINTH
    catalog_copy.source_project_id = "AABBCCDD"
    catalog_copy.source_version_id = "VER123"
    catalog_copy.version_number = "1.2.3"
    plugins.seed(catalog_copy)
    # The identical jar lands on the restored server as a ghost (no DB row here).
    file_store = FakeFileStore()
    file_store.files["mods/ghost.jar"] = jar_bytes
    cache = FakePluginCacheStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    ghost = next(r for r in rows if r.server_id == server.id)
    assert ghost.source is PluginSource.MODRINTH
    assert ghost.source_project_id == "AABBCCDD"
    assert ghost.source_version_id == "VER123"
    assert ghost.version_number == "1.2.3"


async def test_restore_marks_unrecoverable_ghost_source_unknown() -> None:
    """A ghost jar with no catalog checksum match is marked provenance-unknown,
    not asserted as a local upload."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _minimal_jar()
    file_store = FakeFileStore()
    file_store.files["mods/ghost.jar"] = jar_bytes
    cache = FakePluginCacheStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].source is PluginSource.UNKNOWN
    assert rows[0].source_project_id is None
    assert rows[0].source_version_id is None
    assert rows[0].version_number is None


async def test_restore_with_no_plugins_is_noop() -> None:
    """A server with no plugin rows and no jar files: nothing happens."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    file_store = FakeFileStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups)

    result = await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    assert result.forced_corrupt is False
    rows = await uow.plugins.list_for_server(server.id)
    assert rows == []


async def test_restore_with_unchanged_plugins_is_idempotent() -> None:
    """When the restored filesystem matches the DB, nothing is mutated."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar_bytes = _minimal_jar()
    checksum = hashlib.sha512(jar_bytes).hexdigest()
    existing = _plugin(
        server_id=server.id,
        rel_path="mods/existing.jar",
        filename="existing.jar",
        display_name="existing",
        checksum_sha512=checksum,
    )
    plugins.seed(existing)
    file_store = FakeFileStore()
    file_store.files["mods/existing.jar"] = jar_bytes
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].id == existing.id


async def test_restore_vanilla_server_skips_plugin_reconciliation() -> None:
    """Vanilla servers don't support plugins; reconciliation is a no-op."""
    server = _server(server_type=ServerType.VANILLA)
    repo, backups, backup, archive = _seed_restore_fixture(server)
    file_store = FakeFileStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups)

    result = await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    assert result.forced_corrupt is False


async def test_restore_updates_shifted_plugin_checksum() -> None:
    """When the file exists but its content changed, update the DB row."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    old_jar = _minimal_jar(b"old-content")
    new_jar = _minimal_jar(b"new-content")
    existing = _plugin(
        server_id=server.id,
        rel_path="mods/mod.jar",
        filename="mod.jar",
        display_name="mod",
        checksum_sha512=hashlib.sha512(old_jar).hexdigest(),
    )
    plugins.seed(existing)
    # After restore, the file has different content.
    file_store = FakeFileStore()
    file_store.files["mods/mod.jar"] = new_jar
    cache = FakePluginCacheStore()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 1
    assert rows[0].id == existing.id
    assert rows[0].checksum_sha512 == hashlib.sha512(new_jar).hexdigest()


@pytest.mark.parametrize("tracked", [False, True], ids=["ghost", "shifted"])
async def test_a_restored_jar_records_its_version(tracked: bool) -> None:
    """A jar the restore reads again records the version it declares.

    Either it has no row (a ghost) or its row names other content (shifted).
    """
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    if tracked:
        plugins.seed(
            _plugin(
                server_id=server.id,
                rel_path="mods/mod-a.jar",
                filename="mod-a.jar",
                display_name="mod-a",
            )
        )
    file_store = FakeFileStore()
    file_store.files["mods/mod-a.jar"] = _fabric_jar("mod-a")
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    [row] = await plugins.list_for_server(server.id)
    assert row.mod_identifier == "mod-a"
    assert row.provided_versions == {"mod-a": ["1.0.0"]}


class _UnstorableCache(FakePluginCacheStore):
    """A plugin cache whose ``put`` fails the way a store outage does."""

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        raise PluginCacheStorageUnavailableError(sha256)


async def test_a_shifted_jar_the_cache_cannot_store_leaves_no_stale_blob() -> None:
    # A row left naming the old jar's blob would have the cache write the old jar over
    # the restored one, and a client-only jar taken out of the working set while the
    # cache holds no copy of it. A later restore, with the cache back, stores the jar it
    # finds, the old one included, and names its blob. A row that names one is not
    # stored again.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    old_jar = _fabric_jar("mod")
    new_jar = _fabric_jar("mod", environment="client")
    old_sha256 = hashlib.sha256(old_jar).hexdigest()
    plugins.seed(
        _plugin(
            server_id=server.id,
            rel_path="mods/mod.jar",
            filename="mod.jar",
            checksum_sha512=hashlib.sha512(old_jar).hexdigest(),
            sha256=old_sha256,
        )
    )
    file_store = FakeFileStore()
    cache = _UnstorableCache()
    cache.blobs[old_sha256] = old_jar
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    async def restore(cache: FakePluginCacheStore, jar: bytes) -> ServerPlugin:
        # The fake archive store publishes nothing, so the jar is put here.
        file_store.files["mods/mod.jar"] = jar
        await _make_restore(uow, archive, file_store=file_store, cache=cache)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
        [row] = await plugins.list_for_server(server.id)
        return row

    row = await restore(cache, new_jar)
    assert row.sha256 is None
    assert file_store.files["mods/mod.jar"] == new_jar

    healthy = FakePluginCacheStore()
    healthy.blobs.update(cache.blobs)
    row = await restore(healthy, old_jar)
    assert row.sha256 == old_sha256
    assert healthy.puts == [old_sha256]

    await restore(healthy, old_jar)
    assert healthy.puts == [old_sha256]


class _BlippingCache(FakePluginCacheStore):
    """A plugin cache whose first ``open`` misses, as after a GC pass took the blob,
    and whose second ``put`` fails as an outage does."""

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        if len(self.puts) == 1:
            self.puts.append(sha256)
            raise PluginCacheStorageUnavailableError(sha256)
        await super().put(sha256, stream, rewrite=rewrite)

    def open(self, sha256: str) -> AsyncIterator[bytes]:
        if self.opens:
            return super().open(sha256)
        self.opens.append(sha256)

        async def _gen() -> AsyncIterator[bytes]:
            raise PluginCacheBlobNotFoundError(sha256)
            yield b""

        return _gen()


async def test_a_client_only_jar_the_cache_could_not_store_again_stays() -> None:
    # The backup holds another jar for a client-only row. The cache stores it, then
    # misses it at the check after the commit and fails the store again, so the row
    # names no blob; the cache answers again before the client-only jar is judged.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    old_jar = _fabric_jar("hud", environment="client")
    new_jar = _fabric_jar("hud-2", environment="client")
    seeded = _plugin(
        server_id=server.id,
        rel_path="mods/hud.jar",
        filename="hud.jar",
        checksum_sha512=hashlib.sha512(old_jar).hexdigest(),
        sha256=hashlib.sha256(old_jar).hexdigest(),
    )
    seeded.side = "client"
    plugins.seed(seeded)
    file_store = FakeFileStore()
    # The fake archive store publishes nothing, so the jar is put here.
    file_store.files["mods/hud.jar"] = new_jar
    cache = _BlippingCache()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    [row] = await plugins.list_for_server(server.id)
    assert row.side == "client"
    assert file_store.files.get("mods/hud.jar") == new_jar or (
        row.sha256 is not None and row.sha256 in cache.blobs
    )


class _CacheDownFromItsFirstOpen(FakePluginCacheStore):
    """A plugin cache that fails every call as an outage does, from its first open."""

    down = False

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        if self.down:
            self.puts.append(sha256)
            raise PluginCacheStorageUnavailableError(sha256)
        await super().put(sha256, stream, rewrite=rewrite)

    def open(self, sha256: str) -> AsyncIterator[bytes]:
        self.opens.append(sha256)
        self.down = True

        async def _gen() -> AsyncIterator[bytes]:
            raise PluginCacheStorageUnavailableError(sha256)
            yield b""

        return _gen()


async def test_a_cache_outage_at_the_check_after_the_commit_keeps_every_blob() -> None:
    # The restore stores two jars, and the cache goes down before the check after the
    # commit. An outage says nothing about a blob: no row loses the blob it names, no
    # jar is stored again, and the check stops at its first refused call.
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    # The fake archive store publishes nothing, so the jars are put here.
    file_store.files["mods/a.jar"] = _minimal_jar(b"a")
    file_store.files["mods/b.jar"] = _minimal_jar(b"b")
    cache = _CacheDownFromItsFirstOpen()
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store, cache=cache)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    rows = await plugins.list_for_server(server.id)
    assert len(rows) == 2
    assert {row.sha256 for row in rows} == set(cache.blobs)
    assert len(cache.opens) == 1
    assert len(cache.puts) == 2


@pytest.mark.parametrize("jar", ["ghost", "shifted"])
async def test_a_restored_jar_is_hashed_and_parsed_off_the_event_loop(
    jar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Opening a jar parses its whole zip directory, seconds for a crafted jar: on the
    # event loop it would stall every other request, and on the default executor it
    # would hold a worker the fs Storage calls need. Its SHA-512 hashes all of it, so
    # that would stall them too.
    threads: list[str] = []
    hash_threads: list[int] = []

    def parse(content: bytes, *, loader: str) -> ParsedManifest:
        threads.append(threading.current_thread().name)
        return ParsedManifest.empty()

    def sha512(content: bytes) -> hashlib._Hash:
        hash_threads.append(threading.get_ident())
        return hashlib.sha512(content)

    monkeypatch.setattr(backups_module, "parse_manifest_at_ingest", parse)
    monkeypatch.setattr(backups_module, "hashlib", SimpleNamespace(sha512=sha512))
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    file_store.files["mods/mod.jar"] = _minimal_jar(b"restored")
    if jar == "shifted":
        plugins.seed(
            _plugin(server_id=server.id, rel_path="mods/mod.jar", filename="mod.jar")
        )
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    assert len(threads) == 1
    assert threads[0].startswith("archive-validation")
    assert len(hash_threads) == 1
    assert hash_threads[0] != threading.get_ident()


class _UnlistableContentDir(FakeFileStore):
    """A file store whose ``mods`` listing fails the way a store outage does."""

    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        if rel_path == "mods":
            raise OSError(errno.EIO, "temporary directory listing failure")
        return await super().list_dir(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )


async def test_restore_keeps_plugin_rows_when_the_listing_fails() -> None:
    """A failed listing is not an empty directory: nothing is deleted."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    jar = _minimal_jar(b"present")
    tracked = _plugin(
        server_id=server.id,
        rel_path="mods/present.jar",
        filename="present.jar",
        checksum_sha512=hashlib.sha512(jar).hexdigest(),
    )
    plugins.seed(tracked)
    file_store = _UnlistableContentDir()
    file_store.files["mods/present.jar"] = jar
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    with pytest.raises(BackupRestoreIncompleteError) as excinfo:
        await _make_restore(uow, archive, file_store=file_store)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
    assert isinstance(excinfo.value.cause, PluginReconcileIncompleteError)

    assert await plugins.list_for_server(server.id) == [tracked]


class _UnreadableJar(FakeFileStore):
    """A file store whose reads of the named jars fail with ``error``."""

    def __init__(self, error: Exception, *rel_paths: str) -> None:
        super().__init__()
        self._error = error
        self._rel_paths = set(rel_paths)

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        if rel_path in self._rel_paths:
            raise self._error
        return await super().read_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            max_bytes=max_bytes,
        )


async def test_a_store_fault_reading_a_ghost_jar_reports_reconcile_incomplete() -> None:
    """A ghost jar that could not be read is not skipped as if it were bad."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = _UnreadableJar(
        OSError(errno.EIO, "Input/output error"), "mods/ghost.jar"
    )
    file_store.files["mods/ghost.jar"] = _minimal_jar(b"ghost")
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    with pytest.raises(BackupRestoreIncompleteError) as excinfo:
        await _make_restore(uow, archive, file_store=file_store)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
    assert isinstance(excinfo.value.cause, PluginReconcileIncompleteError)

    # Only the commit that marks the restore unfinished, which stays.
    assert uow.commits == 1
    assert repo.by_id[server.id].restore_incomplete is True


async def test_a_store_fault_reading_a_tracked_jar_reports_reconcile_incomplete() -> (
    None
):
    """A tracked jar that could not be read leaves its row unreconciled."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    tracked = _plugin(server_id=server.id, rel_path="mods/mod.jar", filename="mod.jar")
    plugins.seed(tracked)
    file_store = _UnreadableJar(
        ServerFileStorageUnavailableError(str(server.id.value)), "mods/mod.jar"
    )
    file_store.files["mods/mod.jar"] = _minimal_jar(b"changed")
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    with pytest.raises(BackupRestoreIncompleteError) as excinfo:
        await _make_restore(uow, archive, file_store=file_store)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
    assert isinstance(excinfo.value.cause, PluginReconcileIncompleteError)

    assert await plugins.list_for_server(server.id) == [tracked]
    # Only the commit that marks the restore unfinished, which stays.
    assert uow.commits == 1
    assert repo.by_id[server.id].restore_incomplete is True


async def test_a_listed_jar_gone_by_its_read_is_still_skipped() -> None:
    """The typed miss (the jar vanished after the listing) skips the jar."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    tracked = _plugin(server_id=server.id, rel_path="mods/mod.jar", filename="mod.jar")
    plugins.seed(tracked)
    file_store = _UnreadableJar(
        ServerFileNotFoundError(str(server.id.value)), "mods/mod.jar", "mods/ghost.jar"
    )
    file_store.files["mods/mod.jar"] = _minimal_jar(b"changed")
    file_store.files["mods/ghost.jar"] = _minimal_jar(b"ghost")
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
    )

    assert await plugins.list_for_server(server.id) == [tracked]


# The same two outcomes at the real seam, on both backends: "no such directory" arrives
# from StorageFileStoreAdapter as the typed miss, and a store fault as anything else.

_BuildStorage = Callable[[Path, pytest.MonkeyPatch], tuple[Storage, Callable[[], None]]]


def _fs_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Storage, Callable[[], None]]:
    def _break_listing() -> None:
        real = fs_adapter._list_children

        def _failing(target: Path, not_found: str) -> list[Path]:
            if target.name == "mods":
                raise OSError(errno.EIO, "Input/output error")
            return real(target, not_found)

        monkeypatch.setattr(fs_adapter, "_list_children", _failing)

    return FsStorage(tmp_path), _break_listing


def _object_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Storage, Callable[[], None]]:
    def _break_listing() -> None:
        real = FakeS3Client.list_objects

        async def _failing(self: FakeS3Client, prefix: str) -> object:
            if prefix.endswith("/mods/"):
                raise ObjectStoreUnavailableError("object store list failed")
            return await real(self, prefix)

        monkeypatch.setattr(FakeS3Client, "list_objects", _failing)

    return ObjectStorage(fake_s3_factory(FakeS3Store())), _break_listing


_REAL_BACKENDS = pytest.mark.parametrize("build", [_fs_storage, _object_storage])


async def _publish(storage: Storage, server: Server, files: dict[str, bytes]) -> None:
    handle = await storage.begin_snapshot(
        StorageCommunityId(_COMMUNITY.value), StorageServerId(server.id.value)
    )
    await storage.write_snapshot(handle, tar_stream(files))
    await storage.commit_snapshot(handle)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
@_REAL_BACKENDS
async def test_a_store_fault_listing_the_content_dir_keeps_plugin_rows(
    build: _BuildStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    storage, break_listing = build(tmp_path, monkeypatch)
    jar = _minimal_jar(b"present")
    await _publish(storage, server, {"mods/present.jar": jar})
    plugins = FakePluginRepository()
    tracked = _plugin(
        server_id=server.id,
        rel_path="mods/present.jar",
        filename="present.jar",
        checksum_sha512=hashlib.sha512(jar).hexdigest(),
    )
    plugins.seed(tracked)
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)
    file_store = StorageFileStoreAdapter(storage=storage)
    break_listing()

    with pytest.raises(BackupRestoreIncompleteError) as excinfo:
        await _make_restore(uow, archive, file_store=file_store)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )
    assert isinstance(excinfo.value.cause, PluginReconcileIncompleteError)

    assert await plugins.list_for_server(server.id) == [tracked]


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
@_REAL_BACKENDS
async def test_an_absent_content_dir_still_removes_orphan_rows(
    build: _BuildStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    storage, _ = build(tmp_path, monkeypatch)
    # A published working set with no ``mods`` directory in it.
    await _publish(storage, server, {"eula.txt": b"eula=true\n"})
    plugins = FakePluginRepository()
    plugins.seed(
        _plugin(server_id=server.id, rel_path="mods/gone.jar", filename="gone.jar")
    )
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await _make_restore(
        uow, archive, file_store=StorageFileStoreAdapter(storage=storage)
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    assert await plugins.list_for_server(server.id) == []


def _release_pair(
    source: str, server: Server, old: bytes, new: bytes
) -> tuple[ServerPlugin, CatalogProject, CatalogVersion, CatalogVersion]:
    """A row installed at the older of two releases whose jars have one file name.

    The row records its jar's SHA-512, as an install does.
    """

    if source == "modrinth":
        row = catalog_tests._plugin(
            server_id=server.id,
            rel_path="mods/fabric-api.jar",
            filename="fabric-api.jar",
        )
        project = catalog_tests._project()
        v1, _ = catalog_tests._version(file_content=old)
        v2, _ = catalog_tests._version(
            version_id="ver-2",
            version_number="0.93.0",
            filename="fabric-api.jar",
            file_content=new,
        )
    else:
        row = catalog_tests._geyser_plugin(server_id=server.id, content=old)
        project = catalog_tests._geyser_project()
        v1, _ = catalog_tests._geyser_version(content=old)
        v2, _ = catalog_tests._geyser_version(
            version_id="2.2.5-139", build="139", content=new
        )
    row = replace(
        row,
        checksum_sha512=hashlib.sha512(old).hexdigest(),
        sha256=hashlib.sha256(old).hexdigest(),
    )
    return row, project, v1, v2


def _servers_and_backups(
    server: Server,
) -> tuple[FakeServerRepository, FakeBackupRepository, Backup]:
    repo = FakeServerRepository()
    repo.seed(server)
    backups = FakeBackupRepository()
    backup = _backup(server.id)
    backups.seed(backup)
    return repo, backups, backup


async def _back_up(storage: Storage, server: Server, backup: Backup) -> None:
    await storage.create_backup_from_current(
        StorageCommunityId(_COMMUNITY.value),
        StorageServerId(server.id.value),
        key=BackupKey(backup.storage_ref),
    )


# 24 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(24 * 10 + 30)
@_REAL_BACKENDS
@pytest.mark.parametrize("source", ["modrinth", "geyser"])
@pytest.mark.parametrize(
    "elsewhere", [False, True], ids=["no-other-record", "another-server-has-it"]
)
async def test_a_restore_of_an_older_jar_under_the_same_name_offers_the_update(
    build: _BuildStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    elsewhere: bool,
) -> None:
    # Back up at the older release, update to the newer under the same file name,
    # restore. The row names the version a plugin of its project records for the
    # restored bytes, or none, and the update check offers the newer release.
    server = _server(
        server_type=ServerType.FABRIC if source == "modrinth" else ServerType.PAPER
    )
    storage, _ = build(tmp_path, monkeypatch)
    file_store = StorageFileStoreAdapter(storage=storage)
    old, new = _minimal_jar(b"older"), _minimal_jar(b"newer")
    row, project, v1, v2 = _release_pair(source, server, old, new)
    await _publish(storage, server, {row.rel_path: old})
    plugins = FakePluginRepository()
    plugins.seed(row)
    cache = FakePluginCacheStore()
    cache.blobs[hashlib.sha256(old).hexdigest()] = old
    repo, backups, backup = _servers_and_backups(server)
    if elsewhere:
        # Another server of the community.
        other = _server(server_type=server.server_type)
        repo.seed(other)
        plugins.seed(replace(row, id=PluginId.new(), server_id=other.id))
    await _back_up(storage, server, backup)
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [v2, v1])
    catalog.seed_file(v2.files[0].url, new)
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=file_store,
        cache=cache,
        clock=FakeClock(_NOW),
    )(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=row.id,
        version_id=v2.version_id,
    )
    await RestoreBackup(
        uow=uow,
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        file_store=file_store,
        cache=cache,
        clock=FakeClock(_NOW),
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    restored = await plugins.get_by_id(server.id, row.id)
    assert restored is not None
    assert (
        await file_store.read_file(
            community_id=_COMMUNITY, server_id=server.id, rel_path=restored.rel_path
        )
        == old
    )
    assert (restored.source_version_id, restored.version_number) == (
        (v1.version_id, v1.version_number) if elsewhere else (None, None)
    )
    [update] = await CheckUpdates(uow=uow, catalog=catalog)(
        community_id=_COMMUNITY, server_id=server.id
    )
    assert update.latest_version is not None
    assert update.latest_version.version_id == v2.version_id


# 26 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(26 * 10 + 30)
@_REAL_BACKENDS
@pytest.mark.parametrize("row", ["installed", "from-before-the-sha512"])
async def test_a_restore_of_the_same_floodgate_jar_keeps_its_version(
    build: _BuildStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    # GeyserMC publishes no SHA-512. An install records the jar's, and a row written
    # before that records none, so a restore cannot tell whether its jar changed.
    # Either way, a restore of the same jar keeps the version and offers no update.
    server = _server(server_type=ServerType.PAPER)
    storage, _ = build(tmp_path, monkeypatch)
    file_store = StorageFileStoreAdapter(storage=storage)
    version, jar = catalog_tests._geyser_version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(catalog_tests._geyser_project(), [version])
    catalog.seed_file(version.files[0].url, jar)
    plugins = FakePluginRepository()
    repo, backups, backup = _servers_and_backups(server)
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)
    cache = FakePluginCacheStore()
    if row == "installed":
        await _publish(storage, server, {"server.properties": b""})
        installed = await InstallFromCatalog(
            uow=uow,
            catalog=catalog,
            file_store=file_store,
            cache=cache,
            clock=FakeClock(_NOW),
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="geysermc-floodgate",
            version_id=version.version_id,
        )
    else:
        installed = catalog_tests._geyser_plugin(server_id=server.id, content=jar)
        await _publish(storage, server, {installed.rel_path: jar})
        plugins.seed(installed)
    await _back_up(storage, server, backup)

    await RestoreBackup(
        uow=uow,
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
        file_store=file_store,
        cache=cache,
        clock=FakeClock(_NOW),
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    restored = await plugins.get_by_id(server.id, installed.id)
    assert restored is not None
    assert (restored.source_version_id, restored.version_number) == (
        "2.2.5-138",
        "2.2.5",
    )
    [update] = await CheckUpdates(uow=uow, catalog=catalog)(
        community_id=_COMMUNITY, server_id=server.id
    )
    assert update.latest_version is None


async def test_forced_corrupt_restore_reconciles_plugins() -> None:
    """A corrupt world region does not stop the readable jars being reconciled."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    archive.corrupt_refs.add("ref")
    archive.corrupt_count = 2
    plugins = FakePluginRepository()
    old_jar = _minimal_jar(b"old-content")
    new_jar = _minimal_jar(b"new-content")
    orphan = _plugin(server_id=server.id, rel_path="mods/gone.jar", filename="gone.jar")
    shifted = _plugin(
        server_id=server.id,
        rel_path="mods/mod.jar",
        filename="mod.jar",
        checksum_sha512=hashlib.sha512(old_jar).hexdigest(),
    )
    plugins.seed(orphan)
    plugins.seed(shifted)
    file_store = FakeFileStore()
    file_store.files["mods/mod.jar"] = new_jar
    file_store.files["mods/ghost.jar"] = _minimal_jar(b"ghost")
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    result = await _make_restore(uow, archive, file_store=file_store)(
        community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id, force=True
    )

    rows = {row.rel_path: row for row in await plugins.list_for_server(server.id)}
    assert sorted(rows) == ["mods/ghost.jar", "mods/mod.jar"]
    assert rows["mods/mod.jar"].id == shifted.id
    assert rows["mods/mod.jar"].checksum_sha512 == hashlib.sha512(new_jar).hexdigest()
    assert (result.forced_corrupt, result.corrupt_count) == (True, 2)
    persisted = await backups.get_by_id(backup.id)
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED


@pytest.mark.parametrize(
    ("force", "corrupt", "expected"), [(True, 2, 2), (False, 0, 0)]
)
async def test_a_reconcile_failure_names_the_forced_corrupt_publish(
    force: bool, corrupt: int, expected: int
) -> None:
    """The edge audits a forced corrupt publish even when reconcile fails."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    if corrupt:
        archive.corrupt_refs.add("ref")
        archive.corrupt_count = corrupt
    uow = FakeUnitOfWork(servers=repo, backups=backups)

    with pytest.raises(BackupRestoreIncompleteError) as excinfo:
        await _make_restore(uow, archive, file_store=_UnlistableContentDir())(
            community_id=_COMMUNITY,
            server_id=server.id,
            backup_id=backup.id,
            force=force,
        )
    assert isinstance(excinfo.value.cause, PluginReconcileIncompleteError)

    assert excinfo.value.forced_corrupt_count == expected


async def test_refused_corrupt_restore_leaves_plugin_rows_unchanged() -> None:
    """Without ``force`` nothing was published, so nothing is reconciled."""
    server = _server()
    repo, backups, backup, archive = _seed_restore_fixture(server)
    archive.corrupt_refs.add("ref")
    plugins = FakePluginRepository()
    tracked = _plugin(
        server_id=server.id, rel_path="mods/gone.jar", filename="gone.jar"
    )
    plugins.seed(tracked)
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    with pytest.raises(BackupCorruptError):
        await _make_restore(uow, archive)(
            community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id
        )

    assert await plugins.list_for_server(server.id) == [tracked]


@pytest.mark.parametrize(
    ("geyser_in_backup", "port_before", "port_after"),
    [
        pytest.param(True, None, 19132, id="backup-adds-geyser"),
        pytest.param(False, 19132, None, id="backup-removes-geyser"),
    ],
)
async def test_a_restore_moves_the_bedrock_port_with_geyser(
    geyser_in_backup: bool, port_before: int | None, port_after: int | None
) -> None:
    # A restore that brings Geyser back allocates the server's Bedrock port, as an
    # install or an import does, and one that takes Geyser away frees the port, as an
    # uninstall does.
    server = _server()
    server.bedrock_port = port_before
    repo, backups, backup, archive = _seed_restore_fixture(server)
    plugins = FakePluginRepository()
    file_store = FakeFileStore()
    if geyser_in_backup:
        # The fake archive store publishes nothing, so the jar is put here.
        file_store.files["mods/geyser.jar"] = _fabric_jar("geyser-fabric")
    else:
        geyser = _plugin(
            server_id=server.id, rel_path="mods/geyser.jar", filename="geyser.jar"
        )
        geyser.mod_identifier = "geyser-fabric"
        plugins.seed(geyser)
    uow = FakeUnitOfWork(servers=repo, backups=backups, plugins=plugins)

    await RestoreBackup(
        uow=uow,
        backup_store=archive,
        ownership=FakeStoreOwnership(),
        file_store=file_store,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
        bedrock_port_range=PortRange(start=19132, end=19141),
    )(community_id=_COMMUNITY, server_id=server.id, backup_id=backup.id)

    assert repo.by_id[server.id].bedrock_port == port_after


def _minimal_jar(extra: bytes = b"") -> bytes:
    """Create a minimal jar (zip) file for testing."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        if extra:
            zf.writestr("extra", extra)
    return buf.getvalue()
