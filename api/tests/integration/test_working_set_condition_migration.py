"""Round-trip for the 0054 server working-set-condition migration (issue #900).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Verifies that:

- upgrade adds the nullable ``working_set_condition`` and
  ``working_set_missing_regions`` columns, an existing row reading NULL in both;
- ``ck_server_working_set_condition`` admits ``working_set_incomplete`` and
  ``working_set_corrupt`` and rejects any other value;
- downgrade drops both columns again.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.integration.migrate import downgrade_base, downgrade_to, upgrade_to

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PRE_MIGRATION = "0053_rowless_backup_archive"
_MIGRATION = "0054_working_set_condition"

_COLUMNS = text(
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
    "WHERE table_name = 'server' AND column_name IN ('working_set_condition', "
    "'working_set_missing_regions') ORDER BY column_name"
)


async def _seed_server(conn: AsyncConnection) -> uuid.UUID:
    community_id = uuid.uuid4()
    server_id = uuid.uuid4()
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
            "'{}', :slug, 'running', 'running', now(), now())"
        ),
        {
            "id": server_id,
            "community_id": community_id,
            "slug": f"survival-{str(server_id)[:8]}",
        },
    )
    return server_id


async def _set_condition(
    conn: AsyncConnection, server_id: uuid.UUID, value: str
) -> None:
    await conn.execute(
        text("UPDATE server SET working_set_condition = :value WHERE id = :id"),
        {"value": value, "id": server_id},
    )


async def test_server_working_set_condition_migration_round_trip() -> None:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    engine = create_async_engine(_DB_URL)
    try:
        await upgrade_to(_PRE_MIGRATION, _DB_URL)
        async with engine.begin() as conn:
            assert (await conn.execute(_COLUMNS)).all() == []
            server_id = await _seed_server(conn)

        await upgrade_to(_MIGRATION, _DB_URL)
        async with engine.begin() as conn:
            assert [tuple(row) for row in (await conn.execute(_COLUMNS)).all()] == [
                ("working_set_condition", "character varying", "YES"),
                ("working_set_missing_regions", "jsonb", "YES"),
            ]
            stored = (
                await conn.execute(
                    text(
                        "SELECT working_set_condition, working_set_missing_regions "
                        "FROM server WHERE id = :id"
                    ),
                    {"id": server_id},
                )
            ).one()
            assert tuple(stored) == (None, None)
            for value in ("working_set_incomplete", "working_set_corrupt"):
                await _set_condition(conn, server_id, value)
        with pytest.raises(IntegrityError, match="ck_server_working_set_condition"):
            async with engine.begin() as conn:
                await _set_condition(conn, server_id, "invalid_archive")

        await downgrade_to(_PRE_MIGRATION, _DB_URL)
        async with engine.connect() as conn:
            assert (await conn.execute(_COLUMNS)).all() == []
    finally:
        await engine.dispose()
        await downgrade_base(_DB_URL)
