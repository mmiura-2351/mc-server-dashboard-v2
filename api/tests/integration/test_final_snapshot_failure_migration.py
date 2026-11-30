"""Round-trip for the 0051 server final-snapshot-failure migration (issue #3977).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Verifies that upgrade adds the two
nullable columns, an existing row reading NULL in both, and that downgrade drops
them again.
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

_PRE_MIGRATION = "0050_server_crash_reason_launch"
_MIGRATION = "0051_final_snapshot_failure"

_COLUMNS = text(
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_name = 'server' "
    "AND column_name IN ('final_snapshot_failure', "
    "'final_snapshot_failed_worker_id') ORDER BY column_name"
)


async def test_server_final_snapshot_failure_migration_round_trip() -> None:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    engine = create_async_engine(_DB_URL)
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    try:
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
                    "(:id, :community_id, 'survival', 'java', '1.21.1', 'vanilla', "
                    "'{}', 'survival', 'stopped', 'stopped', now(), now())"
                ),
                {"id": server_id, "community_id": community_id},
            )

        await upgrade_to(_MIGRATION, _DB_URL)
        async with engine.connect() as conn:
            assert (await conn.execute(_COLUMNS)).scalars().all() == [
                "final_snapshot_failed_worker_id",
                "final_snapshot_failure",
            ]
            assert (
                await conn.execute(
                    text(
                        "SELECT final_snapshot_failure, "
                        "final_snapshot_failed_worker_id FROM server WHERE id = :id"
                    ),
                    {"id": server_id},
                )
            ).one() == (None, None)

        await downgrade_to(_PRE_MIGRATION, _DB_URL)
        async with engine.connect() as conn:
            assert (await conn.execute(_COLUMNS)).scalars().all() == []
    finally:
        await engine.dispose()
        await downgrade_base(_DB_URL)
