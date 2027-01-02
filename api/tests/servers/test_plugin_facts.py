"""Plugin rows whose manifest facts an older parser read are read again."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.export_import import (
    ExportServer,
    ImportServer,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.manifest_parser_digest import (
    MANIFEST_PARSER,
    parser_sources,
)
from mc_server_dashboard_api.servers.application.plugin_facts import (
    PluginFactsRefresh,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.errors import (
    PluginCacheStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.plugin import ServerPlugin
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import ServerId
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
    FakeVersionValidator,
)
from tests.servers.test_catalog import _COMMUNITY, _NOW, _plugin, _server
from tests.store_ownership import FakeStoreOwnership


def _jar(name: str, content: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, content)
    return out.getvalue()


_FABRIC = _jar("fabric.mod.json", json.dumps({"id": "right", "version": "1"}).encode())
_PATH = "mods/fabric-api-0.92.0.jar"

_PARSE = """
import io, sys, zipfile
from mc_server_dashboard_api.servers.application import plugin_manifest as p
for loader, names in p._FAMILY_MANIFESTS.items():
    for name in names:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(name, "{}")
        p.parse_manifest_at_ingest(out.getvalue(), loader=loader)
print(*(m for m in sys.modules if m.startswith("mc_server_dashboard_api")))
"""


def test_the_digest_covers_every_project_module_the_parser_loads() -> None:
    loaded = subprocess.run(
        [sys.executable, "-c", _PARSE], capture_output=True, check=True, text=True
    ).stdout.split()

    assert any(name.endswith(".version_range") for name in loaded)
    assert set(loaded) <= set(parser_sources())


async def _settled(facts: PluginFactsRefresh) -> None:
    while facts._task is not None:
        await facts._task


class _World:
    """A server whose row has the facts of an older parser."""

    def __init__(self) -> None:
        self.uow = FakeUnitOfWork()
        self.files = FakeFileStore(seed_eula=True)
        self.cache = FakePluginCacheStore()
        self.facts = PluginFactsRefresh(
            uow=self.uow, file_store=self.files, cache=self.cache
        )
        self.server = _server()
        self.uow.servers.seed(self.server)
        self.plugin = _plugin(
            server_id=self.server.id,
            sha256=hashlib.sha256(_FABRIC).hexdigest(),
            checksum_sha512=hashlib.sha512(_FABRIC).hexdigest(),
        )
        self.plugin.mod_identifier = "wrong"
        self.plugin.side = "server"
        self.plugin.manifest_parser = "older"
        self.uow.plugins.seed(self.plugin)

    async def row(self, server_id: ServerId | None = None) -> ServerPlugin:
        await _settled(self.facts)
        [row] = await self.uow.plugins.list_for_server(server_id or self.server.id)
        return row


@pytest.mark.parametrize("held_by", ["cache", "files", "neither"])
async def test_the_pass_of_an_api_start_reads_the_jar_again(held_by: str) -> None:
    world = _World()
    if held_by == "cache":
        world.cache.blobs[str(world.plugin.sha256)] = _FABRIC
    world.files.files[_PATH] = _FABRIC if held_by == "files" else b"another jar"

    world.facts.start()

    row = await world.row()
    if held_by == "neither":
        assert row == world.plugin
    else:
        assert (row.mod_identifier, row.manifest_parser) == ("right", MANIFEST_PARSER)
        assert row.side == "server"


@pytest.mark.parametrize("file_is_intact", [True, False])
async def test_a_cached_jar_that_cannot_be_read_stops_no_other(
    file_is_intact: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World()
    jars = [
        _jar("fabric.mod.json", json.dumps({"id": f"m{n}", "version": "1"}).encode())
        for n in range(6)
    ]
    world.uow.plugins.by_id.clear()
    for n, jar in enumerate(jars):
        plugin = _plugin(
            server_id=world.server.id,
            rel_path=f"mods/{n}.jar",
            display_name=str(n),
            sha256=hashlib.sha256(jar).hexdigest(),
            checksum_sha512=hashlib.sha512(jar).hexdigest(),
        )
        world.uow.plugins.seed(plugin)
        world.cache.blobs[str(plugin.sha256)] = jar
    broken = hashlib.sha256(jars[1]).hexdigest()
    if file_is_intact:
        world.files.files["mods/1.jar"] = jars[1]
    read = world.cache.open

    async def breaks_off(sha256: str) -> AsyncIterator[bytes]:
        async for chunk in read(sha256):
            if sha256 == broken:
                yield chunk[:10]
                raise PluginCacheStorageUnavailableError(sha256)
            yield chunk

    monkeypatch.setattr(world.cache, "open", breaks_off)

    world.facts.start()
    await _settled(world.facts)

    rows = await world.uow.plugins.list_for_server(world.server.id)
    expected = [f"m{n}" if n != 1 or file_is_intact else None for n in range(6)]
    assert [row.mod_identifier for row in rows] == expected
    assert (rows[1].manifest_parser == MANIFEST_PARSER) is file_is_intact


async def test_an_import_reads_the_facts_its_archive_carries_again() -> None:
    world = _World()
    world.files.files[_PATH] = _FABRIC
    export = await ExportServer(
        uow=world.uow, clock=FakeClock(_NOW), file_store=world.files
    )(community_id=_COMMUNITY, server_id=world.server.id)
    archive = b"".join([chunk async for chunk in export.stream])

    server = await ImportServer(
        create_server=CreateServer(
            uow=world.uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=world.files,
            port_range=PortRange(start=25565, end=25600),
        ),
        file_store=world.files,
        calculator=CronsimNextRunCalculator(),
        cache=world.cache,
        facts=world.facts,
    )(community_id=_COMMUNITY, name="imported", content=io.BytesIO(archive))

    row = await world.row(server.id)
    assert (row.mod_identifier, row.manifest_parser) == ("right", MANIFEST_PARSER)


async def test_a_restore_reads_the_facts_of_a_jar_it_brought_back_again() -> None:
    world = _World()
    archives = FakeBackupArchiveStore()
    archives.archives.add("ref")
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
    world.files.files[_PATH] = _FABRIC

    await RestoreBackup(
        uow=world.uow,
        backup_store=archives,
        ownership=FakeStoreOwnership(),
        file_store=world.files,
        cache=world.cache,
        clock=FakeClock(_NOW),
        facts=world.facts,
    )(community_id=_COMMUNITY, server_id=world.server.id, backup_id=backup.id)

    row = await world.row()
    assert (row.mod_identifier, row.manifest_parser) == ("right", MANIFEST_PARSER)


async def test_the_app_starts_the_pass_after_the_interrupted_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))
    steps: list[str] = []

    class _Finish:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __call__(self) -> None:
            await asyncio.sleep(0)
            steps.append("changes")

    monkeypatch.setattr(
        "mc_server_dashboard_api.app.FinishInterruptedRestores", _Finish
    )
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.PluginFactsRefresh.start",
        lambda _self, server_id=None: steps.append(f"facts of {server_id}"),
    )
    app = create_app()

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.01)

    assert steps == ["changes", "facts of None"]
