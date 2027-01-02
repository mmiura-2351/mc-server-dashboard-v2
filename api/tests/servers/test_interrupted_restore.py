"""A backup restore whose API is killed after the publish is finished later.

The kill is an exception no use case catches, raised once the store has published. The
steps it cuts off are finished by the next start of the API or, before that, of the
server.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import io
import json
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from mc_server_dashboard_api.servers.application.backups import (
    FinishInterruptedRestores,
    RestoreBackup,
)
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_METADATA_FILENAME,
    ExportServer,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import UpdateServer
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    PortRangeExhaustedError,
    ServerConfigChangedError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakePluginCacheStore,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)
from tests.store_ownership import FakeStoreOwnership

_NOW = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())
_WORKER = WorkerId(uuid.uuid4())
_ALICE = Player(uuid.uuid4(), "alice")
_MALLORY = uuid.uuid4()


class _Killed(BaseException):
    """The API process ends here."""


async def exported_plugins(
    uow: FakeUnitOfWork,
    files: FakeFileStore,
    server_id: ServerId,
    finish: Callable[[CommunityId, ServerId], Awaitable[None]],
    community_id: CommunityId = _COMMUNITY,
) -> tuple[list[str], list[str]]:
    """The jars an export's descriptor lists, and those its archive holds."""

    export = await ExportServer(
        uow=uow, clock=FakeClock(_NOW), file_store=files, finish=finish
    )(community_id=community_id, server_id=server_id)
    content = b"".join([chunk async for chunk in export.stream])
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        listed = json.loads(archive.read(EXPORT_METADATA_FILENAME))["plugins"]
        held = [name for name in archive.namelist() if name.startswith("mods/")]
    return [entry["rel_path"] for entry in listed], held


class _KilledAfterThePublish(FakeBackupArchiveStore):
    async def restore(self, **kwargs: Any) -> int:
        await super().restore(**kwargs)
        raise _Killed


