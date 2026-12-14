"""Integration tests for the lifecycle repository writes + the state sink (PostgreSQL).

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service); skipped
otherwise (TESTING.md Section 5). Exercises against the real schema the
DB-backed paths the control-plane lifecycle relies on: persisting desired state +
assignment, caching observed state, marking a worker's servers unknown on
disconnect, and the running-server tally that rebuilds a reconnected worker's
load (epic #7 obligation), driven through the :class:`ServersServerStateSink`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.control_plane import WorkerNotConnectedError
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    WorkerId,
)
from tests.fleet.fakes import FakeClock as FleetFakeClock
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import (
    FakeClock,
    FakeFileStore,
    FakeVersionValidator,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_OLD = dt.datetime(2026, 6, 4, 11, 0, tzinfo=dt.timezone.utc)
_NEWER = dt.datetime(2026, 6, 4, 13, 0, tzinfo=dt.timezone.utc)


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


async def _seed_community(engine: AsyncEngine) -> uuid.UUID:
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName("guild"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    factory = create_session_factory(engine)
    async with CommunityUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    return community.id.value


async def _create_server(
    engine: AsyncEngine,
    community_id: uuid.UUID,
    name: str,
    config: dict[str, object] | None = None,
) -> ServerId:
    factory = create_session_factory(engine)
    create = CreateServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )
    server = await create(
        community_id=CommunityId(community_id),
        name=name,
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config=dict(config or {}),
    )
    return server.id


async def test_update_lifecycle_persists_desired_and_assignment(
    engine: AsyncEngine,
) -> None:
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        applied = await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        assert applied is True
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.desired_state is DesiredState.RUNNING
    assert loaded.assigned_worker_id == WorkerId(worker)


async def test_record_observed_state_unassign_clears_assignment(
    engine: AsyncEngine,
) -> None:
    # A confirmed stop records observed=stopped and clears the assignment in one
    # write, so a later start can re-place under the unassigned-only CAS (issue #206).
    # The row is a stopped intent still assigned: a release needs one (issue #3766).
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.STOPPED
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            unassign=True,
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.assigned_worker_id is None


async def test_record_observed_state_drops_stale_write(engine: AsyncEngine) -> None:
    # Monotonic guard (issue #216): a write stamped older than the row's current
    # observed_at is a no-op, so a stale convergence write cannot clobber a fresher
    # StatusChange that already landed.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_NOW
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.STOPPED, observed_at=_OLD
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.observed_at == _NOW


async def test_record_observed_state_applies_fresh_write(engine: AsyncEngine) -> None:
    # A write stamped newer than the row's current observed_at wins.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_OLD
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.STOPPED, observed_at=_NOW
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.observed_at == _NOW


async def test_record_observed_state_returns_applied_flag(engine: AsyncEngine) -> None:
    # Honesty fix (issue #292): the method reports whether the write actually landed
    # (rowcount == 1) so a convergence caller can mutate its returned entity only
    # when the #216 guard accepted the write. A same-instant (equal-stamped) write is
    # dropped and must report applied=False.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        first = await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_NOW
        )
        await uow.commit()
    # First write on a NULL observed_at lands.
    assert first is True

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        same_instant = await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.STOPPED, observed_at=_NOW
        )
        await uow.commit()
    # Equal stamp -> the guard drops it (same-instant duplicate).
    assert same_instant is False

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        fresher = await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.STOPPED, observed_at=_NEWER
        )
        await uow.commit()
    # A strictly fresher stamp lands.
    assert fresher is True


async def test_record_observed_state_accepts_first_write_on_null_observed_at(
    engine: AsyncEngine,
) -> None:
    # A never-observed row has observed_at IS NULL; the guard must still accept the
    # first write (NULL < anything would otherwise drop it).
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        created = await uow.servers.get_by_id(server_id)
    assert created is not None
    assert created.observed_at is None

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_NOW
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.observed_at == _NOW


async def test_record_observed_state_drops_stale_unassign_in_same_statement(
    engine: AsyncEngine,
) -> None:
    # The guard and the #220 unassign share one UPDATE: when the write is stale its
    # unassign decision is stale too, so dropping the row keeps the assignment. The
    # row is a stopped intent, so only the guard can drop the write (issue #3766).
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.STOPPED
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        # A fresh observed write lands first.
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_NOW
        )
        await uow.commit()

    # A stale stop-convergence write would unassign — but it is older, so the whole
    # statement is a no-op and the assignment survives.
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.STOPPED,
            observed_at=_OLD,
            unassign=True,
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.assigned_worker_id == WorkerId(worker)


async def test_record_observed_state_drops_write_from_lost_expected_worker(
    engine: AsyncEngine,
) -> None:
    # Ownership condition in the guarded UPDATE (issue #1708): when the caller
    # asserts the reporting worker via expected_worker, a row that is no longer
    # assigned to that worker matches no row — even a FRESHER-stamped write from
    # the stale worker is dropped, closing the read-then-write race the sink's
    # snapshot ownership check alone leaves open.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    current_owner = uuid.uuid4()
    stale_worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(current_owner)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_OLD
        )
        await uow.commit()

    # Fresher stamp, but the asserted worker no longer owns the row: dropped.
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        applied = await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            expected_worker=WorkerId(stale_worker),
        )
        await uow.commit()
    assert applied is False

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.observed_at == _OLD

    # The still-owning worker's write lands.
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        applied = await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            expected_worker=WorkerId(current_owner),
        )
        await uow.commit()
    assert applied is True

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.observed_at == _NOW


async def test_record_observed_state_drops_expected_worker_write_on_unassigned_row(
    engine: AsyncEngine,
) -> None:
    # An asserted worker never matches an UNASSIGNED row (issue #1708): a stale
    # worker's report arriving after a stop-unassign released the row is dropped,
    # mirroring the sink's policy that only the assigned worker may write.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        applied = await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.RUNNING,
            observed_at=_NOW,
            expected_worker=WorkerId(uuid.uuid4()),
        )
        await uow.commit()
    assert applied is False

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.observed_at is None


async def test_reset_unverifiable_overrides_fresher_observed_at(
    engine: AsyncEngine,
) -> None:
    # The startup reset is bulk cache-invalidation: it always wins regardless of
    # the row's observed_at (issue #216 ruling).
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_NOW
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        count = await uow.servers.reset_unverifiable_observed_states(_OLD)
        await uow.commit()
    assert count == 1

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.UNKNOWN
    assert loaded.observed_at == _OLD


async def test_update_lifecycle_compare_and_set_rejects_lost_race(
    engine: AsyncEngine,
) -> None:
    # Two sequential conflicting transitions: the first start CAS (stopped ->
    # running, unassigned) applies; a second start CAS with the same stale
    # expectation matches no row and reports the lost race, leaving the row as the
    # first transition committed it.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    first_worker = uuid.uuid4()
    second_worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(first_worker)
        server.updated_at = _NOW
        applied = await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        assert applied is True
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        stale = await uow.servers.get_by_id(server_id)
        assert stale is not None
        # The losing transition still believes the row is stopped/unassigned.
        stale.desired_state = DesiredState.RUNNING
        stale.assigned_worker_id = WorkerId(second_worker)
        stale.updated_at = _NOW
        applied = await uow.servers.update_lifecycle(
            stale, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        assert applied is False
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.assigned_worker_id == WorkerId(first_worker)


async def test_sink_records_observed_state_from_assigned_worker(
    engine: AsyncEngine,
) -> None:
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.observed_at == _NOW


async def test_sink_drops_status_from_non_owning_worker(engine: AsyncEngine) -> None:
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    owner = uuid.uuid4()
    intruder = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(owner)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    # A report from a worker that does not own the server is dropped, not applied.
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(intruder),
        state="crashed",
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    # Observed state is unchanged from its created default (the write was dropped).
    assert loaded.observed_state is ObservedState.STOPPED


async def test_sink_stops_a_live_instance_of_an_unassigned_stopped_server(
    engine: AsyncEngine,
) -> None:
    # Issue #3740: a Worker reports a live instance of a desired=stopped server
    # assigned to no Worker. The report is dropped, and nothing else would stop
    # that instance, so the sink sends that Worker one stop and leaves the row
    # unassigned. The Worker's next report, while the stop is in flight, sends
    # no second stop.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    fleet_worker = FleetWorkerId(str(worker))
    factory = create_session_factory(engine)
    state = ControlPlaneState()
    outbound = state.open_session(fleet_worker, session=0)
    sink = ServersServerStateSink(
        factory,
        clock=FakeClock(_NOW),
        real_time_events=InProcessRealTimeEvents(),
        stop_control_plane=FleetControlPlaneAdapter(
            registry=InMemoryWorkerRegistry(
                clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
            ),
            control_plane=GrpcControlPlane(
                state, clock=FleetFakeClock(_NOW), timeout_seconds=5.0
            ),
        ),
    )

    applied = await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=_NOW,
    )

    assert applied is False
    stop = await asyncio.wait_for(outbound.get(), timeout=5.0)
    assert stop.api_command.WhichOneof("command") == "stop"
    assert stop.api_command.server_id == str(server_id.value)

    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopping",
        observed_at=_NEWER,
    )
    # A second stop would be queued by a task of its own: let it run first.
    await asyncio.sleep(0)

    assert outbound.empty()
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.desired_state is DesiredState.STOPPED
    assert loaded.assigned_worker_id is None
    # The stop is never answered here; end it as the session's end would.
    state.fail_worker_pending(fleet_worker, 0, WorkerNotConnectedError(str(worker)))


async def test_sink_stops_a_live_instance_of_a_deleted_server(
    engine: AsyncEngine,
) -> None:
    # Issue #4802: a Worker that was away while its server was stopped and
    # deleted comes back and reports the instance live. The server has no row,
    # so nothing else would stop that instance: the sink sends that Worker the
    # stop it sends for an unassigned stopped server's instance (#3740).
    server_id = uuid.uuid4()
    worker = uuid.uuid4()
    fleet_worker = FleetWorkerId(str(worker))
    factory = create_session_factory(engine)
    state = ControlPlaneState()
    outbound = state.open_session(fleet_worker, session=0)
    sink = ServersServerStateSink(
        factory,
        clock=FakeClock(_NOW),
        real_time_events=InProcessRealTimeEvents(),
        stop_control_plane=FleetControlPlaneAdapter(
            registry=InMemoryWorkerRegistry(
                clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
            ),
            control_plane=GrpcControlPlane(
                state, clock=FleetFakeClock(_NOW), timeout_seconds=5.0
            ),
        ),
    )

    applied = await sink.record_observed_state(
        server_id=str(server_id),
        worker_id=str(worker),
        state="running",
        observed_at=_NOW,
    )

    assert applied is False
    stop = await asyncio.wait_for(outbound.get(), timeout=5.0)
    assert stop.api_command.WhichOneof("command") == "stop"
    assert stop.api_command.server_id == str(server_id)
    # The stop is never answered here; end it as the session's end would.
    state.fail_worker_pending(fleet_worker, 0, WorkerNotConnectedError(str(worker)))


async def test_sink_drops_stale_worker_report_racing_a_reassignment(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression for issue #1708: the sink's ownership check is read-then-write,
    # so a stop-unassign + re-place to worker B can commit BETWEEN the sink's
    # snapshot read (which still sees worker A as owner) and its guarded UPDATE.
    # Worker A's stale report is stamped clock.now() — freshest — so the #216
    # monotonic guard alone cannot drop it; the UPDATE's own ownership condition
    # must. The race is simulated by interposing on the sink's snapshot read and
    # committing the reassignment before the read returns.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker_a = uuid.uuid4()
    worker_b = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(worker_a)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    real_get_by_id = SqlAlchemyServerRepository.get_by_id
    raced = False

    async def get_by_id_then_reassign(
        self: SqlAlchemyServerRepository, sid: ServerId
    ) -> object:
        # First call only (the sink's snapshot read): return the snapshot that
        # still names worker A as owner, but first commit — in a separate
        # session — the full stop-unassign + re-place-to-B sequence, all stamped
        # OLDER than the sink's clock so only the ownership condition can drop
        # the sink's write.
        nonlocal raced
        snapshot = await real_get_by_id(self, sid)
        if raced:
            return snapshot
        raced = True
        async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
            row = await uow.servers.get_by_id(sid)
            assert row is not None
            row.desired_state = DesiredState.STOPPED
            row.updated_at = _NOW
            await uow.servers.update_lifecycle(
                row,
                expected_from=DesiredState.RUNNING,
                expected_assigned_worker_id=row.assigned_worker_id,
            )
            await uow.servers.record_observed_state(
                sid,
                observed_state=ObservedState.STOPPED,
                observed_at=_OLD,
                unassign=True,
            )
            row.desired_state = DesiredState.RUNNING
            row.assigned_worker_id = WorkerId(worker_b)
            await uow.servers.update_lifecycle(
                row,
                expected_from=DesiredState.STOPPED,
                expected_assigned_worker_id=None,
            )
            await uow.commit()
        return snapshot

    monkeypatch.setattr(
        SqlAlchemyServerRepository, "get_by_id", get_by_id_then_reassign
    )

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    # Stale worker A reports a state B's server is not in; it must not land.
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker_a),
        state="crashed",
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.observed_at == _OLD
    assert loaded.assigned_worker_id == WorkerId(worker_b)


async def test_sink_keeps_assignment_when_owning_worker_reports_stopped_under_stopped(
    engine: AsyncEngine,
) -> None:
    # Issue #847: the sink must NOT unassign on a stopped report, even under
    # desired=stopped. The old #217 sink-unassign raced the final-snapshot window —
    # the still-owning worker's terminal StatusChange(stopped) released the
    # assignment milliseconds into a snapshot that can last minutes, reopening the
    # stop->re-place generation race. The stop flow now owns the unassign end-to-end
    # (it clears the assignment only AFTER the final snapshot settles), and the
    # reconciler's stale-stop arm recovers a row wedged at (stopped, stopped,
    # assigned) by a crash/timeout. So the sink only caches the observed state.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        # desired_state stays STOPPED (a graceful stop already flipped intent);
        # the row is still assigned while the final snapshot is in flight.
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.assigned_worker_id == WorkerId(worker)


async def test_sink_keeps_assignment_when_owning_worker_reports_stopped_under_running(
    engine: AsyncEngine,
) -> None:
    # A stopped report while desired=running is a divergence the reconciler owns;
    # the sink must not unassign (that would break stickiness, issue #206).
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.desired_state = DesiredState.RUNNING
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.STOPPED
    assert loaded.assigned_worker_id == WorkerId(worker)


@pytest.mark.parametrize("state", ["running", "crashed"])
async def test_sink_keeps_assignment_for_non_stopped_reports_under_desired_stopped(
    engine: AsyncEngine, state: str
) -> None:
    # The sink never unassigns from a status report (issue #847); a fortiori a
    # running/crashed report under desired=stopped keeps the assignment.
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.updated_at = _NOW
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state=state,
        observed_at=_NOW,
    )

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.assigned_worker_id == WorkerId(worker)


async def test_sink_marks_worker_servers_unknown(engine: AsyncEngine) -> None:
    community_id = await _seed_community(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.desired_state = DesiredState.RUNNING
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory, clock=FakeClock(_NOW), real_time_events=InProcessRealTimeEvents()
    )
    await sink.mark_worker_servers_unknown(worker_id=str(worker))

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.UNKNOWN
    # Worker disconnect keeps the assignment (stickiness invariant, issue #206):
    # only a confirmed stop unassigns; the row stays assigned to its Worker.
    assert loaded.assigned_worker_id == WorkerId(worker)


async def test_sink_returns_running_assignment_ids(engine: AsyncEngine) -> None:
    community_id = await _seed_community(engine)
    worker = uuid.uuid4()
    factory = create_session_factory(engine)

    running = await _create_server(engine, community_id, "running")
    stopped = await _create_server(engine, community_id, "stopped")
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        for sid, desired in (
            (running, DesiredState.RUNNING),
            (stopped, DesiredState.STOPPED),
        ):
            server = await uow.servers.get_by_id(sid)
            assert server is not None
            server.assigned_worker_id = WorkerId(worker)
            server.desired_state = desired
            await uow.servers.update_lifecycle(
                server,
                expected_from=DesiredState.STOPPED,
                expected_assigned_worker_id=None,
            )
        await uow.commit()

    sink = ServersServerStateSink(
        factory,
        clock=FakeClock(_NOW),
        real_time_events=InProcessRealTimeEvents(),
        max_memory_limit_mb=2048,
    )
    ids = await sink.running_assignment_ids(worker_id=str(worker))
    # id -> declared memory (#843); these servers declare no limit, so they count
    # at the operator's max, as their placement counted them (issue #4772).
    assert ids == {str(running.value): 2048}


async def test_sink_counts_a_stored_limit_above_the_operator_max_at_the_max(
    engine: AsyncEngine,
) -> None:
    # A limit stored before the operator lowered memory_limit.max_mb counts at the
    # max in the reconnect tally, as its start placed it (issue #5042).
    community_id = await _seed_community(engine)
    worker = uuid.uuid4()
    factory = create_session_factory(engine)
    server_id = await _create_server(
        engine, community_id, "survival", config={"memory_limit_mb": 4096}
    )
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.desired_state = DesiredState.RUNNING
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    sink = ServersServerStateSink(
        factory,
        clock=FakeClock(_NOW),
        real_time_events=InProcessRealTimeEvents(),
        max_memory_limit_mb=2048,
    )
    ids = await sink.running_assignment_ids(worker_id=str(worker))
    assert ids == {str(server_id.value): 2048}


async def test_repository_running_assignment_ids_for_worker(
    engine: AsyncEngine,
) -> None:
    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    server_id = await _create_server(engine, community_id, "survival")
    worker = uuid.uuid4()
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.desired_state = DesiredState.RUNNING
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    async with factory() as session:
        repo = SqlAlchemyServerRepository(session)
        # No limit and no operator max: the server counts 0.
        assert await repo.running_assignment_ids_for_worker(
            WorkerId(worker), max_memory_limit_mb=None
        ) == {str(server_id.value): 0}
        assert (
            await repo.running_assignment_ids_for_worker(
                WorkerId(uuid.uuid4()), max_memory_limit_mb=None
            )
            == {}
        )


async def test_repository_list_desired_running_assigned(engine: AsyncEngine) -> None:
    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    running = await _create_server(engine, community_id, "running")
    await _create_server(engine, community_id, "stopped")  # stays desired=stopped
    worker = uuid.uuid4()
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(running)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.desired_state = DesiredState.RUNNING
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.commit()

    async with factory() as session:
        repo = SqlAlchemyServerRepository(session)
        candidates = await repo.list_desired_running_assigned()
    # Only the desired-running, Worker-assigned server is a snapshot candidate.
    assert [s.id for s in candidates] == [running]


async def _assign_with_observed(
    engine: AsyncEngine,
    server_id: ServerId,
    worker: uuid.UUID,
    observed: ObservedState,
) -> None:
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        server = await uow.servers.get_by_id(server_id)
        assert server is not None
        server.assigned_worker_id = WorkerId(worker)
        server.desired_state = DesiredState.RUNNING
        await uow.servers.update_lifecycle(
            server, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        await uow.servers.record_observed_state(
            server_id, observed_state=observed, observed_at=_OLD
        )
        await uow.commit()


async def test_reset_marks_non_terminal_assigned_unknown_keeping_assignment(
    engine: AsyncEngine,
) -> None:
    # Each non-terminal observed state on an assigned row is invalidated to
    # unknown with a fresh observed_at; the assignment is kept (stickiness).
    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    worker = uuid.uuid4()
    by_state: dict[ObservedState, ServerId] = {}
    for observed in (
        ObservedState.STARTING,
        ObservedState.RUNNING,
        ObservedState.STOPPING,
        ObservedState.RESTARTING,
    ):
        sid = await _create_server(engine, community_id, observed.value)
        await _assign_with_observed(engine, sid, worker, observed)
        by_state[observed] = sid

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        count = await uow.servers.reset_unverifiable_observed_states(_NOW)
        await uow.commit()
    assert count == 4

    for observed, sid in by_state.items():
        async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
            loaded = await uow.servers.get_by_id(sid)
        assert loaded is not None
        assert loaded.observed_state is ObservedState.UNKNOWN
        assert loaded.observed_at == _NOW
        assert loaded.assigned_worker_id == WorkerId(worker)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
async def test_reset_leaves_terminal_observed_states_untouched(
    engine: AsyncEngine, observed: ObservedState
) -> None:
    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    worker = uuid.uuid4()
    server_id = await _create_server(engine, community_id, "survival")
    await _assign_with_observed(engine, server_id, worker, observed)

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        count = await uow.servers.reset_unverifiable_observed_states(_NOW)
        await uow.commit()
    assert count == 0

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is observed
    assert loaded.observed_at == _OLD


async def test_reset_leaves_unassigned_rows_untouched(engine: AsyncEngine) -> None:
    # An unassigned row keeps its observed state even when non-terminal: there is
    # no worker to make the cache unverifiable.
    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    server_id = await _create_server(engine, community_id, "survival")
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        await uow.servers.record_observed_state(
            server_id, observed_state=ObservedState.RUNNING, observed_at=_OLD
        )
        await uow.commit()

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        count = await uow.servers.reset_unverifiable_observed_states(_NOW)
        await uow.commit()
    assert count == 0

    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server_id)
    assert loaded is not None
    assert loaded.observed_state is ObservedState.RUNNING
    assert loaded.assigned_worker_id is None
