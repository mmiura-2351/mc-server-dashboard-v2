"""Server migration allowed-value scenarios against real PostgreSQL.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Proves the migrated server-type CHECK
admits ``fabric`` and ``neoforge`` (DATABASE.md Section 7).
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


@pytest.mark.parametrize("server_type", ["fabric", "neoforge"])
async def test_check_admits_server_type(server_type: str) -> None:
    # Guards the issue #267 drift: the ORM/enum accept the type but the live
    # ``ck_server_type`` CHECK must too, or its INSERT 500s on a migrated DB.
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)

    engine = create_async_engine(_DB_URL)
    try:
        community_id = uuid.uuid4()
        server_id = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO community (id, name, created_at, updated_at) "
                    "VALUES (:id, :name, now(), now())"
                ),
                {"id": community_id, "name": "guild"},
            )
            await conn.execute(
                text(
                    "INSERT INTO server (id, community_id, name, mc_edition, "
                    "mc_version, server_type, config, slug, "
                    "desired_state, observed_state, created_at, updated_at) VALUES "
                    "(:id, :community_id, :name, 'java', '1.21.1', :server_type, "
                    "'{}', :slug, 'stopped', 'unknown', now(), now())"
                ),
                {
                    "server_type": server_type,
                    "id": server_id,
                    "community_id": community_id,
                    "name": "survival",
                    "slug": f"survival-{str(server_id)[:8]}-00",
                },
            )
            stored = await conn.scalar(
                text("SELECT server_type FROM server WHERE id = :id"),
                {"id": server_id},
            )
            assert stored == server_type
            # Remove the row before teardown: ``downgrade_base`` walks the
            # downgrades that narrow the CHECK before 0005 drops the table, and
            # those refuse a lingering row of a type they remove.
            await conn.execute(text("DELETE FROM server"))
    finally:
        await engine.dispose()
        await downgrade_base(_DB_URL)