class _World:
    """A server restored from a backup that holds an operator and a jar removed since,
    by an API killed right after the publish."""

    def __init__(self) -> None:
        self.uow = FakeUnitOfWork()
        self.files = FakeFileStore(seed_eula=True)
        self.control_plane = FakeControlPlane(place_to=_WORKER)
        self.server_id = ServerId.new()
        archive = _KilledAfterThePublish()
        archive.archives.add("ref")
        self.restore = RestoreBackup(
            uow=self.uow,
            backup_store=archive,
            ownership=FakeStoreOwnership(),
            file_store=self.files,
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            bedrock_port_range=PortRange(start=19132, end=19132),
        )

    async def restore_and_kill(self) -> None:
        self.uow.servers.seed(
            Server(
                id=self.server_id,
                community_id=_COMMUNITY,
                name=ServerName("survival"),
                mc_edition="java",
                mc_version="1.21.1",
                server_type=ServerType.FABRIC,
                config={},
                desired_state=DesiredState.STOPPED,
                observed_state=ObservedState.STOPPED,
                observed_at=_NOW,
                assigned_worker_id=None,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        group = PlayerGroup(
            id=GroupId.new(),
            community_id=_COMMUNITY,
            name=GroupName("admins"),
            kind=GroupKind.OP,
            players=[_ALICE],
        )
        self.uow.groups.seed(group)
        await self.uow.groups.attach(group.id, self.server_id)
        self.uow.plugins.seed(
            ServerPlugin(
                id=PluginId.new(),
                server_id=self.server_id,
                rel_path="mods/newmod.jar",
                filename="newmod.jar",
                display_name="newmod",
                description=None,
                loader_type=LoaderType.MOD,
                source=PluginSource.LOCAL,
                source_project_id=None,
                source_version_id=None,
                version_number=None,
                checksum_sha512="abc",
                sha256=None,
                size_bytes=1,
                enabled=True,
                installed_by=None,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        backup = Backup(
            id=BackupId.new(),
            server_id=self.server_id,
            storage_ref="ref",
            size_bytes=None,
            source=BackupSource.MANUAL,
            health=BackupHealth.HEALTHY,
            created_by=None,
            created_at=_NOW,
        )
        self.uow.backups.seed(backup)
        # What the backup holds.
        self.files.files["ops.json"] = json.dumps(
            [{"uuid": str(_MALLORY), "name": "mallory", "level": 4}]
        ).encode()
        self.files.files["mods/oldmod.jar"] = b"jar"

        with pytest.raises(_Killed):
            await self.restore(
                community_id=_COMMUNITY, server_id=self.server_id, backup_id=backup.id
            )
        assert await self.plugin_paths() == ["mods/newmod.jar"]

    async def start_server(
        self,
        finish: Callable[[CommunityId, ServerId], Awaitable[None]] | None = None,
    ) -> None:
        await StartServer(
            uow=self.uow,
            control_plane=self.control_plane,
            clock=FakeClock(_NOW),
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=self.files,
            finish_restore=finish or self.restore.finish,
        )(community_id=_COMMUNITY, server_id=self.server_id)

    async def plugin_paths(self) -> list[str]:
        rows = await self.uow.plugins.list_for_server(self.server_id)
        return [row.rel_path for row in rows]

    def operators(self) -> list[str]:
        return [op["uuid"] for op in json.loads(self.files.files["ops.json"])]


async def test_the_next_api_start_finishes_a_killed_restore() -> None:
    world = _World()
    await world.restore_and_kill()

    await FinishInterruptedRestores(uow=world.uow, finish=world.restore.finish)()

    assert await world.plugin_paths() == ["mods/oldmod.jar"]
    assert b"enable-rcon" in world.files.files["server.properties"]
    assert world.uow.servers.by_id[world.server_id].restore_incomplete is False
    # The operator file is the next server start's to write, as after any restore.
    await world.start_server()
    assert world.operators() == [str(_ALICE.uuid)]


async def test_a_server_started_before_the_api_finished_its_restore_finishes_it() -> (
    None
):
    world = _World()
    await world.restore_and_kill()
    world.uow.servers.by_id[world.server_id].config = {"motd": "new"}
    world.files.files["server.properties"] = b"motd=old\n"

    await world.start_server()

    assert await world.plugin_paths() == ["mods/oldmod.jar"]
    assert world.operators() == [str(_ALICE.uuid)]
    server = world.uow.servers.by_id[world.server_id]
    assert server.config["motd"] == "old"
    assert server.restore_incomplete is False
    assert server.desired_state is DesiredState.RUNNING


async def test_an_export_finishes_a_killed_restore_first() -> None:
    world = _World()
    await world.restore_and_kill()

    rows, jars = await exported_plugins(
        world.uow, world.files, world.server_id, world.restore.finish
    )

    assert rows == jars == ["mods/oldmod.jar"]
    assert world.uow.servers.by_id[world.server_id].restore_incomplete is False


async def test_a_start_that_cannot_finish_a_killed_restore_is_refused() -> None:
    world = _World()
    await world.restore_and_kill()

    async def fails(community_id: CommunityId, server_id: ServerId) -> None:
        raise OSError("the store is down")

    with pytest.raises(WorkingSetSeedFailedError):
        await world.start_server(fails)

    assert world.control_plane.dispatched == []
    server = world.uow.servers.by_id[world.server_id]
    assert server.restore_incomplete is True
    assert server.desired_state is DesiredState.STOPPED


async def test_a_start_that_finds_no_bedrock_port_for_a_killed_restore_says_so() -> (
    None
):
    world = _World()
    await world.restore_and_kill()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as jar:
        jar.writestr(
            "fabric.mod.json",
            json.dumps({"schemaVersion": 1, "id": "geyser-fabric", "version": "1"}),
        )
    world.files.files["mods/geyser.jar"] = buf.getvalue()
    # The window's one port is another server's.
    other = dataclasses.replace(
        world.uow.servers.by_id[world.server_id],
        id=ServerId.new(),
        name=ServerName("other"),
        bedrock_port=19132,
        restore_incomplete=False,
    )
    world.uow.servers.seed(other)

    with pytest.raises(PortRangeExhaustedError):
        await world.start_server()

    assert world.control_plane.dispatched == []
    server = world.uow.servers.by_id[world.server_id]
    assert server.restore_incomplete is True
    assert server.desired_state is DesiredState.STOPPED


_BEFORE_THE_RESTORE = {"motd": "new", "difficulty": "hard"}


class _SettingsWorld(_World):
    """:class:`_World`, whose row and restored file set two overrides otherwise."""

    async def restore_and_kill(self) -> None:
        await super().restore_and_kill()
        self.files.files["server.properties"] = b"motd=old\ndifficulty=easy\n"
        self.uow.servers.by_id[self.server_id].config = dict(_BEFORE_THE_RESTORE)

    async def save(self, config: dict[str, Any], started_from: dict[str, Any]) -> None:
        async def allow(_permission: str) -> bool:
            return True

        await UpdateServer(
            uow=self.uow,
            clock=FakeClock(_NOW),
            file_store=self.files,
            port_range=PortRange(start=25565, end=25600),
            finish=self.restore.finish,
        )(
            community_id=_COMMUNITY,
            server_id=self.server_id,
            config=config,
            expected_config=started_from,
            authorize=allow,
        )

    def config(self) -> dict[str, Any]:
        return self.uow.servers.by_id[self.server_id].config

    def lines(self) -> set[str]:
        return set(self.files.files["server.properties"].decode().splitlines())


async def test_a_save_from_before_a_killed_restore_leaves_the_restored_file() -> None:
    world = _SettingsWorld()
    await world.restore_and_kill()

    with pytest.raises(ServerConfigChangedError):
        await world.save(
            {**_BEFORE_THE_RESTORE, "max-players": "5"},
            started_from=_BEFORE_THE_RESTORE,
        )

    assert {"motd=old", "difficulty=easy"} <= world.lines()
    assert world.config() == {"motd": "old", "difficulty": "easy"}

    # The page has read the server again.
    read = dict(world.config())
    await world.save({**read, "max-players": "5"}, started_from=read)

    assert {"motd=old", "difficulty=easy", "max-players=5"} <= world.lines()


async def test_a_save_of_a_limit_leaves_a_killed_restore_to_the_next_start() -> None:
    # It writes no override into the file, so it does not wait for the steps.
    world = _SettingsWorld()
    await world.restore_and_kill()

    await world.save(
        {**_BEFORE_THE_RESTORE, "memory_limit_mb": 2048},
        started_from=_BEFORE_THE_RESTORE,
    )

    assert {"motd=old", "difficulty=easy"} <= world.lines()
    assert world.uow.servers.by_id[world.server_id].restore_incomplete
    await world.restore.finish(_COMMUNITY, world.server_id)
    assert world.config() == {
        "motd": "old",
        "difficulty": "easy",
        "memory_limit_mb": 2048,
    }
