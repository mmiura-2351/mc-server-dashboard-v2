"""Round-trip for the 0055 server pinned-worker migration (issue #4096).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Verifies that upgrade adds the
nullable ``pinned_worker_id`` column with an existing row reading ``NULL``, so
every server stays on automatic placement, and that downgrade drops it again.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.migrate import downgrade_base, downgrade_to, upgrade_to

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PRE_MIGRATION = "0054_working_set_condition"
_MIGRATION = "0055_server_pinned_worker"

_COLUMNS = text(
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_name = 'server' AND column_name = 'pinned_worker_id'"
)


async def test_server_pinned_worker_migration_round_trip() -> None:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    engine = create_async_engine(_DB_URL)
    try:
        community_id = uuid.uuid4()
        server_id = uuid.uuid4()
        await upgrade_to(_PRE_MIGRATION, _DB_URL)
        async with engine.begin() as conn:
            assert (await conn.execute(_COLUMNS)).scalars().all() == []
            await conn.execute(
                text(
                    "INSERT INTO community (id, name, created_at, updated_at) "
                    "VALUES (:id, 'guild', now(), now())"
                ),
                {"id": community_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO server (id, community_id, name, mc_edition, "
                    "mc_version, server_type, config, slug, desired_state, "
                    "observed_state, created_at, updated_at) VALUES "
                    "(:id, :community_id, 'survival', 'java', '1.21.1', "
                    "'vanilla', '{}', 'survival', 'stopped', 'stopped', now(), "
                    "now())"
                ),
                {"id": server_id, "community_id": community_id},
            )

        await upgrade_to(_MIGRATION, _DB_URL)
        async with engine.begin() as conn:
            assert (await conn.execute(_COLUMNS)).scalars().all() == [
                "pinned_worker_id"
            ]
            pinned = (
                await conn.execute(
                    text("SELECT pinned_worker_id FROM server WHERE id = :id"),
                    {"id": server_id},
                )
            ).scalar_one()
            assert pinned is None

        await downgrade_to(_PRE_MIGRATION, _DB_URL)
        async with engine.connect() as conn:
            assert (await conn.execute(_COLUMNS)).scalars().all() == []
    finally:
        await engine.dispose()
        await downgrade_base(_DB_URL)
