"""An upgraded database records its marked store at its first start, on PostgreSQL.

The 0071 migration adds ``installation.store_marked_at``, NULL on the existing row.
An API whose store already carries this installation's marker then starts as before:
its startup claim keeps the marker and its passes may run. The claim also records
that the installation has had a marked store, so a later start on a store without a
marker leaves it unclaimed (STORAGE.md Section 4.3).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.core.adapters.installation import read_installation_id
from mc_server_dashboard_api.servers.adapters.store_references import (
    SqlAlchemyStoreDatabase,
)
from mc_server_dashboard_api.storage.adapters.ownership import (
    OWNER_MARKER,
    FsStoreOwnership,
)
from tests.integration.migrate import downgrade_base, upgrade_to

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PRE_MIGRATION = "0070_unpublished_generation"
_MIGRATION = "0071_installation_store_marked"


def _marker(installation_id: uuid.UUID) -> bytes:
    return json.dumps(
        {"installation_id": str(installation_id), "created_at": "2026-01-01T00:00:00Z"}
    ).encode()


async def test_an_upgraded_database_records_its_own_marker_at_start(
    tmp_path: Path,
) -> None:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    engine = create_async_engine(_DB_URL)
    try:
        await upgrade_to(_PRE_MIGRATION, _DB_URL)
        session_factory = create_session_factory(engine)
        installation = await read_installation_id(session_factory)
        # The store its API claimed before the upgrade.
        (tmp_path / OWNER_MARKER).write_bytes(_marker(installation))

        await upgrade_to(_MIGRATION, _DB_URL)
        database = SqlAlchemyStoreDatabase(session_factory)
        assert not await database.store_marked()
        ownership = FsStoreOwnership(tmp_path)
        await ownership.claim(installation, database=database)

        assert await ownership.refusal() is None
        assert (tmp_path / OWNER_MARKER).read_bytes() == _marker(installation)
        assert await database.store_marked()

        # The marker is gone at the next start: the store is left unclaimed.
        (tmp_path / OWNER_MARKER).unlink()
        restarted = FsStoreOwnership(tmp_path)
        await restarted.claim(installation, database=database)
        assert not (tmp_path / OWNER_MARKER).exists()
        assert await restarted.refusal() is not None
    finally:
        await engine.dispose()
        await downgrade_base(_DB_URL)
