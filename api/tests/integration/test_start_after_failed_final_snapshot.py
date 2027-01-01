"""A start after a failed final snapshot goes to the Worker that holds the newer world.

A stop released without its final snapshot records the Worker that still holds the
working set (``final_snapshot_failure``). The next unpinned start places the server on
that Worker when it can take it and its held generation lets the start skip the
hydrate, so it launches the world it holds and not the store's copy. Once a write at
rest has moved the store past that generation, a start there would hydrate over the
held world, so the server is placed by the ranking alone, as is a server without the
record.

Runs only when ``MCD_TEST_DATABASE_URL`` is set; skipped otherwise. The start runs the
real use case, repositories, control-plane adapter and fs store over PostgreSQL and the
in-memory Worker registry; only the commands sent to the Workers are stubbed.
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.control_plane import (
    Command,
    CommandResult,
    CommandResultCode,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    ControlPlane as FleetControlPlane,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    FinalSnapshotFailure,
    ServerId,
    WorkerId,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from tests.fleet.fakes import FakeClock as FleetClock
from tests.fleet.fakes import make_worker
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import FakeClock, FakeJarProvisioner

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
# The ranking breaks the tie between two idle Workers by the lower id, so it takes
# ``_OTHER``: only the record can send the start to ``_HOLDER``.
_HOLDER = uuid.UUID("ffffffff-0000-4000-8000-000000000001")
_OTHER = uuid.UUID("11111111-0000-4000-8000-000000000002")


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


async def _seed_stopped_server(engine: AsyncEngine) -> tuple[CommunityId, ServerId]:
    community_id = uuid.uuid4()
    server_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO community (id, name, created_at, updated_at) "
                "VALUES (:id, 'guild', :at, :at)"
            ),
            {"id": community_id, "at": _NOW},
        )
        await conn.execute(
            text(
                "INSERT INTO server (id, community_id, name, mc_edition, mc_version, "
                "server_type, config, slug, desired_state, "
                "observed_state, created_at, updated_at) VALUES "
                "(:id, :cid, 'srv', 'java', '1.21.1', 'vanilla', "
                "'{}', :slug, 'stopped', 'stopped', :at, :at)"
            ),
            {
                "id": server_id,
                "cid": community_id,
                "slug": f"srv-{str(server_id)[:8]}",
                "at": _NOW,
            },
        )
    return CommunityId(community_id), ServerId(server_id)


def _uow(engine: AsyncEngine) -> ServersUnitOfWork:
    return ServersUnitOfWork(create_session_factory(engine), InProcessRealTimeEvents())


class _RecordingFleet(FleetControlPlane):
    """Answers every command OK and records where each went."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def dispatch(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        self.sent.append((type(command).__name__, worker_id.value))
        return CommandResult(code=CommandResultCode.OK)


def _registry(server_id: ServerId, held_generation: int) -> InMemoryWorkerRegistry:
    """Two idle Workers; ``_HOLDER`` holds the server at ``held_generation``."""

    registry = InMemoryWorkerRegistry(
        clock=FleetClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    for worker, held in (
        (_HOLDER, {str(server_id.value): held_generation}),
        (_OTHER, {}),
    ):
        fleet_id = FleetWorkerId(str(worker))
        session = registry.register(
            make_worker(worker_id=fleet_id.value, at=_NOW), held
        )
        registry.set_assignment(
            fleet_id, session, {}, registry.assignment_epoch(fleet_id)
        )
    return registry


# Up to 3 fsyncs on the fs backend (two file writes). The budget is 10 s each plus 30 s.
@pytest.mark.timeout(3 * 10 + 30)
@pytest.mark.parametrize(
    ("recorded", "edited", "placed_on", "sent"),
    [
        (True, False, _HOLDER, ["StartServerCommand"]),
        (True, True, _OTHER, ["HydrateCommand", "StartServerCommand"]),
        (False, False, _OTHER, ["HydrateCommand", "StartServerCommand"]),
    ],
    ids=["failure-recorded", "edited-at-rest", "no-record"],
)
async def test_an_unpinned_start_goes_to_the_worker_the_failure_names(
    engine: AsyncEngine,
    tmp_path: Path,
    recorded: bool,
    edited: bool,
    placed_on: uuid.UUID,
    sent: list[str],
) -> None:
    community_id, server_id = await _seed_stopped_server(engine)
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    store_generation = StorageGenerationReader(
        storage=storage, uploads=SnapshotUploads()
    )
    await file_store.write_file(
        community_id=community_id,
        server_id=server_id,
        rel_path="eula.txt",
        content=b"eula=true\n",
    )
    # What ``_HOLDER`` holds: the store's working set when its stop began.
    held = await store_generation.current_stamp(
        community_id=community_id, server_id=server_id
    )
    if recorded:
        async with _uow(engine) as uow:
            assert await uow.servers.record_final_snapshot_failure(
                server_id,
                FinalSnapshotFailure(
                    reason="transfer_failed", worker_id=WorkerId(_HOLDER)
                ),
            )
            await uow.commit()
    if edited:
        await file_store.write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path="server.properties",
            content=b"motd=edited at rest\n",
        )
    fleet = _RecordingFleet()
    start = StartServer(
        uow=_uow(engine),
        control_plane=FleetControlPlaneAdapter(
            registry=_registry(server_id, held.generation),
            control_plane=fleet,
            data_plane_base_url="https://api.example/",
            worker_credential="credential",
            hydrate_timeout_seconds=60,
        ),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=store_generation,
        file_store=file_store,
    )

    await start(community_id=community_id, server_id=server_id)

    async with _uow(engine) as uow:
        row = await uow.servers.get_by_id(server_id)
    assert row is not None
    assert row.assigned_worker_id == WorkerId(placed_on)
    # Without a hydrate, the Worker launches the working set it holds. Nothing is
    # sent to ``_HOLDER`` unless it is placed there, so its working set stays.
    assert fleet.sent == [(kind, str(placed_on)) for kind in sent]
