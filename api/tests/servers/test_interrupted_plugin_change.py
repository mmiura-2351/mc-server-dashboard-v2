"""A plugin change whose API is killed between its row and its file is ended later.

The kill is an exception no use case catches, raised at a step on the working set. The
change is ended by the next start of the API or of the server, by a repeat of the
request, or by an uninstall.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from mc_server_dashboard_api.servers.application.backups import (
    FinishInterruptedRestores,
    RestoreBackup,
)
from mc_server_dashboard_api.servers.application.catalog import (
    InstallFromCatalog,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.plugins import (
    InstallPlugin,
    RemovePlugin,
    SetPluginSide,
    TogglePlugin,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.errors import (
    PluginAlreadyExistsError,
    PluginNotFoundError,
)
from mc_server_dashboard_api.servers.domain.value_objects import WorkerId
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeCatalogProvider,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakePluginCacheStore,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)
from tests.servers.test_catalog import (
    _COMMUNITY,
    _NOW,
    _plugin,
    _project,
    _server,
    _version,
)
from tests.servers.test_interrupted_restore import exported_plugins
from tests.store_ownership import FakeStoreOwnership

_OLD, _NEW = b"old-jar", b"new-jar"
_OLD_PATH, _NEW_PATH = "mods/fabric-api-0.92.0.jar", "mods/fabric-api-0.93.0.jar"


class _Killed(BaseException):
    """The API process ends here."""


class _KillingFileStore(FakeFileStore):
    """Dies before or after the first call of one method."""

    def __init__(self) -> None:
        super().__init__(seed_eula=True)
        self.kill: tuple[str, str] | None = None

    async def _step(self, method: str, **kwargs: Any) -> Any:
        if self.kill == ("before", method):
            self.kill = None
            raise _Killed
        result = await getattr(super(), method)(**kwargs)
        if self.kill == ("after", method):
            self.kill = None
            raise _Killed
        return result

    async def write_file(self, **kwargs: Any) -> Any:
        return await self._step("write_file", **kwargs)

    async def delete_file(self, **kwargs: Any) -> Any:
        return await self._step("delete_file", **kwargs)

    async def rename_file(self, **kwargs: Any) -> Any:
        if self.kill == ("within", "rename_file"):
            # The object backend copies, then deletes.
            self.kill = None
            self.files[kwargs["to_path"]] = self.files[kwargs["from_path"]]
            raise _Killed
        return await self._step("rename_file", **kwargs)


class _World:
    def __init__(self, change: str) -> None:
        self.uow = FakeUnitOfWork()
        self.files = _KillingFileStore()
        self.server = _server()
        self.uow.servers.seed(self.server)
        old, _ = _version(file_content=_OLD)
        new, _ = _version(
            version_id="ver-2",
            version_number="0.93.0",
            filename="fabric-api-0.93.0.jar",
            file_content=_NEW,
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), [new, old])
        catalog.seed_file(old.files[0].url, _OLD)
        catalog.seed_file(new.files[0].url, _NEW)
        cache = FakePluginCacheStore()
        parts: dict[str, Any] = {
            "uow": self.uow,
            "file_store": self.files,
            "clock": FakeClock(_NOW),
        }
        archive = FakeBackupArchiveStore()
        archive.archives.add("ref")
        self.restore = RestoreBackup(
            backup_store=archive, ownership=FakeStoreOwnership(), cache=cache, **parts
        )
        parts["finish"] = self.restore.finish
        ids: dict[str, Any] = {
            "community_id": _COMMUNITY,
            "server_id": self.server.id,
        }
        self.plugin = _plugin(
            server_id=self.server.id,
            checksum_sha512=hashlib.sha512(_OLD).hexdigest(),
            sha256=hashlib.sha256(_OLD).hexdigest(),
        )
        if change not in ("install", "upload"):
            self.uow.plugins.seed(self.plugin)
            self.files.files[_OLD_PATH] = _OLD
        self.request: Callable[[], Awaitable[Any]] = {
            "install": lambda: InstallFromCatalog(
                catalog=catalog, cache=cache, **parts
            )(**ids, project_id="proj-1", version_id="ver-1"),
            "upload": lambda: InstallPlugin(cache=cache, **parts)(
                **ids,
                filename="fabric-api-0.92.0.jar",
                display_name="Fabric API",
                content=io.BytesIO(_OLD),
            ),
            "update": lambda: UpdatePlugin(catalog=catalog, cache=cache, **parts)(
                **ids, plugin_id=self.plugin.id, version_id="ver-2"
            ),
            "disable": lambda: TogglePlugin(cache=cache, **parts)(
                **ids, plugin_id=self.plugin.id, enable=False
            ),
            "client": lambda: SetPluginSide(cache=cache, **parts)(
                **ids, plugin_id=self.plugin.id, side="client"
            ),
        }[change]
        self._remove = RemovePlugin(**parts)

    async def request_and_kill(self, when: str, step: str) -> None:
        self.files.kill = (when, step)
        with pytest.raises(_Killed):
            await self.request()

    async def uninstall(self) -> None:
        [row] = await self.uow.plugins.list_for_server(self.server.id)
        await self._remove(
            community_id=_COMMUNITY, server_id=self.server.id, plugin_id=row.id
        )

    async def rows(self) -> list[tuple[str, str | None, str | None]]:
        rows = await self.uow.plugins.list_for_server(self.server.id)
        assert [row.previous for row in rows] == [None] * len(rows)
        return [
            (row.rel_path, row.source_project_id, row.source_version_id) for row in rows
        ]

    def jars(self) -> list[str]:
        return sorted(path for path in self.files.files if path.startswith("mods/"))


_CHANGES = [
    # change, kill point, then the rows (path, Modrinth version) of a settled server
    ("install", "before", "write_file", []),
    ("install", "after", "write_file", [(_OLD_PATH, "ver-1")]),
    ("upload", "before", "write_file", []),
    ("update", "before", "write_file", [(_OLD_PATH, "ver-1")]),
    ("update", "before", "delete_file", [(_NEW_PATH, "ver-2")]),
    ("update", "after", "delete_file", [(_NEW_PATH, "ver-2")]),
    ("disable", "before", "rename_file", [(_OLD_PATH, "ver-1")]),
    ("disable", "within", "rename_file", [(_OLD_PATH, "ver-1")]),
    ("disable", "after", "rename_file", [(_OLD_PATH + ".disabled", "ver-1")]),
    ("client", "before", "delete_file", [(_OLD_PATH, "ver-1")]),
]
_KILLS = pytest.mark.parametrize(("change", "when", "step", "settled"), _CHANGES)


@_KILLS
async def test_the_next_api_start_makes_rows_and_files_match(
    change: str, when: str, step: str, settled: list[tuple[str, str]]
) -> None:
    world = _World(change)
    await world.request_and_kill(when, step)

    await FinishInterruptedRestores(uow=world.uow, finish=world.restore.finish)()

    assert await world.rows() == [(path, "proj-1", ver) for path, ver in settled]
    assert world.jars() == [path for path, _ in settled]


@_KILLS
async def test_a_repeat_of_a_killed_change_converges(
    change: str, when: str, step: str, settled: list[tuple[str, str]]
) -> None:
    # Without the pass of an API start, as when that one failed.
    clean = _World(change)
    await clean.request()
    world = _World(change)
    await world.request_and_kill(when, step)

    if (change, when) == ("install", "after"):
        with pytest.raises(PluginAlreadyExistsError):
            await world.request()
    else:
        await world.request()

    assert (await world.rows(), world.jars()) == (await clean.rows(), clean.jars())


@_KILLS
async def test_an_uninstall_after_a_killed_change_leaves_no_jar(
    change: str, when: str, step: str, settled: list[tuple[str, str]]
) -> None:
    world = _World(change)
    await world.request_and_kill(when, step)

    if settled:
        await world.uninstall()
    else:
        # The install is taken back first, so the plugin is gone.
        with pytest.raises(PluginNotFoundError):
            await world.uninstall()

    assert (await world.rows(), world.jars()) == ([], [])


async def test_a_server_start_ends_a_killed_change_first() -> None:
    world = _World("update")
    await world.request_and_kill("before", "delete_file")

    await StartServer(
        uow=world.uow,
        control_plane=FakeControlPlane(place_to=WorkerId(uuid.uuid4())),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=world.files,
        finish_restore=world.restore.finish,
    )(community_id=_COMMUNITY, server_id=world.server.id)

    assert await world.rows() == [(_NEW_PATH, "proj-1", "ver-2")]
    assert world.jars() == [_NEW_PATH]


async def test_an_export_ends_a_killed_change_first() -> None:
    world = _World("update")
    await world.request_and_kill("before", "write_file")

    rows, jars = await exported_plugins(
        world.uow, world.files, world.server.id, world.restore.finish, _COMMUNITY
    )

    assert rows == jars == [_OLD_PATH]


async def test_a_restore_ends_a_killed_change_by_the_files_it_restored() -> None:
    world = _World("update")
    await world.request_and_kill("before", "delete_file")
    backup = Backup(
        id=BackupId.new(),
        server_id=world.server.id,
        storage_ref="ref",
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )
    world.uow.backups.seed(backup)
    # The backup is from before the update.
    del world.files.files[_NEW_PATH]

    await world.restore(
        community_id=_COMMUNITY, server_id=world.server.id, backup_id=backup.id
    )

    assert await world.rows() == [(_OLD_PATH, "proj-1", "ver-1")]
    assert world.jars() == [_OLD_PATH]


class _Restored(_World):
    """The plugin is installed, and a restore whose plugin step failed has put the
    backup's ``jar`` in its place."""

    def __init__(self, change: str, *, path: str, jar: bytes) -> None:
        super().__init__(change)
        self.uow.servers.by_id[self.server.id].restore_incomplete = True
        self.files.files = {
            name: content
            for name, content in self.files.files.items()
            if not name.startswith("mods/")
        }
        self.files.files[path] = jar


