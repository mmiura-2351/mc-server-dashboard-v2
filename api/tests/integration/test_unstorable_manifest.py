"""A jar whose manifest holds what PostgreSQL refuses is one without a manifest.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service); skipped
otherwise (TESTING.md Section 5). A fake stores a NUL or a lone surrogate.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.plugin_facts import (
    PluginFactsRefresh,
)
from mc_server_dashboard_api.servers.application.plugins import InstallPlugin
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.integration.test_backup_plugin_reconcile import (
    _plugin,
    _rows,
    _seed_server,
)
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None,
    reason="MCD_TEST_DATABASE_URL not set (no real database)",
)

_NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
_NUL, _SURROGATE = "\x00", "\ud800"


def _jar(**manifest: object) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "fabric.mod.json", json.dumps({"schemaVersion": 1, **manifest})
        )
    return buf.getvalue()


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        # An early migration's downgrade refuses a Fabric server.
        async with eng.begin() as connection:
            await connection.execute(text("DELETE FROM server"))
        await eng.dispose()
        await downgrade_base(_DB_URL)


def _uow(engine: AsyncEngine) -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(create_session_factory(engine))


@pytest.mark.parametrize(
    "manifest",
    [
        {"id": f"a{_NUL}b", "version": "1"},
        {"id": "a", "version": f"1{_NUL}"},
        {"id": "a", "version": "1", "depends": {f"b{_NUL}": "*"}},
        {"id": "a", "version": "1", "depends": {"b": f">={_NUL}"}},
        {"id": "a", "version": "1", "provides": [_SURROGATE]},
    ],
    ids=["id", "version", "dependency", "range", "provides"],
)
async def test_such_a_jar_installs_with_empty_facts(
    engine: AsyncEngine,
    manifest: dict[str, object],
) -> None:
    server = await _seed_server(engine, "fabric")

    await InstallPlugin(
        uow=_uow(engine),
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )(
        community_id=server.community_id,
        server_id=server.id,
        filename="a.jar",
        display_name="a",
        content=io.BytesIO(_jar(**manifest)),
    )

    [row] = (await _rows(engine, server.id)).values()
    assert (row.mod_identifier, row.provides, row.dependencies) == (None, [], [])
    assert row.provided_versions == {}


async def test_a_restore_that_brings_such_a_jar_finishes(
    engine: AsyncEngine,
) -> None:
    server = await _seed_server(engine, "fabric")
    backup = Backup(
        id=BackupId.new(),
        server_id=server.id,
        storage_ref="ref",
        size_bytes=None,
        source=BackupSource.UPLOADED,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )
    async with _uow(engine) as uow:
        await uow.plugins.add(_plugin(server.id, "mods/a.jar", "a.jar"))
        await uow.backups.add(backup)
        await uow.commit()
    archives = FakeBackupArchiveStore()
    archives.archives.add("ref")
    files = FakeFileStore()
    files.files["mods/a.jar"] = _jar(id=f"a{_NUL}", version="1")

    await RestoreBackup(
        uow=_uow(engine),
        backup_store=archives,
        file_store=files,
        clock=FakeClock(_NOW),
    )(community_id=server.community_id, server_id=server.id, backup_id=backup.id)

    async with _uow(engine) as uow:
        restored = await uow.servers.get_by_id(server.id)
    assert restored is not None
    # What a start asks before it goes on.
    assert restored.restore_incomplete is False
    [row] = (await _rows(engine, server.id)).values()
    assert row.checksum_sha512 is not None
    assert row.mod_identifier is None


async def test_the_pass_goes_on_past_such_a_jar(
    engine: AsyncEngine,
) -> None:
    server = await _seed_server(engine, "fabric")
    files = FakeFileStore()
    jars = {
        "mods/a.jar": _jar(id="a", version="1"),
        "mods/b.jar": _jar(id=f"b{_NUL}", version="1"),
        "mods/c.jar": _jar(id="c", version="1"),
    }
    files.files.update(jars)
    async with _uow(engine) as uow:
        for path, jar in jars.items():
            row = _plugin(server.id, path, path.removeprefix("mods/"))
            await uow.plugins.add(
                replace(
                    row,
                    checksum_sha512=hashlib.sha512(jar).hexdigest(),
                    mod_identifier="old",
                )
            )
        await uow.commit()
    facts = PluginFactsRefresh(uow=_uow(engine), file_store=files, cache=None)

    facts.start()
    while facts._task is not None:
        await facts._task

    rows = await _rows(engine, server.id)
    assert {path: row.mod_identifier for path, row in rows.items()} == {
        "mods/a.jar": "a",
        "mods/b.jar": None,
        "mods/c.jar": "c",
    }
