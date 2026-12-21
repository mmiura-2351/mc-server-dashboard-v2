"""Round-trip for the 0061 migration: a grant names a server of its community.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Verifies that:

- upgrade refuses, and changes nothing, while a grant names a server of another
  community;
- after a clean upgrade such a grant is refused, and downgrade restores the
  constraints it replaced, so such a grant is accepted again.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from tests.integration.migrate import downgrade_base, downgrade_to, upgrade_to

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PRE_MIGRATION = "0060_drop_refresh_expiry_index"
_MIGRATION = "0061_grant_server_community"


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_to(_PRE_MIGRATION, _DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


async def _insert_community(conn: AsyncConnection, name: str) -> uuid.UUID:
    community_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO community (id, name, created_at, updated_at) "
            "VALUES (:id, :name, now(), now())"
        ),
        {"id": community_id, "name": name},
    )
    return community_id


async def _insert_server(conn: AsyncConnection, community_id: uuid.UUID) -> uuid.UUID:
    server_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO server "
            "(id, community_id, name, mc_edition, mc_version, server_type, "
            "config, slug, desired_state, observed_state, "
            "created_at, updated_at) VALUES "
            "(:id, :cid, 'survival', 'java', '1.21', 'vanilla', "
            "'{}'::jsonb, :slug, 'stopped', 'stopped', now(), now())"
        ),
        {"id": server_id, "cid": community_id, "slug": f"srv-{str(server_id)[:8]}-00"},
    )
    return server_id


async def _insert_grant(
    conn: AsyncConnection,
    membership: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    server_id: uuid.UUID,
) -> uuid.UUID:
    """Insert a grant under ``(membership_id, user_id, community_id)``."""

    grant_id = uuid.uuid4()
    membership_id, user_id, community_id = membership
    await conn.execute(
        text(
            "INSERT INTO resource_grant "
            "(id, membership_id, user_id, community_id, resource_type, "
            "resource_id, permissions, created_at, updated_at) VALUES "
            "(:id, :mid, :uid, :cid, 'server', :rid, ARRAY['server:start'], "
            "now(), now())"
        ),
        {
            "id": grant_id,
            "mid": membership_id,
            "uid": user_id,
            "cid": community_id,
            "rid": server_id,
        },
    )
    return grant_id


async def _seed(
    engine: AsyncEngine,
) -> tuple[tuple[uuid.UUID, uuid.UUID, uuid.UUID], uuid.UUID, uuid.UUID]:
    """A member of one community; a server of it and a server of another."""

    async with engine.begin() as conn:
        user_id = uuid.uuid4()
        await conn.execute(
            text(
                'INSERT INTO "user" '
                "(id, username, email, password_hash, is_platform_admin, "
                "created_at, updated_at) VALUES "
                "(:id, 'member', 'member@e.com', 'h', false, now(), now())"
            ),
            {"id": user_id},
        )
        community_id = await _insert_community(conn, "guild")
        other_id = await _insert_community(conn, "other")
        membership_id = uuid.uuid4()
        await conn.execute(
            text(
                "INSERT INTO membership (id, user_id, community_id, created_at) "
                "VALUES (:id, :uid, :cid, now())"
            ),
            {"id": membership_id, "uid": user_id, "cid": community_id},
        )
        own_server = await _insert_server(conn, community_id)
        other_server = await _insert_server(conn, other_id)
    return (membership_id, user_id, community_id), own_server, other_server


async def _constraints(engine: AsyncEngine) -> set[tuple[str, str, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                "FROM pg_constraint "
                "WHERE conrelid IN ('resource_grant'::regclass, 'server'::regclass)"
            )
        )
        return {(row[0], row[1], row[2]) for row in rows}


async def _revision(engine: AsyncEngine) -> str:
    async with engine.connect() as conn:
        return str(await conn.scalar(text("SELECT version_num FROM alembic_version")))


async def test_upgrade_refuses_a_grant_on_another_communitys_server(
    engine: AsyncEngine,
) -> None:
    assert _DB_URL is not None
    membership, _, other_server = await _seed(engine)
    async with engine.begin() as conn:
        await _insert_grant(conn, membership, other_server)
    before = await _constraints(engine)

    with pytest.raises(RuntimeError, match="1 resource_grant row"):
        await upgrade_to(_MIGRATION, _DB_URL)

    assert await _revision(engine) == _PRE_MIGRATION
    assert await _constraints(engine) == before


async def test_upgrade_enforces_the_servers_community_and_downgrade_restores(
    engine: AsyncEngine,
) -> None:
    assert _DB_URL is not None
    membership, own_server, other_server = await _seed(engine)
    async with engine.begin() as conn:
        valid = await _insert_grant(conn, membership, own_server)
    before = await _constraints(engine)

    await upgrade_to(_MIGRATION, _DB_URL)

    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT id FROM resource_grant")) == valid
    with pytest.raises(IntegrityError, match="fk_resource_grant_resource_id_server"):
        async with engine.begin() as conn:
            await _insert_grant(conn, membership, other_server)

    await downgrade_to(_PRE_MIGRATION, _DB_URL)

    assert await _constraints(engine) == before
    async with engine.begin() as conn:
        await _insert_grant(conn, membership, other_server)
