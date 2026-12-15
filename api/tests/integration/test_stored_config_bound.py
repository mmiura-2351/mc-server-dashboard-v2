"""A server's config is bounded as the row reads it back (issue #5082).

Postgres stores a JSON number as a ``numeric`` and prints it with every digit,
so ``1e300`` reads back as an integer of 301 digits. A config create accepts
must fit when its export is imported again, so the 64 KiB bound measures what
the row will read back, and refuses a config that fits only as sent.

These run the real use cases over PostgreSQL and the fs storage adapter.
DB-gated (TESTING.md Section 5): runs only when ``MCD_TEST_DATABASE_URL`` is set.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.export_import import (
    ExportServer,
    ImportServer,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.config_bounds import (
    MAX_CONFIG_BYTES,
    ConfigTooLargeError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from tests.integration.test_create_start_race import (  # noqa: F401
    _FixedClock,
    _seed_community,
    engine,
)
from tests.servers.fakes import FakeVersionValidator

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
    ),
    # Every publish on the fs backend fsyncs (issue #3651).
    pytest.mark.timeout(300),
]

# Floats that jsonb reads back as integers of every digit, longer or shorter
# than Python writes them, and floats it reads back as they were sent.
_FLOATS = [
    1e300,
    -1e300,
    1.7976931348623157e308,
    1e23,
    1.5e16,
    1.2345678901234567e19,
    9.99e15,
    1e-300,
    1e-5,
    0.1,
]


def _create_server(
    engine: AsyncEngine,  # noqa: F811
    storage: FsStorage,
) -> CreateServer:
    return CreateServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        clock=_FixedClock(),
        version_validator=FakeVersionValidator(),
        file_store=StorageFileStoreAdapter(storage=storage),
        port_range=PortRange(start=25565, end=25664),
        lifecycle_lock=PgLifecycleLock(engine),
    )


async def _create(
    engine: AsyncEngine,  # noqa: F811
    storage: FsStorage,
    community_id: CommunityId,
    name: str,
    config: dict[str, Any],
) -> Server:
    return await _create_server(engine, storage)(
        community_id=community_id,
        name=name,
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config=config,
    )


async def _stored_config(
    engine: AsyncEngine,  # noqa: F811
    server_id: ServerId,
) -> dict[str, Any]:
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        server = await uow.servers.get_by_id(server_id)
    assert server is not None
    return server.config


def _size(config: dict[str, Any]) -> int:
    return len(json.dumps(config, ensure_ascii=False).encode("utf-8"))


async def test_create_bounds_the_config_as_the_row_reads_it_back(
    engine: AsyncEngine,  # noqa: F811
    tmp_path: Path,
) -> None:
    community_id = await _seed_community(engine)
    storage = FsStorage(tmp_path)
    # Postgres says how long the floats read back: the rest of the bound is
    # padding, so the config below reads back at exactly 64 KiB. It carries the
    # widest memory limit, which a config without one is counted as carrying.
    floats = {"k": _FLOATS, MEMORY_LIMIT_CONFIG_KEY: MEMORY_LIMIT_CEILING_MB}
    probe = await _create(engine, storage, community_id, "probe", floats)
    fill = MAX_CONFIG_BYTES - _size(
        {**await _stored_config(engine, probe.id), "pad": ""}
    )

    with pytest.raises(ConfigTooLargeError):
        await _create(
            engine,
            storage,
            community_id,
            "over",
            {**floats, "pad": "a" * (fill + 1)},
        )
    at_bound = await _create(
        engine, storage, community_id, "at-bound", {**floats, "pad": "a" * fill}
    )
    stored = await _stored_config(engine, at_bound.id)
    assert _size(stored) == MAX_CONFIG_BYTES

    # What create accepted is exported and imported again.
    export = await ExportServer(
        uow=ServersUnitOfWork(create_session_factory(engine)),
        clock=_FixedClock(),
        file_store=StorageFileStoreAdapter(storage=storage),
    )(community_id=community_id, server_id=at_bound.id)
    archive = b"".join([chunk async for chunk in export.stream])
    imported = await ImportServer(
        create_server=_create_server(engine, storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        calculator=CronsimNextRunCalculator(),
    )(community_id=community_id, name="imported", content=io.BytesIO(archive))
    assert await _stored_config(engine, imported.id) == stored