_BACKUP, _BACKUP_PATH = b"backup-jar", "mods/fabric-api-0.91.0.jar"


async def test_an_update_on_an_unfinished_restore_finds_the_restored_plugins() -> None:
    world = _Restored("update", path=_BACKUP_PATH, jar=_BACKUP)
    # Another server of the community has a row that still knows the backup's jar as
    # the project's.
    other = _server()
    world.uow.servers.seed(other)
    world.uow.plugins.seed(
        _plugin(
            server_id=other.id,
            source_version_id="ver-0",
            checksum_sha512=hashlib.sha512(_BACKUP).hexdigest(),
        )
    )

    with pytest.raises(PluginNotFoundError):
        await world.request()

    assert await world.rows() == [(_BACKUP_PATH, "proj-1", "ver-0")]
    assert world.jars() == [_BACKUP_PATH]
    [world.plugin] = await world.uow.plugins.list_for_server(world.server.id)
    await world.request()
    assert await world.rows() == [(_NEW_PATH, "proj-1", "ver-2")]
    assert world.jars() == [_NEW_PATH]


async def test_an_uninstall_on_an_unfinished_restore_keeps_the_restored_plugin() -> (
    None
):
    world = _Restored("update", path="mods/oldmod.jar", jar=_BACKUP)

    with pytest.raises(PluginNotFoundError):
        await world.uninstall()

    assert [path for path, _, _ in await world.rows()] == ["mods/oldmod.jar"]
    assert world.jars() == ["mods/oldmod.jar"]
    await world.uninstall()
    assert (await world.rows(), world.jars()) == ([], [])


async def test_a_disable_on_an_unfinished_restore_brings_no_older_jar_back() -> None:
    world = _Restored("disable", path="mods/oldmod.jar", jar=_BACKUP)

    with pytest.raises(PluginNotFoundError):
        await world.request()

    assert [path for path, _, _ in await world.rows()] == ["mods/oldmod.jar"]
    assert world.jars() == ["mods/oldmod.jar"]


async def test_a_change_goes_on_when_the_restored_jar_has_the_plugins_name() -> None:
    world = _Restored("update", path=_OLD_PATH, jar=_BACKUP)

    await world.request()

    assert world.uow.servers.by_id[world.server.id].restore_incomplete is False
    assert await world.rows() == [(_NEW_PATH, "proj-1", "ver-2")]
    assert world.jars() == [_NEW_PATH]
