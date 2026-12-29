"""The 0062 migration moves a server's game port off the RCON port.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Verifies that:

- upgrade moves a server on 25575 to the port the allocator would pick, the
  relay's binds skipped only when the relay is on, and logs the move;
- upgrade refuses, and changes nothing, when the range has no free port;
- the moved server's next start seeds its new port and the RCON port.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.domain.server_properties import (
    new_server_properties,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    WorkerId,
)
from tests.integration.migrate import (
    downgrade_base,
    upgrade_head,
    upgrade_to,
)
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_PRE_MIGRATION = "0061_grant_server_community"
_MIGRATION = "0062_game_port_off_rcon_port"
_RCON_PORT = 25575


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


async def _insert_community(conn: AsyncConnection) -> uuid.UUID:
    community_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO community (id, name, created_at, updated_at) "
            "VALUES (:id, 'guild', now(), now())"
        ),
        {"id": community_id},
    )
    return community_id


async def _insert_server(
    conn: AsyncConnection, community_id: uuid.UUID, game_port: int
) -> uuid.UUID:
    server_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO server "
            "(id, community_id, name, mc_edition, mc_version, server_type, "
            "config, slug, game_port, desired_state, observed_state, "
            "created_at, updated_at) VALUES "
            "(:id, :cid, :name, 'java', '1.21.1', 'vanilla', "
            "'{}'::jsonb, :slug, :port, 'stopped', 'stopped', now(), now())"
        ),
        {
            "id": server_id,
            "cid": community_id,
            "name": f"srv-{game_port}",
            "slug": f"s{game_port}",
            "port": game_port,
        },
    )
    return server_id


async def _ports(engine: AsyncEngine) -> dict[uuid.UUID, int]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT id, game_port FROM server"))
        return {row[0]: row[1] for row in rows}


async def _revision(engine: AsyncEngine) -> str:
    async with engine.connect() as conn:
        return str(await conn.scalar(text("SELECT version_num FROM alembic_version")))


@pytest.mark.parametrize(
    ("relay_enabled", "expected"),
    [("false", 25565), ("true", 25576)],
    ids=["relay off", "relay on"],
)
async def test_upgrade_moves_the_server_to_the_allocators_port(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    relay_enabled: str,
    expected: int,
) -> None:
    # 25566..25574 held and 25565 free: the relay's game bind 25565 is skipped
    # only when the relay is on.
    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_RELAY__ENABLED", relay_enabled)
    async with engine.begin() as conn:
        community_id = await _insert_community(conn)
        others = {
            await _insert_server(conn, community_id, port): port
            for port in range(25566, 25575)
        }
        moved = await _insert_server(conn, community_id, _RCON_PORT)

    with caplog.at_level(logging.WARNING):
        await upgrade_to(_MIGRATION, _DB_URL)

    assert await _ports(engine) == {**others, moved: expected}
    assert any(
        str(moved) in record.getMessage()
        and "25575" in record.getMessage()
        and str(expected) in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    )


async def test_upgrade_refuses_and_changes_nothing_without_a_free_port(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The configured range is 25575..25576: 25575 is the RCON port, 25576 is held.
    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_PORTS__RANGE_START", "25575")
    monkeypatch.setenv("MCD_API_PORTS__RANGE_END", "25576")
    async with engine.begin() as conn:
        community_id = await _insert_community(conn)
        await _insert_server(conn, community_id, 25576)
        moved = await _insert_server(conn, community_id, _RCON_PORT)
    before = await _ports(engine)

    with pytest.raises(RuntimeError, match=str(moved)):
        await upgrade_to(_MIGRATION, _DB_URL)

    assert await _ports(engine) == before
    assert await _revision(engine) == _PRE_MIGRATION


async def test_next_start_after_the_upgrade_seeds_the_new_port(
    engine: AsyncEngine,
) -> None:
    assert _DB_URL is not None
    async with engine.begin() as conn:
        community_id = await _insert_community(conn)
        moved = await _insert_server(conn, community_id, _RCON_PORT)
    await upgrade_head(_DB_URL)

    control_plane = FakeControlPlane(place_to=WorkerId(uuid.uuid4()))
    await StartServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        control_plane=control_plane,
        clock=FakeClock(dt.datetime(2026, 12, 21, tzinfo=dt.timezone.utc)),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        token_generator=lambda: "injected",
    )(community_id=CommunityId(community_id), server_id=ServerId(moved))

    assert control_plane.start_server_properties_seed == new_server_properties(
        game_port=25565, rcon_password="injected"
    )
    assert b"\nrcon.port=25575\n" in control_plane.start_server_properties_seed
