"""After a restore, the stored overrides say what the restored file says."""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import pytest

from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.manage_server import UpdateServer
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.config_bounds import MAX_CONFIG_BYTES
from mc_server_dashboard_api.servers.domain.ports import PortRange
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
)
from tests.servers.test_catalog import _COMMUNITY, _NOW, _server
from tests.store_ownership import FakeStoreOwnership

_LIMITS = {
    "memory_limit_mb": 2048,
    "cpu_millis": 1500,
    "snapshot_interval_seconds": 600,
}


class _World:
    """A server whose files are the backup's, as right after a restore's publish."""

    def __init__(
        self, config: dict[str, Any], properties: bytes, *, mc_version: str = "1.21.1"
    ) -> None:
        self.uow = FakeUnitOfWork()
        self.files = FakeFileStore()
        self.files.files["server.properties"] = properties
        self.server = _server()
        self.server.config = config
        self.server.mc_version = mc_version
        self.uow.servers.seed(self.server)
        archives = FakeBackupArchiveStore()
        archives.archives.add("ref")
        self._restore = RestoreBackup(
            uow=self.uow,
            backup_store=archives,
            ownership=FakeStoreOwnership(),
            file_store=self.files,
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            bedrock_port_range=PortRange(start=19132, end=19132),
        )

    async def restore(self) -> dict[str, Any]:
        backup = Backup(
            id=BackupId.new(),
            server_id=self.server.id,
            storage_ref="ref",
            size_bytes=None,
            source=BackupSource.MANUAL,
            health=BackupHealth.HEALTHY,
            created_by=None,
            created_at=_NOW,
        )
        self.uow.backups.seed(backup)
        await self._restore(
            community_id=_COMMUNITY, server_id=self.server.id, backup_id=backup.id
        )
        return self.config()

    def config(self) -> dict[str, Any]:
        return self.uow.servers.by_id[self.server.id].config

    def lines(self) -> list[str]:
        return self.files.files["server.properties"].decode().splitlines()


async def test_the_overrides_follow_the_file_and_the_limits_stay() -> None:
    world = _World(
        {"motd": "new", "white-list": "true", "difficulty": "hard", **_LIMITS},
        b"motd=old\nwhite-list=false\npvp=false\n",
    )

    assert await world.restore() == {"motd": "old", "white-list": "false", **_LIMITS}


async def test_the_next_save_of_an_override_keeps_the_restored_ones() -> None:
    world = _World({"motd": "new", "white-list": "true"}, b"motd=old\nwhite-list=false")
    config = await world.restore()

    async def allow(_permission: str) -> bool:
        return True

    await UpdateServer(
        uow=world.uow,
        clock=FakeClock(_NOW),
        file_store=world.files,
        port_range=PortRange(start=25565, end=25600),
    )(
        community_id=_COMMUNITY,
        server_id=world.server.id,
        config={**config, "max-players": "5"},
        authorize=allow,
    )

    assert {"motd=old", "white-list=false", "max-players=5"} <= set(world.lines())


@pytest.mark.parametrize(
    ("properties", "override"),
    [
        (b"motd=\\u00a7aHi\\: there \\\n   you ", "§aHi: there you "),
        (b"motd=first\nmotd=last\n", "last"),
        ("motd=日本".encode(), "日本"),
    ],
    ids=["escapes_and_continuation", "set_twice", "utf8"],
)
async def test_an_override_is_the_value_the_server_reads(
    properties: bytes, override: str
) -> None:
    world = _World({"motd": "new"}, properties)

    assert await world.restore() == {"motd": override}


async def test_a_value_is_stored_trimmed_as_a_save_stores_it() -> None:
    world = _World({"white-list": "false"}, b"white-list=true \n")

    assert await world.restore() == {"white-list": "true"}


@pytest.mark.parametrize(
    "value",
    [b"a\\u0000", b"\\ud800", b"x" * MAX_CONFIG_BYTES],
    ids=["nul", "lone_surrogate", "past_the_cap"],
)
async def test_an_override_that_cannot_be_stored_is_dropped(value: bytes) -> None:
    world = _World(
        {"motd": "new", "difficulty": "hard"}, b"motd=" + value + b"\ndifficulty=easy\n"
    )

    assert await world.restore() == {"difficulty": "easy"}


async def test_the_bedrock_port_of_a_restored_geyser_keeps_the_overrides() -> None:
    # The port's allocation writes the whole row back.
    world = _World({"motd": "new"}, b"motd=old\n")
    jar = io.BytesIO()
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr(
            "fabric.mod.json",
            json.dumps({"schemaVersion": 1, "id": "geyser-fabric", "version": "1"}),
        )
    world.files.files["mods/geyser.jar"] = jar.getvalue()

    assert await world.restore() == {"motd": "old"}
    assert world.uow.servers.by_id[world.server.id].bedrock_port == 19132
